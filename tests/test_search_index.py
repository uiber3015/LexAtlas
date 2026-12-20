"""All writes are confined to temporary fixtures, never the repository databases."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import common  # noqa: E402
import search_index as search  # noqa: E402


class SearchIndexTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="检索 %_ ")
        self.directory = Path(self.tmp.name)
        self.source_path = self.directory / "source %_ 中文.sqlite"
        self.index_path = self.directory / "search %_ 中文.sqlite"
        conn = sqlite3.connect(self.source_path)
        try:
            conn.executescript(common.SCHEMA)
            conn.executemany("INSERT INTO instrument VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                ("cn-law", "cn", "公司法", "zh", "/source/cn", "法律", "版本未知", "原目录", "需核实历史版本"),
                ("en-law", "us", "Companies Act", "en", "/source/us", "法律", "in force", "official", "no historical version"),
            ])
            self.bodies = {
                "cn-a": "股东有限责任。董事会决议。\n  原文空格不能变。",
                "cn-b": "股东承担有限责任，注册资本须缴纳。",
                "en-a": "Shareholder LIABILITY and corporate governance.",
                "en-b": "A literal rate_100% applies; C:\\Law\\Rules is the path.",
                "en-c": "A literal rateX100Z does not mean rate_100%.",
                "uni-a": "Điều lệ café cafe\u0301 ＡＢＣ 𠀀𠀁𠀂 😀😀😀 中文标点。",
                "uni-b": "CAFÉ is uppercase; not ASCII folding.",
                "draft-a": "原文完全不同，不包含摘要里的专有检索词。",
            }
            rows = []
            for number, (key, body) in enumerate(self.bodies.items(), 10):
                instrument = "cn-law" if key.startswith("cn-") or key == "draft-a" else "en-law"
                rows.append((key, instrument, number, f"Article {number}", f"Heading {number}", body, common.sha256(body), f"/raw/{key}.txt"))
            conn.executemany("INSERT INTO provision (id, instrument_id, number, number_label, title, body, body_sha256, path) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
            conn.execute("INSERT INTO digest VALUES (?, ?, ?, ?, ?, ?)", ("draft-a", "原文完全不同", 0, 6, "draftmagic 审定假象", "draft"))
            conn.commit()
        finally:
            conn.close()
        self.conn = sqlite3.connect(self.source_path.resolve().as_uri() + "?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA query_only = ON")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def mutate(self, sql, args=()):
        conn = sqlite3.connect(self.source_path)
        try:
            conn.execute(sql, args)
            conn.commit()
        finally:
            conn.close()

    def build(self, *, new_path=False):
        if not search.probe_fts5()["trigram"]:
            self.skipTest("Runtime has no FTS5 trigram; scan tests still run")
        if new_path:
            self.index_path = self.index_path.with_name(self.index_path.stem + "-rebuilt.sqlite")
        return search.build_index(self.conn, self.index_path)

    def query(self, text, **kwargs):
        kwargs.setdefault("index_path", self.index_path)
        return search.search_provisions(self.conn, text, **kwargs)

    @staticmethod
    def ids(result):
        return [row["id"] for row in result["rows"]]

    def assert_warning(self, result, fragment):
        self.assertTrue(any(fragment in warning for warning in result["warnings"]), result["warnings"])

    def test_probe_never_changes_source(self):
        before = self.source_path.read_bytes()
        probe = search.probe_fts5()
        self.assertEqual(set(probe), {"fts5", "trigram", "warnings"})
        self.assertEqual(self.source_path.read_bytes(), before)
        self.assertFalse(self.index_path.exists())

    def test_default_missing_index_is_read_only(self):
        before = self.source_path.read_bytes()
        files = set(self.directory.iterdir())
        statements = []
        self.conn.set_trace_callback(statements.append)
        with mock.patch.object(search, "DEFAULT_INDEX", self.index_path):
            result = search.search_provisions(self.conn, "有限责任", jurisdiction="cn", limit=1, offset=1)
        self.assertEqual(result["mode"], "scan")
        self.assertEqual(result["total"], 2)
        self.assertEqual(self.ids(result), ["cn-b"])
        self.assertEqual(set(result), {"rows", "total", "mode", "warnings"})
        self.assertEqual(set(result["rows"][0]), set(search.FIELDS))
        self.assertTrue(any("count(*)" in sql.lower() for sql in statements))
        self.assertTrue(any("LIMIT 1 OFFSET 1" in sql for sql in statements))
        self.assertFalse(any(sql.startswith(("INSERT", "UPDATE", "DELETE", "CREATE")) for sql in statements))
        self.assertEqual(self.source_path.read_bytes(), before)
        self.assertEqual(set(self.directory.iterdir()), files)
        self.assertEqual(self.conn.total_changes, 0)
        self.assertFalse(self.conn.in_transaction)
        self.assert_warning(result, "不自动创建")

    def test_explicit_source_scan_keeps_results_and_avoids_sidecar_work(self):
        self.build()
        expected = self.query("有限责任", jurisdiction="cn", limit=1, offset=1)
        before = self.source_path.read_bytes()
        with mock.patch.object(search, "_source_fingerprint", side_effect=AssertionError("whole corpus hash")), \
                mock.patch.object(search, "probe_fts5", side_effect=AssertionError("index probe")):
            actual = self.query("有限责任", jurisdiction="cn", limit=1, offset=1, use_index=False)
            self.assertEqual(actual["mode"], "scan")
            self.assertEqual(actual["rows"], expected["rows"])
            self.assertEqual(actual["total"], expected["total"])
            self.assertEqual(self.query("draftmagic", accepted_only=True, use_index=False)["total"], 0)
        self.assertEqual(before, self.source_path.read_bytes())
        self.mutate("UPDATE provision SET body='新正文独有词' WHERE id='cn-b'")
        actual = self.query("新正文独有词", use_index=False)
        self.assertEqual(self.ids(actual), ["cn-b"])
        self.assertEqual(actual["rows"][0]["body"], "新正文独有词")
        for invalid in (0, 1, None, "false"):
            with self.assertRaises(ValueError):
                self.query("有限责任", use_index=invalid)

    def test_short_chinese_and_english_scan(self):
        for term, expected in (("股东", ["cn-a", "cn-b"]), ("会", ["cn-a"]), ("A", None)):
            with self.subTest(term=term):
                result = self.query(term)
                self.assertEqual(result["mode"], "scan")
                self.assert_warning(result, "短词")
                if expected is not None:
                    self.assertEqual(self.ids(result), expected)
        self.build()
        self.assertEqual(self.query("股东")["mode"], "scan")
        self.assertEqual(self.query("shareholder a")["mode"], "scan")

    def test_literal_like_wildcards_backslash(self):
        for term in ("%", "_", "rate_100%", "100%", "C:\\Law\\Rules"):
            with self.subTest(term=term):
                result = self.query(term)
                expected = ["en-b", "en-c"] if term in ("%", "_", "rate_100%", "100%") else ["en-b"]
                self.assertEqual(self.ids(result), expected)
        self.assertEqual(search._like("a%_\\b"), "%a\\%\\_\\\\b%")
        self.assertEqual(self.query("rate_999%")["total"], 0)

    def test_sql_and_match_metacharacters_are_parameters(self):
        for text in ("' OR evilword=evilword --", '"* NOT x:y NEAR(a,b)', "'); DROP TABLE provision; --", "\"", "---"):
            with self.subTest(text=text):
                result = self.query(text, jurisdiction="cn' OR 1=1 --")
                self.assertEqual(result["total"], 0)
        self.assertEqual(self.query("有限责任", jurisdiction="cn' OR 1=1 --")["total"], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM provision").fetchone()[0], len(self.bodies))
        self.build()
        # OR and NOT are quoted literal words, not executable MATCH operators.
        self.assertEqual(self.query("evilword OR otherword", jurisdiction="cn")["total"], 0)
        self.assertEqual(self.query("evilword NOT otherword", jurisdiction="cn")["total"], 0)
        self.assertEqual(self.query("rate_100%")["mode"], "fts")

    def test_long_question_has_no_front_or_tail_truncation(self):
        background = "背景说明。" * 80
        for text in (background + "公司股东有限责任是什么？", "公司股东有限责任是什么？" + background):
            with self.subTest(position=text[:12]):
                result = self.query(text, jurisdiction="cn")
                self.assertIn("cn-a", self.ids(result))
                self.assertIn("cn-b", self.ids(result))
                self.assert_warning(result, "宽召回")
        self.build()
        result = self.query(background + "公司股东有限责任是什么？", jurisdiction="cn")
        self.assertEqual(result["mode"], "fts")
        self.assertIn("cn-a", self.ids(result))
        self.assertIn("cn-b", self.ids(result))

    def test_raw_unicode_not_normalized_or_folded(self):
        for term in ("café", "cafe\u0301", "Điều", "ＡＢＣ", "𠀀𠀁𠀂", "😀😀😀"):
            with self.subTest(term=term):
                result = self.query(term)
                self.assertEqual(self.ids(result), ["uni-a"])
                self.assertEqual(result["rows"][0]["body"], self.bodies["uni-a"])
        self.assertEqual(self.ids(self.query("CAFÉ")), ["uni-b"])
        self.assertEqual(self.query("ABC")["total"], 0)
        result = self.query("责任", jurisdiction="cn")
        row = result["rows"][0]
        self.assertEqual(row["body"], self.bodies[row["id"]])
        self.assertEqual(row["body_sha256"], common.sha256(row["body"]))
        self.assert_warning(result, "不证明法律结论")

    def test_english_case_and_instrument_title(self):
        self.assertEqual(self.ids(self.query("shareholder LIABILITY")), ["en-a"])
        self.assertEqual(self.query("Companies Act", jurisdiction="us")["total"], 5)
        self.assertEqual(self.query("有限责任", jurisdiction="unknown")["total"], 0)

    def test_accepted_only_has_no_draft_digest_leakage(self):
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                self.assertEqual(self.query("draftmagic", accepted_only=accepted)["total"], 0)
                result = self.query("原文完全不同", accepted_only=accepted)
                self.assertEqual(self.ids(result), ["draft-a"])
                self.assertNotIn("gloss_zh", result["rows"][0])
                self.assert_warning(result, "没有审定解释")
        self.assert_warning(self.query("原文完全不同", accepted_only=True), "草稿 digest")
        self.build()
        self.assertEqual(self.query("draftmagic", accepted_only=True)["total"], 0)
        self.assertEqual(self.query("原文完全不同", accepted_only=True)["mode"], "fts")
        self.mutate("UPDATE digest SET status = 'accepted'")
        self.assertEqual(self.query("draftmagic", accepted_only=True)["total"], 0)
        self.assertEqual(self.query("原文完全不同", accepted_only=True)["mode"], "fts")

    def test_no_digest_table_required(self):
        self.mutate("DROP TABLE digest")
        self.assertEqual(self.query("有限责任", accepted_only=True)["total"], 2)
        self.build()
        self.assertEqual(self.query("有限责任", accepted_only=True)["mode"], "fts")

    def test_input_bounds_and_no_silent_term_cutoff(self):
        self.assertEqual(self.query("  \n ")["total"], 0)
        for kwargs in ({"limit": -1}, {"offset": -1}, {"limit": True}, {"offset": "0; DROP TABLE provision"}, {"limit": 2**63}, {"accepted_only": "true"}, {"jurisdiction": None}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.query("公司", **kwargs)
        for text in (None, 3, "nul\x00term", " ".join(f"word{i}" for i in range(search.MAX_TERMS + 1))):
            with self.subTest(text=str(text)[:30]), self.assertRaises(ValueError):
                self.query(text)
        self.assertEqual(self.query("有限责任", limit=0)["rows"], [])
        self.assertEqual(self.query("有限责任", limit=0)["total"], 2)
        self.assertEqual(self.query("有限责任", offset=999)["rows"], [])
        self.assertEqual(self.query("有限责任", offset=999)["total"], 2)

    def test_fts_and_scan_have_identical_source_rows(self):
        self.build()
        source_before = self.source_path.read_bytes()
        index_before = self.index_path.read_bytes()
        for term in ("有限责任", "shareholder", "rate_100%", "C:\\Law\\Rules", "café", "CAFÉ", "cafe\u0301", "Điều", "ＡＢＣ", "𠀀𠀁𠀂", "😀😀😀", "Companies", "noexist"):
            with self.subTest(term=term):
                indexed = self.query(term)
                scan = self.query(term, index_path=self.directory / "missing.sqlite")
                self.assertEqual(indexed["mode"], "fts", indexed["warnings"])
                self.assertEqual(indexed["rows"], scan["rows"])
                self.assertEqual(indexed["total"], scan["total"])
        self.assertEqual(self.source_path.read_bytes(), source_before)
        self.assertEqual(self.index_path.read_bytes(), index_before)
        self.assertEqual(len(self.conn.execute("PRAGMA database_list").fetchall()), 1)
        self.assertFalse(self.conn.in_transaction)

    def test_db_pagination_count_stable_pages_both_modes(self):
        conn = sqlite3.connect(self.source_path)
        try:
            conn.executemany("INSERT INTO provision (id, instrument_id, number, number_label, title, body, body_sha256, path) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
                (f"page-{n:03d}", "cn-law", n, f"第{n}条", "", "paginationmarker", common.sha256("paginationmarker"), f"/raw/{n}")
                for n in range(73)
            ])
            conn.commit()
        finally:
            conn.close()
        self.build()
        for index_path, mode in ((self.index_path, "fts"), (self.directory / "missing.sqlite", "scan")):
            pages = []
            for offset in (0, 24, 48, 72, 96):
                result = self.query("paginationmarker", limit=24, offset=offset, index_path=index_path)
                self.assertEqual(result["mode"], mode)
                self.assertEqual(result["total"], 73)
                self.assertLessEqual(len(result["rows"]), 24)
                pages.extend(self.ids(result))
            self.assertEqual(pages, [f"page-{n:03d}" for n in range(73)])

    def test_nocase_jurisdiction_pages_follow_source_order(self):
        if not search.probe_fts5()["trigram"]:
            self.skipTest("Runtime has no FTS5 trigram")
        source = sqlite3.connect(":memory:")
        try:
            source.executescript(common.SCHEMA.replace("jurisdiction TEXT NOT NULL", "jurisdiction TEXT NOT NULL COLLATE NOCASE", 1))
            source.executemany("INSERT INTO instrument VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                ("law-a", "a", "Law A", "en", "/a", "law", "unknown", "source", "limit"),
                ("law-b", "B", "Law B", "en", "/b", "law", "unknown", "source", "limit"),
            ])
            body = "collationmarker"
            source.executemany("INSERT INTO provision (id, instrument_id, number, number_label, title, body, body_sha256, path) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
                ("page-a", "law-a", 1, "1", "", body, common.sha256(body), "/page-a"),
                ("page-b", "law-b", 1, "1", "", body, common.sha256(body), "/page-b"),
            ])
            source.commit()
            source.execute("PRAGMA query_only = ON")
            search.build_index(source, self.index_path)
            index_before = self.index_path.read_bytes()
            missing_path = self.directory / "missing.sqlite"
            for limit, offset, expected, mode in (
                (1, 0, ["page-a"], "scan"),
                (1, 1, ["page-b"], "scan"),
                (2, 0, ["page-a", "page-b"], "scan"),
                (1, 2, [], "fts"),
                (0, 1, [], "fts"),
            ):
                with self.subTest(limit=limit, offset=offset):
                    indexed = search.search_provisions(source, body, limit=limit, offset=offset, index_path=self.index_path)
                    scanned = search.search_provisions(source, body, limit=limit, offset=offset, index_path=missing_path)
                    self.assertEqual(self.ids(indexed), expected)
                    self.assertEqual(indexed["rows"], scanned["rows"])
                    self.assertEqual(indexed["total"], scanned["total"])
                    self.assertEqual(indexed["total"], 2)
                    self.assertEqual(indexed["mode"], mode)
                    if mode == "scan":
                        self.assert_warning(indexed, "索引页")
            self.assertEqual(self.index_path.read_bytes(), index_before)
            self.assertEqual(source.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertFalse(source.in_transaction)
        finally:
            source.close()

    def test_stale_body_same_count_even_if_stored_hash_unchanged(self):
        self.build()
        self.mutate("UPDATE provision SET body = ? WHERE id = ?", ("newfreshword", "cn-a"))
        result = self.query("newfreshword")
        self.assertEqual(result["mode"], "scan")
        self.assertEqual(self.ids(result), ["cn-a"])
        self.assert_warning(result, "陈旧")
        # Search does not repair or write either database.
        self.assertNotEqual(result["rows"][0]["body_sha256"], common.sha256(result["rows"][0]["body"]))
        old_path = self.index_path
        old_bytes = old_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "新的 index_path"):
            self.build()
        self.build(new_path=True)
        self.assertEqual(old_path.read_bytes(), old_bytes)
        self.assertEqual(self.query("newfreshword")["mode"], "fts")

    def test_stale_source_and_version_metadata(self):
        self.build()
        for sql, args in (
            ("UPDATE provision SET number_label = ? WHERE id = 'cn-a'", ("新条号",)),
            ("UPDATE provision SET path = ? WHERE id = 'cn-a'", ("/new/path",)),
            ("UPDATE instrument SET in_force_label = ? WHERE id = 'cn-law'", ("已废止",)),
            ("UPDATE instrument SET limitation = ? WHERE id = 'cn-law'", ("历史版本限制已变",)),
            ("UPDATE instrument SET in_force_source = ? WHERE id = 'cn-law'", ("new official URL",)),
            ("UPDATE instrument SET jurisdiction = ? WHERE id = 'cn-law'", ("new",)),
        ):
            with self.subTest(sql=sql):
                self.mutate(sql, args)
                result = self.query("有限责任")
                self.assertEqual(result["mode"], "scan")
                self.assert_warning(result, "陈旧")
                self.assert_warning(result, "新的 index_path")
                old_path = self.index_path
                old_bytes = old_path.read_bytes()
                self.build(new_path=True)
                self.assertEqual(old_path.read_bytes(), old_bytes)

    def test_index_for_another_source_is_rejected_even_same_contents(self):
        self.build()
        other = self.directory / "same-contents.sqlite"
        other.write_bytes(self.source_path.read_bytes())
        conn = sqlite3.connect(other.as_uri() + "?mode=ro", uri=True)
        try:
            result = search.search_provisions(conn, "有限责任", index_path=self.index_path)
            self.assertEqual(result["mode"], "scan")
            self.assertEqual(result["total"], 2)
            self.assert_warning(result, "来源")
        finally:
            conn.close()

    def test_sidecar_payload_cannot_spoof_page_or_query_source(self):
        self.build()
        for sql in (
            "UPDATE provision_fts SET id = 'foreign-id' WHERE id = 'cn-a'",
            "UPDATE provision_fts SET body = 'unrelated invented body' WHERE id = 'cn-a'",
            "UPDATE provision_fts SET jurisdiction = 'wrong' WHERE id = 'cn-a'",
            "DELETE FROM provision_fts WHERE id = 'cn-a'",
        ):
            with self.subTest(sql=sql):
                index = sqlite3.connect(self.index_path)
                try:
                    index.execute(sql)
                    index.commit()
                finally:
                    index.close()
                result = self.query("有限责任", jurisdiction="cn")
                self.assertEqual(result["mode"], "scan")
                self.assertEqual(self.ids(result), ["cn-a", "cn-b"])
                self.assertEqual(result["rows"][0]["body"], self.bodies["cn-a"])
                self.assert_warning(result, "索引记录")
                self.assert_warning(result, "新的 index_path")
                old_path = self.index_path
                old_bytes = old_path.read_bytes()
                self.build(new_path=True)
                self.assertEqual(old_path.read_bytes(), old_bytes)

    def test_missing_fts_and_trigram_fall_back(self):
        self.build()
        for capability in (
            {"fts5": False, "trigram": False, "warnings": ["no FTS5"]},
            {"fts5": True, "trigram": False, "warnings": ["no trigram"]},
        ):
            with self.subTest(capability=capability), mock.patch.object(search, "probe_fts5", return_value=capability):
                result = self.query("有限责任")
                self.assertEqual(result["mode"], "scan")
                self.assertEqual(result["total"], 2)
                missing = self.directory / "must-not-create.sqlite"
                with self.assertRaises(RuntimeError):
                    search.build_index(self.conn, missing)
                self.assertFalse(missing.exists())

    def test_malformed_missing_table_and_incompatible_index_fallback(self):
        self.index_path.write_bytes(b"not SQLite")
        result = self.query("有限责任")
        self.assertEqual(result["mode"], "scan")
        self.assertEqual(result["total"], 2)
        self.assert_warning(result, "索引")
        self.index_path.unlink()
        index = sqlite3.connect(self.index_path)
        index.close()
        self.assertEqual(self.query("有限责任")["mode"], "scan")
        self.index_path.unlink()
        self.build()
        index = sqlite3.connect(self.index_path)
        try:
            index.execute("UPDATE metadata SET value = 'future-version' WHERE key = 'format_version'")
            index.commit()
        finally:
            index.close()
        self.assertEqual(self.query("有限责任")["mode"], "scan")

    def test_source_join_rechecks_fts_candidates_with_same_count_and_page_predicate(self):
        self.build()
        # FTS folds non-ASCII case; source LIKE must still enforce raw semantics.
        result = self.query("café", jurisdiction="us", limit=1, offset=0)
        self.assertEqual(result["mode"], "fts")
        self.assertEqual(result["total"], 1)
        self.assertEqual(self.ids(result), ["uni-a"])
        self.assertEqual(self.query("CAFÉ", jurisdiction="us")["total"], 1)
        self.assertEqual(self.query("café", jurisdiction="cn")["total"], 0)

    def test_existing_caller_transaction_preserved(self):
        self.build()
        self.conn.execute("BEGIN")
        try:
            result = self.query("有限责任")
            self.assertEqual(result["mode"], "fts")
            self.assertEqual(result["total"], 2)
            self.assertTrue(self.conn.in_transaction)
            self.assertEqual(len(self.conn.execute("PRAGMA database_list").fetchall()), 1)
        finally:
            self.conn.rollback()

    def test_build_is_atomic_explicit_and_never_overwrites_source(self):
        self.build()
        source_before = self.source_path.read_bytes()
        before = self.index_path.read_bytes()
        files = set(self.directory.iterdir())
        with mock.patch.object(search, "_records") as records:
            with self.assertRaisesRegex(ValueError, "新的 index_path"):
                search.build_index(self.conn, self.index_path)
            records.assert_not_called()
        self.assertEqual(self.index_path.read_bytes(), before)
        self.assertEqual(set(self.directory.iterdir()), files)
        failed_path = self.directory / "failed.sqlite"
        with mock.patch.object(search, "_records", side_effect=RuntimeError("injected build failure")):
            with self.assertRaises(RuntimeError):
                search.build_index(self.conn, failed_path)
        self.assertFalse(failed_path.exists())
        self.assertEqual(self.index_path.read_bytes(), before)
        self.assertFalse(list(self.directory.glob(".search-*")))
        with self.assertRaises(ValueError):
            search.build_index(self.conn, self.source_path)
        with self.assertRaises(ValueError):
            search.build_index(self.conn, search.DEFAULT_SOURCE)
        with self.assertRaises(ValueError):
            search.build_index(self.conn, self.directory / "missing-parent" / "index.sqlite")
        unrelated = self.directory / "unrelated.sqlite"
        conn = sqlite3.connect(unrelated)
        try:
            conn.execute("CREATE TABLE private_data (secret TEXT)")
            conn.execute("INSERT INTO private_data VALUES ('keep me')")
            conn.commit()
        finally:
            conn.close()
        unrelated_before = unrelated.read_bytes()
        with self.assertRaisesRegex(ValueError, "新的 index_path"):
            search.build_index(self.conn, unrelated)
        self.assertEqual(unrelated.read_bytes(), unrelated_before)
        new_path = self.directory / "new-index.sqlite"
        with mock.patch.object(search, "DEFAULT_INDEX", new_path):
            built = search.build_index(self.conn)
        self.assertEqual(built["index_path"], str(new_path.resolve()))
        self.assertEqual(built["rows"], len(self.bodies))
        self.assertEqual(len(built["fingerprint"]), 64)
        self.assertEqual(self.index_path.read_bytes(), before)
        self.assertEqual(self.source_path.read_bytes(), source_before)
        self.assertEqual(self.query("有限责任", index_path=new_path)["mode"], "fts")
        self.assertEqual(self.conn.total_changes, 0)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 1)

    def test_atomic_publish_preserves_concurrently_created_sqlite(self):
        if not search.probe_fts5()["trigram"]:
            self.skipTest("Runtime has no FTS5 trigram")
        source_before = self.source_path.read_bytes()
        link = search.os.link
        concurrent_bytes = []

        def create_before_publish(temporary, target):
            self.assertFalse(Path(target).exists())
            index = sqlite3.connect(Path(temporary).as_uri() + "?mode=ro", uri=True)
            try:
                self.assertEqual(index.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(index.execute("SELECT count(*) FROM provision_fts").fetchone()[0], len(self.bodies))
            finally:
                index.close()
            conn = sqlite3.connect(target)
            try:
                conn.execute("CREATE TABLE private_data (secret TEXT)")
                conn.execute("INSERT INTO private_data VALUES ('concurrent data')")
                conn.commit()
            finally:
                conn.close()
            concurrent_bytes.append(Path(target).read_bytes())
            return link(temporary, target)

        with mock.patch.object(search.os, "link", side_effect=create_before_publish) as publish:
            with self.assertRaisesRegex(ValueError, "新的 index_path"):
                search.build_index(self.conn, self.index_path)
            publish.assert_called_once()
        self.assertEqual(self.index_path.read_bytes(), concurrent_bytes[0])
        conn = sqlite3.connect(self.index_path.as_uri() + "?mode=ro", uri=True)
        try:
            self.assertEqual(conn.execute("SELECT secret FROM private_data").fetchall(), [("concurrent data",)])
        finally:
            conn.close()
        self.assertEqual(self.source_path.read_bytes(), source_before)
        self.assertFalse(list(self.directory.glob(".search-*")))
        old_path = self.index_path
        self.build(new_path=True)
        self.assertEqual(old_path.read_bytes(), concurrent_bytes[0])
        self.assertEqual(self.query("有限责任")["mode"], "fts")

    def test_failed_exclusive_publish_does_not_fall_back_to_overwrite(self):
        if not search.probe_fts5()["trigram"]:
            self.skipTest("Runtime has no FTS5 trigram")
        source_before = self.source_path.read_bytes()
        files = set(self.directory.iterdir())
        with mock.patch.object(search.os, "link", side_effect=OSError("exclusive publish unavailable")):
            with self.assertRaisesRegex(OSError, "exclusive publish unavailable"):
                search.build_index(self.conn, self.index_path)
        self.assertEqual(set(self.directory.iterdir()), files)
        self.assertEqual(self.source_path.read_bytes(), source_before)

    def test_memory_source_plain_tuple_factory_and_source_identity(self):
        self.build()
        memory = sqlite3.connect(":memory:")
        try:
            memory.executescript(common.SCHEMA)
            memory.execute("INSERT INTO instrument SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?", ("m", "cn", "memory", "zh", "/m", "law", "unknown", "source", "limit"))
            body = "memorysearch 股东有限责任"
            memory.execute("INSERT INTO provision (id, instrument_id, number, number_label, title, body, body_sha256, path) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", ("m-p", "m", 1, "1", "", body, common.sha256(body), "/m-p"))
            memory.commit()
            memory.execute("PRAGMA query_only = ON")
            path = self.directory / "memory-index.sqlite"
            search.build_index(memory, path)
            result = search.search_provisions(memory, "memorysearch", index_path=path)
            self.assertEqual(result["mode"], "fts", result["warnings"])
            self.assertEqual(self.ids(result), ["m-p"])
            self.assertIsNone(memory.row_factory)
        finally:
            memory.close()

    def test_cli_search_does_not_build_and_build_is_explicit(self):
        environment = {**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        module = Path(search.__file__).resolve()
        base = [sys.executable, "-B", str(module)]
        source_before = hashlib.sha256(self.source_path.read_bytes()).hexdigest()
        command = [*base, "search", "有限责任", "--source", str(self.source_path), "--index-path", str(self.index_path), "--limit", "1"]
        process = subprocess.run(command, env=environment, capture_output=True, text=True, encoding="utf-8", check=True)
        self.assertEqual(json.loads(process.stdout)["mode"], "scan")
        self.assertFalse(self.index_path.exists())
        if search.probe_fts5()["trigram"]:
            build_command = [*base, "build", "--source", str(self.source_path), "--index-path", str(self.index_path)]
            subprocess.run(build_command, env=environment, capture_output=True, check=True)
            index_before = self.index_path.read_bytes()
            process = subprocess.run(command, env=environment, capture_output=True, text=True, encoding="utf-8", check=True)
            self.assertEqual(json.loads(process.stdout)["mode"], "fts")
            process = subprocess.run(build_command, env=environment, capture_output=True, text=True, encoding="utf-8")
            self.assertNotEqual(process.returncode, 0)
            self.assertIn("新的 index_path", process.stderr)
            self.assertEqual(self.index_path.read_bytes(), index_before)
            new_path = self.directory / "cli-rebuilt.sqlite"
            subprocess.run([*base, "build", "--source", str(self.source_path), "--index-path", str(new_path)], env=environment, capture_output=True, check=True)
            self.assertEqual(self.query("有限责任", index_path=new_path)["mode"], "fts")
            self.assertEqual(self.index_path.read_bytes(), index_before)
        self.assertEqual(hashlib.sha256(self.source_path.read_bytes()).hexdigest(), source_before)
        absent = self.directory / "absent-source.sqlite"
        process = subprocess.run([*base, "search", "query", "--source", str(absent)], env=environment, capture_output=True)
        self.assertNotEqual(process.returncode, 0)
        self.assertFalse(absent.exists())

    def test_index_page_ids_must_match_this_source_query(self):
        self.build()
        execute = search._execute

        def altered(conn, sql, args=()):
            if sql.startswith("SELECT f.id"):
                return iter([("en-a",)])  # Real row, but from an unrelated query.
            return execute(conn, sql, args)

        with mock.patch.object(search, "_execute", side_effect=altered):
            result = self.query("café", jurisdiction="us", limit=1)
        self.assertEqual(result["mode"], "scan")
        self.assertEqual(self.ids(result), ["uni-a"])
        self.assert_warning(result, "索引页")

    def test_matching_ids_from_wrong_page_fall_back_to_source_page(self):
        self.build()
        execute = search._execute
        for offset, wrong_id, expected_id in ((0, "cn-b", "cn-a"), (1, "cn-a", "cn-b")):
            with self.subTest(offset=offset):
                def altered(conn, sql, args=()):
                    if sql.startswith("SELECT f.id"):
                        return iter([(wrong_id,)])
                    return execute(conn, sql, args)

                with mock.patch.object(search, "_execute", side_effect=altered):
                    result = self.query("有限责任", jurisdiction="cn", limit=1, offset=offset)
                self.assertEqual(result["mode"], "scan")
                self.assertEqual(result["total"], 2)
                self.assertEqual(self.ids(result), [expected_id])
                self.assert_warning(result, "索引页")

    def test_index_count_must_match_source_query(self):
        self.build()
        execute = search._execute

        def altered(conn, sql, args=()):
            if sql.startswith("SELECT count(*) FROM provision_fts"):
                return execute(conn, "SELECT 0")
            return execute(conn, sql, args)

        with mock.patch.object(search, "_execute", side_effect=altered):
            result = self.query("有限责任", jurisdiction="cn")
        self.assertEqual(result["mode"], "scan")
        self.assertEqual(result["total"], 2)
        self.assert_warning(result, "索引命中数量")

    def test_plain_file_connection_requires_no_uri_open_flag(self):
        self.build()
        conn = sqlite3.connect(self.source_path)
        try:
            conn.execute("PRAGMA query_only = ON")
            result = search.search_provisions(conn, "有限责任", index_path=self.index_path)
            self.assertEqual(result["mode"], "fts")
            self.assertEqual(self.ids(result), ["cn-a", "cn-b"])
            self.assertEqual(conn.total_changes, 0)
            self.assertEqual(len(conn.execute("PRAGMA database_list").fetchall()), 1)
        finally:
            conn.close()

    def test_fts_zero_limit_and_beyond_last_page(self):
        self.build()
        for kwargs in ({"limit": 0}, {"offset": 999}):
            with self.subTest(kwargs=kwargs):
                result = self.query("有限责任", **kwargs)
                self.assertEqual(result["mode"], "fts")
                self.assertEqual(result["total"], 2)
                self.assertEqual(result["rows"], [])


class SearchCandidatesTest(unittest.TestCase):
    # Reuse only fixture helpers, not the legacy test methods: all legacy tests
    # remain unchanged and run once, alongside this independent API suite.
    setUp = SearchIndexTest.setUp
    tearDown = SearchIndexTest.tearDown
    mutate = SearchIndexTest.mutate
    ids = staticmethod(SearchIndexTest.ids)
    assert_warning = SearchIndexTest.assert_warning

    def query(self, keywords, **kwargs):
        kwargs.setdefault("jurisdictions", ["cn", "us"])
        return search.search_candidates(self.conn, keywords, **kwargs)

    def add_provisions(self, rows):
        conn = sqlite3.connect(self.source_path)
        try:
            conn.executemany("""INSERT INTO provision
                (id, instrument_id, number, number_label, title, body, body_sha256, path)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", [
                    (key, instrument, number, label, title, body, common.sha256(body), f"/raw/{key}")
                    for key, instrument, number, label, title, body in rows
                ])
            conn.commit()
        finally:
            conn.close()

    def test_full_short_phrases_not_trigrams_or_translation(self):
        for keywords, expected in (
            (["会"], ["cn-a"]),
            (["股东"], ["cn-a", "cn-b"]),
            (["有限责任"], ["cn-a", "cn-b"]),
            (["股东有限责任"], ["cn-a"]),
            (["股东承担有限责任"], ["cn-b"]),
            (["股东有限责任是什么？"], []),
            (["股东 有限责任"], []),
            ([" 股东"], []),
            (["Shareholder LIABILITY"], ["en-a"]),
            (["corporate governance"], ["en-a"]),
            (["股东责任", "patent"], []),
        ):
            with self.subTest(keywords=keywords):
                self.assertEqual(self.ids(self.query(keywords)), expected)
        result = self.query(["Companies Act"], jurisdictions=["us"])
        self.assertEqual(len(result["rows"]), 5)
        self.assertTrue(all(row["score"] == 2 for row in result["rows"]))

    def test_multiple_jurisdictions_are_mandatory_and_never_broadened(self):
        keywords = ["有限责任", "shareholder"]
        self.assertEqual(self.ids(self.query(keywords)), ["cn-a", "cn-b", "en-a"])
        self.assertEqual(self.ids(self.query(keywords, jurisdictions=["cn"])), ["cn-a", "cn-b"])
        self.assertEqual(self.ids(self.query(keywords, jurisdictions=["us"])), ["en-a"])
        self.assertEqual(self.ids(self.query(keywords, jurisdictions=["unknown", "cn", "cn"])), ["cn-a", "cn-b"])
        empty = self.query(keywords, jurisdictions=["unknown"])
        self.assertEqual(empty["rows"], [])
        self.assertFalse(empty["has_more"])
        self.assertIsNone(empty["next_offset"])
        with self.assertRaises(TypeError):
            search.search_candidates(self.conn, keywords)
        statements = []
        self.conn.set_trace_callback(statements.append)
        self.query(keywords, jurisdictions=["cn", "us"])
        sql = next(sql for sql in statements if sql.lstrip().startswith("WITH"))
        self.assertIn("p.instrument_id IN (SELECT id FROM main.instrument WHERE jurisdiction IN ('cn','us'))", sql)
        self.assertIn("i.jurisdiction IN ('cn','us')", sql)

    def test_any_all_across_fields_and_number_labels(self):
        self.assertEqual(self.ids(self.query(["股东", "shareholder"], match="any")), ["cn-a", "cn-b", "en-a"])
        self.assertEqual(self.ids(self.query(["股东", "shareholder"], match="all")), [])
        both = self.query(["公司法", "有限责任"], match="all")
        self.assertEqual(self.ids(both), ["cn-a", "cn-b"])
        self.assertTrue(all(row["score"] == 3 for row in both["rows"]))
        self.assertEqual(self.ids(self.query(["Article 10", "有限责任"], match="all")), ["cn-a"])
        label = self.query(["Article 10"])
        self.assertEqual(self.ids(label), ["cn-a"])
        self.assertEqual(label["rows"][0]["score"], 0)
        self.mutate("UPDATE provision SET title = 'headingmarker' WHERE id = 'en-a'")
        cross_field = self.query(["headingmarker", "corporate governance"], match="all")
        self.assertEqual(self.ids(cross_field), ["en-a"])
        self.assertEqual(cross_field["rows"][0]["score"], 5)

    def test_score_prioritizes_title_then_instrument_then_body(self):
        self.mutate("UPDATE instrument SET title = 'ranktoken Law' WHERE id = 'en-law'")
        self.add_provisions([
            ("rank-7", "en-law", 0, "0", "ranktoken", "ranktoken"),
            ("rank-5", "cn-law", 0, "0", "ranktoken", "ranktoken"),
            ("rank-4", "cn-law", 1, "1", "ranktoken", "other"),
            ("rank-3", "en-law", 1, "1", "other", "ranktoken"),
            ("rank-1", "cn-law", 2, "2", "other", "ranktoken"),
            ("rank-0", "cn-law", 3, "ranktoken", "other", "other"),
        ])
        result = self.query(["ranktoken"], limit=50)
        self.assertEqual(self.ids(result), ["rank-7", "rank-5", "rank-4", "rank-3", "en-a", "en-b", "en-c", "uni-a", "uni-b", "rank-1", "rank-0"])
        self.assertEqual([row["score"] for row in result["rows"]], [7, 5, 4, 3, 2, 2, 2, 2, 2, 1, 0])
        for row in result["rows"]:
            self.assertIs(type(row["score"]), int)
            self.assertEqual(set(row), {*search.FIELDS, "score"})
        self.assertEqual(set(result), {"rows", "has_more", "next_offset", "mode", "warnings"})
        self.assertEqual(result["mode"], "bounded_scan")
        self.assert_warning(result, "不证明法律结论")
        self.assert_warning(result, "没有审定解释")
        self.assert_warning(result, "不是法律相关性认证")
        self.assert_warning(result, "未分词或翻译")
        # Pagination follows score, not the physical or jurisdiction-first order.
        self.assertEqual(self.ids(self.query(["ranktoken"], limit=1, offset=2)), ["rank-4"])

    def test_stable_order_ties_use_jurisdiction_instrument_number_id(self):
        self.mutate("""INSERT INTO instrument VALUES
            ('cn-other', 'cn', 'Other Law', 'zh', '/other', 'law', 'unknown', 'source', 'limit')""")
        self.add_provisions([
            ("tie-us", "en-law", -1, "-1", "", "tietoken"),
            ("tie-other", "cn-other", -1, "-1", "", "tietoken"),
            ("tie-z", "cn-law", 2, "2", "", "tietoken"),
            ("tie-b", "cn-law", 1, "1", "", "tietoken"),
            ("tie-a", "cn-law", 1, "1", "", "tietoken"),
        ])
        expected = ["tie-a", "tie-b", "tie-z", "tie-other", "tie-us"]
        self.assertEqual(self.ids(self.query(["tietoken"], jurisdictions=["us", "cn"])), expected)
        self.assertEqual([self.ids(self.query(["tietoken"], limit=1, offset=n))[0] for n in range(5)], expected)

    def test_limit_plus_one_pagination_without_count(self):
        self.add_provisions([
            (f"page-{n:03d}", "cn-law", n, str(n), "", "pagetoken")
            for n in range(73)
        ])
        statements = []
        self.conn.set_trace_callback(statements.append)
        pages = []
        for offset, length, more in ((0, 24, True), (24, 24, True), (48, 24, True), (72, 1, False), (96, 0, False)):
            result = self.query(["pagetoken"], limit=24, offset=offset)
            self.assertEqual(len(result["rows"]), length)
            self.assertIs(result["has_more"], more)
            self.assertEqual(result["next_offset"], offset + length if more else None)
            pages.extend(self.ids(result))
        self.assertEqual(pages, [f"page-{n:03d}" for n in range(73)])
        self.assertEqual(sum(sql.lstrip().startswith("WITH") for sql in statements), 5)
        self.assertFalse(any("count(" in sql.lower() for sql in statements))
        self.assertTrue(any("LIMIT 25 OFFSET 24" in sql for sql in statements))
        # An exact full final page has no false-positive continuation.
        final = self.query(["pagetoken"], limit=1, offset=72)
        self.assertFalse(final["has_more"])
        self.assertIsNone(final["next_offset"])

    def test_injection_and_match_syntax_are_complete_bound_literals(self):
        phrase = "' OR 1=1 --"
        self.mutate("UPDATE provision SET body = ? WHERE id = 'cn-a'", (phrase,))
        self.assertEqual(self.ids(self.query([phrase], jurisdictions=["cn"])), ["cn-a"])
        for keyword in ('"* NOT x:y NEAR(a,b)', "'); DROP TABLE provision; --", "evilword OR otherword"):
            with self.subTest(keyword=keyword):
                self.assertEqual(self.ids(self.query([keyword])), [])
        self.assertEqual(self.ids(self.query([phrase], jurisdictions=["cn' OR 1=1 --"])), [])
        self.assertEqual(self.ids(self.query(["Companies Act"], jurisdictions=["us') OR 1=1 --"])), [])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM provision").fetchone()[0], len(self.bodies))

    def test_percent_underscore_backslash_are_literal_not_wildcards(self):
        literal = "rate_777% C:\\Test\\Rules"
        self.add_provisions([
            ("wild-actual", "en-law", 1, "1", "", literal),
            ("wild-decoy", "en-law", 2, "2", "", "rateX777Z C:TestRules"),
        ])
        for keyword in ("rate_777%", "_777%", "777%", "C:\\Test\\Rules", literal):
            with self.subTest(keyword=keyword):
                self.assertEqual(self.ids(self.query([keyword])), ["wild-actual"])
        result = self.query(["_777%", "C:\\Test\\Rules"], match="all")
        self.assertEqual(self.ids(result), ["wild-actual"])
        self.assertEqual(self.ids(self.query(["rate_999%"])), [])
        self.assertEqual(self.ids(self.query(["%", "_", "\\"], match="all")), ["wild-actual", "en-b"])

    def test_unicode_raw_rows_are_not_normalized_or_truncated(self):
        for keyword in ("café", "cafe\u0301", "Điều", "ＡＢＣ", "𠀀𠀁𠀂", "😀😀😀", "café cafe\u0301"):
            with self.subTest(keyword=keyword):
                result = self.query([keyword])
                self.assertEqual(self.ids(result), ["uni-a"])
                self.assertEqual(result["rows"][0]["body"], self.bodies["uni-a"])
                self.assertEqual(result["rows"][0]["body_sha256"], common.sha256(self.bodies["uni-a"]))
        self.assertEqual(self.ids(self.query(["CAFÉ"])), ["uni-b"])
        self.assertEqual(self.ids(self.query(["ABC"])), [])
        self.assertEqual(self.ids(self.query(["café", "cafe\u0301"], match="all")), ["uni-a"])
        huge = "payloadtoken\n  " + "原文𠀀 e\u0301\n" * 20_000
        self.add_provisions([
            ("payload-a", "cn-law", 1, "第1条", "", huge),
            ("payload-b", "cn-law", 2, "第2条", "", huge + "尾"),
        ])
        with mock.patch.object(search, "_execute", wraps=search._execute) as execute:
            page = self.query(["payloadtoken"], limit=1)
        self.assertEqual(self.ids(page), ["payload-a"])
        self.assertEqual(page["rows"][0]["body"], huge)
        self.assertTrue(page["has_more"])
        calls = [call for call in execute.call_args_list if call.args[1].lstrip().startswith("WITH")]
        self.assertEqual(len(calls), 1)
        sql, args = calls[0].args[1:]
        keys = sql.split(")\n    SELECT", 1)[0]
        self.assertNotIn("body_sha256", keys)
        self.assertNotIn("p.path", keys)
        self.assertIn("SELECT p.id, p.instrument_id, p.number, i.jurisdiction", keys)
        self.assertIn("EXISTS(SELECT 1 FROM candidate_keys LIMIT 1 OFFSET ?)", sql)
        self.assertIn("number, id LIMIT ?\n    ) page\n    JOIN main.provision", sql)
        self.assertEqual(args[-4:], [2, 0, 1, 1])

    def test_input_budget_rejects_invalid_requests_before_sql(self):
        invalid = [
            {"keywords": None}, {"keywords": "patent"}, {"keywords": []},
            {"keywords": {}}, {"keywords": {"patent"}}, {"keywords": [1]},
            {"keywords": [""]}, {"keywords": [" \n "]}, {"keywords": ["nul\x00term"]},
            {"keywords": ["x" * 201]}, {"keywords": ["😀" * 201]},
            {"keywords": ["term"] * 17},
            {"jurisdictions": None}, {"jurisdictions": "cn"}, {"jurisdictions": []},
            {"jurisdictions": {}}, {"jurisdictions": [None]}, {"jurisdictions": [""]},
            {"jurisdictions": [" \n "]}, {"jurisdictions": ["cn\x00us"]},
            {"match": "ANY"}, {"match": "none"}, {"match": None}, {"match": []},
            {"limit": 0}, {"limit": -1}, {"limit": 51}, {"limit": True},
            {"limit": 1.0}, {"limit": "1"}, {"limit": 2**63},
            {"offset": -1}, {"offset": True}, {"offset": 1.0}, {"offset": "0"},
            {"offset": search.MAX_CANDIDATE_OFFSET + 1}, {"offset": 2**63},
        ]
        with mock.patch.object(search, "_execute") as execute:
            for kwargs in invalid:
                args = {"keywords": ["股东"], "jurisdictions": ["cn"], **kwargs}
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    search.search_candidates(self.conn, **args)
            execute.assert_not_called()

    def test_exact_budget_boundaries_are_not_silently_cut(self):
        phrase = "界" * 199 + "尾"
        self.mutate("UPDATE provision SET body = ? WHERE id = 'cn-a'", (phrase,))
        self.assertEqual(self.ids(self.query([phrase], limit=1)), ["cn-a"])
        self.assertEqual(self.ids(self.query(["noexist"] * 15 + [phrase], limit=50)), ["cn-a"])
        self.assertEqual(self.ids(self.query([phrase] * 16, match="all")), ["cn-a"])
        self.assertEqual(self.ids(self.query((phrase,), jurisdictions=("cn",))), ["cn-a"])
        beyond = self.query([phrase], offset=search.MAX_CANDIDATE_OFFSET)
        self.assertEqual(beyond["rows"], [])
        self.assertFalse(beyond["has_more"])
        self.assertIsNone(beyond["next_offset"])
        # Budget boundary with real remaining hits is explicit and never lies
        # that the corpus has ended or silently lowers the requested page size.
        self.add_provisions([
            (f"budget-{n:05d}", "cn-law", n, str(n), "", "budgettoken")
            for n in range(search.MAX_CANDIDATE_OFFSET + 3)
        ])
        boundary = self.query(["budgettoken"], limit=1, offset=search.MAX_CANDIDATE_OFFSET)
        self.assertEqual(len(boundary["rows"]), 1)
        self.assertTrue(boundary["has_more"])
        self.assertEqual(boundary["next_offset"], search.MAX_CANDIDATE_OFFSET + 1)
        self.assert_warning(boundary, "越界请求将被拒绝")
        with self.assertRaises(ValueError):
            self.query(["budgettoken"], offset=boundary["next_offset"])

    def test_read_only_single_select_no_fingerprint_build_probe_or_sidecar(self):
        self.index_path.write_bytes(b"unusable sidecar must not be opened")
        before = self.source_path.read_bytes()
        index_before = self.index_path.read_bytes()
        files = set(self.directory.iterdir())
        statements = []
        self.conn.set_trace_callback(statements.append)
        with mock.patch.object(search, "_source_fingerprint", side_effect=AssertionError("full source fingerprint")), \
                mock.patch.object(search, "_fingerprint", side_effect=AssertionError("payload fingerprint")), \
                mock.patch.object(search, "_records", side_effect=AssertionError("full records")), \
                mock.patch.object(search, "build_index", side_effect=AssertionError("build")), \
                mock.patch.object(search, "probe_fts5", side_effect=AssertionError("probe")), \
                mock.patch.object(search, "_indexed_page", side_effect=AssertionError("sidecar")), \
                mock.patch.object(search, "_page", side_effect=AssertionError("count scan")), \
                mock.patch.object(search.sqlite3, "connect", side_effect=AssertionError("new connection")):
            result = self.query(["有限责任"])
        self.assertEqual(self.ids(result), ["cn-a", "cn-b"])
        self.assertEqual(len(statements), 3)
        self.assertTrue(statements[0].startswith("SAVEPOINT lg_snapshot_"))
        self.assertTrue(statements[1].startswith("WITH candidate_keys"))
        self.assertTrue(statements[2].startswith("RELEASE SAVEPOINT lg_snapshot_"))
        self.assertNotIn("count(", statements[1].lower())
        self.assertNotIn("digest", statements[1].lower())
        self.assertNotIn("sqlite_schema", statements[1].lower())
        self.assertEqual(self.source_path.read_bytes(), before)
        self.assertEqual(self.index_path.read_bytes(), index_before)
        self.assertEqual(set(self.directory.iterdir()), files)
        self.assertEqual(self.conn.total_changes, 0)
        self.assertIs(self.conn.row_factory, sqlite3.Row)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 1)
        self.assertEqual(len(self.conn.execute("PRAGMA database_list").fetchall()), 1)

    def test_no_digest_dependency_or_accepted_interpretation_leakage(self):
        self.assertEqual(self.ids(self.query(["draftmagic"])), [])
        self.mutate("UPDATE digest SET status = 'accepted'")
        self.assertEqual(self.ids(self.query(["draftmagic"])), [])
        self.mutate("DROP TABLE digest")
        result = self.query(["原文完全不同"])
        self.assertEqual(self.ids(result), ["draft-a"])
        self.assertEqual(set(result["rows"][0]), {*search.FIELDS, "score"})
        self.assert_warning(result, "没有审定解释")
        self.assertNotIn("gloss_zh", result["rows"][0])
        self.assertNotIn("digest", result["rows"][0])

    def test_outer_transaction_and_custom_row_factory_preserved(self):
        factory = lambda cursor, row: {"caller_only": row}
        self.conn.row_factory = factory
        self.conn.execute("BEGIN")
        try:
            result = self.query(["有限责任"])
            self.assertEqual(self.ids(result), ["cn-a", "cn-b"])
            self.assertTrue(self.conn.in_transaction)
            self.assertIs(self.conn.row_factory, factory)
            self.assertEqual(self.conn.total_changes, 0)
        finally:
            self.conn.rollback()
        self.assertIs(self.conn.row_factory, factory)

    def test_writable_outer_transaction_uncommitted_rows_are_visible_not_committed(self):
        conn = sqlite3.connect(self.source_path)
        try:
            conn.execute("BEGIN")
            conn.execute("UPDATE provision SET body = 'uncommittedtoken' WHERE id = 'cn-a'")
            changes = conn.total_changes
            result = search.search_candidates(conn, ["uncommittedtoken"], jurisdictions=["cn"])
            self.assertEqual(self.ids(result), ["cn-a"])
            self.assertTrue(conn.in_transaction)
            self.assertIsNone(conn.row_factory)
            self.assertEqual(conn.total_changes, changes)
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 0)
            conn.rollback()
        finally:
            conn.close()
        self.assertEqual(self.ids(self.query(["uncommittedtoken"])), [])
        self.assertEqual(self.ids(self.query(["股东有限责任"])), ["cn-a"])

    def test_failed_select_releases_snapshot_but_not_outer_transaction(self):
        execute = search._execute
        statements = []
        self.conn.set_trace_callback(statements.append)
        self.conn.execute("BEGIN")

        def fail_select(conn, sql, args=()):
            if sql.startswith("WITH"):
                raise sqlite3.OperationalError("injected read failure")
            return execute(conn, sql, args)

        try:
            with mock.patch.object(search, "_execute", side_effect=fail_select):
                with self.assertRaisesRegex(sqlite3.OperationalError, "injected read failure"):
                    self.query(["有限责任"])
            self.assertTrue(self.conn.in_transaction)
            self.assertIs(self.conn.row_factory, sqlite3.Row)
            self.assertTrue(statements[-1].startswith("RELEASE SAVEPOINT lg_snapshot_"))
            self.assertEqual(self.ids(self.query(["有限责任"])), ["cn-a", "cn-b"])
        finally:
            self.conn.rollback()


if __name__ == "__main__":
    unittest.main()
