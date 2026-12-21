"""Only the independent landing renderer and its own assets are tested here."""
import html
import shutil
import sqlite3
import subprocess
import sys
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from landing import QUESTION_JURISDICTIONS, landing


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.ids = []
        self.elements = {}
        self.buttons = []
        self.counts = {}
        self.tags = []
        self.assets = []
        self._count_key = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        self.tags.append(tag)
        if "id" in values:
            self.ids.append(values["id"])
            self.elements[values["id"]] = values
        if tag == "a":
            self.links.append(values.get("href", ""))
        if tag == "button":
            self.buttons.append(values)
        if tag == "link":
            self.assets.append(values.get("href", ""))
        if tag == "script":
            self.assets.append(values.get("src", ""))
        self._count_key = values.get("data-count")

    def handle_data(self, data):
        if self._count_key is not None:
            self.counts[self._count_key] = data
            self._count_key = None


class LandingTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        # A deliberately small fixture makes hard-coded production statistics fail.
        self.conn.executescript("""
            CREATE TABLE instrument (id TEXT PRIMARY KEY, jurisdiction TEXT, title TEXT);
            CREATE TABLE provision (id TEXT PRIMARY KEY, instrument_id TEXT, body TEXT);
            CREATE TABLE question (id TEXT PRIMARY KEY, text TEXT);
            INSERT INTO instrument VALUES ('cn-a', 'cn', '中国文件'),
                                          ('cn-b', 'cn', '另一文件'),
                                          ('vn-a', 'vn', '越南文件');
            INSERT INTO provision VALUES ('p1', 'cn-a', '原文'),
                                         ('p2', 'cn-a', '原文'),
                                         ('p3', 'vn-a', '原文'),
                                         ('p4', 'vn-a', '原文');
            INSERT INTO question VALUES ('q5', '股东会与董事会各自决定什么'),
                                        ('q15', '股东会的出席与表决要件'),
                                        ('q17', '董事、高管与公司交易的批准'),
                                        ('q21', '法定代表人的代表权限与行为后果'),
                                        ('q29', '股东对公司债务的有限责任'),
                                        ('q8', '这条题目必须排除');
        """)
        self.conn.commit()

    def parse(self, document):
        parsed = PageParser()
        parsed.feed(document)
        return parsed

    def test_complete_product_page_and_real_entry_links(self):
        document = landing(self.conn)
        parsed = self.parse(document)
        self.assertTrue(document.startswith("<!doctype html>"))
        self.assertTrue(document.endswith("</html>"))
        self.assertIn('<html lang="zh-CN">', document)
        self.assertEqual(parsed.tags.count("h1"), 1)
        self.assertNotIn("table", parsed.tags)
        self.assertNotIn("form", parsed.tags)
        self.assertIn("跨法域商事法律对照", document)
        self.assertIn("让研究有据可查", document)
        self.assertIn("法域经纬", document)
        self.assertIn("法域经纬 · LexAtlas", document)
        self.assertEqual(document.count('<span>法域经纬<small>LexAtlas</small></span>'), 2)
        self.assertEqual(document.count('aria-label="法域经纬 LexAtlas 首页"'), 2)
        self.assertNotIn("商法图谱", document)
        self.assertNotIn("LawGraph", document)
        self.assertIn("/workspace", parsed.links)
        for qid in ("q29", "q5", "q15", "q17", "q21"):
            self.assertIn(f"/q/{qid}?a=cn&b=vn", parsed.links)
        self.assertEqual(parsed.links.count("/q/q29?a=cn&b=vn"), 3)
        self.assertNotIn("暂无对照样例", document)
        self.assertNotIn("Q29", document)
        self.assertEqual(len(parsed.ids), len(set(parsed.ids)))
        for href in parsed.links:
            if not href.startswith(("/", "#")):
                self.assertEqual(href, "https://github.com/uiber3015/LexAtlas")
            self.assertNotEqual(href, "#")
            if href.startswith("#"):
                self.assertIn(href[1:], parsed.ids)
        self.assertIn("/guide/agents", parsed.links)
        self.assertIn('id="usage-notice"', document)
        for section in ("#scenario", "#capabilities", "#workflow", "#coverage"):
            self.assertIn(section, parsed.links)
        self.assertIn('aria-label="工作台使用场景"', document)
        self.assertNotIn("工作流示意", document)
        self.assertIn("不构成法律意见", document)
        self.assertIn("尚未完成全面专业审校", document)
        self.assertEqual(self.parse(document.split('<footer', 1)[0]).tags.count('details'), 4)

    def test_english_homepage_reuses_collection_without_exposing_chinese_question_titles(self):
        chinese = landing(self.conn)
        english = landing(self.conn, english=True)
        zh_header = chinese.split('</header>', 1)[0]
        en_header = english.split('</header>', 1)[0]
        self.assertIn('href="/en" lang="en" hreflang="en">English</a>', zh_header)
        self.assertIn('aria-current="page">中文</span>', zh_header)
        self.assertIn('href="/" lang="zh-CN" hreflang="zh-CN">中文</a>', en_header)
        self.assertIn('aria-current="page">English</span>', en_header)
        self.assertIn('<html lang="en">', english)
        self.assertIn('Source texts stay in their original languages.', english)
        self.assertNotIn('Chinese interface', english)
        parsed = self.parse(english)
        self.assertEqual(parsed.counts, self.parse(chinese).counts)
        self.assertEqual(len(parsed.ids), len(set(parsed.ids)))
        self.assertTrue(all(link[1:] in parsed.ids for link in parsed.links if link.startswith('#')))
        for qid in ('q5', 'q15', 'q17', 'q21', 'q29'):
            self.assertIn(f'/q/{qid}?a=cn&b=vn', parsed.links)
        self.assertNotIn('股东会与董事会各自决定什么', english)
        self.conn.execute('DELETE FROM question')
        self.conn.execute('DELETE FROM provision')
        empty = self.parse(landing(self.conn, english=True))
        self.assertFalse(any(link.startswith(('/q/', '/p/', '/realm/')) for link in empty.links))
        self.assertEqual(empty.counts['questions'], '0')

    def test_homepage_explains_both_entrypoints_without_inventing_service(self):
        document = landing(self.conn)
        hero = document.split('class="lg-hero"', 1)[1].split('class="lg-data-strip"', 1)[0]
        for text in ("面向出海法务与法规研究", "个人研究工作台", "Agent + Skill", "查看样例"):
            self.assertIn(text, hero)
        intro = hero.split('id="scene-preview"', 1)[0]
        for text in ("中国", "越南", "可交接的研究", "lg-paper-line"):
            self.assertNotIn(text, intro)
        for text in ("statute-compare", "catalog / search", "get", "check.py",
                     "Skill 不自带数据库", "不是已托管的在线 API", "云端模型",
                     "skill/statute-compare/SKILL.md", "LAW_GRAPH_DB", "python3 skill/statute-compare/scripts/retrieve.py search"):
            self.assertIn(text, document)
        self.assertNotIn('LAW_GRAPH_DB=data/preview/pilot.sqlite', document)
        self.assertIn('src="/icon.png"', document)
        self.assertNotIn("/root/", document)
        self.assertNotIn("查看中越对照样例", document)
        for path in ("SKILL.md", "scripts/retrieve.py", "scripts/check.py"):
            self.assertTrue((ROOT / "skill" / "statute-compare" / path).is_file())
        css = (ROOT / "app" / "landing.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.lg-highlight\s*\{\s*color: var\(--lg-teal\);")
        self.assertNotIn("linear-gradient", css)

    def test_previews_follow_available_materials_and_footer_has_no_dummy_links(self):
        self.conn.execute("UPDATE provision SET id='cn-company-4' WHERE id='p1'")
        document = landing(self.conn)
        preview = self.parse(document.split('id="scene-preview"', 1)[1].split('</section>', 1)[0])
        self.assertEqual(preview.links, ['/q/q29?a=cn&b=vn', '/p/cn-company-4', '/realm/vn'])
        self.assertEqual([b.get('aria-controls') for b in preview.buttons],
                         ['scene-1', 'scene-2', 'scene-3'])
        self.assertTrue(all(b.get('aria-label', '').startswith('场景 ') for b in preview.buttons))
        self.assertNotIn('lg-playback', document)
        self.assertEqual(document.count('"></button>'), 3)
        self.assertEqual(preview.ids, ['scene-1', 'scene-2', 'scene-3'])
        footer = document.split('class="lg-footer-bottom"', 1)[1].split('</footer>', 1)[0]
        parsed = self.parse(footer)
        self.assertEqual(parsed.links, ['/privacy', 'https://github.com/uiber3015/LexAtlas'])
        self.assertEqual(parsed.buttons, [])
        self.assertEqual(parsed.tags.count('svg'), 2)
        self.assertIn('target="_blank" rel="noopener noreferrer"', footer)
        self.assertRegex(footer, r'<details class="lg-contact">\s*<summary>.*联系方式</summary>'
                                 r'\s*<span>202383015@uibe\.edu\.cn</span>\s*</details>')
        for label in ('隐私政策', 'GitHub'):
            self.assertIn(label, footer)
        self.conn.execute('DELETE FROM provision')
        reduced = self.parse(landing(self.conn))
        self.assertNotIn('/p/cn-company-4', reduced.links)
        self.assertNotIn('/realm/vn', reduced.links)
        self.assertNotIn('scene-2', reduced.ids)

    def test_statistics_are_real_and_exclude_q8(self):
        parsed = self.parse(landing(self.conn))
        self.assertEqual(parsed.counts, {
            "jurisdictions": "2", "instruments": "3", "provisions": "4", "questions": "5",
        })
        self.conn.execute("INSERT INTO instrument VALUES ('us-a', 'us', '美国文件')")
        self.conn.execute("INSERT INTO question VALUES ('q101', '新增问题')")
        updated = self.parse(landing(self.conn))
        self.assertEqual(updated.counts["jurisdictions"], "3")
        self.assertEqual(updated.counts["instruments"], "4")
        self.assertEqual(updated.counts["questions"], "6")
        self.assertEqual(updated.counts["provisions"], "4")

    def test_original_text_scope_is_not_question_comparison_scope(self):
        document = landing(self.conn)
        self.assertEqual(QUESTION_JURISDICTIONS, (
            ("cn", "中国"), ("kr", "韩国"), ("in", "印度"), ("sa", "沙特"),
            ("mm", "缅甸"), ("th", "泰国"), ("vn", "越南"),
        ))
        for _, name in QUESTION_JURISDICTIONS:
            self.assertIn(f"<span>{name}</span></li>", document)
        self.assertIn("法域原文资料", document)
        self.assertIn("法域问题对照", document)
        self.assertIn("七法域问题对照范围不同", document)
        self.assertIn("不代表法规完整覆盖或内容已审定", document)
        self.assertNotIn("这条题目必须排除", document)

    def test_dynamic_question_text_is_escaped_including_quotes(self):
        hostile = '<script>alert("x")</script> & \' quote " onfocus="bad'
        self.conn.execute("UPDATE question SET text=? WHERE id IN ('q29', 'q5', 'q15')", (hostile,))
        document = landing(self.conn)
        self.assertNotIn(hostile, document)
        self.assertIn(html.escape(hostile, quote=True), document)
        self.assertIn("&#x27;", document)
        self.assertIn("&quot;", document)
        self.assertEqual(self.parse(document).tags.count("script"), 1)

    def test_renderer_uses_only_reads_and_keeps_callers_connection(self):
        statements = []
        self.conn.execute("PRAGMA query_only=ON")
        self.conn.row_factory = sqlite3.Row
        factory = self.conn.row_factory
        changes = self.conn.total_changes
        self.conn.set_trace_callback(statements.append)
        landing(self.conn)
        self.conn.set_trace_callback(None)
        self.assertTrue(statements)
        self.assertTrue(all(sql.lstrip().upper().startswith("SELECT") for sql in statements), statements)
        self.assertEqual(self.conn.total_changes, changes)
        self.assertIs(self.conn.row_factory, factory)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM question").fetchone()[0], 6)

    def test_partial_collections_only_link_to_existing_questions(self):
        titles = dict(self.conn.execute("SELECT id, text FROM question WHERE id != 'q8'").fetchall())
        qids = tuple(titles)
        for mask in range(1 << len(qids)):
            available = {qid for index, qid in enumerate(qids) if mask & (1 << index)}
            with self.subTest(available=sorted(available)):
                self.conn.execute("DELETE FROM question WHERE id != 'q8'")
                for qid in available:
                    self.conn.execute("INSERT INTO question VALUES (?, ?)", (qid, titles[qid]))
                document = landing(self.conn)
                parsed = self.parse(document)
                self.assertEqual(sorted(href for href in parsed.links if href.startswith("/q/")), sorted(
                    f"/q/{qid}?a=cn&b=vn"
                    for qid in available
                    for _ in range(3 if qid == "q29" else 2 if qid in ("q5", "q15", "q21") else 1)
                ))
                self.assertEqual(parsed.counts["questions"], str(len(available)))
                self.assertIn("/workspace", parsed.links)
                self.assertNotIn("", parsed.links)
                self.assertNotIn("#", parsed.links)
                self.assertNotIn("Q29", document)
                for qid in titles.keys() - available:
                    self.assertNotIn(titles[qid], document)
                self.assertEqual(document.count("目录暂无该问题，进入工作台查找资料"),
                                 len({"q5", "q15", "q21"} - available))
                if "q29" not in available:
                    self.assertEqual(document.count(
                        '暂无对照样例，先进入研究工作台 <span'
                    ), 3)
                    self.assertIn("从研究问题到原文证据", document)
                    self.assertNotIn("/q/q29", document)
                else:
                    self.assertNotIn("暂无对照样例", document)

    def test_empty_collection_does_not_invent_counts_or_conclusions(self):
        for table in ("instrument", "provision", "question"):
            self.conn.execute(f"DELETE FROM {table}")
        self.conn.execute("PRAGMA query_only=ON")
        document = landing(self.conn)
        parsed = self.parse(document)
        self.assertEqual(set(parsed.counts.values()), {"0"})
        self.assertFalse(any(href.startswith("/q/") for href in parsed.links))
        self.assertIn("/workspace", parsed.links)
        self.assertNotIn("", parsed.links)
        self.assertNotIn("#", parsed.links)
        self.assertEqual(document.count(
            '暂无对照样例，先进入研究工作台 <span'
        ), 3)
        self.assertNotIn("Q29", document)
        self.assertNotIn("股东对公司债务的有限责任", document)
        self.assertEqual(document.count("目录暂无该问题，进入工作台查找资料"), 3)
        self.assertNotIn("/q/q29", document)
        self.assertIn("跨法域商事法律对照", document)

    def test_scenario_narrative_precedes_capabilities_and_explains_handoff(self):
        document = landing(self.conn)
        parsed = self.parse(document)
        self.assertLess(document.index('id="scenario"'), document.index('id="capabilities"'))
        self.assertIn("中国制造企业的越南子公司要采购生产线", document)
        self.assertIn("使用场景示意，不是客户案例或法律结论", document)
        for text in ("中文译文", "原文上下文", "公司类型、章程安排和所问日期",
                     "周五前", "下周签约", "总部的内部审批与当地公司的法定程序",
                     "完整问题", "材料缺口", "未记录的上下文标为未知",
                     "可能没有完整检索上下文", "本机研究预览", "开始整理这项研究"):
            self.assertIn(text, document)
        for qid in ("q5", "q15", "q21"):
            self.assertEqual(parsed.links.count(f"/q/{qid}?a=cn&b=vn"), 2)
        scenario = document.split('id="scenario"', 1)[1].split('id="capabilities"', 1)[0]
        self.assertIn('href="/workspace"', scenario)
        self.assertNotIn("研究工作台", scenario)
        self.assertNotIn("/research.js", parsed.assets)
        for unsupported in ("预约演示", "联系我们", "付费用户", "客户认证", "节省工时"):
            self.assertNotIn(unsupported, document)

    def test_capability_board_uses_aligned_columns_and_compact_diagram(self):
        document = landing(self.conn)
        capabilities = document.split('id="capabilities"', 1)[1].split('id="agents"', 1)[0]
        self.assertIn('<h3>从问题到证据，每一步都能回看。</h3>', capabilities)
        self.assertIn('viewBox="0 40 420 72"', capabilities)
        for text in ("包含", "引用", "不表示制度等价或法律适用", "原文起止位置", "专业人员复核"):
            self.assertIn(text, capabilities)
        css = (ROOT / "app" / "landing.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.lg-capabilities \.lg-section-heading, \.lg-capability-layout\s*\{[^}]*grid-template-columns: 1\.05fr \.95fr;[^}]*gap: 72px")
        self.assertNotRegex(css, r"\.lg-graph-demo\s*\{[^}]*margin-top: auto")
        self.assertRegex(css, r"\.lg-board-head h3\s*\{[^}]*text-wrap: balance")
        self.assertRegex(css, r"\.lg-capabilities \.lg-section-heading, \.lg-capability-layout, \.lg-scenario-grid\s*\{[^}]*grid-template-columns: 1fr")

    def test_responsive_scenario_and_menu_css_contract(self):
        css = (ROOT / "app" / "landing.css").read_text(encoding="utf-8")

        def media(width):
            opening = css.index("{", css.index(f"@media (max-width: {width}px)"))
            depth = 1
            for index in range(opening + 1, len(css)):
                depth += (css[index] == "{") - (css[index] == "}")
                if depth == 0:
                    return css[opening + 1:index]
            self.fail("媒体查询缺少闭合括号")

        self.assertIn("--lg-navy: #173447", css)
        self.assertIn("--lg-paper: #faf9f5", css)
        self.assertIn("--lg-copper: #916044", css)
        for selector in ("lg-section-heading", "lg-scenario-grid", "lg-agent-setup"):
            self.assertRegex(css, rf"\.{selector}\s*\{{[^}}]*grid-template-columns: repeat\(2, minmax\(0, 1fr\)\)")
        self.assertRegex(css, r"\.lg-access-card\s*\{[^}]*grid-template-rows: subgrid")
        self.assertRegex(css, r"\.lg-footer-disclaimer\s*\{[^}]*text-wrap: balance")
        self.assertNotRegex(css, r"\.lg-footer-disclaimer\s*\{[^}]*max-width")
        self.assertRegex(css, r"\.lg-scenario-grid > \*\s*\{[^}]*min-width: 0")
        self.assertRegex(media(980), r"\.lg-scenario-grid\s*\{[^}]*grid-template-columns: 1fr")
        self.assertRegex(media(760), r"\.lg-menu-toggle\s*\{[^}]*min-height: 44px")
        self.assertRegex(media(760), r"\.lg-nav\s*\{[^}]*flex-wrap: wrap")
        self.assertRegex(media(480), r"\.lg-scenario-delivery\s*\{[^}]*padding: 24px 20px")
        self.assertRegex(media(480), r"\.lg-scenario-links \.lg-text-link\s*\{[^}]*min-height: 44px")
        self.assertRegex(media(480), r"\.lg-scene-controls button\s*\{[^}]*height: 44px")
        self.assertRegex(media(340), r"\.lg-footer-links\s*\{[^}]*gap: 16px")
        self.assertRegex(css, r"\.lg-landing \[hidden\]\s*\{[^}]*display: none !important")
        self.assertNotIn("lg-nav-collapsed", css)
        self.assertIn(":focus-visible", css)
        self.assertIn("prefers-reduced-motion", css)

    @unittest.skipUnless(shutil.which("node"), "菜单行为回归需要本机 Node.js")
    def test_menu_keyboard_focus_and_breakpoint_transitions(self):
        source = (ROOT / "app" / "landing.js").read_text(encoding="utf-8")
        # DOM-state simulation only; native button activation and visual layout
        # remain browser checks. No browser or third-party dependencies are used.
        harness = r'''
const check = (value, message) => { if (!value) throw new Error(message); };
function setup(isCompact, omit) {
  let document;
  function element(name) {
    const listeners = {};
    return {
      name, hidden: false, attributes: {}, focusCount: 0,
      addEventListener(type, handler) { (listeners[type] ||= []).push(handler); },
      emit(type, event = {}) { for (const handler of listeners[type] || []) handler(event); },
      setAttribute(key, value) { this.attributes[key] = value; },
      getAttribute(key) { return this.attributes[key] || null; },
      focus() {
        check(!this.hidden && !(this.inNav && nav.hidden), 'focus moved into hidden content');
        document.activeElement = this;
        this.focusCount++;
        document.emit('focusin', { target: this });
      },
      closest(selector) { return selector === 'a' && this.inNav ? this : null; }
    };
  }
  document = element('document');
  const button = element('toggle'), nav = element('nav'), scenario = element('scenario');
  const first = element('scenario-link'), workspace = element('workspace-link');
  const outside = element('main');
  first.inNav = workspace.inNav = true;
  first.attributes.href = '#scenario';
  workspace.attributes.href = '/workspace';
  nav.contains = target => target === nav || target === first || target === workspace;
  nav.querySelector = selector => selector === 'a' ? first : null;
  document.querySelector = () => omit === 'button' ? null : button;
  document.getElementById = id => id === 'landing-nav' ? (omit === 'nav' ? null : nav) : id === 'scenario' ? scenario : null;
  document.activeElement = outside;
  const compact = element('media');
  compact.matches = isCompact;
  const window = { matchMedia(query) { check(query === '(max-width: 760px)', 'CSS/JS breakpoint mismatch'); return compact; } };
  new Function('document', 'window', process.argv[1])(document, window);
  const key = value => {
    const event = { key: value, prevented: false, preventDefault() { this.prevented = true; } };
    document.emit('keydown', event);
    return event;
  };
  const resize = matches => { compact.matches = matches; compact.emit('change'); };
  const expanded = () => button.attributes['aria-expanded'];
  return { button, nav, first, workspace, scenario, outside, document, key, resize, expanded };
}
const mobile = setup(true);
check(!mobile.button.hidden && mobile.nav.hidden && mobile.expanded() === 'false', 'compact initial state');
mobile.button.focus();
mobile.button.emit('click'); // Native Enter/Space activation arrives as click.
check(!mobile.nav.hidden && mobile.expanded() === 'true', 'toggle opens');
mobile.first.focus();
check(!mobile.nav.hidden, 'tabbing within nav must keep it open');
check(!mobile.key('Tab').prevented && !mobile.nav.hidden, 'Tab must not be trapped');
check(!mobile.key('Enter').prevented && !mobile.key(' ').prevented, 'native activation must not be intercepted');
check(mobile.key('Escape').prevented, 'Escape handled only while open');
check(mobile.nav.hidden && mobile.expanded() === 'false' && mobile.document.activeElement === mobile.button, 'Escape restores toggle focus');
check(!mobile.key('Escape').prevented, 'closed Escape is untouched');
mobile.button.emit('click');
mobile.first.focus();
mobile.nav.emit('click', { target: { closest: () => mobile.first } });
check(mobile.nav.hidden && mobile.expanded() === 'false', 'nested anchor activation closes');
check(mobile.document.activeElement === mobile.scenario, 'anchor focus moves to destination');
mobile.button.emit('click');
mobile.workspace.focus();
mobile.nav.emit('click', { target: mobile.workspace });
check(mobile.nav.hidden && mobile.document.activeElement === mobile.button, 'route activation leaves no hidden focus');
mobile.button.emit('click');
mobile.nav.emit('click', { target: { closest: () => null } });
check(!mobile.nav.hidden, 'non-link nav click does not close');
mobile.outside.focus();
check(mobile.nav.hidden && mobile.expanded() === 'false', 'Tab out closes without stealing focus');
check(mobile.document.activeElement === mobile.outside, 'outside focus retained');
mobile.button.emit('click');
mobile.button.emit('click');
check(mobile.nav.hidden && mobile.expanded() === 'false', 'toggle can close');
mobile.button.focus();
mobile.resize(false);
check(mobile.button.hidden && !mobile.nav.hidden && mobile.expanded() === 'false', 'desktop resize state');
check(mobile.document.activeElement === mobile.first, 'hidden toggle focus moves to first link');
check(!mobile.key('Escape').prevented && !mobile.nav.hidden, 'desktop Escape untouched');
mobile.resize(true);
check(!mobile.button.hidden && mobile.nav.hidden && mobile.document.activeElement === mobile.button, 'compact resize restores toggle focus');
mobile.button.emit('click');
mobile.first.focus();
mobile.resize(false);
check(!mobile.nav.hidden && mobile.expanded() === 'false' && mobile.document.activeElement === mobile.first, 'open mobile to desktop keeps link focus');
mobile.outside.focus();
mobile.resize(true);
check(mobile.nav.hidden && mobile.document.activeElement === mobile.outside, 'unrelated resize focus retained');
const desktop = setup(false);
check(desktop.button.hidden && !desktop.nav.hidden && desktop.expanded() === 'false', 'desktop initial state');
desktop.nav.emit('click', { target: desktop.first });
check(!desktop.nav.hidden && desktop.document.activeElement === desktop.outside, 'desktop navigation unchanged');
for (const omit of ['button', 'nav']) setup(true, omit);
'''
        result = subprocess.run([shutil.which("node"), "-e", harness, source],
                                capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "轮播行为回归需要本机 Node.js")
    def test_scene_rotation_and_manual_navigation(self):
        source = (ROOT / 'app' / 'landing.js').read_text(encoding='utf-8')
        harness = r'''
const check = (value, message) => { if (!value) throw new Error(message); };
function element() {
  const events = {};
  return {
    dataset: {}, style: {setProperty() {}}, classList: {add() {}, toggle() {}},
    addEventListener(name, fn) { events[name] = fn; },
    emit(name, event) { events[name](event); },
    setAttribute(name, value) { this[name] = value; },
    removeAttribute(name) { delete this[name]; },
    focus() { document.activeElement = this; },
  };
}
const carousel = element(), stage = element(), controls = element();
const pages = [element(), element(), element()];
stage.children = pages.map(() => ({...element(), querySelector: () => ({})}));
stage.querySelector = () => ({getBoundingClientRect: () => ({width: 500, height: 320})});
controls.querySelectorAll = () => pages;
carousel.querySelector = s => s === '.lg-slides' ? stage : controls;
const document = element(), motion = element();
document.querySelector = () => null;
document.getElementById = id => id === 'scene-preview' ? carousel : null;
const window = {matchMedia: () => motion};
let timer;
const schedule = (fn, ms) => { check(ms === 6000 && !timer, 'one six-second timer'); timer = fn; };
const tick = () => { const fn = timer; timer = null; fn(); };
const verify = index => pages.forEach((button, i) => {
  check((button['aria-current'] === 'true') === (i === index), 'current dot');
  check(stage.children[i].inert === (i !== index), 'only active link is available');
});
new Function('document', 'window', 'ResizeObserver', 'fetch', 'setTimeout', 'clearTimeout', process.argv[1])(
  document, window, class { observe() {} }, () => new Promise(() => {}), schedule, () => {timer = null;});
verify(0); tick(); verify(1); tick(); verify(2); tick(); verify(0);
stage.emit('mouseenter'); check(!timer, 'hover pauses'); stage.emit('mouseleave');
document.hidden = true; document.emit('visibilitychange'); check(!timer, 'hidden pauses');
document.hidden = false; document.emit('visibilitychange'); tick(); verify(1);
pages[2].emit('click'); verify(2); check(!timer, 'manual selection stays put');
carousel.emit('keydown', {key: 'ArrowRight', preventDefault() {}});
verify(0); check(document.activeElement === pages[0], 'arrow focus wraps');
stage.emit('pointerdown', {clientX: 50, clientY: 20});
stage.emit('pointerup', {clientX: 130, clientY: 25}); verify(2);
let blocked = false;
stage.emit('click', {detail: 1, preventDefault() {blocked = true;}});
check(blocked, 'swipe must not open the link');
motion.matches = true; motion.emit('change');
check(!timer, 'reduced motion disables autoplay');
motion.matches = false; motion.emit('change'); tick(); verify(0);
stage.emit('focusin'); check(!timer, 'focus pauses autoplay');
'''
        result = subprocess.run([shutil.which('node'), '-e', harness, source], capture_output=True,
                                text=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_readme_demonstration_and_local_quality_boundaries(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for title in ("## 场景", "## 实际能力", "## 三步演示", "## 研究资料与成果交接",
                      "## 运行", "## 目录"):
            self.assertIn(title, readme)
        for _, name in QUESTION_JURISDICTIONS:
            self.assertIn(name, readme)
        for text in ("不是客户案例或法律结论", "q5", "q15", "Markdown / JSON",
                     "http://127.0.0.1:8092/workspace", "公司类型", "查明日期", "缺口",
                     "未知", "资料夹保存在当前浏览器", "[研究使用边界](LIMITATIONS.md)",
                     "python3 app/viewer.py", "docs/使用说明.md"):
            self.assertIn(text, readme)
        self.assertRegex(readme, r"(?m)^1\. ")
        self.assertRegex(readme, r"(?m)^2\. ")
        self.assertRegex(readme, r"(?m)^3\. ")

    def test_local_asset_and_accessible_navigation_contract(self):
        parsed = self.parse(landing(self.conn))
        for asset in ("/landing.css", "/landing.js", "/icon.png"):
            self.assertIn(asset, parsed.assets)
            self.assertTrue((ROOT / "app" / asset.lstrip("/")).is_file())
        menu_buttons = [b for b in parsed.buttons if b.get("aria-controls") == "landing-nav"]
        self.assertEqual(len(menu_buttons), 1)
        button = menu_buttons[0]
        self.assertEqual(button["type"], "button")
        self.assertEqual(button["aria-expanded"], "false")
        self.assertIn(button["aria-controls"], parsed.ids)
        # No-JS fallback leaves links visible; only the enhanced toggle is hidden.
        self.assertIn("hidden", button)
        self.assertNotIn("hidden", parsed.elements["landing-nav"])
        for anchor in ("scenario", "capabilities", "workflow", "coverage", "agents", "agent-setup"):
            self.assertEqual(parsed.elements[anchor]["tabindex"], "-1")
            self.assertIn(parsed.elements[anchor]["aria-labelledby"], parsed.ids)
        css = (ROOT / "app" / "landing.css").read_text(encoding="utf-8")
        js = (ROOT / "app" / "landing.js").read_text(encoding="utf-8")
        self.assertIn(":focus-visible", css)
        self.assertIn("prefers-reduced-motion", css)
        self.assertIn("max-width: 480px", css)
        self.assertIn('event.key !== "Escape"', js)
        self.assertIn('button.setAttribute("aria-expanded"', js)


@unittest.skipUnless((ROOT / "data" / "pilot.sqlite").is_file(), "需要本机只读资料库")
class LandingRealDataTest(unittest.TestCase):
    def test_production_counts_match_read_only_database(self):
        uri = (ROOT / "data" / "pilot.sqlite").resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA query_only=ON")
        parsed = PageParser()
        parsed.feed(landing(conn))
        available = {row[0] for row in conn.execute("SELECT id FROM question").fetchall()}
        expected_links = {
            f"/q/{qid}?a=cn&b=vn"
            for qid in ("q29", "q5", "q15", "q17", "q21") if qid in available
        }
        self.assertEqual({href for href in parsed.links if href.startswith("/q/")}, expected_links)
        for qid, count in (("q29", 3), ("q5", 2), ("q15", 2), ("q17", 1), ("q21", 2)):
            self.assertEqual(parsed.links.count(f"/q/{qid}?a=cn&b=vn"),
                             count if qid in available else 0)
        self.assertIn("/workspace", parsed.links)
        for key, sql in (
            ("jurisdictions", "SELECT count(DISTINCT jurisdiction) FROM instrument"),
            ("instruments", "SELECT count(*) FROM instrument"),
            ("provisions", "SELECT count(*) FROM provision"),
            ("questions", "SELECT count(*) FROM question WHERE id != 'q8'"),
        ):
            expected = conn.execute(sql).fetchone()[0]
            self.assertEqual(parsed.counts[key], format(expected, ","))


if __name__ == "__main__":
    unittest.main()
