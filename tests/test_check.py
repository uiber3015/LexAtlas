"""核对器信任边界、来源完整性、API 与 CLI 回归；不调用模型、不写真实库。"""
import copy
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skill" / "statute-compare" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import check  # noqa: E402


class Fixture(unittest.TestCase):
    def setUp(self):
        self.quote = "公司具有独立财产，依法享有权利并承担义务。"
        # 非 BMP 字符及重复引文：偏移必须是 Unicode 字符索引，不得改取第一次出现。
        self.body = "序\U00010400" + self.quote + "\n" + self.quote + "尾"
        self.start = self.body.rfind(self.quote)
        self.end = self.start + len(self.quote)
        self.digest = hashlib.sha256(self.body.encode("utf-8")).hexdigest()
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE instrument (id TEXT PRIMARY KEY, jurisdiction TEXT);
            CREATE TABLE provision (id TEXT PRIMARY KEY, instrument_id TEXT,
                                    body TEXT, body_sha256 TEXT);
            CREATE TABLE finding (id INTEGER PRIMARY KEY, question_id TEXT,
                provision_id TEXT, jurisdiction TEXT, status TEXT, quote TEXT,
                quote_start INTEGER, quote_end INTEGER);
            INSERT INTO instrument VALUES ('cn-law', 'cn');
            INSERT INTO instrument VALUES ('vn-law', 'vn');
        """)
        self.conn.executemany("INSERT INTO provision VALUES (?, ?, ?, ?)", [
            ("cn-law-1", "cn-law", self.body, self.digest),
            ("cn-law-2", "cn-law", self.body, self.digest),
        ])
        self.conn.executemany("INSERT INTO finding VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
            (1, "q1", "cn-law-1", "cn", "draft", self.quote, self.start, self.end),
            (2, "q2", "cn-law-2", "cn", "draft", self.quote, self.start, self.end),
        ])
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        self.request = {"question": "公司权利？", "id": "q1", "sides": ["cn"], "accepted_only": False,
                        "include_cases": True, "max_hits": 50, "byte_budget": 65536, "cursor": ""}
        self.hit = {
            "finding_id": 1, "question_id": "q1", "provision_id": "cn-law-1",
            "jurisdiction": "cn", "jurisdiction_name": "中国", "instrument_id": "cn-law",
            "instrument": "可信公司法", "number": 1, "number_label": "第一条",
            "quote": self.quote, "quote_start": self.start, "quote_end": self.end,
            "body_sha256": self.digest, "status": "draft", "status_label": "待审核",
            "source_url": f"http://127.0.0.1:8092/p/cn-law-1?start={self.start}&end={self.end}",
            "map_url": "http://127.0.0.1:8092/map#cn-law-1",
            "in_force_label": "资料目录标签", "limitation": "尚无历史版本",
            "cites": [{"dst_id": "cn-law-2", "url": "http://127.0.0.1:8092/p/cn-law-2"}],
        }
        self.canonical = {
            "status": "ok", "outcome": "materials_available", "request": copy.deepcopy(self.request),
            "questions": [{"id": "q1", "title": "可信问题", "url": "http://127.0.0.1:8092/q/q1"}],
            "hits": [copy.deepcopy(self.hit)], "gaps": [], "clarifications": [],
            "cases": [{"id": "real-case", "jurisdiction": "中国", "case_number": "可信案号",
                       "title": "可信案例", "summary": "仅为数据库案例线索", "origin": "official",
                       "url": "http://127.0.0.1:8092/c/real-case"}],
            "trace": ["可信检索过程"],
            "intents": [{"id": "intent-1", "text": "公司权利？", "outcome": "materials_available"}],
            "scope": {"requested": ["cn"], "searched": ["cn"], "unsupported": []},
            "scope_coverage": [], "overviews": [],
            "material_coverage": {"status": "available", "hit_count": 1},
            "task_coverage": check.query_api.task_coverage(),
            "pagination": {"returned_count": 2, "remaining_count": 0, "truncated": False,
                           "next_cursor": "", "byte_budget": 65536},
        }
        self.query = copy.deepcopy(self.canonical)
        self.clarification = {
            "intent_index": 0, "text": "公司问题？", "reason": "请明确具体争点",
            "options": [{"question_id": "q2", "title": "公司住所", "question": "公司住所如何确定？"}],
        }
        self.claim = {"question_id": "q1", "provision_id": "cn-law-1", "quote": self.quote,
                      "statement": "调用方起草的句子"}
        # create=True 支持 query 代理尚未交付 API 的工作区；不改 query.py。
        self.query_patch = mock.patch.object(
            check.query_api, "run_query", side_effect=lambda **kwargs: copy.deepcopy(self.canonical), create=True,
        )
        self.run_query = self.query_patch.start()
        self.addCleanup(self.query_patch.stop)
        self.addCleanup(self.conn.close)

    def update_fixture(self, sql, params=()):
        """只改测试专用的内存库，不触碰仓库数据库。"""
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute(sql, params)
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")

    def validate(self, claims=None, query=None):
        return check.validate(self.query if query is None else query,
                              [self.claim] if claims is None else claims, conn=self.conn)

    def cli(self, argv, payload=""):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(payload)), \
                mock.patch.object(check, "connect", return_value=self.conn), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = check.main(argv)
        # CLI 持有连接并会关闭；后续断言只检查输出和返回码。
        return code, stdout.getvalue(), stderr.getvalue()


class ValidateTest(Fixture):
    def test_api_replays_request_and_keeps_injected_connection(self):
        before = self.conn.total_changes
        result = self.validate(query={"request": self.request})
        self.run_query.assert_called_once_with(
            question=self.request["question"], question_id="q1", sides=["cn"],
            accepted_only=False, conn=self.conn, include_cases=True,
            max_hits=50, byte_budget=65536, cursor="",
        )
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(result["counts"], {"submitted": 1, "kept": 1, "blocked": 0})
        self.assertEqual(result["extracts"][0]["hit"], self.hit)
        self.assertEqual(self.conn.execute("SELECT 1").fetchone()[0], 1)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 1)
        json.dumps(result, ensure_ascii=False)

    def test_missing_request_rejected_even_with_real_hits(self):
        del self.query["request"]
        with self.assertRaisesRegex(check.CheckError, "request"):
            self.validate()
        self.run_query.assert_not_called()

    def test_invalid_requests_are_errors_not_success(self):
        variants = [
            {"question": 1}, {"id": 1}, {"sides": "cn"}, {"sides": [1]},
            {"accepted_only": "false"}, {"question": "", "id": ""},
            {"include_cases": 1}, {"max_hits": True}, {"max_hits": 0},
            {"byte_budget": "65536"}, {"byte_budget": 0}, {"cursor": None},
        ]
        for changes in variants:
            with self.subTest(changes=changes):
                request = dict(self.request, **changes)
                with self.assertRaises(check.CheckError):
                    self.validate(query={"request": request})
        for key in self.request:
            request = dict(self.request)
            del request[key]
            with self.subTest(missing=key), self.assertRaises(check.CheckError):
                self.validate(query={"request": request})
        self.run_query.assert_not_called()

    def test_full_question_and_null_sides_are_not_rewritten(self):
        request = dict(self.request, question="背景。" * 200 + "末尾问题？", id="", sides=None)
        self.validate(query={"request": request})
        kwargs = self.run_query.call_args.kwargs
        self.assertEqual(kwargs["question"], request["question"])
        self.assertIsNone(kwargs["sides"])
        self.assertEqual(kwargs["question_id"], "")

    def test_all_caller_metadata_status_cases_and_coverage_ignored(self):
        self.query.update({
            "status": "fake-status", "outcome": "fake-outcome",
            "questions": [{"id": "q1", "title": "FAKE_METADATA"}],
            "cases": [{"id": "fake-case", "summary": "FAKE_METADATA", "url": "https://fake.invalid"}],
            "gaps": [{"sentence": "FAKE_METADATA"}], "trace": ["FAKE_METADATA"],
            "scope": {"fake": "FAKE_METADATA"}, "intents": [{"fake": "FAKE_METADATA"}],
            "clarifications": [{"text": "FAKE_METADATA"}],
            "scope_coverage": [{"stored_extract_count": 999999, "sentence": "FAKE_METADATA"}],
            "overviews": [{"title": "FAKE_METADATA", "dimensions": [{"question_id": "q2"}]}],
            "meta": {"source": "FAKE_METADATA", "version": "FAKE_METADATA"},
            "material_coverage": {"status": "FAKE_METADATA"},
            "task_coverage": {"publishable": True, "status": "FAKE_METADATA"},
            "pagination": {"next_cursor": "FAKE_METADATA"},
        })
        self.query["hits"][0].update({
            "instrument": "FAKE_METADATA", "jurisdiction": "vn", "jurisdiction_name": "FAKE_METADATA",
            "status": "accepted", "status_label": "FAKE_METADATA", "instrument_id": "vn-law",
            "body_sha256": "FAKE_METADATA", "quote_start": 0, "quote_end": 1,
            "in_force_label": "FAKE_METADATA", "limitation": "FAKE_METADATA",
            "source_url": "FAKE_METADATA", "map_url": "FAKE_METADATA", "cites": [{"url": "FAKE_METADATA"}],
        })
        result = self.validate()
        for key in ("request", "questions", "cases", "gaps", "trace", "intents", "scope", "clarifications",
                    "scope_coverage", "overviews", "material_coverage", "task_coverage", "pagination"):
            self.assertEqual(result[key], self.canonical[key])
        self.assertEqual(result["extracts"][0]["hit"], self.hit)
        self.assertNotIn("FAKE_METADATA", json.dumps(result))
        self.assertNotIn("FAKE_METADATA", check.render(result))
        self.assertNotIn("fake-status", check.trace_text(result))

    def test_claim_metadata_offsets_hash_and_status_are_not_authority(self):
        self.claim.update({"status": "accepted", "status_label": "FAKE", "jurisdiction": "vn",
                           "instrument": "FAKE", "source_url": "FAKE", "body_sha256": "FAKE",
                           "quote_start": 0, "quote_end": 1})
        item = self.validate()["extracts"][0]
        self.assertEqual((item["start"], item["end"]), (self.start, self.end))
        self.assertEqual(item["body_sha256"], self.digest)
        self.assertEqual(item["hit"]["status"], "draft")
        self.assertNotIn("FAKE", json.dumps(item))

    def test_other_query_real_hit_cannot_be_spliced_in(self):
        foreign = dict(self.hit, finding_id=2, question_id="q2", provision_id="cn-law-2")
        self.query["hits"].append(foreign)
        claim = {key: foreign[key] for key in ("question_id", "provision_id", "quote")}
        result = self.validate([claim])
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["blocked"][0]["code"], "not_in_query")

    def test_tampered_question_association_blocked(self):
        self.query["hits"][0]["question_id"] = "q2"
        self.query["questions"].append({"id": "q2", "title": "伪关联"})
        self.claim["question_id"] = "q2"
        self.assertEqual(self.validate()["outcome"], "blocked")

    def test_quote_cannot_move_to_another_question_on_same_provision(self):
        other_quote = self.quote[:10]
        self.update_fixture("INSERT INTO finding VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (3, "q2", "cn-law-1", "cn", "draft", other_quote, self.start, self.start + 10))
        self.canonical["questions"].append({"id": "q2", "title": "另一个可信问题"})
        self.canonical["hits"].append(dict(self.hit, finding_id=3, question_id="q2", quote=other_quote,
                                           quote_end=self.start + 10))
        self.claim["question_id"] = "q2"
        self.assertEqual(self.validate()["blocked"][0]["code"], "quote_mismatch")

    def test_wrong_finding_id_blocked(self):
        self.claim["finding_id"] = 2
        self.assertEqual(self.validate()["blocked"][0]["code"], "not_in_query")

    def test_question_id_is_required_and_must_be_nonempty_string(self):
        claims = []
        for value in (None, "", " ", 1, False):
            claims.append(dict(self.claim, question_id=value))
        missing = dict(self.claim)
        del missing["question_id"]
        claims.append(missing)
        result = self.validate(claims)
        self.assertEqual(result["outcome"], "blocked")
        self.assertTrue(all(row["code"] == "invalid_question_id" for row in result["blocked"]))

    def test_non_objects_invalid_fields_and_finding_ids_blocked(self):
        claims = [None, "text", dict(self.claim, provision_id=""), dict(self.claim, quote=3),
                  dict(self.claim, finding_id=True), dict(self.claim, finding_id=0),
                  dict(self.claim, statement={"rule": "fake"})]
        self.assertEqual(self.validate(claims)["counts"]["blocked"], len(claims))

    def test_all_blocked_partial_and_no_claims_are_distinct(self):
        bad = dict(self.claim, question_id="wrong")
        for claims, outcome, kept, blocked in (
            ([self.claim], "passed", 1, 0), ([self.claim, bad], "partial", 1, 1),
            ([bad], "blocked", 0, 1), ([], "no_claims", 0, 0),
        ):
            with self.subTest(outcome=outcome):
                result = self.validate(claims)
                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(result["counts"]["kept"], kept)
                self.assertEqual(result["counts"]["blocked"], blocked)
                self.assertIn(outcome, check.render(result))
                self.assertIn(outcome, check.trace_text(result))

    def test_non_array_claims_are_input_error(self):
        for claims in (None, {}, "claims"):
            with self.subTest(claims=claims), self.assertRaises(check.CheckError):
                check.validate(self.query, claims, conn=self.conn)

    def test_statements_never_become_verified_legal_rules(self):
        for statement in ("这段原文声称月亮由纸张折成。", "该国没有这种制度。", "债权人永远无需承担责任。", ""):
            with self.subTest(statement=statement):
                self.claim["statement"] = statement
                result = self.validate()
                self.assertEqual(result["outcome"], "passed")
                self.assertNotIn("statement", result["extracts"][0])
                if statement:
                    self.assertNotIn(statement, check.render(result))
                    self.assertNotIn(statement, json.dumps(result, ensure_ascii=False))
                for assurances in (result["assurance"], result["extracts"][0]["assurance"]):
                    self.assertEqual(assurances["source_integrity"], "passed")
                    self.assertEqual(assurances["semantic_entailment"], "not_checked")
                    self.assertEqual(assurances["version_validity"], "not_checked")
                    self.assertFalse(assurances["publishable"])
                self.assertIn("未经语义审校的草稿", check.render(result))
                self.assertIn("原文核对通过", check.render(result))
        del self.claim["statement"]
        self.assertEqual(self.validate()["outcome"], "passed")

    def test_accepted_status_still_does_not_certify_semantic_or_version(self):
        self.update_fixture("UPDATE finding SET status='accepted' WHERE id=1")
        self.canonical["hits"][0].update(status="accepted", status_label="已审定")
        result = self.validate()
        self.assertFalse(result["assurance"]["publishable"])
        self.assertEqual(result["assurance"]["semantic_entailment"], "not_checked")
        self.assertEqual(result["assurance"]["version_validity"], "not_checked")

    def test_query_partial_and_other_outcomes_remain_visible(self):
        for outcome in ("partial", "no_match", "unsupported_scope", "needs_clarification"):
            with self.subTest(outcome=outcome):
                self.canonical["outcome"] = outcome
                result = self.validate()
                self.assertEqual(result["query_outcome"], outcome)
                self.assertIn(f"查询覆盖结果：{outcome}", check.render(result))
                self.assertIn(f"查询 {outcome}", check.trace_text(result))
        # 通过核对的提交摘录与查询覆盖是两个独立状态。
        self.assertEqual(result["outcome"], "passed")

    def test_gaps_use_trusted_sentence_and_status_notice_is_separate(self):
        sentence = "该法域尚未按此问题检索，不代表没有相关规定。"
        self.canonical["gaps"] = [{"question_id": "q1", "jurisdiction_name": "越南", "sentence": sentence}]
        self.query["gaps"] = [{"sentence": "FAKE_GAP"}]
        result = self.validate()
        text = check.render(result)
        self.assertIn(sentence, text)
        self.assertNotIn("FAKE_GAP", text)
        self.assertIn("## 审核状态说明", text)
        self.assertIn("draft", text)
        self.assertIn("rejected", text)
        self.assertIn("## 材料空白", text)

    def test_fake_cases_cannot_enter_output_even_without_claims(self):
        self.query["cases"] = [{"summary": "FAKE_CASE", "title": "FAKE_CASE"}]
        self.canonical["cases"] = []
        result = self.validate([])
        self.assertEqual(result["cases"], [])
        self.assertNotIn("FAKE_CASE", check.render(result))
        self.assertNotIn("FAKE_CASE", json.dumps(result))

    def test_canonical_clarifications_survive_no_claims_and_render(self):
        self.canonical.update(outcome="needs_clarification", questions=[], hits=[], cases=[],
                              clarifications=[copy.deepcopy(self.clarification)])
        result = self.validate([])
        self.assertEqual(result["outcome"], "no_claims")
        self.assertEqual(result["query_outcome"], "needs_clarification")
        self.assertEqual(result["clarifications"], self.canonical["clarifications"])
        self.assertEqual(result["extracts"], [])
        self.assertEqual(result["assurance"]["source_integrity"], "not_checked")
        self.assertFalse(result["assurance"]["publishable"])
        text = check.render(result)
        suggestions = text.split("## 查询细化建议", 1)[1].split("## 审核状态说明", 1)[0]
        self.assertIn("第 1 个意图：" + self.clarification["text"], suggestions)
        self.assertIn(self.clarification["reason"], suggestions)
        for key in ("question_id", "title", "question"):
            self.assertIn(self.clarification["options"][0][key], suggestions)
        self.assertIn("不是证据，也不构成法律结论", suggestions)
        self.assertNotIn("原文核对通过", text)
        coverage = json.loads(text.split("```json\n", 1)[1].split("\n```", 1)[0])
        self.assertEqual(coverage["clarifications"], self.canonical["clarifications"])

    def test_caller_forged_clarifications_are_ignored_without_claims(self):
        forged = copy.deepcopy(self.clarification)
        forged.update(text="FAKE_CLARIFICATION", reason="FAKE_CLARIFICATION")
        forged["options"] = [{"question_id": "fake", "title": "FAKE_CLARIFICATION",
                              "question": "FAKE_CLARIFICATION"}]
        self.query["clarifications"] = [forged]
        for canonical in ([], [self.clarification]):
            with self.subTest(canonical=canonical):
                self.canonical["clarifications"] = copy.deepcopy(canonical)
                result = self.validate([])
                self.assertEqual(result["clarifications"], canonical)
                self.assertNotIn("FAKE_CLARIFICATION", json.dumps(result))
                self.assertNotIn("FAKE_CLARIFICATION", check.render(result))

    def test_clarification_option_cannot_authorize_existing_database_evidence(self):
        self.canonical.update(outcome="needs_clarification", questions=[], hits=[], cases=[],
                              clarifications=[copy.deepcopy(self.clarification)])
        option = self.clarification["options"][0]
        spliced = dict(self.hit, finding_id=2, question_id=option["question_id"], provision_id="cn-law-2")
        self.query["hits"] = [spliced]
        self.query["questions"] = [{"id": option["question_id"], "title": option["title"]}]
        claim = {key: spliced[key] for key in ("finding_id", "question_id", "provision_id", "quote")}
        result = self.validate([claim])
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["blocked"][0]["code"], "not_in_query")
        self.assertEqual(result["extracts"], [])
        self.assertEqual(result["questions"], [])
        self.assertEqual(result["clarifications"], self.canonical["clarifications"])
        self.assertNotIn("原文核对通过", check.render(result))
        self.assertFalse(result["assurance"]["publishable"])

    def test_quote_exact_match_no_trim_or_substring_replacement(self):
        for quote in (" " + self.quote, self.quote + "\n", self.quote[:-1], "伪造引文"):
            with self.subTest(quote=quote):
                result = self.validate([dict(self.claim, quote=quote)])
                self.assertEqual(result["blocked"][0]["code"], "quote_mismatch")

    def test_unicode_repeated_quote_uses_saved_span(self):
        item = self.validate()["extracts"][0]
        self.assertEqual(item["start"], self.body.rfind(self.quote))
        self.assertNotEqual(item["start"], self.body.find(self.quote))
        self.assertEqual(self.body[item["start"]:item["end"]], item["quote"])
        self.assertEqual(item["body_sha256"], self.digest)

    def test_clipped_canonical_mock_cannot_pass_full_finding_check(self):
        # 模拟可信查询实现回归；canonical 来自测试 mock，不是调用方可注入的字段。
        for offset, shown in ((0, self.quote[:12]), (12, self.quote[12:]),
                              (1, self.quote[1:-1])):
            with self.subTest(offset=offset, shown=shown):
                self.canonical["hits"][0].update(
                    quote=shown, quote_start=self.start + offset,
                    quote_end=self.start + offset + len(shown),
                )
                self.claim["quote"] = shown
                result = self.validate()
                self.assertEqual(result["outcome"], "blocked")
                self.assertEqual(result["blocked"][0]["code"], "source_offsets")
                self.assertEqual(result["extracts"], [])
                self.assertFalse(result["assurance"]["publishable"])

    def test_canonical_full_quote_cannot_move_to_first_repeated_span(self):
        first = self.body.find(self.quote)
        self.canonical["hits"][0].update(quote_start=first, quote_end=first + len(self.quote))
        result = self.validate()
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["blocked"][0]["code"], "source_offsets")
        self.assertEqual(result["extracts"], [])

    def test_persisted_body_hash_tampering_blocked(self):
        self.update_fixture("UPDATE provision SET body_sha256='wrong' WHERE id='cn-law-1'")
        self.assertEqual(self.validate()["blocked"][0]["code"], "source_hash")

    def test_body_change_blocked_without_silent_relocation(self):
        self.update_fixture("UPDATE provision SET body=? WHERE id='cn-law-1'", ("变更" + self.body,))
        self.assertEqual(self.validate()["blocked"][0]["code"], "source_hash")

    def test_canonical_hash_mismatch_blocked(self):
        self.canonical["hits"][0]["body_sha256"] = "wrong"
        self.assertEqual(self.validate()["blocked"][0]["code"], "source_hash")

    def test_canonical_offset_tampering_blocked(self):
        for start, end in ((0, len(self.quote)), (True, self.end), (-1, self.end),
                           (self.start, self.end + 1), (self.start, "wrong")):
            with self.subTest(start=start, end=end):
                self.canonical["hits"][0].update(quote_start=start, quote_end=end)
                self.assertEqual(self.validate()["blocked"][0]["code"], "source_offsets")

    def test_persisted_finding_offsets_mismatch_blocked(self):
        self.update_fixture("UPDATE finding SET quote_start=0 WHERE id=1")
        self.assertEqual(self.validate()["blocked"][0]["code"], "finding_offsets")

    def test_database_association_and_status_mismatch_blocked(self):
        for column, value in (("question_id", "q2"), ("jurisdiction", "vn"),
                              ("provision_id", "cn-law-2"), ("status", "accepted")):
            with self.subTest(column=column):
                original = self.conn.execute(f"SELECT {column} FROM finding WHERE id=1").fetchone()[0]
                self.update_fixture(f"UPDATE finding SET {column}=? WHERE id=1", (value,))
                self.assertEqual(self.validate()["blocked"][0]["code"], "finding_association")
                self.update_fixture(f"UPDATE finding SET {column}=? WHERE id=1", (original,))

    def test_source_jurisdiction_must_match_finding(self):
        self.update_fixture("UPDATE instrument SET jurisdiction='vn' WHERE id='cn-law'")
        self.assertEqual(self.validate()["blocked"][0]["code"], "finding_association")

    def test_missing_finding_blocked(self):
        self.update_fixture("DELETE FROM finding WHERE id=1")
        self.assertEqual(self.validate()["blocked"][0]["code"], "finding_association")

    def test_rejected_source_never_kept(self):
        self.update_fixture("UPDATE finding SET status='rejected' WHERE id=1")
        self.canonical["hits"][0].update(status="rejected", status_label="已拒绝")
        result = self.validate()
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["blocked"][0]["code"], "rejected")
        self.assertIn("rejected", check.render(result))

    def test_accepted_only_replayed_and_draft_not_kept(self):
        self.request["accepted_only"] = True
        self.query["request"] = dict(self.request)
        self.canonical["request"] = dict(self.request)
        # 即使可信 API 错误地返回 draft，数据库状态防线仍会阻挡。
        result = self.validate()
        self.assertTrue(self.run_query.call_args.kwargs["accepted_only"])
        self.assertEqual(result["blocked"][0]["code"], "not_accepted")
        self.canonical["hits"] = []
        result = self.validate()
        self.assertEqual(result["outcome"], "blocked")
        self.assertIn("draft", " ".join(result["notices"]))

    def test_ambiguous_finding_requires_id(self):
        self.canonical["hits"].append(dict(self.hit, finding_id=3))
        self.update_fixture("INSERT INTO finding SELECT 3, question_id, provision_id, jurisdiction, status, quote, quote_start, quote_end FROM finding WHERE id=1")
        self.assertEqual(self.validate()["blocked"][0]["code"], "ambiguous_finding")
        self.claim["finding_id"] = 3
        self.assertEqual(self.validate()["outcome"], "passed")

    def test_bad_canonical_protocol_is_error(self):
        for key in ("outcome", "request", "questions", "hits", "gaps", "cases", "trace", "intents", "scope", "clarifications",
                    "scope_coverage", "overviews", "material_coverage", "task_coverage", "pagination"):
            with self.subTest(key=key):
                original = self.canonical.pop(key)
                with self.assertRaises(check.CheckError):
                    self.validate()
                self.canonical[key] = original
        self.canonical["status"] = "error"
        with self.assertRaises(check.CheckError):
            self.validate()

    def test_malformed_canonical_clarifications_are_protocol_errors(self):
        rows = [None, {}, dict(self.clarification, intent_index=True),
                dict(self.clarification, text=1), dict(self.clarification, reason=None),
                dict(self.clarification, options={})]
        rows.extend(dict(self.clarification, options=[option]) for option in (
            None, {}, {"question_id": "q2", "title": "公司住所"},
            {"question_id": 2, "title": "公司住所", "question": "公司住所如何确定？"},
            {"question_id": "q2", "title": None, "question": "公司住所如何确定？"},
            {"question_id": "q2", "title": "公司住所", "question": 1},
        ))
        for clarifications in (None, {}, "options", *([row] for row in rows)):
            with self.subTest(clarifications=clarifications), self.assertRaises(check.CheckError):
                self.canonical["clarifications"] = clarifications
                self.validate([])

    def test_canonical_query_cannot_exceed_requested_byte_budget(self):
        self.query["request"]["byte_budget"] = 10
        with self.assertRaisesRegex(check.CheckError, "byte_budget"):
            self.validate()

    def test_pagination_params_and_case_toggle_replayed_without_caller_authority(self):
        self.query["request"].update(max_hits=2, byte_budget=32000, cursor="trusted-page-token", include_cases=False)
        result = self.validate()
        kwargs = self.run_query.call_args.kwargs
        self.assertEqual(kwargs["max_hits"], 2)
        self.assertEqual(kwargs["byte_budget"], 32000)
        self.assertEqual(kwargs["cursor"], "trusted-page-token")
        self.assertFalse(kwargs["include_cases"])
        self.assertEqual(result["pagination"], self.canonical["pagination"])
        self.assertEqual(result["task_coverage"], self.canonical["task_coverage"])

    def test_missing_run_query_api_is_explicit_error(self):
        with mock.patch.object(check.query_api, "run_query", None):
            with self.assertRaisesRegex(check.CheckError, "run_query API"):
                self.validate()


class OverviewTest(Fixture):
    """总览只传递可信目录与完整检索计数，不扩大当前页摘录授权。"""
    def setUp(self):
        super().setUp()
        self.scope_row = {
            "jurisdiction": "cn", "jurisdiction_name": "中国", "question_flow_supported": True,
            "raw_instrument_count": 2, "raw_provision_count": 20, "stored_extract_count": 12,
            "status": "question_flow_supported", "sentence": "中国支持问题流程。",
        }
        self.coverage = {
            "jurisdiction": "cn", "jurisdiction_name": "中国", "status": "materials_available",
            "hit_count": 9, "sentence": "完整检索有九条研究材料，尚须逐条核对来源。",
        }
        self.dimension = {
            "question_id": "q1", "title": "公司权利维度", "question": "公司如何享有权利？",
            "coverage": [copy.deepcopy(self.coverage), {
                "jurisdiction": "vn", "jurisdiction_name": "越南", "status": "unsupported_scope",
                "hit_count": 0, "sentence": "越南仅存有原始材料，未支持问题流程。",
            }],
        }
        self.overview = {
            "intent_index": 0, "text": "公司法研究总览", "topic": "company", "title": "公司法目录",
            "dimensions": [copy.deepcopy(self.dimension), {
                "question_id": "q2", "title": "公司住所维度", "question": "公司住所如何确定？",
                "coverage": [dict(self.coverage, status="no_materials", hit_count=0,
                                  sentence="中国公司住所维度暂未检索到材料，不代表没有规定。")],
            }],
        }
        self.canonical["scope_coverage"] = [copy.deepcopy(self.scope_row),
            dict(self.scope_row, jurisdiction="vn", jurisdiction_name="越南", question_flow_supported=False,
                 status="raw_only", sentence="越南仅有原始存储，不能按问题检索。"),
            dict(self.scope_row, jurisdiction="xx", jurisdiction_name="未收录法域", question_flow_supported=False,
                 raw_instrument_count=0, raw_provision_count=0, stored_extract_count=0,
                 status="not_collected", sentence="该法域尚未收录，不能据此断言没有规定。"),
            dict(self.scope_row, jurisdiction="kr", jurisdiction_name="韩国",
                 status="question_flow_unavailable", sentence="韩国问题流程暂不可用。"),
        ]
        self.canonical["overviews"] = [copy.deepcopy(self.overview)]

    def coverage_json(self, result):
        text = check.render(result)
        return json.loads(text.split("```json\n", 1)[1].split("\n```", 1)[0])

    def test_valid_overview_without_claims_preserves_unverified_metadata(self):
        self.canonical.update(outcome="partial", questions=[], hits=[], cases=[])
        result = self.validate([])
        self.assertEqual(result["outcome"], "no_claims")
        self.assertEqual(result["counts"], {"submitted": 0, "kept": 0, "blocked": 0})
        self.assertEqual(result["extracts"], [])
        self.assertEqual(result["assurance"]["source_integrity"], "not_checked")
        self.assertFalse(result["assurance"]["complete_legal_answer"])
        self.assertFalse(result["assurance"]["publishable"])
        for key in ("scope_coverage", "overviews"):
            self.assertEqual(result[key], self.canonical[key])
            self.assertEqual(self.coverage_json(result)[key], self.canonical[key])
        self.assertNotIn("原文核对通过", check.render(result))

    def test_render_reports_scope_blocks_before_dimensions_and_extracts(self):
        result = self.validate()
        text = check.render(result)
        scope = text.split("## 法域覆盖与阻塞", 1)[1].split("## 固定目录研究总览", 1)[0]
        for status in ("raw_only", "not_collected", "question_flow_unavailable"):
            self.assertIn("法域阻塞 [" + status + "]", scope)
            self.assertLess(scope.index("[" + status + "]"), scope.index("[question_flow_supported]"))
        self.assertIn("存储计数：法律 2，条文 20，摘录 12", scope)
        self.assertIn("不表示来源已核验或有可用材料", scope)
        overview = text.split("## 固定目录研究总览", 1)[1].split("### 可信问题", 1)[0]
        self.assertIn("固定目录研究维度，不是完整法律答案", overview)
        self.assertIn("不是当前页数量", overview)
        self.assertIn("完整检索材料数：9", overview)
        self.assertIn("材料缺口 [no_materials]；完整检索材料数：0", overview)
        self.assertIn("法域不支持 [unsupported_scope]；完整检索材料数：0", overview)
        for dimension in self.overview["dimensions"]:
            for key in ("question_id", "title", "question"):
                self.assertIn(dimension[key], overview)
            for coverage in dimension["coverage"]:
                self.assertIn(coverage["sentence"], overview)
        self.assertLess(text.index("## 法域覆盖与阻塞"), text.index("## 固定目录研究总览"))
        self.assertLess(text.index("## 固定目录研究总览"), text.index("原文核对通过"))
        self.assertNotIn(self.claim["statement"], text)
        self.assertNotIn(self.claim["statement"], json.dumps(result, ensure_ascii=False))

    def test_overview_does_not_prevent_real_current_page_claim(self):
        result = self.validate()
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(result["extracts"][0]["hit"], self.hit)
        self.assertEqual(result["assurance"]["source_integrity"], "passed")
        self.assertFalse(result["assurance"]["publishable"])

    def test_overview_counts_cannot_bypass_database_source_validation(self):
        self.update_fixture("UPDATE provision SET body_sha256='wrong' WHERE id='cn-law-1'")
        result = self.validate()
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["blocked"][0]["code"], "source_hash")
        self.assertEqual(result["extracts"], [])
        self.assertEqual(result["overviews"], self.canonical["overviews"])

    def test_caller_forged_overview_and_counts_are_ignored(self):
        forged = copy.deepcopy(self.overview)
        forged.update(text="FAKE_OVERVIEW", title="FAKE_OVERVIEW", topic="FAKE_OVERVIEW")
        forged["dimensions"][0]["coverage"][0].update(hit_count=999999, sentence="FAKE_OVERVIEW")
        scope = dict(self.scope_row, stored_extract_count=999999, sentence="FAKE_OVERVIEW")
        for canonical_rows in (True, False):
            for claims in ([], [self.claim]):
                with self.subTest(canonical_rows=canonical_rows, claims=claims):
                    if not canonical_rows:
                        self.canonical.update(scope_coverage=[], overviews=[])
                    self.query.update(scope_coverage=[scope], overviews=[forged])
                    result = self.validate(claims)
                    for key in ("scope_coverage", "overviews"):
                        self.assertEqual(result[key], self.canonical[key])
                        self.assertEqual(self.coverage_json(result)[key], self.canonical[key])
                    self.assertNotIn("FAKE_OVERVIEW", json.dumps(result))
                    self.assertNotIn("999999", check.render(result))
        # 调用方的新字段即使不符合协议也不影响可信重查。
        self.query.update(scope_coverage="FAKE_OVERVIEW", overviews=None)
        self.assertEqual(self.validate()["outcome"], "passed")

    def test_forged_directory_dimension_cannot_authorize_database_evidence(self):
        self.canonical["overviews"][0]["dimensions"] = [copy.deepcopy(self.dimension)]
        self.query["overviews"] = [copy.deepcopy(self.overview)]
        foreign = dict(self.hit, finding_id=2, question_id="q2", provision_id="cn-law-2")
        self.query["hits"].append(foreign)
        self.query["questions"].append({"id": "q2", "title": "伪造目录维度"})
        claim = {key: foreign[key] for key in ("finding_id", "question_id", "provision_id", "quote")}
        with mock.patch.object(check, "source_error", wraps=check.source_error) as source:
            result = self.validate([claim])
        source.assert_not_called()
        self.assertEqual(result["blocked"][0]["code"], "not_in_query")
        self.assertEqual(result["extracts"], [])

    def test_canonical_directory_dimension_alone_cannot_authorize_evidence(self):
        foreign = dict(self.hit, finding_id=2, question_id="q2", provision_id="cn-law-2")
        claim = {key: foreign[key] for key in ("finding_id", "question_id", "provision_id", "quote")}
        self.canonical["overviews"][0]["dimensions"][1]["coverage"][0].update(
            status="materials_available", hit_count=5, sentence="该维度完整检索有五条材料。")
        for listed_question in (False, True):
            with self.subTest(listed_question=listed_question):
                if listed_question:
                    self.canonical["questions"].append({"id": "q2", "title": "可信目录问题"})
                result = self.validate([claim])
                self.assertEqual(result["outcome"], "blocked")
                self.assertEqual(result["blocked"][0]["code"], "not_in_query")
                self.assertEqual(result["extracts"], [])

    def test_full_retrieval_counts_do_not_authorize_another_page_hit(self):
        self.update_fixture("INSERT INTO finding VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (3, "q1", "cn-law-2", "cn", "draft", self.quote, self.start, self.end))
        other_page = dict(self.hit, finding_id=3, provision_id="cn-law-2")
        self.query["hits"].append(other_page)
        self.canonical["pagination"].update(remaining_count=8, truncated=True, next_cursor="another-page")
        claim = {key: other_page[key] for key in ("finding_id", "question_id", "provision_id", "quote")}
        result = self.validate([self.claim, claim])
        self.assertEqual(result["counts"], {"submitted": 2, "kept": 1, "blocked": 1})
        self.assertEqual(result["blocked"][0]["code"], "not_in_query")
        self.assertEqual(result["extracts"][0]["hit"], self.hit)
        self.assertEqual(result["overviews"][0]["dimensions"][0]["coverage"][0]["hit_count"], 9)
        self.assertEqual(result["pagination"], self.canonical["pagination"])

    def test_canonical_new_top_level_fields_must_be_arrays(self):
        for key in ("scope_coverage", "overviews"):
            original = self.canonical[key]
            for value in (None, {}, "rows", 1, True, (), [None], [[]], ["row"]):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(check.CheckError, key):
                    self.canonical[key] = value
                    self.validate([])
            self.canonical[key] = original

    def assert_bad_records(self, top_key, valid, invalid_fields, path=()):
        rows = [None, {}, [], "row"]
        for key in valid:
            missing = copy.deepcopy(valid)
            del missing[key]
            rows.append(missing)
        for key, values in invalid_fields.items():
            rows.extend(dict(valid, **{key: value}) for value in values)
        original = copy.deepcopy(self.canonical[top_key])
        for row in rows:
            with self.subTest(top_key=top_key, path=path, row=row), self.assertRaisesRegex(check.CheckError, top_key):
                self.canonical[top_key] = copy.deepcopy(original)
                container = self.canonical[top_key]
                for key in path:
                    container = container[key]
                container[:] = [row]
                self.validate([])
        self.canonical[top_key] = original

    def test_malformed_canonical_scope_records_rejected(self):
        invalid = {key: (None, 1, False, [], {}) for key in ("jurisdiction", "jurisdiction_name", "sentence")}
        invalid["question_flow_supported"] = (None, 0, 1, "true", [], {})
        for key in ("raw_instrument_count", "raw_provision_count", "stored_extract_count"):
            invalid[key] = (None, -1, True, False, 1.0, "1", [], {})
        invalid["status"] = (None, 1, [], {}, "materials_available", "unknown")
        self.assert_bad_records("scope_coverage", self.scope_row, invalid)

    def test_malformed_canonical_overview_records_rejected(self):
        invalid = {key: (None, 1, False, [], {}) for key in ("text", "topic", "title")}
        invalid["intent_index"] = (None, -1, True, False, 0.0, "0", [], {})
        invalid["dimensions"] = (None, {}, "dimensions", (), 1, False)
        self.assert_bad_records("overviews", self.overview, invalid)

    def test_malformed_canonical_dimension_records_rejected(self):
        invalid = {key: (None, 1, False, [], {}) for key in ("question_id", "title", "question")}
        invalid["coverage"] = (None, {}, "coverage", (), 1, False)
        self.assert_bad_records("overviews", self.dimension, invalid, (0, "dimensions"))

    def test_malformed_canonical_dimension_coverage_records_rejected(self):
        invalid = {key: (None, 1, False, [], {}) for key in ("jurisdiction", "jurisdiction_name", "sentence")}
        invalid["hit_count"] = (None, -1, True, False, 1.0, "1", [], {})
        invalid["status"] = (None, 1, [], {}, "question_flow_supported", "unknown")
        self.assert_bad_records("overviews", self.coverage, invalid, (0, "dimensions", 0, "coverage"))

    def test_empty_nested_arrays_and_zero_counts_are_valid(self):
        self.canonical["scope_coverage"] = [dict(self.scope_row, raw_instrument_count=0,
                                               raw_provision_count=0, stored_extract_count=0)]
        for dimensions in ([], [dict(self.dimension, coverage=[])],
                           [dict(self.dimension, coverage=[dict(self.coverage, status="no_materials", hit_count=0)])]):
            with self.subTest(dimensions=dimensions):
                self.canonical["overviews"] = [dict(self.overview, dimensions=dimensions)]
                self.assertEqual(self.validate([])["outcome"], "no_claims")

    def test_cli_overview_without_claims_is_not_verified_success(self):
        self.canonical.update(questions=[], hits=[], cases=[])
        bundle = json.dumps({"query": self.query, "claims": []}, ensure_ascii=False)
        code, stdout, stderr = self.cli(["--bundle", "-", "--format=json"], bundle)
        result = json.loads(stdout)
        self.assertEqual(code, 2)
        self.assertEqual(result["outcome"], "no_claims")
        self.assertEqual(result["overviews"], self.canonical["overviews"])
        self.assertEqual(result["scope_coverage"], self.canonical["scope_coverage"])
        self.assertIn("no_claims", stderr)

    def test_cli_invalid_canonical_overview_is_protocol_error(self):
        self.canonical["overviews"][0]["dimensions"][0]["coverage"][0]["hit_count"] = True
        bundle = json.dumps({"query": self.query, "claims": []}, ensure_ascii=False)
        code, stdout, stderr = self.cli(["--bundle", "-", "--format=json"], bundle)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["status"], "error")
        self.assertIn("overviews.dimensions.coverage", stderr)


class CliTest(Fixture):
    def bundle(self, claims=None):
        return json.dumps({"query": self.query, "draft": {"claims": [self.claim] if claims is None else claims}}, ensure_ascii=False)

    def test_default_markdown_stdout_and_trusted_trace_stderr(self):
        code, stdout, stderr = self.cli(["--bundle", "-"], self.bundle())
        self.assertEqual(code, 0)
        self.assertTrue(stdout.startswith("## 来源摘录核对"))
        self.assertIn("passed", stdout)
        self.assertIn("可信检索过程", stderr)
        self.assertNotIn("可信检索过程", stdout)
        self.assertNotIn(self.claim["statement"], stdout)

    def test_json_stdout_is_single_document_with_separate_trace(self):
        self.canonical["outcome"] = "partial"
        code, stdout, stderr = self.cli(["--bundle", "-", "--format", "json"], self.bundle())
        result = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(result["query_outcome"], "partial")
        self.assertIn("可信检索过程", stderr)
        self.assertFalse(result["assurance"]["publishable"])

    def test_partial_exit_two(self):
        code, stdout, _ = self.cli(["--bundle", "-", "--format=json"],
                                   self.bundle([self.claim, dict(self.claim, question_id="wrong")]))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stdout)["outcome"], "partial")

    def test_all_blocked_exit_two_and_reasons_visible(self):
        bad = dict(self.claim)
        del bad["question_id"]
        code, stdout, stderr = self.cli(["--bundle", "-"], self.bundle([bad]))
        self.assertEqual(code, 2)
        self.assertIn("blocked", stdout)
        self.assertIn("invalid_question_id", stdout)
        self.assertIn("invalid_question_id", stderr)

    def test_no_claims_exit_two_not_blank_success(self):
        code, stdout, stderr = self.cli(["--bundle", "-", "--format", "json"], self.bundle([]))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stdout)["outcome"], "no_claims")
        self.assertIn("no_claims", stderr)

    def test_no_request_json_error_exit_one(self):
        del self.query["request"]
        code, stdout, stderr = self.cli(["--bundle", "-", "--format", "json"], self.bundle())
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["status"], "error")
        self.assertIn("request", stderr)

    def test_malformed_json_error_exit_one(self):
        code, stdout, stderr = self.cli(["--bundle", "-", "--format=json"], "not JSON")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["outcome"], "error")
        self.assertTrue(stderr)

    def test_protocol_or_database_errors_exit_one(self):
        self.run_query.side_effect = sqlite3.OperationalError("只读数据库错误")
        code, stdout, stderr = self.cli(["--bundle", "-", "--format=json"], self.bundle())
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["status"], "error")
        self.assertIn("只读数据库错误", stderr)

    def test_missing_claims_is_error_not_no_claims(self):
        code, stdout, _ = self.cli(["--bundle", "-", "--format=json"], json.dumps({"query": self.query}))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["status"], "error")

    def test_argument_errors_use_exit_one(self):
        for argv in (["--format=json"], ["--query", "-", "--draft", "-", "--format=json"],
                     ["--bundle", "-", "--query", "some.json", "--format=json"],
                     ["--format=json", "--unknown"]):
            with self.subTest(argv=argv):
                code, stdout, _ = self.cli(argv)
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(stdout)["status"], "error")

    def test_wrapped_string_arguments_fenced_bom_and_loose_json(self):
        wrapped = {"functionCall": {"args": json.dumps({"params": {"query": self.query, "claims": [self.claim]}})}}
        payload = "\ufeff工具输出：\n```json\n" + json.dumps(wrapped) + "\n```\n结束"
        code, stdout, _ = self.cli(["--bundle", "-", "--format=json"], payload)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["outcome"], "passed")
        self.assertEqual(check.loads_loose('说明 {"claims": []} 尾注'), {"claims": []})

    def test_separate_query_and_draft_files_compatibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            query_file = Path(tmp) / "query.json"
            draft_file = Path(tmp) / "draft.json"
            query_file.write_text(json.dumps({"result": self.query}), encoding="utf-8")
            draft_file.write_text(json.dumps([self.claim]), encoding="utf-8")
            code, stdout, _ = self.cli(["--query", str(query_file), "--draft", str(draft_file), "--format=json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["outcome"], "passed")

    def test_ambiguous_wrappers_are_errors(self):
        payload = {"query": self.query, "result": copy.deepcopy(self.query), "claims": []}
        with self.assertRaisesRegex(check.CheckError, "多份 query"):
            check.as_query(payload)
        with self.assertRaisesRegex(check.CheckError, "多份 claims"):
            check.as_claims({"claims": [], "draft": []})

    def test_single_claim_and_nested_draft_compatibility(self):
        self.assertEqual(check.as_claims({"arguments": self.claim}), [self.claim])
        self.assertEqual(check.as_claims({"input": {"draft": {"claims": []}}}), [])


class PageReplayTest(unittest.TestCase):
    """真实共享 API + 内存库，无伪造 canonical；分页只能授权当前页材料。"""
    def setUp(self):
        from test_query import fixture
        self.conn = fixture()
        self.addCleanup(self.conn.close)
        self.text = "  中国发明专利期限？商标有效期？公司住所？火星签证多久？\n"

    def page(self, **kwargs):
        return check.query_api.run_query(self.text, conn=self.conn, include_cases=False,
                                         **({"max_hits": 1} | kwargs))

    @staticmethod
    def claim(hit):
        return {key: hit[key] for key in ("finding_id", "question_id", "provision_id", "quote")}

    def test_cross_page_hit_splicing_blocked_while_current_page_passes(self):
        first = self.page()
        second = self.page(cursor=first["pagination"]["next_cursor"])
        third = self.page(cursor=second["pagination"]["next_cursor"])
        for current, foreign in ((first, second), (second, first), (third, first)):
            with self.subTest(offset=current["pagination"]["offset"]):
                submitted = copy.deepcopy(current)
                submitted["hits"].extend(foreign["hits"])
                submitted["pagination"] = {"next_cursor": "fake", "remaining_count": 0}
                result = check.validate(submitted, [self.claim(current["hits"][0]), self.claim(foreign["hits"][0])], conn=self.conn)
                self.assertEqual(result["outcome"], "partial")
                self.assertEqual(result["counts"], {"submitted": 2, "kept": 1, "blocked": 1})
                self.assertEqual(result["blocked"][0]["code"], "not_in_query")
                for key in ("intents", "scope", "scope_coverage", "overviews", "gaps", "pagination", "material_coverage", "task_coverage"):
                    self.assertEqual(result[key], current[key])
                self.assertEqual(result["cases"], [])
                self.assertEqual(result["request"]["question"], self.text)
                self.assertFalse(result["assurance"]["complete_legal_answer"])

    def test_tampered_cursor_or_request_cannot_expand_allowed_set(self):
        first = self.page()
        second = self.page(cursor=first["pagination"]["next_cursor"])
        for change in ({"cursor": "v1.1." + "a" * 64}, {"max_hits": 2},
                       {"byte_budget": 65535}, {"accepted_only": True},
                       {"question": self.text + "背景说明。"}, {"sides": ["cn", "vn"]}):
            request = dict(second["request"], **change)
            with self.subTest(change=change), self.assertRaises(check.CheckError):
                check.validate({"request": request}, [self.claim(first["hits"][0])], conn=self.conn)

    def test_source_change_rejects_old_cursor_before_claim_validation(self):
        first = self.page()
        second = self.page(cursor=first["pagination"]["next_cursor"])
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE finding SET gloss_zh='非展示标注发生变化' WHERE provision_id='cn-q10'")
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        with self.assertRaisesRegex(check.CheckError, "来源已变化"):
            check.validate(second, [self.claim(second["hits"][0])], conn=self.conn)

    def test_strict_pages_cannot_keep_drafts_even_from_other_pages(self):
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE finding SET status='accepted' WHERE jurisdiction='cn' AND question_id IN ('q60','q64')")
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        preview = self.page(max_hits=50)
        first = self.page(accepted_only=True)
        second = self.page(accepted_only=True, cursor=first["pagination"]["next_cursor"])
        draft = next(hit for hit in preview["hits"] if hit["status"] == "draft")
        result = check.validate(second, [self.claim(second["hits"][0]), self.claim(draft), self.claim(first["hits"][0])], conn=self.conn)
        self.assertEqual(result["counts"], {"submitted": 3, "kept": 1, "blocked": 2})
        self.assertTrue(all(item["hit"]["status"] == "accepted" for item in result["extracts"]))
        self.assertTrue(all(item["code"] == "not_in_query" for item in result["blocked"]))
        self.assertFalse(result["task_coverage"]["publishable"])

    def test_too_small_replay_budget_is_explicit_error_and_keeps_input(self):
        original = self.page()
        request = dict(original["request"], byte_budget=1)
        before = copy.deepcopy(request)
        with self.assertRaisesRegex(check.CheckError, "byte_budget"):
            check.validate({"request": request}, [], conn=self.conn)
        self.assertEqual(request, before)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 1)


class RawFixture(Fixture):
    """retrieve 未交付时用 mock 协议；正文只来自测试内存库。"""
    def setUp(self):
        super().setUp()
        self.request = {
            "tool": "retrieve", "operation": "get", "question": "  中国公司权利？\n",
            "keywords": ["公司", "权利"], "sides": ["cn"], "provision_id": "cn-law-1",
            "start": self.start, "length": len(self.quote), "limit": 12, "offset": 0,
            "match": "any", "company_type": "有限责任公司", "as_of": "2025-01-01", "byte_budget": 65536,
        }
        self.hit = dict(self.hit, question_id=None, material_type="raw_provision", status="raw",
                        status_label="原文（非审定解释）", in_force_source="资料目录", cites=[])
        del self.hit["finding_id"]
        self.canonical.update(
            request=copy.deepcopy(self.request), hits=[copy.deepcopy(self.hit)], questions=[], cases=[],
            overviews=[], trace=["可信原文检索"],
            scope={"requested": ["cn"], "resolved": ["cn"], "unsupported": []},
        )
        self.query = copy.deepcopy(self.canonical)
        self.claim = {key: self.hit[key] for key in (
            "provision_id", "quote", "quote_start", "quote_end", "body_sha256",
        )}
        self.claim["statement"] = "RAW_UNREVIEWED_STATEMENT"
        self.retrieve_api = mock.Mock()
        self.retrieve_api.run_retrieval.side_effect = lambda **kwargs: copy.deepcopy(self.canonical)
        self.run_retrieval = self.retrieve_api.run_retrieval
        patch = mock.patch.dict(sys.modules, {"retrieve": self.retrieve_api})
        patch.start()
        self.addCleanup(patch.stop)

    def change_request(self, **changes):
        self.request.update(changes)
        self.query["request"] = copy.deepcopy(self.request)
        self.canonical["request"] = copy.deepcopy(self.request)


class RawValidateTest(RawFixture):
    def test_replays_every_parameter_in_same_read_only_connection(self):
        before = self.conn.total_changes
        result = self.validate(query={"request": self.request})
        mapped = {key: value for key, value in self.request.items() if key != "tool"}
        self.run_retrieval.assert_called_once_with(**mapped, conn=self.conn)
        self.run_query.assert_not_called()
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(result["counts"], {"submitted": 1, "kept": 1, "blocked": 0})
        self.assertEqual(result["extracts"][0]["hit"], self.hit)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT 1").fetchone()[0], 1)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(set(result), set(check.validate_raw(self.query, [], conn=self.conn)))

    def test_retrieval_and_source_check_share_snapshot_and_restore_external_connection(self):
        self.conn.execute("PRAGMA query_only=OFF")
        states = []
        def replay(**kwargs):
            states.append((kwargs["conn"].in_transaction, kwargs["conn"].execute("PRAGMA query_only").fetchone()[0]))
            return copy.deepcopy(self.canonical)
        self.run_retrieval.side_effect = replay
        original_source = check.raw_source_error
        def source(*args):
            states.append((args[0].in_transaction, args[0].execute("PRAGMA query_only").fetchone()[0]))
            return original_source(*args)
        with mock.patch.object(check, "raw_source_error", side_effect=source):
            self.assertEqual(self.validate()["outcome"], "passed")
        self.assertEqual(states, [(True, 1), (True, 1)])
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 0)
        self.run_retrieval.side_effect = ValueError("失败")
        with self.assertRaises(check.CheckError):
            self.validate()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 0)

    def test_request_requires_all_and_only_exact_contract_fields(self):
        for key in self.request:
            request = dict(self.request)
            del request[key]
            with self.subTest(missing=key), self.assertRaises(check.CheckError):
                self.validate(query={"request": request})
        for extra in ("source_url", "status", "scope", "accepted_only", "conn", "question_id"):
            with self.subTest(extra=extra), self.assertRaises(check.CheckError):
                self.validate(query={"request": dict(self.request, **{extra: "FORGED"})})
        self.run_retrieval.assert_not_called()
        self.run_query.assert_not_called()

    def test_strict_request_types_and_ranges(self):
        changes = [
            {"operation": "GET"}, {"operation": None}, {"question": None}, {"provision_id": " "},
            {"provision_id": 1}, {"keywords": None}, {"keywords": "公司"}, {"keywords": [1]},
            {"keywords": [" "]}, {"sides": "cn"}, {"sides": [None]}, {"sides": [" "]},
            {"match": "unknown"}, {"match": 1}, {"company_type": None}, {"as_of": 1},
            {"question": " "}, {"question": "问题" + chr(0)}, {"company_type": chr(0)}, {"as_of": chr(0)},
            {"keywords": ["词"] * 17}, {"keywords": ["词" * 201]}, {"keywords": [chr(0)]},
            {"start": 2**63}, {"length": 8001}, {"limit": 51}, {"offset": 100001}, {"byte_budget": 1048577},
        ]
        for key in ("start", "length", "limit", "offset", "byte_budget"):
            changes.extend({key: value} for value in (True, False, 1.0, "1", None, -1))
        changes.extend({key: 0} for key in ("length", "limit", "byte_budget"))
        for change in changes:
            with self.subTest(change=change), self.assertRaises(check.CheckError):
                self.validate(query={"request": dict(self.request, **change)})
        self.run_retrieval.assert_not_called()

    def test_full_question_and_null_sides_preserved_without_input_mutation(self):
        text = "  背景\U00010400。" * 300 + "中国公司权利？\n"
        self.change_request(question=text, sides=None, keywords=[], match="all", company_type="", as_of="",
                            limit=3, offset=2)
        before = copy.deepcopy(self.query)
        self.assertEqual(self.validate()["outcome"], "passed")
        self.assertEqual(self.run_retrieval.call_args.kwargs["question"], text)
        self.assertIsNone(self.run_retrieval.call_args.kwargs["sides"])
        self.assertEqual(self.run_retrieval.call_args.kwargs["keywords"], [])
        self.assertEqual(self.query, before)

    def test_caller_hits_sources_status_labels_metadata_and_scope_ignored(self):
        self.query.update({key: "RAW_FORGED" for key in self.query if key != "request"})
        self.query["hits"] = [dict(self.hit, provision_id="cn-law-2", jurisdiction="vn", status="accepted",
                                   quote="RAW_FORGED", source_url="RAW_FORGED", body_sha256="RAW_FORGED")]
        self.claim.update(status="accepted", status_label="RAW_FORGED", jurisdiction="vn",
                          source_url="RAW_FORGED", instrument="RAW_FORGED", scope={"resolved": ["vn"]})
        result = self.validate()
        self.assertEqual(result["extracts"][0]["hit"], self.hit)
        for key in ("request", "questions", "gaps", "cases", "trace", "intents", "clarifications", "scope",
                    "scope_coverage", "overviews", "material_coverage", "task_coverage", "pagination"):
            self.assertEqual(result[key], self.canonical[key])
        self.assertNotIn("RAW_FORGED", json.dumps(result))
        self.assertNotIn("RAW_FORGED", check.render(result))
        self.assertNotIn("RAW_FORGED", check.trace_text(result))

    def test_all_raw_claim_fields_required(self):
        for key in ("provision_id", "quote", "quote_start", "quote_end", "body_sha256"):
            claim = dict(self.claim)
            del claim[key]
            with self.subTest(missing=key):
                result = self.validate([claim])
                self.assertEqual(result["outcome"], "blocked")
                self.assertEqual(result["extracts"], [])
        claims = [None, [], "quote", dict(self.claim, provision_id=""), dict(self.claim, quote=" "),
                  dict(self.claim, body_sha256=None), dict(self.claim, quote_start=True),
                  dict(self.claim, quote_end=1.0), dict(self.claim, quote_start=-1),
                  dict(self.claim, quote_end=self.start), dict(self.claim, statement={})]
        self.assertEqual(self.validate(claims)["counts"]["blocked"], len(claims))
        for claims in (None, {}, "claims"):
            with self.subTest(claims=claims), self.assertRaises(check.CheckError):
                check.validate(self.query, claims, conn=self.conn)

    def test_statement_omitted_and_raw_never_accepted_interpretation(self):
        result = self.validate()
        self.assertNotIn(self.claim["statement"], json.dumps(result))
        self.assertNotIn(self.claim["statement"], check.render(result))
        self.assertNotIn(self.claim["statement"], check.trace_text(result))
        self.assertEqual(result["extracts"][0]["hit"]["status"], "raw")
        self.assertEqual(result["extracts"][0]["hit"]["material_type"], "raw_provision")
        self.assertNotIn("finding_id", result["extracts"][0]["hit"])
        for value in (result["assurance"], result["extracts"][0]["assurance"]):
            self.assertEqual(value["source_integrity"], "passed")
            for key in ("semantic_entailment", "version_validity", "conditions_and_exceptions"):
                self.assertEqual(value[key], "not_checked")
            self.assertFalse(value["publishable"])
            self.assertFalse(value["complete_legal_answer"])
        del self.claim["statement"]
        self.claim["question_id"] = None
        self.assertEqual(self.validate()["outcome"], "passed")
        for change in ({"question_id": "q1"}, {"finding_id": 1}, {"finding_id": None}):
            with self.subTest(change=change):
                self.assertEqual(self.validate([dict(self.claim, **change)])["blocked"][0]["code"], "invalid_association")

    def test_quote_window_hash_and_coordinates_must_equal_complete_get(self):
        variants = [
            {"quote": " " + self.quote}, {"quote": self.quote + "\n"}, {"quote": self.quote[:-1]},
            {"quote": self.quote[1:], "quote_start": self.start + 1},
            {"quote": self.body, "quote_start": 0, "quote_end": len(self.body)},
            {"body_sha256": "0" * 64}, {"quote_end": self.end + 1},
            {"quote_start": self.body.find(self.quote), "quote_end": self.body.find(self.quote) + len(self.quote)},
        ]
        for change in variants:
            with self.subTest(change=change):
                result = self.validate([dict(self.claim, **change)])
                self.assertEqual(result["blocked"][0]["code"], "window_mismatch")
                self.assertEqual(result["extracts"], [])

    def test_unicode_repeated_quote_keeps_requested_second_window(self):
        item = self.validate()["extracts"][0]
        self.assertNotEqual(item["start"], self.body.find(self.quote))
        self.assertEqual(item["start"], self.body.rfind(self.quote))
        self.assertEqual(self.body[item["start"]:item["end"]], item["quote"])
        self.assertEqual(item["body_sha256"], hashlib.sha256(self.body.encode("utf-8")).hexdigest())
        self.change_request(start=0, length=2)
        self.canonical["hits"][0].update(quote=self.body[:2], quote_start=0, quote_end=2)
        self.claim.update(quote=self.body[:2], quote_start=0, quote_end=2)
        self.assertEqual(self.validate()["extracts"][0]["quote"], "序\U00010400")

    def test_whitespace_raw_window_is_preserved_exactly(self):
        start = self.body.index("\n")
        self.change_request(start=start, length=1)
        self.canonical["hits"][0].update(quote="\n", quote_start=start, quote_end=start + 1)
        self.claim.update(quote="\n", quote_start=start, quote_end=start + 1)
        self.assertEqual(self.validate()["extracts"][0]["quote"], "\n")
        self.assertEqual(self.validate([dict(self.claim, quote="")])["outcome"], "blocked")

    def test_request_window_length_can_end_at_body_end_without_relocation(self):
        self.change_request(length=2000)
        self.canonical["hits"][0].update(quote=self.body[self.start:], quote_end=len(self.body))
        self.claim.update(quote=self.body[self.start:], quote_end=len(self.body))
        self.assertEqual(self.validate()["outcome"], "passed")
        self.change_request(start=len(self.body))
        self.assertEqual(self.validate()["blocked"][0]["code"], "source_offsets")

    def test_cross_provision_or_caller_scope_cannot_authorize_other_material(self):
        foreign = dict(self.hit, provision_id="cn-law-2")
        self.query["hits"].append(foreign)
        claim = dict(self.claim, provision_id="cn-law-2")
        result = self.validate([self.claim, claim])
        self.assertEqual(result["counts"], {"submitted": 2, "kept": 1, "blocked": 1})
        self.assertEqual(result["blocked"][0]["code"], "not_in_query")
        self.change_request(sides=["vn"])
        self.query["scope"] = {"resolved": ["cn"]}
        self.assertEqual(self.validate()["blocked"][0]["code"], "source_scope")
        self.change_request(sides=None)
        self.canonical["scope"] = {"resolved": ["vn"]}
        self.assertEqual(self.validate()["blocked"][0]["code"], "source_scope")

    def test_canonical_get_cannot_substitute_another_window_even_with_matching_claim(self):
        for start, quote in ((self.body.find(self.quote), self.quote), (self.start, self.quote[:-1]),
                             (self.start + 1, self.quote[1:])):
            with self.subTest(start=start, quote=quote):
                self.canonical["hits"][0].update(quote=quote, quote_start=start, quote_end=start + len(quote))
                claim = dict(self.claim, quote=quote, quote_start=start, quote_end=start + len(quote))
                self.assertEqual(self.validate([claim])["blocked"][0]["code"], "source_offsets")

    def test_source_hash_or_association_regressions_blocked(self):
        for sql, params, code in (
            ("UPDATE provision SET body_sha256='wrong' WHERE id='cn-law-1'", (), "source_hash"),
            ("UPDATE provision SET body=? WHERE id='cn-law-1'", ("变更" + self.body,), "source_hash"),
            ("UPDATE instrument SET jurisdiction='vn' WHERE id='cn-law'", (), "source_association"),
            ("DELETE FROM provision WHERE id='cn-law-1'", (), "source_association"),
        ):
            with self.subTest(sql=sql):
                self.update_fixture(sql, params)
                self.assertEqual(self.validate()["blocked"][0]["code"], code)
                self.update_fixture("INSERT OR REPLACE INTO provision VALUES (?, ?, ?, ?)",
                                    ("cn-law-1", "cn-law", self.body, self.digest))
                self.update_fixture("UPDATE instrument SET jurisdiction='cn' WHERE id='cn-law'")
        self.canonical["hits"][0]["body_sha256"] = "wrong"
        self.claim["body_sha256"] = "wrong"
        self.assertEqual(self.validate()["blocked"][0]["code"], "source_hash")
        self.canonical["hits"][0].update(body_sha256=self.digest, provision_id="cn-law-2")
        self.claim.update(body_sha256=self.digest, provision_id="cn-law-2")
        self.assertEqual(self.validate()["blocked"][0]["code"], "source_association")

    def test_get_does_not_require_or_reinterpret_annotation(self):
        self.update_fixture("DELETE FROM finding")
        with mock.patch.object(check, "source_error", wraps=check.source_error) as source:
            self.assertEqual(self.validate()["outcome"], "passed")
        source.assert_not_called()

    def test_catalog_search_cannot_impersonate_evidence_even_with_empty_claims(self):
        for operation in ("catalog", "search"):
            for claims in ([], [self.claim]):
                with self.subTest(operation=operation, claims=claims), self.assertRaisesRegex(check.CheckError, "catalog/search"):
                    self.validate(claims, query={"request": dict(self.request, operation=operation), "hits": [self.hit]})
        self.run_retrieval.assert_not_called()
        self.run_query.assert_not_called()

    def test_empty_claims_and_no_get_hits_do_not_certify_source(self):
        for claims, outcome in (([], "no_claims"), ([self.claim], "blocked")):
            self.canonical["hits"] = []
            self.canonical["outcome"] = "no_match"
            result = self.validate(claims)
            self.assertEqual(result["outcome"], outcome)
            self.assertEqual(result["query_outcome"], "no_match")
            self.assertEqual(result["extracts"], [])
            self.assertEqual(result["assurance"]["source_integrity"], "not_checked")
            self.assertNotIn("原文核对通过", check.render(result))
        self.canonical["hits"] = [copy.deepcopy(self.hit)]
        self.assertEqual(self.validate([])["counts"], {"submitted": 0, "kept": 0, "blocked": 0})

    def test_bad_canonical_result_request_budget_and_raw_protocol_fail_closed(self):
        original = copy.deepcopy(self.canonical)
        for key in original:
            with self.subTest(missing=key), self.assertRaises(check.CheckError):
                self.canonical = copy.deepcopy(original)
                del self.canonical[key]
                self.validate()
        for change in ({"status": "error"}, {"hits": [self.hit, self.hit]}, {"trace": [{}]},
                       {"scope": []}, {"questions": None}, {"pagination": None}):
            with self.subTest(change=change), self.assertRaises(check.CheckError):
                self.canonical = dict(original, **change)
                self.validate()
        for change in ({"status": "accepted"}, {"status_label": "已审定"}, {"question_id": "q1"},
                       {"material_type": "annotated"}, {"cites": [{"url": "fake"}]}, {"source_url": None}):
            with self.subTest(hit=change), self.assertRaises(check.CheckError):
                self.canonical = dict(original, hits=[dict(self.hit, **change)])
                self.validate()
        self.canonical = copy.deepcopy(original)
        self.canonical["request"]["start"] = 0
        with self.assertRaisesRegex(check.CheckError, "request"):
            self.validate()
        self.canonical = copy.deepcopy(original)
        self.change_request(byte_budget=1)
        with self.assertRaisesRegex(check.CheckError, "byte_budget"):
            self.validate()

    def test_missing_retrieval_api_and_replay_errors_are_explicit(self):
        self.retrieve_api.run_retrieval = None
        with self.assertRaisesRegex(check.CheckError, "run_retrieval API"):
            self.validate()
        self.retrieve_api.run_retrieval = self.run_retrieval
        self.run_retrieval.side_effect = ValueError("原文范围无效")
        with self.assertRaisesRegex(check.CheckError, "原文范围无效"):
            self.validate()

    def test_render_null_question_id_raw_title_and_us_scope_not_full_research_block(self):
        self.update_fixture("UPDATE instrument SET jurisdiction='us' WHERE id='cn-law'")
        self.change_request(sides=["us"])
        self.canonical["hits"][0].update(jurisdiction="us", jurisdiction_name="美国")
        self.canonical["scope"] = {"requested": ["us"], "resolved": ["us"], "unsupported": []}
        self.canonical["scope_coverage"] = [{
            "jurisdiction": "us", "jurisdiction_name": "美国", "question_flow_supported": False,
            "raw_instrument_count": 1, "raw_provision_count": 2, "stored_extract_count": 0,
            "status": "raw_only", "sentence": "美国原文可检索；尚无审定解释。",
        }]
        result = self.validate()
        text = check.render(result)
        self.assertIn("### 原文窗口（非审定解释）", text)
        self.assertNotIn("### None", text)
        self.assertIn("美国（us）：原文可查询（非审定解释） [raw_only]", text)
        self.assertNotIn("法域阻塞 [raw_only]", text)
        self.assertIn("不是 accepted 解释", text)
        self.assertIn(self.quote, text)
        self.assertIn(self.hit["source_url"], text)
        self.assertNotIn(self.claim["statement"], text)
        self.canonical["scope_coverage"][0].update(raw_flow_supported=True, raw_provision_count=None,
                                                     stored_extract_count=None, counts_status="provisions_and_extracts_not_counted")
        text = check.render(self.validate())
        self.assertIn("美国（us）：原文可查询", text)
        self.assertIn("条文 未统计，摘录 未统计", text)
        self.assertNotIn("条文 None", text)


class RawCliTest(RawFixture):
    def bundle(self, claims=None):
        return json.dumps({"query": self.query, "claims": [self.claim] if claims is None else claims}, ensure_ascii=False)

    def test_markdown_window_title_statement_omission_and_trusted_trace(self):
        code, stdout, stderr = self.cli(["--bundle", "-"], self.bundle())
        self.assertEqual(code, 0)
        self.assertIn("### 原文窗口（非审定解释）", stdout)
        self.assertIn("原文核对通过", stdout)
        self.assertIn("不是 accepted 解释", stdout)
        self.assertIn("可信原文检索", stderr)
        self.assertNotIn("可信原文检索", stdout)
        self.assertNotIn(self.claim["statement"], stdout + stderr)

    def test_json_keeps_raw_window_and_independent_assurances(self):
        code, stdout, stderr = self.cli(["--bundle", "-", "--format=json"], self.bundle())
        result = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(result["extracts"][0]["hit"], self.hit)
        self.assertIsNone(result["extracts"][0]["hit"]["question_id"])
        self.assertFalse(result["assurance"]["publishable"])
        self.assertIn("可信原文检索", stderr)
        self.assertNotIn(self.claim["statement"], stdout + stderr)

    def test_no_claims_is_not_verified_cli_success(self):
        code, stdout, stderr = self.cli(["--bundle", "-", "--format=json"], self.bundle([]))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stdout)["outcome"], "no_claims")
        self.assertIn("no_claims", stderr)

    def test_clipped_claim_partial_cli_result(self):
        code, stdout, stderr = self.cli(["--bundle", "-", "--format=json"],
                                        self.bundle([self.claim, dict(self.claim, quote=self.quote[:-1])]))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stdout)["outcome"], "partial")
        self.assertIn("window_mismatch", stderr)

    def test_catalog_is_error_not_evidence_cli(self):
        self.query["request"]["operation"] = "catalog"
        code, stdout, stderr = self.cli(["--bundle", "-", "--format=json"], self.bundle())
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["status"], "error")
        self.assertIn("catalog/search", stderr)

    def test_incomplete_request_exit_one(self):
        del self.query["request"]["length"]
        code, stdout, stderr = self.cli(["--bundle", "-", "--format=json"], self.bundle())
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["status"], "error")
        self.assertIn("request", stderr)

    def test_database_failure_exit_one(self):
        self.run_retrieval.side_effect = sqlite3.OperationalError("原文只读数据库错误")
        code, stdout, stderr = self.cli(["--bundle", "-", "--format=json"], self.bundle())
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["status"], "error")
        self.assertIn("原文只读数据库错误", stderr)


class RawReplayTest(unittest.TestCase):
    """真实 retrieve API 与完整内存 schema 集成，不写正式库。"""
    def setUp(self):
        try:
            import retrieve
        except ImportError:
            self.skipTest("retrieve.py 尚未交付")
        if not callable(getattr(retrieve, "run_retrieval", None)):
            self.skipTest("retrieve.py 的 run_retrieval API 尚未交付")
        self.retrieve = retrieve
        from test_query import fixture
        self.conn = fixture()
        self.addCleanup(self.conn.close)
        self.quote = "Shareholders retain rights."
        self.body = "序\U00010400" + self.quote + "\n" + self.quote + "尾"
        self.start = self.body.rfind(self.quote)
        self.digest = hashlib.sha256(self.body.encode("utf-8")).hexdigest()
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("INSERT INTO instrument VALUES ('us-law', 'us', 'US raw law', 'en', '', '法律', '', '', '')")
        self.conn.execute(
            "INSERT INTO provision (id, instrument_id, number, number_label, title, path, body, body_sha256) "
            "VALUES ('us-raw-1', 'us-law', 1, 'Section 1', '', '', ?, ?)", (self.body, self.digest),
        )
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        self.conn.execute("BEGIN")

    @staticmethod
    def claim(hit):
        return {key: hit[key] for key in ("provision_id", "quote", "quote_start", "quote_end", "body_sha256")}

    def get(self, **changes):
        args = {"operation": "get", "question": "  美国股东权利原文？\n", "sides": ["us"],
                "provision_id": "us-raw-1", "start": self.start, "length": len(self.quote), "conn": self.conn}
        return self.retrieve.run_retrieval(**(args | changes))

    def test_real_us_raw_replay_uses_raw_scope_not_annotated_scope(self):
        canonical = self.get()
        self.assertEqual(canonical["scope"]["raw_searched"], ["us"])
        self.assertNotIn("us", canonical["scope"]["resolved"])
        hit = canonical["hits"][0]
        submitted = copy.deepcopy(canonical)
        submitted["hits"] = [dict(hit, status="accepted", source_url="REAL_RAW_FORGED", body_sha256="wrong")]
        submitted["scope"] = {"resolved": ["cn"]}
        claim = dict(self.claim(hit), statement="REAL_RAW_UNREVIEWED_STATEMENT")
        before = self.conn.total_changes
        result = check.validate(submitted, [claim], conn=self.conn)
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(result["extracts"][0]["hit"], hit)
        self.assertEqual(result["request"]["question"], canonical["request"]["question"])
        self.assertNotIn("REAL_RAW_FORGED", json.dumps(result))
        self.assertNotIn(claim["statement"], check.render(result))
        self.assertIn("美国（us）：原文可查询", check.render(result))
        self.assertIn("### 原文窗口（非审定解释）", check.render(result))
        self.assertEqual(self.conn.total_changes, before)
        self.assertTrue(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 1)

    def test_real_repeated_quotes_cannot_move_between_get_windows(self):
        current = self.get()
        other = self.get(start=self.body.find(self.quote))
        current["hits"].extend(other["hits"])
        result = check.validate(current, [self.claim(current["hits"][0]), self.claim(other["hits"][0])], conn=self.conn)
        self.assertEqual(result["counts"], {"submitted": 2, "kept": 1, "blocked": 1})
        self.assertEqual(result["blocked"][0]["code"], "window_mismatch")
        self.assertEqual(result["extracts"][0]["start"], self.start)

    def test_real_scope_conflict_or_window_out_of_range_cannot_use_old_hit(self):
        canonical = self.get()
        claim = self.claim(canonical["hits"][0])
        for change in ({"sides": ["cn"]}, {"start": len(self.body)}, {"question": "只研究中国；不研究美国。"}):
            request = dict(canonical["request"], **change)
            with self.subTest(change=change):
                result = check.validate({"request": request, "hits": canonical["hits"]}, [claim], conn=self.conn)
                self.assertEqual(result["outcome"], "blocked")
                self.assertEqual(result["extracts"], [])
                self.assertFalse(result["assurance"]["publishable"])

    def test_real_empty_claims_and_search_candidates_are_not_evidence(self):
        canonical = self.get()
        result = check.validate(canonical, [], conn=self.conn)
        self.assertEqual(result["outcome"], "no_claims")
        self.assertEqual(result["assurance"]["source_integrity"], "not_checked")
        search = self.retrieve.run_retrieval("search", canonical["request"]["question"],
                                             keywords=["Shareholders"], sides=["us"], conn=self.conn)
        self.assertTrue(search["hits"])
        with self.assertRaisesRegex(check.CheckError, "catalog/search"):
            check.validate(search, [self.claim(search["hits"][0])], conn=self.conn)


class ConnectTest(unittest.TestCase):
    def test_cli_database_environment_matches_retrieval(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "selected.sqlite"
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE marker (value TEXT)")
                conn.execute("INSERT INTO marker VALUES ('selected-preview')")
                conn.commit()
            script = ("import check; "
                      "assert check.DB == check.query_api.DB; "
                      "conn = check.connect(); "
                      "assert conn.execute('SELECT value FROM marker').fetchone()[0] == 'selected-preview'; "
                      "assert conn.execute('PRAGMA query_only').fetchone()[0] == 1; conn.close()")
            result = subprocess.run([sys.executable, "-c", script], cwd=SCRIPTS,
                                    env=dict(os.environ, LAW_GRAPH_DB=str(path)),
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_owned_connection_is_read_only_and_missing_database_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.sqlite"
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE fixture (x INTEGER)")
            conn.close()
            with mock.patch.object(check, "DB", path):
                conn = check.connect()
                try:
                    self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
                    self.assertTrue(conn.in_transaction)
                    with self.assertRaises(sqlite3.OperationalError):
                        conn.execute("INSERT INTO fixture VALUES (1)")
                finally:
                    conn.close()
            missing = Path(tmp) / "missing.sqlite"
            with mock.patch.object(check, "DB", missing), self.assertRaises(sqlite3.OperationalError):
                check.connect()
            self.assertFalse(missing.exists())


class RealDatabaseTest(unittest.TestCase):
    """query 代理交付后自动集成真实只读库；不使用伪造来源。"""
    def canonical(self, accepted_only=False):
        if not callable(getattr(check.query_api, "run_query", None)):
            self.skipTest("query.py 的 run_query API 尚未交付")
        if not check.DB.is_file() or check.DB.with_name('demo.json').is_file():
            self.skipTest('需要含 q60 的完整开发库')
        return check.query_api.run_query(question_id="q60", sides=["cn"], accepted_only=accepted_only)

    def test_real_api_replay_and_tampering(self):
        query = self.canonical()
        self.assertEqual(query["status"], "ok")
        self.assertTrue(query["hits"], "q60 中国应有真实摘录")
        hit = query["hits"][0]
        claim = {key: hit[key] for key in ("question_id", "provision_id", "quote")}
        query["hits"][0].update(status="accepted", instrument="REAL_TEST_FAKE", body_sha256="wrong")
        query["cases"] = [{"summary": "REAL_TEST_FAKE"}]
        result = check.validate(query, [claim])
        self.assertEqual(result["outcome"], "passed")
        self.assertNotIn("REAL_TEST_FAKE", json.dumps(result))
        self.assertFalse(result["assurance"]["publishable"])
        claim["question_id"] = "q64"
        self.assertEqual(check.validate(query, [claim])["outcome"], "blocked")

    def subprocess_check(self, query, claims, fmt):
        env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "check.py"), "--bundle", "-", "--format", fmt],
            input=json.dumps({"query": query, "claims": claims}, ensure_ascii=False),
            text=True, encoding="utf-8", capture_output=True, env=env, timeout=60,
        )

    def test_real_cli_passed_json(self):
        query = self.canonical()
        hit = query["hits"][0]
        claim = {key: hit[key] for key in ("question_id", "provision_id", "quote")}
        process = self.subprocess_check(query, [claim], "json")
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(json.loads(process.stdout)["outcome"], "passed")
        self.assertTrue(process.stderr)

    def test_real_raw_get_cli_json_and_markdown(self):
        try:
            import retrieve
        except ImportError:
            self.skipTest("retrieve.py 尚未交付")
        if not callable(getattr(retrieve, "run_retrieval", None)):
            self.skipTest("retrieve.py 的 run_retrieval API 尚未交付")
        provision_id = self.canonical()["hits"][0]["provision_id"]
        raw = retrieve.run_retrieval("get", "  中国发明专利期限原文？\n", sides=["cn"],
                                     provision_id=provision_id, start=0, length=100)
        self.assertTrue(raw["hits"])
        hit = raw["hits"][0]
        claim = {key: hit[key] for key in ("provision_id", "quote", "quote_start", "quote_end", "body_sha256")}
        claim["statement"] = "REAL_RAW_CLI_STATEMENT_OMITTED"
        for fmt in ("json", "markdown"):
            with self.subTest(fmt=fmt):
                process = self.subprocess_check(raw, [claim], fmt)
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertNotIn(claim["statement"], process.stdout + process.stderr)
                if fmt == "json":
                    result = json.loads(process.stdout)
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual(result["outcome"], "passed")
                    self.assertEqual(result["extracts"][0]["hit"]["material_type"], "raw_provision")
                    self.assertIsNone(result["extracts"][0]["hit"]["question_id"])
                    self.assertFalse(result["assurance"]["publishable"])
                else:
                    self.assertIn("### 原文窗口（非审定解释）", process.stdout)
                    self.assertIn("原文（非审定解释）", process.stdout)
                    self.assertNotIn("### None", process.stdout)

    def test_real_cli_no_claims_and_all_blocked(self):
        query = self.canonical(accepted_only=True)
        for claims, outcome in (([], "no_claims"), ([{"provision_id": "cn-c001-42", "quote": "fake"}], "blocked")):
            with self.subTest(outcome=outcome):
                process = self.subprocess_check(query, claims, "markdown")
                self.assertEqual(process.returncode, 2, process.stderr)
                self.assertIn(outcome, process.stdout)
                self.assertTrue(process.stderr)


if __name__ == "__main__":
    unittest.main()
