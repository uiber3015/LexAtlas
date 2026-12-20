"""分步检索只读契约和端到端来源核对。"""
import contextlib
import io
import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skill" / "statute-compare" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "app"))
import retrieve
import check
from common import SCHEMA, sha256

QUESTION = "中美两国的企业对于专利的保护有什么不同啊？？"


def fixture():
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA)
    for qid, text, terms in (("q60", "发明专利保护多少年？", ["发明专利", "二十年"]),
                              ("q84", "企业所得税纳税义务有什么不同？", ["所得税"])):
        conn.execute("INSERT INTO question VALUES (?, ?, ?, ?, '[]', '[]')",
                     (qid, text, json.dumps(terms), json.dumps(terms)))
    for code, body in (("cn", "😀发明专利权的期限为二十年。专利权自申请日起计算。"),
                       ("us", "A patent grants rights to its holder. Patent protection is subject to conditions.")):
        conn.execute("INSERT INTO instrument VALUES (?, ?, ?, 'zh', '', '法律', '库内版本', '官方来源', '历史版本待查')",
                     (code + "-law", code, "Patent Law" if code == "us" else "专利法"))
        for n in (1, 2):
            conn.execute("INSERT INTO provision VALUES (?, ?, ?, ?, '', '', ?, ?)",
                         (f"{code}-{n}", code + "-law", n, str(n), body, sha256(body)))
    conn.commit()
    conn.execute("PRAGMA query_only=ON")
    return conn


class RetrievalTest(unittest.TestCase):
    def setUp(self):
        self.conn = fixture()
        self.addCleanup(self.conn.close)

    def run_tool(self, operation, **kwargs):
        return retrieve.run_retrieval(operation, kwargs.pop("question", QUESTION), conn=self.conn, **kwargs)

    def test_catalog_does_not_route_comparison_to_income_tax(self):
        result = self.run_tool("catalog", keywords=["专利"])
        self.assertEqual([row["id"] for row in result["questions"]], ["q60"])
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["request"]["question"], QUESTION)
        self.assertEqual(result["scope"]["raw_searched"], ["cn", "us"])
        self.assertFalse(result["task_coverage"]["publishable"])
        self.assertEqual(self.run_tool("catalog", keywords=["不同"])["questions"], [])

    def test_catalog_listing_pagination_and_content_cache_invalidation(self):
        first = self.run_tool("catalog", limit=1)
        second = self.run_tool("catalog", limit=1, offset=first["pagination"]["next_offset"])
        self.assertEqual([first["questions"][0]["id"], second["questions"][0]["id"]], ["q60", "q84"])
        self.assertFalse(second["pagination"]["has_more"])
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE question SET text='全新标志词', cn_terms='[]', vn_terms='[]' WHERE id='q84'")
        self.assertEqual([row["id"] for row in self.run_tool("catalog", keywords=["标志"])["questions"]], ["q84"])

    def test_search_preserves_original_conditions_and_raw_only_jurisdiction(self):
        result = self.run_tool("search", keywords=["专利", "patent"], company_type="有限责任公司", as_of="2026-12-10")
        self.assertEqual({row["jurisdiction"] for row in result["hits"]}, {"cn", "us"})
        self.assertTrue(all(row["material_type"] == "raw_candidate" for row in result["hits"]))
        self.assertEqual(result["request"]["company_type"], "有限责任公司")
        self.assertEqual(result["request"]["as_of"], "2026-12-10")
        us = next(row for row in result["scope_coverage"] if row["jurisdiction"] == "us")
        self.assertTrue(us["raw_flow_supported"])
        self.assertFalse(us["question_flow_supported"])
        self.assertNotIn("不能作为本题依据", us["sentence"])
        self.assertEqual(result["task_coverage"]["version_validity"], "not_checked")
        self.assertEqual(self.run_tool("search", keywords=["专利", "patent"], match="all")["hits"], [])

    def test_raw_page_has_explicit_offset_not_fake_complete_coverage(self):
        first = self.run_tool("search", keywords=["专利", "patent"], limit=1)
        second = self.run_tool("search", keywords=["专利", "patent"], limit=1, offset=first["pagination"]["next_offset"])
        self.assertNotEqual(first["hits"][0]["provision_id"], second["hits"][0]["provision_id"])
        self.assertTrue(first["pagination"]["has_more"])
        self.assertFalse(first["task_coverage"]["complete_legal_answer"])

    def test_scope_conflicts_block_instead_of_silently_overriding(self):
        result = self.run_tool("search", keywords=["专利"], sides=["cn"])
        self.assertEqual(result["outcome"], "needs_clarification")
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["scope"]["raw_searched"], [])
        result = self.run_tool("search", question="只查中国，不查美国。", keywords=["patent"])
        self.assertNotIn("us", result["scope"]["raw_searched"])
        self.assertEqual(result["hits"], [])

    def test_excluded_topics_cannot_be_used_as_retrieval_keywords(self):
        result = self.run_tool("search", question="中国，不讨论商标有效期，只问专利期限。", keywords=["商标"])
        self.assertEqual(result["outcome"], "needs_clarification")
        self.assertEqual(result["hits"], [])
        result = self.run_tool("search", question="中国，不讨论商标有效期，只问专利期限。", keywords=["专利"])
        self.assertTrue(result["hits"])
        self.assertTrue(any(item["status"] == "excluded" for item in result["intents"]))

    def test_get_preserves_python_unicode_window_and_continuation(self):
        result = self.run_tool("get", provision_id="cn-1", start=1, length=2)
        hit = result["hits"][0]
        self.assertEqual(hit["quote"], "发明")
        self.assertEqual((hit["quote_start"], hit["quote_end"]), (1, 3))
        self.assertEqual(result["pagination"]["next_start"], 3)
        self.assertIn("start=1&end=3", hit["source_url"])
        self.assertIsNone(hit["question_id"])
        self.assertEqual(hit["status"], "raw")
        self.assertEqual(hit["in_force_source"], "官方来源")
        end = self.run_tool("get", provision_id="cn-1", start=3, length=8000)
        self.assertFalse(end["pagination"]["has_more"])

    def test_get_source_hash_changed_is_rejected(self):
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE provision SET body='被更改的专利正文' WHERE id='cn-1'")
        for operation, args in (("get", {"provision_id": "cn-1"}), ("search", {"keywords": ["专利"]})):
            with self.subTest(operation=operation), self.assertRaisesRegex(ValueError, "哈希不一致"):
                self.run_tool(operation, **args)

    def test_get_missing_scope_and_window_do_not_leak_material(self):
        for args in ({"provision_id": "missing"}, {"provision_id": "cn-1", "start": 1000},
                     {"provision_id": "us-1", "question": "中国专利期限"}):
            result = self.run_tool("get", **args)
            self.assertEqual(result["hits"], [])
            self.assertTrue(result["gaps"])
            self.assertEqual(result["outcome"], "no_match")

    def test_budget_invalid_types_unknown_sides_and_injection(self):
        invalid = ({"operation": "unknown"}, {"question": ""}, {"keywords": "专利"},
                   {"keywords": ["x" * 201]}, {"keywords": ["专利"] * 17},
                   {"keywords": ["a\x00b"]}, {"sides": ["cn') OR 1=1 --"]},
                   {"limit": True}, {"limit": 51}, {"offset": 10001}, {"length": 8001},
                   {"start": -1}, {"match": []}, {"byte_budget": 1}, {"company_type": 1})
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.run_tool(args.get("operation", "catalog"), **{k: v for k, v in args.items() if k != "operation"})
        with self.assertRaises(ValueError):
            self.run_tool("search")
        with self.assertRaises(ValueError):
            self.run_tool("get")
        self.assertEqual(self.run_tool("search", keywords=["' OR 1=1 --"])["hits"], [])
        self.assertEqual(self.run_tool("get", provision_id="' OR 1=1 --")["hits"], [])

    def test_read_only_caller_factory_outer_transaction_and_no_catalog_on_get(self):
        factory = lambda cursor, row: {"caller": row}
        self.conn.row_factory = factory
        self.conn.execute("BEGIN")
        changes = self.conn.total_changes
        statements = []
        self.conn.set_trace_callback(statements.append)
        with mock.patch.object(retrieve.query_api, "questions", side_effect=AssertionError("不加载目录")), \
                mock.patch.object(retrieve.query_api, "source_fingerprint", side_effect=AssertionError("不扫描全库")):
            self.assertTrue(self.run_tool("get", provision_id="cn-1")["hits"])
        self.assertIs(self.conn.row_factory, factory)
        self.assertTrue(self.conn.in_transaction)
        self.assertEqual(self.conn.total_changes, changes)
        self.assertFalse(any(sql.startswith(("INSERT", "UPDATE", "DELETE", "CREATE")) for sql in statements))
        self.conn.rollback()
        self.assertIs(self.conn.row_factory, factory)

    def test_raw_check_preserves_custom_row_factory_and_outer_transaction(self):
        source = self.run_tool("get", provision_id="cn-1")
        hit = source["hits"][0]
        claim = {key: hit[key] for key in ("provision_id", "quote", "quote_start", "quote_end", "body_sha256")}
        factory = lambda cursor, row: {"caller": row}
        self.conn.row_factory = factory
        self.conn.execute("BEGIN")
        checked = check.validate(source, [claim], conn=self.conn)
        self.assertEqual(checked["outcome"], "passed")
        self.assertIs(self.conn.row_factory, factory)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()

    def test_get_does_not_count_or_read_all_provisions(self):
        statements = []
        self.conn.set_trace_callback(statements.append)
        result = self.run_tool("get", provision_id="cn-1")
        self.assertTrue(result["hits"])
        self.assertFalse(any("count(" in sql.lower() and ("provision" in sql.lower() or "finding" in sql.lower()) for sql in statements))
        self.assertTrue(all(row["raw_provision_count"] is None for row in result["scope_coverage"]))
        self.assertTrue(all(row["stored_extract_count"] is None for row in result["scope_coverage"]))

    def test_raw_check_rejects_candidates_trimmed_windows_and_forged_labels(self):
        source = self.run_tool("get", provision_id="us-1", start=2, length=10)
        hit = source["hits"][0]
        claim = {key: hit[key] for key in ("provision_id", "quote", "quote_start", "quote_end", "body_sha256")}
        for changes in ({"quote": hit["quote"][1:], "quote_start": hit["quote_start"] + 1},
                        {"body_sha256": "0" * 64}, {"quote_start": True}, {"question_id": "q60"},
                        {"provision_id": "us-2"}):
            result = check.validate(source, [{**claim, **changes}], conn=self.conn)
            self.assertEqual(result["outcome"], "blocked")
            self.assertEqual(result["extracts"], [])
        forged = json.loads(json.dumps(source))
        forged["hits"][0]["status"] = "accepted"
        forged["hits"][0]["source_url"] = "untrusted caller URL"
        checked = check.validate(forged, [claim], conn=self.conn)
        self.assertEqual(checked["outcome"], "passed")
        self.assertEqual(checked["extracts"][0]["hit"]["status"], "raw")
        self.assertEqual(checked["extracts"][0]["hit"]["source_url"], hit["source_url"])
        with self.assertRaises(check.CheckError):
            check.validate(self.run_tool("search", keywords=["patent"]), [claim], conn=self.conn)

    def test_cli_json_stdin_and_conflicts(self):
        payload = {"tool": "retrieve", "operation": "catalog", "question": QUESTION, "keywords": ["专利"]}
        stdout = io.StringIO()
        with mock.patch.object(retrieve.query_api, "connect", side_effect=fixture), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), contextlib.redirect_stdout(stdout):
            code = retrieve.main(["--args", "-"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["request"]["question"], QUESTION)
        for args in (["catalog", "--question", QUESTION, "--args", json.dumps({**payload, "operation": "get"})],
                     ["--args", json.dumps({**payload, "unexpected": 1})], ["--bad-option"]):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(retrieve.main(args), 1)
            self.assertEqual(json.loads(stdout.getvalue())["status"], "error")

    def test_get_to_check_replays_full_request_and_never_exposes_statement(self):
        result = self.run_tool("get", provision_id="cn-1", start=1, length=8)
        hit = result["hits"][0]
        claim = {key: hit[key] for key in ("provision_id", "quote", "quote_start", "quote_end", "body_sha256")}
        claim["statement"] = "未经专业审查的确定性结论不能输出"
        checked = check.validate(result, [claim], conn=self.conn)
        self.assertEqual(checked["outcome"], "passed")
        self.assertNotIn(claim["statement"], json.dumps(checked, ensure_ascii=False))
        self.assertEqual(checked["extracts"][0]["hit"]["status"], "raw")
        self.assertFalse(checked["assurance"]["publishable"])
        rendered = check.render(checked)
        self.assertIn("原文", rendered)
        self.assertNotIn("条文 None", rendered)
        self.assertNotIn(claim["statement"], rendered)


@unittest.skipUnless(check.DB.is_file() and not check.DB.with_name('demo.json').is_file(), '需要中美专利原文库')
class RealRetrievalWorkflowTest(unittest.TestCase):
    def test_actual_cli_patent_catalog_search_get_check(self):
        env = dict(__import__("os").environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        def call(script, args, payload=None):
            result = subprocess.run([sys.executable, "-B", str(SCRIPTS / script), *args],
                                    input=json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                                    capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)
        catalog = call("retrieve.py", ["catalog", "--question", QUESTION, "--keyword", "专利", "--limit", "4"])
        self.assertNotIn("q84", [row["id"] for row in catalog["questions"]])
        page = call("retrieve.py", ["search", "--question", QUESTION, "--keyword", "专利", "--keyword", "patent", "--limit", "4"])
        self.assertTrue(page["hits"])
        refined = call("retrieve.py", ["search", "--question", QUESTION, "--keyword", "专利权的期限", "--keyword", "right to exclude", "--limit", "6"])
        self.assertEqual({hit["jurisdiction"] for hit in refined["hits"]}, {"cn", "us"})
        for code in ("cn", "us"):
            lead = next(hit for hit in refined["hits"] if hit["jurisdiction"] == code)
            source = call("retrieve.py", ["get", "--question", QUESTION, "--provision-id", lead["provision_id"], "--length", "2000"])
            hit = source["hits"][0]
            self.assertEqual(source["request"]["question"], QUESTION)
            claim = {key: hit[key] for key in ("provision_id", "quote", "quote_start", "quote_end", "body_sha256")}
            checked = call("check.py", ["--bundle", "-", "--format", "json"], {"query": source, "claims": [claim]})
            self.assertEqual(checked["outcome"], "passed")
            self.assertEqual(checked["extracts"][0]["hit"]["material_type"], "raw_provision")
            self.assertFalse(checked["assurance"]["publishable"])


if __name__ == "__main__":
    unittest.main()
