import copy
import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skill" / "statute-compare" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "app"))


def load_script(name):
    spec = importlib.util.spec_from_file_location("workflow_" + name, SCRIPTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DB = Path(os.environ.get('LAW_GRAPH_DB', ROOT / 'data/pilot.sqlite'))


@unittest.skipUnless(DB.is_file() and not DB.with_name('demo.json').is_file(), '需要完整开发库')
class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.query = load_script("query")
        cls.check = load_script("check")

    def test_long_question_retains_original_and_evidence(self):
        question = "背景说明。" * 64 + "发明专利保护多少年？"
        result = self.query.run_query(question, sides=["cn"], include_cases=False)
        self.assertEqual(result["request"]["question"], question)
        self.assertIn("q60", [row["id"] for row in result["questions"]])
        self.assertTrue(result["hits"])
        conn = self.query.connect()
        try:
            for hit in result["hits"]:
                body = conn.execute("SELECT body FROM provision WHERE id=?", (hit["provision_id"],)).fetchone()["body"]
                self.assertEqual(body[hit["quote_start"]:hit["quote_end"]], hit["quote"])
                self.assertEqual(hashlib.sha256(body.encode("utf-8")).hexdigest(), hit["body_sha256"])
        finally:
            conn.close()
        for intent in result["intents"]:
            self.assertEqual(question[intent["start"]:intent["end"]], intent["text"])

    def test_unknown_scope_never_returns_supported_country_evidence(self):
        result = self.query.run_query("美国的发明专利保护多少年？", include_cases=False)
        self.assertEqual(result["outcome"], "unsupported_scope")
        self.assertEqual(result["hits"], [])
        self.assertTrue(result["scope"]["unsupported"])

    def test_accepted_only_does_not_publish_drafts(self):
        result = self.query.run_query(question_id="q29", sides=["cn", "vn"], accepted_only=True)
        self.assertTrue(all(hit["status"] == "accepted" for hit in result["hits"]))
        self.assertEqual(result["cases"], [])

    def test_checker_renders_an_unmatched_subquestion(self):
        result = self.query.run_query("发明专利保护多少年？离婚冷静期多久？", sides=["cn"], include_cases=False)
        hit = result["hits"][0]
        checked = self.check.validate(result, [{
            "question_id": hit["question_id"], "provision_id": hit["provision_id"], "quote": hit["quote"],
        }])
        rendered = self.check.render(checked)
        self.assertEqual(checked["query_outcome"], "partial")
        self.assertIn("离婚冷静期", rendered)
        self.assertIn("unmatched_intent", [gap["kind"] for gap in checked["gaps"]])

    def test_mixed_supported_and_unknown_scope_is_visible(self):
        result = self.query.run_query("中国和美国的发明专利保护多少年？", include_cases=False)
        self.assertTrue(result["scope"]["unsupported"])
        self.assertTrue(all(hit["jurisdiction"] == "cn" for hit in result["hits"]))
        self.assertIn(result["outcome"], ("partial", "needs_clarification"))

    def readonly_cli_pair(self, question):
        """真实库、真实子进程；完整 query stdout 经内存 bundle 送入 check stdin。"""
        env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        queried = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "query.py"), "--question", "-", "--no-cases"],
            input=question, capture_output=True, text=True, encoding="utf-8", env=env, check=False,
        )
        self.assertEqual(queried.returncode, 0, queried.stderr)
        page = json.loads(queried.stdout)
        self.assertEqual(page["request"]["question"], question)
        self.assertFalse(page["task_coverage"]["publishable"])
        marker = "未经语义审查的调用方草稿，不应输出。"
        claims = [dict({key: hit[key] for key in ("finding_id", "question_id", "provision_id", "quote")},
                       statement=marker) for hit in page["hits"]]
        checked_process = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "check.py"), "--bundle", "-", "--format", "json"],
            input=json.dumps({"query": page, "claims": claims}, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", env=env, check=False,
        )
        checked = json.loads(checked_process.stdout)
        self.assertEqual(checked_process.returncode, 0 if claims else 2, checked_process.stderr)
        self.assertEqual(checked["outcome"], "passed" if claims else "no_claims")
        self.assertEqual(checked["query_outcome"], page["outcome"])
        self.assertEqual(checked["counts"], {"submitted": len(claims), "kept": len(claims), "blocked": 0})
        self.assertEqual([item["hit"] for item in checked["extracts"]], page["hits"])
        for key in ("request", "intents", "scope", "scope_coverage", "gaps", "task_coverage", "pagination"):
            self.assertEqual(checked[key], page[key])
        for assurance in [checked["assurance"], checked["task_coverage"]] + [
                item["assurance"] for item in checked["extracts"]]:
            self.assertFalse(assurance["publishable"])
            self.assertFalse(assurance["complete_legal_answer"])
            for key in ("semantic_entailment", "conditions_and_exceptions", "version_validity"):
                self.assertEqual(assurance[key], "not_checked")
        for intent in checked["intents"]:
            self.assertEqual(question[intent["start"]:intent["end"]], intent["text"])
        for gap in checked["gaps"]:
            self.assertEqual(question[gap["start"]:gap["end"]], gap["text"])
        self.assertNotIn(marker, checked_process.stdout)
        self.assertEqual(checked["assurance"]["caller_statements"], "unreviewed_draft_omitted")
        return page, checked

    def test_real_cli_additional_natural_rephrasings_verify_only_sources(self):
        for question, qid in (("中国持股人可以翻公司的账册吗？", "q14"),
                              ("中国把股权转卖给外人要其他股东点头吗？", "q13"),
                              ("中国谁获授权签署公司协议？", "q21")):
            with self.subTest(question=question):
                page, checked = self.readonly_cli_pair(question)
                self.assertEqual([q["id"] for q in page["questions"]], [qid])
                self.assertTrue(checked["extracts"])
                self.assertEqual({item["hit"]["jurisdiction"] for item in checked["extracts"]}, {"cn"})
                self.assertEqual(checked["assurance"]["source_integrity"], "passed")

    def test_real_cli_local_scope_exclusions_and_uncollected_country_are_preserved(self):
        question = ("中国股东能翻公司账册吗？越南股东大会决议需三分之二同意吗？"
                    "西班牙商标有效期多久？")
        page, checked = self.readonly_cli_pair(question)
        self.assertEqual(page["outcome"], "partial")
        self.assertEqual({(h["question_id"], h["jurisdiction"]) for h in page["hits"]},
                         {("q14", "cn"), ("q15", "vn")})
        self.assertEqual([i["jurisdictions"] for i in checked["intents"]], [["cn"], ["vn"], []])
        self.assertEqual(checked["scope"]["unsupported"], ["es"])
        self.assertTrue(any(g["jurisdiction"] == "es" and g["kind"] == "unsupported_scope"
                            for g in checked["gaps"]))
        page, checked = self.readonly_cli_pair("不查日本和德国，只回答越南持股人能调阅公司章程吗？")
        self.assertEqual(checked["scope"]["excluded"], ["jp", "de"])
        self.assertEqual(checked["scope"]["unsupported"], [])
        self.assertEqual(checked["intents"][0]["status"], "excluded")
        self.assertEqual({h["jurisdiction"] for h in page["hits"]}, {"vn"})

    def test_real_cli_long_unknown_professional_issue_remains_a_visible_gap(self):
        question = ("背景说明：𠮷。" + "背景说明。" * 80 +
                    "中国持股人能调阅公司财务报表吗？商业判断规则的免责范围如何界定？")
        page, checked = self.readonly_cli_pair(question)
        self.assertGreater(len(question), 300)
        self.assertEqual(page["outcome"], "partial")
        self.assertEqual([q["id"] for q in page["questions"]], ["q14"])
        self.assertTrue(any(g["kind"] == "unmatched_intent" and
                            g["text"] == "商业判断规则的免责范围如何界定" for g in checked["gaps"]))
        self.assertIn("商业判断规则", self.check.render(checked))

    def test_real_cli_subject_and_unknown_english_issue_never_authorize_neighbor_topics(self):
        for question, expected in (
            ("In China, may employees inspect books of account?", []),
            ("中国股份持有人可以调阅会计账册吗？", []),
            ("In China, what is the director business judgment rule?", []),
            ("In China, can shareholders inspect books of account?", ["q14"]),
        ):
            with self.subTest(question=question):
                page, checked = self.readonly_cli_pair(question)
                self.assertEqual([q["id"] for q in checked["questions"]], expected)
                if not expected:
                    self.assertEqual(checked["query_outcome"], "no_match")
                    self.assertEqual(page["hits"], [])
                    self.assertTrue(any(g["kind"] == "unmatched_intent" for g in checked["gaps"]))

    def test_real_cli_negated_topic_and_country_are_not_retrieved_as_positive_requests(self):
        for question, expected, excluded in (
            ("中国股东能查阅公司章程，但不问韩国商标续展？", ["q14"], ["kr"]),
            ("Do not query Germany; only query China invention patent duration?", ["q60"], ["de"]),
        ):
            with self.subTest(question=question):
                page, checked = self.readonly_cli_pair(question)
                self.assertEqual(checked["scope"]["excluded"], excluded)
                self.assertEqual(checked["scope"]["unsupported"], [])
                self.assertEqual([q["id"] for q in page["questions"]], expected)
                self.assertEqual(checked["query_outcome"], "materials_available")
                self.assertTrue(any(i["status"] == "excluded" for i in checked["intents"]))

    def test_real_cli_compound_english_or_verb_request_keeps_unknown_professional_gap(self):
        for question, qid, unknown in (
            ("In China, how long is the trademark duration and what is the patent exhaustion doctrine?",
             "q64", "patent exhaustion doctrine"),
            ("中国持股人能调阅公司财务报表吗 and what is the business judgment rule?",
             "q14", "business judgment rule"),
            ("中国持股人能翻公司的账册并解释商业判断规则的免责范围吗？",
             "q14", "商业判断规则"),
        ):
            with self.subTest(question=question):
                page, checked = self.readonly_cli_pair(question)
                self.assertEqual([q["id"] for q in page["questions"]], [qid])
                self.assertEqual(checked["query_outcome"], "partial")
                self.assertTrue(any(unknown in g["text"] and g["kind"] in
                                    ("unmatched_intent", "needs_clarification") for g in checked["gaps"]))


class FullQuoteWorkflowTest(unittest.TestCase):
    """真实 query → checker/CLI，共用内存来源，不依赖生产库或伪造 canonical。"""
    @classmethod
    def setUpClass(cls):
        cls.check = load_script("check")
        cls.query = cls.check.query_api

    def setUp(self):
        self.exception = "但是，全体股东另有约定的除外。"
        self.quote = "前" * 480 + self.exception
        self.body = "序\U00010400" + self.quote + "\n" + self.quote + "尾"
        self.start = self.body.rfind(self.quote)
        self.end = self.start + len(self.quote)
        self.digest = hashlib.sha256(self.body.encode("utf-8")).hexdigest()
        self.conn = self.fixture()

    def fixture(self, quote=None):
        from common import SCHEMA
        quote = self.quote if quote is None else quote
        body = "序\U00010400" + quote + "\n" + quote + "尾"
        start = body.rfind(quote)
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(SCHEMA)
        terms = json.dumps(["全体股东", "另有约定"], ensure_ascii=False)
        conn.execute("INSERT INTO question VALUES ('q1', '全体股东另有约定？', ?, ?, '[]', '[]')",
                     (terms, terms))
        conn.execute("INSERT INTO instrument VALUES ('cn-law', 'cn', '测试公司法', 'zh', '', '法律', ?, ?, ?)",
                     ("库内标签", "来源待审", "历史版本未核验"))
        conn.execute("INSERT INTO provision VALUES ('cn-law-1', 'cn-law', 1, '第一条', '', '', ?, ?)",
                     (body, hashlib.sha256(body.encode("utf-8")).hexdigest()))
        conn.execute("INSERT INTO finding (id, question_id, jurisdiction, provision_id, quote, quote_start, "
                     "quote_end, gloss_zh, status) VALUES (1, 'q1', 'cn', 'cn-law-1', ?, ?, ?, '', 'draft')",
                     (quote, start, start + len(quote)))
        conn.commit()
        conn.execute("PRAGMA query_only=ON")
        return conn

    def page(self, **kwargs):
        return self.query.run_query(question_id="q1", sides=["cn"], conn=self.conn,
                                    include_cases=False, **kwargs)

    @staticmethod
    def claim(hit):
        return {key: hit[key] for key in ("finding_id", "question_id", "provision_id", "quote")}

    def query_cli(self, byte_budget=65536):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = [str(SCRIPTS / "query.py"), "--id", "q1", "--side", "cn", "--no-cases",
                "--byte-budget", str(byte_budget)]
        with mock.patch.object(self.query, "connect", return_value=self.fixture()), \
                mock.patch.object(sys, "argv", argv), redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                self.query.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, json.loads(stdout.getvalue()), stderr.getvalue()

    def check_cli(self, page, claims):
        stdout, stderr = io.StringIO(), io.StringIO()
        bundle = json.dumps({"query": page, "claims": claims}, ensure_ascii=False)
        with mock.patch.object(self.check, "connect", return_value=self.fixture()), \
                mock.patch.object(sys, "stdin", io.StringIO(bundle)), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = self.check.main(["--bundle", "-", "--format=json"])
        return code, json.loads(stdout.getvalue()), stderr.getvalue()

    def assert_source_only(self, result):
        for assurances in (result["assurance"], result["extracts"][0]["assurance"], result["task_coverage"]):
            for key in ("semantic_entailment", "conditions_and_exceptions", "version_validity"):
                self.assertEqual(assurances[key], "not_checked")
            self.assertFalse(assurances["complete_legal_answer"])
            self.assertFalse(assurances["publishable"])
        self.assertEqual(result["assurance"]["source_integrity"], "passed")

    def test_full_quote_keeps_late_relevance_exception_and_saved_unicode_span(self):
        before = self.conn.total_changes
        page = self.page()
        self.assertEqual(page["outcome"], "materials_available")
        self.assertEqual(len(page["hits"]), 1)
        hit = page["hits"][0]
        self.assertGreater(len(hit["quote"]), 480)
        self.assertEqual(hit["quote"], self.quote)
        self.assertEqual(hit["quote"][480:], self.exception)
        self.assertEqual((hit["quote_start"], hit["quote_end"]), (self.start, self.end))
        self.assertNotEqual(self.start, self.body.find(self.quote))
        self.assertEqual(self.body[self.start:self.end], hit["quote"])
        self.assertEqual(hit["body_sha256"], self.digest)
        self.assertTrue(hit["source_url"].endswith(f"?start={self.start}&end={self.end}"))
        checked = self.check.validate(json.loads(json.dumps(page, ensure_ascii=False)),
                                      [self.claim(hit)], conn=self.conn)
        self.assertEqual(checked["outcome"], "passed")
        self.assertEqual(checked["extracts"][0]["hit"], hit)
        self.assertEqual((checked["extracts"][0]["start"], checked["extracts"][0]["end"]),
                         (self.start, self.end))
        self.assertIn(self.quote, self.check.render(checked))
        self.assert_source_only(checked)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 1)

    def test_full_quote_preserves_outer_whitespace(self):
        quote = "\n " + self.quote + " \n"
        conn = self.fixture(quote)
        page = self.query.run_query(question_id="q1", sides=["cn"], conn=conn, include_cases=False)
        hit = page["hits"][0]
        self.assertEqual(hit["quote"], quote)
        self.assertEqual(hit["quote_end"] - hit["quote_start"], len(quote))
        checked = self.check.validate(page, [self.claim(hit)], conn=conn)
        self.assertEqual(checked["outcome"], "passed")
        self.assertEqual(checked["extracts"][0]["quote"], quote)
        self.assert_source_only(checked)

    def test_padding_outside_saved_span_is_not_silently_trimmed(self):
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE finding SET quote=? WHERE id=1", (" " + self.quote + " ",))
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        page = self.page()
        self.assertEqual(page["hits"], [])
        self.assertEqual(page["outcome"], "no_match")
        self.assertTrue(any(gap["kind"] == "no_verified_quote" for gap in page["gaps"]))
        self.assertFalse(page["task_coverage"]["publishable"])

    def test_supplementary_character_inside_full_repeated_quote_survives_json(self):
        quote = "前" * 479 + "\U00010400" + self.exception
        conn = self.fixture(quote)
        page = self.query.run_query(question_id="q1", sides=["cn"], conn=conn, include_cases=False)
        page = json.loads(json.dumps(page, ensure_ascii=False))
        hit = page["hits"][0]
        body = "序\U00010400" + quote + "\n" + quote + "尾"
        self.assertEqual(hit["quote"], quote)
        self.assertEqual(hit["quote_start"], body.rfind(quote))
        self.assertEqual(body[hit["quote_start"]:hit["quote_end"]], quote)
        result = self.check.validate(page, [self.claim(hit)], conn=conn)
        self.assertEqual(result["extracts"][0]["quote"], quote)
        self.assert_source_only(result)

    def test_no_partial_claim_or_caller_clipped_hit_passes(self):
        page = self.page()
        hit = page["hits"][0]
        for offset, quote in ((0, self.quote[:480]), (480, self.quote[480:]),
                              (1, self.quote[1:-1]), (0, self.quote[:-1])):
            with self.subTest(offset=offset, length=len(quote)):
                supplied = copy.deepcopy(page)
                supplied["hits"][0].update(quote=quote, quote_start=self.start + offset,
                                           quote_end=self.start + offset + len(quote))
                result = self.check.validate(supplied, [dict(self.claim(hit), quote=quote)], conn=self.conn)
                self.assertEqual(result["outcome"], "blocked")
                self.assertEqual(result["counts"], {"submitted": 1, "kept": 0, "blocked": 1})
                self.assertEqual(result["blocked"][0]["code"], "quote_mismatch")
                self.assertEqual(result["extracts"], [])
                self.assertFalse(result["assurance"]["publishable"])

    def test_actual_query_cli_to_checker_cli_keeps_full_quote_and_blocks_partial(self):
        code, page, stderr = self.query_cli()
        self.assertEqual(code, 0, stderr)
        hit = page["hits"][0]
        self.assertEqual(hit["quote"], self.quote)
        code, result, stderr = self.check_cli(page, [self.claim(hit)])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(result["extracts"][0]["quote"], self.quote)
        self.assertEqual((result["extracts"][0]["start"], result["extracts"][0]["end"]),
                         (self.start, self.end))
        self.assert_source_only(result)
        code, result, stderr = self.check_cli(page, [dict(self.claim(hit), quote=self.quote[:480])])
        self.assertEqual(code, 2, stderr)
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["blocked"][0]["code"], "quote_mismatch")
        self.assertEqual(result["extracts"], [])

    def test_budget_that_can_fit_clipped_quote_fails_for_complete_material(self):
        page = self.page()
        budget = self.query.wire_size(page) - 8
        clipped = copy.deepcopy(page)
        clipped["request"]["byte_budget"] = clipped["pagination"]["byte_budget"] = budget
        clipped["hits"][0].update(quote=self.quote[:480], quote_end=self.start + 480,
                                  source_url=f"{self.query.BASE}/p/cn-law-1?start={self.start}&end={self.start + 480}")
        self.assertLessEqual(self.query.wire_size(clipped), budget)
        with self.assertRaisesRegex(ValueError, "下一条完整材料"):
            self.page(byte_budget=budget)
        request = dict(page["request"], byte_budget=budget)
        with self.assertRaisesRegex(self.check.CheckError, "下一条完整材料"):
            self.check.validate({"request": request}, [self.claim(page["hits"][0])], conn=self.conn)
        code, error, _ = self.query_cli(budget)
        self.assertEqual(code, 1)
        self.assertEqual(error["status"], "error")
        self.assertIn("下一条完整材料", error["message"])
        self.assertNotIn("hits", error)
        code, error, stderr = self.check_cli({"request": request}, [self.claim(page["hits"][0])])
        self.assertEqual(code, 1, stderr)
        self.assertEqual(error["status"], "error")
        self.assertIn("下一条完整材料", error["message"])
        self.assertNotIn("extracts", error)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 1)


class WikiBoundaryTest(unittest.TestCase):
    @unittest.skipUnless((ROOT / 'data/preview/pilot.sqlite').is_file(), '需要开发预览库')
    def test_every_preview_question_round_trips_without_routing_to_another_topic(self):
        query = load_script('query')
        query.DB = ROOT / 'data/preview/pilot.sqlite'
        conn = query.connect()
        self.addCleanup(conn.close)
        rows, _ = query.questions(conn)
        self.assertTrue(rows)
        for row in rows:
            with self.subTest(qid=row['id']):
                intents = query.split_intents(row['text'], rows)
                self.assertEqual([i['question_ids'] for i in intents], [[row['id']]])

    def test_rebuild_replaces_only_after_validation_and_archives_old_pages(self):
        wiki = load_script('build_wiki')
        row = {'id': 'q29', 'title': '有限责任', 'text': '股东的责任', 'terms': []}
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            root = Path(folder).resolve()
            (root / 'data').mkdir()
            wiki.WIKI = root / 'skill/statute-compare/wiki'
            pages = wiki.WIKI / 'questions'
            pages.mkdir(parents=True)
            (pages / 'q8.md').write_text('旧页', encoding='utf-8')
            with mock.patch.object(wiki.query, 'ROOT', root), \
                    mock.patch.object(wiki.query, 'DB', root / 'private.sqlite'), \
                    mock.patch.object(wiki.query, 'connect', return_value=mock.Mock()), \
                    mock.patch.object(wiki.query, 'questions', return_value=([row], {})), \
                    mock.patch.object(wiki.query, 'collect', return_value=([], [])):
                with self.assertRaises(FileExistsError):
                    wiki.build()
                with mock.patch.object(wiki, 'write', side_effect=OSError('写入失败')), self.assertRaises(OSError):
                    wiki.build(replace=True)
                self.assertTrue((pages / 'q8.md').is_file())
                wiki.build(replace=True)
                self.assertEqual([p.name for p in pages.iterdir()], ['q29.md'])
                self.assertEqual(len(list((root / 'data/staging').rglob('q8.md'))), 1)
                index = (wiki.WIKI / '_index.md').read_text(encoding='utf-8')
                self.assertNotIn('private.sqlite', index)
                self.assertNotIn(str(root), index)
                self.assertIsNotNone(wiki.query.catalog_path([row]))
                self.assertIsNone(wiki.query.catalog_path([{**row, 'text': '题目已改变'}]))

    def test_generated_navigation_never_promises_legal_conclusions(self):
        wiki = load_script("build_wiki")
        row = {"id": "q29", "title": "有限责任", "text": "股东的责任", "terms": []}
        question = wiki.question_page(row, [], [], "fixture")
        index = wiki.index_page([row], {}, {}, "fixture")
        for text in (question, index):
            self.assertIn("核对器不生成法律结论", text)
            self.assertNotIn("法律结论只能来自", text)


if __name__ == "__main__":
    unittest.main()
