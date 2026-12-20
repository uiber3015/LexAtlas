import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import common  # noqa: E402


class ConnectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "t.sqlite"
        conn = sqlite3.connect(self.path)
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.commit()
        conn.close()
        self.patch = mock.patch.object(common, "DB", self.path)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_default_is_read_only(self):
        conn = common.connect()
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO t VALUES (1)")
        finally:
            conn.close()

    def test_explicit_writable(self):
        conn = common.connect(writable=True)
        try:
            conn.execute("INSERT INTO t VALUES (1)")
            conn.commit()
        finally:
            conn.close()

    def test_missing_db_is_not_created(self):
        missing = Path(self.tmp.name) / "missing.sqlite"
        with mock.patch.object(common, "DB", missing):
            for writable in (False, True):
                with self.assertRaises(sqlite3.OperationalError):
                    common.connect(writable=writable)
        self.assertFalse(missing.exists())

    def test_uri_preserves_special_characters(self):
        path = Path(self.tmp.name) / "中文 #?.sqlite"
        if sys.platform == "win32":
            path = Path(self.tmp.name) / "中文 #.sqlite"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.close()
        with mock.patch.object(common, "DB", path):
            conn = common.connect()
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM t").fetchone()[0], 0)
            finally:
                conn.close()


class MaterialTest(unittest.TestCase):
    def test_text_segments_reassemble_exact_unicode_source(self):
        text = "😀标题\r\n第一段\n\n第二段\u2028尾句"
        segments = common.text_segments(text)
        self.assertEqual("".join(part["quote"] for part in segments), text)
        for part in segments:
            self.assertEqual(text[part["start"]:part["end"]], part["quote"])
        self.assertEqual(common.text_segments(""), [])

    def test_chinese_thousands(self):
        self.assertEqual(common.cn_number("一千零二十六"), 1026)
        self.assertEqual(common.citation_numbers("依第一千零二十六条", "zh"), [(1026, "第一千零二十六条")])

    def test_compound_number_never_becomes_integer_target(self):
        text = "😀Điều 25a và Điều 25"
        found = common.citation_occurrences(text, "vi")
        self.assertEqual([item["number"] for item in found], ["25a", "25"])
        for item in found:
            self.assertEqual(text[item["start"]:item["end"]], item["quote"])
        self.assertEqual(common.citation_numbers(text, "vi"), [(25, "Điều 25")])
        self.assertEqual(common.citation_numbers(text, "en"), [])

    def test_only_known_bad_relation_quarantined(self):
        self.assertTrue(common.citation_quarantined("vn-enterprise-217", "vn-enterprise-35", "83/2015/QH13"))
        self.assertFalse(common.citation_quarantined("vn-enterprise-217", "vn-enterprise-35", "different source"))
        self.assertFalse(common.citation_quarantined("vn-enterprise-216", "vn-enterprise-35", "83/2015/QH13"))
        for number, source_law in ((23, "08/2017/QH14"), (74, "92/2015/QH13"),
                                   (43, "14/2017/QH14"), (19, "25/2018/QH14"), (3, "36/2018/QH14")):
            with self.subTest(number=number):
                target = f"vn-enterprise-{number}"
                self.assertTrue(common.citation_quarantined("vn-enterprise-217", target, source_law))
                self.assertFalse(common.citation_quarantined("vn-enterprise-217", target, "different source"))
                self.assertFalse(common.citation_quarantined("vn-enterprise-216", target, source_law))
        self.assertFalse(common.citation_quarantined("vn-enterprise-217", "vn-enterprise-88", "36/2018/QH14"))

    def test_material_signals_do_not_certify_full_judgments(self):
        material = common.case_material_info({"full_text": "澳大利亚联邦法院公开的裁判要旨。\n文本", "citations": "https://example.test/source"})
        self.assertEqual(material["material_type"], "catchwords")
        self.assertEqual(material["source_urls"], ["https://example.test/source"])
        self.assertEqual(material["source_review"], "not_checked")
        self.assertEqual(common.case_material_info({"full_text": "材料…"})["material_type"], "excerpt")
        self.assertEqual(common.case_material_info({"full_text": "正文"})["completeness"], "unverified")
        self.assertTrue(common.case_material_info({"full_text": "第四十三条第四款", "citations": "第四十三条第一款"})["citation_conflict"])

    def test_display_cleaning_does_not_change_original(self):
        source = "<p>甲&amp;乙</p><br>丙"
        self.assertEqual(common.display_text(source), "甲&乙\n\n丙")
        self.assertEqual(source, "<p>甲&amp;乙</p><br>丙")
        self.assertEqual(common.display_text("-"), "")
        self.assertEqual(common.display_text("<原文>"), "<原文>")


class QuoteTest(unittest.TestCase):
    def test_locate_quote(self):
        self.assertEqual(common.locate_quote("abcdefghij", "cdefghij"), (2, 10))
        self.assertIsNone(common.locate_quote("abcdefghij", "short"))


if __name__ == "__main__":
    unittest.main()
