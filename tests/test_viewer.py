"""Reader/security regressions use disposable SQLite only, never the source library."""
import hashlib
import html
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import common
import viewer


class DatabaseSelectionTest(unittest.TestCase):
    def test_reader_and_skill_use_same_case_library(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'demo' / 'pilot.sqlite'
            alternate = Path(folder) / 'custom.sqlite'
            env = dict(os.environ, LAW_GRAPH_DB=str(source), PYTHONUTF8='1')
            env.pop('LAW_GRAPH_CASES', None)
            for expected in (source.with_name('cases.sqlite'), alternate):
                with self.subTest(expected=expected):
                    if expected == alternate:
                        env['LAW_GRAPH_CASES'] = str(alternate)
                    result = subprocess.run(
                        [sys.executable, '-B', '-c',
                         'import viewer; print(viewer.CASE_DB); print(viewer.query_module().CASE_DB)'],
                        cwd=common.APP, env=env, capture_output=True, text=True, encoding='utf-8', check=True)
                    self.assertEqual(result.stdout.splitlines(), [str(expected)] * 2)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "library.sqlite"
        conn = sqlite3.connect(self.path)
        conn.executescript(common.SCHEMA)
        for side in ("kr", "in", "sa", "mm", "th"):
            conn.execute(f"ALTER TABLE question ADD COLUMN {side}_terms TEXT DEFAULT '[]'")
            conn.execute(f"ALTER TABLE question ADD COLUMN {side}_instruments TEXT DEFAULT '[]'")
        laws = {"cn": "cn-company", "vn": "vn-enterprise", "kr": "kr-company",
                "in": "in-companies", "sa": "sa-companies", "mm": "mm-companies", "th": "th-private"}
        self.body = '前言😀甲乙股东以出资为限承担有限责任。<原文>"结尾'
        self.quote = "😀甲乙股东以出资为限承担有限责任。"
        self.start = self.body.index(self.quote)
        self.end = self.start + len(self.quote)
        for side, law in laws.items():
            conn.execute("INSERT INTO instrument VALUES (?,?,?,?,?,?,?,?,?)",
                         (law, side, f'{side}公司法"<名称>', "zh", "fixture", "法律", "版本未知", "fixture", "无历史版本，须复核"))
            conn.execute("INSERT INTO provision VALUES (?,?,?,?,?,?,?,?)",
                         (law + "-1", law, 1, '第一条"<条名>', "fixture", "有限责任", self.body, common.sha256(self.body)))
        for law, side in (("cn-c001", "cn"), ("us-patent", "us")):
            body = "发明专利权的期限为二十年。保护期限需核查版本。"
            conn.execute("INSERT INTO instrument VALUES (?,?,?,?,?,?,?,?,?)",
                         (law, side, "专利法律", "zh", "fixture", "法律", "版本未知", "fixture", "无历史版本"))
            conn.execute("INSERT INTO provision VALUES (?,?,?,?,?,?,?,?)",
                         (law + "-42", law, 42, "第四十二条", "fixture", "专利保护期限", body, common.sha256(body)))
        for qid, title in (("q29", "股东对公司债务的有限责任"), ("q60", "发明专利权的保护期限"),
                           ("q64", "注册商标的有效期与续展"), ("q10", "公司住所"), ("q8", "法律的施行日期")):
            conn.execute("INSERT INTO question (id,text,cn_terms,vn_terms,cn_instruments,vn_instruments) VALUES (?,?,?,?,?,?)",
                         (qid, title, json.dumps([title, "有限责任", "发明专利", "期限"], ensure_ascii=False),
                          '["有限责任"]', json.dumps(["cn-company", "cn-c001"]), '["vn-enterprise"]'))
            for side, law in laws.items():
                if side not in ("cn", "vn"):
                    conn.execute(f"UPDATE question SET {side}_instruments = ? WHERE id = ?", (json.dumps([law]), qid))
        for fid, (side, law) in enumerate(laws.items(), 1):
            conn.execute("INSERT INTO finding (id,question_id,jurisdiction,provision_id,quote,quote_start,quote_end,gloss_zh,status) VALUES (?,?,?,?,?,?,?,?,?)",
                         (fid, "q29", side, law + "-1", self.quote, self.start, self.end, "DRAFT_FINDING_SECRET", "draft"))
            conn.execute("INSERT INTO digest VALUES (?,?,?,?,?,?)",
                         (law + "-1", self.quote, self.start, self.end, "DRAFT_DIGEST_SECRET", "draft"))
        body = conn.execute("SELECT body FROM provision WHERE id = 'cn-c001-42'").fetchone()[0]
        conn.execute("INSERT INTO finding (id,question_id,jurisdiction,provision_id,quote,quote_start,quote_end,gloss_zh,status) VALUES (?,?,?,?,?,?,?,?,?)",
                     (60, "q60", "cn", "cn-c001-42", body, 0, len(body), "发明专利保护期限", "draft"))
        conn.execute("INSERT INTO country_note (question_id,conclusion,note_zh,status) VALUES (?,?,?,?)",
                     ("q29", "equivalent", "中国：DRAFT_COUNTRY_SECRET。越南：DRAFT_COUNTRY_SECRET。", "draft"))
        conn.execute("INSERT INTO comparison (question_id,conclusion,note_zh,finding_ids,status) VALUES (?,?,?,?,?)",
                     ("q29", "equivalent", "DRAFT_COMPARISON_SECRET", "[1,2]", "draft"))
        conn.execute("INSERT INTO aspect (question_id,dimension,note_zh,status) VALUES (?,?,?,?)",
                     ("q29", "common", "DRAFT_ASPECT_SECRET", "draft"))
        conn.commit()
        conn.close()
        self.patches = [mock.patch.object(common, "DB", self.path), mock.patch.object(viewer, "DB", self.path),
                        mock.patch.object(viewer, "CASE_DB", Path(self.tmp.name) / "absent.sqlite"),
                        mock.patch.dict(os.environ, {"LAW_GRAPH_REVIEW_TOKEN": ""})]
        for patch in self.patches:
            patch.start()
        viewer.SESSIONS.clear()

    def tearDown(self):
        viewer.SESSIONS.clear()
        for patch in reversed(self.patches):
            patch.stop()
        self.tmp.cleanup()

    def update(self, sql, args=()):
        conn = sqlite3.connect(self.path)
        try:
            conn.execute(sql, args)
            conn.commit()
        finally:
            conn.close()

    def render(self, function, *args, **kwargs):
        conn = viewer.db()
        try:
            return function(conn, *args, **kwargs).decode("utf-8")
        finally:
            conn.close()

    def evidence(self, text):
        match = re.search(r'data-evidence="([^"]+)"', text)
        self.assertIsNotNone(match)
        return json.loads(html.unescape(match[1]))

    def research_context(self, text):
        values = re.findall(r'data-research-context="([^"]+)"', text)
        self.assertEqual(len(values), 1)
        return json.loads(html.unescape(values[0]))

    def assertNoDraft(self, text):
        for kind in ("FINDING", "DIGEST", "COUNTRY", "COMPARISON", "ASPECT"):
            self.assertNotIn("DRAFT_" + kind + "_SECRET", text)


class MapCatalogTest(Fixture):
    def test_map_topics_follow_catalog_membership_not_question_numbers(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript("CREATE TABLE qset_topic (key TEXT, title TEXT, position INTEGER);"
                               "CREATE TABLE qset_question (question_id TEXT, topic TEXT);")
            conn.executemany("INSERT INTO qset_topic VALUES (?,?,?)",
                             [("contract", "合同与买卖", 2), ("investment", "外商投资", 1)])
            conn.executemany("INSERT INTO qset_question VALUES (?,?)",
                             [("q29", "contract"), ("q60", "future")])
            conn.execute("INSERT INTO question (id,text,cn_terms,vn_terms,cn_instruments,vn_instruments) VALUES ('q133','新增问题','[]','[]','[]','[]')")
            conn.execute("INSERT INTO qset_question VALUES ('q133','investment')")
            conn.commit()
        with closing(viewer.db()) as conn:
            payload = viewer.map_payload(conn)
        questions = {row["id"]: row for row in payload["questions"]}
        self.assertEqual(questions["q29"]["topic"], "contract")
        self.assertEqual(questions["q133"]["topic"], "investment")
        self.assertEqual(questions["q60"]["topic"], "future")
        self.assertEqual(questions["q64"]["topic"], "unclassified")
        self.assertEqual([row["key"] for row in payload["topics"]][:2], ["investment", "contract"])
        self.assertEqual({row["key"] for row in payload["topics"]},
                         {"investment", "contract", "future", "unclassified"})
        self.assertNotIn("q8", questions)
        self.assertIn("cn-company", questions["q29"]["laws"])
        self.assertEqual(questions["q133"]["laws"], [])
        catalog = self.render(viewer.home, "show")
        self.assertIn('id="sec-investment"><h3>外商投资</h3>', catalog)
        self.assertIn('href="/q/q133?', catalog)
        self.assertEqual(catalog.count('class="qnum">133</span>'), 2)
        self.assertNotIn('href="/q/q8?', catalog)
        self.assertIn('id="sec-unclassified"', catalog)

    def test_map_without_catalog_keeps_legacy_and_unknown_topics(self):
        self.update("INSERT INTO question (id,text,cn_terms,vn_terms,cn_instruments,vn_instruments) VALUES ('q133','新增问题','[]','[]','[]','[]')")
        with closing(viewer.db()) as conn:
            payload = viewer.map_payload(conn)
        questions = {row["id"]: row for row in payload["questions"]}
        self.assertEqual(questions["q29"]["topic"], "company")
        self.assertEqual(questions["q60"]["topic"], "patent")
        self.assertEqual(questions["q133"]["topic"], "unclassified")
        self.assertIn("unclassified", {row["key"] for row in payload["topics"]})


class CaseMaterialTest(Fixture):
    def setUp(self):
        super().setUp()
        self.case_path = Path(self.tmp.name) / "cases # 中文.sqlite"
        conn = sqlite3.connect(self.case_path)
        fields = ("id origin jurisdiction category category_zh case_number title decided case_type "
                  "focus summary citations facts reasoning full_text topics").split()
        conn.execute("CREATE TABLE cases (" + ",".join(name + " TEXT" for name in fields) + ")")
        conn.execute("INSERT INTO cases VALUES (" + ",".join("?" for _ in fields) + ")",
                     ("au-case", "open-data", "au", "commercial", "公司与商法", "A1", "案例甲", "", "",
                      "<p>董事&amp;义务</p>", "-", "https://example.test/source 第四十三条第一款", "", "",
                      "公开的裁判要旨：第四十三条第四款…", ""))
        conn.commit()
        conn.close()
        patch = mock.patch.object(viewer, "CASE_DB", self.case_path)
        patch.start()
        self.patches.append(patch)

    def test_case_keeps_raw_material_and_separates_source(self):
        before = self.case_path.read_bytes()
        text = viewer.case_page("au-case").decode()
        self.assertIn("裁判要旨材料", text)
        self.assertNotIn("<h2>判决原文</h2>", text)
        self.assertIn("董事&amp;义务", text)
        self.assertIn("公开的裁判要旨：第四十三条第四款…", text)
        self.assertIn("引用待复核", text)
        self.assertIn('rel="noopener noreferrer"', text)
        self.assertIn('class="case-source-link"', text)
        self.assertIn("材料范围与来源说明", text)
        self.assertIn("日期性质尚未核实", text)
        self.assertEqual(before, self.case_path.read_bytes())

    def test_case_roundtrip_preserves_filtered_page_and_search_context(self):
        with closing(sqlite3.connect(self.case_path)) as conn:
            conn.executemany("INSERT INTO cases (id,jurisdiction,category,title,decided) VALUES (?, 'au','commercial','案例甲','2025')",
                             [(str(n),) for n in range(30)])
            conn.commit()
        params = {"side": "au", "cat": "commercial", "q": "案例甲", "page": "2"}
        listing = viewer.cases_page({k: [v] for k, v in params.items()}).decode()
        href = html.unescape(re.search(r'href="(/c/au-case\?[^\"]+)"', listing)[1])
        detail = viewer.case_page("au-case", parse_qs(urlsplit(href).query)).decode()
        back = html.unescape(re.search(r'class="back" href="([^\"]+)"', detail)[1])
        self.assertEqual(back, "/cases?" + urlencode(params))
        for target in ("/search?q=test&page=2", "/read/search?q=test"):
            detail = viewer.case_page("au-case", {"return": [target]}).decode()
            self.assertIn(f'class="back" href="{html.escape(target)}" aria-label="返回检索结果"', detail)
        detail = viewer.case_page("au-case", {"return": ["/workspace"]}).decode()
        self.assertIn('class="back" href="/cases?side=au&amp;cat=commercial"', detail)

    def test_directory_falls_back_before_query_and_search_is_literal(self):
        text = viewer.cases_page({"side": ["unknown"], "cat": ["guiding"]}).decode()
        self.assertIn("案例甲", text)
        self.assertIn("裁判要旨材料", text)
        text = viewer.cases_page({"side": ["au"], "q": ["案例甲"]}).decode()
        self.assertIn("案例甲", text)
        self.assertNotIn("当前筛选未找到", text)
        self.assertIn("当前筛选未找到", viewer.cases_page({"side": ["au"], "q": ["' OR 1=1 --"]}).decode())


class DataRiskTest(Fixture):
    def test_known_bad_links_not_clickable_and_nonresolved_target_not_linked(self):
        conn = sqlite3.connect(self.path)
        conn.execute("INSERT INTO instrument VALUES (?,?,?,?,?,?,?,?,?)", ("vn-other", "vn", "测试法", "vi", "", "法律", "未知", "", ""))
        source_body = "83/2015/QH13 08/2017/QH14 92/2015/QH13 14/2017/QH14 25/2018/QH14 36/2018/QH14"
        bad_numbers = (35, 37, 23, 74, 43, 19, 3)
        provisions = [("vn-enterprise-217", 217, source_body)]
        provisions.extend((f"vn-enterprise-{number}", number, "目标条文") for number in bad_numbers)
        for pid, number, body in provisions:
            conn.execute("INSERT INTO provision VALUES (?,?,?,?,?,?,?,?)", (pid, "vn-other", number, f"Điều {number}", "", "", body, common.sha256(body)))
        for eid, number in enumerate(bad_numbers, 694):
            conn.execute("INSERT INTO edge VALUES (?,?,?,?,?,?)", (eid, "vn-enterprise-217", f"vn-enterprise-{number}", "cites", f"Điều {number}", "resolved"))
        conn.execute("INSERT INTO edge VALUES (?,?,?,?,?,?)", (710, "vn-enterprise-217", "cn-company-1", "cites", "待核实条文", "candidate"))
        conn.commit()
        conn.close()
        before = self.path.read_bytes()
        text = self.render(viewer.neighbors, "vn-enterprise-217")
        self.assertIn("跨法律错连已隔离", text)
        for number in bad_numbers:
            self.assertNotIn(f'href="/p/vn-enterprise-{number}', text)
        self.assertIn("目标未确认", text)
        for number in bad_numbers:
            text = self.render(viewer.neighbors, f"vn-enterprise-{number}")
            self.assertNotIn('href="/p/vn-enterprise-217', text)
        conn = viewer.db()
        try:
            bundle = viewer.map_law_payload(conn, "vn-other")
        finally:
            conn.close()
        self.assertEqual(bundle["cites"], [])
        self.assertEqual(before, self.path.read_bytes())

    def test_dangling_resolved_citations_are_not_links(self):
        for eid, target, snippet in ((800, "missing-target", "缺失目标"),
                                     (801, None, "空目标"),
                                     (802, "vn-enterprise-1", "正常引用")):
            self.update("INSERT INTO edge VALUES (?,?,?,?,?,?)",
                        (eid, "cn-company-1", target, "cites", snippet, "resolved"))
        before = self.path.read_bytes()
        for mode in ("show", "read"):
            text = self.render(viewer.neighbors, "cn-company-1", mode=mode)
            self.assertIn("缺失目标 · 目标未收录/待确认", text)
            self.assertIn("空目标 · 目标未收录/待确认", text)
            self.assertNotIn('href="/p/missing-target', text)
            self.assertNotIn('href="/read/p/missing-target', text)
            prefix = "/read/p/" if mode == "read" else "/p/"
            self.assertIn('href="' + prefix + 'vn-enterprise-1?', text)
            self.assertIn('第一条&quot;&lt;条名&gt;</a>', text)
            self.assertNotRegex(text, r'<a class="chip"[^>]*>\s*</a>')
        self.assertEqual(before, self.path.read_bytes())

    def test_stale_negative_note_and_no_dependency_comparison(self):
        self.update("UPDATE country_note SET note_zh='中国：没有对上的原句。越南：没有相关材料。'")
        self.update("UPDATE comparison SET finding_ids='[]'")
        text = self.render(viewer.question_page, "q29", "show", {"a": ["cn"], "b": ["vn"]})
        self.assertIn("笔记已标为待复核", text)
        self.assertIn("未登记摘录依赖", text)
        self.assertNotIn("DRAFT_COMPARISON_SECRET", text)

    def test_comparison_cannot_outlive_its_evidence(self):
        for sql in ("UPDATE comparison SET finding_ids='[999]'",
                    "UPDATE comparison SET finding_ids='[true]'",
                    "UPDATE comparison SET finding_ids='[1,1]'"):
            self.update(sql)
            text = self.render(viewer.question_page, "q29", "show", {"a": ["cn"], "b": ["vn"]})
            self.assertNotIn("DRAFT_COMPARISON_SECRET", text)
        self.update("UPDATE comparison SET finding_ids='[1,2]',status='accepted'")
        text = self.render(viewer.question_page, "q29", "read", {"a": ["cn"], "b": ["vn"]})
        self.assertNotIn("DRAFT_COMPARISON_SECRET", text)
        self.assertIn("不符合当前审核范围", text)

    def test_text_navigation_highlights_exact_original(self):
        body = "第一段😀\r\n第二段例外条件\n"
        self.update("UPDATE provision SET body=?,body_sha256=? WHERE id='cn-company-1'", (body, common.sha256(body)))
        text = self.render(viewer.neighbors, "cn-company-1")
        self.assertIn("按文本段定位与取证", text)
        self.assertIn("不等于法律上的款项", text)
        segments = common.text_segments(body)
        second = segments[1]
        text = self.render(viewer.neighbors, "cn-company-1", second["start"], second["end"])
        self.assertIn('<mark id="cited">' + html.escape(second["quote"], quote=True) + '</mark>', text)
        self.assertEqual(self.evidence(text)["quote"], second["quote"])

    def test_compound_labels_retained(self):
        self.assertEqual(viewer.node_name({"id": "vn-ip-25", "number": 25, "number_label": "Điều 25a. 其他"}), "Điều 25a")
        self.assertEqual(viewer.node_name({"id": "au-corporations-601", "number": 601, "number_label": "601AA Definitions"}), "601AA")


class ReaderTest(Fixture):
    def test_workspace_navigation_and_return_links(self):
        text = self.render(viewer.question_page, "q29", "show", {"a": ["cn"], "b": ["vn"]})
        self.assertIn('href="/workspace"', text)
        self.assertIn('aria-label="法域经纬 LexAtlas 首页"', text)
        self.assertIn('<span>法域经纬<small>LexAtlas</small></span>', text)
        self.assertIn('法域经纬 · LexAtlas · 商事法律研究', text)
        self.assertNotIn("商法图谱", text)
        self.assertNotIn("LawGraph", text)
        nav = re.search(r'<nav\b[^>]*>(.*?)</nav>', text, re.S)[1]
        for label in ("问题对照", "法规原文", "条文图谱", "案例检索", "资料夹"):
            self.assertIn(label, nav)
        for route in ('href="/audit"', 'href="/read"', 'href="/review"'):
            self.assertNotIn(route, nav)
        self.assertEqual(viewer.safe_return("/workspace"), "/workspace")
        self.assertIn('href="/workspace"', self.render(viewer.law_page, "cn-company"))

    def test_invalid_digest_is_not_shown_in_reader_or_catalog(self):
        self.update("UPDATE digest SET status='accepted', quote_start=0 WHERE provision_id='cn-company-1'")
        text = self.render(viewer.neighbors, "cn-company-1", mode="read")
        self.assertNotIn("DRAFT_DIGEST_SECRET", text)
        self.assertIn("引文坐标或正文哈希未通过核对", text)
        self.assertNotIn("DRAFT_DIGEST_SECRET", self.render(viewer.law_page, "cn-company", "read"))
        self.update("UPDATE digest SET quote_start=? WHERE provision_id='cn-company-1'", (self.start,))
        self.update("UPDATE provision SET body_sha256='forged' WHERE id='cn-company-1'")
        self.assertNotIn("DRAFT_DIGEST_SECRET", self.render(viewer.neighbors, "cn-company-1", mode="read"))
        self.assertNotIn("DRAFT_DIGEST_SECRET", self.render(viewer.law_page, "cn-company", "read"))

    def test_map_and_catalog_digest_integrity_retains_raw_provisions(self):
        ids = ("cn-company-1", "vn-enterprise-1")
        defects = (("UPDATE digest SET quote_start=0", ()),
                   ("UPDATE digest SET quote_end=9999", ()),
                   ("UPDATE digest SET quote_start=NULL", ()),
                   ("UPDATE digest SET quote_start='bad'", ()),
                   ("UPDATE digest SET quote='forged'", ()),
                   ("UPDATE provision SET body_sha256='forged'", ()))
        for status in ("draft", "accepted"):
            for sql, args in defects:
                with self.subTest(status=status, defect=sql):
                    for pid in ids:
                        self.update("UPDATE digest SET quote=?,quote_start=?,quote_end=?,status=? WHERE provision_id=?",
                                    (self.quote, self.start, self.end, status, pid))
                        self.update("UPDATE provision SET body_sha256=? WHERE id=?", (common.sha256(self.body), pid))
                    self.update(sql, args)
                    before = self.path.read_bytes()
                    for mode in ("show", "read"):
                        text = self.render(viewer.law_page, "cn-company", mode)
                        self.assertNotIn("DRAFT_DIGEST_SECRET", text)
                        self.assertNotIn('class="glossline"', text)
                        self.assertIn("cn-company-1", text)
                        self.assertIn(html.escape(self.body, quote=True), self.render(viewer.neighbors, "cn-company-1", mode=mode))
                    conn = viewer.db()
                    try:
                        bundle = viewer.map_law_payload(conn, "cn-company")
                    finally:
                        conn.close()
                    for bucket, pid in (("articles", ids[0]), ("others", ids[1])):
                        item = next(item for item in bundle[bucket] if item["id"] == pid)
                        self.assertEqual(item["gloss"], "")
                        self.assertIsNone(item["status"])
                    self.assertEqual(before, self.path.read_bytes())
        self.update("UPDATE provision SET body_sha256=?", (common.sha256(self.body),))
        self.update("UPDATE digest SET quote=?,quote_start=?,quote_end=?,status='accepted'",
                    (self.quote, self.start, self.end))
        self.assertIn("DRAFT_DIGEST_SECRET", self.render(viewer.law_page, "cn-company", "read"))
        conn = viewer.db()
        try:
            bundle = viewer.map_law_payload(conn, "cn-company")
        finally:
            conn.close()
        for bucket, pid in (("articles", ids[0]), ("others", ids[1])):
            item = next(item for item in bundle[bucket] if item["id"] == pid)
            self.assertEqual(item["gloss"], "DRAFT_DIGEST_SECRET")
            self.assertEqual(item["status"], "accepted")
        self.update("UPDATE digest SET status='rejected'")
        self.assertNotIn("DRAFT_DIGEST_SECRET", self.render(viewer.law_page, "cn-company"))
        conn = viewer.db()
        try:
            self.assertTrue(all(not item["gloss"] and item["status"] is None
                                for item in viewer.map_law_payload(conn, "cn-company")["articles"]))
        finally:
            conn.close()

    def test_attribute_escape(self):
        self.assertEqual(viewer.esc('<a x="\'&">'), '&lt;a x=&quot;&#x27;&amp;&quot;&gt;')
        self.assertEqual(viewer.esc(None), "")

    def test_safe_return(self):
        for bad in ("https://evil.test/x", "//evil.test/x", "/\\evil.test", "/%5cevil", "/search%0d%0aLocation:x",
                    "/unknown", "/q/../evil", "/%2f%2fevil", "/q/q29;evil", "/search\n", "/ search"):
            self.assertEqual(viewer.safe_return(bad, "/read"), "/read", bad)
        for good in ("/", "/q/q29?a=cn&b=vn", "/read/p/cn-company-1?start=2&end=8", "/search?q=hello&page=2", "/research"):
            self.assertEqual(viewer.safe_return(good), good)

    def test_get_connection_readonly_without_schema(self):
        before = self.path.read_bytes()
        conn = viewer.db()
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE unauthorized(x)")
        conn.close()
        self.render(viewer.home, "show")
        self.assertEqual(before, self.path.read_bytes())

    def test_home_has_task_scope_and_marked_preview(self):
        text = self.render(viewer.home, "show")
        self.assertIn('<h1>同一个问题，看清不同法域的规定。</h1>', text)
        self.assertIn('name="q"', text)
        self.assertIn('name="company_type"', text)
        self.assertIn('name="date"', text)
        self.assertIn("7 个问题法域", text)
        self.assertIn('href="/#usage-notice"', text)
        self.assertNotIn('class="preview-label"', text)
        self.assertNotIn('href="/review"', text)

    def test_stable_question_number_and_reader_navigation(self):
        home = self.render(viewer.home, "show")
        self.assertEqual(home.count('class="qnum">29</span>'), 2)
        self.assertIn('问题 29 / 商事法律对照', self.render(viewer.question_page, "q29", "show"))
        reader = self.render(viewer.neighbors, "cn-company-1")
        self.assertIn('href="/library" class="on" aria-current=page', reader)
        self.assertIn('href="/law/cn-company" aria-label="返回法律目录"', reader)
        self.assertIn('aria-label="全局研究检索"', reader)
        for target, label in (("/research", "资料夹"), ("/q/q29?a=cn", "问题对照"), ("/search?q=test", "检索结果")):
            reader = self.render(viewer.neighbors, "cn-company-1", query={"return": [target]})
            self.assertIn(f'aria-label="返回{label}"', reader)

    def test_matrix_country_links_use_country_not_fixed_pair(self):
        with mock.patch.object(viewer, "LAW_FACE", {}):
            text = self.render(viewer.home, "show")
        self.assertIn('cn公司法&quot;&lt;名称&gt;', text)
        for side in ("kr", "in", "sa", "mm", "th", "vn"):
            self.assertIn(f'/q/q29?a=cn&amp;b={side}', text)
            self.assertIn(f'<td data-label="{viewer.PLACE_NAME[side]}"', text)
        self.assertNotIn("检索失败</td>", text)

    def test_read_filters_every_derived_layer(self):
        self.assertNoDraft(self.render(viewer.question_page, "q29", "read", {"a": ["cn"], "b": ["vn"]}))
        self.assertNoDraft(self.render(viewer.neighbors, "cn-company-1", mode="read"))
        self.assertNoDraft(self.render(viewer.law_page, "cn-company", "read"))
        self.assertNoDraft(self.render(viewer.graph_page, "read"))

    def test_accepted_layers_are_visible_and_links_stay_read(self):
        for table in ("finding", "country_note", "comparison", "aspect", "digest"):
            self.update(f"UPDATE {table} SET status='accepted'")
        text = self.render(viewer.question_page, "q29", "read", {"a": ["cn"], "b": ["vn"]})
        for kind in ("COUNTRY", "COMPARISON", "ASPECT"):
            self.assertIn("DRAFT_" + kind + "_SECRET", text)
        self.assertIn('/read/p/cn-company-1?a=cn&amp;b=vn', text)
        self.assertIn("已审定", text)
        graph = self.render(viewer.graph_page, "read")
        self.assertIn('/read/p/cn-company-1', graph)
        self.assertIn('"url": "/read/p/', graph)
        self.assertIn("DRAFT_DIGEST_SECRET", self.render(viewer.neighbors, "cn-company-1", mode="read"))

    def test_preview_badges_and_verified_finding_payload(self):
        text = self.render(viewer.question_page, "q29", "show", {"a": ["cn"], "b": ["vn"]})
        evidence = self.evidence(text)
        self.assertEqual(evidence["id"], "finding:1")
        self.assertEqual(evidence["question_id"], "q29")
        self.assertEqual(evidence["quote"], self.quote)
        self.assertEqual((evidence["start"], evidence["end"]), (self.start, self.end))
        self.assertEqual(evidence["status"], "draft")
        self.assertEqual(evidence["body_sha256"], common.sha256(self.body))
        self.assertEqual(evidence["source_url"], f"/p/cn-company-1?start={self.start}&end={self.end}")
        self.assertIn("待审核", text)
        self.assertIn(f'start={self.start}&amp;end={self.end}', text)

    def test_summary_disambiguates_distinct_locations_in_one_article(self):
        proof = {"law": "公司法", "article": "第一条", "provision_id": "cn-company-1", "start": 0}
        summary = {"overall": "概括", "claims": [{"dimension": "规则", "subject": "公司", "text": "内容", "evidence": [1, 2, 1]}],
                   "evidence": {1: dict(proof, end=3), 2: dict(proof, end=8)}}
        with mock.patch.object(viewer, "load_summary", return_value=summary):
            cell = viewer.summary_overview_cell(None, "q29", "cn", "show", {}, "/q/q29")
        self.assertEqual(cell.count('<a href='), 2)
        for i, end in enumerate((3, 8), 1):
            self.assertIn(f'公司法 · 第一条（片段 {i}）', cell)
            self.assertIn(f'start=0&amp;end={end}', cell)

    def test_question_overview_uses_verified_sources_and_preserves_context(self):
        text = self.render(viewer.question_page, "q29", "show", {"a": ["cn"], "b": ["vn"], "q": ["原始问题"]})
        table = text.split('class="overview-table"', 1)[1].split('</table>', 1)[0]
        self.assertEqual(table.count('<th scope="row">'), 7)
        self.assertIn('class="selected"', table)
        self.assertIn('/law/cn-company?', table)
        self.assertIn('return=', table)
        self.assertNotIn("DRAFT_COUNTRY_SECRET", table)
        self.update("UPDATE finding SET quote='invalid' WHERE jurisdiction='cn'")
        text = self.render(viewer.question_page, "q29", "show")
        table = text.split('class="overview-table"', 1)[1].split('</table>', 1)[0]
        self.assertIn("来源核对未通过", table)
        self.assertNotIn('/law/cn-company?', table)

    def test_source_notices_are_only_in_review_and_metadata_is_retained(self):
        row = {"jurisdiction": "cn", "in_force_label": "VERSION_DIAGNOSTIC", "limitation": "LIMITATION_DIAGNOSTIC"}
        self.assertEqual(viewer.source_notice(row), "")
        self.assertEqual(viewer.source_notice(row, "read"), "")
        self.assertIn("VERSION_DIAGNOSTIC", viewer.source_notice(row, "review"))
        text = self.render(viewer.question_page, "q29", "show")
        self.assertEqual(self.evidence(text)["status"], "draft")
        self.assertNotIn('class="badge draft"', text)

    def test_finding_untrusted_quote_or_hash_not_added(self):
        self.update("UPDATE finding SET quote='伪造的引文' WHERE id=1")
        text = self.render(viewer.question_page, "q29", "show", {"a": ["cn"], "b": [""]})
        self.assertNotIn("data-evidence=", text)
        self.assertIn("引文与原文不一致", text)
        self.update("UPDATE provision SET body_sha256='forged' WHERE id='cn-company-1'")
        text = self.render(viewer.neighbors, "cn-company-1")
        self.assertNotIn("data-evidence=", text)
        self.assertIn("正文哈希不一致", text)

    def test_broken_finding_source_never_displays_quote_or_gloss_as_accepted(self):
        for corruption in ("quote", "body_sha256"):
            with self.subTest(corruption=corruption):
                self.update("UPDATE finding SET quote=?,gloss_zh='BAD_SOURCE_GLOSS',status='accepted' WHERE id=1",
                            ("BAD_SOURCE_QUOTE" if corruption == "quote" else self.quote,))
                self.update("UPDATE provision SET body_sha256=? WHERE id='cn-company-1'",
                            ("broken" if corruption == "body_sha256" else common.sha256(self.body),))
                before = self.path.read_bytes()
                for mode in ("show", "read"):
                    text = self.render(viewer.question_page, "q29", mode, {"a": ["cn"], "b": [""]})
                    self.assertNotIn("BAD_SOURCE_QUOTE", text)
                    self.assertNotIn("BAD_SOURCE_GLOSS", text)
                    self.assertNotIn("data-evidence=", text)
                    self.assertIn("暂不展示该摘录", text)
                self.assertEqual(self.path.read_bytes(), before)

    def test_unicode_highlight_and_context_roundtrip(self):
        query = {"a": ["cn"], "b": ["vn"], "return": ["/q/q29?a=cn&b=vn"], "question_id": ["q29"]}
        text = self.render(viewer.neighbors, "cn-company-1", self.start, self.end, query=query)
        self.assertIn('<mark id="cited">' + html.escape(self.quote, quote=True) + '</mark>', text)
        self.assertIn('/q/q29?a=cn&amp;b=vn', text)
        self.assertNotIn('b=kr', text)
        evidence = self.evidence(text)
        self.assertEqual(evidence["id"], f"provision:cn-company-1:{self.start}:{self.end}")
        self.assertEqual(evidence["status"], "source")
        self.assertEqual(evidence["question_id"], "q29")
        self.assertLess(text.index('<h2>原文</h2>'), text.index('DRAFT_DIGEST_SECRET'))

    def test_invalid_coordinate_does_not_silently_select_whole_article(self):
        for start, end in ((-1, 5), (2, None), (8, 3), (0, 999)):
            with self.assertRaises(viewer.HTTPProblem) as caught:
                self.render(viewer.neighbors, "cn-company-1", start, end)
            self.assertEqual(caught.exception.status, 400)

    def test_missing_object_raises_404(self):
        for function, args in ((viewer.question_page, ("q999", "show")), (viewer.neighbors, ("missing",)),
                               (viewer.law_page, ("missing",)), (viewer.realm_page, ("zz",))):
            with self.assertRaises(viewer.HTTPProblem) as caught:
                self.render(function, *args)
            self.assertEqual(caught.exception.status, 404)

    def test_research_mount_and_assets(self):
        text = viewer.research_page().decode()
        self.assertIn('<section id="research-workspace"', text)
        self.assertIn('src="/research.js"', text)
        self.assertIn('href="/research.css"', text)
        self.assertIn(":focus-visible", text)

    def test_search_uses_full_api_question_and_database_paging(self):
        raw = "背景说明。" * 64 + "中国发明专利保护多少年？公司住所？离婚冷静期？"
        pack = {"status": "ok", "outcome": "partial", "message": "仅部分覆盖", "hits": [{"finding_id": 60}],
                "intents": [{"text": "发明专利保护多少年？", "start": 322, "end": 334, "status": "answered"},
                            {"text": "离婚冷静期？", "start": 340, "end": len(raw), "status": "no_match"}],
                "scope": {"requested": ["cn", "us"], "resolved": ["cn"], "unsupported": ["us"], "excluded": ["kr"], "conflicts": []},
                "gaps": [{"question_id": None, "jurisdiction": None, "sentence": "本项未覆盖"}], "cases": []}
        source = {"rows": [], "total": 72, "mode": "scan", "warnings": ["词法候选"]}
        with mock.patch.object(viewer, "run_query", return_value=pack) as run, mock.patch.object(viewer, "search_provisions", return_value=source) as search:
            text = self.render(viewer.search_page, raw, 2, {"q": [raw], "jurisdiction": ["cn"], "date": ["2026-01-01"]})
        self.assertEqual(run.call_args.kwargs["question"], raw)
        self.assertEqual(run.call_args.kwargs["sides"], ["cn"])
        self.assertEqual(search.call_args.kwargs["offset"], 24)
        self.assertEqual(search.call_args.kwargs["limit"], 24)
        self.assertIn(raw, html.unescape(text))
        self.assertIn("部分覆盖", text)
        self.assertIn("美国", text)
        self.assertIn("本项未覆盖", text)
        self.assertIn("离婚冷静期", text)
        self.assertIn('name="date" value="2026-01-01"', text)
        self.assertIn("page=3", text)

    def test_material_paging_retains_research_and_raw_context(self):
        pack = {"status": "ok", "outcome": "partial", "hits": [], "intents": [], "scope": {},
                "material_coverage": {"hit_count": 70, "case_count": 2},
                "pagination": {"total_count": 72, "returned_count": 50, "remaining_count": 22,
                               "next_cursor": "next-material-cursor"}, "cases": []}
        params = {"q": ["股东责任"], "raw_q": ["有限责任"], "jurisdiction": ["cn"],
                  "company_type": ["有限责任公司"], "date": ["2026-01-01"],
                  "cursor": ["current-material-cursor"], "byte_budget": ["262144"]}
        source = {"rows": [], "total": 72, "mode": "scan", "warnings": []}
        with mock.patch.object(viewer, "run_query", return_value=pack) as run, \
                mock.patch.object(viewer, "raw_search_page", return_value=source):
            text = self.render(viewer.search_page, params["q"][0], 2, params)
        self.assertEqual(run.call_args.kwargs["cursor"], "current-material-cursor")
        self.assertEqual(run.call_args.kwargs["byte_budget"], 262144)
        self.assertIn('name="byte_budget" value="262144"', text)
        self.assertIn("法律任务完成", text)
        self.assertIn("当前材料页没有问题摘录", text)
        links = [html.unescape(href) for href in re.findall(r'href="([^"]+)"', text)]
        next_page = next(href for href in links if "cursor=next-material-cursor" in href)
        parsed = parse_qs(urlsplit(next_page).query)
        for key in ("q", "raw_q", "jurisdiction", "company_type", "date", "byte_budget"):
            self.assertEqual(parsed[key], params[key])
        self.assertEqual(parsed["page"], ["2"])
        self.assertIn("返回研究材料首页", text)

    def test_long_complete_material_budget_can_be_retried_without_clipping(self):
        quote = "股东以出资为限对公司债务承担有限责任。" + "前" * 30000 + "但是，全体股东另有约定的除外。"
        self.update("UPDATE provision SET body=?,body_sha256=? WHERE id='cn-company-1'",
                    (quote, common.sha256(quote)))
        self.update("UPDATE finding SET quote=?,quote_start=0,quote_end=? WHERE id=1", (quote, len(quote)))
        self.update("UPDATE finding SET status='accepted' WHERE id=1")
        params = {"q": ["中国股东以出资为限承担有限责任？"], "a": ["cn"], "b": [""],
                  "raw_q": ["有限责任"], "company_type": ["有限责任公司"], "date": ["2026-06-15"]}
        module = viewer.query_module()
        for mode in ("show", "read"):
            with self.subTest(mode=mode), mock.patch.object(module, "related_cases", return_value=[]), \
                    mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}):
                with self.assertRaises(viewer.HTTPProblem) as raised:
                    self.render(viewer.search_page, params["q"][0], query=params, mode=mode)
                self.assertEqual(raised.exception.status, 400)
                retry = next(html.unescape(href) for href, label in
                             re.findall(r'<a href="([^"]+)">([^<]+)</a>', raised.exception.body)
                             if "增大材料预算" in label)
                self.assertEqual(urlsplit(retry).path, "/read/search" if mode == "read" else "/search")
                retried = parse_qs(urlsplit(retry).query, keep_blank_values=True)
                for key in params:
                    self.assertEqual(retried[key], params[key])
                self.assertNotIn("cursor", retried)
                text = self.render(viewer.search_page, retried["q"][0], query=retried, mode=mode)
                self.assertEqual(self.evidence(text)["quote"], quote)
                self.assertIn("全体股东另有约定的除外", text)

    def test_budget_retry_clears_cursor_and_budget_is_bounded(self):
        params = {"q": ["股东责任？"], "cursor": ["old"], "byte_budget": ["262144"],
                  "date": ["2026-06-15"], "raw_q": ["有限责任"]}
        error = ValueError("byte_budget 不足以容纳下一条完整材料")
        with mock.patch.object(viewer, "run_query", side_effect=error):
            with self.assertRaises(viewer.HTTPProblem) as raised:
                self.render(viewer.search_page, params["q"][0], query=params)
        retry = next(html.unescape(href) for href, label in
                     re.findall(r'<a href="([^"]+)">([^<]+)</a>', raised.exception.body) if "增大材料预算" in label)
        retried = parse_qs(urlsplit(retry).query)
        self.assertEqual(retried["byte_budget"], ["1048576"])
        self.assertNotIn("cursor", retried)
        for bad in ("0", "-1", "1.5", "unknown", "1048577", "9" * 100):
            with self.subTest(budget=bad), mock.patch.object(viewer, "run_query") as run:
                with self.assertRaises(viewer.HTTPProblem) as raised:
                    self.render(viewer.search_page, "股东责任？", query={"byte_budget": [bad]})
                self.assertEqual(raised.exception.status, 400)
                run.assert_not_called()
        with mock.patch.object(viewer, "run_query", side_effect=error):
            with self.assertRaises(viewer.HTTPProblem) as raised:
                self.render(viewer.search_page, "股东责任？", query={"byte_budget": ["1048576"]})
        self.assertNotIn("增大材料预算", raised.exception.body)

    def test_bad_material_cursor_has_a_reset_link(self):
        with mock.patch.object(viewer, "run_query", side_effect=ValueError("cursor 无效")):
            with self.assertRaises(viewer.HTTPProblem) as raised:
                self.render(viewer.search_page, "股东责任", 1, {"cursor": ["bad"], "date": ["2026-01-01"]})
        self.assertIn("重新查询研究材料首页", raised.exception.body)
        self.assertNotIn("cursor=bad", raised.exception.body)

    def test_unknown_question_scope_raw_search_stays_in_requested_country(self):
        pack = {"status": "ok", "outcome": "unsupported_scope", "hits": [], "intents": [], "cases": [],
                "scope": {"requested": ["us"], "resolved": [], "unsupported": ["us"], "excluded": [], "conflicts": []}}
        with mock.patch.object(viewer, "run_query", return_value=pack):
            text = self.render(viewer.search_page, "美国 专利")
        self.assertIn("原文检索 · 美国", text)
        self.assertIn("us-patent-42", text)
        self.assertNotIn("cn-c001-42", text)

    def test_multijurisdiction_raw_paging_keeps_disjoint_sql_groups(self):
        conn = viewer.db()
        try:
            first = viewer.raw_search_page(conn, "有限责任", ["cn", "vn"], accepted_only=False, limit=1, offset=0)
            second = viewer.raw_search_page(conn, "有限责任", ["cn", "vn"], accepted_only=False, limit=1, offset=1)
        finally:
            conn.close()
        self.assertEqual(first["total"], 2)
        self.assertEqual(second["total"], 2)
        self.assertEqual(first["rows"][0]["jurisdiction"], "cn")
        self.assertEqual(second["rows"][0]["jurisdiction"], "vn")

    def test_read_search_is_accepted_only_even_with_forged_hit_metadata(self):
        pack = {"status": "ok", "outcome": "answered", "hits": [{"finding_id": 1, "status": "accepted", "quote": "forged"}], "scope": {}, "intents": [], "cases": []}
        with mock.patch.object(viewer, "run_query", return_value=pack) as run, mock.patch.object(viewer, "search_provisions", return_value={"rows": [], "total": 0, "mode": "scan", "warnings": []}) as search:
            text = self.render(viewer.search_page, "股东有限责任", 1, mode="read")
        self.assertTrue(run.call_args.kwargs["accepted_only"])
        self.assertTrue(search.call_args.kwargs["accepted_only"])
        self.assertNotIn('data-evidence=', text)
        self.assertNoDraft(text)

    def test_catalog_search_covers_unloaded_questions_laws_and_raw_provisions(self):
        conn = viewer.db()
        try:
            result = viewer.catalog_search(conn, "专利")
        finally:
            conn.close()
        self.assertEqual(result["scope"], "catalog")
        self.assertGreaterEqual(result["total"], len(result["results"]))
        self.assertTrue(any(row["id"] == "q60" and row["type"] == "question" for row in result["results"]))
        self.assertTrue(any(row["id"] == "us-patent" and row["type"] == "law" for row in result["results"]))
        self.assertTrue(any(row["id"] == "us-patent-42" and row["type"] == "provision" for row in result["results"]))

    @unittest.skipUnless(shutil.which("node"), "Node is optional for cross-language payload contract")
    def test_evidence_payload_accepted_by_research_javascript(self):
        payloads = [self.evidence(self.render(viewer.question_page, "q29", "show", {"a": ["cn"], "b": [""]})),
                    self.evidence(self.render(viewer.neighbors, "cn-company-1", self.start, self.end)),
                    self.evidence(self.render(viewer.neighbors, "cn-company-1"))]
        module_path = str(Path(__file__).resolve().parents[1] / "app" / "research.js")
        script = ("const api=require(process.argv[1]);let input='';"
                  "process.stdin.setEncoding('utf8');process.stdin.on('data',c=>input+=c);"
                  "process.stdin.on('end',()=>{JSON.parse(input).forEach(p=>api.validateEvidence(p,'http://127.0.0.1:8092'));console.log('contract OK')});")
        result = subprocess.run([shutil.which("node"), "-e", script, module_path], input=json.dumps(payloads, ensure_ascii=False),
                                text=True, encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("contract OK", result.stdout)

    def test_real_query_api_and_raw_search_integrate_without_model(self):
        module = viewer.query_module()
        question = "背景说明。" * 64 + "中国发明专利保护多少年？"
        with mock.patch.object(module, "related_cases", return_value=[]):
            text = self.render(viewer.search_page, question, 1, {"jurisdiction": ["cn"]})
        self.assertIn(question, html.unescape(text))
        self.assertIn("发明专利", text)
        self.assertIn('data-evidence=', text)
        self.assertIn("分问题覆盖", text)

    def test_map_payload_does_not_hide_draft_status(self):
        conn = viewer.db()
        try:
            payload = viewer.map_law_payload(conn, "cn-company")
        finally:
            conn.close()
        self.assertEqual(payload["articles"][0]["status"], "draft")
        self.assertEqual(payload["articles"][0]["gloss"], "DRAFT_DIGEST_SECRET")


class ViewerContextTest(Fixture):
    """Targeted reader/search contracts, including the rendered catalog script."""

    @staticmethod
    def attrs(tag):
        return {key: html.unescape(value) for key, value in
                re.findall(r'([\w-]+)="([^"]*)"', tag)}

    def form(self, text, class_name):
        matches = [(self.attrs(tag), body) for tag, body in
                   re.findall(r'<form\b([^>]*)>(.*?)</form>', text, re.S)
                   if class_name in self.attrs(tag).get("class", "").split()]
        self.assertEqual(len(matches), 1, class_name)
        return matches[0]

    def fields(self, body):
        names = [self.attrs(tag)["name"] for tag in
                 re.findall(r'<(?:input|textarea|select)\b[^>]*>', body)
                 if "name" in self.attrs(tag)]
        self.assertEqual(len(names), len(set(names)), "duplicate successful form controls")
        values = {self.attrs(tag)["name"]: self.attrs(tag).get("value", "")
                  for tag in re.findall(r'<input\b[^>]*>', body) if "name" in self.attrs(tag)}
        for tag, value in re.findall(r'<textarea\b([^>]*)>(.*?)</textarea>', body, re.S):
            values[self.attrs(tag)["name"]] = html.unescape(value)
        for tag, options in re.findall(r'<select\b([^>]*)>(.*?)</select>', body, re.S):
            selected = [self.attrs(option).get("value", "") for option in
                        re.findall(r'<option\b([^>]*)>', options) if re.search(r'\bselected\b', option)]
            values[self.attrs(tag)["name"]] = selected[0] if selected else ""
        self.assertEqual(set(values), set(names))
        return values

    def hrefs(self, text, path):
        return [href for href in (self.attrs(tag).get("href", "") for tag in
                                  re.findall(r'<a\b[^>]*>', text)) if urlsplit(href).path == path]

    @staticmethod
    def params(href):
        return parse_qs(urlsplit(href).query, keep_blank_values=True)

    def research_query(self, mode="show"):
        query = {"q": ['背景说明。' * 32 + '股东责任与专利期限？"<&\U0001f600'],
                 "raw_q": ["有限责任"], "jurisdiction": ["cn"],
                 "company_type": ['有限公司"<&'], "date": ["2026-06-15"],
                 "a": ["cn"], "b": ["vn"], "question_id": ["q29"]}
        query["return"] = [("/read/search" if mode == "read" else "/search") + "?" +
                           urlencode({key: value[0] for key, value in query.items()} | {"page": 2})]
        return query

    def assertResearchParams(self, params, query):
        for key in ("q", "raw_q", "jurisdiction", "company_type", "date"):
            self.assertEqual(params.get(key), query[key], key)

    def assertSearchReturn(self, params, query, mode="show", page_no=2):
        self.assertIn("return", params)
        target = params["return"][0]
        self.assertEqual(viewer.safe_return(target, "INVALID"), target)
        self.assertEqual(urlsplit(target).path, "/read/search" if mode == "read" else "/search")
        returned = self.params(target)
        self.assertResearchParams(returned, query)
        self.assertEqual(returned["page"], [str(page_no)])

    @staticmethod
    def query_pack():
        return {"status": "ok", "outcome": "partial", "message": "仍有问题待补材料",
                "hits": [{"finding_id": 60}, {"finding_id": 1}, {"finding_id": 1},
                         {"finding_id": 2, "question_id": "q64"}],
                "intents": [{"text": "股东责任？", "start": 0, "end": 5, "status": "answered"},
                            {"text": "专利期限？", "start": 5, "end": 10, "status": "partial"},
                            {"text": "未知事项？", "start": 10, "end": 15, "status": "no_match"}],
                "scope": {"requested": ["cn"], "resolved": ["cn"], "unsupported": [],
                          "excluded": ["kr"], "conflicts": []}, "gaps": [], "cases": []}

    def source_row(self):
        conn = viewer.db()
        try:
            return dict(conn.execute('''SELECT p.*, i.title AS law_title, i.jurisdiction,
                                        i.in_force_label, i.limitation FROM provision p
                                        JOIN instrument i ON i.id=p.instrument_id
                                        WHERE p.id='cn-company-1' ''').fetchone())
        finally:
            conn.close()

    def accept_visible_findings(self):
        self.update("UPDATE finding SET status='accepted', gloss_zh='已审定测试说明' WHERE id IN (1,2,60)")

    def fill_catalog(self):
        conn = sqlite3.connect(self.path)
        try:
            for number in range(1, 102):
                conn.execute("INSERT OR IGNORE INTO question (id,text,cn_terms,vn_terms,cn_instruments,vn_instruments) VALUES (?,?,?,?,?,?)",
                             (f"q{number}", f"目录问题{number}", "[]", "[]", "[]", "[]"))
            conn.commit()
        finally:
            conn.close()

    def test_search_research_context_golden_surrounds_finding_and_raw_evidence(self):
        pack = self.overview_pack(73)
        pack.update(hits=[{"finding_id": 1}], material_coverage={"hit_count": 73, "case_count": 2},
                    gaps=[{"question_id": "q14", "jurisdiction": "cn", "sentence": "查阅权材料尚缺。"}])
        pack["scope"]["excluded"] = ["kr"]
        pack["scope"]["conflicts"] = [{"parameter": "sides", "text": ["cn", "us"], "explicit": ["cn"]}]
        raw = "背景𠮷。" * 1000 + '\r\n中美股东权益有哪些差异？不比较韩国。"<&'
        query = {"q": ["旧参数不能取代真实输入"], "company_type": ['股份有限公司"<&'], "date": ["2026-06-15"],
                 "a": ["cn"], "b": ["us"], "jurisdiction": [""], "raw_q": ["有限责任"]}
        before = self.path.read_bytes()
        with mock.patch.object(viewer, "run_query", return_value=pack), \
                mock.patch.object(viewer, "raw_search_page", return_value={"rows": [self.source_row()], "total": 72}):
            text = self.render(viewer.search_page, raw, 2, query)
        ctx = self.research_context(text)
        self.assertEqual(ctx, {
            "snapshot_kind": "search_results", "original_question": raw, "company_type": query["company_type"][0],
            "research_date": "2026-06-15", "explicit_scope": {"a": "cn", "b": "us", "jurisdiction": ""},
            "scope": pack["scope"], "outcome": "partial", "message": pack["message"], "gaps": pack["gaps"],
            "material_coverage": pack["material_coverage"], "scope_coverage": pack["scope_coverage"], "overviews": pack["overviews"]})
        self.assertLess(text.index("data-research-context="), text.index('id="question-evidence"'))
        self.assertLess(text.index("data-research-context="), text.index('id="raw-evidence"'))
        payloads = [json.loads(html.unescape(value)) for value in re.findall(r'data-evidence="([^"]+)"', text)]
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0]["id"], "finding:1")
        self.assertTrue(payloads[1]["id"].startswith("provision:"))
        for item in payloads:
            self.assertEqual(len(item), 14)  # Task metadata never relabels verified evidence.
            self.assertNotIn("research_contexts", item)
            self.assertEqual(set(parse_qs(urlsplit(item["source_url"]).query)), {"start", "end"})
        self.assertEqual(payloads[0]["status"], "draft")
        self.assertEqual(payloads[0]["quote"], self.quote)
        self.assertEqual(before, self.path.read_bytes())

    def test_question_and_provision_context_is_incomplete_with_no_inferred_defaults(self):
        raw = "背景𠮷。" * 1000 + '\r\n原始研究条件？"<&'
        query = {"q": [raw], "company_type": ['有限公司"<&'], "date": ["2026-06-15"],
                 "a": ["cn"], "b": [""], "jurisdiction": [""]}
        for function, args in ((viewer.question_page, ("q29", "show")), (viewer.neighbors, ("cn-company-1",))):
            with self.subTest(page=function.__name__):
                ctx = self.research_context(self.render(function, *args, query=query))
                self.assertEqual(ctx["original_question"], raw)
                self.assertEqual(ctx["company_type"], query["company_type"][0])
                self.assertEqual(ctx["research_date"], "2026-06-15")
                self.assertEqual(ctx["explicit_scope"], {"a": "cn", "b": "", "jurisdiction": ""})
                self.assertEqual(ctx["snapshot_kind"], "incomplete")
                for key in ("scope", "outcome", "message", "gaps", "material_coverage", "scope_coverage", "overviews"):
                    self.assertIsNone(ctx[key])
        text = self.render(viewer.neighbors, "cn-company-1", query={"company_type": ["一人公司"]})
        self.assertIsNone(self.research_context(text)["original_question"])
        self.assertEqual(self.research_context(text)["explicit_scope"], {})
        for function, args in ((viewer.question_page, ("q29", "show")), (viewer.neighbors, ("cn-company-1",))):
            self.assertNotIn("data-research-context=", self.render(function, *args))

    def test_research_context_attribute_escapes_injection_without_shortening_wording(self):
        attack = '\"><img src=x onerror="bad">\'&\n<script>attack()</script>'
        pack = self.overview_pack()
        pack["hits"] = [{"finding_id": 1}]
        pack["gaps"] = [{"sentence": attack}]
        pack["scope"]["conflicts"] = [{"parameter": attack, "text": attack}]
        with mock.patch.object(viewer, "run_query", return_value=pack), \
                mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}):
            text = self.render(viewer.search_page, attack, query={"company_type": [attack]})
        ctx = self.research_context(text)
        self.assertEqual(ctx["original_question"], attack)
        self.assertEqual(ctx["company_type"], attack)
        self.assertEqual(ctx["gaps"], pack["gaps"])
        self.assertNotIn('<img src=x', text)
        self.assertNotIn('<script>attack()', text)
        self.assertEqual(text.count("data-research-context="), 1)

    @unittest.skipUnless(shutil.which("node"), "Node is optional for research context contract")
    def test_server_contexts_validate_and_export_in_javascript(self):
        pack = self.overview_pack(73)
        pack.update(hits=[{"finding_id": 1}], material_coverage={"hit_count": 73, "case_count": 2},
                    gaps=[{"sentence": "缺口𠮷"}])
        query = {"q": ["中美股东权益有哪些差异？"], "company_type": ["有限责任公司"], "date": ["2026-06-15"], "raw_q": ["有限责任"]}
        with mock.patch.object(viewer, "run_query", return_value=pack), \
                mock.patch.object(viewer, "raw_search_page", return_value={"rows": [self.source_row()], "total": 1}):
            text = self.render(viewer.search_page, query["q"][0], query=query)
        snapshots = [{**json.loads(html.unescape(raw)), "research_contexts": [self.research_context(text)]}
                     for raw in re.findall(r'data-evidence="([^"]+)"', text)]
        detail = self.render(viewer.neighbors, "cn-company-1", query=query)
        snapshots.append({**self.evidence(detail), "research_contexts": [self.research_context(detail)]})
        script = ("const api=require(process.argv[1]);let input='';process.stdin.setEncoding('utf8');"
                  "process.stdin.on('data',c=>input+=c);process.stdin.on('end',()=>{"
                  "const items=JSON.parse(input).map(p=>api.validateEvidence(p,'http://127.0.0.1:8092'));"
                  "const store=api.createStore(()=>({getItem:()=>null,setItem:()=>{throw Error('disabled')}}),'http://127.0.0.1:8092');"
                  "items.forEach(p=>{if(!store.add(p).ok)throw Error('add failed')});"
                  "console.log(api.exportResearch(store.snapshot().items,'json','http://127.0.0.1:8092'))});")
        result = subprocess.run([shutil.which("node"), "-e", script, str(Path(__file__).resolve().parents[1] / "app" / "research.js")],
                                input=json.dumps(snapshots, ensure_ascii=False), text=True, encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(len(out["tasks"]), 2)
        self.assertEqual(out["tasks"][0]["research_context"]["overviews"], pack["overviews"])
        self.assertEqual(len(out["tasks"][0]["evidence_ids"]), 2)
        self.assertFalse(out["research_context_revalidated"])
        self.assertEqual(out["items"][0]["quote"], self.quote)
        self.assertEqual(out["items"][0]["status"], "draft")

    def test_read_home_has_one_empty_state_and_no_draft_question_links(self):
        for render in (lambda: self.render(viewer.read_home), lambda: self.render(viewer.home, "read")):
            text = render()
            self.assertIn("0 个问题有已审定摘录", text)
            self.assertEqual(text.count("<h2>暂无已审定摘录</h2>"), 1)
            self.assertIn("不会以草稿补齐此视图", text)
            self.assertNotIn("/read/q/", text)
            self.assertNotIn("data-evidence=", text)
            self.assertNoDraft(text)
        self.update("UPDATE comparison SET status='accepted'")
        self.assertNotIn("/read/q/", self.render(viewer.read_home))

    def test_read_home_lists_only_questions_with_accepted_findings(self):
        self.update("UPDATE finding SET status='accepted', gloss_zh='已审定有限责任' WHERE id=1")
        text = self.render(viewer.read_home)
        rows = re.findall(r'<a class="qrow"[^>]*>.*?</a>', text, re.S)
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.hrefs(text, "/read/q/q29"), ["/read/q/q29"])
        self.assertIn("1 个问题有已审定摘录", text)
        self.assertIn("1 条已审定摘录", rows[0])
        for qid in ("q60", "q64", "q10", "q8"):
            self.assertFalse(self.hrefs(text, "/read/q/" + qid))
        self.assertNoDraft(text)
        question = self.render(viewer.question_page, "q29", "read", {"a": ["cn"], "b": ["vn"]})
        self.assertIn("已审定有限责任", question)
        self.assertNoDraft(question)
        self.assertEqual(self.evidence(question)["status"], "accepted")

    def test_read_header_forms_preserve_research_but_drop_stale_target_fields(self):
        query = self.research_query("read")
        pages = [self.render(viewer.read_home),
                 self.render(viewer.question_page, "q29", "read", query),
                 self.render(viewer.neighbors, "cn-company-1", mode="read", query=query)]
        for index, text in enumerate(pages):
            with self.subTest(page=index):
                tag, body = self.form(text, "find")
                self.assertEqual(tag["action"], "/read/search")
                self.assertEqual(tag["method"], "get")
                fields = self.fields(body)
                for key in ("question_id", "raw_q", "return"):
                    self.assertNotIn(key, fields)
                self.assertEqual(fields["q"], query["q"][0] if index else "")
                if index:
                    for key in ("a", "b", "jurisdiction", "company_type", "date"):
                        self.assertEqual(fields[key], query[key][0])

    def test_task_form_has_unique_fields_and_editing_clears_old_question_id(self):
        query = self.research_query("read")
        tag, body = self.form(viewer.task_form(query["q"][0], query, "read"), "task-form")
        self.assertEqual(tag["action"], "/read/search")
        fields = self.fields(body)
        self.assertEqual(set(fields), {"q", "a", "b", "jurisdiction", "company_type", "date"})
        for key, value in fields.items():
            self.assertEqual(value, query[key][0])
        fields["q"] = "改为发明专利保护期限？"
        submitted = parse_qs(urlencode(fields), keep_blank_values=True)
        with mock.patch.object(viewer, "run_query", return_value=self.query_pack()) as run, \
                mock.patch.object(viewer, "search_provisions", return_value={"rows": [], "total": 0}):
            text = self.render(viewer.search_page, fields["q"], 1, submitted, "read")
        self.assertEqual(run.call_args.kwargs["question"], fields["q"])
        self.assertEqual(run.call_args.kwargs["question_id"], "")
        self.assertTrue(run.call_args.kwargs["accepted_only"])
        self.assertEqual(self.fields(self.form(text, "task-form")[1])["q"], fields["q"])

    def test_context_params_preserves_blank_scope_and_sanitizes_return(self):
        query = self.research_query()
        query.update(a=[""], b=[""], page=["2"], start=["0"], end=["4"], csrf=["secret"])
        params = viewer.context_params(query)
        expected = {key: query[key][0] for key in
                    ("a", "b", "q", "question_id", "jurisdiction", "company_type", "date", "raw_q", "return")}
        self.assertEqual(params, expected)
        self.assertEqual(viewer.context_params(), {})
        for bad in ("https://evil.test/x", "//evil.test/x", "/%5cevil", "/search%0d%0aLocation:x", "/q/../evil"):
            with self.subTest(target=bad):
                unsafe = dict(query, **{"return": [bad]})
                got = viewer.context_params(unsafe)
                self.assertNotIn("return", got)
                self.assertEqual(got, {key: value for key, value in expected.items() if key != "return"})

    def test_pick_href_cancel_only_country_keeps_explicit_empty_scope(self):
        query = self.research_query("read")
        for a, b, code, expected in (("cn", "", "cn", ("", "")),
                                     ("", "vn", "vn", ("", "")),
                                     ("cn", "vn", "cn", ("vn", "")),
                                     ("cn", "vn", "vn", ("cn", "")),
                                     ("", "", "kr", ("kr", ""))):
            with self.subTest(pair=(a, b), click=code):
                href = viewer.pick_href("/read/q/q29", a, b, code, query)
                self.assertEqual(urlsplit(href).path, "/read/q/q29")
                params = self.params(href)
                self.assertResearchParams(params, query)
                self.assertEqual((params["a"][0], params["b"][0]), expected)
                self.assertEqual(viewer.chosen_pair(params), expected)
                self.assertEqual(params["return"], query["return"])
        params = self.params(viewer.pick_href("/read/q/q29", "cn", "", "cn", query))
        text = self.render(viewer.question_page, "q29", "read", params)
        self.assertIn("请选择至少一个支持的问题法域", text)
        self.assertNotIn("data-evidence=", text)
        unsafe = dict(query, **{"return": ["//evil.test/x"]})
        self.assertNotIn("return", self.params(viewer.pick_href("/read/q/q29", "cn", "vn", "kr", unsafe)))

    def test_search_groups_real_question_ids_and_keeps_page_two_context(self):
        self.accept_visible_findings()
        for mode in ("show", "read"):
            with self.subTest(mode=mode):
                query = self.research_query(mode)
                query["question_id"] = ["q64"]  # A stale URL target must not relabel returned records.
                with mock.patch.object(viewer, "run_query", return_value=self.query_pack()), \
                        mock.patch.object(viewer, "search_provisions", return_value={"rows": [self.source_row()], "total": 72}):
                    text = self.render(viewer.search_page, query["q"][0], 2, query, mode)
                groups = re.findall(r'<section class="question-result">(.*?)</section>', text, re.S)
                self.assertEqual(len(groups), 2)
                prefix = "/read" if mode == "read" else ""
                for qid, fid, pid in (("q29", 1, "cn-company-1"), ("q60", 60, "cn-c001-42")):
                    links = self.hrefs(text, prefix + "/q/" + qid)
                    self.assertEqual(len(links), 1)
                    params = self.params(links[0])
                    self.assertNotIn("question_id", params)
                    self.assertResearchParams(params, query)
                    self.assertSearchReturn(params, query, mode)
                    group = next(group for group in groups if self.hrefs(group, prefix + "/q/" + qid))
                    self.assertEqual(self.evidence(group)["id"], f"finding:{fid}")
                    self.assertEqual(self.evidence(group)["question_id"], qid)
                    self.assertIn("1 条问题摘录", group)
                    for source in self.hrefs(group, prefix + "/p/" + pid):
                        self.assertEqual(self.params(source)["question_id"], [qid])
                        self.assertSearchReturn(self.params(source), query, mode)
                self.assertFalse(self.hrefs(text, prefix + "/q/q64"))
                self.assertNotIn('finding:2', html.unescape(text))
                for source in self.hrefs(text, prefix + "/p/cn-company-1"):
                    self.assertSearchReturn(self.params(source), query, mode)
                if mode == "read":
                    self.assertNoDraft(text)

    def test_search_status_and_scope_conflicts_are_readable_chinese_not_json(self):
        query = self.research_query()
        pack = self.query_pack()
        pack["intents"].extend({"text": "待确认的子问题", "start": 15, "end": 22, "status": status}
                               for status in ("needs_clarification", "unsupported_scope", "background"))
        conflicts = [{"parameter": "sides", "text": ["vn"], "explicit": ["cn"]},
                     {"parameter": "sides", "excluded": ["cn"]},
                     {"parameter": "question_id", "text": "q29", "explicit": "q60"}]
        pack["scope"]["conflicts"] = conflicts
        with mock.patch.object(viewer, "run_query", return_value=pack), \
                mock.patch.object(viewer, "search_provisions", return_value={"rows": [], "total": 0}):
            text = self.render(viewer.search_page, query["q"][0], 1, query)
        content = re.sub(r'<(?:style|script)\b[^>]*>.*?</(?:style|script)>', '', text, flags=re.S)
        visible = html.unescape(re.sub(r'<[^>]+>', ' ', content))
        for label in ("部分覆盖", "已找到研究依据", "未取得可用摘录", "范围需要确认", "原问题提及 越南",
                      "筛选选择 中国", "被选择的 中国", "指定问题与完整输入不一致", "范围待澄清",
                      "问题流程不支持请求法域"):
            self.assertIn(label, visible)
        self.assertNotRegex(visible, r'\b(answered|partial|no_match|needs_clarification|unsupported_scope|background|parameter|explicit|question_id)\b')
        self.assertEqual(self.research_context(text)["scope"]["conflicts"], conflicts)
        for conflict in conflicts:
            self.assertNotIn(json.dumps(conflict, ensure_ascii=False), visible)

    def test_excluded_intent_is_labeled_and_never_automatically_used_for_raw_search(self):
        raw = "中国股东能查阅公司章程，但不问韩国商标续展？"
        pack = self.query_pack()
        pack["intents"] = [
            {"text": "中国股东能查阅公司章程", "start": 0, "end": 11, "status": "materials_available"},
            {"text": "但不问韩国商标续展", "start": 12, "end": 21, "status": "excluded"},
        ]
        for mode in ("show", "read"):
            for keywords in ("", "股东名册"):
                with self.subTest(mode=mode, keywords=keywords), \
                        mock.patch.object(viewer, "run_query", return_value=pack) as run, \
                        mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}) as search:
                    query = {"raw_q": [keywords], "company_type": ["有限责任公司"], "date": ["2026-12-10"]}
                    text = self.render(viewer.search_page, raw, 1, query, mode)
                    self.assertEqual(run.call_args.kwargs["question"], raw)
                    self.assertIn("但不问韩国商标续展 · 已按原话排除", text)
                    fields = self.fields(self.form(text, "raw-form")[1])
                    self.assertEqual(fields["q"], raw)
                    self.assertEqual(fields["raw_q"], keywords)
                    self.assertEqual(fields["company_type"], "有限责任公司")
                    self.assertEqual(fields["date"], "2026-12-10")
                    if keywords:
                        search.assert_called_once()
                        self.assertEqual(search.call_args.args[1], keywords)
                        self.assertEqual(search.call_args.args[2], ["cn"])
                        self.assertEqual(search.call_args.kwargs["accepted_only"], mode == "read")
                    else:
                        search.assert_not_called()
                        self.assertIn("问题含有排除项，未自动按整句检索原文", text)
                    self.assertEqual(self.research_context(text)["original_question"], raw)

    def test_raw_128_character_error_keeps_real_query_hits_and_full_question(self):
        raw = '背景说明。' * 64 + '中国发明专利保护多少年？'
        query = self.research_query()
        query["q"] = [raw]
        query.pop("raw_q")
        query.pop("question_id")
        # The base fixture deliberately shares broad terms; make this real-query case unambiguous.
        self.update("UPDATE question SET cn_terms='[]'")
        self.update("UPDATE question SET cn_terms=? WHERE id='q60'",
                    (json.dumps(["发明专利", "保护期限", "多少年"], ensure_ascii=False),))
        module = viewer.query_module()
        with mock.patch.object(module, "related_cases", return_value=[]), \
                mock.patch.object(viewer, "run_query", wraps=viewer.run_query) as run, \
                mock.patch.object(viewer, "search_provisions", side_effect=ValueError("原文关键词不能超过 128 个字符")) as search:
            text = self.render(viewer.search_page, raw, 2, query)
        self.assertEqual(run.call_args.kwargs["question"], raw)
        self.assertEqual(search.call_args.args[1], raw)
        self.assertIn(raw, html.unescape(text))
        self.assertIn("原文检索需要调整", text)
        self.assertIn("128", text)
        self.assertIn("上方问题依据与完整输入已保留", text)
        self.assertTrue(self.hrefs(text, "/q/q60"))
        payloads = [json.loads(html.unescape(value)) for value in re.findall(r'data-evidence="([^"]+)"', text)]
        self.assertTrue(any(payload["id"] == "finding:60" and payload["question_id"] == "q60" for payload in payloads))
        tag, body = self.form(text, "raw-form")
        self.assertEqual(tag["action"], "/search")
        fields = self.fields(body)
        self.assertEqual(fields["q"], raw)
        self.assertEqual(fields["raw_q"], raw)
        for key in ("jurisdiction", "company_type", "date"):
            self.assertEqual(fields[key], query[key][0])

    def test_raw_query_is_independent_and_paging_keeps_all_research_conditions(self):
        self.accept_visible_findings()
        query = self.research_query("read")
        with mock.patch.object(viewer, "run_query", return_value=self.query_pack()) as run, \
                mock.patch.object(viewer, "search_provisions", return_value={"rows": [self.source_row()], "total": 72}) as search:
            text = self.render(viewer.search_page, query["q"][0], 2, query, "read")
        self.assertEqual(run.call_args.kwargs["question"], query["q"][0])
        self.assertEqual(run.call_args.kwargs["question_id"], "q29")
        self.assertEqual(search.call_count, 1)
        self.assertEqual(search.call_args.args[1], query["raw_q"][0])
        self.assertEqual(search.call_args.kwargs, {"jurisdiction": "cn", "accepted_only": True, "limit": 24, "offset": 24})
        tag, body = self.form(text, "raw-form")
        self.assertEqual(tag["action"], "/read/search")
        fields = self.fields(body)
        for key in ("q", "raw_q", "jurisdiction", "company_type", "date", "question_id"):
            self.assertEqual(fields[key], query[key][0])
        self.assertNotIn("page", fields)  # New raw keywords restart pagination.
        pager = re.search(r'<nav class="pager"[^>]*>(.*?)</nav>', text, re.S)[1]
        links = self.hrefs(pager, "/read/search")
        self.assertEqual([self.params(href)["page"] for href in links], [["1"], ["3"]])
        for href in links:
            self.assertResearchParams(self.params(href), query)
        for href in self.hrefs(text, "/read/p/cn-company-1"):
            self.assertResearchParams(self.params(href), query)
            self.assertSearchReturn(self.params(href), query, "read")

    def test_out_of_range_raw_page_clamps_results_pager_and_every_return(self):
        query = self.research_query()
        with mock.patch.object(viewer, "run_query", return_value=self.query_pack()), \
                mock.patch.object(viewer, "search_provisions", side_effect=[
                    {"rows": [], "total": 50}, {"rows": [self.source_row()], "total": 50}]) as search:
            text = self.render(viewer.search_page, query["q"][0], 999, query)
        self.assertEqual([call.kwargs["offset"] for call in search.call_args_list], [998 * 24, 48])
        self.assertTrue(all(call.args[1] == query["raw_q"][0] for call in search.call_args_list))
        self.assertIn("第 3 / 3 页", text)
        pager = re.search(r'<nav class="pager"[^>]*>(.*?)</nav>', text, re.S)[1]
        self.assertEqual([self.params(href)["page"] for href in self.hrefs(pager, "/search")], [["2"]])
        returned_pages = {}
        for path in ("/q/q29", "/q/q60", "/p/cn-company-1", "/p/cn-c001-42"):
            links = self.hrefs(text, path)
            self.assertTrue(links, path)
            for index, href in enumerate(links):
                params = self.params(href)
                self.assertResearchParams(params, query)
                target = params["return"][0]
                self.assertEqual(viewer.safe_return(target, "INVALID"), target)
                self.assertEqual(urlsplit(target).path, "/search")
                self.assertResearchParams(self.params(target), query)
                returned_pages[f"{path}:{index}"] = self.params(target)["page"]
        self.assertEqual(returned_pages, {key: ["3"] for key in returned_pages})

    def test_negative_raw_page_clamps_to_first_page(self):
        query = self.research_query()
        with mock.patch.object(viewer, "run_query", return_value=self.query_pack()), \
                mock.patch.object(viewer, "search_provisions", return_value={"rows": [], "total": 50}) as search:
            text = self.render(viewer.search_page, query["q"][0], -20, query)
        self.assertEqual(search.call_args.kwargs["offset"], 0)
        self.assertIn("第 1 / 3 页", text)
        pager = re.search(r'<nav class="pager"[^>]*>(.*?)</nav>', text, re.S)[1]
        self.assertEqual([self.params(href)["page"] for href in self.hrefs(pager, "/search")], [["2"]])

    @staticmethod
    def overview_pack(hit_count=3):
        return {"status": "ok", "outcome": "partial", "message": "已取得部分维度材料，仍有缺口",
                "scope": {"requested": ["cn", "us"], "resolved": ["cn"], "unsupported": ["us"],
                          "excluded": [], "conflicts": []},
                "scope_coverage": [
                    {"jurisdiction": "cn", "jurisdiction_name": "中国", "question_flow_supported": True,
                     "raw_instrument_count": 2, "raw_provision_count": 2, "stored_extract_count": 2,
                     "status": "question_flow_supported", "sentence": "问题流程支持，具体材料仍需逐维度核实。"},
                    {"jurisdiction": "us", "jurisdiction_name": "美国", "question_flow_supported": False,
                     "raw_instrument_count": 1, "raw_provision_count": 1, "stored_extract_count": 0,
                     "status": "raw_only", "sentence": "美国有原文，但问题摘录流程不支持，比较材料尚缺。"}],
                "overviews": [{"intent_index": 0, "text": "中美股东权益有哪些差异？",
                               "topic": "shareholder_rights", "title": "股东权益研究维度",
                               "dimensions": [
                                   {"question_id": qid, "title": title, "question": question,
                                    "coverage": [
                                        {"jurisdiction": "cn", "jurisdiction_name": "中国",
                                         "status": "materials_available" if count else "no_materials",
                                         "hit_count": count, "sentence": "有摘录，条件仍须复核。" if count else "未找到本维度摘录。"},
                                        {"jurisdiction": "us", "jurisdiction_name": "美国", "status": "unsupported_scope",
                                         "hit_count": 0, "sentence": "美国的问题流程未支持，需另行取证。"}]}
                                   for qid, title, question, count in (
                                       ("q29", "股东有限责任", "股东对公司债务承担什么责任？", hit_count),
                                       ("q14", "股东查阅权", "股东可以查阅哪些账簿？", 0))]}],
                "questions": [{"id": "q29"}, {"id": "q14"}], "intents": [], "hits": [], "cases": []}

    def overview_section(self, text):
        matches = re.findall(r'<section class="source-note" aria-label="分维度材料总览">(.*?)</section>', text, re.S)
        self.assertEqual(len(matches), 1)
        return matches[0]

    def test_overview_renders_material_counts_gaps_and_raw_only_blockers_before_dimensions(self):
        pack = self.overview_pack()
        pack["hits"] = [{"finding_id": 1}]
        pack["clarifications"] = self.clarification_pack()["clarifications"]
        before = self.path.read_bytes()
        with mock.patch.object(viewer, "run_query", return_value=pack), \
                mock.patch.object(viewer, "raw_search_page") as search:
            text = self.render(viewer.search_page, pack["overviews"][0]["text"])
        search.assert_not_called()  # Overview requests defer raw search even with selected questions/hits.
        section = self.overview_section(text)
        for sentence in ("中国：3 条问题摘录 · 有研究材料", "中国：0 条问题摘录 · 未找到研究材料",
                         "美国：0 条问题摘录 · 问题流程不支持此法域", "未找到本维度摘录。",
                         "以下题目仅为研究维度", "不表示各维度都已查到依据", "不表示法律结论完整"):
            self.assertIn(sentence, section)
        self.assertEqual(section.count("查看此争点"), 2)
        self.assertNotIn("data-evidence=", section)
        self.assertIn('finding:1', html.unescape(text))
        self.assertIn("美国有原文，但问题摘录流程不支持", text)
        self.assertIn("仅表示库内存储，不表示材料可用或已经审定", text)
        self.assertIn("不会自动补齐该法域材料或完成跨法域比较", text)
        self.assertLess(text.index('aria-label="逐法域覆盖与限制"'), text.index('aria-label="分维度材料总览"'))
        self.assertIn("分维度材料总览已在上方展示", text)
        self.assertNotIn("请先选择", text)
        self.assertNotIn("该原文检索未命中", text)
        self.assertNotIn("data-evidence=", self.clarification_section(text))
        self.assertEqual(before, self.path.read_bytes())

    def test_overview_complete_counts_survive_empty_current_material_page(self):
        pack = self.overview_pack(73)
        pack["pagination"] = {"total_count": 73, "returned_count": 0, "remaining_count": 73,
                              "next_cursor": "next-material"}
        with mock.patch.object(viewer, "run_query", return_value=pack), \
                mock.patch.object(viewer, "raw_search_page") as search:
            text = self.render(viewer.search_page, "中美股东权益有哪些差异？", query={"cursor": ["current-material"]})
        search.assert_not_called()
        self.assertIn("中国：73 条问题摘录", self.overview_section(text))
        self.assertIn("包含所有材料页，不是当前页数量或完整法律答案", text)
        self.assertIn("当前材料页没有问题摘录；完整检索的材料数量见上方", text)
        self.assertNotIn("本次没有可展示的问题摘录", text)
        self.assertIn("下一页研究材料", text)
        self.assertIn("cursor=next-material", text)

    def test_overview_without_any_materials_still_shows_dimensions_and_gaps(self):
        pack = self.overview_pack(0)
        with mock.patch.object(viewer, "run_query", return_value=pack), \
                mock.patch.object(viewer, "raw_search_page") as search:
            text = self.render(viewer.search_page, "中美股东权益有哪些差异？")
        search.assert_not_called()
        section = self.overview_section(text)
        self.assertEqual(section.count("中国：0 条问题摘录 · 未找到研究材料"), 2)
        self.assertEqual(section.count("美国：0 条问题摘录 · 问题流程不支持此法域"), 2)
        self.assertEqual(section.count("查看此争点"), 2)
        self.assertNotIn("有研究材料", section)
        self.assertNotIn("data-evidence=", text)
        self.assertNotIn("请先选择", text)

    def test_overview_links_keep_modes_scope_conditions_and_drop_stale_targets(self):
        filters = ({"jurisdiction": [""]}, {"jurisdiction": ["us"], "a": ["cn"], "b": ["vn"]},
                   {"a": ["cn"], "b": ["us"]}, {"a": [""], "b": [""]}, {})
        for mode in ("show", "read"):
            for scope_filter in filters:
                with self.subTest(mode=mode, filters=scope_filter):
                    pack = self.overview_pack()
                    query = dict(scope_filter, company_type=["股份有限公司"], date=["2026-06-15"],
                                 question_id=["q60"], cursor=["old"], page=["9"], raw_q=["旧词"],
                                 **{"return": ["/search?q=old"]})
                    with mock.patch.object(viewer, "run_query", return_value=pack) as run, \
                            mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}):
                        text = self.render(viewer.search_page, "中美股东权益有哪些差异？", 9, query, mode)
                    section = self.overview_section(text)
                    base = "/read/search" if mode == "read" else "/search"
                    self.assertFalse(self.hrefs(section, "/search" if mode == "read" else "/read/search"))
                    links = self.hrefs(section, base)
                    self.assertEqual(len(links), 2)
                    explicit = bool((scope_filter.get("jurisdiction") or [""])[0]) or "a" in scope_filter or "b" in scope_filter
                    prefix = "" if explicit else "中国、美国："
                    for link, dimension in zip(links, pack["overviews"][0]["dimensions"]):
                        self.assertEqual(self.params(link), dict(scope_filter, company_type=query["company_type"],
                                                                date=query["date"], q=[prefix + dimension["question"]]))
                    self.assertEqual(run.call_args.kwargs["accepted_only"], mode == "read")
                    if mode == "read":
                        self.assertNoDraft(text)

    def test_overview_scope_prefix_uses_resolved_without_default_countries(self):
        for resolved, prefix in ((["us"], "美国："), ([], "")):
            with self.subTest(resolved=resolved):
                pack = self.overview_pack()
                pack["scope"].update(requested=[], resolved=resolved)
                with mock.patch.object(viewer, "run_query", return_value=pack), \
                        mock.patch.object(viewer, "raw_search_page"):
                    text = self.render(viewer.search_page, "股东权益有哪些差异？")
                selected = self.params(self.hrefs(self.overview_section(text), "/search")[0])
                self.assertEqual(selected, {"q": [prefix + pack["overviews"][0]["dimensions"][0]["question"]]})

    def test_overview_escapes_scope_dimension_sentences_and_link_attributes(self):
        pack = self.overview_pack()
        payload = '\"><img src=x onerror="bad">\'&'
        overview = pack["overviews"][0]
        overview.update(title="总览" + payload, text="原话" + payload)
        dimension = overview["dimensions"][0]
        dimension.update(title="维度" + payload, question="争点" + payload + "&question_id=q60&raw_q=evil")
        dimension["coverage"][0].update(jurisdiction_name="法域" + payload, sentence="材料说明" + payload)
        pack["scope_coverage"][0].update(jurisdiction_name="范围" + payload, sentence="范围说明" + payload)
        query = {"jurisdiction": ["cn"], "company_type": [payload], "date": ["2026-06-15"]}
        with mock.patch.object(viewer, "run_query", return_value=pack), \
                mock.patch.object(viewer, "raw_search_page"):
            text = self.render(viewer.search_page, overview["text"], query=query)
        section = self.overview_section(text)
        for value in (overview["title"], overview["text"], dimension["title"], dimension["question"],
                      dimension["coverage"][0]["jurisdiction_name"], dimension["coverage"][0]["sentence"]):
            self.assertIn(html.escape(value, quote=True), section)
        for value in (pack["scope_coverage"][0]["jurisdiction_name"], pack["scope_coverage"][0]["sentence"]):
            self.assertIn(html.escape(value, quote=True), text)
        self.assertNotIn("<img", section)
        self.assertNotIn("<img src=x", text)
        tag = re.findall(r'<a\b[^>]*>', section)[0]
        self.assertEqual(set(self.attrs(tag)), {"href"})
        self.assertIn("&amp;", tag)
        self.assertIn("%22", tag)
        self.assertEqual(self.params(self.hrefs(section, "/search")[0]), dict(query, q=[dimension["question"]]))

    def test_overview_explicit_raw_query_still_uses_original_scope_and_accepted_filter(self):
        for mode in ("show", "read"):
            with self.subTest(mode=mode):
                pack = self.overview_pack()
                query = {"raw_q": ["股东名册"], "company_type": ["有限责任公司"], "date": ["2026-06-15"]}
                with mock.patch.object(viewer, "run_query", return_value=pack) as run, \
                        mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 72}) as search:
                    text = self.render(viewer.search_page, "中美股东权益有哪些差异？", 2, query, mode)
                self.assertEqual(search.call_args.args[1:], ("股东名册", ["cn", "us"]))
                self.assertEqual(search.call_args.kwargs, {"accepted_only": mode == "read", "limit": 24, "offset": 24})
                self.assertEqual(run.call_args.kwargs["accepted_only"], mode == "read")
                self.overview_section(text)
                self.assertNotIn("未自动按宽泛原话检索原文", text)
                self.assertIn("第 2 / 3 页", text)
                self.assertIn("page=3", text)
                self.assertEqual(self.fields(self.form(text, "raw-form")[1])["raw_q"], "股东名册")

    def test_real_overview_query_preserves_china_us_and_read_material_availability(self):
        module = viewer.query_module()
        raw = "中美股东权益有哪些差异？"
        # Use a specific fixture term; generic “有限责任” alone is intentionally filtered by query relevance.
        self.update("UPDATE question SET cn_terms=? WHERE id='q29'", (json.dumps(["出资为限"], ensure_ascii=False),))
        before = self.path.read_bytes()
        for mode, accepted, expected_count in (("show", False, 1), ("read", False, 0), ("read", True, 1)):
            with self.subTest(mode=mode, accepted=accepted):
                if accepted:
                    self.accept_visible_findings()
                    before = self.path.read_bytes()
                results = []

                def real_query(*args, **kwargs):
                    result = module.run_query(*args, **kwargs)
                    results.append(result)
                    return result

                with mock.patch.object(viewer, "run_query", side_effect=real_query), \
                        mock.patch.object(module, "related_cases", return_value=[]), \
                        mock.patch.object(viewer, "raw_search_page") as search:
                    text = self.render(viewer.search_page, raw, query={"company_type": ["有限责任公司"],
                                                                      "date": ["2026-06-15"]}, mode=mode)
                search.assert_not_called()
                section = self.overview_section(text)
                result = results[0]
                self.assertEqual(result["scope"]["requested"], ["cn", "us"])
                us = next(item for item in result["scope_coverage"] if item["jurisdiction"] == "us")
                self.assertEqual(us["status"], "raw_only")
                self.assertEqual(us["stored_extract_count"], 0)
                q29 = next(item for overview in result["overviews"] for item in overview["dimensions"] if item["question_id"] == "q29")
                china = next(item for item in q29["coverage"] if item["jurisdiction"] == "cn")
                self.assertEqual(china["hit_count"], expected_count)
                self.assertIn(f"中国：{expected_count} 条问题摘录", section)
                self.assertIn("美国：0 条问题摘录 · 问题流程不支持此法域", section)
                self.assertEqual("data-evidence=" in text, bool(expected_count))
                if not expected_count:
                    self.assertIn("未取得可用摘录", text)
                    self.assertNotIn("未匹配到问题", text)
                base = "/read/search" if mode == "read" else "/search"
                for link in self.hrefs(section, base):
                    selected = self.params(link)
                    self.assertTrue(selected["q"][0].startswith("中国、美国："))
                    self.assertEqual(selected["date"], ["2026-06-15"])
                    self.assertEqual(selected["company_type"], ["有限责任公司"])
                    self.assertNotIn("question_id", selected)
                if shutil.which("node"):
                    script = ("const api=require(process.argv[1]);let input='';process.stdin.setEncoding('utf8');"
                              "process.stdin.on('data',c=>input+=c);process.stdin.on('end',()=>api.validateContext(JSON.parse(input)));")
                    checked = subprocess.run([shutil.which("node"), "-e", script, str(Path(__file__).resolve().parents[1] / "app" / "research.js")],
                                             input=json.dumps(self.research_context(text), ensure_ascii=False), text=True,
                                             encoding="utf-8", capture_output=True, timeout=15)
                    self.assertEqual(checked.returncode, 0, checked.stderr)
                if mode == "read":
                    self.assertNoDraft(text)
                self.assertEqual(before, self.path.read_bytes())

    @staticmethod
    def clarification_pack():
        return {"status": "needs_clarification", "message": "请明确具体争点",
                "scope": {"requested": ["cn", "us"], "resolved": ["cn"], "unsupported": ["us"],
                          "excluded": ["kr"], "conflicts": []},
                "clarifications": [{"intent_index": 0, "text": "中美公司法有什么规定？", "reason": "问题过于宽泛",
                                    "options": [{"question_id": "q29", "title": "股东责任（目录标题）",
                                                 "question": "股东对公司债务承担什么责任？"}]}]}

    def clarification_section(self, text):
        matches = re.findall(r'<section class="source-note" aria-label="细化研究问题">(.*?)</section>', text, re.S)
        self.assertEqual(len(matches), 1)
        return matches[0]

    def test_clarification_preserves_china_us_scope_conditions_and_clears_stale_context(self):
        pack = self.clarification_pack()
        raw = pack["clarifications"][0]["text"]
        query = {"q": [raw], "jurisdiction": [""], "company_type": ["有限责任公司"], "date": ["2026-06-15"],
                 "cursor": ["old-cursor"], "page": ["3"], "question_id": ["q60"],
                 "raw_q": ["旧原文词"], "return": ["/search?q=old"]}
        source = {"rows": [], "total": 0}
        follow = {"status": "ok", "outcome": "partial", "scope": pack["scope"], "hits": [], "intents": []}
        with mock.patch.object(viewer, "run_query", side_effect=[pack, follow]) as run, \
                mock.patch.object(viewer, "raw_search_page", return_value=source) as search:
            before = self.path.read_bytes()
            text = self.render(viewer.search_page, raw, 3, query)
            section = self.clarification_section(text)
            links = self.hrefs(section, "/search")
            self.assertEqual(len(links), 1)
            selected = self.params(links[0])
            self.assertEqual(selected, {"q": ["中国、美国：股东对公司债务承担什么责任？"],
                                        "jurisdiction": [""], "company_type": query["company_type"], "date": query["date"]})
            self.assertEqual(search.call_args.args[2], ["cn", "us"])
            self.assertIn("股东责任（目录标题）", section)
            self.assertIn("尚未匹配证据", section)
            self.assertNotIn("data-evidence=", section)
            self.assertNotIn("data-evidence=", text)
            self.assertLess(text.index('aria-label="识别范围"'), text.index('aria-label="细化研究问题"'))
            self.assertLess(text.index('aria-label="细化研究问题"'), text.index('<h2>分问题覆盖</h2>'))
            followed = self.render(viewer.search_page, selected["q"][0], query=selected)
            self.assertEqual(run.call_args.kwargs["question"], selected["q"][0])
            self.assertIsNone(run.call_args.kwargs["sides"])
            self.assertEqual(run.call_args.kwargs["question_id"], "")
            self.assertEqual(run.call_args.kwargs["cursor"], "")
            self.assertEqual(search.call_args.args[1], selected["q"][0])
            self.assertEqual(search.call_args.args[2], ["cn", "us"])
            self.assertIn("未支持：美国；排除：韩国", followed)
            self.assertNotIn('aria-label="细化研究问题"', followed)
            self.assertEqual(before, self.path.read_bytes())

    def test_broad_query_defers_automatic_raw_search_but_allows_explicit_keywords(self):
        pack = self.clarification_pack()
        pack.update(status="ok", outcome="needs_clarification", questions=[], hits=[])
        for raw_q in ("", "股东名册"):
            with self.subTest(raw_q=raw_q), mock.patch.object(viewer, "run_query", return_value=pack), \
                    mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}) as search:
                query = {"raw_q": [raw_q], "date": ["2026-06-15"], "company_type": ["有限责任公司"]}
                text = self.render(viewer.search_page, "中美股东权益有哪些差异？", query=query)
                self.clarification_section(text)
                if raw_q:
                    self.assertEqual(search.call_args.args[1], raw_q)
                    self.assertEqual(search.call_args.args[2], ["cn", "us"])
                    self.assertNotIn("未自动按宽泛原话检索原文", text)
                else:
                    search.assert_not_called()
                    self.assertIn("未自动按宽泛原话检索原文", text)
                    self.assertNotIn("该原文检索未命中", text)
                self.assertIn('name="date" value="2026-06-15"', text)

    def test_clarification_keeps_real_filters_and_scope_conflicts(self):
        filters = ({"jurisdiction": ["us"], "a": ["cn"], "b": ["vn"]},
                   {"a": ["cn"], "b": ["us"]}, {"a": [""], "b": [""]})
        for query in filters:
            with self.subTest(filters=query):
                pack = self.clarification_pack()
                pack["scope"]["conflicts"] = [{"parameter": "sides", "text": ["cn", "us"], "explicit": ["us"]}]
                with mock.patch.object(viewer, "run_query", return_value=pack), \
                        mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}):
                    text = self.render(viewer.search_page, "中美公司法？", query=query)
                selected = self.params(self.hrefs(self.clarification_section(text), "/search")[0])
                self.assertEqual(selected, dict(query, q=[pack["clarifications"][0]["options"][0]["question"]]))
                self.assertIn("原问题提及 中国、美国，筛选选择 美国", text)
                self.assertIn("未支持：美国；排除：韩国", text)

    def test_clarification_read_mode_uses_read_search_and_accepted_only(self):
        pack = self.clarification_pack()
        query = {"date": ["2026-06-15"], "company_type": ["股份有限公司"], "question_id": ["q60"],
                 "cursor": ["old"], "raw_q": ["旧词"], "return": ["/read"]}
        with mock.patch.object(viewer, "run_query", return_value=pack) as run, \
                mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}) as search:
            text = self.render(viewer.search_page, "中美公司法？", query=query, mode="read")
        section = self.clarification_section(text)
        self.assertFalse(self.hrefs(section, "/search"))
        selected = self.params(self.hrefs(section, "/read/search")[0])
        self.assertEqual(selected, {"q": ["中国、美国：股东对公司债务承担什么责任？"],
                                    "company_type": query["company_type"], "date": query["date"]})
        self.assertTrue(run.call_args.kwargs["accepted_only"])
        self.assertTrue(search.call_args.kwargs["accepted_only"])
        self.assertNoDraft(text)

    def test_clarification_scope_prefix_falls_back_to_resolved_without_default_countries(self):
        for resolved, prefix in ((["us"], "美国："), ([], "")):
            with self.subTest(resolved=resolved):
                pack = self.clarification_pack()
                pack["scope"].update(requested=[], resolved=resolved)
                with mock.patch.object(viewer, "run_query", return_value=pack), \
                        mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}):
                    text = self.render(viewer.search_page, "公司法？")
                selected = self.params(self.hrefs(self.clarification_section(text), "/search")[0])
                self.assertEqual(selected, {"q": [prefix + pack["clarifications"][0]["options"][0]["question"]]})

    def test_clarification_escapes_text_and_link_attributes(self):
        pack = self.clarification_pack()
        payload = '\"><img src=x onerror="bad">\'&'
        item = pack["clarifications"][0]
        item.update(text="原话" + payload, reason="原因" + payload)
        option = item["options"][0]
        option.update(title="目录" + payload, question="争点" + payload + "&question_id=q60&raw_q=evil")
        query = {"jurisdiction": ["cn"], "company_type": [payload], "date": ["2026-06-15"]}
        with mock.patch.object(viewer, "run_query", return_value=pack), \
                mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}):
            text = self.render(viewer.search_page, item["text"], query=query)
        section = self.clarification_section(text)
        for value in (item["text"], item["reason"], option["title"]):
            self.assertIn(html.escape(value, quote=True), section)
        self.assertNotIn("<img", section)
        tag = re.findall(r'<a\b[^>]*>', section)[0]
        self.assertEqual(set(self.attrs(tag)), {"href"})
        self.assertIn("&amp;", tag)
        self.assertIn("%22", tag)
        self.assertNotIn(payload, tag)
        selected = self.params(self.hrefs(section, "/search")[0])
        self.assertEqual(selected, dict(query, q=[option["question"]]))

    def test_clarification_without_options_has_clear_guidance(self):
        pack = self.clarification_pack()
        pack["clarifications"] = [{"intent_index": index, "text": f"宽泛问题{index}", "reason": "请细化", **options}
                                  for index, options in enumerate(({}, {"options": None}, {"options": []}))]
        with mock.patch.object(viewer, "run_query", return_value=pack), \
                mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}):
            text = self.render(viewer.search_page, "宽泛问题")
        section = self.clarification_section(text)
        self.assertEqual(section.count("暂无可选研究问题，请在上方输入中补充具体争点后重新查询。"), 3)
        self.assertNotIn("<a ", section)
        for item in pack["clarifications"]:
            self.assertIn(item["text"], section)
            self.assertIn(item["reason"], section)

    def test_clarification_coexists_with_specific_question_evidence_and_cases(self):
        self.accept_visible_findings()
        for mode in ("show", "read"):
            with self.subTest(mode=mode):
                pack = self.query_pack()
                pack["clarifications"] = self.clarification_pack()["clarifications"]
                pack["intents"].append({"text": "公司法有哪些规定？", "status": "needs_clarification"})
                pack["cases"] = [{"id": "fixture-case", "title": "具体问题案例线索", "jurisdiction": "cn"}]
                with mock.patch.object(viewer, "run_query", return_value=pack), \
                        mock.patch.object(viewer, "raw_search_page", return_value={"rows": [], "total": 0}):
                    text = self.render(viewer.search_page, "股东责任？公司法有哪些规定？", mode=mode)
                self.clarification_section(text)
                self.assertIn("部分覆盖", text)
                prefix = "/read" if mode == "read" else ""
                self.assertTrue(self.hrefs(text, prefix + "/q/q29"))
                self.assertTrue(self.hrefs(text, prefix + "/q/q60"))
                self.assertEqual(self.evidence(text)["question_id"], "q60")
                self.assertIn("具体问题案例线索", text)
                self.assertNotIn("data-evidence=", self.clarification_section(text))
                if mode == "read":
                    self.assertNoDraft(text)

    def test_neighbors_next_question_other_country_and_edges_keep_read_context(self):
        self.accept_visible_findings()
        self.update("INSERT INTO edge VALUES (1,'cn-company-1','kr-company-1','cites','引用韩国条文','resolved')")
        self.update("INSERT INTO edge VALUES (2,'in-companies-1','cn-company-1','cites','印度引用本条','resolved')")
        query = self.research_query("read")
        text = self.render(viewer.neighbors, "cn-company-1", self.start, self.end, "read", query)
        self.assertIn("<h2>接着读</h2>", text)
        self.assertIn("同一问题的越南条文", text)
        for path in ("/read/q/q29", "/read/p/vn-enterprise-1", "/read/p/kr-company-1", "/read/p/in-companies-1"):
            links = self.hrefs(text, path)
            self.assertEqual(len(links), 1, path)
            params = self.params(links[0])
            self.assertResearchParams(params, query)
            self.assertEqual(params["a"], ["cn"])
            self.assertEqual(params["b"], ["vn"])
            target = params["return"][0]
            self.assertEqual(viewer.safe_return(target, "INVALID"), target)
            self.assertResearchParams(self.params(target), query)
            if path == "/read/p/vn-enterprise-1":
                self.assertEqual((params["start"], params["end"]), ([str(self.start)], [str(self.end)]))
                self.assertEqual(urlsplit(target).path, "/read/q/q29")
            else:
                self.assertSearchReturn(params, query, "read")
        self.assertNotRegex(text, r'href="/(?:q|p)/')
        self.assertNoDraft(text)
        unsafe = dict(query, **{"return": ["//evil.test/x"]})
        text = self.render(viewer.neighbors, "cn-company-1", mode="read", query=unsafe)
        self.assertNotIn("evil.test", text)
        for path in ("/read/p/kr-company-1", "/read/p/in-companies-1"):
            for href in self.hrefs(text, path):
                target = self.params(href)["return"][0]
                self.assertEqual(target, "/read/law/cn-company")

    def test_workspace_pair_topic_and_filter_survive_comparison_return(self):
        query = {"a": ["kr"], "b": ["in"], "topic": ["company"], "term": ['责任"<&']}
        text = self.render(viewer.home, "show", query)
        _, body = self.form(text, "compare-scope")
        self.assertEqual(self.fields(body), {key: value[0] for key, value in query.items()})
        card = next(self.attrs(tag) for tag in re.findall(r'<a\b[^>]*>', text)
                    if self.attrs(tag).get("class") == "question-card" and '/q/q29?' in tag)
        params = self.params(card["href"])
        self.assertEqual(params["a"], ["kr"])
        self.assertEqual(params["b"], ["in"])
        self.assertEqual(self.params(params["return"][0]), query)
        params.update(a=["sa"], b=["th"])
        comparison = self.render(viewer.question_page, "q29", "show", params)
        back = next(href for href in self.hrefs(comparison, "/workspace") if "term=" in href)
        self.assertEqual(self.params(back), dict(query, a=["sa"], b=["th"]))

    def test_keyword_suggestions_preserve_scope_without_claiming_evidence(self):
        pack = self.query_pack()
        pack.update(hits=[], outcome="no_match", message="没有命中")
        pack["scope"].update(requested=["kr", "in"], resolved=["kr", "in"])
        query = {"a": ["kr"], "b": ["in"], "company_type": ["有限责任公司"]}
        with mock.patch.object(viewer, "run_query", return_value=pack):
            text = self.render(viewer.search_page, "有限责任", query=query)
            self.assertIn("这是题名匹配，不是检索结论", text)
            href = self.hrefs(text, "/q/q29")[0]
            params = self.params(href)
            for key in query:
                self.assertEqual(params[key], query[key])
            self.assertEqual(self.params(params["return"][0])["q"], ["有限责任"])
            accepted = self.render(viewer.search_page, "有限责任", query=query, mode="read")
            self.assertNotIn('class="catalog-suggestions"', accepted)

    def test_home_full_catalog_is_ssr_visible_filterable_and_explicit_about_state(self):
        self.fill_catalog()
        self.update("INSERT INTO gap VALUES ('q10','cn','no_match')")
        text = self.render(viewer.home, "show")
        catalog = re.search(r'<section class="compare" id="question-catalog">(.*?)<script>', text, re.S)[1]
        self.assertNotRegex(catalog, r'<[^>]+\shidden(?:[\s=>])')
        rows = re.findall(r'<tr\b([^>]*)>(.*?)</tr>', catalog, re.S)
        question_rows = [(tag, body) for tag, body in rows if re.search(r'<th><a href="/q/', body)]
        # q8 is intentionally excluded from the research catalog by ordered_questions.
        self.assertEqual(len(question_rows), 100)
        self.assertFalse(self.hrefs(catalog, "/q/q8"))
        for tag, body in question_rows:
            self.assertTrue(self.attrs(tag).get("data-question"))
        chapters = re.findall(r'<section class="catalog-chapter" id="([^"]+)">', catalog)
        buttons = [self.attrs(tag) for tag in re.findall(r'<button\b[^>]*>', catalog)]
        self.assertEqual(len(buttons), 10)
        self.assertEqual({button["aria-controls"] for button in buttons}, set(chapters))
        self.assertEqual([button["aria-pressed"] for button in buttons], ["true"] + ["false"] * 9)
        self.assertIn('for="catalog-keywords"', catalog)
        self.assertIn('id="catalog-keywords"', catalog)
        self.assertIn('aria-describedby="catalog-status"', catalog)
        self.assertIn('id="catalog-status" role="status" aria-live="polite"', catalog)
        self.assertIn("共 100 个研究问题", catalog)
        for state in ("待形成", "待补材料", "未命中"):
            self.assertIn(state, catalog)
        self.assertNotIn("待审核", catalog)
        self.assertNotIn("检索失败", catalog)
        self.assertIn("不代表该法域没有规定", catalog)

    @unittest.skipUnless(shutil.which("node"), "Node is optional for rendered catalog interactions")
    def test_home_inline_catalog_javascript_cross_topic_zero_clear_and_click(self):
        self.fill_catalog()
        text = self.render(viewer.home, "show")
        scripts = [script for script in re.findall(r'<script(?:\s[^>]*)?>(.*?)</script>', text, re.S)
                   if "catalog-keywords" in script and "tr[data-question]" in script]
        self.assertEqual(len(scripts), 1)
        chapters = [{"attrs": {"id": chapter_id},
                     "rows": [self.attrs(tag) for tag in re.findall(r'<a\b([^>]*)>', body)
                              if self.attrs(tag).get("class") == "question-card"]}
                    for chapter_id, body in re.findall(r'<section class="catalog-chapter" id="([^"]+)">(.*?)</section>', text, re.S)]
        jumps = re.search(r'<div class="jumps"[^>]*>(.*?)</div>', text, re.S)[1]
        buttons = [self.attrs(tag) for tag in re.findall(r'<button\b[^>]*>', jumps)]
        payload = {"script": scripts[0], "chapters": chapters, "buttons": buttons, "term": "期限"}
        script = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', c => input += c);
process.stdin.on('end', () => {
  const spec = JSON.parse(input);
  let hiddenWrites = 0;
  class Element {
    constructor(attrs = {}) {
      this.attrs = {...attrs}; this.id = attrs.id || ''; this.value = '';
      this.textContent = ''; this._href = attrs.href || ''; this.listeners = {};
      this.dataset = Object.fromEntries(Object.entries(attrs).filter(([k]) => k.startsWith('data-')).map(([k,v]) => [k.slice(5),v]));
      this._hidden = Object.hasOwn(attrs, 'hidden');
      this.classes = new Set((attrs.class || '').split(/\s+/).filter(Boolean));
      this.classList = {toggle: (name, on) => on ? this.classes.add(name) : this.classes.delete(name)};
    }
    get href() { return new URL(this._href, 'http://localhost').href; }
    set href(value) { this._href = value; }
    get hidden() { return this._hidden; }
    set hidden(value) { this._hidden = Boolean(value); hiddenWrites++; }
    getAttribute(name) { return this.attrs[name] ?? null; }
    setAttribute(name, value) { this.attrs[name] = String(value); }
    addEventListener(name, callback) { (this.listeners[name] ||= []).push(callback); }
    dispatch(name) {
      assert.ok(this.listeners[name]?.length, 'missing ' + name + ' listener');
      this.listeners[name].forEach(callback => callback({target: this}));
    }
  }
  const buttons = spec.buttons.map(attrs => new Element(attrs));
  const chapters = spec.chapters.map(specification => {
    const chapter = new Element(specification.attrs);
    chapter.rows = specification.rows.map(attrs => new Element(attrs));
    chapter.querySelectorAll = selector => {
      if (selector === '.question-card') return chapter.rows;
      assert.equal(selector, 'tr[data-question]'); return [];
    };
    const wrap = new Element();
    chapter.querySelector = selector => {
      assert.equal(selector, '.matrix-wrap'); return wrap;
    };
    return chapter;
  });
  const idle = chapters.map(chapter => {
    const input = new Element();
    input.closest = selector => { assert.equal(selector, 'section'); return chapter; };
    return input;
  });
  const ids = Object.fromEntries(['catalog-keywords', 'catalog-status', 'catalog-theme'].map(id => [id, new Element({id})]));
  const form = {topic: new Element(), term: new Element()};
  const scope = new Element(), task = new Element(), hint = new Element();
  scope.elements = {a: {value: 'cn', selectedOptions: [{text: '中国'}]}, b: {value: 'kr', selectedOptions: [{text: '韩国'}]}};
  task.elements = {a: new Element(), b: new Element()};
  task.querySelector = selector => { assert.equal(selector, '.scope-names'); return hint; };
  const document = {
    querySelector: selector => {
      if (selector === '.compare-scope') return scope;
      if (selector === '.task-form') return task;
      if (selector === '.catalog-layout') return new Element({'data-topic':'company'});
      if (selector === '.compare-scope [name=topic]') return form.topic;
      if (selector === '.compare-scope [name=term]') return form.term;
      throw new Error('unmodeled selector ' + selector);
    },
    getElementById: id => { assert.ok(ids[id], 'unexpected id ' + id); return ids[id]; },
    querySelectorAll: selector => {
      if (selector === '.jumps button') return buttons;
      if (selector === '.catalog-chapter') return chapters;
      if (selector === '[data-idle]') return idle;
      throw new Error('unmodeled selector ' + selector);
    }
  };
  const filter = ids['catalog-keywords'], status = ids['catalog-status'];
  const visibleChapters = () => chapters.filter(chapter => !chapter.hidden);
  const visibleRows = () => visibleChapters().flatMap(chapter => chapter.rows.filter(row => !row.hidden));
  const selected = () => buttons.filter(button => button.getAttribute('aria-pressed') === 'true').map(button => button.getAttribute('data-key'));
  vm.runInNewContext(spec.script, {document, URL, location: {origin: 'http://localhost'}}, {timeout: 2000});
  scope.dispatch('change');
  assert.equal(task.elements.b.value, 'kr');
  assert.equal(hint.textContent, '中国、韩国');
  scope.elements.b.value = ''; task.dispatch('submit');
  assert.equal(task.elements.b.value, '');
  assert.equal(hint.textContent, '中国');
  assert.ok(hiddenWrites > 0, 'rendered script must drive DOM hidden properties');
  assert.deepEqual(visibleChapters().map(chapter => chapter.id), ['sec-company']);
  assert.deepEqual(selected(), ['company']);
  assert.equal(visibleRows().length, 50);
  assert.equal(form.topic.value, 'company');
  filter.value = '  ' + spec.term + '  '; filter.dispatch('input');
  const expected = spec.chapters.flatMap(chapter => chapter.rows).filter(row => row['data-question'].includes(spec.term)).length;
  assert.ok(visibleChapters().length > 1, 'keyword must match across themes');
  assert.equal(visibleRows().length, expected);
  assert.ok(visibleRows().every(row => row.getAttribute('data-question').includes(spec.term)));
  assert.equal(status.textContent, '找到 ' + expected + ' 个研究问题');
  assert.deepEqual(selected(), []); assert.equal(form.term.value, filter.value);
  for (const row of visibleRows()) {
    const link = new URL(row.href);
    const back = new URL(link.searchParams.get('return'), 'http://localhost');
    assert.equal(back.searchParams.get('term'), filter.value);
    assert.equal(link.searchParams.get('a'), 'cn');
    assert.equal(link.searchParams.get('b'), 'vn');
  }
  filter.value = '不存在的目录词语'; filter.dispatch('input');
  assert.equal(visibleRows().length, 0); assert.equal(visibleChapters().length, 0);
  assert.equal(status.textContent, '没有匹配的问题，试试更短的关键词，或输入完整问题检索。');
  filter.value = ''; filter.dispatch('input');
  assert.deepEqual(visibleChapters().map(chapter => chapter.id), ['sec-company']);
  assert.equal(visibleRows().length, 50); assert.deepEqual(selected(), ['company']);
  assert.equal(form.topic.value, 'company');
  filter.value = spec.term; filter.dispatch('input');
  const patent = buttons.find(button => button.getAttribute('data-key') === 'patent');
  patent.dispatch('click');
  assert.equal(filter.value, ''); assert.deepEqual(selected(), ['patent']);
  assert.deepEqual(visibleChapters().map(chapter => chapter.id), ['sec-patent']);
  assert.equal(visibleRows().length, 4);
  assert.equal(form.topic.value, 'patent');
  assert.equal(form.term.value, '');
  assert.equal(status.textContent, '当前主题 4 个问题');
  ids['catalog-theme'].value = 'company'; ids['catalog-theme'].dispatch('change');
  assert.equal(visibleRows().length, 50);
  assert.equal(form.topic.value, 'company');
  console.log('catalog DOM OK');
});
'''
        result = subprocess.run([shutil.which("node"), "-e", script], input=json.dumps(payload, ensure_ascii=False),
                                text=True, encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("catalog DOM OK", result.stdout)


class HTTPTest(Fixture):
    def setUp(self):
        super().setUp()
        self.log = mock.patch.object(viewer.Handler, "log_message")
        self.log.start()
        self.server = viewer.ThreadingHTTPServer(("127.0.0.1", 0), viewer.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.host = "127.0.0.1:" + str(self.server.server_port)
        self.origin = "http://" + self.host

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.log.stop()
        super().tearDown()

    def request(self, method, path, form=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        data = urlencode(form).encode() if isinstance(form, dict) else form
        got = {"Content-Type": "application/x-www-form-urlencoded"} if method == "POST" else {}
        got.update(headers or {})
        try:
            # Windows 上服务端提前响应时，分两次发送请求头和正文可能导致连接中止。
            chunks = []
            with mock.patch.object(connection, "send", chunks.append):
                connection.request(method, path, body=data, headers=got)
            connection.send(b"".join(chunks))
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode("utf-8", "replace")
        finally:
            connection.close()

    def test_privacy_page_is_available_without_database_or_login(self):
        with mock.patch.object(viewer, "DB", self.path.parent / "missing.sqlite"):
            status, headers, text = self.request("GET", "/privacy")
        self.assertEqual(status, 200)
        self.assertNotIn("Set-Cookie", headers)
        self.assertNotIn("<script", text)
        for expected in ('<h1>隐私政策</h1>', 'href="/"', '返回首页', '浏览历史', '清空资料夹',
                         'Markdown', 'Cookie', '审核记录', 'GitHub', 'mailto:202383015@uibe.edu.cn'):
            self.assertIn(expected, text)

    def test_agent_guide_is_standalone_and_does_not_require_database(self):
        with mock.patch.object(viewer, "DB", self.path.parent / "missing.sqlite"):
            status, _, text = self.request("GET", "/guide/agents")
        self.assertEqual(status, 200)
        for required in ("Qoder", "Codex", "DeepSeek Harness", "WorkBuddy / Workbody",
                         ".qoder/skills", ".agents/skills", ".dsh/skills", "LAW_GRAPH_DB",
                         "retrieve.py get", "check.py", "navigator.clipboard", "请手动复制"):
            self.assertIn(required, text)
        self.assertIn('tools/install_demo.py', text)
        self.assertNotIn('data/preview/pilot.sqlite', text)
        self.assertIn('aria-current=page', text)
        self.assertNotIn('href="/#agents"', text)
        self.assertNotIn('<form class="find"', text)

    def login(self):
        os.environ["LAW_GRAPH_REVIEW_TOKEN"] = 'secret-令牌"&'
        status, headers, _ = self.request("POST", "/review/login", {"token": os.environ["LAW_GRAPH_REVIEW_TOKEN"]}, {"Origin": self.origin})
        self.assertEqual(status, 303)
        cookie = headers["Set-Cookie"].split(";")[0]
        _, _, text = self.request("GET", "/review/q/q29?a=cn&b=vn", headers={"Cookie": cookie})
        csrf = html.unescape(re.search(r'name="csrf" value="([^"]+)"', text)[1])
        return cookie, csrf, headers

    def state(self):
        conn = sqlite3.connect(self.path)
        try:
            status = conn.execute("SELECT status FROM finding WHERE id=1").fetchone()[0]
            exists = conn.execute("SELECT count(*) FROM sqlite_master WHERE name='review_audit'").fetchone()[0]
            audit = conn.execute("SELECT * FROM review_audit").fetchall() if exists else []
            return status, audit
        finally:
            conn.close()

    def test_product_homepage_and_workspace_are_separate_routes(self):
        before = self.path.read_bytes()
        status, _, text = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("跨法域商事法律对照", text)
        self.assertIn('href="/workspace"', text)
        self.assertIn('class="lg-language" href="/en"', text)
        for path in ("/en", "/en/"):
            status, _, english = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertIn('<html lang="en">', english)
            self.assertIn('class="lg-language" href="/"', english)
            self.assertIn('href="/en/workspace"', english)
            self.assertIn('href="/en/privacy">Privacy policy</a>', english)
        status, _, text = self.request("GET", "/workspace")
        self.assertEqual(status, 200)
        self.assertIn("同一个问题，看清不同法域的规定。", text)
        self.assertIn('class="task-form"', text)
        for path, mime in (("/landing.css", "text/css"), ("/landing.js", "text/javascript")):
            status, headers, _ = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertTrue(headers["Content-Type"].startswith(mime))
        self.assertEqual(before, self.path.read_bytes())

    def test_workspace_language_preserves_query_and_source_evidence(self):
        before = self.path.read_bytes()
        path = '/workspace?a=cn&b=vn'
        status, _, english = self.request('GET', '/en' + path)
        self.assertEqual(status, 200)
        self.assertIn('Compare how jurisdictions handle the same question.', english)
        self.assertIn('action="/en/search"', english)
        self.assertIn('href="/workspace?a=cn&amp;b=vn" hreflang="zh-CN"', english)
        self.assertIn('>Vietnam</option>', english)

        path = '/q/q29?a=cn&b=vn'
        _, _, chinese = self.request('GET', path)
        status, _, english = self.request('GET', '/en' + path)
        self.assertEqual(status, 200)
        self.assertIn('Save evidence', english)
        self.assertIn('href="/en/p/', english)
        for attribute in ('data-evidence', 'data-research-context'):
            values = re.findall(fr'{attribute}="([^"]+)"', english)
            self.assertTrue(values)
            self.assertEqual(values, re.findall(fr'{attribute}="([^"]+)"', chinese))
        self.assertEqual(before, self.path.read_bytes())

    def test_english_privacy_and_guide_are_available_without_database(self):
        with mock.patch.object(viewer, 'DB', self.path.parent / 'missing.sqlite'):
            status, headers, privacy = self.request('GET', '/en/privacy')
            self.assertEqual(status, 200)
            self.assertNotIn('Set-Cookie', headers)
            self.assertNotIn('<script', privacy)
            for text in ('<h1>Privacy policy</h1>', 'browser history', 'up to eight hours', 'href="/privacy"', 'href="/en/research"'):
                self.assertIn(text, privacy)
            status, _, guide = self.request('GET', '/en/guide/agents')
            self.assertEqual(status, 200)
            self.assertIn('Prepare the local environment', guide)
            self.assertIn('>Copy</button>', guide)
            self.assertIn('公司债务', guide)

    def test_library_route_and_source_breadcrumbs(self):
        before = self.path.read_bytes()
        status, _, text = self.request("GET", "/library")
        self.assertEqual(status, 200)
        self.assertIn('<h1>法规原文</h1>', text)
        self.assertIn('href="/realm/cn"', text)
        self.assertEqual(viewer.safe_return("/library"), "/library")
        _, _, realm = self.request("GET", "/realm/cn")
        self.assertIn('href="/library" class="on"', realm)
        self.assertIn("返回法规原文", realm)
        _, _, law = self.request("GET", "/law/cn-company")
        self.assertIn('href="/realm/cn"', law)
        self.assertIn("返回法域目录", law)
        self.assertEqual(before, self.path.read_bytes())

    def test_http_not_found_and_missing_database_are_real_statuses(self):
        for path in ("/unknown", "/q/q999", "/read/q/q999", "/p/missing", "/read/p/missing", "/law/missing", "/realm/zz", "/c/missing", "/map/law/missing"):
            self.assertEqual(self.request("GET", path)[0], 404, path)
        with mock.patch.object(viewer, "DB", Path(self.tmp.name) / "absent.sqlite"):
            self.assertEqual(self.request("GET", "/")[0], 503)

    def test_security_headers_cover_pages_assets_errors_and_review_redirects(self):
        before = self.path.read_bytes()
        responses = [self.request("GET", path) for path in ("/", "/workspace", "/research", "/landing.css", "/research.js", "/unknown")]
        responses.extend(self.request(method, "/research") for method in ("HEAD", "DELETE"))
        with mock.patch.object(viewer, "DB", Path(self.tmp.name) / "absent.sqlite"):
            responses.append(self.request("GET", "/"))
        _, _, redirect_headers = self.login()
        responses.append((303, redirect_headers, ""))
        expected = {
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Content-Security-Policy": "base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'",
        }
        for status, headers, _ in responses:
            for name, value in expected.items():
                self.assertEqual(headers.get(name), value, (status, name))
        self.assertEqual(before, self.path.read_bytes())

    def test_default_review_disabled_and_post_cannot_modify(self):
        before = self.path.read_bytes()
        self.assertEqual(self.request("GET", "/review")[0], 404)
        self.assertEqual(self.request("POST", "/finding/1/accept", {}, {"Origin": self.origin})[0], 404)
        self.assertEqual(self.state(), ("draft", []))
        self.assertEqual(before, self.path.read_bytes())

    def test_login_required_constant_compare_and_cookie_flags(self):
        os.environ["LAW_GRAPH_REVIEW_TOKEN"] = "secret"
        self.assertEqual(self.request("GET", "/review")[0], 401)
        self.assertEqual(self.request("POST", "/review/login", {"token": "wrong"}, {"Origin": self.origin})[0], 401)
        with mock.patch.object(viewer.hmac, "compare_digest", wraps=viewer.hmac.compare_digest) as compare:
            cookie, csrf, headers = self.login()
        self.assertTrue(compare.called)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.assertNotIn("secret", cookie)
        self.assertGreater(len(csrf), 32)
        self.assertEqual(self.state(), ("draft", []))

    def test_origin_host_csrf_and_body_limits(self):
        cookie, csrf, _ = self.login()
        form = {"csrf": csrf, "expected_status": "draft"}
        for headers in ({"Cookie": cookie}, {"Cookie": cookie, "Origin": "http://evil.test"},
                        {"Cookie": cookie, "Origin": self.origin, "Host": "evil.test"}):
            self.assertEqual(self.request("POST", "/finding/1/accept", form, headers)[0], 403)
        self.assertEqual(self.request("POST", "/finding/1/accept", {"csrf": "forged", "expected_status": "draft"}, {"Cookie": cookie, "Origin": self.origin})[0], 403)
        self.assertEqual(self.request("POST", "/finding/1/accept", b"x" * (viewer.MAX_BODY + 1), {"Cookie": cookie, "Origin": self.origin})[0], 413)
        self.assertEqual(self.request("POST", "/finding/1/accept", b"csrf=x&csrf=y", {"Cookie": cookie, "Origin": self.origin})[0], 400)
        self.assertEqual(self.state(), ("draft", []))

    def test_rejection_requires_reason_and_audits_authorized_transition(self):
        cookie, csrf, _ = self.login()
        headers = {"Cookie": cookie, "Origin": self.origin}
        form = {"csrf": csrf, "expected_status": "draft", "reason": "  "}
        self.assertEqual(self.request("POST", "/finding/1/reject", form, headers)[0], 400)
        form["reason"] = "条件与引文不符"
        status, response, _ = self.request("POST", "/finding/1/reject", form, headers)
        self.assertEqual(status, 303)
        self.assertEqual(response["Location"], "/review/q/q29")
        state, audit = self.state()
        self.assertEqual(state, "rejected")
        self.assertEqual(len(audit), 1)
        row = audit[0]
        self.assertEqual(row[1:3], ("finding", "1"))
        self.assertTrue(row[3].startswith("reviewer:"))
        self.assertTrue(row[4].endswith("Z"))
        self.assertEqual(row[5:8], ("draft", "rejected", "条件与引文不符"))
        self.assertEqual(len(row[8]), 64)
        self.assertEqual(json.loads(row[9])["body_sha256"], common.sha256(self.body))
        self.assertNotIn(os.environ["LAW_GRAPH_REVIEW_TOKEN"], str(audit))

    def test_all_derived_types_have_authorized_review_and_audit(self):
        cookie, csrf, _ = self.login()
        headers = {"Cookie": cookie, "Origin": self.origin}
        _, _, text = self.request("GET", "/review/p/cn-company-1", headers={"Cookie": cookie})
        self.assertIn('/digest/cn-company-1/accept', text)
        _, _, text = self.request("GET", "/review/q/q29", headers={"Cookie": cookie})
        self.assertIn('/country_note/q29/accept', text)
        for path in ("/finding/1/accept", "/finding/2/accept", "/country_note/q29/accept",
                     "/comparison/q29/accept", "/aspect/q29/common/accept", "/digest/cn-company-1/accept"):
            self.assertEqual(self.request("POST", path, {"csrf": csrf, "expected_status": "draft"}, headers)[0], 303, path)
        conn = sqlite3.connect(self.path)
        try:
            audits = conn.execute("SELECT object_type, object_id FROM review_audit ORDER BY id").fetchall()
        finally:
            conn.close()
        self.assertEqual({row[0] for row in audits}, {"finding", "country_note", "comparison", "aspect", "digest"})
        self.assertEqual(len(audits), 6)
        self.assertEqual(audits[:2], [("finding", "1"), ("finding", "2")])
        self.assertEqual(self.request("POST", "/review/logout", {"csrf": csrf}, headers)[0], 303)
        self.assertEqual(self.request("GET", "/review", headers={"Cookie": cookie})[0], 401)

    def test_post_length_type_and_expected_state_boundaries(self):
        cookie, csrf, _ = self.login()
        headers = {"Cookie": cookie, "Origin": self.origin}
        form = {"csrf": csrf, "expected_status": "draft"}
        self.assertEqual(self.request("POST", "/finding/1/accept", form, dict(headers, **{"Content-Type": "application/json"}))[0], 415)
        self.assertEqual(self.request("POST", "/finding/1/accept", b"", dict(headers, **{"Content-Length": "-1"}))[0], 400)
        self.assertEqual(self.request("POST", "/finding/1/accept", {"csrf": csrf, "expected_status": "accepted"}, headers)[0], 409)
        self.assertEqual(self.state(), ("draft", []))

    def test_concurrent_original_state_check_has_one_winner(self):
        cookie, csrf, _ = self.login()
        def submit(_):
            return self.request("POST", "/finding/1/accept", {"csrf": csrf, "expected_status": "draft"}, {"Cookie": cookie, "Origin": self.origin})[0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(submit, range(2)))
        self.assertEqual(sorted(statuses), [303, 409])
        state, audit = self.state()
        self.assertEqual(state, "accepted")
        self.assertEqual(len(audit), 1)

    def test_return_cannot_redirect_external_and_token_rotation_expires_session(self):
        cookie, csrf, _ = self.login()
        status, headers, _ = self.request("POST", "/finding/1/accept", {"csrf": csrf, "expected_status": "draft", "return": "//evil.test"}, {"Cookie": cookie, "Origin": self.origin})
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/review")
        os.environ["LAW_GRAPH_REVIEW_TOKEN"] = "rotated"
        self.assertEqual(self.request("GET", "/review", headers={"Cookie": cookie})[0], 401)

    def test_forged_original_quote_cannot_be_accepted(self):
        cookie, csrf, _ = self.login()
        self.update("UPDATE finding SET quote_start=0 WHERE id=1")
        status, _, _ = self.request("POST", "/finding/1/accept", {"csrf": csrf, "expected_status": "draft"}, {"Cookie": cookie, "Origin": self.origin})
        self.assertEqual(status, 409)
        self.assertEqual(self.state(), ("draft", []))

    def test_invalid_finding_sources_block_accept_but_allow_rejection(self):
        cookie, csrf, _ = self.login()
        headers = {"Cookie": cookie, "Origin": self.origin}
        form = {"csrf": csrf, "expected_status": "draft"}
        defects = ("UPDATE finding SET provision_id=NULL WHERE id=1",
                   "UPDATE finding SET provision_id='missing' WHERE id=1",
                   "UPDATE finding SET jurisdiction='vn' WHERE id=1",
                   "UPDATE finding SET question_id='missing' WHERE id=1",
                   "UPDATE finding SET quote=NULL WHERE id=1",
                   "UPDATE finding SET quote='forged' WHERE id=1",
                   "UPDATE finding SET quote_start=NULL WHERE id=1",
                   "UPDATE finding SET quote_start='bad' WHERE id=1",
                   "UPDATE finding SET quote_end=9999 WHERE id=1",
                   "UPDATE provision SET body_sha256='forged' WHERE id='cn-company-1'",
                   "UPDATE provision SET instrument_id='missing' WHERE id='cn-company-1'")
        for sql in defects:
            with self.subTest(defect=sql):
                self.update("UPDATE finding SET provision_id='cn-company-1',jurisdiction='cn',question_id='q29',"
                            "quote=?,quote_start=?,quote_end=?,status='draft' WHERE id=1",
                            (self.quote, self.start, self.end))
                self.update("UPDATE provision SET instrument_id='cn-company',body_sha256=? WHERE id='cn-company-1'",
                            (common.sha256(self.body),))
                self.update(sql)
                before, state = self.path.read_bytes(), self.state()
                self.assertEqual(self.request("POST", "/finding/1/accept", form, headers)[0], 409)
                self.assertEqual(self.state(), state)
                self.assertEqual(before, self.path.read_bytes())
                self.assertEqual(self.request("POST", "/finding/1/reject", dict(form, reason="无效来源"), headers)[0], 303)
                status, audit = self.state()
                self.assertEqual(status, "rejected")
                self.assertEqual(len(audit), len(state[1]) + 1)
                self.assertEqual(audit[-1][1:3], ("finding", "1"))

    def test_invalid_digest_sources_block_accept_but_allow_rejection(self):
        cookie, csrf, _ = self.login()
        headers = {"Cookie": cookie, "Origin": self.origin}
        form = {"csrf": csrf, "expected_status": "draft"}
        defects = ("UPDATE digest SET quote=NULL WHERE provision_id='cn-company-1'",
                   "UPDATE digest SET quote_start=-1 WHERE provision_id='cn-company-1'",
                   "UPDATE digest SET quote_end=9999 WHERE provision_id='cn-company-1'",
                   "UPDATE provision SET body_sha256='forged' WHERE id='cn-company-1'",
                   "UPDATE provision SET instrument_id='missing' WHERE id='cn-company-1'",
                   "UPDATE digest SET provision_id='missing' WHERE provision_id='cn-company-1'")
        for sql in defects:
            with self.subTest(defect=sql):
                self.update("UPDATE digest SET provision_id='cn-company-1',quote=?,quote_start=?,quote_end=?,status='draft' "
                            "WHERE provision_id IN ('cn-company-1','missing')", (self.quote, self.start, self.end))
                self.update("UPDATE provision SET instrument_id='cn-company',body_sha256=? WHERE id='cn-company-1'",
                            (common.sha256(self.body),))
                self.update(sql)
                pid = "missing" if sql.startswith("UPDATE digest SET provision_id=") else "cn-company-1"
                path = "/digest/" + pid
                before, state = self.path.read_bytes(), self.state()
                self.assertEqual(self.request("POST", path + "/accept", form, headers)[0], 409)
                self.assertEqual(self.state(), state)
                self.assertEqual(before, self.path.read_bytes())
                self.assertEqual(self.request("POST", path + "/reject", dict(form, reason="无效来源"), headers)[0], 303)
                self.assertEqual(len(self.state()[1]), len(state[1]) + 1)
                conn = sqlite3.connect(self.path)
                try:
                    self.assertEqual(conn.execute("SELECT status FROM digest WHERE provision_id=?", (pid,)).fetchone()[0], "rejected")
                finally:
                    conn.close()

    def test_comparison_accept_requires_every_accepted_valid_dependency(self):
        cookie, csrf, _ = self.login()
        headers = {"Cookie": cookie, "Origin": self.origin}
        form = {"csrf": csrf, "expected_status": "draft"}
        for ids in ("", "not json", "{}", "1", "[]", "[true]", "[null]", '[1,"2"]', "[1.0,2]",
                    "[1,1]", "[1,999]", "[9223372036854775808]", "[-9223372036854775809]"):
            with self.subTest(dependencies=ids):
                self.update("UPDATE comparison SET finding_ids=?", (ids,))
                self.update("UPDATE finding SET status='accepted' WHERE id IN (1,2)")
                before = self.path.read_bytes()
                self.assertEqual(self.request("POST", "/comparison/q29/accept", form, headers)[0], 409)
                self.assertEqual(self.state(), ("accepted", []))
                self.assertEqual(before, self.path.read_bytes())
        self.update("UPDATE comparison SET finding_ids='[1,2]'")
        defects = ("UPDATE finding SET status='draft' WHERE id=2",
                   "UPDATE finding SET status='rejected' WHERE id=2",
                   "UPDATE finding SET question_id='q60' WHERE id=2",
                   "UPDATE finding SET jurisdiction='cn' WHERE id=2",
                   "UPDATE finding SET provision_id=NULL WHERE id=2",
                   "UPDATE finding SET provision_id='missing' WHERE id=2",
                   "UPDATE finding SET quote='forged' WHERE id=2",
                   "UPDATE finding SET quote_start=0 WHERE id=2",
                   "UPDATE finding SET quote_end=9999 WHERE id=2",
                   "UPDATE provision SET body_sha256='forged' WHERE id='vn-enterprise-1'",
                   "UPDATE provision SET instrument_id='missing' WHERE id='vn-enterprise-1'")
        for sql in defects:
            with self.subTest(defect=sql):
                self.update("UPDATE finding SET status='accepted',question_id='q29',jurisdiction='vn',"
                            "provision_id='vn-enterprise-1',quote=?,quote_start=?,quote_end=? WHERE id=2",
                            (self.quote, self.start, self.end))
                self.update("UPDATE provision SET instrument_id='vn-enterprise',body_sha256=? WHERE id='vn-enterprise-1'",
                            (common.sha256(self.body),))
                self.update(sql)
                before = self.path.read_bytes()
                self.assertEqual(self.request("POST", "/comparison/q29/accept", form, headers)[0], 409)
                self.assertEqual(self.state(), ("accepted", []))
                self.assertEqual(before, self.path.read_bytes())
        self.update("UPDATE comparison SET finding_ids='[true]'")
        self.assertEqual(self.request("POST", "/comparison/q29/reject", dict(form, reason="依赖有误"), headers)[0], 303)
        self.assertEqual(len(self.state()[1]), 1)
        self.assertEqual(self.state()[1][0][1:3], ("comparison", "q29"))

    def test_api_search_json_is_catalog_wide_and_get_does_not_write(self):
        before = self.path.read_bytes()
        status, headers, body = self.request("GET", "/api/search?" + urlencode({"q": "专利"}))
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["Content-Type"])
        pack = json.loads(body)
        self.assertEqual(pack["scope"], "catalog")
        self.assertTrue(any(row["id"] == "us-patent-42" for row in pack["results"]))
        self.assertEqual(before, self.path.read_bytes())

    def test_search_errors_keep_full_question_with_error_status(self):
        raw = '背景"&' * 110 + "最后的问题？"
        with mock.patch.object(viewer, "run_query", side_effect=RuntimeError("internal failure")):
            status, _, text = self.request("GET", "/search?" + urlencode({"q": raw}))
        self.assertEqual(status, 500)
        self.assertIn(raw, html.unescape(text))
        with mock.patch.object(viewer, "run_query", side_effect=ValueError("范围无效")):
            status, _, text = self.request("GET", "/search?" + urlencode({"q": raw}))
        self.assertEqual(status, 400)
        self.assertIn(raw, html.unescape(text))

    def test_research_and_asset_whitelist_do_not_need_database(self):
        with mock.patch.object(viewer, "DB", Path(self.tmp.name) / "absent.sqlite"):
            self.assertEqual(self.request("GET", "/research")[0], 200)
            for path in ("/research.js", "/research.css"):
                self.assertEqual(self.request("GET", path)[0], 200)
        self.assertEqual(self.request("GET", "/../common.py")[0], 404)


if __name__ == "__main__":
    unittest.main()
