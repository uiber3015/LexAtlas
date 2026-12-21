"""对照表和单条邻居。读者页只显示 accepted。审核页显示 draft。端口 8092。"""
from __future__ import annotations

import hashlib
import hmac
import html
import importlib.util
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextvars import ContextVar
from http.cookies import SimpleCookie
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from common import APP, DB, ROOT, case_material_info, citation_quarantined, connect, display_text, text_segments
from landing import landing, privacy_page
from refined_data import has_table, load_summary, load_relations, load_case_quality, legacy_stale

PORT = 8092
BRAND = "法域经纬"
UI_REQUEST = ContextVar("ui_request", default="")
UI_PAGE = re.compile(r"/(?:workspace|library|map|cases|research|privacy|guide/agents|search|audit|graph|read(?:/(?:graph|search|(?:q|p|law)/[^/]+))?|(?:realm|q|p|law|c)/[^/]+)\Z")


def ui(chinese: str, english: str) -> str:
    return english if UI_REQUEST.get() else chinese


def language_switch() -> str:
    return ui('<a class="locale-switch" href="?ui-language" hreflang="en" lang="en">English</a>',
              '<a class="locale-switch" href="?ui-language" hreflang="zh-CN" lang="zh-CN">中文</a>')


class PageLinks(HTMLParser):
    def __init__(self, markup: str, target: str, english: bool):
        super().__init__(convert_charrefs=False)
        self.target, self.english = target, english
        self.lines = [0, *(match.end() for match in re.finditer('\n', markup))]
        self.changes = []
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag not in ('a', 'form'):
            return
        raw = self.get_starttag_text()
        classes = next((value for field, value in attrs if field == 'class'), '') or ''
        if 'lg-language' in classes.split():
            return
        if 'locale-switch' in classes.split():
            revised = raw.replace('?ui-language', self.target)
        elif self.english:
            def prefix(match):
                field, quoted, single = match.groups()
                value = quoted if quoted is not None else single
                if field not in ('href', 'action') or value is None:
                    return match[0]
                path = re.split(r'[?#]', value, maxsplit=1)[0]
                if path != '/' and not UI_PAGE.fullmatch(path):
                    return match[0]
                offset = match.start(2 if quoted is not None else 3) - match.start()
                return match[0][:offset] + '/en' + match[0][offset + (path == '/'):]
            revised = re.sub(r'''\s+([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|[^\s>]+))?''', prefix, raw)
        else:
            return
        original = self.get_starttag_text()
        row, col = self.getpos()
        start = self.lines[row - 1] + col
        if revised != original:
            self.changes.append((start, start + len(original), revised))


def page_links(payload: bytes, request: str, english: bool) -> bytes:
    markup = payload.decode('utf-8')
    path, sep, query = request.partition('?')
    if english:
        target = path[3:] or '/'
    else:
        target = '/en' + (path if UI_PAGE.fullmatch(path) else '')
    links = PageLinks(markup, html.escape(target + sep + query, quote=True), english)
    parts, cursor = [], 0
    for start, end, value in links.changes:
        parts.extend((markup[cursor:start], value))
        cursor = end
    parts.append(markup[cursor:])
    return ''.join(parts).encode('utf-8')
CASE_DB = Path(os.environ.get("LAW_GRAPH_CASES", DB.with_name("cases.sqlite")))
CASE_NAME = {"cn": "中国"}
CASE_CATS = (
    ("guiding", "指导性案例"),
    ("commercial", "公司与商法"),
    ("securities", "证券"),
    ("trade", "贸易"),
    ("banking", "银行"),
    ("tariff", "关税"),
    ("bankruptcy", "破产"),
    ("fdi", "外商投资"),
)
FEATURED_CASES = (
    "cn-guiding-15",
    "cn-guiding-8",
    "cn-guiding-10",
    "cn-guiding-67",
    "cn-guiding-96",
    "cn-guiding-149",
    "cn-guiding-163",
    "cn-guiding-165",
)
QUESTION_TITLE = {
    "q1": "谁可以设立公司，允许哪些类型",
    "q2": "公司登记机关与成立时点",
    "q3": "到期未缴出资对债权人的责任",
    "q4": "外方股东的准入与持股上限",
    "q5": "股东会与董事会各自决定什么",
    "q6": "分红前先补亏和提取公积金",
    "q7": "清算时资不抵债必须申请破产",
    "q8": "法律的施行日期",
    "q9": "公司名称与外文名称",
    "q10": "公司住所",
    "q11": "出资财产的范围与权属转移",
    "q12": "非货币出资的作价与高估责任",
    "q13": "股权转让的同意与优先购买权",
    "q14": "股东对章程、名册和财务账簿的查阅权",
    "q15": "股东会的出席与表决要件",
    "q16": "董事、高管致损时的股东诉权",
    "q17": "董事、高管与公司交易的批准",
    "q18": "减资决议与债权人的异议权",
    "q19": "公司合并、分立后的债务承担",
    "q20": "解散后的清算人与清偿顺序",
    "q21": "法定代表人的代表权限与行为后果",
    "q22": "一人公司财产混同时的连带责任",
    "q23": "国家出资公司管理者的任免",
    "q24": "发行股份或公司债券的决议机关",
    "q25": "母公司对子公司债务的责任",
    "q26": "征收外国投资的法定条件",
    "q27": "外国投资者利润的汇出",
    "q28": "外国投资者投诉的受理机关",
    "q29": "股东对公司债务的有限责任",
    "q30": "滥用法人独立地位的连带责任",
    "q31": "董事的忠实义务与勤勉义务",
    "q32": "董事、高管的竞业限制",
    "q33": "公司对外担保的决议机关",
    "q34": "修改公司章程的决议程序",
    "q35": "异议股东的股权回购请求权",
    "q36": "增资时股东的优先认缴权",
    "q37": "财务会计报告的编制与审计",
    "q38": "公司独立于股东的法人资格",
    "q39": "公司章程的必备记载事项",
    "q40": "资助他人购买本公司股份",
    "q41": "类别股与优先股",
    "q42": "董事的任期",
    "q43": "监事会或审计委员会的设置",
    "q44": "公司决议的撤销与无效",
    "q45": "少数股东召集股东会的权利",
    "q46": "股东委托代理人表决",
    "q47": "公司收购本公司股份的限制",
    "q48": "股东名册的记载与效力",
    "q49": "分公司的民事责任",
    "q50": "股东资格的继承",
    "q51": "公司组织形式的变更",
    "q52": "破产或重整的申请与受理机关",
    "q53": "不能清偿时才能进入破产",
    "q54": "破产财产的接管人",
    "q55": "债权申报期限与逾期后果",
    "q56": "破产前个别清偿的撤销",
    "q57": "重整计划的制定与批准",
    "q58": "破产清偿中职工和税款的顺位",
    "q59": "未履行完毕合同的继续履行或解除",
    "q60": "发明专利权的保护期限",
    "q61": "新颖性、创造性与实用性",
    "q62": "未经许可制造或销售专利产品",
    "q63": "不经许可实施专利的情形",
    "q64": "注册商标的有效期与续展",
    "q65": "相同近似商标是否侵权",
    "q66": "在先权利与驰名商标",
    "q67": "计算机软件是否受著作权保护",
    "q68": "著作财产权的保护期",
    "q69": "职务作品的著作权归谁",
    "q70": "劳动合同的形式",
    "q71": "工作时间的上限",
    "q72": "延长工作时间的工资",
    "q73": "过错解除劳动合同",
    "q74": "裁减人员的程序",
    "q75": "解除或终止劳动合同的经济补偿",
    "q76": "工资不得低于最低工资",
    "q77": "劳动争议的处理机构",
    "q78": "固定价格、分割市场的协议",
    "q79": "市场支配地位的禁止行为",
    "q80": "市场支配地位的认定",
    "q81": "经营者集中的申报",
    "q82": "垄断行为的调查与处罚",
    "q83": "仿冒知名商品的名称或包装",
    "q84": "企业所得税的纳税人",
    "q85": "应纳税所得额的计算",
    "q86": "小型微利企业的所得税优惠",
    "q87": "增值税进项与销项的抵扣",
    "q88": "增值税税率",
    "q89": "出口货物的增值税零税率或退税",
    "q90": "同意之外还能依据什么处理个人信息",
    "q91": "敏感个人信息的单独同意",
    "q92": "个人信息处理的告知",
    "q93": "查阅、更正与删除个人信息",
    "q94": "向境外提供个人信息",
    "q95": "个人信息泄露的通知",
    "q96": "仲裁协议的内容",
    "q97": "仲裁庭的组成",
    "q98": "仲裁进行中向法院申请财产保全",
    "q99": "撤销仲裁裁决",
    "q100": "不予执行仲裁裁决",
    "q101": "仲裁裁决的强制执行",
}
# 施行日期是文本自身的时间效力，不是可对照的商事制度，不进入矩阵。
HIDDEN_QUESTIONS = frozenset({"q8"})


def qtitle(question) -> str:
    return QUESTION_TITLE.get(question["id"], question["text"])


def question_number(question_id: str) -> str:
    suffix = question_id[1:]
    return suffix.zfill(2) if suffix.isdecimal() else ""


def gloss_face(text: str) -> str:
    text = (text or "").strip()
    for prefix in ("这是释义：", "这是释义:", "释义：", "释义:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    return text.replace("这是释义。", "").replace("这是释义", "").strip()
LABEL = {"equivalent": "功能相当", "different_result": "规范效果不同", "incomparable": "不具备可比性"}
STATUS = {"draft": "待审核", "accepted": "已审定", "rejected": "已排除"}
GAP = {
    "not_in_candidates": "现行文本中未检索到候选条文。该结果不表示该法域不存在相关规定。",
    "no_verified_quote": "未能核验与原文逐字一致的摘录。该结果不表示该法域不存在相关规定。",
}
CELL_TEXT = {
    "有摘录": ("查看摘录", ""),
    "文本未入库": ("文本未入库", "回答这一问的法律文本还没有收录；不代表该法域没有规定"),
    "已入库未筛到": ("未命中", "已入库的法律文本中未筛到候选条文；不代表该法域没有规定"),
    "筛到但摘录未通过核对": ("未通过核对", "筛到候选条文，但没有摘录通过原文逐字核对；不代表该法域没有规定"),
    "不适用": ("—", "本题已收窄到其他法域"),
    "已停用": ("—", "本题已停用"),
}
CELL_TEXT_EN = {
    '有摘录': ('View excerpts', ''),
    '文本未入库': ('Source not in collection', 'The source text is not in this collection. This does not indicate whether a law exists.'),
    '已入库未筛到': ('No match', 'No candidate provision was found. This does not establish that there is no relevant rule.'),
    '筛到但摘录未通过核对': ('Source check failed', 'Candidate provisions were found, but no excerpt matched the original text exactly.'),
    '不适用': ('—', 'This question was limited to other jurisdictions.'),
    '已停用': ('—', 'This question is no longer active.'),
}
LABEL_EN = {'equivalent': 'Similar function', 'different_result': 'Different legal effect', 'incomparable': 'Not directly comparable'}


def comparison_label(kind: str, fallback: str) -> str:
    return (LABEL_EN if UI_REQUEST.get() else LABEL).get(kind, fallback)


def cell_label(state: str) -> tuple[str, str]:
    if UI_REQUEST.get():
        return CELL_TEXT_EN.get(state, ('Materials pending', ''))
    return CELL_TEXT.get(state, ('待补材料', ''))


EDGE_DIMS = (
    ("common", "法理共性", "共性", "#1f4d3a"),
    ("difference", "制度差异", "差异", "#9a3b24"),
    ("boundary", "适用边界", "边界", "#1e3a5f"),
)
DIM_KEYS = {key for key, _, _, _ in EDGE_DIMS} | {"rank"}


MAX_BODY = 16 * 1024
SESSION_TTL = 8 * 60 * 60
SESSIONS: dict[str, dict] = {}
SESSION_LOCK = threading.Lock()
REVIEW_CONTEXT = ContextVar("review_context", default=None)


def review_enabled() -> bool:
    return bool(os.environ.get("LAW_GRAPH_REVIEW_TOKEN"))


def safe_return(value: str, fallback: str = "/") -> str:
    """Only a known, relative, same-site route may become a return target."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or any(ch.isspace() for ch in value):
        return fallback
    decoded = unquote(value)
    if "\\" in decoded or any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
        return fallback
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc or parsed.params or ";" in parsed.path:
        return fallback
    if not re.fullmatch(r"/(?:|workspace|library|search|research|map|graph|read(?:/graph|/search)?|review(?:/graph|/login)?|cases|(?:read/|review/)?q/[\w-]+|(?:read/|review/)?(?:p|law|realm)/[\w-]+|c/[\w-]+)", unquote(parsed.path)):
        return fallback
    return value


def route_id(value: object) -> str:
    return quote(str(value), safe="")


def context_params(query: dict | None = None) -> dict:
    got = query or {}
    params = {key: got[key][0] for key in ("a", "b", "q", "question_id", "jurisdiction", "company_type", "date", "raw_q", "byte_budget") if got.get(key)}
    if got.get("return"):
        target = safe_return(got["return"][0], "")
        if target:
            params["return"] = target
    return params


def provision_href(provision_id: str, mode: str = "show", query: dict | None = None,
                   start: int | None = None, end: int | None = None, back: str = "") -> str:
    params = context_params(query)
    if start is not None and end is not None:
        params.update(start=start, end=end)
    if back:
        params["return"] = safe_return(back)
    base = ({"read": "/read/p/", "review": "/review/p/"}.get(mode, "/p/")) + route_id(provision_id)
    return base + ("?" + urlencode(params) if params else "")


def source_notice(row, mode: str = "show") -> str:
    if mode != "review":
        return ""
    data = dict(row)
    return (f'<p class="source-note">法域：{esc(SHELF_NAME.get(data.get("jurisdiction"), data.get("jurisdiction", "未知")))} · '
            f'{ui("资料版本：", "Recorded version: ")}{esc(data.get("in_force_label") or "未知，须回源核实")}。'
            f'{esc(data.get("limitation") or "未核实官方版本、修废及所问日期的适用性。")}</p>')


def evidence_button(row, *, finding: bool = False, start: int | None = None,
                    end: int | None = None, question_id: str = "") -> str:
    """Payload comes only from a database row and Python Unicode coordinates."""
    data = dict(row)
    body = data.get("body") or ""
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if digest != data.get("body_sha256"):
        return f'<p class="empty">{ui("正文哈希不一致，不能加入证据。", "The body hash does not match. This evidence cannot be saved.")}</p>'
    if finding:
        start, end = data.get("quote_start"), data.get("quote_end")
    else:
        start, end = (0, len(body)) if start is None or end is None else (start, end)
    if type(start) is not int or type(end) is not int or not (0 <= start < end <= len(body)):
        return '<p class="empty">引文坐标无法核验，不能加入证据。</p>'
    raw_quote = body[start:end]
    if finding and raw_quote != data.get("quote"):
        return f'<p class="empty">{ui("引文与原文不一致，不能加入证据。", "The quote does not match the source. This evidence cannot be saved.")}</p>'
    pid = data.get("provision_id") if finding else data.get("id")
    status = data.get("status", "source") if finding else "source"
    payload = {
        "id": f'finding:{data["id"]}' if finding else f"provision:{pid}:{start}:{end}",
        "question_id": data.get("question_id", question_id) or None, "provision_id": pid,
        "jurisdiction": data.get("jurisdiction", ""),
        "title": f'{data.get("law_title", data.get("instrument", ""))} · {data.get("number_label", "")}',
        "quote": raw_quote, "start": start, "end": end, "status": status,
        "status_label": STATUS.get(status, "原文片段（未审校）"),
        "source_url": provision_href(pid, start=start, end=end),
        "in_force_label": data.get("in_force_label", ""), "limitation": data.get("limitation", ""),
        "body_sha256": digest,
    }
    return f'<button type="button" class="research-add" data-evidence="{esc(json.dumps(payload, ensure_ascii=False))}">{ui("收藏资料", "Save evidence")}</button>'


class HTTPProblem(Exception):
    def __init__(self, status: int, body: str, *, search_text: str = "", mode: str = "show"):
        self.status, self.body, self.search_text, self.mode = status, body, search_text, mode
        super().__init__(body)


def missing(label: str):
    title = ui(f'未找到{esc(label)}', f'{esc(label)} not found')
    raise HTTPProblem(404, f'<h1>{title}</h1><p>{ui("请检查链接或返回目录。", "Check the link or return to the catalog.")}</p>')


def research_context(query: dict | None = None, *, question: str | None = None,
                     result: dict | None = None) -> dict | None:
    """Unreviewed task snapshot, separate from verified database evidence fields."""
    got = query or {}
    if question is None and not any(got.get(key) for key in ("q", "company_type", "date", "a", "b", "jurisdiction")):
        return None
    first = lambda key: got[key][0] if got.get(key) else None
    context = {
        "snapshot_kind": "search_results" if result is not None else "incomplete",
        "original_question": question if question is not None else first("q"),
        "company_type": first("company_type"), "research_date": first("date"),
        "explicit_scope": {key: first(key) for key in ("a", "b", "jurisdiction") if got.get(key)},
        "scope": None, "outcome": None, "message": None, "gaps": None,
        "material_coverage": None, "scope_coverage": None, "overviews": None,
    }
    if result is not None:
        context.update({key: result.get(key) for key in
                        ("scope", "message", "gaps", "material_coverage", "scope_coverage", "overviews")})
        context["outcome"] = result.get("outcome", result.get("status"))
    return context


def research_context_container(body: str, context: dict | None) -> str:
    if context is None:
        return body
    return (f'<div data-research-context="{esc(json.dumps(context, ensure_ascii=False))}">'
            f'{body}</div>')


def research_page() -> bytes:
    intro = ui('收藏用得上的条文，随时回看出处或导出。仅保存在此浏览器，不上传；清理浏览器数据可能丢失收藏。',
               'Save provisions to revisit their sources or export them. They stay in this browser and are not uploaded. Export them before clearing browser data.')
    fallback = ui('资料夹需要 JavaScript 才能读取浏览器收藏。你仍可<a href="/workspace">查看问题对照</a>或<a href="/library">浏览法规原文</a>。',
                  'JavaScript is required to read saved evidence. You can still <a href="/workspace">browse comparisons</a> or <a href="/library">browse the source library</a>.')
    return page(ui('资料夹', 'Saved materials'), f'<p class="kicker">{ui("SAVED MATERIALS / 本地收藏", "RESEARCH EVIDENCE")}</p>'
                f'<h1>{ui("资料夹", "Saved materials")}</h1><p class="lede">{intro}</p>'
                f'<section id="research-workspace" aria-label="{ui("收藏的条文", "Saved provisions")}"></section>'
                f'<noscript><p>{fallback}</p></noscript>', current='research')


@lru_cache(maxsize=1)
def query_module():
    path = ROOT / "skill" / "statute-compare" / "scripts" / "query.py"
    spec = importlib.util.spec_from_file_location("law_graph_query", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_query(*args, **kwargs):
    return query_module().run_query(*args, **kwargs)


def search_provisions(*args, **kwargs):
    from search_index import search_provisions as search
    # Direct source SQL avoids hashing the entire corpus for each sidecar lookup.
    return search(*args, use_index=False, **kwargs)


def db(*, writable: bool = False):
    conn = connect(writable=writable)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def esc(text: object) -> str:
    return html.escape("" if text is None else str(text), quote=True)


def plain(text: object) -> str:
    return ("" if text is None else str(text)).replace("\ufffd", "")


def cases_conn():
    if not CASE_DB.is_file():
        return None
    conn = sqlite3.connect(CASE_DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def case_place(code: str) -> str:
    return place_label(code, SHELF_NAME.get(code, CASE_NAME.get(code, code)))


def case_rail() -> str:
    conn = cases_conn()
    if conn is None:
        return ""
    try:
        marks = ",".join("?" for _ in FEATURED_CASES)
        found = {
            row["id"]: row
            for row in conn.execute(
                f"SELECT id, case_number, title FROM cases WHERE id IN ({marks})",
                FEATURED_CASES,
            )
        }
    finally:
        conn.close()
    items = []
    for case_id in FEATURED_CASES:
        row = found.get(case_id)
        if row is None:
            continue
        items.append(
            f'<a class="item" href="/c/{esc(row["id"])}">'
            f'<span class="meta">中国 · {esc(row["case_number"])}</span>'
            f"<b>{esc(row['title'])}</b></a>"
        )
    return (
        '<aside class="case-rail">'
        "<h2>案例</h2>"
        + "".join(items)
        + f'<p class="foot"><a href="/cases">{ui("案例目录", "Case collection")}</a></p></aside>'
    )


def cases_page(query: dict) -> bytes:
    conn = cases_conn()
    if conn is None:
        title = ui('案例检索', 'Case search')
        message = ui('当前未加载案例库。完整安装包含案例库；中越样本不包含。', 'No case database is loaded. The full installation includes cases; the China and Vietnam sample does not.')
        return page(title, f'<h1>{title}</h1><p>{message}</p>', current='cases', mode='show')
    allowed = {key for key, _ in CASE_CATS}
    labels = dict(CASE_CATS)
    cat = (query.get("cat") or ["guiding"])[0]
    if cat not in allowed:
        cat = "guiding"
    side = (query.get("side") or ["cn"])[0]
    keywords = (query.get("q") or [""])[0].strip()
    raw_page = (query.get("page") or ["1"])[0]
    page_no = int(raw_page) if raw_page.isdigit() and int(raw_page) > 0 else 1
    try:
        by_side = conn.execute(
            """SELECT jurisdiction, category, count(*) AS n FROM cases
               GROUP BY jurisdiction, category"""
        ).fetchall()
        present_codes = {row["jurisdiction"] for row in by_side}
        if side not in present_codes:
            side = next((code for code in SHELF_ORDER if code in present_codes), "cn")
        available = [row["category"] for row in by_side if row["jurisdiction"] == side and row["category"] in allowed]
        if cat not in available:
            cat = next((key for key, _ in CASE_CATS if key in available), cat)
        where = "jurisdiction = ? AND category = ?"
        params = [side, cat]
        if keywords:
            where += " AND (instr(title, ?) > 0 OR instr(case_number, ?) > 0 OR instr(focus, ?) > 0)"
            params.extend([keywords] * 3)
        total = int(conn.execute(f"SELECT count(*) FROM cases WHERE {where}", params).fetchone()[0])
        pages = max(1, (total + 29) // 30) if total else 1
        page_no = min(page_no, pages)
        rows = conn.execute(
            f"""SELECT * FROM cases WHERE {where}
               ORDER BY decided DESC, id
               LIMIT 30 OFFSET ?""",
            [*params, (page_no - 1) * 30],
        ).fetchall() if total else []
    finally:
        conn.close()
    present = []
    for code in SHELF_ORDER:
        if any(row["jurisdiction"] == code for row in by_side):
            present.append(code)
    for row in by_side:
        if row["jurisdiction"] not in present:
            present.append(row["jurisdiction"])
    if side not in present:
        side = present[0] if present else "cn"
    counts = {
        code: {row["category"]: int(row["n"]) for row in by_side if row["jurisdiction"] == code}
        for code in present
    }

    def tabs_for(code: str) -> str:
        links = []
        for key, label in CASE_CATS:
            n = counts[code].get(key, 0)
            if not n:
                continue
            cls = " on" if code == side and key == cat else ""
            href = "/cases?" + urlencode({"side": code, "cat": key, "q": keywords})
            links.append(f'<a class="pill{cls}" href="{esc(href)}">{label} {n}</a>')
        return f'<div class="pills case-tabs">{"".join(links)}</div>'

    base = "/cases?" + urlencode({"side": side, "cat": cat, "q": keywords})
    detail_query = urlencode({"return": f"{base}&page={page_no}"})
    items = []
    for row in rows:
        material = case_material_info(row)
        items.append(
            "<tr><td>"
            f'<a href="/c/{route_id(row["id"])}?{detail_query}">'
            f'<span class="meta">{esc(case_place(row["jurisdiction"]))} · {esc(plain(row["case_number"]))}'
            f' · 库内日期：{esc(row["decided"] or "未载明")}</span>'
            f"<b>{esc(plain(row['title']))}</b></a>"
            f'<p class="count">{esc(material["material_label"])}</p></td></tr>'
        )
    prev_link = f'<a href="{esc(base + "&page=" + str(page_no - 1))}">{ui("上一页", "Previous page")}</a>' if page_no > 1 else "<span></span>"
    next_link = f'<a href="{esc(base + "&page=" + str(page_no + 1))}">{ui("下一页", "Next page")}</a>' if page_no < pages else "<span></span>"
    if total:
        listing = (
            f'<table class="case-list">{"".join(items)}</table>'
            f'<p class="pager">{prev_link}<span>第 {page_no} / {pages}{ui(" 页", " ")} · {total} 件</span>{next_link}</p>'
        )
    else:
        listing = f'<p class="empty">当前筛选未找到案例材料，可{ui("清空关键词", "Clear keywords")}或切换分类；不代表不存在{ui("相关案例", "Related cases")}。</p>'
    side_options = ''.join(f'<option value="{esc(code)}"{" selected" if code == side else ""}>{esc(case_place(code))} · {sum(counts[code].values())} 件</option>' for code in present)
    cat_options = ''.join(f'<option value="{key}"{" selected" if key == cat else ""}>{esc(label)}</option>' for key, label in CASE_CATS)
    search_form = (f'<form class="case-filter" action="/cases" method="get" role="search" aria-label="{ui("案例材料检索", "Search case materials")}">'
                   f'<label>{ui("法域", "Jurisdiction")}<select name="side">{side_options}</select></label>'
                   f'<label>{ui("分类", "Category")}<select name="cat">{cat_options}</select></label>'
                   f'<label class="case-query" for="case-keywords">{ui("案号、标题或焦点关键词", "Case number, title, or issue keyword")}'
                   f'<input id="case-keywords" name="q" value="{esc(keywords)}" placeholder="{ui("例如：股东、合同、破产", "Use source keywords, e.g. 股东, 合同, 破产")}"></label>'
                   f'<button type="submit">{ui("查找案例", "Find cases")}</button></form>')
    body = (f'<p class="kicker">{ui("CASE MATERIALS / 案例资料", "CASE MATERIALS")}</p><h1>{ui("案例检索", "Case search")}</h1>'
            f'<p class="lede">{ui("在条文之外，查阅相关案件与争点材料。这里是案例线索，不是自动生成的裁判结论。", "Browse related cases and issues. Results are research leads, not generated findings about court decisions.")}</p>'
            + search_form + f'<section class="case-block"><div class="case-results-heading"><h2>{esc(case_place(side))} · {esc(labels.get(cat, cat))}</h2>'
            f'<span class="count">{total}{ui(" 件材料", " materials")}</span><a href="{esc("/cases?" + urlencode({"side": side, "cat": cat}))}">{ui("清空关键词", "Clear keywords")}</a></div>'
            + tabs_for(side) + listing + '</section>'
            f'<p class="foot">{ui("关键词仅匹配案号、标题与焦点；材料类型、完整性及条文关联须分别核对。不构成法律意见。", "Keywords match case numbers, titles, and issues. Check material type, completeness, and provision links separately. Not legal advice.")}</p>')
    return page("案例", body, current="cases", mode="show", back=("/workspace", f"{ui('返回工作台', 'Back to workspace')}"))


def case_page(case_id: str, query: dict | None = None) -> bytes:
    conn = cases_conn()
    if conn is None:
        return missing("该案例")
    try:
        row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        quality = load_case_quality(conn, row) if row is not None else None
        relations = []
        if row is not None and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='case_provision'").fetchone():
            relations = conn.execute(
                """SELECT instrument_id, provision_id, law_name, article_label, status, note
                   FROM case_provision WHERE case_id = ? ORDER BY status, law_name, article_label""",
                (case_id,)).fetchall()
    finally:
        conn.close()
    if row is None:
        return missing("该案例")
    material = case_material_info(row)
    citations = row["citations"] or ""
    for url in material["source_urls"]:
        citations = citations.replace(url, "")
    blocks = [
        ("争议焦点（库内整理）", row["focus"]),
        (f"{ui('裁判', 'Decision')}要点（库内整理）", row["summary"] if row["origin"] == "guiding" else ""),
        ("案件摘要（库内整理）", row["summary"] if row["origin"] != "guiding" else ""),
        (f"基本{ui('事实', 'Facts')}（库内整理）", row["facts"]),
        (f"{ui('裁判', 'Decision')}理由（库内整理）", row["reasoning"]),
        ("库内引用（待核对）", citations),
    ]
    parts = []
    if material["source_urls"]:
        parts.append('<h2>来源线索</h2><p class="count">链接来自库内记录，身份与完整性未核验。</p><ul>'
                     + "".join(f'<li><a class="case-source-link" href="{esc(url)}" target="_blank" rel="noopener noreferrer">{esc(url)}</a></li>'
                               for url in material["source_urls"]) + '</ul>')
    else:
        parts.append('<p class="source-note">库内未记录可访问的来源链接，需要另行回源。</p>')
    if material["citation_conflict"]:
        parts.append('<p class="empty" role="status">引用待复核：库内引用记第四十三条第一款，材料正文出现第四十三条第四款。暂不将此引用作为已确认关系。</p>')
    if relations:
        resolved = [item for item in relations if item["status"] == "resolved" and item["provision_id"]]
        unresolved = [item for item in relations if item["status"] != "resolved" or not item["provision_id"]]
        parts.append('<h2>来源明示的法条关系</h2>'
                     '<p class="count">只来自案例来源的 relatedLaws 字段，不根据案情或模型推断；'
                     '匹配到唯一入库条文才记为已解析。</p>')
        if resolved:
            items = "".join(
                f'<li><a href="/p/{esc(route_id(item["provision_id"]))}">'
                f'{esc(item["law_name"])} {esc(item["article_label"])}</a></li>'
                for item in resolved)
            parts.append(f'<ul>{items}</ul>')
        if unresolved:
            items = "".join(
                f'<li>{esc(item["law_name"])} {esc(item["article_label"] or "未写条号")}'
                f'（{esc(item["note"] or "未解析")}）</li>'
                for item in unresolved)
            parts.append('<h3>未解析的来源记录</h3><ul>' + items + '</ul>')
    if quality:
        labels = {"facts": f"{ui('事实', 'Facts')}", "issue": f"{ui('争点', 'Issues')}", "reasoning": "理由", "holding": f"{ui('裁判', 'Decision')}结果"}
        excerpts = ''.join(f'<article><h3>{esc(labels[item["kind"]])}</h3><div class="quote">{esc(item["quote"])}</div>'
                           f'<p class="count">库内 {esc(item["field"])} · Unicode 码点 [{item["start"]}, {item["end"]})</p></article>'
                           for item in quality["passages"])
        if excerpts:
            parts.append(f'<details class="case-source-details"><summary>按{ui("事实", "Facts")}、{ui("争点", "Issues")}与{ui("裁判", "Decision")}整理原文片段</summary>'
                         f'<p class="count">模型抽取并回核原文，未作专业审定；不补齐缺失{ui("裁判", "Decision")}。</p>' + excerpts + '</details>')
    for label, value in blocks:
        text = display_text(value)
        if text:
            parts.append(f'<h2>{label}</h2><div class="quote">{esc(text)}</div>')
    if row["full_text"]:
        parts.append(f'<h2>{esc(material["material_label"])}</h2>'
                     f'<p class="count">下方保留库内文本，不补写、清洗或截断；未确认是完整{ui("裁判", "Decision")}。</p>'
                     f'<div class="quote">{esc(row["full_text"])}</div>'
                     f'<details><summary>材料指纹与定位口径</summary><p>SHA-256：{material["body_sha256"]}</p>'
                     f'<p>Unicode 码点数：{len(row["full_text"])}；零基半开坐标，非字节位置。</p></details>')
    else:
        parts.append('<p class="empty">库内未保存案例正文。</p>')
    body = (
        f'<p class="kicker">{esc(case_place(row["jurisdiction"]))} · {esc(row["category_zh"])}</p>'
        f"<h1>{esc(plain(row['title']))}</h1>"
        f'<p class="lede">{esc(plain(row["case_number"]))}'
        + (f' · {esc(row["decided"])}' if row["decided"] else "")
        + (f' · {esc(plain(row["case_type"]))}' if row["case_type"] else "")
        + "</p>"
        + f'<p class="count">{esc(material["material_label"])} · {esc(dict(row).get("court") or "法院未载明")}</p>'
        + '<details class="case-source-details"><summary>材料范围与来源说明</summary>'
        + f'<p>案例为独立研究线索，摘要不得代替{ui("裁判", "Decision")}原文；材料完整性、程序状态与日期性质尚未核实。</p>'
        + (f'<p>完整性信号：{esc("、".join(material["completeness_signals"]))}。</p>' if material["completeness_signals"] else '')
        + '</details>'
        + "".join(parts)
    )
    back_href = "/cases?" + urlencode({"side": row["jurisdiction"], "cat": row["category"]})
    back_label = plain(row["category_zh"]) or "该分类"
    target = safe_return(((query or {}).get("return") or [""])[0], "")
    path = urlparse(target).path
    if path in ("/cases", "/search", "/read/search"):
        back_href = target
        back_label = f"{ui('案例列表', 'Case list')}" if path == "/cases" else f"{ui('检索结果', 'Search results')}"
    return page(plain(row["title"]), body, current="cases", mode="show", back=(back_href, f"返回{back_label}"))


def glance_counts() -> tuple[int, int, int]:
    try:
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2)
        realms = conn.execute("SELECT count(DISTINCT jurisdiction) FROM instrument").fetchone()[0]
        questions = conn.execute("SELECT count(*) FROM question WHERE id != 'q8'").fetchone()[0]
        findings = conn.execute("SELECT count(*) FROM finding WHERE status != 'rejected'").fetchone()[0]
        conn.close()
        return int(realms), int(questions), int(findings)
    except sqlite3.Error:
        return 0, 0, 0


def glance_panel() -> str:
    realms, questions, _findings = glance_counts()
    return (
        '<button type="button" class="glance" id="glance" aria-label="览" aria-expanded="false" aria-controls="glance-panel">'
        '<img src="/icon.png" alt=""></button>'
        '<div class="glance-panel" id="glance-panel" hidden>'
        f'<p class="nums">原文收录 {realms} 个法域 · 问题目录 {questions} 题（7法域）</p>'
        "</div>"
        "<script>(function(){"
        "var button=document.getElementById('glance');"
        "var panel=document.getElementById('glance-panel');"
        "if(!button||!panel)return;"
        "button.addEventListener('click',function(){"
        "var open=panel.hasAttribute('hidden');"
        "if(open)panel.removeAttribute('hidden');else panel.setAttribute('hidden','');"
        "button.setAttribute('aria-expanded',open?'true':'false');"
        "});"
        "document.addEventListener('keydown',function(event){"
        "if(event.key==='Escape'){panel.setAttribute('hidden','');button.setAttribute('aria-expanded','false');}"
        "});"
        "})();</script>"
    )


def audit_page() -> bytes:
    try:
        conn = sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        count = lambda sql, *args: conn.execute(sql, args).fetchone()[0]
        numbers = {
            "法律": count("SELECT COUNT(*) FROM instrument"),
            "条文": count("SELECT COUNT(*) FROM provision"),
            "问题": count("SELECT COUNT(*) FROM question"),
            "有效摘录": count("SELECT COUNT(*) FROM finding WHERE status != 'rejected'"),
            "摘要": count("SELECT COUNT(*) FROM digest"),
            "引用边": count("SELECT COUNT(*) FROM edge WHERE kind = 'cites' AND status = 'resolved'"),
            "未解析边": count("SELECT COUNT(*) FROM edge WHERE kind = 'cites' AND status = 'unresolved'"),
        }
        checks = {
            "孤立条文": count(
                "SELECT COUNT(*) FROM provision p LEFT JOIN instrument i ON i.id = p.instrument_id "
                "WHERE i.id IS NULL"),
            "摘要跨度不一致": count(
                "SELECT COUNT(*) FROM digest d JOIN provision p ON p.id = d.provision_id "
                "WHERE substr(p.body, d.quote_start + 1, d.quote_end - d.quote_start) != d.quote"),
            "非草稿摘录": count("SELECT COUNT(*) FROM finding WHERE status NOT IN ('draft', 'rejected')"),
            "有官方网址的法律": count(
                "SELECT COUNT(*) FROM instrument_source WHERE official_url IS NOT NULL AND official_url != ''"),
            "法律来源行": count("SELECT COUNT(*) FROM instrument_source"),
        }
        for label, table_name in (("综合概括格", "research_summary"), ("模型推断关系", "research_relation"), ("版本事件登记", "research_version"), ("来源快照登记", "research_source"), ("已停用旧说明", "research_legacy_state")):
            if has_table(conn, table_name):
                numbers[label] = count("SELECT COUNT(*) FROM " + table_name)
        if has_table(conn, "research_version"):
            numbers["正文日期事件（待审）"] = count("SELECT COALESCE(SUM(json_array_length(json_extract(payload,'$.events'))),0) FROM research_version")
        conn.close()
    except sqlite3.Error:
        numbers, checks = {}, {"数据库不可读": 1}
    case_numbers = {}
    try:
        if CASE_DB.is_file():
            cases = sqlite3.connect(CASE_DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            case_numbers["案例"] = cases.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
            if cases.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='case_provision'").fetchone():
                case_numbers["案例—条文已解析"] = cases.execute(
                    "SELECT COUNT(*) FROM case_provision WHERE status='resolved'").fetchone()[0]
                case_numbers["案例—条文未解析"] = cases.execute(
                    "SELECT COUNT(*) FROM case_provision WHERE status='unresolved'").fetchone()[0]
            if has_table(cases, "case_redaction"):
                case_numbers["中国案例脱敏检查"] = cases.execute("SELECT COUNT(*) FROM case_redaction WHERE checked=1").fetchone()[0]
            if has_table(cases, "research_case_quality"):
                case_numbers["结构化案例材料"] = cases.execute("SELECT COUNT(*) FROM research_case_quality").fetchone()[0]
            cases.close()
    except sqlite3.Error:
        case_numbers = {"案例库不可读": 1}
    labels = {
        '法律': 'Legal instruments', '条文': 'Provisions', '问题': 'Research questions', '有效摘录': 'Non-rejected excerpts',
        '摘要': 'Summaries', '引用边': 'Resolved citations', '未解析边': 'Unresolved citations', '孤立条文': 'Orphaned provisions',
        '摘要跨度不一致': 'Summary span mismatches', '非草稿摘录': 'Non-draft, non-rejected excerpts',
        '有官方网址的法律': 'Instruments with official URLs', '法律来源行': 'Instrument source records',
        '综合概括格': 'Research overview cells', '模型推断关系': 'Model-inferred relationships', '版本事件登记': 'Version records',
        '来源快照登记': 'Source snapshot records', '已停用旧说明': 'Inactive legacy annotations',
        '正文日期事件（待审）': 'Dates identified in source text (pending review)', '数据库不可读': 'Audit unavailable for this database',
        '案例': 'Cases', '案例—条文已解析': 'Resolved case-to-provision citations', '案例—条文未解析': 'Unresolved case-to-provision citations',
        '中国案例脱敏检查': 'Chinese cases checked for redaction', '结构化案例材料': 'Structured case records', '案例库不可读': 'Case database unreadable',
    }
    def table(values: dict) -> str:
        return '<table class="nums-table"><tbody>' + ''.join(
            f'<tr><th>{esc(ui(key, labels.get(key, key)))}</th><td>{esc(value)}</td></tr>' for key, value in values.items()) + '</tbody></table>'
    title = ui('数据与来源审计', 'Data and source audit')
    case_title = ui('案例库', 'Case library')
    introduction = ui('这里只展示库内计数和机械检查；通过不代表语义、适用条件或法律版本已经审校。研究发现入口与审计分开：研究看问题、条文、案例和缺口；审计看哈希、来源、跨度和状态。',
                      'This page shows database counts and automated checks. Passing these checks does not verify legal meaning, applicability, or version.')
    note = ui('正式库和预览库的哈希、版本和发布状态以命令行审计与发布清单为准；本页不写库、不发布、不替代',
              'Use the command-line audit and release manifest to verify hashes, versions, and release status. This read-only page does not replace')
    body = (
        f'<p class="kicker">{ui("机械审计 · 只读", "AUTOMATED CHECKS / READ ONLY")}</p><h1>{title}</h1><p class="lede">{introduction}</p>'
        f'<h2>{ui("研究入口", "Research links")}</h2><p><a class="chip" href="/workspace">{ui("研究工作台", "Research workspace")}</a> '
        f'<a class="chip" href="/research">{ui("资料夹", "Saved materials")}</a> <a class="chip" href="/cases">{case_title}</a>'
        + (f' <a class="chip" href="/review">{ui("审核", "Review")}</a>' if review_enabled() else '')
        + f'</p><h2>{ui("库内计数", "Collection counts")}</h2>' + table(numbers)
        + f'<h2>{ui("机械检查", "Automated checks")}</h2>' + table(checks)
        + (f'<h2>{case_title}</h2>' + table(case_numbers) if case_numbers else '')
        + f'<p class="source-note">{note} <code>data_pipeline.py audit --strict</code>{ui("。", ".")}</p>'
    )
    return page(title, body, current='audit')


def workspace_nav(current: str) -> str:
    links = [("/workspace", f"{ui('问题对照', 'Compare')}", "show"), ("/library", f"{ui('法规原文', 'Source library')}", "library"),
             ("/map", f"{ui('条文图谱', 'Provision map')}", "map"), ("/cases", f"{ui('案例检索', 'Case search')}", "cases")]
    main = "".join(
        f'<a href="{href}" class="{"on" if key == current else ""}"{" aria-current=page" if key == current else ""}>{label}</a>'
        for href, label, key in links)
    return (main + '<span class="nav-divider" aria-hidden="true"></span>'
            f'<a class="nav-utility{" on" if current == "research" else ""}" href="/research"'
            f'{" aria-current=page" if current == "research" else ""}>{ui("资料夹", "Saved materials")}</a>'
            f'<a class="nav-utility{" on" if current == "agents" else ""}" href="/guide/agents"'
            f'{" aria-current=page" if current == "agents" else ""}>Agent / Skill</a>' + language_switch())


def page(title: str, body: str, current: str = "", mode: str = "show", back: tuple[str, str] | None = None,
         search_text: str = "", search_query: dict | None = None) -> bytes:
    notice = (f"{ui('已审定视图：仅展示已审定的派生说明；原文与版本仍须核实。', 'Reviewed view: only reviewed annotations are shown. Verify the source text and version separately.')}" if mode == "read" else
              f"{ui('审核工作区', 'Review workspace')}：原文匹配、语义、条件、翻译及版本须分别核查。" if mode == "review" else
              f"{ui('研究预览 · 草稿，非法律意见。请核对原文、适用条件及版本。', 'Research preview. Draft material, not legal advice. Check the source, applicability, and version.')}")
    nav = workspace_nav("library" if current == "reader" else current)
    back_html = ""
    if back:
        href, label = back
        href = safe_return(href)
        back_html = (
            f'<a class="back" href="{esc(href)}" aria-label="{esc(label)}">'
            '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">'
            '<path d="M10 3.5 5.5 8 10 12.5" fill="none" stroke="currentColor" '
            'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>'
            f"<span>{esc(label)}</span></a>"
        )
    search_hidden = "".join(f'<input type="hidden" name="{key}" value="{esc(value)}">'
                            for key, value in context_params(search_query).items()
                            if key not in ("q", "question_id", "raw_q", "return"))
    html = f"""<!doctype html>
<html lang="{ui('zh', 'en')}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="/icon.png" type="image/png">
<script src="/research.js" defer></script>
<title>{esc(title.removesuffix(BRAND) + "LexAtlas" if UI_REQUEST.get() and title.endswith(BRAND) else title)}</title>
<style>
:root {{
  --bg: #f6f5f2;
  --paper: #ffffff;
  --ink: #202a32;
  --muted: #58636b;
  --line: #e6e4de;
  --soft: #f6f5f2;
  --navy: #173447;
}}
* {{ box-sizing: border-box; }}
[hidden] {{ display: none !important; }}
body {{
  margin: 0;
  background: #f6f5f2;
  color: var(--ink);
  font-family: "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans CJK SC", "Noto Sans SC", sans-serif;
  font-size: 16px;
  line-height: 1.6;
  font-weight: 400;
  -webkit-font-smoothing: antialiased;
  text-rendering: optimizeLegibility;
}}
a {{ color: inherit; }}
.top {{
  position: sticky;
  top: 0;
  z-index: 5;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  height: auto;
  min-height: 60px;
  padding: 10px 28px;
  background: #fff;
  border-bottom: 1px solid var(--line);
}}
.brand {{
  font-size: 15px;
  font-weight: 560;
  text-decoration: none;
  letter-spacing: 0;
  color: var(--ink);
}}
.brand-wrap {{ position: relative; display: flex; align-items: center; gap: 10px; min-width: 0; }}
.glance {{
  width: 36px; height: 36px; border-radius: 50%;
  border: 0; background: transparent; padding: 0; cursor: pointer;
  overflow: hidden; flex: none;
}}
.glance img {{ width: 36px; height: 36px; display: block; object-fit: cover; }}
.glance-panel {{
  position: absolute; top: 52px; left: 0; width: 360px; max-width: calc(100vw - 32px);
  background: #fff; border: 1px solid var(--line); border-radius: 12px;
  padding: 16px 16px 14px; box-shadow: 0 12px 32px rgba(26,26,25,.08); z-index: 6;
}}
.glance-panel p {{ margin: 0 0 10px; font-size: 14px; line-height: 1.6; }}
.glance-panel .nums {{ color: var(--muted); font-size: 13px; }}
.find {{ flex: 1; max-width: 420px; }}
.find input {{
  width: 100%; border: 1px solid var(--line); background: var(--soft);
  border-radius: 999px; padding: 8px 14px; font: inherit; font-size: 14px;
}}
.nav {{ display: flex; align-items: center; gap: 18px; flex: none; }}
.nav a {{
  margin-left: 0;
  color: var(--muted);
  text-decoration: none;
  font-size: 14px;
  padding: 8px 0;
  white-space: nowrap;
}}
.nav a.on {{ color: var(--navy); border-bottom: 2px solid var(--navy); }}
.nav-wrap {{ display: flex; align-items: center; gap: 18px; flex: none; }}
.back {{
  display: inline-flex;
  align-items: center;
  gap: 2px;
  height: 34px;
  padding: 0 12px 0 8px;
  border-radius: 999px;
  background: var(--navy);
  color: #fff;
  text-decoration: none;
  font-size: 13px;
  line-height: 1;
  white-space: nowrap;
  flex: none;
}}
.back svg {{ display: block; flex: none; }}
.back:hover {{ background: #333; }}
.back:focus-visible {{ outline: 2px solid var(--navy); outline-offset: 3px; }}
main {{ max-width: 1180px; margin: 0 auto; padding: 36px 28px 80px; }}
h1, h2, .law b, .law span {{
  word-break: keep-all;
  line-break: strict;
  overflow-wrap: break-word;
}}
h1 {{
  font-size: 40px;
  font-weight: 520;
  line-height: 1.2;
  letter-spacing: -0.02em;
  margin: 0 0 12px;
}}
h2 {{
  font-size: 18px;
  font-weight: 560;
  margin: 36px 0 12px;
  display: flex;
  align-items: center;
  gap: 10px;
}}
.lede, .foot, .showcase p, .gloss, .note {{
  word-break: keep-all;
  line-break: strict;
  overflow-wrap: break-word;
}}
.lede {{ color: var(--muted); max-width: none; margin: 0 0 18px; }}
.kicker {{
  margin: 0 0 8px;
  color: var(--muted);
  font-size: 13px;
  letter-spacing: 0;
}}
.count {{
  font-family: "Noto Sans CJK SC", sans-serif;
  font-size: 13px;
  color: var(--muted);
  font-weight: 400;
}}
.jumps {{
  display: flex; flex-wrap: wrap; gap: 8px; margin: 8px 0 8px;
  position: relative;
  background: #f6f5f2; padding: 10px 0;
}}
.jumps a, .jumps button {{
  display: inline-flex;
  align-items: center;
  gap: 8px;
  text-decoration: none;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 6px 12px;
  color: var(--ink);
  font: inherit;
  font-size: 14px;
  cursor: pointer;
}}
.jumps button.on {{
  background: var(--navy);
  border-color: var(--navy);
  color: #fff;
}}
.jumps button.on .count {{ color: #fff; }}
.jumps i, .dot {{
  width: 8px;
  height: 8px;
  border-radius: 50%;
  display: inline-block;
}}
.rel, .card, .qrow, .law, .band {{
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 8px;
}}
.rel {{ padding: 16px 18px 14px; margin: 0 0 12px; }}
.rel-q {{ color: var(--muted); font-size: 14px; margin: 0 0 12px; }}
.pair {{
  display: grid;
  grid-template-columns: minmax(0, 1fr) 92px minmax(0, 1fr);
  gap: 16px;
  align-items: center;
}}
.side {{ display: flex; flex-direction: column; gap: 8px; min-width: 0; }}
.side-k {{ font-size: 12px; letter-spacing: 0; color: #8a847c; }}
.chip {{
  display: block;
  text-decoration: none;
  background: #fff;
  border: 1px solid var(--line);
  border-left: 3px solid var(--c, #1f4d3a);
  border-radius: 10px;
  padding: 8px 12px;
}}
.chip:hover {{ background: #fffdf8; }}
.rail {{
  height: 2px;
  background: var(--c, #1f4d3a);
  position: relative;
}}
.rail span {{
  position: absolute;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  background: var(--paper);
  color: var(--c, #1f4d3a);
  font-size: 12px;
  letter-spacing: .08em;
  padding: 0 6px;
  white-space: nowrap;
}}
.note {{ margin: 14px 0 0; }}
.actions {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-top: 12px;
}}
form {{ display: inline-flex; gap: 8px; margin: 0; align-items: center; }}
form.reject {{ margin-left: auto; }}
button, input {{
  font: inherit;
  font-size: 14px;
  border-radius: 8px;
}}
button {{
  border: 1px solid var(--navy);
  background: var(--navy);
  color: #fff;
  padding: 8px 14px;
  min-height: 40px;
  cursor: pointer;
}}
button:hover {{ background: #163e5c; }}
.reject button {{
  background: transparent;
  color: #9a3b24;
  border-color: #e4cfc8;
}}
input {{
  border: 1px solid var(--line);
  background: #fff;
  color: var(--ink);
  padding: 6px 10px;
  width: 168px;
}}
.find input {{ width: 100%; border-radius: 999px; background: var(--soft); padding: 8px 14px; }}
.badge {{
  display: inline-block;
  flex: none;
  white-space: nowrap;
  font-size: 12px;
  letter-spacing: .04em;
  border-radius: 999px;
  padding: 1px 8px;
  background: var(--soft);
  color: var(--muted);
  vertical-align: 1px;
}}
.badge.accepted {{ background: #e5f0ea; color: #1f4d3a; }}
.cols {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; align-items: start; }}
.colhead {{ font-size: 12px; letter-spacing: 0; color: #8a847c; margin: 0 0 8px; }}
.card {{ padding: 14px; margin: 0 0 10px; }}
.card .who {{ display: flex; justify-content: space-between; gap: 10px; align-items: flex-start; }}
.card .who a {{ font-size: 16px; font-weight: 600; line-height: 1.45; text-decoration: none; }}
.gloss {{ margin: 8px 0 0; }}
.quote {{
  margin-top: 10px;
  padding: 12px 14px;
  background: var(--soft);
  border-radius: 10px;
  white-space: pre-wrap;
  line-height: 1.85;
}}
.quote mark {{
  background: #f3e0a8;
  color: inherit;
  padding: 0 1px;
}}
.qlist {{ display: flex; flex-direction: column; gap: 8px; }}
.qrow {{
  display: grid;
  grid-template-columns: 42px minmax(0, 1fr) auto;
  gap: 12px;
  align-items: center;
  padding: 14px 16px;
  text-decoration: none;
}}
.qrow:hover {{ background: #fffdf8; }}
.qnum {{ color: var(--muted); font-variant-numeric: tabular-nums; }}
.pills {{ display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }}
.pills span {{
  font-size: 12px;
  color: #1f4d3a;
  background: #e5f0ea;
  border-radius: 999px;
  padding: 2px 8px;
}}
.laws {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 12px; margin: 8px 0 8px; }}
.laws-extra {{ grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); }}
a.law {{ position: relative; display: block; padding: 16px 56px 14px 16px; text-decoration: none; color: inherit; }}
a.law:hover {{ border-color: #c8c6be; }}
.laws-extra a.law {{ padding: 14px 52px 12px 14px; }}
.mark {{
  position: absolute;
  top: 12px;
  right: 12px;
  width: 34px;
  height: 34px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: #fff;
  color: var(--ink);
  border: 1.5px solid var(--ring, var(--ink));
  font-family: "Segoe UI", "PingFang SC", "Noto Sans CJK SC", sans-serif;
  font-size: 11px;
  font-weight: 650;
  font-style: normal;
  letter-spacing: 0.02em;
  line-height: 1;
}}
h2 .mark {{ position: static; width: 28px; height: 28px; font-size: 10px; flex: none; }}
.law b {{ display: block; font-weight: 560; font-size: 15px; }}
.law span {{ color: var(--muted); font-size: 12px; line-height: 1.45; }}
.law em {{
  display: block;
  margin-top: 12px;
  font-style: normal;
  font-size: 20px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--navy);
}}
.laws-extra .law em {{ margin-top: 8px; font-size: 16px; }}
.shelf {{
  display: grid;
  grid-template-columns: minmax(0, 1fr) 300px;
  gap: 16px;
  align-items: start;
}}
.case-rail {{
  position: sticky;
  top: 12px;
  background: #fff;
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 14px 14px 6px;
}}
.case-rail h2 {{ margin: 0 0 8px; font-size: 16px; }}
.case-rail .meta, .case-list .meta {{ color: var(--muted); font-size: 12px; line-height: 1.45; }}
.case-rail a.item {{
  display: block;
  padding: 10px 0;
  border-top: 1px solid var(--line);
  text-decoration: none;
  color: inherit;
}}
.case-rail a.item b {{ display: block; margin-top: 4px; font-size: 14px; font-weight: 600; line-height: 1.45; }}
.case-block {{ margin-top: 22px; }}
.case-block h2 {{ margin: 0 0 6px; font-size: 18px; }}
.case-tabs {{ margin: 8px 0 12px; }}
.case-tabs a.pill {{
  text-decoration: none;
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 4px 10px;
  color: var(--ink);
  background: #fff;
}}
.case-tabs a.pill.on {{ background: var(--navy); color: #fff; border-color: var(--navy); }}
.case-list {{ width: 100%; border-collapse: collapse; }}
.case-list td {{ padding: 0; border-bottom: 1px solid var(--line); }}
.case-list a {{ display: block; padding: 12px 4px; text-decoration: none; color: inherit; }}
.case-list a b {{ display: block; margin-top: 4px; font-weight: 600; }}
.pager {{ display: flex; justify-content: space-between; gap: 12px; margin-top: 16px; }}
.pager a {{ color: var(--navy); }}
.stats {{
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  margin: 22px 0 8px;
  background: #fff;
  border: 1px solid var(--line);
  border-radius: 8px;
  overflow: hidden;
}}
.stats div {{
  background: transparent;
  border: 0;
  border-right: 1px solid var(--line);
  border-radius: 0;
  padding: 18px 20px 16px;
}}
.stats div:last-child {{ border-right: 0; }}
.stats b {{
  display: block;
  font-size: 30px;
  font-weight: 520;
  line-height: 1.1;
  letter-spacing: -0.03em;
  font-variant-numeric: tabular-nums;
  color: var(--ink);
}}
.stats span {{ display: block; margin-top: 6px; color: var(--muted); font-size: 13px; }}
.catalog a {{
  display: grid;
  grid-template-columns: 52px minmax(0, 1fr);
  gap: 2px 12px;
  padding: 11px 4px;
  text-decoration: none;
  border-bottom: 1px solid var(--line);
}}
.catalog a:hover {{ background: #fffdf8; }}
.catalog .glossline {{
  grid-column: 2;
  color: var(--muted);
  font-size: 14px;
  line-height: 1.5;
}}
.band {{ padding: 16px 18px; margin-top: 16px; }}
.flow {{ display: flex; flex-direction: column; gap: 8px; }}
.flow a {{ text-decoration: none; }}
.empty {{ color: var(--muted); }}
.net-block {{ margin: 8px 0 28px; }}
.net-tools {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 0 0 10px; }}
.net-tools button {{
  background: var(--paper);
  color: var(--ink);
  border: 1px solid var(--line);
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  font-size: 13px;
}}
.net-tools button.on {{ border-color: currentColor; }}
.net-tools .spacer {{ flex: 1; }}
.net-tools select {{
  font: inherit;
  color: var(--ink);
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 999px;
  max-width: min(420px, 100%);
  padding: 6px 12px;
}}
.net-stage {{
  display: grid;
  grid-template-columns: minmax(0, 1fr) 300px;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 16px;
  overflow: hidden;
}}
#net {{ width: 100%; height: 640px; background: #f6f3ec; display: block; touch-action: none; cursor: grab; }}
#net.dragging {{ cursor: grabbing; }}
.net-detail {{
  padding: 16px 16px 20px;
  border-left: 1px solid var(--line);
  overflow: auto;
  max-height: 680px;
}}
.net-detail h3 {{
  font-size: 18px;
  font-weight: 600;
  margin: 0 0 4px;
}}
.net-detail a.goto {{ color: #1f4d3a; }}
.net-rel {{ padding: 10px 0; border-top: 1px solid var(--line); }}
.net-rel b {{ display: block; font-size: 13px; letter-spacing: .06em; }}
@media (max-width: 900px) {{
  .net-stage {{ grid-template-columns: 1fr; }}
  #net {{ height: 560px; }}
  .net-detail {{ border-left: 0; border-top: 1px solid var(--line); max-height: 240px; }}
  .net-detail.has {{
    position: fixed;
    left: 16px;
    right: 16px;
    bottom: 12px;
    z-index: 6;
    max-height: 168px;
    border: 1px solid var(--line);
    border-radius: 14px;
    background: var(--paper);
    box-shadow: 0 16px 40px rgba(28, 25, 21, .16);
  }}
}}
@media (max-width: 520px) {{
  .top {{ padding: 12px 16px; }}
  main {{ padding: 22px 16px 48px; }}
  h1 {{ font-size: 28px; }}
  .pair, .cols, .laws, .qrow,   .net-stage {{ grid-template-columns: 1fr; }}
  #net {{ height: 560px; }}
  .net-detail {{ border-left: 0; border-top: 1px solid var(--line); max-height: none; }}
  .rail {{ width: 100%; height: 2px; }}
  form.reject {{ margin-left: 0; }}
  .pills {{ justify-content: flex-start; }}
  .showcase, .board, .index-wrap {{ display: block; }}
  .index td.ask {{ white-space: normal; }}
}}
.showcase {{
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  margin: 0 0 8px;
}}
.showcase a {{
  display: block;
  text-decoration: none;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 18px 18px 16px;
}}
.showcase a:hover {{ border-color: #b7c6d4; }}
.showcase strong {{
  display: block;
  font-size: 16px;
  font-weight: 600;
  line-height: 1.5;
  margin: 8px 0 8px;
}}
.showcase p {{ margin: 0; color: var(--muted); font-size: 14px; }}
.tag {{
  display: inline-block;
  font-size: 12px;
  letter-spacing: .08em;
  color: var(--muted);
}}
.tag.equivalent {{ color: #1f4d3a; }}
.tag.different_result {{ color: #9a3b24; }}
.verdict {{
  background: var(--paper);
  border: 1px solid var(--line);
  border-left: 3px solid var(--navy);
  border-radius: 8px;
  padding: 16px 18px 14px;
  margin: 0 0 18px;
}}
.verdict.pairbox {{ border-left-color: var(--navy); }}
.verdict.different_result {{ border-left-color: #9a3b24; }}
.verdict.incomparable {{ border-left-color: #8a847c; }}
.verdict .who {{ display: flex; justify-content: space-between; gap: 12px; align-items: center; }}
.aspects {{
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin: 0 0 22px;
}}
.aspects article {{
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 12px;
  padding: 12px 14px;
}}
.aspects h3 {{
  margin: 0 0 6px;
  font-size: 13px;
  font-weight: 600;
  letter-spacing: .08em;
  color: var(--muted);
}}
.aspects p {{ margin: 0; font-size: 14px; }}
.board {{ display: flex; gap: 14px; align-items: flex-start; overflow-x: auto; padding-bottom: 8px; }}
.board > section {{ flex: 1 0 260px; min-width: 260px; }}
.pair {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin: 4px 0 16px;
}}
.pair span {{ color: var(--muted); font-size: 13px; }}
.pair a {{
  text-decoration: none;
  border: 1px solid var(--line);
  background: #fff;
  color: var(--ink);
  border-radius: 999px;
  padding: 4px 12px;
  font-size: 14px;
}}
.pair a.on {{ background: var(--navy); color: #fff; border-color: var(--navy); }}
.board .colhead {{
  font-size: 16px;
  font-weight: 600;
  letter-spacing: 0;
  color: var(--navy);
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 12px 14px;
  margin: 0 0 10px;
}}
.lawtag {{
  display: block;
  margin-top: 2px;
  color: var(--muted);
  font-family: "Noto Sans CJK SC", sans-serif;
  font-size: 12px;
}}
.matrix-wrap {{ overflow-x: auto; border: 1px solid var(--line); border-radius: 8px; background: var(--paper); }}
.matrix-wrap:not(.show-idle) .idle {{ display: none; }}
.chapter-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}}
.chapter-head h3 {{ margin: 0; }}
.idle-row {{
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin: 0;
  font-size: 13px;
  color: var(--muted);
  white-space: nowrap;
  cursor: pointer;
}}
.idle-row input {{
  width: 14px;
  height: 14px;
  margin: 0;
  padding: 0;
  border-radius: 2px;
  flex: none;
}}
.statutes {{
  background: #fff;
  border: 1px solid var(--line);
  border-radius: 14px;
  padding: 16px 18px 18px;
}}
.statutes h2, .compare > h2 {{ margin: 0 0 12px; font-size: 18px; }}
.statutes h3 {{
  margin: 12px 0 8px;
  font-size: 14px;
  font-weight: 560;
  color: var(--muted);
}}
.compare {{ margin-top: 28px; }}
.go {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  width: 100%;
  margin: 4px 0 8px;
  padding: 14px 16px;
  background: #fff;
  border: 1px solid var(--line);
  border-radius: 14px;
  text-decoration: none;
  color: inherit;
}}
.go b {{ font-size: 16px; font-weight: 560; }}
.go span {{ color: var(--muted); font-size: 14px; }}
.tiles {{ display: flex; flex-wrap: wrap; gap: 10px; align-content: flex-start; }}
.tiles a {{
  display: inline-flex; align-items: center; gap: 8px;
  padding: 8px 14px 8px 8px; background: #fff;
  border: 1px solid var(--line); border-radius: 999px; text-decoration: none;
}}
.tiles .mark {{ position: static; width: 28px; height: 28px; font-size: 10px; }}
.realm-laws {{ background: #fff; border: 1px solid var(--line); border-radius: 12px; overflow: hidden; }}
.realm-laws a.law {{ border: 0; border-bottom: 1px solid var(--line); border-radius: 0; background: transparent; }}
.realm-laws a.law:last-child {{ border-bottom: 0; }}
.hits {{ display: flex; flex-direction: column; gap: 8px; }}
.hits a {{ display: block; padding: 12px 14px; background: #fff; border: 1px solid var(--line); border-radius: 10px; text-decoration: none; }}
.hits b {{ display: block; }}
.hits span {{ color: var(--muted); font-size: 13px; }}
.hits em {{
  display: block;
  margin-top: 6px;
  color: #3c3b36;
  font-style: normal;
  font-size: 14px;
  line-height: 1.55;
}}
.hits mark {{
  background: #f4e3b0;
  color: inherit;
  padding: 0 2px;
  border-radius: 2px;
}}
.pager {{
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  margin-top: 14px;
}}
.pager a {{
  display: inline-block;
  padding: 10px 16px;
  background: #1a1a19;
  color: #fff;
  border-radius: 999px;
  text-decoration: none;
  font-size: 14px;
}}
.pager span {{ color: var(--muted); font-size: 14px; }}
.matrix {{ width: max-content; min-width: 100%; border-collapse: collapse; font-size: 14px; }}
.matrix th, .matrix td {{
  padding: 10px 12px;
  border-bottom: 1px solid var(--line);
  text-align: center;
  white-space: nowrap;
  vertical-align: middle;
}}
.matrix thead th {{ background: var(--paper); font-weight: 600; }}
.matrix thead .laws {{
  display: block;
  max-width: 8.5em;
  margin: 3px auto 0;
  font-size: 12px;
  font-weight: 400;
  line-height: 1.35;
  white-space: normal;
  color: var(--muted);
}}
.chapter {{ margin: 22px 0 0; scroll-margin-top: 76px; }}
.chapter h3 {{
  font-size: 16px;
  font-weight: 600;
  margin: 0 0 6px;
  display: flex;
  align-items: center;
  gap: 8px;
}}
.chapter .lede {{ margin-bottom: 10px; }}
.matrix thead th:first-child, .matrix tbody th {{
  text-align: left;
  white-space: nowrap;
}}
.matrix tbody th {{ font-weight: 500; }}
.matrix a {{ text-decoration: none; }}
.matrix td a {{ font-size: 15px; font-weight: 600; font-variant-numeric: tabular-nums; color: var(--navy); }}
.matrix .blank {{ color: var(--muted); font-size: 12px; }}
.matrix .pending {{ color: var(--navy); font-size: 12px; font-weight: 600; }}
.matrix .qnum {{ color: var(--muted); margin-right: 8px; font-variant-numeric: tabular-nums; }}
.index {{ width: 100%; border-collapse: collapse; }}
.index tr {{ border-bottom: 1px solid var(--line); }}
.index td {{ padding: 0; vertical-align: baseline; }}
.index a {{
  display: grid;
  grid-template-columns: 42px minmax(0, 1fr) 112px;
  gap: 12px;
  align-items: baseline;
  padding: 13px 4px;
  text-decoration: none;
}}
.index a:hover {{ background: #fffdf8; }}
.index .qnum {{ color: var(--muted); font-variant-numeric: tabular-nums; }}
.foot {{ margin-top: 28px; color: var(--muted); font-size: 14px; max-width: none; }}
@media (max-width: 800px) {{
  .showcase, .aspects, .stats {{ grid-template-columns: 1fr 1fr; }}
  .laws {{ grid-template-columns: 1fr 1fr; }}
  .shelf {{ grid-template-columns: 1fr; }}
  .case-rail {{ position: static; }}
  .go {{ align-items: flex-start; flex-direction: column; gap: 4px; }}
  .top {{ position: relative; flex-wrap: wrap; height: auto; }}
  .find {{ max-width: none; flex-basis: 100%; order: 3; }}
  .nav-wrap {{ order: 2; }}
  .back span {{
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    border: 0;
  }}
  .back {{
    position: relative;
    width: 34px;
    padding: 0;
    justify-content: center;
  }}
  .index a {{ grid-template-columns: 36px minmax(0, 1fr); }}
  .index .tag {{ grid-column: 2; }}
}}
a:focus-visible, button:focus-visible, input:focus-visible, select:focus-visible, textarea:focus-visible {{ outline: 3px solid #95672d; outline-offset: 3px; }}
.publication-note, .source-note {{ padding: 12px 16px; background: #fff; border: 1px solid var(--line); border-left: 3px solid #95672d; font-size: 14px; }}
.task-form {{ display: flex; align-items: stretch; flex-direction: column; gap: 10px; margin: 18px 0; }}
.task-form textarea {{ width: 100%; padding: 12px; font: inherit; border: 1px solid var(--line); border-radius: 8px; min-height: 100px; }}
.task-form .filters {{ display: flex; flex-wrap: wrap; gap: 16px; align-items: flex-end; }}
.task-form .filters label {{ display: flex; flex-direction: column; gap: 6px; flex: 1 1 220px; min-width: 0; font-size: 14px; }}
.task-form input, .task-form select {{ width: 100%; max-width: 100%; min-width: 0; min-height: 42px; border: 1px solid var(--line); border-radius: 8px; background: #fff; padding: 8px 10px; color: var(--ink); font: inherit; }}
.task-form button {{ align-self: flex-start; min-height: 44px; }}
.task-form .count {{ margin: 0; }}
.result-jumps {{ display: flex; flex-wrap: wrap; gap: 10px; margin: 24px 0; }}
.result-jumps a {{ background: #fff; border: 1px solid var(--line); border-radius: 8px; padding: 10px 14px; text-decoration: none; }}
#question-evidence, #raw-evidence, #question-catalog {{ scroll-margin-top: 140px; }}
.question-result {{ margin: 24px 0 32px; }}
.question-result h3 {{ margin-bottom: 6px; font-size: 18px; }}
.evidence-note, .search-diagnostics {{ margin: 12px 0; font-size: 14px; }}
.evidence-note summary, .search-diagnostics summary {{ cursor: pointer; min-height: 40px; padding: 8px 0; color: var(--navy); }}
.raw-form {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; width: 100%; margin: 18px 0 8px; }}
.raw-form input {{ flex: 1 1 220px; min-width: 0; width: auto; min-height: 44px; }}
.catalog-filter {{ display: block; margin: 16px 0 8px; }}
.catalog-filter input {{ display: block; margin-top: 8px; width: 100%; min-height: 44px; }}
.matrix thead th:first-child, .matrix tbody th {{ position: sticky; left: 0; background: #fff; min-width: 180px; max-width: 300px; white-space: normal; }}
.matrix thead th:first-child {{ z-index: 1; }}
.find {{ min-width: 160px; }}
.find input {{ min-width: 0; flex: 1; }}
.find button {{ flex-shrink: 0; min-width: 64px; white-space: nowrap; }}
.nav {{ flex-wrap: wrap; gap: 10px; }}
.nav-wrap {{ min-width: 0; flex-shrink: 1; }}
.quote {{ overflow-wrap: anywhere; word-break: normal; unicode-bidi: plaintext; }}
.skip-link {{ position: absolute; left: 8px; top: -60px; z-index: 20; background: #fff; padding: 8px; }}
.skip-link:focus {{ top: 8px; }}
@media (max-width: 600px) {{ .top {{ padding: 10px 16px; flex-wrap: wrap; }} .nav-wrap {{ width: 100%; }} .stats, .showcase, .aspects {{ grid-template-columns: 1fr; }} .board {{ display: block; }} .board > section {{ min-width: 0; }} h1 {{ font-size: 28px; }} main {{ padding: 24px 16px; }} .find {{ flex-basis: 100%; }} }}
</style>
<link rel="stylesheet" href="/research.css">
</head>
<body>
<a class="skip-link" href="#main">{ui('跳到主要内容', 'Skip to main content')}</a>
<header class="top">
  <a class="app-brand" href="/" aria-label="{ui('法域经纬 LexAtlas 首页', 'LexAtlas home')}"><img src="/icon.png" alt="" width="34" height="34">{ui(f'<span>{BRAND}<small>LexAtlas</small></span>', '<span>LexAtlas</span>')}</a>
  <nav class="nav" aria-label="{ui('主导航', 'Main navigation')}">{nav}</nav>
</header>
<main id="main" tabindex="-1" class="app-main">
<div class="page-tools">{back_html}
  {'' if current in ('agents', 'cases', 'library') or 'workspace-intro' in body or 'search-question' in body else f'''<form class="find" action="{'/read/search' if mode == 'read' else '/search'}" method="get" role="search" aria-label="{ui('全局研究检索', 'Global research search')}">
    <span class="search-symbol" aria-hidden="true">⌕</span>{search_hidden}<input type="search" name="q" value="{esc(search_text)}" placeholder="{ui('查找商事问题、法律或原文关键词', 'Search questions, laws, or source text')}" aria-label="{ui('检索问题、法律或原文', 'Search questions, laws, or source text')}" autocomplete="off" required>
    <button type="submit">{ui('搜索', 'Search')}</button>
  </form>'''}
</div>
{body}
<footer class="app-footer"><div class="footer-links"><span>{ui(BRAND + " · LexAtlas", "LexAtlas")} · {ui('商事法律研究', 'Business law research')}</span><a href="/#usage-notice">{ui('使用声明', 'Usage notice')}</a><a href="/guide/agents">{ui('Agent 接入文档', 'Agent setup guide')}</a><a href="/privacy">{ui('隐私政策', 'Privacy policy')}</a></div>{f'<p class="publication-note" role="note">{esc(notice)}</p>' if mode != 'show' else ''}
<details><summary>{ui('数据说明与维护工具', 'Data notes and maintenance tools')}</summary><p>{ui('原文匹配不等于语义或版本审校。以下为材料状态与内部数据检查，不是法律意见。', 'A text match does not verify meaning or version. These are material records and internal checks, not legal advice.')}</p><a href="/audit">{ui('数据检查', 'Data checks')}</a> · <a href="/read">{ui('已审定材料', 'Reviewed materials')}</a>{' · <a href="/review">审核工作区</a>' if review_enabled() else ''}</details></footer>
</main>
</body></html>"""
    return html.encode("utf-8")


LAW_FACE = {
    "cn-company": "公司法",
    "cn-fil": "外商投资法",
    "kr-company": "韩国商法",
    "kr-fipa": "韩国外资法",
    "in-companies": "印度公司法",
    "sa-companies": "沙特公司法",
    "mm-companies": "缅甸公司法",
    "th-plc": "泰国公众有限公司法",
    "th-private": "泰国民商法",
    "th-fba": "泰国外资法",
    "vn-enterprise": "越南企业法",
    "cn-c016": "企业破产法",
    "th-bankruptcy": "泰国破产法",
    "cn-c001": "专利法",
    "kr-patent": "韩国专利法",
    "th-patent": "泰国专利法",
    "vn-ip": "越南知识产权法",
    "cn-c040": "商标法",
    "th-trademark": "泰国商标法",
    "cn-c089": "著作权法",
    "kr-copyright": "韩国著作权法",
    "th-copyright": "泰国著作权法",
    "cn-c029": "劳动合同法",
    "cn-c030": "劳动法",
    "cn-c028": "劳动争议调解仲裁法",
    "vn-labor": "越南劳动法",
    "th-labor": "泰国劳动法",
    "sa-labor": "沙特劳动法",
    "in-labor": "印度劳资关系法",
    "in-wages": "印度工资法典",
    "cn-c033": "反垄断法",
    "cn-c032": "反不正当竞争法",
    "kr-competition": "韩国竞争法",
    "th-competition": "泰国竞争法",
    "cn-c015": "企业所得税法",
    "cn-c045": "增值税法",
    "vn-cit": "越南企业所得税法",
    "vn-vat": "越南增值税法",
    "kr-cit": "韩国法人税法",
    "kr-vat": "韩国增值税法",
    "in-tax": "印度所得税法",
    "cn-c003": "个人信息保护法",
    "kr-privacy": "韩国个人信息法",
    "th-privacy": "泰国个人数据法",
    "cn-c012": "仲裁法",
    "vn-arbitration": "越南商事仲裁法",
    "kr-arbitration": "韩国仲裁法",
    "th-arbitration": "泰国仲裁法",
    "sa-arbitration": "沙特仲裁法",
    "kr-civil": "韩国民法",
    "vn-civil": "越南民法典",
    "mm-contract": "缅甸合同法",
    "kr-labor": "韩国劳动基准法",
    "kr-minwage": "韩国最低工资法",
    "kr-pension": "韩国退职给付保障法",
    "kr-union": "韩国工会及劳动关系调整法",
    "kr-labcomm": "韩国劳动委员会法",
    "kr-bankruptcy": "韩国债务人回生及破产法",
    "kr-trademark": "韩国商标法",
    "kr-unfair": "韩国反不正当竞争法",
    "in-arbitration": "印度仲裁与调解法",
    "in-copyright": "印度著作权法",
    "in-cgst": "印度商品与服务税法（中央）",
    "in-patents": "印度专利法",
    "in-trademarks": "印度商标法",
    "in-dpdp": "印度个人数据保护法",
    "th-labrel": "泰国劳动关系法",
    "th-labcourt": "泰国劳动法院法",
    "sa-trademark": "沙特商标法",
    "sa-copyright": "沙特著作权法",
    "sa-patents": "沙特专利与外观设计法",
    "mm-arbitration": "缅甸仲裁法",
    "mm-labour-dispute": "缅甸劳动争议解决法",
    "mm-wages": "缅甸工资支付法",
    "mm-investment": "缅甸投资法",
    "mm-employment": "缅甸就业与技能发展法",
    "in-competition": "印度竞争法",
    "in-insolvency": "印度破产法",
    "th-ccc": "泰国民商法典",
    "vn-data": "越南数据法",
    "vn-network": "越南网络信息安全法",
    "vn-civil-procedure": "越南民事诉讼法典",
    "vn-customs": "越南海关法",
    "vn-import-export-tax": "越南进出口税法",
    "vn-tax-admin": "越南税收管理法",
    "vn-social-insurance": "越南社会保险法",
    "vn-trade-union": "越南工会法",
    "th-alien-working": "泰国外籍人员工作管理法",
    "th-land": "泰国土地法典",
    "th-social-security": "泰国社会保障法",
    "th-civil-procedure": "泰国民事诉讼法典",
    "kr-network": "韩国信息通信网法",
    "kr-invention": "韩国发明振兴法",
    "kr-standard-contract": "韩国约款规制法",
    "kr-private-intl": "韩国国际私法",
    "kr-foreign-trade": "韩国对外贸易法",
    "kr-tax-basic": "韩国国税基本法",
    "sa-anti-concealment": "沙特反隐名经营法",
    "sa-trade-names": "沙特商号法",
    "sa-product-safety": "沙特产品安全法",
    "sa-evidence": "沙特证据法",
    "sa-procedure": "沙特伊斯兰法院程序法",
    "vn-aml-2022": "越南反洗钱法",
    "vn-price-2023": "越南价格法",
    "vn-cooperative-2023": "越南合作社法",
    "vn-bidding-2023": "越南招标投标法",
    "vn-telecom-2023": "越南电信法",
    "vn-housing-2023": "越南住房法",
    "vn-realestate-2023": "越南房地产经营法",
    "vn-credit-institutions-2024": "越南信贷机构法",
    "vn-state-bank-2010": "越南国家银行法",
    "vn-court-mediation-2020": "越南法院调解对话法",
    "vn-ppp-2020": "越南公私合作投资法",
    "vn-excise-2025": "越南特别消费税法",
    "vn-audit-2011": "越南独立审计法",
    "vn-standards-2006": "越南标准与技术法规法",
    "vn-overseas-labor-2020": "越南海外劳务合同法",
    "vn-osh-2015": "越南劳动安全卫生法",
    "vn-accounting-2015": "越南会计法",
    "vn-railway-2025": "越南铁路法",
    "vn-construction-2025": "越南建设法",
    "vn-resource-tax-2009": "越南资源税法",
    "vn-land-tax-2010": "越南非农业用地使用税法",
    "vn-notary-2024": "越南公证法",
    "vn-state-capital-2025": "越南国有企业国家资本管理投资法",
    "vn-digital-industry-2025": "越南数字技术产业法",
    "vn-public-asset-2017": "越南公共资产管理使用法",
    "th-aml": "泰国反洗钱法",
    "th-building": "泰国建筑控制法",
    "th-cheque": "泰国支票使用犯罪法",
    "th-condominium": "泰国公寓法",
    "th-workmen": "泰国工伤补偿法",
    "th-computer-crime": "泰国计算机犯罪法",
    "sa-food": "沙特食品法",
    "sa-social-security": "沙特社会保险法",
    "sa-notary": "沙特公证法",
    "sa-expropriation": "沙特公共用途不动产征收法",
    "sa-telecom": "沙特通信与信息技术法",
    "sa-trade-remedies": "沙特国际贸易救济法",
    "sa-units": "沙特不动产单元产权与分割管理法",
    "kr-subcontract": "韩国分包交易公平化法",
    "kr-doorstep": "韩国上门销售法",
    "kr-etrade": "韩国电子贸易促进法",
    "kr-ftz": "韩国自由贸易区指定运营法",
    "kr-trade-insurance": "韩国贸易保险法",
    "kr-customs-broker": "韩国关税士法",
    "kr-drawback": "韩国出口原料关税退税特例法",
    "kr-intl-tax": "韩国国际税收调整法",
    "kr-securities-tax": "韩国证券交易税法",
    "kr-insurance": "韩国保险业法",
    "kr-securitization": "韩国资产证券化法",
    "kr-secured-bond-trust": "韩国担保公司债信托法",
    "kr-financial-realname": "韩国金融实名交易与保密法",
    "kr-trust": "韩国信托法",
    "kr-central-bank": "韩国银行法",
    "kr-export-import-bank": "韩国进出口银行法",
    "kr-ppp": "韩国社会基础设施民间投资法",
    "kr-civil-fee": "韩国民事诉讼印纸法",
    "kr-housing-lease": "韩国住房租赁保护法",
    "kr-dispatch-labor": "韩国派遣劳动者保护法",
    "kr-gender-equality": "韩国男女就业平等与工作家庭兼顾法",
    "kr-wto": "韩国WTO协定履行特别法",
    "kr-industrial-design": "韩国产业设计振兴法",
    "kr-fire-insurance": "韩国火灾灾害补偿与保险法",
}
TOPIC_MATRIX = (
    ("bankruptcy", "破产", "企业不能清偿时的破产、重整与债权。公司解散后的普通清算列在公司与外商投资。", "q52", "q59",
     ("cn-c016", "th-bankruptcy", "in-insolvency")),
    ("patent", "专利", "发明专利的期限、授权条件和保护。越南知识产权法同时包含专利、商标和著作权。", "q60", "q63",
     ("cn-c001", "kr-patent", "th-patent", "vn-ip")),
    ("trademark", "商标", "注册商标的保护、近似侵权与在先权利。", "q64", "q66",
     ("cn-c040", "th-trademark", "vn-ip")),
    ("copyright", "著作权", "作品保护、软件和职务作品。", "q67", "q69",
     ("cn-c089", "kr-copyright", "th-copyright", "vn-ip")),
    ("labor", "劳动", "劳动合同、工时、工资和劳动争议。", "q70", "q77",
     ("cn-c030", "cn-c029", "cn-c028", "vn-labor", "th-labor", "in-labor", "in-wages", "sa-labor")),
    ("competition", "竞争", "垄断协议、市场支配地位和仿冒混淆。", "q78", "q83",
     ("cn-c033", "cn-c032", "kr-competition", "th-competition", "in-competition")),
    ("tax", "税收", "企业所得税和增值税。", "q84", "q89",
     ("cn-c015", "cn-c045", "vn-cit", "vn-vat", "kr-cit", "kr-vat", "in-tax")),
    ("privacy", "个人信息", "处理个人信息的依据、告知、删除和跨境提供。", "q90", "q95",
     ("cn-c003", "kr-privacy", "kr-network", "th-privacy", "vn-data", "vn-network")),
    ("arbitration", "仲裁", "仲裁协议、保全、撤销和执行。", "q96", "q101",
     ("cn-c012", "vn-arbitration", "kr-arbitration", "th-arbitration", "sa-arbitration")),
)
MATRIX_LAWS = (
    "cn-company", "cn-fil", "kr-company", "kr-fipa",
    "in-companies", "sa-companies", "mm-companies",
    "th-plc", "th-private", "th-fba", "vn-enterprise",
)
PLACE = (
    ("cn", "中国"), ("kr", "韩国"), ("in", "印度"), ("sa", "沙特"),
    ("mm", "缅甸"), ("th", "泰国"), ("vn", "越南"),
)
PLACE_NAME = dict(PLACE)
SHELF_NAME = {
    **PLACE_NAME,
    "us": "美国", "jp": "日本", "ru": "俄罗斯", "de": "德国",
    "au": "澳大利亚", "my": "马来西亚", "br": "巴西", "id": "印度尼西亚",
    "sg": "新加坡", "nl": "荷兰", "mx": "墨西哥", "ae": "阿联酋",
    "gb": "英国", "ca": "加拿大", "fr": "法国",
}
PLACES_EN = dict(zip(SHELF_NAME, (
    'China', 'South Korea', 'India', 'Saudi Arabia', 'Myanmar', 'Thailand', 'Vietnam',
    'United States', 'Japan', 'Russia', 'Germany', 'Australia', 'Malaysia', 'Brazil', 'Indonesia',
    'Singapore', 'Netherlands', 'Mexico', 'United Arab Emirates', 'United Kingdom', 'Canada', 'France',
)))
TOPICS_EN = {
    'company': ('Corporate law and foreign investment', 'Company formation, governance, capital contributions, liquidation, and foreign investment entry.'),
    'bankruptcy': ('Insolvency', 'Insolvency, restructuring, and creditors’ claims.'),
    'patent': ('Patents', 'Patent terms, grant requirements, and protection.'),
    'trademark': ('Trademarks', 'Registered marks, infringement, and prior rights.'),
    'copyright': ('Copyright', 'Protection of works, software, and employee-created works.'),
    'labor': ('Employment', 'Contracts, working hours, wages, and disputes.'),
    'competition': ('Competition', 'Restrictive agreements, dominance, and confusion.'),
    'tax': ('Tax', 'Corporate income tax and value-added tax.'),
    'privacy': ('Personal data', 'Processing grounds, notice, deletion, and cross-border transfers.'),
    'arbitration': ('Arbitration', 'Agreements, interim relief, setting aside, and enforcement.'),
    'unclassified': ('Other research questions', ''),
}


def place_label(code: str, fallback: str | None = None) -> str:
    return ui(SHELF_NAME.get(code, code) if fallback is None else fallback, PLACES_EN.get(code, code if fallback is None else fallback))


SHELF_ORDER = (
    "cn", "us", "kr", "jp", "vn", "ru", "de", "au", "my", "br", "id",
    "in", "th", "sg", "nl", "mx", "sa", "ae", "gb", "ca", "fr", "mm",
)
FAMILIES = (
    ("大陆法系", ("cn", "kr", "jp", "vn", "ru", "de", "fr", "nl", "th", "br", "id", "mx", "sa", "ae")),
    ("英美法系", ("gb", "us", "ca", "au", "sg", "in", "my", "mm")),
)
MARK_CODE = {
    "cn": "CN", "us": "US", "kr": "KR", "jp": "JP", "vn": "VN", "ru": "RU",
    "de": "DE", "au": "AU", "my": "MY", "br": "BR", "id": "ID", "in": "IN",
    "th": "TH", "sg": "SG", "nl": "NL", "mx": "MX", "sa": "SA", "ae": "AE",
    "gb": "GB", "ca": "CA", "fr": "FR", "mm": "MM",
}
MARK_COLOR = {
    "cn": "#8f2d2d", "us": "#1e3a5f", "kr": "#1f4e79", "jp": "#8a3d4b",
    "vn": "#8a5a12", "ru": "#3d4c5c", "de": "#3e4a3a", "au": "#1f4d3a",
    "my": "#1f5c4d", "br": "#3f6b3a", "id": "#8a4b2f", "in": "#6b4a1b",
    "th": "#7a3e5c", "sg": "#1d4e4a", "nl": "#2f4f6f", "mx": "#6b3a3a",
    "sa": "#0f6b4c", "ae": "#6a5420", "gb": "#243044", "ca": "#8f3d3d",
    "fr": "#3d4a78", "mm": "#5c4a32",
}
FACE_ORDER = ("common", "difference", "boundary")
FACE_LABEL = {"common": "法理共性", "difference": "制度差异", "boundary": "适用边界"}
FEATURED = ("q3", "q4", "q21", "q25")
# Chapters of the question catalogue when topic membership comes from data instead of the
# number ranges above: a callable taking {question id: row} and returning chapter tuples.
CATALOG = None


def ordered_questions(conn) -> list:
    rows = list(conn.execute("SELECT * FROM question").fetchall())
    rows = [row for row in rows if row["id"] not in HIDDEN_QUESTIONS]
    rows.sort(key=lambda row: int(row["id"][1:]) if str(row["id"])[1:].isdigit() else 999)
    return rows


def question_topics(conn, rows):
    if has_table(conn, "qset_topic") and has_table(conn, "qset_question"):
        topics = [dict(row) for row in conn.execute("SELECT * FROM qset_topic ORDER BY position, key")]
        for topic in topics:
            topic["laws"] = json.loads(topic.get("laws") or "[]")
        membership = dict(conn.execute("SELECT question_id, topic FROM qset_question"))
    else:
        topics, membership = [], {}
        bands = [("company", "公司与外商投资", "公司设立、治理、出资、清算与外商投资准入。", "q1", "q51", MATRIX_LAWS), *TOPIC_MATRIX]
        for position, (key, title, lede, start, stop, laws) in enumerate(bands):
            topics.append({"key": key, "title": title, "position": position, "lede": lede, "laws": laws})
            membership.update((f"q{n}", key) for n in range(int(start[1:]), int(stop[1:]) + 1))
    known = {topic["key"] for topic in topics}
    for row in rows:
        key = membership.get(row["id"]) or "unclassified"
        membership[row["id"]] = key
        if key not in known:
            topics.append({"key": key, "title": "其他研究问题", "position": len(topics)})
            known.add(key)
    return topics, membership


def questions(conn) -> list:
    return ordered_questions(conn)


def findings(conn, question_id: str, jurisdiction: str, mode: str) -> list:
    status = "f.status = 'accepted'" if mode == "read" else "f.status != 'rejected'"
    return list(conn.execute(
        f"""SELECT f.*, p.number_label, p.number, p.body, p.body_sha256, i.id AS instrument_id,
                   i.title AS law_title, i.jurisdiction, i.in_force_label, i.limitation
            FROM finding f
            LEFT JOIN provision p ON p.id = f.provision_id
            LEFT JOIN instrument i ON i.id = p.instrument_id
            WHERE f.question_id = ? AND f.jurisdiction = ? AND {status}
              AND i.jurisdiction = f.jurisdiction
            ORDER BY p.number, f.id""",
        (question_id, jurisdiction),
    ).fetchall())


def cell_states(conn) -> dict:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'cell_state'").fetchone() is None:
        return {}
    return {(row["question_id"], row["jurisdiction"]): row
            for row in conn.execute("SELECT * FROM cell_state")}


def gap_text(conn, question_id: str, jurisdiction: str, rows: list, mode: str) -> str:
    if rows:
        return ""
    state = cell_states(conn).get((question_id, jurisdiction))
    if state is not None and state["state"] != "有摘录":
        text = cell_label(state['state'])[1]
        return text or ui('该问题尚无可用摘录。', 'No usable excerpts for this question.')
    waiting = conn.execute(
        """SELECT COUNT(*) AS n FROM finding
           WHERE question_id = ? AND jurisdiction = ? AND status = 'draft'""",
        (question_id, jurisdiction),
    ).fetchone()["n"]
    if mode == "read" and waiting:
        return ui('已形成摘录，尚未完成人工审定。', 'Excerpts exist but have not passed human review.')
    row = conn.execute(
        "SELECT kind FROM gap WHERE question_id = ? AND jurisdiction = ?",
        (question_id, jurisdiction),
    ).fetchone()
    fallback = ui('现行文本中未检索到与该问题直接对应的原文。', 'No source passage directly matching this question was found in the available text.')
    if row is None:
        done = conn.execute(
            "SELECT status FROM job WHERE question_id = ? AND side = ?",
            (question_id, jurisdiction),
        ).fetchone()
        if done is None:
            return ui('该法域尚未按此问题检索。', 'This jurisdiction has not been searched for this question.')
        return fallback
    if UI_REQUEST.get():
        return {
            'not_in_candidates': 'No candidate provision was found. Relevant rules may still exist.',
            'no_verified_quote': 'No excerpt could be verified against the original text. Relevant rules may still exist.',
        }.get(row['kind'], fallback)
    return GAP.get(row['kind'], fallback)


def badge(status: str) -> str:
    label = STATUS.get(status, status or "")
    return f'<span class="badge {esc(status)}">{esc(label)}</span>'


def decision_forms(action_base: str, accept: str, reject: str) -> str:
    session = REVIEW_CONTEXT.get()
    if not review_enabled() or not session:
        return ""
    hidden = (f'<input type="hidden" name="csrf" value="{esc(session["csrf"])}">'
              '<input type="hidden" name="expected_status" value="draft">')
    return (
        '<div class="actions">'
        f'<form method="post" action="{esc(action_base)}/accept">{hidden}<button>{esc(accept)}</button></form>'
        f'<form class="reject" method="post" action="{esc(action_base)}/reject">{hidden}'
        '<label>排除事由 <input name="reason" maxlength="2000" placeholder="说明排除理由" required></label>'
        f'<button>{esc(reject)}</button></form></div>'
    )


def finding_block(row, mode: str, query: dict | None = None, back: str = "") -> str:
    if mode == "read" and row["status"] != "accepted":
        return ""
    if mode != "review" and not quote_source_valid(row):
        return f'<p class="source-note">{ui("引文坐标、正文哈希或摘录内容未通过核对，可能引文与原文不一致；暂不展示该摘录及派生说明。", "The quote location, body hash, or text did not match the source check. The excerpt and its annotation are hidden.")}</p>'
    actions = ""
    mark = badge(row["status"]) if mode == "review" else ""
    if mode == "review" and row["status"] == "draft":
        actions = decision_forms(f'/finding/{row["id"]}', "审定通过", "排除")
        mark = badge(row["status"])
    law = LAW_FACE.get(row["instrument_id"] or "", "")
    law_html = f'<span class="lawtag">{esc(law)}</span>' if law else ""
    gloss = ""
    face = gloss_face(row["gloss_zh"])
    if face:
        gloss = f'<div class="evidence-explanation"><p class="gloss">{esc(face)}</p></div>'
    got = dict(query or {})
    got["question_id"] = [row["question_id"]]
    href = provision_href(row["provision_id"], mode, got, row["quote_start"], row["quote_end"], back)
    return (
        '<article class="card">'
        f'<div class="who"><a href="{esc(href)}">{esc(row["number_label"])}{law_html}</a>{mark}</div>'
        f"{gloss}"
        f'<div class="quote">{esc(row["quote"])}</div>{source_notice(row, mode)}'
        f'<div class="evidence-actions"><a href="{esc(href)}">{ui("查看原文与出处", "View original text and source")} ↗</a>{evidence_button(row, finding=True)}</div>{actions}</article>'
    )


def quote_source_valid(row) -> bool:
    body, start, end = row["body"], row["quote_start"], row["quote_end"]
    return (isinstance(body, str) and type(start) is int and type(end) is int
            and 0 <= start < end <= len(body)
            and body[start:end] == row["quote"]
            and hashlib.sha256(body.encode("utf-8")).hexdigest() == row["body_sha256"])


def comparison_dependency_problem(conn, comparison, question_id: str, accepted_only: bool = False) -> str:
    try:
        dependencies = json.loads(comparison["finding_ids"])
    except (TypeError, ValueError):
        dependencies = []
    if not isinstance(dependencies, list) or not dependencies:
        return "既有对照说明未登记摘录依赖，暂不展示；需重新标注并审校后恢复。"
    if any(type(fid) is not int or not -(2 ** 63) <= fid < 2 ** 63 for fid in dependencies) or len(set(dependencies)) != len(dependencies):
        return "对照说明的摘录依赖格式有误，暂不展示。"
    for fid in dependencies:
        row = conn.execute('''SELECT f.*, p.body, p.body_sha256, i.jurisdiction AS source_side
                              FROM finding f JOIN provision p ON p.id=f.provision_id
                              JOIN instrument i ON i.id=p.instrument_id
                              JOIN question q ON q.id=f.question_id WHERE f.id=?''', (fid,)).fetchone()
        if (row is None or row["question_id"] != question_id or row["status"] == "rejected"
                or (accepted_only and row["status"] != "accepted")
                or row["jurisdiction"] != row["source_side"] or not quote_source_valid(row)):
            return "对照说明依赖的摘录缺失、未通过来源核对或不符合当前审核范围，暂不展示。"
    return ""


def verdict_block(conn, comparison, question_id: str, mode: str, kicker: str = "", reviewable: bool = True) -> str:
    if legacy_stale(conn, "comparison", question_id):
        return ""
    if comparison is None or comparison["status"] == "rejected" or (mode == "read" and comparison["status"] != "accepted"):
        if mode == "read":
            return '<p class="empty">该对照结论尚未经人工审定。</p>'
        if mode != "review":
            return ""
        return f'<p class="empty">{ui("尚未形成双边对照结论。", "No comparison finding has been recorded.")}</p>'
    problem = comparison_dependency_problem(conn, comparison, question_id, accepted_only=mode == "read")
    if problem:
        return f'<p class="source-note">{esc(problem)}</p>'
    actions = ""
    mark = badge(comparison["status"]) if mode == "review" else ""
    if reviewable and mode == "review" and comparison["status"] == "draft":
        actions = decision_forms(f"/comparison/{question_id}", "审定通过", "排除")
        mark = badge(comparison["status"])
    kind = comparison["conclusion"] or ""
    return (
        f'<section class="verdict {esc(kind)}">'
        f'<div class="who"><span class="tag {esc(kind)}">{esc(comparison_label(kind, kind))}</span>'
        f'<span class="lawtag">{esc(kicker)}</span>{mark}</div>'
        f'<p class="note">{esc(comparison["note_zh"])}</p>{actions}</section>'
    )


def aspect_block(conn, question_id: str, mode: str) -> str:
    if legacy_stale(conn, "aspect", question_id):
        return ""
    if mode == "read":
        rows = conn.execute(
            """SELECT dimension, note_zh, status FROM aspect
               WHERE question_id = ? AND status = 'accepted' AND dimension IN ('common', 'difference', 'boundary')""",
            (question_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT dimension, note_zh, status FROM aspect
               WHERE question_id = ? AND status != 'rejected' AND dimension IN ('common', 'difference', 'boundary')""",
            (question_id,),
        ).fetchall()
    by_dim = {row["dimension"]: row["note_zh"] for row in rows}
    states = {row["dimension"]: row["status"] for row in rows}
    cards = []
    for key in FACE_ORDER:
        note = (by_dim.get(key) or "").strip()
        if not note:
            continue
        cards.append(
            f'<article><h3>{FACE_LABEL[key]} {badge(states[key]) if mode == "review" else ""}</h3><p>{esc(note)}</p></article>'
        )
    if not cards:
        return ""
    return (
        f'<div class="aspects">{"".join(cards)}</div>'
    )


def question_base(mode: str, question_id: str) -> str:
    if mode == "review":
        return f"/review/q/{question_id}"
    if mode == "read":
        return f"/read/q/{question_id}"
    return f"/q/{question_id}"


def chosen_pair(query: dict | None) -> tuple[str, str]:
    allowed = {code for code, _name in PLACE}
    got = query or {}
    if "a" not in got and "b" not in got:
        return "cn", "vn"
    a = (got.get("a") or [""])[0]
    b = (got.get("b") or [""])[0]
    if a not in allowed:
        a = ""
    if b not in allowed or b == a:
        b = ""
    if not a and b:
        a, b = b, ""
    return a, b


def pick_href(base: str, a: str, b: str, code: str, query: dict | None = None) -> str:
    if code == a:
        left, right = b, ""
    elif code == b:
        left, right = a, ""
    elif not a:
        left, right = code, b
    elif not b:
        left, right = a, code
    else:
        left, right = a, code
    params = context_params(query)
    params.update(a=left, b=right)
    return f"{base}?{urlencode(params)}"


def country_slices(note: str) -> dict[str, str]:
    if not note:
        return {}
    marks = []
    for _code, name in PLACE:
        start = 0
        while True:
            idx = note.find(name, start)
            if idx < 0:
                break
            marks.append((idx, name))
            start = idx + len(name)
    marks.sort()
    found = {}
    for index, (idx, name) in enumerate(marks):
        if name in found:
            continue
        end = len(note)
        for later_idx, later_name in marks[index + 1:]:
            if later_name != name:
                end = later_idx
                break
        chunk = note[idx + len(name):end].strip().lstrip("：:，,；;、 ")
        parts = re.split(r"(?<=[。；])", chunk)
        text = "".join(part for part in parts if part.strip() and not part.strip().startswith("各国")).strip(" ；;。")
        if text:
            found[name] = text
    return found


def pair_box(conn, question_id: str, mode: str, shown: list[str]) -> str:
    if legacy_stale(conn, "country_note", question_id):
        return ""
    if len(shown) < 2:
        return '<p class="empty">请再选择一个法域，以并列查阅原文。</p>'
    clause = "status = 'accepted'" if mode == "read" else "status != 'rejected'"
    wide = conn.execute(
        f"SELECT note_zh, status FROM country_note WHERE question_id = ? AND {clause}", (question_id,)
    ).fetchone()
    slices = country_slices(wide["note_zh"] if wide else "")
    lines = []
    for code in shown:
        name = PLACE_NAME[code]
        text = slices.get(name, "")
        rows = findings(conn, question_id, code, mode)
        if text and rows and re.search(r"没有对上|没有.*原句|没有.*摘录|未找到|没有.*材料|未能.*(?:原句|摘录)", text):
            text = "既有笔记否认材料，但当前已有摘录，笔记已标为待复核；请以下方原文为研究材料。"
        if not text:
            text = gloss_face((rows[0]["gloss_zh"] if rows else "") or "")
        text = gloss_face(text)
        if not text:
            text = gap_text(conn, question_id, code, [], mode)
        lines.append(f'<p class="note">{esc(place_label(code))}{ui("：", ": ")}{esc(text)}</p>')
    label = " × ".join(place_label(code) for code in shown)
    actions = ""
    if mode == "review" and wide is not None and wide["status"] == "draft":
        actions = ('<details><summary>核对国家笔记全文</summary>'
                   f'<div class="quote">{esc(wide["note_zh"])}</div></details>'
                   + decision_forms(f"/country_note/{question_id}", "审定国家笔记", "排除国家笔记"))
    return (
        '<section class="verdict pairbox">'
        f'<div class="who"><span class="lawtag">{esc(label)} · {ui("既有分国资料摘要（非双边结论）", "Existing summaries by jurisdiction (not a comparison finding)")}</span>{badge(wide["status"]) if wide and mode == "review" else ""}</div>'
        f'<details class="evidence-note"><summary>{ui("展开分国笔记（须与下方原文核对）", "Open jurisdiction notes (check against the sources below)")}</summary>'
        f'<p class="source-note">{ui("此笔记为既有派生材料，不是本次原文匹配结果；内容可能与后续摘录不一致，请逐条核对原文。", "These notes were prepared earlier and may not match later excerpts. Verify each item against its source.")}</p>'
        f'{"".join(lines)}</details>{actions}</section>'
    )


def pair_picker(base: str, a: str, b: str, query: dict | None = None) -> str:
    def options(selected):
        return f'<option value="">{ui("不选择", "None")}</option>' + ''.join(
            f'<option value="{code}"{" selected" if code == selected else ""}>{esc(place_label(code, name))}</option>' for code, name in PLACE)
    hidden = ''.join(f'<input type="hidden" name="{key}" value="{esc(value)}">'
                     for key, value in context_params(query).items() if key not in ("a", "b"))
    return (f'<form class="compare-scope" method="get" action="{esc(base)}" aria-label="{ui("对照法域", "Comparison jurisdictions")}">{hidden}'
            f'<label>{ui("法域一", "Jurisdiction A")}<select name="a">{options(a)}</select></label><span class="scope-versus" aria-hidden="true">{ui("与", "vs.")}</span>'
            f'<label>{ui("法域二", "Jurisdiction B")}<select name="b">{options(b)}</select></label><button type="submit">{ui("切换对照", "Switch jurisdictions")}</button></form>')


def question_sentence(question) -> str:
    full = (question["text"] or "").strip()
    if not full or full == qtitle(question):
        return ""
    return f'<p class="lede">{esc(full)}</p>'


def summary_overview_cell(conn, question_id: str, code: str, mode: str, query: dict | None, back: str) -> str:
    summary = load_summary(conn, question_id, code, accepted_only=mode == "read")
    if summary is None:
        return f'<td class="summary-cell">{ui("暂无可用综合概括", "No overview available")}</td>'
    claims = []
    for claim in summary["claims"]:
        sources = {}
        context = dict(query or {}) | {"question_id": [question_id]}
        for key in claim["evidence"]:
            proof = summary["evidence"][key]
            href = provision_href(proof["provision_id"], mode, context, proof["start"], proof["end"], back)
            label = f'{esc(proof["law"])} · {esc(proof["article"])}'
            sources.setdefault(label, {})[href] = None
        links = []
        for label, targets in sources.items():
            for index, href in enumerate(targets, 1):
                suffix = f"（片段 {index}）" if len(targets) > 1 else ""
                links.append(f'<a href="{esc(href)}">{label}{suffix}</a>')
        claims.append(f'<li><b>{esc(claim["dimension"])} · {esc(claim["subject"])}</b><p>{esc(claim["text"])}</p>'
                      f'<div class="summary-sources">{"".join(links)}</div></li>')
    gaps = summary.get("limitations", [])
    limited = f'<p class="summary-limit">{ui("材料边界：", "Limits of the material: ")}' + esc("；".join(gaps)) + '</p>' if gaps else ''
    details = (f'<details><summary>{ui("规则与依据", "Rules and sources")} · {len(claims)} 项</summary><ul>{"".join(claims)}</ul>{limited}</details>') if claims else ''
    return f'<td class="summary-cell"><p>{esc(summary["overall"])}</p>{details}</td>'


def question_overview(conn, question_id: str, mode: str, query: dict | None = None) -> str:
    left, right = chosen_pair(query)
    summaries = has_table(conn, "research_summary") and mode != "read"
    rows = []
    for code, name in PLACE:
        stored = findings(conn, question_id, code, mode)
        valid = [row for row in stored if quote_source_valid(row)]
        laws = {}
        for row in valid:
            laws[row["instrument_id"]] = LAW_FACE.get(row["instrument_id"], row["law_title"])
        source_params = context_params(query)
        source_params.update(a=left, b=right)
        source_params["return"] = question_base(mode, question_id) + "?" + urlencode(source_params)
        law_links = " · ".join(f'<a href="{esc(("/read/law/" if mode == "read" else "/law/") + route_id(law_id) + "?" + urlencode(source_params))}">{esc(title)}</a>'
                               for law_id, title in laws.items())
        if valid:
            material = f'<strong>{len(valid)}</strong> {ui("条摘录", "excerpts")}'
        elif stored:
            material = f'{ui("来源核对未通过", "Source check failed")}'
        else:
            material = esc(gap_text(conn, question_id, code, [], mode))
        params = context_params(query)
        params.update(a=left if left and left != code else code, b=code if left and left != code else right)
        href = question_base(mode, question_id) + "?" + urlencode(params) + "#comparison-materials"
        selected = code in (left, right)
        overview = summary_overview_cell(conn, question_id, code, mode, query, source_params["return"]) if summaries else ""
        rows.append(f'<tr class="{"selected" if selected else ""}"><th scope="row"><span class="realm-code">{code.upper()}</span>{esc(place_label(code, name))}</th>'
                    f'{overview}<td data-label="{ui("法律依据", "Source laws")}">{law_links or "—"}</td><td data-label="{ui("收录材料", "Available materials")}">{material}</td>'
                    f'<td><a class="overview-open" href="{esc(href)}">{ui("查看材料", "View materials") if selected else ui("加入对照", "Add to comparison")} <span aria-hidden="true">↗</span></a></td></tr>')
    title = f"{ui('全法域对照总览', 'Comparison overview')}" if summaries else f"{ui('全法域材料总览', 'Materials across jurisdictions')}"
    column = f"<th>{ui('综合概括', 'Overview')}</th>" if summaries else ""
    note = f"{ui('7 个法域 · 综合概括基于现有材料', '7 jurisdictions · Overviews reflect available material')}" if summaries else f"{ui('7 个法域 · 按同一问题查阅', '7 jurisdictions · Materials for this question')}"
    return ('<section class="question-overview" aria-labelledby="overview-title"><div class="section-heading">'
            f'<h2 id="overview-title">{title}</h2><span>{note}</span></div>'
            f'<div class="overview-scroll"><table class="overview-table"><thead><tr><th>{ui("法域", "Jurisdiction")}</th>{column}<th>{ui("法律依据", "Source laws")}</th><th>{ui("收录材料", "Available materials")}</th><th><span class="sr-only">{ui("操作", "Actions")}</span></th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div></section>')


def question_page(conn, question_id: str, mode: str, query: dict | None = None) -> bytes:
    question = conn.execute("SELECT * FROM question WHERE id = ?", (question_id,)).fetchone()
    if question is None:
        return missing(f"{ui('该问题', 'Question')}")
    number = question_number(question_id)
    left, right = chosen_pair(query)
    shown = [code for code in (left, right) if code]
    cells = []
    params = context_params(query)
    params.update(a=left, b=right)
    back = question_base(mode, question_id) + "?" + urlencode(params)
    for jurisdiction in shown:
        heading = place_label(jurisdiction)
        rows = findings(conn, question_id, jurisdiction, mode)
        inner = "".join(finding_block(row, mode, query or {"a": [left], "b": [right]}, back) for row in rows) or f'<p class="empty">{esc(gap_text(conn, question_id, jurisdiction, rows, mode))}</p>'
        count = sum(quote_source_valid(row) for row in rows)
        cells.append(f'<section class="comparison-column" aria-label="{esc(heading)}{ui("材料", " materials")}"><h2 class="colhead"><span class="country-heading"><b class="realm-code">{jurisdiction.upper()}</b>{heading}</span><span>{count} {ui("条摘录", "excerpts")}</span></h2>{inner}</section>')
    kicker = f"{ui('问题', 'Question')} {number}" if number else ""
    body = (
        '<section class="question-heading"><div>'
        f'<p class="kicker">{esc(kicker)} / {ui("商事法律对照", "Business law comparison")}</p>'
        f'<h1>{esc(qtitle(question))}</h1></div>'
        f'{pair_picker(question_base(mode, question_id), left, right, query)}</section>'
        + (f'<p class="empty">{ui("请选择至少一个支持的问题法域；未支持的法域可在工作台浏览原文。", "Select at least one supported jurisdiction. Browse the source library for other jurisdictions.")}</p>' if not shown else '')
        + f'<section id="question-background" class="question-context">{question_sentence(question)}</section>'
        + question_overview(conn, question_id, mode, query)
        + f'<div class="section-heading materials-heading" id="comparison-materials"><h2>{ui("条文对照", "Compare provisions")}</h2><a href="#question-background">{ui("问题说明", "Research question")}</a></div>'
        f'<div class="board">{"".join(cells)}</div>'
        f'<details class="comparison-notes"><summary>{ui("既有对照笔记", "Existing comparison notes")}</summary>'
        f'{pair_box(conn, question_id, mode, shown)}'
        f'{verdict_block(conn, conn.execute("SELECT * FROM comparison WHERE question_id = ?", (question_id,)).fetchone(), question_id, mode, "既有结论的范围须与所选法域核对") if shown == ["cn", "vn"] else ""}'
        f'{aspect_block(conn, question_id, mode) if shown == ["cn", "vn"] else ""}</details>'
    )
    current = {"read": "read", "review": "review"}.get(mode, "show")
    home = {"read": "/read", "review": "/review"}.get(mode, "/workspace")
    target = safe_return(((query or {}).get("return") or [home])[0], home)
    if urlparse(target).path == "/workspace":
        back_params = parse_qs(urlparse(target).query, keep_blank_values=True)
        target = "/workspace?" + urlencode({key: value[0] for key, value in back_params.items()} | {"a": left, "b": right})
    label = f"{ui('返回检索结果', 'Back to search results')}" if urlparse(target).path in ("/search", "/read/search") else f"{ui('返回问题目录', 'Back to question catalog')}"
    return page(qtitle(question), research_context_container(body, research_context(query)),
                current=current, mode=mode, back=(target, label), search_text=(params.get("q") or ""), search_query=query)


def comparison_map(conn) -> dict:
    return {
        row["question_id"]: row
        for row in conn.execute("SELECT question_id, conclusion, note_zh, status FROM comparison WHERE status != 'rejected'")
    }


def country_columns(law_ids) -> list[tuple[str, str, list[str]]]:
    grouped = []
    for code, name in PLACE:
        laws = [law_id for law_id in law_ids if law_id.split("-", 1)[0] == code]
        grouped.append((code, name, laws))
    return grouped


def chapter_table(anchor, title, lede, questions, law_ids, law_names, comps, counts, searched, back: str,
                  notes: dict | None = None, states: dict | None = None) -> str:
    if not questions:
        return ""
    notes = notes or {}
    bindings = {}
    laws = dict.fromkeys(law_ids)
    for question in questions:
        attached = set()
        for side in PLACE_NAME:
            column = f"{side}_instruments"
            if column in question.keys():
                ids = json.loads(question[column] or "[]")
                attached.update(ids)
                laws.update(dict.fromkeys(ids))
        bindings[question["id"]] = attached
    countries = country_columns(laws)
    head = []
    for _code, name, laws in countries:
        idle = "" if laws else " idle"
        if laws:
            names = " · ".join(law_names.get(law_id, law_id) for law_id in laws)
        else:
            names = f"{ui('不在本题', 'Not in this topic')}"
        head.append(
            f'<th class="{idle.strip()}"><span>{esc(name)}</span><span class="laws">{esc(names)}</span></th>'
        )
    rows = []
    left, right = chosen_pair(parse_qs(urlparse(back).query, keep_blank_values=True))
    for question in questions:
        base = "/q/" + route_id(question["id"]) + "?"
        question_href = base + urlencode({"a": left, "b": right, "return": back})
        comp = comps.get(question["id"])
        note = notes.get(question["id"])
        kind = ""
        from_note = False
        if comp is not None and comp["conclusion"] in LABEL:
            kind = comp["conclusion"]
        elif note is not None and note["conclusion"] in LABEL and note["status"] != "rejected":
            kind = note["conclusion"]
            from_note = True
        attached = bindings[question["id"]]
        cells = []
        for code, _name, laws in countries:
            used = [law_id for law_id in laws if law_id in attached]
            state = states.get((question["id"], code)) if states else None
            count = sum(counts.get((question["id"], law_id), 0) for law_id in used)
            if state is not None and state["state"] == "有摘录" and not count:
                count = state["findings"]
            pair = {"a": "cn", "b": code} if code != "cn" else {"a": "cn", "b": "vn"}
            href = esc(base + urlencode(pair | {"return": back}))
            cell = f'<td data-label="{esc(_name)}"'
            if not laws:
                tooltip = ui('这一主题尚未收录该法域的对应法律，并不表示该法域没有相关规定', 'This collection has no source for this topic and jurisdiction. Relevant rules may still exist.')
                cells.append(cell + f' class="blank idle" title="{tooltip}">—</td>')
            elif state is not None and state["state"] != "有摘录":
                label, help_text = cell_label(state['state'])
                cls = "blank idle" if state["state"] in ("不适用", "已停用") else "blank" if state["state"] != "文本未入库" else "pending"
                cells.append(cell + f' class="{cls}" title="{esc(help_text or state["note"])}">{esc(label)}</td>')
            elif not used:
                cells.append(cell + f' class="blank" title="{ui("这一问不对照该法域", "This question does not compare this jurisdiction.")}">—</td>')
            elif count:
                cells.append(cell + f'><a href="{href}" aria-label="{esc(_name)} · {esc(qtitle(question))} · {count} {ui("条摘录", "excerpts")}" title="{ui("查阅该问题", "View this question")}">{count}</a></td>')
            elif (question["id"], code) in searched:
                tooltip = ui('已检索，当前收录文本中未检索到直接对应的原文；不代表该法域没有规定', 'No direct match in the collection. Relevant rules may still exist.')
                cells.append(cell + f' class="blank" title="{tooltip}">{ui("未命中", "No match")}</td>')
            else:
                tooltip = ui('该问题尚无可用摘录；未据此推断作业失败', 'No usable excerpts yet. This does not indicate that the search failed.')
                cells.append(cell + f' class="pending" title="{tooltip}">{ui("待补材料", "Materials pending")}</td>')
        note_title = f' title="{ui("来自既有分国笔记", "From existing jurisdiction notes")}"' if from_note else ""
        rows.append(
            f'<tr data-question="{esc(qtitle(question))}">'
            f'<th><a href="{esc(question_href)}">'
            f'<span class="qnum">{question_number(question["id"])}</span>{esc(qtitle(question))}</a></th>'
            f'<td><span class="tag {esc(kind)}"{note_title}>{esc(comparison_label(kind, ui("待形成", "Pending")))}</span>'
            '</td>'
            + "".join(cells)
            + "</tr>"
        )
    return (
        f'<section class="chapter" id="sec-{esc(anchor)}">'
        '<div class="chapter-head">'
        f"<h3>{esc(title)}<span class=\"count\">{len(questions)}</span></h3>"
        f'<label class="idle-row"><input type="checkbox" data-idle>{ui("显示未收录的法域", "Show jurisdictions not in the collection")}</label>'
        "</div>"
        f'<p class="lede">{esc(lede)}</p>'
        f'<div class="matrix-wrap" tabindex="0" role="region" aria-label="{esc(title)}{ui("法域材料覆盖表", " coverage table")}"><table class="matrix"><thead><tr>'
        f"<th>{ui('研究问题', 'Research question')}</th><th>{ui('对照材料状态', 'Comparison material status')}</th>"
        f"{''.join(head)}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        "</section>"
    )


def mark_badge(code: str) -> str:
    label = MARK_CODE.get(code, (code or "?").upper()[:2])
    color = MARK_COLOR.get(code, "#1a1a19")
    return f'<i class="mark" style="--ring:{color}">{esc(label)}</i>'


def one_finding(conn, question_id: str, side: str):
    return conn.execute(
        """SELECT f.quote, f.provision_id, p.number_label
           FROM finding f JOIN provision p ON p.id = f.provision_id
           WHERE f.question_id = ? AND f.jurisdiction = ? AND f.status != 'rejected'
             AND f.quote IS NOT NULL
           ORDER BY f.id LIMIT 1""",
        (question_id, side),
    ).fetchone()


def law_card(row) -> str:
    articles = int(row["articles"])
    face = LAW_FACE.get(row["id"], row["title"])
    official = row["title"] or ""
    plain = official.replace("中华人民共和国", "")
    sub = "" if plain == face or official == face else official
    extra = f'<span>{esc(sub)}</span>' if sub else ""
    return (
        f'<a class="law" href="/law/{esc(row["id"])}">'
        f'{mark_badge(row["jurisdiction"])}'
        f"<b>{esc(face)}</b>{extra}"
        f"<span>{articles} 条</span></a>"
    )


def home(conn, mode: str, query: dict | None = None) -> bytes:
    if mode == "review":
        return review_home(conn)
    if mode == "read":
        return read_home(conn)
    got = query or {}
    left, right = chosen_pair(got)
    selected = [code for code in (left, right) if code]
    by_id = {row["id"]: row for row in ordered_questions(conn)}
    comps = comparison_map(conn)
    notes = {row["question_id"]: row for row in conn.execute("SELECT question_id, conclusion, status FROM country_note")}
    counts = {(row["question_id"], row["instrument_id"]): row["n"] for row in conn.execute(
        "SELECT f.question_id, p.instrument_id, count(DISTINCT f.provision_id) AS n "
        "FROM finding f JOIN provision p ON p.id = f.provision_id WHERE f.status != 'rejected' "
        "GROUP BY f.question_id, p.instrument_id")}
    side_counts = {(row["question_id"], row["jurisdiction"]): row["n"] for row in conn.execute(
        "SELECT question_id, jurisdiction, count(DISTINCT provision_id) AS n FROM finding "
        "WHERE status != 'rejected' AND provision_id IS NOT NULL GROUP BY question_id, jurisdiction")}
    searched = {(row["question_id"], row["jurisdiction"]) for row in conn.execute(
        "SELECT question_id, jurisdiction FROM finding UNION SELECT question_id, jurisdiction FROM gap")}
    states = cell_states(conn)
    if CATALOG is not None:
        chapters = CATALOG(by_id)
    else:
        topics, membership = question_topics(conn, by_id.values())
        chapters = []
        for item in topics:
            key = item["key"]
            picked = [row for row in by_id.values() if membership[row["id"]] == key]
            chapters.append((key, item["title"], item.get("lede") or "", picked, item.get("laws", ())))
    chapters = [(key, *(TOPICS_EN.get(key, (title, lede)) if UI_REQUEST.get() else (title, lede)), picked, laws)
                for key, title, lede, picked, laws in chapters if picked]
    topic = (got.get("topic") or [chapters[0][0] if chapters else ""])[0]
    if topic not in {chapter[0] for chapter in chapters}:
        topic = chapters[0][0] if chapters else ""
    term = (got.get("term") or [""])[0]
    params = {"a": left, "b": right}
    options = lambda value: f'<option value="">{ui("不选择", "None")}</option>' + ''.join(
        f'<option value="{code}"{" selected" if code == value else ""}>{esc(place_label(code, name))}</option>' for code, name in PLACE)
    scope_form = (f'<form class="compare-scope" action="/workspace" method="get" aria-label="{ui("选择对照法域", "Select jurisdictions to compare")}">'
                  f'<label>{ui("法域一", "Jurisdiction A")}<select name="a">{options(left)}</select></label>'
                  f'<span class="scope-versus" aria-hidden="true">{ui("与", "vs.")}</span>'
                  f'<label>{ui("法域二", "Jurisdiction B")}<select name="b">{options(right)}</select></label>'
                  f'<input type="hidden" name="topic" value="{esc(topic)}">'
                  f'<input type="hidden" name="term" value="{esc(term)}">'
                  f'<button type="submit">{ui("更新对照", "Update comparison")}</button></form>')
    theme_options = ''.join(f'<option value="{esc(key)}">{esc(title)} · {len(picked)} {ui("题", "questions")}</option>'
                            for key, title, _, picked, _ in chapters)
    jumps, chapter_html = [], []
    law_names = dict(conn.execute("SELECT id, title FROM instrument")) | LAW_FACE
    total = sum(len(chapter[3]) for chapter in chapters)
    for key, title, lede, picked, law_ids in chapters:
        jumps.append(f'<button type="button" class="{"on" if key == topic else ""}" data-key="{esc(key)}" '
                     f'aria-controls="sec-{esc(key)}" aria-pressed="{"true" if key == topic else "false"}">'
                     f'{esc(title)}<span class="count">{len(picked)}</span></button>')
        cards = []
        back = "/workspace?" + urlencode(dict(params, topic=key, term=term))
        for question in picked:
            href = "/q/" + route_id(question["id"]) + "?" + urlencode(params | {"return": back})
            material = []
            for code in selected:
                count = side_counts.get((question["id"], code), 0)
                state = states.get((question["id"], code))
                label = f"{count} {ui('条摘录', 'excerpts')}" if count else cell_label(state['state'] if state else '')[0]
                material.append(f'<span class="material-state{" available" if count else ""}">{esc(place_label(code))}<b>{esc(label)}</b></span>')
            cards.append(f'<a class="question-card" data-question="{esc(qtitle(question))}" href="{esc(href)}">'
                         f'<span class="qnum">{question_number(question["id"])}</span><span class="question-card-body">'
                         f'<strong>{esc(qtitle(question))}</strong><span class="question-materials">{"".join(material)}</span></span>'
                         f'<span class="question-open">{ui("查看对照", "Open comparison")} <span aria-hidden="true">↗</span></span></a>')
        matrix = chapter_table("coverage-" + key, title, lede, picked, law_ids, law_names, comps, counts, searched,
                               back, notes, states)
        chapter_html.append(f'<section class="catalog-chapter" id="sec-{esc(key)}"><h3>{esc(title)}</h3>'
                            f'<p class="lede">{esc(lede)}</p><div class="question-cards">{"".join(cards)}</div>'
                            f'<details class="coverage-details"><summary>{ui("查看全部法域的材料覆盖", "View coverage across all jurisdictions")}</summary>' + matrix + '</details></section>')
    body = (f'<section class="workspace-intro"><div><p class="kicker">{ui("商事法律 · 跨法域对照", "BUSINESS LAW / CROSS-JURISDICTION COMPARISON")}</p>'
            f'<h1>{ui("同一个问题，看清不同法域的规定。", "Compare how jurisdictions handle the same question.")}</h1>'
            f'<p class="lede">{ui("选法域、找问题，并列查阅条文与中文说明。每条摘录都能回到原文。", "Choose jurisdictions and a question to read provisions and Chinese annotations side by side. Every excerpt links to its source.")}</p></div>'
            f'<a class="skill-entry" href="/guide/agents"><span>{ui("面向研究者与 Agent", "For researchers and agents")}</span><b>{ui("Skill 接入文档", "Skill setup guide")} ↗</b></a></section>'
            f'<section class="workspace-controls" aria-label="{ui("对照范围与检索", "Comparison scope and search")}">' + scope_form +
            f'<p class="scope-note">{ui("7 个问题法域 · 更多资料见", "Compare 7 jurisdictions. For more materials, open the ")}<a href="/library">{ui("法规原文", "Source library")}</a></p>'
            f'<details class="custom-search" open><summary>{ui("从你的商事问题开始", "Start with a business law question")}</summary>'
            + task_form(query={"a": [left], "b": [right]}) + '</details></section>'
            f'<section class="compare" id="question-catalog"><div class="catalog-heading"><div><h2>{ui("研究问题目录", "Research question catalog")}</h2>'
            f'<p class="count">{ui("共 ", "")}{total}{ui(" 个研究问题", " research questions")} · {ui("按主题浏览，或输入关键词筛选", "browse by topic or filter by keyword")}</p></div>'
            f'<label class="catalog-filter" for="catalog-keywords"><span class="sr-only">{ui("查找研究问题", "Find research questions")}</span>'
            f'<input id="catalog-keywords" type="search" value="{esc(term)}" placeholder="{ui("筛选问题：股东、专利、住所…", "Filter by Chinese keyword, e.g. 股东")}" aria-describedby="catalog-status"></label></div>'
            f'<div class="catalog-layout" data-topic="{esc(topic)}">'
            f'<label class="catalog-theme" for="catalog-theme">{ui("浏览主题", "Browse topics")}<select id="catalog-theme">{theme_options}</select></label>'
            f'<div class="jumps" aria-label="{ui("研究主题", "Research topics")}">{"".join(jumps)}</div>'
            '<div class="catalog-content"><p class="count" id="catalog-status" role="status" aria-live="polite"></p>'
            f'<noscript><p>{ui("当前展示全部主题；可使用浏览器页内查找。", "All topics are shown. Use your browser’s Find command to filter the page.")}</p></noscript>'
            + ("".join(chapter_html) if chapters else f'<p class="empty">{ui("暂未收录研究问题，可前往", "No research questions in this collection yet. Browse the ")}<a href="/library">{ui("法规原文", "source library")}</a>{ui("查找。", ".")}</p>')
            + '</div></div></section>'
            f'<p class="foot">{ui("数量表示已整理的原文条款，不是完整法律答案；待补、未命中或未通过核对，不代表该法域没有规定。", "Counts reflect the source provisions in the collection. Missing or unverified material does not mean a jurisdiction has no relevant rule.")}</p>'
            "<script>(function(){"
            "var buttons=document.querySelectorAll('.jumps button');var chapters=document.querySelectorAll('.catalog-chapter');"
            "var filter=document.getElementById('catalog-keywords');var status=document.getElementById('catalog-status');"
            "var layout=document.querySelector('.catalog-layout');var selected=layout.dataset.topic;layout.classList.toggle('js-ready',true);"
            "var theme=document.getElementById('catalog-theme');"
            "var scope=document.querySelector('.compare-scope'),task=document.querySelector('.task-form');"
            "function syncScope(){var names=[];['a','b'].forEach(function(key){"
            "var field=scope.elements[key];task.elements[key].value=field.value;"
            "if(field.value)names.push(field.selectedOptions[0].text);});"
            f"task.querySelector('.scope-names').textContent=Array.from(new Set(names)).join('{ui('、', ', ')}')||'{ui('未选择法域', 'No jurisdictions selected')}';}}"
            "scope.addEventListener('change',syncScope);task.addEventListener('submit',syncScope);"
            "function syncBack(link){var u=new URL(link.href);var back=new URL(u.searchParams.get('return'),location.origin);"
            "if(back.searchParams.get('term')===filter.value)return;back.searchParams.set('term',filter.value);"
            "u.searchParams.set('return',back.pathname+back.search);link.href=u.pathname+u.search;}"
            "function apply(){var term=filter.value.trim().toLocaleLowerCase();var count=0;"
            "buttons.forEach(function(b){var on=!term&&b.dataset.key===selected;b.classList.toggle('on',on);b.setAttribute('aria-pressed',String(on));});"
            "chapters.forEach(function(c){var matches=0;c.querySelectorAll('.question-card').forEach(function(row){"
            "var match=!term||row.dataset.question.toLocaleLowerCase().includes(term);row.hidden=!match;if(match)matches++;"
            "if(match)syncBack(row);});"
            "c.querySelectorAll('tr[data-question]').forEach(function(row){row.hidden=!!term&&!row.dataset.question.toLocaleLowerCase().includes(term);"
            "if(!row.hidden&&(term||c.id==='sec-'+selected))row.querySelectorAll('a').forEach(syncBack);});"
            "c.hidden=term?matches===0:c.id!=='sec-'+selected;if(!c.hidden)count+=matches;});"
            f"status.textContent=term?(count?'{ui('找到 ', 'Found ')}'+count+'{ui(' 个研究问题', ' research questions')}':'{ui('没有匹配的问题，试试更短的关键词，或输入完整问题检索。', 'No matching questions. Try a shorter Chinese keyword or search with your full question.')}'):'{ui('当前主题 ', 'Questions in this topic: ')}'+count+'{ui(' 个问题', ' questions')}';"
            "theme.value=selected;document.querySelector('.compare-scope [name=topic]').value=selected;document.querySelector('.compare-scope [name=term]').value=filter.value;"
            "}buttons.forEach(function(b){b.addEventListener('click',function(){selected=b.dataset.key;filter.value='';apply();});});"
            "theme.addEventListener('change',function(){selected=theme.value;filter.value='';apply();});"
            "filter.addEventListener('input',apply);apply();"
            "document.querySelectorAll('[data-idle]').forEach(function(input){input.addEventListener('change',function(){input.closest('section').querySelector('.matrix-wrap').classList.toggle('show-idle',input.checked);});});"
            "})();</script>")
    return page(f"{ui('问题对照 · ', 'Comparison · ')}" + BRAND, body, current="show")


def library_page(conn) -> bytes:
    laws = conn.execute(
        """SELECT i.id, i.title, i.jurisdiction,
                  count(p.id) AS articles,
                  sum(CASE WHEN d.provision_id IS NOT NULL THEN 1 ELSE 0 END) AS digested
           FROM instrument i
           JOIN provision p ON p.instrument_id = i.id
           LEFT JOIN digest d ON d.provision_id = p.id
           GROUP BY i.id
           ORDER BY i.jurisdiction, i.id"""
    ).fetchall()
    rank = {law_id: index for index, law_id in enumerate(MATRIX_LAWS)}
    laws = sorted(laws, key=lambda row: rank.get(row["id"], 99))
    totals = conn.execute(
        """SELECT
             (SELECT count(*) FROM provision) AS articles,
             (SELECT count(*) FROM digest) AS digests,
             (SELECT count(*) FROM question) AS questions,
             (SELECT count(*) FROM finding WHERE status != 'rejected') AS findings"""
    ).fetchone()
    grouped: dict[str, list] = {}
    for row in laws:
        grouped.setdefault(row["jurisdiction"], []).append(row)
    def tile(code: str) -> str:
        name = place_label(code)
        return (
            f'<a href="/realm/{esc(code)}">{mark_badge(code)}'
            f'<b>{esc(name)}</b><span class="count">{len(grouped[code])} {ui("部", "instruments")}</span></a>'
        )

    seen = set()
    families = []
    for label, codes in FAMILIES:
        picked_codes = [code for code in codes if code in grouped]
        seen.update(picked_codes)
        families.append((label, picked_codes))
    rest = [code for code in grouped if code not in seen]
    if rest and families:
        families[0] = (families[0][0], list(families[0][1]) + rest)
    family_html = []
    for label, picked_codes in families:
        if not picked_codes:
            continue
        family_html.append(
            f"<h3>{esc({"大陆法系": ui("大陆法系", "Civil law"), "英美法系": ui("英美法系", "Common law")}.get(label, label))}</h3>"
            f'<div class="tiles">{"".join(tile(code) for code in picked_codes)}</div>'
        )
    body = (f'<p class="kicker">{ui("SOURCE LIBRARY / 法规资料", "SOURCE LIBRARY")}</p><h1>{ui("法规原文", "Source library")}</h1>'
            f'<p class="lede">{ui("按法域查找法律文件，阅读条文与来源。原文收录范围大于已整理的问题对照范围。", "Browse instruments and provisions by jurisdiction. The source library covers more material than the question catalog.")}</p>'
            f'<div class="library-stats"><span><b>{len(grouped)}</b>{ui(" 个法域", " jurisdictions")}</span><span><b>{len(laws)}</b>{ui(" 份文件", " instruments")}</span>'
            f'<span><b>{totals["articles"]:,}</b>{ui(" 条原文", " source records")}</span></div>'
            f'<form class="library-search raw-form" action="/search" method="get" role="search" aria-label="{ui("法规原文检索", "Search the source library")}">'
            f'<label for="library-keywords">{ui("原文关键词", "Source-language keyword")}</label><input id="library-keywords" name="q" placeholder="例如：董事会、注册资本" required>'
            f'<button type="submit">{ui("检索原文与问题", "Search sources and questions")}</button></form>'
            f'<p class="count">{ui("关键词按原文匹配，不自动翻译；资料版本与现行效力须回到来源核实。", "Search matches original wording without translation. Check the official source for version and current validity.")}</p>'
            f'<section class="statutes"><h2>{ui("选择法域", "Choose a jurisdiction")}</h2>' + ''.join(family_html) + '</section>')
    return page(f"{ui('法规原文 · ', 'Source library · ')}" + BRAND, body, current="library")


def realm_page(conn, code: str) -> bytes:
    name = SHELF_NAME.get(code)
    if name is None:
        return missing(f"{ui('该法域', 'Jurisdiction')}")
    laws = conn.execute(
        """SELECT i.id, i.title, i.jurisdiction,
                  count(p.id) AS articles,
                  sum(CASE WHEN d.provision_id IS NOT NULL THEN 1 ELSE 0 END) AS digested
           FROM instrument i
           JOIN provision p ON p.instrument_id = i.id
           LEFT JOIN digest d ON d.provision_id = p.id
           WHERE i.jurisdiction = ?
           GROUP BY i.id
           ORDER BY i.id""",
        (code,),
    ).fetchall()
    if not laws:
        return page(place_label(code), f"<p>{ui('这一法域还没有收录法律。', 'No laws from this jurisdiction are in the collection yet.')}</p>", current="library", mode="show", back=("/library", f"{ui('返回法规原文', 'Back to source library')}"))
    core = set(MATRIX_LAWS)
    laws = sorted(laws, key=lambda row: (0 if row["id"] in core else 1, row["id"]))
    cards = "".join(law_card(row) for row in laws)
    extra = ""
    case_db = cases_conn()
    case_n = 0
    if case_db is not None:
        try:
            case_n = int(case_db.execute(
                "SELECT count(*) FROM cases WHERE jurisdiction = ?",
                (code,),
            ).fetchone()[0])
        finally:
            case_db.close()
    if code == "cn":
        extra = case_rail()
    elif case_n:
        extra = f'<p class="lede"><a href="/cases?side={esc(code)}">{case_n} 件{ui("商事案例", "business cases")}</a></p>'
    body = (
        f'<p class="kicker">{esc(MARK_CODE.get(code, code.upper()))}</p>'
        f"<h1>{esc(place_label(code))}</h1>"
        f'<p class="lede">{len(laws)} {ui("部", "instruments")}</p>'
        f'<div class="realm-laws">{cards}</div>{extra}'
    )
    return page(place_label(code), body, current="library", mode="show", back=("/library", f"{ui('返回法规原文', 'Back to source library')}"))


def like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def match_at(text: str, query: str) -> int:
    raw = text or ""
    folded = raw.casefold()
    needle = query.casefold()
    start = 0
    while True:
        at = folded.find(needle, start)
        if at < 0:
            return -1
        if query == "关税":
            before = raw[at - 1] if at else ""
            after = raw[at + len(query):at + len(query) + 1]
            if before in "有相" and after == "收":
                start = at + 1
                continue
        return at


def contains_text(text: str, query: str) -> bool:
    return match_at(text, query) >= 0


def highlight_excerpt(text: str, query: str, radius: int = 28) -> str:
    raw = re.sub(r"\s+", " ", (text or "").replace("\r", " ").replace("\n", " ")).strip()
    at = match_at(raw, query)
    if at < 0:
        piece = raw[: radius * 2]
        start, end = 0, len(piece)
    else:
        start = max(0, at - radius)
        end = min(len(raw), at + len(query) + radius)
        piece = raw[start:end]
    parts = []
    last = 0
    for match in re.finditer(re.escape(query), piece, re.I):
        if query == "关税":
            before = piece[match.start() - 1] if match.start() else ""
            after = piece[match.end():match.end() + 1]
            if before in "有相" and after == "收":
                continue
        parts.append(esc(piece[last:match.start()]))
        parts.append(f"<mark>{esc(match.group(0))}</mark>")
        last = match.end()
    parts.append(esc(piece[last:]))
    prefix = "…" if start else ""
    suffix = "…" if end < len(raw) else ""
    return prefix + "".join(parts) + suffix


OUTCOME_LABEL = {"answered": "已找到研究依据", "materials_available": "已找到研究材料", "partial": "部分覆盖", "no_match": "未取得可用摘录",
                 "unsupported_scope": "问题流程不支持请求法域", "needs_clarification": "范围待澄清",
                 "invalid_input": "输入无效", "error": "检索未完成", "excluded": "已按原话排除"}
OUTCOME_EN = {
    'answered': ('Research sources found', 'Check the source, scope, and version before relying on these materials.'),
    'materials_available': ('Research materials found', 'Materials match the catalog question. Legal meaning, applicability, and version still need verification.'),
    'partial': ('Partial coverage', 'Only some materials were found. Check the gaps, applicability, and version.'),
    'no_match': ('No usable excerpts', 'No matching excerpt was found. This does not establish that there is no relevant rule.'),
    'unsupported_scope': ('Question search does not cover this scope', 'The selected jurisdictions were not substituted. You can still look for original text in the source library.'),
    'needs_clarification': ('Scope needs clarification', 'Narrow the issue or confirm the jurisdictions before relying on results.'),
    'invalid_input': ('Invalid input', 'Check the original question and selected filters, then try again.'),
    'error': ('Search did not complete', 'Your input was kept. Try again.'),
    'excluded': ('Excluded as requested', 'This issue was excluded per the original question.'),
}


def outcome_label(code, fallback='') -> str:
    return ui(OUTCOME_LABEL.get(code, fallback), OUTCOME_EN.get(code, (fallback, ''))[0])


def task_form(raw: str = "", query: dict | None = None, mode: str = "show") -> str:
    got = query or {}
    side = (got.get("jurisdiction") or [""])[0]
    options = f'<option value="">{ui("按问题识别范围 / 全部原文", "Infer scope from question / All source texts")}</option>' + "".join(
        f'<option value="{esc(code)}" {"selected" if side == code else ""}>{esc(place_label(code, name))}</option>'
        for code, name in SHELF_NAME.items())
    company = (got.get("company_type") or [""])[0]
    date = (got.get("date") or [""])[0]
    hidden = "".join(f'<input type="hidden" name="{key}" value="{esc(value)}">'
                     for key, value in context_params(got).items()
                     if key not in ("q", "jurisdiction", "company_type", "date", "question_id", "raw_q", "return"))
    selected_names = ui('、', ', ').join(place_label(code) for code in chosen_pair(got) if code) if "a" in got or "b" in got else ""
    scope_hint = (f'<p class="count">{ui("当前对照：", "Current comparison: ")}<span class="scope-names">{esc(selected_names or ui("未选择法域", "No jurisdictions selected"))}</span>{ui("。选择单一法域会替换此范围。", ". Selecting one jurisdiction replaces this scope.")}</p>'
                  if "a" in got or "b" in got else "")
    return (f'<form class="task-form" action="{"/read/search" if mode == "read" else "/search"}" method="get" role="search" aria-label="{ui("问题与研究范围", "Research question and scope")}">'
            f'<label for="research-question">{ui("你想对照什么问题？", "What would you like to compare?")}</label>'
            f'<textarea id="research-question" name="q" placeholder="{ui("例如：股东会和董事会分别决定哪些事项？", "Enter a question in Chinese, e.g. 股东会和董事会分别决定哪些事项？")}" aria-describedby="question-help" required>{esc(raw)}</textarea>{hidden}'
            f'<p class="count" id="question-help">{ui("检索已有问题摘录与原文线索。", "Search existing excerpts and source texts. Use Chinese for research questions.")}</p>'
            f'<details class="search-options"{" open" if company or date or side else ""}><summary>{ui("补充范围与条件（选填）", "Scope and conditions (optional)")}</summary>' + scope_hint +
            f'<div class="filters"><label>{ui("限定单一法域", "Limit to one jurisdiction")} <select name="jurisdiction">{options}</select></label>'
            f'<label>{ui("公司类型 ", "Company type ")}<input name="company_type" value="{esc(company)}" placeholder="{ui("例如：有限责任公司", "e.g. 有限责任公司 (limited liability company)")}"></label>'
            f'<label>{ui("查明日期 ", "Research date ")}<input type="date" name="date" value="{esc(date)}"></label></div>'
            f'<p class="count">{ui("公司类型和日期仅记录条件，不自动验证适用性或历史效力。", "Company type and date are recorded as research conditions. They do not verify applicability or historical validity.")}</p></details>'
            f'<button type="submit">{ui("查找对照材料", "Find comparison materials")}</button></form>')


def catalog_search(conn, text: str, *, limit: int = 100) -> dict:
    """Global discovery, independent of the graph's currently loaded nodes."""
    text = text.strip()
    if not text:
        return {"results": [], "scope": "catalog", "total": 0}
    found = []
    for row in ordered_questions(conn):
        if contains_text(row["text"], text) or contains_text(qtitle(row), text):
            found.append({"id": row["id"], "type": "question", "title": qtitle(row), "url": question_base("show", row["id"])})
    for row in conn.execute("SELECT id, title, jurisdiction FROM instrument ORDER BY id"):
        if any(contains_text(value or "", text) for value in (row["title"], LAW_FACE.get(row["id"], ""), SHELF_NAME.get(row["jurisdiction"], ""))):
            found.append({"id": row["id"], "type": "law", "title": row["title"], "url": "/law/" + route_id(row["id"])})
    result = search_provisions(conn, text, limit=limit, offset=0)
    for row in result["rows"]:
        row = dict(row)
        found.append({"id": row["id"], "type": "provision", "title": f'{row.get("instrument", row.get("law_title", ""))} · {row.get("number_label", "")}',
                      "url": provision_href(row["id"])})
    total = len(found) - len(result["rows"]) + result["total"]
    return {"results": found[:limit], "scope": "catalog", "total": total}


def raw_search_page(conn, text: str, jurisdictions: list[str] | None, *, accepted_only: bool, limit: int, offset: int) -> dict:
    """Paginate disjoint jurisdiction groups in SQL, never load all raw matches."""
    if jurisdictions is None or len(jurisdictions) == 1:
        return search_provisions(conn, text, jurisdiction=jurisdictions[0] if jurisdictions else "",
                                 accepted_only=accepted_only, limit=limit, offset=offset)
    rows, warnings, total, modes = [], [], 0, set()
    remaining_offset, remaining_limit = offset, limit
    for code in jurisdictions:
        counted = search_provisions(conn, text, jurisdiction=code, accepted_only=accepted_only, limit=0, offset=0)
        count = counted["total"]
        total += count
        warnings.extend(counted.get("warnings", []))
        modes.add(counted.get("mode", "scan"))
        if remaining_offset >= count:
            remaining_offset -= count
            continue
        if remaining_limit:
            picked = search_provisions(conn, text, jurisdiction=code, accepted_only=accepted_only,
                                       limit=remaining_limit, offset=remaining_offset)
            rows.extend(picked["rows"])
            remaining_limit -= len(picked["rows"])
            warnings.extend(picked.get("warnings", []))
        remaining_offset = 0
    return {"rows": rows, "total": total, "mode": "/".join(sorted(modes)) or "scan", "warnings": list(dict.fromkeys(warnings))}


def search_page(conn, raw: str, page_no: int = 1, query: dict | None = None, mode: str = "show") -> bytes:
    got = query or {}
    text = raw or ""
    title = ui('检索', 'Search')
    blocks = [f'<p class="kicker">{ui("问题与原文检索", "QUESTIONS AND ORIGINAL SOURCES")}</p><h1>{ui("查找对照材料", "Find comparison materials")}</h1>',
              f'<p class="search-question">{esc(text)}</p>' if text.strip() else "",
              f'<details class="search-edit" open><summary>{ui("调整问题与检索范围", "Edit question and search scope")}</summary>',
              task_form(text, got, mode), '</details>']
    if not text.strip():
        blocks.append(f'<p class="empty">{ui("输入一个商事问题或原文关键词；原文检索不限于问题目录。", "Enter a business law question in Chinese or a keyword in the source language. Source search covers more than the question catalog.")}</p>')
        return page(title, "".join(blocks), current="read" if mode == "read" else "show", mode=mode,
                search_text=text, search_query=got)
    page_no = max(1, min(int(page_no), 100000))
    side = (got.get("jurisdiction") or [""])[0]
    sides = [side] if side else None
    if sides is None and ("a" in got or "b" in got):
        sides = list(dict.fromkeys((got.get(key) or [""])[0] for key in ("a", "b") if (got.get(key) or [""])[0]))
    budget_text = (got.get("byte_budget") or ["65536"])[0]
    if not re.fullmatch(r"[1-9]\d{0,6}", budget_text) or int(budget_text) > 1048576:
        blocks.append(f'<p class="empty">{ui("材料预算须为 1 至 1048576 个 UTF-8 字节。", "The material budget must be between 1 and 1,048,576 UTF-8 bytes.")}</p>')
        raise HTTPProblem(400, "".join(blocks), search_text=text, mode=mode)
    byte_budget = int(budget_text)
    try:
        result = run_query(question=text, question_id=(got.get("question_id") or [""])[0], sides=sides,
                           conn=conn, include_cases=True, accepted_only=mode == "read",
                           max_hits=50, byte_budget=byte_budget, cursor=(got.get("cursor") or [""])[0])
    except ValueError as exc:
        blocks.append(f'<p class="empty">{esc(exc)}</p>')
        if "byte_budget" in str(exc) and byte_budget < 1048576:
            params = {key: value[0] for key, value in got.items() if value and key not in ("cursor", "return")}
            params.update(q=text, byte_budget=min(1048576, max(65536, byte_budget * 4)))
            href = ("/read/search" if mode == "read" else "/search") + "?" + urlencode(params)
            blocks.append(f'<p><a href="{esc(href)}">{ui("增大材料预算并重新查询首页", "Increase material budget and restart search")}</a>；{ui("完整摘录不会裁剪。", "Excerpts will not be shortened.")}</p>')
        if got.get("cursor"):
            params = {key: value[0] for key, value in got.items() if value and key not in ("cursor", "return")}
            params["q"] = text
            href = ("/read/search" if mode == "read" else "/search") + "?" + urlencode(params)
            blocks.append(f'<p><a href="{esc(href)}">{ui("重新查询研究材料首页", "Restart from the first page of research materials")}</a></p>')
        raise HTTPProblem(400, "".join(blocks), search_text=text, mode=mode)
    outcome = result.get("outcome", result.get("status", "error"))
    message = ui(result.get('message', ''), OUTCOME_EN.get(outcome, OUTCOME_EN['error'])[1])
    if outcome == "invalid_input" or result.get("status") == "error":
        blocks.append(f'<p class="empty">{esc(message or "检索未完成")}</p>')
        raise HTTPProblem(400 if outcome == "invalid_input" else 500, "".join(blocks), search_text=text, mode=mode)
    blocks.append(f'<h2>{esc(outcome_label(outcome, outcome))}</h2><p>{esc(message)}</p>')
    coverage = result.get("material_coverage") or {}
    if coverage:
        hits, cases_found = esc(coverage.get('hit_count', 0)), esc(coverage.get('case_count', 0))
        coverage_notice = ui(f'完整检索取得 {hits}{ui(" 条问题摘录", " question excerpts")}、{cases_found} 条案例线索。材料命中不表示法律任务完成：语义支持、条件例外与版本适用性均待复核。',
                             f'Full search: {hits} excerpts, {cases_found} case leads. Verify legal meaning, exceptions, and applicable versions separately.')
        blocks.append(f'<section class="source-note" aria-label="{ui("材料与任务覆盖", "Material coverage")}">{coverage_notice}</section>')
    scope = result.get("scope") or {}
    def names(values, *, original=False) -> str:
        if original:
            return '、'.join(SHELF_NAME.get(str(v), str(v)) for v in values or []) or '无'
        return ui('、', ', ').join(place_label(str(v)) for v in values or []) or ui('无', 'None')
    requested, resolved_names, unsupported, excluded = (esc(names(scope.get(key))) for key in ('requested', 'resolved', 'unsupported', 'excluded'))
    scope_notice = ui(f'请求范围：{requested}；实际问题范围：{resolved_names}；未支持：{unsupported}；排除：{excluded}。原文收录与问题覆盖是不同范围；所问日期及公司形式未自动审校。',
                      f'Requested: {requested}. Recognized: {resolved_names}. Unsupported: {unsupported}. Excluded: {excluded}. Source coverage differs from question coverage. Research date and company type were not automatically verified.')
    blocks.append(f'<section class="source-note" aria-label="{ui("识别范围", "Recognized scope")}">{scope_notice}</section>')
    for conflict in scope.get("conflicts", []):
        if conflict.get("parameter") == "sides":
            mentioned, explicit, rejected = (names(conflict.get(key)) for key in ('text', 'explicit', 'excluded'))
            detail = (ui(f'原问题提及 {mentioned}，筛选选择 {explicit}。', f'The question mentions {mentioned}, but the filters select {explicit}.')
                      if conflict.get('text') else ui(f'被选择的 {rejected} 同时出现在排除范围中。', f'{rejected} is both selected and excluded.'))
            notice = ui('范围需要确认：', 'Check the scope: ') + detail + ui(' 当前按筛选范围展示；请调整法域或问题，使两者一致。', ' Results follow the filters. Adjust the question or the selected jurisdictions to match.')
        else:
            notice = ui('指定问题与完整输入不一致。请清除指定问题后重新查找，或确认当前问题范围。', 'The selected question does not match the full search text. Clear the selection and search again, or confirm the current scope.')
        blocks.append(f'<p class="empty">{esc(notice)}</p>')
    scope_coverage = result.get("scope_coverage") or []
    if scope_coverage:
        scope_labels = {'question_flow_supported': ui('问题流程支持', 'Supported by question search'),
                        'raw_only': ui('仅收录原文，问题流程无摘录', 'Source texts only; no question excerpts'),
                        'not_collected': ui('尚未收录', 'Not yet in the collection'),
                        'question_flow_unavailable': ui('问题流程不可用', 'Question search unavailable')}
        raw_only = [item.get('jurisdiction') for item in scope_coverage if item.get('status') == 'raw_only']
        if raw_only:
            note = ui('仅收录原文，暂不支持已整理问题的对照；可在下方继续查找原文。', 'Source texts only. Search them below; curated question comparisons are not available.')
            blocks.append(f'<p class="source-note">{esc(names(raw_only))}{ui("：", ": ")}{note}</p>')
        section_label = ui(f'{ui("逐法域覆盖与限制", "Coverage and limitations by jurisdiction")}', 'Coverage and limitations by jurisdiction')
        introduction = ui(f'以下计数仅表示库内存储，不表示材料可用或已经审定；具体{ui("争点", "Issues")}的材料覆盖见下方。',
                          'Counts describe the collection, not verified or usable material. See the results below for this issue.')
        blocks.append(f'<details class="search-diagnostics" aria-label="{section_label}"><summary>{section_label}</summary><p>{introduction}</p><ul>')
        for item in scope_coverage:
            code = item.get('jurisdiction', '')
            place = place_label(code, item.get('jurisdiction_name') or SHELF_NAME.get(code, code))
            instrument_count, provision_count, extract_count = (esc(item.get(key, 0)) for key in ('raw_instrument_count', 'raw_provision_count', 'stored_extract_count'))
            totals = ui(f'库内存储：{instrument_count} 份原文文件、{provision_count} 条原文、{extract_count} 条摘录记录。',
                        f'In the collection: {instrument_count} instruments, {provision_count} source records, {extract_count} excerpts.')
            status = scope_labels.get(item.get('status'), ui('覆盖待核实', 'Coverage unknown'))
            explanation = f'<p>{esc(item.get("sentence", ""))}</p>' if not UI_REQUEST.get() else ''
            blocks.append(f'<li><b>{esc(place)}</b> · {esc(status)}<p class="count">{totals}</p>{explanation}</li>')
        if any(item.get("status") == "raw_only" for item in scope_coverage):
            blocks.append(f'<li>仅有原文的法域缺少问题流程摘录；“{ui("查看此争点", "View this issue")}”不会自动补齐{ui("该法域", "Jurisdiction")}材料或完成跨法域比较，仍须另行检索、取证与复核。</li>')
        blocks.append('</ul></details>')
    for code in scope.get("unsupported", []):
        if code in SHELF_NAME:
            blocks.append(f'<p><a href="/realm/{route_id(code)}">浏览{esc(SHELF_NAME[code])}原文库</a>；问题流程未覆盖不表示原文未收录。</p>')
    clarification_params = {key: value[0] for key, value in got.items()
                            if value and key in ("company_type", "date", "jurisdiction", "a", "b")}
    clarification_scope = scope.get("requested") or scope.get("resolved") or []
    prefix = names(clarification_scope, original=True) + "：" if sides is None and clarification_scope else ""
    clarification_base = "/read/search" if mode == "read" else "/search"

    def refinement_href(question: str) -> str:
        return clarification_base + "?" + urlencode(dict(clarification_params, q=prefix + question))

    overviews = result.get("overviews") or []
    if overviews:
        dimension_labels = {"materials_available": f"{ui('有研究材料', 'Research materials available')}", "no_materials": f"{ui('未找到研究材料', 'No research materials found')}",
                            "unsupported_scope": f"{ui('问题流程不支持此法域', 'Question search does not cover this jurisdiction')}"}
        blocks.append(f'<section class="source-note" aria-label="{ui("分维度材料总览", "Material overview by issue")}"><h2>{ui("分维度材料总览", "Material overview by issue")}</h2>'
                      '<p>以下题目仅为研究维度。材料数来自完整检索、包含所有材料页，不是当前页数量或完整法律答案；'
                      '不表示各维度都已查到依据，也不表示法律结论完整。已有材料的语义、条件例外与版本适用性仍须逐条复核。</p>')
        for overview in overviews:
            blocks.append(f'<h3>{esc(overview.get("title", ""))}</h3><p>{ui("原话：", "Original wording: ")}{esc(overview.get("text", ""))}</p><ol>')
            for dimension in overview.get("dimensions") or []:
                blocks.append(f'<li><h4>{esc(dimension.get("title", ""))}</h4>'
                              f'<p>{esc(dimension.get("question", ""))}</p><ul>')
                for item in dimension.get("coverage") or []:
                    place = item.get("jurisdiction_name") or SHELF_NAME.get(item.get("jurisdiction"), item.get("jurisdiction", ""))
                    blocks.append(f'<li>{esc(place)}：{esc(item.get("hit_count", 0))}{ui(" 条问题摘录", " question excerpts")} · '
                                  f'{esc(dimension_labels.get(item.get("status"), "覆盖待核实"))}'
                                  f'<p>{esc(item.get("sentence", ""))}</p></li>')
                blocks.append('</ul>'
                              f'<p><a href="{esc(refinement_href(dimension.get("question", "")))}">{ui("查看此争点", "View this issue")}</a></p></li>')
            blocks.append('</ol>')
        blocks.append('</section>')
    clarifications = result.get("clarifications") or []
    if clarifications:
        clarification_note = ('未形成总览的事项可继续细化。以下选项仅用于细化问题，尚未匹配证据。'
                              if overviews else
                              f'请先选择具体{ui("争点", "Issues")}，再查找已有标注。以下选项仅用于细化问题，尚未匹配证据。')
        blocks.append(f'<section class="source-note" aria-label="{ui("细化研究问题", "Refine the research question")}"><h2>{ui("细化研究问题", "Refine the research question")}</h2>'
                      f'<p>{clarification_note}</p><ol>')
        for item in clarifications:
            blocks.append(f'<li><p>{ui("原话：", "Original wording: ")}{esc(item.get("text", ""))}</p>'
                          f'<p class="count">{esc(item.get("reason", ""))}</p>')
            options = item.get("options") or []
            if options:
                blocks.append('<ul>')
                for option in options:
                    href = refinement_href(option["question"])
                    blocks.append(f'<li><a href="{esc(href)}">{esc(option.get("title", ""))}</a></li>')
                blocks.append('</ul>')
            else:
                blocks.append(f'<p class="empty">暂无可选研究问题，请在上方输入中补充具体{ui("争点", "Issues")}后重新查询。</p>')
            blocks.append('</li>')
        blocks.append('</ol></section>')
    intents = result.get("intents") or []
    blocks.append(f'<details class="search-diagnostics"><summary>{ui("查看问题识别详情", "View question matching details")}</summary>'
                  f'<h2>{ui("分问题覆盖", "Coverage by question")}</h2><ol>' + ''.join(
        f'<li>{esc(item.get("text", ""))} · {esc(outcome_label(item.get("status"), ui("范围待澄清", "Scope needs clarification")))} '
        f'<span class="count">{ui("原句位置 ", "Original text positions ")}{esc(item.get("start"))}{ui(" 至 ", " to ")}{esc(item.get("end"))}</span></li>' for item in intents) + '</ol></details>')
    resolved = [code for code in scope.get("resolved", []) if code in PLACE_NAME]
    requested_raw = list(dict.fromkeys(sides or scope.get("requested", [])))
    excluded_raw = set(scope.get("excluded", [])) if not sides else set()
    raw_scope = [code for code in requested_raw if code not in excluded_raw] if requested_raw else (
        [code for code in SHELF_NAME if code not in excluded_raw] if excluded_raw else None)
    raw_has_exclusions = any(item.get("status") == "excluded" for item in intents)
    raw_keywords = (got.get("raw_q") or [""])[0].strip()
    raw_text = raw_keywords or ("" if raw_has_exclusions else text.strip())
    raw_needs_refinement = ((raw_has_exclusions or bool(overviews) or (bool(clarifications) and not result.get("questions")))
                            and not raw_keywords)
    source_error = ""
    try:
        source = ({"rows": [], "total": 0, "mode": "needs_clarification", "warnings": []}
                  if raw_needs_refinement else
                  raw_search_page(conn, raw_text, raw_scope, accepted_only=mode == "read", limit=24, offset=(page_no - 1) * 24))
        last_page = max(1, (source["total"] + 23) // 24)
        if page_no > last_page:
            page_no = last_page
            if source["total"]:
                source = raw_search_page(conn, raw_text, raw_scope, accepted_only=mode == "read", limit=24, offset=(page_no - 1) * 24)
    except ValueError as exc:
        source_error = str(exc)
        source = {"rows": [], "total": 0, "mode": "scan", "warnings": []}
        page_no, last_page = 1, 1
    pair_query = dict(got, a=[resolved[0] if resolved else ""], b=[resolved[1] if len(resolved) > 1 else ""], q=[text])
    back_params = {key: value[0] for key, value in got.items() if value and key not in ("page", "return")}
    back_params["q"] = text
    search_base = "/read/search" if mode == "read" else "/search"
    back = search_base + "?" + urlencode(dict(back_params, page=page_no))
    pair_query["return"] = [back]
    if mode == "show" and not result.get("hits"):
        matches = [question for question in ordered_questions(conn)
                   if text.strip().casefold() in qtitle(question).casefold()]
        if matches:
            params = context_params(pair_query)
            params.pop("question_id", None)
            links = ''.join(f'<a class="question-card" href="{esc(question_base(mode, item["id"]) + "?" + urlencode(params))}">'
                            f'<strong>{esc(qtitle(item))}</strong><span class="question-open">{ui("查看对照", "Open comparison")} ↗</span></a>' for item in matches)
            blocks.insert(5, f'<section class="catalog-suggestions"><h2>{ui("目录中包含这个关键词的问题", "Catalog questions matching the keyword")}</h2>'
                          f'<p class="count">{ui("这是题名匹配，不是检索结论；选择具体问题后查看所选法域的材料。", "These titles match your keyword. Open a question to view the material for each selected jurisdiction.")}</p>'
                          f'<div class="question-cards">{links}</div></section>')
    blocks.append(f'<nav class="result-jumps" aria-label="{ui("检索结果导航", "Search result navigation")}"><a href="#question-evidence">{ui("问题依据", "Question evidence")}</a>'
                  f'<a href="#raw-evidence">{ui("原文检索", "Source search")}</a><a href="/research">{ui("资料夹", "Saved materials")}</a></nav>')
    blocks.append(f'<section id="question-evidence"><h2>{ui("问题依据", "Question evidence")}</h2>')
    if len(resolved) > 2:
        blocks.append(f'<p class="count">{ui("完整检索按全部所选法域查找，本页按材料预算展示，可继续翻页；问题对照页一次最多选择两个法域。", "Search covers all selected jurisdictions. Use the next page for more results. The comparison view shows up to two jurisdictions at a time.")}</p>')
    titles = {question["id"]: qtitle(question) for question in conn.execute("SELECT * FROM question")}
    groups = {}
    seen = set()
    for hit in result.get("hits", []):
        fid = hit.get("finding_id", hit.get("id"))
        if fid in seen:
            continue
        row = conn.execute('''SELECT f.*, p.number_label, p.number, p.body, p.body_sha256,
                              i.id AS instrument_id, i.title AS law_title, i.in_force_label, i.limitation
                              FROM finding f JOIN provision p ON p.id = f.provision_id
                              JOIN instrument i ON i.id = p.instrument_id WHERE f.id = ? AND i.jurisdiction = f.jurisdiction''', (fid,)).fetchone()
        if (row and row["status"] != "rejected" and (mode != "read" or row["status"] == "accepted")
                and hit.get("question_id", row["question_id"]) == row["question_id"]
                and hit.get("provision_id", row["provision_id"]) == row["provision_id"]):
            seen.add(fid)
            groups.setdefault(row["question_id"], []).append(finding_block(row, mode, pair_query, back))
    for qid, cards in groups.items():
        params = context_params(pair_query)
        params.pop("question_id", None)
        href = question_base(mode, qid) + "?" + urlencode(params)
        blocks.append(f'<section class="question-result"><h3><a href="{esc(href)}">{esc(titles.get(qid, qid))} · {ui("查看法域对照", "Open jurisdiction comparison")}</a></h3>'
                      f'<p class="count">{len(cards)}{ui(" 条问题摘录", " question excerpts")}</p>{"".join(cards)}</section>')
    if not seen:
        overview_has_materials = any(item.get("hit_count") for overview in overviews
                                     for dimension in overview.get("dimensions") or []
                                     for item in dimension.get("coverage") or [])
        message = (f'{ui("当前材料页没有问题摘录；完整检索的材料数量见上方，案例线索见页尾。", "No excerpts are shown on this page. Full-search counts appear above, and case leads are at the bottom.")}'
                   if coverage.get("hit_count") or overview_has_materials else
                   ui('本次没有可展示的问题摘录，不表示不存在相关法律。可继续调整下方原文关键词。', 'No question excerpts to show. Relevant law may still exist. Try a source-language keyword below.'))
        blocks.append(f'<p class="empty">{message}</p>')
    for gap in result.get("gaps", []):
        label = " · ".join(value for value in (titles.get(gap.get("question_id"), ""),
                                              SHELF_NAME.get(gap.get("jurisdiction"), "")) if value)
        blocks.append(f'<p class="empty">{ui("待补材料", "Materials pending")}：{esc(label)} {esc(gap.get("sentence", gap.get("message", gap.get("kind", "候选不足"))))}</p>')
    pagination = result.get("pagination") or {}
    if pagination:
        total_materials, shown, remaining = (esc(pagination.get(key, 0)) for key in ('total_count', 'returned_count', 'remaining_count'))
        counts = ui(f'问题摘录与案例线索共 {total_materials} 条 · 本页 {shown} 条 · 后续 {remaining} 条',
                    f'Excerpts and case leads: {total_materials} total · {shown} on this page · {remaining} remaining')
        pager = [f'<span>{counts}</span>']
        if pagination.get("next_cursor"):
            href = search_base + "?" + urlencode(dict(back_params, page=page_no, cursor=pagination["next_cursor"]))
            pager.append(f'<a href="{esc(href)}">{ui("下一页研究材料", "Next page of research materials")}</a>')
        if got.get("cursor"):
            params = {key: value for key, value in back_params.items() if key != "cursor"}
            href = search_base + "?" + urlencode(dict(params, page=page_no))
            pager.append(f'<a href="{esc(href)}">{ui("返回研究材料首页", "Back to first page of materials")}</a>')
        blocks.append(f'<nav class="pager" aria-label="{ui("研究材料分页", "Research materials pages")}">' + "".join(pager) + '</nav>')
    blocks.append('</section>')
    raw_scope_label = esc(names(raw_scope)) if raw_scope is not None else ui('全库', 'Entire collection')
    raw_notice = ui('原文命中为候选，不自动成为审定结论。可以单独调整原文关键词，完整问题与研究范围保持不变。',
                    'Source matches are candidates, not reviewed findings. Change the keyword without changing the original question or research scope.')
    blocks.append(f'<section id="raw-evidence"><h2>{ui("原文检索 · ", "Source search · ")}{raw_scope_label}</h2><p class="lede">{raw_notice}</p>')
    raw_hidden = "".join(f'<input type="hidden" name="{esc(key)}" value="{esc(value)}">'
                         for key, value in back_params.items() if key != "raw_q")
    blocks.append(f'<form class="raw-form" action="{search_base}" method="get" role="search" aria-label="独立{ui("原文检索", "Source search")}">{raw_hidden}'
                  f'<label for="raw-keywords">{ui("原文关键词", "Source-language keyword")}</label>'
                  f'<input id="raw-keywords" name="raw_q" value="{esc(raw_text)}" aria-describedby="raw-help" required>'
                  f'<button type="submit">{ui("更新原文结果", "Update source results")}</button></form>'
                  f'<p class="count" id="raw-help">{ui("建议使用较短的原文词语。词法检索不自动翻译，也不等于法律含义匹配。", "Try shorter source-language terms. Literal matching does not translate terms or verify that legal meanings match.")}</p>')
    if source_error:
        blocks.append(f'<p class="empty">{ui("原文检索", "Source search")}需要调整：{esc(source_error)} 上方{ui("问题依据", "Question evidence")}与完整输入已保留；请缩短{ui("原文关键词", "Source-language keyword")}重试。</p>')
    if source.get("warnings"):
        blocks.append(f'<details class="search-diagnostics"><summary>{ui("检索方式与限制", "Search method and limits")}</summary><ul>'
                      + ''.join(f'<li>{esc(warning)}</li>' for warning in source["warnings"]) + '</ul></details>')
    back = search_base + "?" + urlencode(dict(back_params, page=page_no))
    for item in source["rows"]:
        row = dict(item)
        href = provision_href(row["id"], mode, pair_query, back=back)
        blocks.append(f'<article class="card"><a href="{esc(href)}"><b>{esc(row.get("number_label", ""))}</b> · '
                      f'{esc(row.get("instrument", row.get("law_title", "")))}</a>'
                      f'<div class="quote">{highlight_excerpt(row.get("body", ""), raw_text)}</div>{source_notice(row, mode)}'
                      f'{evidence_button(row)}</article>')
    if raw_needs_refinement:
        if raw_has_exclusions:
            message = ui('问题含有排除项，未自动按整句检索原文。请在此输入要查的原文关键词；上方问题依据和排除范围已保留。',
                         'The question excludes some material, so its full text was not used for source search. Enter a source-language keyword here. The evidence and exclusions above are unchanged.')
        elif overviews:
            message = ui('分维度材料总览已在上方展示，材料与缺口按完整检索统计；未自动按宽泛原话检索原文。可查看具体争点的材料，或在此输入明确的原文关键词独立查询。',
                         'The overview above covers the full question search. The broad wording was not used for source search. Open a specific issue or enter a source-language keyword here.')
        else:
            message = ui('问题尚待细化，未自动按宽泛原话检索原文。请选择上方具体争点，或在此输入明确的原文关键词后查询。',
                         'The question is too broad for an automatic source search. Select a specific issue above or enter a source-language keyword here.')
        blocks.append(f'<p class="empty">{message}</p>')
    elif not source["rows"] and not source_error:
        blocks.append(f'<p class="empty">{ui("该原文检索未命中。可用较短的原文关键词继续查找；不代表该法域没有规定。", "No source text matched. Try a shorter keyword in the source language. Relevant rules may still exist.")}</p>')
    total = source["total"]
    pager = [f'<span>{ui("原文共 ", "Source matches: ")}{total}{ui(" 处 · 第 ", " · Page ")}{page_no} / {last_page}{ui(" 页", " ")}</span>']
    for number, label in ((page_no - 1, f"{ui('上一页', 'Previous page')}"), (page_no + 1, f"{ui('下一页', 'Next page')}")):
        if number > 0 and ((number < page_no) or page_no * 24 < total):
            params = dict(back_params, page=number)
            pager.append(f'<a href="{esc(("/read/search" if mode == "read" else "/search") + "?" + urlencode(params))}">{label}</a>')
    if not source_error:
        blocks.append(f'<nav class="pager" aria-label="{ui("原文结果分页", "Source result pages")}">' + "".join(pager) + '</nav>')
    blocks.append('</section>')
    cases = result.get("cases") or []
    if isinstance(cases, dict):
        cases = cases.get("rows", cases.get("hits", []))
    if cases:
        blocks.append(f'<h2>{ui("案例线索（独立，未经法律结论审校）", "Case leads (separate and not legally reviewed)")}</h2>')
        detail_query = urlencode({"return": back})
        for case in cases:
            blocks.append(f'<p><a href="/c/{route_id(case.get("id", ""))}?{detail_query}">{esc(case.get("title", ""))}</a> · '
                          f'{esc(case.get("jurisdiction", ""))} · {esc(case.get("material_label", "材料类型待核实"))} · '
                          f'{esc(case.get("match_reason", case.get("reason", "匹配理由未提供")))} · 关联待复核</p>')
    body = research_context_container("".join(blocks), research_context(got, question=text, result=result))
    return page(title, body, current="read" if mode == "read" else "show", mode=mode,
                search_text=text, search_query=got)


def law_page(conn, instrument_id: str, mode: str = "show", query: dict | None = None) -> bytes:
    law = conn.execute("SELECT * FROM instrument WHERE id = ?", (instrument_id,)).fetchone()
    if law is None:
        return missing(f"{ui('该法律', 'Law')}")
    rows = conn.execute(
        f"""SELECT p.id, p.number, p.number_label, p.body, p.body_sha256,
                  d.gloss_zh, d.status, d.quote, d.quote_start, d.quote_end
           FROM provision p
           LEFT JOIN digest d ON d.provision_id = p.id AND {"d.status = 'accepted'" if mode == "read" else "d.status != 'rejected'"}
           WHERE p.instrument_id = ?
           ORDER BY p.number""",
        (instrument_id,),
    ).fetchall()
    items = []
    for row in rows:
        gloss = gloss_face(row["gloss_zh"] or "") if quote_source_valid(row) else ""
        gloss_html = f'<span class="glossline">{esc(gloss)}</span>' if gloss else ""
        shown = "부칙" if int(row["number"]) >= 10000 else f"{int(row['number']):03d}"
        items.append(
            f'<a href="{esc(provision_href(row["id"], mode, query))}">'
            f'<span class="qnum">{shown}</span>'
            f'<span>{esc(row["number_label"])}</span>'
            f"{gloss_html}</a>"
        )
    name = LAW_FACE.get(law["id"], law["title"])
    body = (
        f'<p class="kicker">{esc(law["title"])}</p>'
        f'<h1>{esc(name)}</h1>'
        f'<p class="lede">{len(rows)} {ui("条", "provisions")}</p>{source_notice(law, mode)}'
        f'<div class="catalog">{"".join(items)}</div>'
    )
    got = query or {}
    fallback = "/read" if mode == "read" else "/realm/" + route_id(law["jurisdiction"])
    target = safe_return((got.get("return") or [fallback])[0], fallback)
    label = f"{ui('返回研究上下文', 'Back to research')}" if got.get("return") or mode == "read" else f"{ui('返回法域目录', 'Back to jurisdiction contents')}"
    return page(name, body, current="read" if mode == "read" else "library", mode=mode,
                back=(target, label), search_text=(got.get("q") or [""])[0], search_query=got)


def review_home(conn) -> bytes:
    items = []
    for question in ordered_questions(conn):
        items.append(
            f'<a class="qrow" href="/review/q/{question["id"]}">'
            f'<span class="qnum">{question_number(question["id"])}</span>'
            f'<span>{esc(qtitle(question))}</span></a>'
        )
    session = REVIEW_CONTEXT.get()
    logout = (f'<form method="post" action="/review/logout"><input type="hidden" name="csrf" value="{esc(session["csrf"])}"><button>退出审核</button></form>' if session else "")
    body = (
        "<h1>摘录审核</h1>"
        '<p class="lede">核对原文、语义支持、条件例外、翻译与版本后再审定。通过不自动证明历史效力或适用性。每次变更记录操作者、原状态、理由和对象版本。</p>'
        f'<p><a href="/review/graph">审核差异维度</a></p>{logout}'
        f'<div class="qlist">{"".join(items)}</div>'
    )
    return page("摘录审核", body, current="review", mode="review")


def read_home(conn) -> bytes:
    counts = dict(conn.execute(
        """SELECT f.question_id, count(*) FROM finding f
           JOIN provision p ON p.id = f.provision_id
           JOIN instrument i ON i.id = p.instrument_id
           WHERE f.status = 'accepted' AND i.jurisdiction = f.jurisdiction
           GROUP BY f.question_id""").fetchall())
    questions = [question for question in ordered_questions(conn) if counts.get(question["id"])]
    items = []
    for question in questions:
        items.append(
            f'<a class="qrow" href="/read/q/{route_id(question["id"])}">'
            f'<span class="qnum">{question_number(question["id"])}</span><span>{esc(qtitle(question))}</span>'
            f'<span class="count">{counts[question["id"]]}{ui(" 条已审定摘录", " reviewed excerpts")}</span></a>'
        )
    title = ui('已审定摘录', 'Reviewed excerpts')
    description = ui(f'{len(questions)} 个问题有已审定摘录；仅展示原记录已审定的材料，版本与适用性仍须核实。',
                     f'Questions with reviewed excerpts: {len(questions)}. Only records marked reviewed are shown. Verify version and applicability separately.')
    empty = ui('<section class="empty"><h2>暂无已审定摘录</h2><p>当前研究材料仍待审核，不会以草稿补齐此视图。</p><a href="/workspace">前往研究工作台查看待审资料</a></section>',
               '<section class="empty"><h2>No reviewed excerpts yet</h2><p>Draft materials are still awaiting review and are not shown here.</p><a href="/workspace">Browse draft materials in the workspace</a></section>')
    body = f'<h1>{title}</h1><p class="lede">{description}</p>' + (f'<div class="qlist">{"".join(items)}</div>' if items else empty)
    return page(title, body, current='read', mode='read')


def article_html(body: str, start: int | None, end: int | None) -> str:
    if start is None or end is None or not (0 <= start < end <= len(body)):
        return f'<div class="quote">{esc(body)}</div>'
    return (
        '<div class="quote">'
        f'{esc(body[:start])}<mark id="cited">{esc(body[start:end])}</mark>{esc(body[end:])}'
        "</div>"
        '<script>document.getElementById("cited")?.scrollIntoView({block:"center"});</script>'
    )


def neighbors(conn, provision_id: str, start: int | None = None, end: int | None = None,
              mode: str = "show", query: dict | None = None) -> bytes:
    row = conn.execute(
        """SELECT p.*, i.title AS law_title, i.jurisdiction, i.in_force_label, i.limitation
           FROM provision p JOIN instrument i ON i.id = p.instrument_id
           WHERE p.id = ?""",
        (provision_id,),
    ).fetchone()
    if row is None:
        return missing(f"{ui('该条文', 'Provision')}")
    outgoing = conn.execute(
        """SELECT e.src_id, e.snippet, e.status, e.dst_id, p.id AS target_id, p.number_label
           FROM edge e LEFT JOIN provision p ON p.id = e.dst_id
           WHERE e.kind = 'cites' AND e.src_id = ?""",
        (provision_id,),
    ).fetchall()
    incoming = conn.execute(
        """SELECT e.src_id, e.dst_id, e.status, e.snippet, p.id, p.body, p.number_label
           FROM edge e JOIN provision p ON p.id = e.src_id
           WHERE e.kind = 'cites' AND e.dst_id = ?""",
        (provision_id,),
    ).fetchall()

    def links(items, outbound: bool) -> str:
        if not items:
            return f'<p class="empty">{ui("无", "None")}</p>'
        drawn = []
        for item in items:
            source_body = row["body"] if outbound else item["body"]
            if item["status"] == "withdrawn":
                drawn.append(f'<span class="chip" style="--c:#9a3b24">{esc(item["snippet"])} · 跨法律错连已撤回，目标待确认</span>')
                continue
            if citation_quarantined(item["src_id"], item["dst_id"], source_body):
                drawn.append(f'<span class="chip" style="--c:#9a3b24">{esc(item["snippet"])} · 跨法律错连已隔离，目标待确认</span>')
                continue
            if item["status"] != "resolved":
                drawn.append(f'<span class="chip" style="--c:#8a847c">{esc(item["snippet"])} · {ui("目标未确认", "Target unconfirmed")}</span>')
                continue
            if outbound and item["target_id"]:
                drawn.append(f'<a class="chip" style="--c:#1f4d3a" href="{esc(provision_href(item["target_id"], mode, query, back=back))}">{esc(item["number_label"])}</a>')
            elif outbound:
                drawn.append(f'<span class="chip" style="--c:#8a847c">{esc(item["snippet"])} · {ui("目标未收录/待确认", "Target missing or unconfirmed")}</span>')
            else:
                drawn.append(f'<a class="chip" style="--c:#1e3a5f" href="{esc(provision_href(item["id"], mode, query, back=back))}">{esc(item["number_label"])}</a>')
        return f'<div class="side">{"".join(drawn)}</div>'

    unresolved = [item["snippet"] for item in outgoing if item["status"] == "unresolved"]
    unresolved_html = ""
    if unresolved:
        unresolved_html = (
            f"<h2>{ui('未能对应的引用', 'Unresolved citations')}</h2><ul>"
            + "".join(f"<li>{esc(item)}</li>" for item in unresolved)
            + "</ul>"
        )
    got = query or {}
    if (start is None) != (end is None) or (start is not None and not (0 <= start < end <= len(row["body"]))):
        raise HTTPProblem(400, f'<h1>{ui("引文坐标超出原文范围", "Quote location is outside the source text")}</h1><p>{ui("坐标以Unicode码点计，起点包含、终点不包含。", "Positions count Unicode code points, including the start and excluding the end.")}</p>')
    default_back = ("/read/law/" if mode == "read" else "/law/") + route_id(row["instrument_id"])
    back = safe_return((got.get("return") or [default_back])[0], default_back)
    outline = ""
    segments = text_segments(row["body"])
    visible_segments = [part for part in segments if part["quote"].strip()]
    if len(visible_segments) > 1:
        links_html = []
        for part in visible_segments[:100]:
            href = provision_href(provision_id, mode, got, part["start"], part["end"], back)
            excerpt = part["quote"].strip()[:64]
            links_html.append(f'<li><a href="{esc(href)}">{ui("文本段 ", "Text segment ")}{part["index"]} · {esc(excerpt)}</a>'
                              f'<span class="count">{ui("位置 ", "Position ")}{part["start"]} 至 {part["end"]}</span></li>')
        outline = (f'<details class="evidence-note"><summary>{ui("按文本段定位与取证", "Locate a passage by text segment")}</summary>'
                   f'<p class="count">{ui("按原始换行机械定位，不等于法律上的款项或规则拆分；全文始终保留。", "Segments follow the original line breaks. They do not define legal clauses or rules; the full text remains available.")}</p>'
                   f'<p class="count">共 {len(visible_segments)} 个非空文本段，显示前 {min(100, len(visible_segments))} 个定位入口。</p>'
                   f'<ol>{"".join(links_html)}</ol></details>')
    body = (
        f'<p class="kicker">{esc(row["law_title"])}</p>'
        f'<h1>{esc(row["number_label"])}</h1>{source_notice(row, mode)}{outline}'
        f'<h2>{ui("原文", "Original text")}</h2>{article_html(row["body"], start, end)}'
        f'{evidence_button(row, start=start, end=end, question_id=(got.get("question_id") or [""])[0])}'
        f"{digest_block(conn, provision_id, mode)}"
        f"<h2>{ui('关联条文', 'Related provisions')}</h2>"
        f'<p class="source-note">{ui("连线来自既有引用解析，目标存在不代表已经法律审校；已知跨法律错连不提供目标链接。", "Links come from recorded citations and have not been legally reviewed. Known incorrect links across instruments are withheld.")}</p>'
        '<div class="cols">'
        f'<section><p class="colhead">{ui("本条引用", "Outgoing citations")}</p>{links(outgoing, True)}</section>'
        f'<section><p class="colhead">{ui("引用本条", "Incoming citations")}</p>{links(incoming, False)}</section>'
        "</div>"
        f"{unresolved_html}"
        f"{next_steps(conn, provision_id, mode, got)}"
    )
    path = urlparse(back).path
    label = f"{ui('返回研究上下文', 'Back to research')}"
    if path.startswith(("/law/", "/read/law/", "/review/law/")):
        label = f"{ui('返回法律目录', 'Back to instrument contents')}"
    elif path.startswith(("/q/", "/read/q/", "/review/q/")):
        label = f"{ui('返回问题对照', 'Back to comparison')}"
    elif path in ("/search", "/read/search"):
        label = f"{ui('返回检索结果', 'Back to search results')}"
    elif path == "/research":
        label = f"{ui('返回资料夹', 'Back to saved materials')}"
    return page(row["number_label"], research_context_container(body, research_context(got)),
                current="reader" if mode == "show" else mode, mode=mode, back=(back, label),
                search_text=(got.get("q") or [""])[0], search_query=got)


def next_steps(conn, provision_id: str, mode: str = "show", query: dict | None = None) -> str:
    clause = "status = 'accepted'" if mode == "read" else "status != 'rejected'"
    rows = conn.execute(
        f"""SELECT DISTINCT question_id FROM finding
           WHERE provision_id = ? AND {clause}
           ORDER BY question_id LIMIT 3""",
        (provision_id,),
    ).fetchall()
    if not rows:
        return ""
    lines = []
    for row in rows:
        question = conn.execute("SELECT * FROM question WHERE id = ?", (row["question_id"],)).fetchone()
        if question is None:
            continue
        here = conn.execute(
            """SELECT i.jurisdiction FROM provision p
               JOIN instrument i ON i.id = p.instrument_id WHERE p.id = ?""",
            (provision_id,),
        ).fetchone()
        side = here["jurisdiction"] if here else ""
        left, right = chosen_pair(query)
        target = right if side == left else left
        other = conn.execute(
            f"""SELECT f.provision_id, f.jurisdiction, f.quote_start, f.quote_end, p.number_label
               FROM finding f JOIN provision p ON p.id = f.provision_id
               WHERE f.question_id = ? AND f.jurisdiction = ? AND {clause.replace('status', 'f.status')}
                 AND f.quote IS NOT NULL ORDER BY f.id LIMIT 1""",
            (row["question_id"], target),
        ).fetchone()
        params = context_params(query)
        params.update(a=left, b=right, question_id=question["id"])
        back = question_base(mode, question["id"]) + "?" + urlencode(params)
        bits = [f'<a href="{esc(back)}">{ui("回到", "Back to ")}{esc(qtitle(question))}</a>']
        if other is not None:
            place = SHELF_NAME.get(other["jurisdiction"], other["jurisdiction"])
            href = provision_href(other["provision_id"], mode, query or {"a": [left], "b": [right]}, other["quote_start"], other["quote_end"], back)
            bits.append(f'<a href="{esc(href)}">{ui("同一问题的", "Same question: ")}{esc(place)}条文</a>')
        lines.append(f'<p>{" · ".join(bits)}</p>')
    if not lines:
        return ""
    return f"<h2>{ui('接着读', 'Continue reading')}</h2>" + "".join(lines)


def digest_block(conn, provision_id: str, mode: str = "show") -> str:
    clause = "d.status = 'accepted'" if mode == "read" else "d.status != 'rejected'"
    row = conn.execute(
        f"""SELECT d.quote, d.quote_start, d.quote_end, d.gloss_zh, d.status, p.body, p.body_sha256
            FROM digest d JOIN provision p ON p.id = d.provision_id
            WHERE d.provision_id = ? AND {clause}""",
        (provision_id,),
    ).fetchone()
    if row is None or not row["gloss_zh"]:
        return ""
    if not quote_source_valid(row):
        return '<p class="source-note">派生说明的引文坐标或正文哈希未通过核对，暂不展示。原文仍可阅读。</p>'
    actions = decision_forms(f"/digest/{provision_id}", "审定中文说明", "排除中文说明") if mode == "review" and row["status"] == "draft" else ""
    return f'<section class="band"><h2>中文说明 {badge(row["status"]) if mode == "review" else ""}</h2><p>{esc(gloss_face(row["gloss_zh"]))}</p>{actions}</section>'


def node_name(row) -> str:
    pid = str(row["id"])
    if pid.startswith("vn-"):
        match = re.match(r"Điều\s+\d+[a-z]?\b", row["number_label"] or "", re.I)
        return match.group() if match else (row["number_label"] or f"Điều {row['number']}")
    if pid.startswith("kr-"):
        if int(row["number"]) >= 10000:
            return "부칙"
        match = re.match(r"제\d+조(?:의\d+)?", row["number_label"] or "")
        if match:
            return match.group(0)
        return f"제{row['number']}조"
    if pid.startswith("th-"):
        return row["number_label"] or f"มาตรา {row['number']}"
    if pid.startswith(("in-", "mm-", "au-", "gb-", "sg-")):
        match = re.match(r"(?:Section\s+)?\d+[A-Za-z]*(?:\([^)]*\))*", row["number_label"] or "", re.I)
        return match.group() if match else (row["number_label"] or f"Section {row['number']}")
    if pid.startswith("sa-"):
        return row["number_label"] or f"المادة {row['number']}"
    label = row["number_label"] or ""
    if len(label) <= 18:
        return label
    return f"第{row['number']}条"


def question_provisions(conn, question_id: str, mode: str) -> dict[str, list]:
    clause = "f.status = 'accepted'" if mode == "read" else "f.status != 'rejected'"
    rows = conn.execute(
        f"""SELECT DISTINCT f.jurisdiction AS jurisdiction, p.id AS id, p.number AS number,
                  p.number_label AS number_label
           FROM finding f JOIN provision p ON p.id = f.provision_id
           WHERE f.question_id = ? AND {clause}
           ORDER BY p.number""",
        (question_id,),
    ).fetchall()
    grouped = {key: [] for key, _name in PLACE}
    for row in rows:
        grouped.setdefault(row["jurisdiction"], []).append(row)
    return grouped


def aspect_map(conn, question_id: str, mode: str) -> dict:
    if legacy_stale(conn, "aspect", question_id):
        return {}
    clause = "status = 'accepted'" if mode == "read" else "status != 'rejected'"
    rows = conn.execute(
        f"SELECT * FROM aspect WHERE question_id = ? AND {clause}",
        (question_id,),
    ).fetchall()
    return {row["dimension"]: row for row in rows}


def edge_notes(conn, question_id: str, mode: str) -> tuple[dict, dict]:
    aspects = aspect_map(conn, question_id, mode)
    notes = {key: aspects[key]["note_zh"] for key, _, _, _ in EDGE_DIMS if key in aspects}
    if notes:
        return notes, aspects
    comparison = conn.execute(
        "SELECT * FROM comparison WHERE question_id = ?",
        (question_id,),
    ).fetchone()
    if comparison is None or comparison["status"] == "rejected" or legacy_stale(conn, "comparison", question_id):
        return {}, {}
    if mode == "read" and comparison["status"] != "accepted":
        return {}, {}
    key = {"equivalent": "common", "different_result": "difference"}.get(comparison["conclusion"])
    if not key or not comparison["note_zh"]:
        return {}, {}
    return {key: comparison["note_zh"]}, {}


SHORT_LAW = {"cn-company": "公司", "cn-fil": "外资", "vn-enterprise": "企业"}
KIND_LABEL = {"common": "法理共性", "difference": "制度差异", "boundary": "适用边界", "cites": "引用"}


def network_payload(conn, mode: str, question_rows: list) -> dict:
    ids: list[str] = []
    specs = []
    for question in question_rows:
        notes, _aspects = edge_notes(conn, question["id"], mode)
        grouped = question_provisions(conn, question["id"], mode)
        for side in ("cn", "vn"):
            ids.extend(row["id"] for row in grouped[side])
        for key, note in notes.items():
            for left in grouped["cn"]:
                for right in grouped["vn"]:
                    specs.append((left["id"], right["id"], key, question["id"], qtitle(question), note))
    ids = list(dict.fromkeys(ids))
    if not ids:
        return {"nodes": [], "links": []}
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""SELECT p.id, p.number, p.number_label, i.id AS instrument_id, i.title, i.jurisdiction
            FROM provision p JOIN instrument i ON i.id = p.instrument_id
            WHERE p.id IN ({marks})
            ORDER BY i.jurisdiction, i.id, p.number""",
        ids,
    ).fetchall()
    nodes = [
        {
            "id": row["id"],
            "label": f'{SHORT_LAW.get(row["instrument_id"], "法")} {row["number"]}',
            "full": row["number_label"],
            "law": row["title"],
            "side": row["jurisdiction"],
            "url": provision_href(row["id"], mode, {"a": ["cn"], "b": ["vn"]}),
        }
        for row in rows
    ]
    links = [
        {"source": src, "target": dst, "kind": kind, "qid": qid, "question": text, "note": note}
        for src, dst, kind, qid, text, note in specs
    ]
    cites = conn.execute(
        f"""SELECT e.src_id, e.dst_id, p.body FROM edge e JOIN provision p ON p.id = e.src_id
            WHERE e.kind = 'cites' AND e.status = 'resolved'
              AND e.src_id IN ({marks}) AND e.dst_id IN ({marks})""",
        [*ids, *ids],
    ).fetchall()
    for row in cites:
        if citation_quarantined(row["src_id"], row["dst_id"], row["body"]):
            continue
        links.append({
            "source": row["src_id"],
            "target": row["dst_id"],
            "kind": "cites",
            "qid": "",
            "question": "",
            "note": "既有解析引用，目标及法律关联仍须核对。",
        })
    return {
        "nodes": nodes,
        "links": links,
        "questions": [{"id": row["id"], "text": row["text"]} for row in question_rows],
    }


def network_html(conn, mode: str, question_rows: list) -> str:
    payload = network_payload(conn, mode, question_rows)
    data = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")
    options = f'<option value="">{ui("显示全部条文，连线仅保留引用", "Show all provisions with citation links only")}</option>' + ''.join(
        f'<option value="{esc(row["id"])}">{esc(row["text"])}</option>'
        for row in question_rows
    )
    counts = f'{len(payload["nodes"])}{ui(" 个法条", " provisions")}'
    return f"""
<section class="net-block">
  <div class="net-tools">
    <select id="net-q" aria-label="{ui('按问题看线', 'Filter links by question')}">{options}</select>
    <button type="button" class="on" data-kind="common" style="color:#1f4d3a"><i class="dot" style="background:#1f4d3a"></i>{ui('法理共性', 'Shared principles')}</button>
    <button type="button" class="on" data-kind="difference" style="color:#9a3b24"><i class="dot" style="background:#9a3b24"></i>{ui('制度差异', 'Legal differences')}</button>
    <button type="button" class="on" data-kind="boundary" style="color:#1e3a5f"><i class="dot" style="background:#1e3a5f"></i>{ui('适用边界', 'Limits of application')}</button>
    <button type="button" class="on" data-kind="cites" style="color:#6f6962"><i class="dot" style="background:#8a847c"></i>{ui('引用', 'Citations')}</button>
    <span class="count" id="net-count">{counts}</span>
    <button type="button" id="net-reset">{ui('重置视图', 'Reset view')}</button>
  </div>
  <div class="net-stage">
    <svg id="net" viewBox="0 0 1100 680" role="img" aria-label="{ui('全部已关联法条', 'All linked provisions')}"></svg>
    <aside class="net-detail" id="net-detail"><p class="empty">{ui('点选条文或连线。拖动可调整位置，滚轮可缩放。', 'Select a provision or link. Drag to move or scroll to zoom.')}</p></aside>
  </div>
</section>
<script type="application/json" id="net-data">{data}</script>
<script src="/net.js?v=6"></script>
"""


NET_JS = r"""
const DATA = JSON.parse(document.getElementById("net-data").textContent);
const svg = document.getElementById("net");
const COLOR = {common:"#1f4d3a", difference:"#9a3b24", boundary:"#1e3a5f", cites:"#8a847c"};
const english = document.documentElement.lang === 'en';
const label = (zh, en) => english ? en : zh;
const readerUrl = url => english ? '/en' + url : url;
const NAME = label({common:"法理共性", difference:"制度差异", boundary:"适用边界", cites:"引用"},
                   {common:"Shared principles", difference:"Legal differences", boundary:"Limits of application", cites:"Citations"});
const detail = document.getElementById("net-detail");
const world = document.createElementNS("http://www.w3.org/2000/svg", "g");
svg.appendChild(world);
const show = new Set(["common", "difference", "boundary", "cites"]);
let scale = 1, tx = 0, ty = 0;
let drag = null, pan = null, selected = null;

DATA.nodes.forEach((node) => {
  node.h = 28;
  node.w = Math.max(86, node.label.length * 13 + 20);
});
let questionId = "";
let laidOutFor = null;
let viewW = 900;
let viewH = 480;

function questionNodeIds() {
  if (!questionId) return new Set(DATA.nodes.map((node) => node.id));
  const ids = new Set();
  DATA.links.forEach((link) => {
    if (link.qid === questionId) {
      ids.add(link.source);
      ids.add(link.target);
    }
  });
  return ids;
}

function visibleNodes() {
  const ids = questionNodeIds();
  return DATA.nodes.filter((node) => ids.has(node.id));
}

function visibleLinks() {
  const ids = questionNodeIds();
  return DATA.links.filter((link) => {
    if (!show.has(link.kind)) return false;
    if (!ids.has(link.source) || !ids.has(link.target)) return false;
    if (link.kind === "cites") return true;
    return questionId !== "" && link.qid === questionId;
  });
}

function ensureLayout() {
  if (laidOutFor === questionId) return;
  laidOutFor = questionId;
  const nodes = visibleNodes();
  const bySide = {cn: [], vn: []};
  nodes.forEach((node) => bySide[node.side === "cn" ? "cn" : "vn"].push(node));
  const rows = Math.max(bySide.cn.length, bySide.vn.length, 1);
  viewH = Math.max(480, rows * 40 + 36);
  viewW = svg.clientWidth || 900;
  svg.style.height = viewH + "px";
  svg.setAttribute("viewBox", `0 0 ${viewW} ${viewH}`);
  for (const side of ["cn", "vn"]) {
    const list = bySide[side];
    const slot = (viewH - 36) / Math.max(list.length, 1);
    list.forEach((node, index) => {
      node.y = 28 + slot * (index + 0.5);
      node.x = side === "cn" ? 14 + node.w / 2 : viewW - 14 - node.w / 2;
      node.homeX = node.x;
      node.homeY = node.y;
    });
  }
}

function applyView() {
  world.setAttribute("transform", `translate(${tx} ${ty}) scale(${scale})`);
}

function point(event) {
  const pt = svg.createSVGPoint();
  pt.x = event.clientX; pt.y = event.clientY;
  return pt.matrixTransform(world.getScreenCTM().inverse());
}

function caption(x, text, anchor) {
  const label = document.createElementNS("http://www.w3.org/2000/svg", "text");
  label.setAttribute("x", x);
  label.setAttribute("y", 18);
  label.setAttribute("text-anchor", anchor);
  label.setAttribute("fill", "#8a847c");
  label.setAttribute("font-size", "12");
  label.style.pointerEvents = "none";
  label.textContent = text;
  world.appendChild(label);
}

function draw() {
  ensureLayout();
  const count = document.getElementById("net-count");
  if (count) count.textContent = visibleNodes().length + label(' 个法条，', ' provisions, ') + visibleLinks().length + label(' 条线', ' links');
  const pairCount = new Map();
  visibleLinks().forEach((link) => {
    const key = [link.source, link.target].sort().join("|");
    const seen = pairCount.get(key) || 0;
    link.slot = seen;
    pairCount.set(key, seen + 1);
  });
  const nodes = visibleNodes();
  world.replaceChildren();
  applyView();
  caption(16, "中国", "start");
  caption(viewW - 16, "越南", "end");
  const focus = selected && selected.type === "node" ? selected.id : null;
  const shown = visibleLinks();
  shown.forEach((link) => {
    const a = DATA.nodes.find((node) => node.id === link.source);
    const b = DATA.nodes.find((node) => node.id === link.target);
    if (!a || !b) return;
    const dx = b.x - a.x, dy = b.y - a.y;
    const dist = Math.hypot(dx, dy) || 1;
    const slots = pairCount.get([link.source, link.target].sort().join("|")) || 1;
    const offset = (link.slot - (slots - 1) / 2) * 10;
    const mx = (a.x + b.x) / 2 + (-dy / dist) * offset;
    const my = (a.y + b.y) / 2 + (dx / dist) * offset;
    const d = `M ${a.x} ${a.y} Q ${mx} ${my} ${b.x} ${b.y}`;
    let hot = true;
    if (focus) hot = focus === a.id || focus === b.id;
    else if (selected && selected.type === "link") hot = selected.link === link;
    const hit = document.createElementNS("http://www.w3.org/2000/svg", "path");
    hit.setAttribute("d", d);
    hit.setAttribute("fill", "none");
    hit.setAttribute("stroke", "transparent");
    hit.setAttribute("stroke-width", "14");
    hit.style.cursor = "pointer";
    hit.addEventListener("pointerdown", (event) => {
      event.stopPropagation();
      selected = {type: "link", link};
      showDetail();
      draw();
    });
    world.appendChild(hit);
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", d);
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", COLOR[link.kind]);
    path.setAttribute("stroke-width", hot && (focus || (selected && selected.type === "link")) ? 2.4 : 1.05);
    path.setAttribute("stroke-linecap", "round");
    if (link.kind === "cites") path.setAttribute("stroke-dasharray", "4 4");
    path.setAttribute("opacity", hot ? ((focus || (selected && selected.type === "link")) ? 0.95 : 0.45) : 0.05);
    path.style.pointerEvents = "none";
    world.appendChild(path);
  });
  for (const node of nodes) {
    const g = document.createElementNS("http://www.w3.org/2000/svg", "g");
    g.dataset.id = node.id;
    g.style.cursor = "pointer";
    const dim = focus && focus !== node.id && !visibleLinks().some((link) => link.source === node.id && link.target === focus || link.target === node.id && link.source === focus);
    const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    rect.setAttribute("x", node.x - node.w / 2);
    rect.setAttribute("y", node.y - node.h / 2);
    rect.setAttribute("width", node.w);
    rect.setAttribute("height", node.h);
    rect.setAttribute("rx", 16);
    rect.setAttribute("fill", node.side === "cn" ? "#fffdf8" : "#f4f7f8");
    rect.setAttribute("stroke", selected && selected.type === "node" && selected.id === node.id ? "#1c1915" : (node.side === "cn" ? "#c4b8a8" : "#b7c4c8"));
    rect.setAttribute("stroke-width", selected && selected.type === "node" && selected.id === node.id ? 2 : 1);
    rect.setAttribute("opacity", dim ? 0.35 : 1);
    const text = document.createElementNS("http://www.w3.org/2000/svg", "text");
    text.setAttribute("x", node.x);
    text.setAttribute("y", node.y + 4);
    text.setAttribute("text-anchor", "middle");
    text.setAttribute("font-size", "13");
    text.setAttribute("fill", "#1c1915");
    text.setAttribute("opacity", dim ? 0.35 : 1);
    text.textContent = node.label;
    g.appendChild(rect); g.appendChild(text);
    g.addEventListener("pointerdown", (event) => {
      event.stopPropagation();
      drag = node.id;
      svg.classList.add("dragging");
      svg.setPointerCapture(event.pointerId);
      selected = {type: "node", id: node.id};
      showDetail();
      draw();
    });
    world.appendChild(g);
  }
}

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
}

function showDetail() {
  detail.classList.toggle("has", !!selected);
  detail.replaceChildren();
  if (!selected) {
    detail.appendChild(el("p", label('点选条文或连线。', 'Select a provision or link.'), "empty"));
    return;
  }
  if (selected.type === "node") {
    const node = DATA.nodes.find((item) => item.id === selected.id);
    detail.appendChild(el("p", node.side === "cn" ? label('中国', 'China') : label('越南', 'Vietnam'), "kicker"));
    detail.appendChild(el("h3", node.full));
    detail.appendChild(el("p", node.law, "empty"));
    const link = el("a", label('查阅原文', 'Read original text'));
    link.href = readerUrl(node.url);
    link.className = "goto";
    detail.appendChild(link);
    const related = DATA.links.filter((item) => show.has(item.kind) && (item.source === node.id || item.target === node.id));
    if (!related.length) {
      detail.appendChild(el("p", label('当前筛选下没有向外的连线。', 'No links under the current filters.'), "empty"));
      return;
    }
    for (const item of related) {
      const otherId = item.source === node.id ? item.target : item.source;
      const other = DATA.nodes.find((entry) => entry.id === otherId);
      const block = el("div", null, "net-rel");
      block.appendChild(el("b", NAME[item.kind], null));
      block.style.color = COLOR[item.kind];
      if (item.question) block.appendChild(el("div", item.question));
      block.appendChild(el("div", label('连到 ', 'Linked to ') + (other ? other.full : otherId)));
      block.appendChild(el("div", item.note));
      detail.appendChild(block);
    }
    return;
  }
  const item = selected.link;
  const a = DATA.nodes.find((node) => node.id === item.source);
  const b = DATA.nodes.find((node) => node.id === item.target);
  detail.appendChild(el("p", NAME[item.kind], "kicker"));
  detail.appendChild(el("h3", (a ? a.label : "") + " — " + (b ? b.label : "")));
  if (item.question) detail.appendChild(el("p", item.question));
  detail.appendChild(el("p", item.note));
  if (a) {
    const left = el("a", a.full); left.href = readerUrl(a.url); left.className = "goto";
    detail.appendChild(left);
  }
  if (b) {
    const right = el("a", b.full); right.href = readerUrl(b.url); right.className = "goto";
    detail.appendChild(document.createElement("br"));
    detail.appendChild(right);
  }
}

document.querySelectorAll(".net-tools button[data-kind]").forEach((button) => {
  button.addEventListener("click", () => {
    const kind = button.dataset.kind;
    if (show.has(kind)) show.delete(kind); else show.add(kind);
    button.classList.toggle("on", show.has(kind));
    draw();
    if (selected) showDetail();
  });
});
document.getElementById("net-q").addEventListener("change", (event) => {
  questionId = event.target.value;
  laidOutFor = null;
  tx = 0; ty = 0; scale = 1;
  selected = null;
  showDetail();
  draw();
});
document.getElementById("net-reset").addEventListener("click", () => {
  tx = 0; ty = 0; scale = 1;
  laidOutFor = null;
  selected = null;
  showDetail();
  draw();
});
svg.addEventListener("pointerdown", (event) => {
  if (event.target !== svg) return;
  pan = {x: event.clientX, y: event.clientY, tx, ty, moved: false};
  svg.classList.add("dragging");
});
svg.addEventListener("pointermove", (event) => {
  if (drag) {
    const at = point(event);
    const node = DATA.nodes.find((item) => item.id === drag);
    node.x = at.x; node.y = at.y;
    draw();
    return;
  }
  if (!pan) return;
  if (Math.hypot(event.clientX - pan.x, event.clientY - pan.y) > 3) pan.moved = true;
  tx = pan.tx + (event.clientX - pan.x);
  ty = pan.ty + (event.clientY - pan.y);
  applyView();
});
function endDrag(event) {
  if (pan && !pan.moved && event && event.type === "pointerup") {
    selected = null;
    showDetail();
    draw();
  }
  drag = null; pan = null;
  svg.classList.remove("dragging");
}
svg.addEventListener("pointerup", endDrag);
svg.addEventListener("pointercancel", endDrag);
svg.addEventListener("wheel", (event) => {
  event.preventDefault();
  const next = Math.min(2.8, Math.max(0.45, scale * (event.deltaY < 0 ? 1.08 : 0.92)));
  scale = next;
  applyView();
}, {passive: false});
draw();
"""


def chips(rows, color: str, mode: str = "show") -> str:
    return "".join(
        f'<a class="chip" style="--c:{color}" href="{esc(provision_href(row["id"], mode, {"a": ["cn"], "b": ["vn"]}))}">{esc(node_name(row))}</a>'
        for row in rows
    )


def graph_page(conn, mode: str) -> bytes:
    question_rows = ordered_questions(conn)
    jumps = []
    sections = []
    for key, label, short, color in EDGE_DIMS:
        label, short = (label, short) if not UI_REQUEST.get() else {
            'common': ('Shared principles', 'Shared'), 'difference': ('Legal differences', 'Difference'),
            'boundary': ('Limits of application', 'Limit'),
        }[key]
        blocks = []
        for question in question_rows:
            notes, aspects = edge_notes(conn, question["id"], mode)
            if key not in notes:
                continue
            grouped = question_provisions(conn, question["id"], mode)
            if not grouped["cn"] or not grouped["vn"]:
                continue
            actions = ""
            row = aspects.get(key)
            if mode != "read" and row is not None and row["status"] == "draft":
                actions = decision_forms(f'/aspect/{question["id"]}/{key}', "审定通过", "排除")
            blocks.append(
                f'<article class="rel" id="{esc(question["id"])}-{key}">'
                f'<p class="rel-q">{esc(qtitle(question))}</p>'
                f'<div class="pair" style="--c:{color}">'
                f'<div class="side"><div class="side-k">中国</div>{chips(grouped["cn"], color, mode)}</div>'
                f'<div class="rail" style="--c:{color}"><span>{short}</span></div>'
                f'<div class="side"><div class="side-k">越南</div>{chips(grouped["vn"], color, mode)}</div>'
                f'</div><p class="note">{esc(notes[key])}</p>{actions}</article>'
            )
        jumps.append(f'<a href="#sec-{key}"><i style="background:{color}"></i>{label}</a>')
        empty = f'<p class="empty">{ui("现有摘录尚未形成该类关联。", "No relationships of this kind have been recorded for the excerpts.")}</p>' if not blocks else ''
        sections.append(
            f'<h2 id="sec-{key}"><i class="dot" style="background:{color}"></i>{label}'
            f'<span class="count">{len(blocks)}</span></h2>{empty}{"".join(blocks)}'
        )
    jumps.append(f'<a href="#sec-rank"><i style="background:#8a847c"></i>{ui("效力层级", "Legal authority")}</a>')
    laws = conn.execute(
        "SELECT jurisdiction, title, rank_label FROM instrument ORDER BY jurisdiction, title"
    ).fetchall()
    law_cards = "".join(
        f'<div class="law"><b>{esc(row["title"])}</b><span>{esc(PLACE_NAME.get(row["jurisdiction"], row["jurisdiction"]))} · {esc(row["rank_label"])}</span></div>'
        for row in laws
    )
    rank_blocks = []
    for question in question_rows:
        row = aspect_map(conn, question["id"], mode).get("rank")
        if row is None:
            continue
        actions = ""
        if mode != "read" and row["status"] == "draft":
            actions = decision_forms(f'/aspect/{question["id"]}/rank', "审定通过", "排除")
        rank_blocks.append(
            f'<article class="rel"><p class="rel-q">{esc(qtitle(question))}</p><p class="note">{esc(row["note_zh"])}</p>{actions}</article>'
        )
    rank_html = (
        f'<h2 id="sec-rank"><i class="dot" style="background:#8a847c"></i>{ui("效力层级", "Legal authority")}</h2>'
        f'<div class="laws">{law_cards}</div>'
        + ("".join(rank_blocks) if rank_blocks else "")
    )
    shown_ids = []
    for question in question_rows:
        grouped = question_provisions(conn, question["id"], mode)
        shown_ids.extend(row["id"] for side in grouped.values() for row in side)
    title = ui('法条关联', 'Provision relationships')
    body = (
        f'<h1>{title}</h1>{network_html(conn, mode, question_rows)}'
        f'<h2>{ui("逐条对照", "Compare provisions")}</h2>'
        f'<div class="jumps">{"".join(jumps)}</div>'
        f'{"".join(sections)}{rank_html}{cite_block(conn, sorted(set(shown_ids)), mode)}'
    )
    return page(title, body, current='graph', mode=mode)


def cite_block(conn, provision_ids: list[str], mode: str = "show") -> str:
    if not provision_ids:
        return ""
    marks = ",".join("?" for _ in provision_ids)
    rows = conn.execute(
        f"""SELECT sp.number_label AS src_label, sp.id AS src_id, sp.number AS src_number,
                  dp.number_label AS dst_label, dp.id AS dst_id, dp.number AS dst_number, sp.body AS src_body
            FROM edge e
            JOIN provision sp ON sp.id = e.src_id
            JOIN provision dp ON dp.id = e.dst_id
            WHERE e.kind = 'cites' AND e.status = 'resolved'
              AND e.src_id IN ({marks}) AND e.dst_id IN ({marks})
            ORDER BY sp.id, dp.number""",
        [*provision_ids, *provision_ids],
    ).fetchall()
    rows = [row for row in rows if not citation_quarantined(row["src_id"], row["dst_id"], row["src_body"])]
    head = (f'<h2>{ui("既有解析引用", "Resolved citations")}</h2>'
            f'<p class="count">{ui("已隔离已知错连；其余关系仍须核对目标法律及条款。", "Known incorrect links are excluded. Verify the target instrument and provision for every remaining citation.")}</p>')
    if not rows:
        return head + f'<p class="empty">{ui("已关联条文之间没有相互引用。", "No citations between the linked provisions.")}</p>'
    items = "".join(
        '<div class="pair">'
        f'<a class="chip" style="--c:#1f4d3a" href="{esc(provision_href(row["src_id"], mode))}">{esc(node_name(row_for_cite(row, "src")))}</a>'
        f'<div class="rail" style="--c:#8a847c"><span>{ui("引用", "Cites")}</span></div>'
        f'<a class="chip" style="--c:#1f4d3a" href="{esc(provision_href(row["dst_id"], mode))}">{esc(node_name(row_for_cite(row, "dst")))}</a>'
        "</div>"
        for row in rows
    )
    return head + f'<div class="rel"><div class="flow">{items}</div></div>'


def row_for_cite(row, side: str):
    return {
        "id": row["src_id"] if side == "src" else row["dst_id"],
        "number_label": row["src_label"] if side == "src" else row["dst_label"],
        "number": row["src_number"] if side == "src" else row["dst_number"],
    }


def map_payload(conn) -> dict:
    counts = {
        row["instrument_id"]: row["n"]
        for row in conn.execute("SELECT instrument_id, count(*) AS n FROM provision GROUP BY instrument_id")
    }
    laws = []
    for row in conn.execute("SELECT id, title, jurisdiction FROM instrument ORDER BY jurisdiction, id"):
        laws.append({
            "id": row["id"],
            "title": row["title"],
            "face": LAW_FACE.get(row["id"], row["title"]),
            "side": row["jurisdiction"],
            "n": counts.get(row["id"], 0),
        })
    buckets: dict[str, list[str]] = {}
    for row in conn.execute(
        """SELECT f.question_id, p.instrument_id
           FROM finding f
           JOIN provision p ON p.id = f.provision_id
           WHERE f.status != 'rejected' AND f.provision_id IS NOT NULL
           GROUP BY f.question_id, p.instrument_id"""
    ):
        buckets.setdefault(row["question_id"], []).append(row["instrument_id"])
    rows = ordered_questions(conn)
    catalog, membership = question_topics(conn, rows)
    topics = [{key: topic[key] for key in ("key", "title", "position")} for topic in catalog]
    questions = []
    for question in rows:
        topic = membership[question["id"]]
        questions.append({
            "id": question["id"],
            "text": qtitle(question),
            "topic": topic,
            "laws": buckets.get(question["id"], []),
        })
    rank = {law_id: index for index, law_id in enumerate(MATRIX_LAWS)}
    laws.sort(key=lambda law: rank.get(law["id"], 99))
    return {"laws": laws, "questions": questions, "topics": topics}


def _map_gloss(text: str) -> str:
    gloss = gloss_face(text or "")
    if len(gloss) > 180:
        return gloss[:180] + "…"
    return gloss


def map_law_payload(conn, law_id: str) -> dict | None:
    if not law_id or "/" in law_id or "\\" in law_id or ".." in law_id:
        return None
    law = conn.execute("SELECT id FROM instrument WHERE id = ?", (law_id,)).fetchone()
    if law is None:
        return None

    def pack_row(row, include_law: bool) -> dict:
        valid_digest = quote_source_valid(row)
        item = {
            "id": row["id"],
            "n": row["number"],
            "label": node_name(row),
            "gloss": _map_gloss(row["gloss_zh"]) if valid_digest and row["gloss_zh"] else "",
            "status": row["digest_status"] if valid_digest else None,
        }
        if include_law:
            item["law"] = row["instrument_id"]
        return item

    articles = [
        pack_row(row, False)
        for row in conn.execute(
            """SELECT p.id, p.instrument_id, p.number, p.number_label, p.body, p.body_sha256,
                      d.gloss_zh, d.status AS digest_status, d.quote, d.quote_start, d.quote_end
               FROM provision p
               LEFT JOIN digest d ON d.provision_id = p.id AND d.status != 'rejected'
               WHERE p.instrument_id = ?
               ORDER BY p.number""",
            (law_id,),
        )
    ]
    known = {item["id"] for item in articles}
    question_ids = [
        row["question_id"]
        for row in conn.execute(
            """SELECT DISTINCT f.question_id
               FROM finding f
               JOIN provision p ON p.id = f.provision_id
               WHERE p.instrument_id = ?
                 AND f.status != 'rejected'
                 AND f.provision_id IS NOT NULL""",
            (law_id,),
        )
    ]
    questions = []
    others = []
    seen_other = set()
    if question_ids:
        marks = ",".join("?" * len(question_ids))
        grouped: dict[str, list[str]] = {}
        seen_pair = set()
        for row in conn.execute(
            f"""SELECT f.question_id, p.id, p.instrument_id, p.body, p.body_sha256,
                       p.number, p.number_label, d.gloss_zh, d.status AS digest_status,
                       d.quote, d.quote_start, d.quote_end
                FROM finding f
                JOIN provision p ON p.id = f.provision_id
                LEFT JOIN digest d ON d.provision_id = p.id AND d.status != 'rejected'
                WHERE f.status != 'rejected'
                  AND f.provision_id IS NOT NULL
                  AND f.question_id IN ({marks})
                ORDER BY f.question_id, p.instrument_id, p.number""",
            question_ids,
        ):
            pair = (row["question_id"], row["id"])
            if pair in seen_pair:
                continue
            seen_pair.add(pair)
            grouped.setdefault(row["question_id"], []).append(row["id"])
            if row["id"] in known or row["id"] in seen_other:
                continue
            seen_other.add(row["id"])
            others.append(pack_row(row, True))
        for question_id in question_ids:
            questions.append({"id": question_id, "arts": grouped.get(question_id, [])})
    cites = [
        [row["src_id"], row["dst_id"]]
        for row in conn.execute(
            """SELECT e.src_id, e.dst_id, s.body AS src_body
               FROM edge e
               JOIN provision s ON s.id = e.src_id
               JOIN provision d ON d.id = e.dst_id
               WHERE e.kind = 'cites' AND e.status = 'resolved' AND e.dst_id IS NOT NULL
                 AND s.instrument_id = ? AND d.instrument_id = ?""",
            (law_id, law_id),
        )
        if not citation_quarantined(row["src_id"], row["dst_id"], row["src_body"])
    ]
    result = {"articles": articles, "others": others, "cites": cites, "questions": questions}
    if has_table(conn, "research_relation"):
        result["model_relations"] = load_relations(conn, law_id)
    return result


def map_page(conn) -> bytes:
    payload = map_payload(conn)
    data = (
        json.dumps(payload, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    have = {law["side"] for law in payload["laws"]}
    side_order = [code for code in SHELF_ORDER if code in have]
    side_order.extend(code for code in sorted(have) if code not in side_order)
    placed = set()
    buttons = [f'<button type="button" data-view="all">{ui("全部法域", "All jurisdictions")}</button>']
    for label, codes in FAMILIES:
        members = [code for code in codes if code in have]
        if not members:
            continue
        placed.update(members)
        buttons.append(f'<p class="family">{esc(label)}</p>')
        buttons.extend(
            f'<button type="button" data-view="{esc(code)}">{esc(place_label(code))}</button>'
            for code in members
        )
    for code in side_order:
        if code in placed:
            continue
        buttons.append(
            f'<button type="button" data-view="{esc(code)}">{esc(place_label(code))}</button>'
        )
    buttons = "".join(buttons)
    picker = ""
    html = f"""<!doctype html>
<html lang="{ui('zh', 'en')}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="/icon.png" type="image/png">
<script src="/research.js" defer></script>
<title>{ui('条文图谱', 'Provision map')} · {BRAND} · LexAtlas</title>
<style>
:root {{ color-scheme: light; }}
* {{ box-sizing: border-box; }}
html, body {{ height: 100%; margin: 0; }}
body {{
  display: flex;
  flex-direction: column;
  background: #f6f5f2;
  color: #1a1a19;
  font-family: "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans CJK SC", "Noto Sans SC", sans-serif;
  font-weight: 400;
  -webkit-font-smoothing: antialiased;
}}
a {{ color: inherit; }}
header {{
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 18px;
  padding: 10px 18px;
  background: #fff;
  border-bottom: 1px solid #e2e8ef;
}}
.brand {{
  font-size: 15px;
  font-weight: 560;
  letter-spacing: 0;
  color: #1a1a19;
  text-decoration: none;
  white-space: nowrap;
}}
.brand-wrap {{ position: relative; display: flex; align-items: center; gap: 10px; }}
.glance {{
  width: 36px; height: 36px; border-radius: 50%;
  border: 0; background: transparent; padding: 0; cursor: pointer; overflow: hidden;
}}
.glance img {{ width: 36px; height: 36px; display: block; object-fit: cover; }}
.glance-panel {{
  position: absolute; top: 40px; left: 0; width: 360px; max-width: calc(100vw - 32px);
  background: #fff; border: 1px solid #e6e6e4; border-radius: 12px;
  padding: 16px; box-shadow: 0 12px 32px rgba(26,26,25,.08); z-index: 6;
}}
.glance-panel p {{ margin: 0 0 10px; font-size: 14px; line-height: 1.6; }}
.glance-panel .nums {{ color: #6f6e68; font-size: 13px; }}
.search {{ position: relative; flex: 1; max-width: 420px; }}
.search input {{
  width: 100%;
  border: 1px solid #e1e1de;
  background: #fafafa;
  border-radius: 8px;
  padding: 8px 12px;
  font: inherit;
  font-size: 14px;
}}
#suggest {{
  position: absolute;
  z-index: 4;
  left: 0; right: 0; top: calc(100% + 4px);
  background: #fff;
  border: 1px solid #e6e6e4;
  border-radius: 8px;
  box-shadow: 0 8px 24px rgba(0,0,0,.08);
  padding: 4px;
}}
#suggest button {{
  display: block;
  width: 100%;
  text-align: left;
  border: 0;
  background: transparent;
  font: inherit;
  font-size: 13px;
  padding: 7px 8px;
  border-radius: 6px;
  cursor: pointer;
}}
#suggest button:hover {{ background: #f3f1ec; }}
nav {{ margin-left: auto; display: flex; gap: 16px; align-items: center; }}
nav a {{
  margin-left: 0;
  color: #6f6962;
  text-decoration: none;
  font-size: 15px;
  white-space: nowrap;
}}
nav a.on {{ color: #1a1a19; border-bottom: 2px solid #1a1a19; padding-bottom: 2px; }}
#stage {{ position: relative; flex: 1; min-height: 0; }}
canvas {{ width: 100%; height: 100%; display: block; cursor: grab; touch-action: none; }}
#switch, #zoom, #legend, #tip, #caption {{ position: absolute; }}
#caption {{
  top: 12px; left: 156px; right: 188px;
  margin: 0;
  padding: 6px 10px;
  background: rgba(246,245,242,.92);
  border-radius: 8px;
  color: #1a1a19;
  font-size: 14px;
  line-height: 1.55;
  pointer-events: none;
}}
#back {{
  position: absolute;
  top: 12px; right: 12px;
  z-index: 5;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 34px;
  padding: 0 14px 0 10px;
  border: 0;
  border-radius: 999px;
  background: #1a1a19;
  color: #fff;
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  box-shadow: 0 6px 16px rgba(26,26,25,.16);
}}
#back[hidden] {{ display: none; }}
#back svg {{ display: block; }}
#switch {{
  top: 12px; left: 12px; width: 132px;
  max-height: calc(100% - 24px);
  display: flex; flex-direction: column; gap: 6px;
  overflow-y: auto;
}}
#switch button, #zoom button {{
  border: 1px solid #e1e1de;
  background: rgba(255,255,255,.94);
  border-radius: 999px;
  padding: 6px 12px;
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  color: #3a3834;
}}
#switch button.on {{ background: #1a1a19; color: #fff; border-color: #1a1a19; }}
#switch button {{ flex: none; }}
#switch .family {{
  margin: 8px 4px 0;
  font-size: 12px;
  color: #6f6e68;
}}
#legend {{
  left: 156px; bottom: 12px;
  max-width: min(640px, calc(100% - 150px));
  color: #3a3834;
  font-size: 12px;
  line-height: 1.35;
  pointer-events: none;
  background: rgba(255,255,255,.94);
  border: 1px solid #e6e6e4;
  border-radius: 10px;
  padding: 8px 12px;
  display: grid;
  grid-template-columns: 1fr 1fr;
  column-gap: 16px;
  row-gap: 3px;
}}
#legend-note {{ grid-column: 1 / -1; }}
#legend .key {{ display: flex; align-items: center; gap: 8px; }}
#legend .key[hidden] {{ display: none; }}
#legend .dot {{
  width: 12px; height: 12px; border-radius: 50%; flex: 0 0 auto; box-sizing: border-box;
}}
#legend .dot.q {{ background: #fff; border: 1.5px solid #222; }}
#legend .dot.law {{ background: #161616; width: 16px; height: 16px; }}
#legend .dot.art {{ background: #242424; }}
#legend .dot.idle {{ background: #cfcfcf; }}
#legend .dot.other {{ background: #1e3a5f; }}
#legend .ln {{ width: 22px; height: 0; flex: 0 0 auto; }}
#legend .ln.has {{ border-top: 2px solid #b7b4ae; }}
#legend .ln.cite {{ border-top: 3px solid #1c1915; }}
#legend .ln.ask {{ border-top: 3px solid #d1242f; }}
#legend .ln.share {{ border-top: 2px solid #2f547a; }}
#legend-note {{ margin: 4px 0 0; color: #6f6962; }}
#zoom {{
  right: 12px; bottom: 12px;
  display: flex; align-items: center; gap: 6px;
}}
#count {{ color: #6f6962; font-size: 12px; margin-right: 4px; }}
#tip {{
  width: 300px;
  z-index: 6;
  background: #fff;
  border: 1px solid #e6e6e4;
  border-radius: 10px;
  box-shadow: 0 10px 28px rgba(0,0,0,.1);
  padding: 12px 14px 10px;
  pointer-events: auto;
}}
#tip.pin {{ z-index: 7; }}
#tip strong {{ display: block; font-size: 15px; line-height: 1.4; }}
#tip p {{ margin: 6px 0; color: #6f6962; font-size: 12px; line-height: 1.5; }}
#tip a {{
  display: inline-block;
  margin-top: 4px;
  padding: 6px 12px;
  background: #1f4d3a;
  color: #fff;
  border-radius: 999px;
  text-decoration: none;
  font-size: 13px;
}}
@media (max-width: 720px) {{
  header {{ flex-wrap: wrap; }}
  .search {{ order: 3; max-width: none; flex-basis: 100%; }}
  nav {{ margin-left: 0; }}
}}
</style>
<link rel="stylesheet" href="/research.css">
</head>
<body>
<header class="top">
  <a class="app-brand" href="/" aria-label="{ui('法域经纬 LexAtlas 首页', 'LexAtlas home')}"><img src="/icon.png" alt="" width="34" height="34">{ui(f'<span>{BRAND}<small>LexAtlas</small></span>', '<span>LexAtlas</span>')}</a>
  <nav class="nav" aria-label="{ui('主导航', 'Main navigation')}">{workspace_nav("map")}</nav>
</header>
<section class="map-intro" aria-label="{ui('图谱使用说明', 'Map instructions')}"><div><h1>{ui('条文图谱', 'Provision map')}</h1><p>{ui('选择法域，再点法律与条文，沿关联回到原文。', 'Select a jurisdiction, then follow links from instruments and provisions back to the source.')}</p></div>
  <form class="search" role="search" onsubmit="return false">
    <input id="q" type="search" placeholder="{ui('直接找法律、条文或问题', 'Find laws, provisions, or questions')}" autocomplete="off">
    <div id="suggest" hidden></div>
  </form>
</section>
<p class="map-publication" role="note">{ui('连线表示材料关联，不表示制度等同。', 'Links show related material, not equivalent legal rules.')}<a href="/workspace">{ui('按问题对照', 'Compare by question')} →</a></p>
<main id="stage" aria-label="{ui('交互图谱', 'Interactive map')}">
  <canvas id="c" aria-label="{ui('法律条文关系图', 'Map of relationships between legal provisions')}"></canvas>
  <p id="caption"></p>
  <button type="button" id="back" hidden>
    <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path d="M10 3.5 5.5 8 10 12.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
    <span id="back-label">{ui('返回总览', 'Back to overview')}</span>
  </button>
  <div id="switch">{buttons}{picker}<button type="button" id="more" hidden>{ui('继续展开', 'Show more')}</button></div>
  <div id="legend"></div>
  <div id="zoom"><span id="count"></span><button type="button" id="zout" aria-label="{ui('缩小', 'Zoom out')}">−</button><button type="button" id="zin" aria-label="{ui('放大', 'Zoom in')}">+</button></div>
  <div id="tip" hidden>
    <strong id="tip-title"></strong>
    <p id="tip-meta"></p>
    <p id="tip-gloss"></p>
    <a id="tip-open" href="/">{ui('查阅正文', 'Read original text')}</a>
  </div>
</main>
<noscript><p>{ui('交互图谱', 'Interactive map')}需要 JavaScript。你可以直接<a href="/library">{ui('浏览法规原文', 'browse the source library')}</a>或<a href="/workspace">查看{ui('问题对照', 'Compare')}</a>。</p></noscript>
<script type="application/json" id="map-data">{data}</script>
<script src="/map.js?v=26"></script>
</body>
</html>"""
    return html.encode("utf-8")


def login_page(target: str = "/review") -> bytes:
    return page("审核登录", '<h1>审核登录</h1><p>仅在服务环境启用审核令牌时可用。令牌不会写入数据库或URL。</p>'
                '<form class="task-form" method="post" action="/review/login">'
                '<label>审核令牌 <input type="password" name="token" autocomplete="current-password" required></label>'
                f'<input type="hidden" name="return" value="{esc(safe_return(target, "/review"))}">'
                '<button>登录审核</button></form>', mode="review")


class Handler(BaseHTTPRequestHandler):
    def _security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'")

    def end_headers(self) -> None:
        self._security_headers()
        super().end_headers()

    def _send(self, payload: bytes, status: int = 200, content_type: str = "text/html; charset=utf-8", cookie: str = "") -> None:
        request = UI_REQUEST.get()
        if content_type.startswith('text/html') and (request or b'?ui-language' in payload):
            payload = page_links(payload, request or self.path, bool(request))
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _redirect(self, target: str, cookie: str = "") -> None:
        self.send_response(303)
        self.send_header("Location", safe_return(target, "/review"))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _host(self) -> str:
        hosts = self.headers.get_all("Host", [])
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed.update({"127.0.0.1", "localhost"})
        if len(hosts) != 1 or hosts[0].lower() not in allowed:
            raise HTTPProblem(403, "<h1>Host不被允许</h1>")
        return hosts[0].lower()

    def _origin(self) -> None:
        host = self._host()
        origins = self.headers.get_all("Origin", [])
        if len(origins) != 1 or origins[0].lower() != f"http://{host}":
            raise HTTPProblem(403, "<h1>请求来源不被允许</h1>")

    def _session(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            sid = cookie["law_graph_review"].value if "law_graph_review" in cookie else ""
        except Exception:
            return None
        with SESSION_LOCK:
            now = time.time()
            for key in list(SESSIONS):
                if SESSIONS[key]["expires"] <= now:
                    del SESSIONS[key]
            session = SESSIONS.get(sid)
            token_hash = hashlib.sha256(os.environ.get("LAW_GRAPH_REVIEW_TOKEN", "").encode("utf-8")).hexdigest()
            if session and hmac.compare_digest(session["token_hash"], token_hash):
                return dict(session, sid=sid)
        return None

    def _form(self) -> dict:
        if self.headers.get("Transfer-Encoding"):
            raise HTTPProblem(400, "<h1>不支持流式请求体</h1>")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isdigit():
            raise HTTPProblem(400, "<h1>请求体长度无效</h1>")
        length = int(lengths[0])
        if length > MAX_BODY:
            raise HTTPProblem(413, "<h1>请求体超过16 KiB上限</h1>")
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            raise HTTPProblem(415, "<h1>仅接受表单请求</h1>")
        self.connection.settimeout(5)
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("incomplete")
            form = parse_qs(raw.decode("utf-8", "strict"), keep_blank_values=True, max_num_fields=12, errors="strict")
        except (ValueError, UnicodeError, OSError):
            raise HTTPProblem(400, "<h1>请求体无法解析</h1>")
        if any(len(values) != 1 for values in form.values()):
            raise HTTPProblem(400, "<h1>表单字段不能重复</h1>")
        return {key: values[0] for key, values in form.items()}

    def _problem(self, exc: HTTPProblem) -> None:
        self._send(page(f"{ui('请求未完成', 'Request did not complete')}", exc.body, mode=exc.mode, search_text=exc.search_text), exc.status)

    def do_GET(self) -> None:
        token = locale = None
        conn = None
        try:
            self._host()
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if parsed.path in ('/en', '/en/') or (parsed.path.startswith('/en/') and UI_PAGE.fullmatch(path[3:])):
                locale = UI_REQUEST.set(parsed.path + ('?' + parsed.query if parsed.query else ''))
                path = path[3:] or '/'
            query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32)
            assets = {"/map.js": ("map.js", "text/javascript; charset=utf-8"),
                      "/research.js": ("research.js", "text/javascript; charset=utf-8"),
                      "/research.css": ("research.css", "text/css; charset=utf-8"),
                      "/landing.css": ("landing.css", "text/css; charset=utf-8"),
                      "/landing.js": ("landing.js", "text/javascript; charset=utf-8"),
                      "/icon.png": ("icon.png", "image/png")}
            if path == "/net.js":
                self._send(NET_JS.encode("utf-8"), content_type="text/javascript; charset=utf-8")
                return
            if path in assets:
                name, mime = assets[path]
                asset = APP / name
                if not asset.is_file():
                    missing("资源")
                self._send(asset.read_bytes(), content_type=mime)
                return
            if path == "/privacy":
                self._send(privacy_page(english=bool(locale)).encode("utf-8"))
                return
            if path == "/guide/agents":
                from agent_guide import guide_body
                self._send(page(ui('Agent / Skill 接入文档', 'Agent and Skill setup guide'),
                                guide_body(english=bool(locale)), current='agents'))
                return
            if path == "/research":
                self._send(research_page())
                return
            if path == "/review" or path.startswith("/review/"):
                if not review_enabled():
                    missing("页面（审核未启用）")
                session = self._session()
                if path == "/review/login":
                    self._send(login_page((query.get("return") or ["/review"])[0]))
                    return
                if not session:
                    self._send(login_page(self.path), 401)
                    return
                token = REVIEW_CONTEXT.set(session)
            if not DB.exists():
                raise HTTPProblem(503, f"<h1>{ui('数据库尚未建立', 'The database has not been installed')}</h1>")
            conn = db()
            mode = "read" if path == "/read" or path.startswith("/read/") else "review" if path == "/review" or path.startswith("/review/") else "show"
            rest = path[len("/" + mode):] if mode in ("read", "review") else path
            if path == '/':
                self._send(landing(conn, english=bool(locale)).encode('utf-8'))
            elif path == "/workspace" or rest in ("", "/"):
                self._send(home(conn, mode, query))
            elif path == "/library":
                self._send(library_page(conn))
            elif rest.startswith("/q/"):
                self._send(question_page(conn, rest[3:], mode, query))
            elif rest.startswith("/p/"):
                def span(key):
                    raw = (query.get(key) or [""])[0]
                    if raw == "":
                        return None
                    if not raw.isdigit() or len(raw) > 10:
                        raise HTTPProblem(400, f"<h1>{ui('引文坐标无效', 'Invalid quote location')}</h1>")
                    return int(raw)
                self._send(neighbors(conn, rest[3:], span("start"), span("end"), mode, query))
            elif rest.startswith("/law/") and mode != "review":
                self._send(law_page(conn, rest[5:], mode, query))
            elif rest == "/search" and mode != "review":
                raw_page = (query.get("page") or ["1"])[0]
                page_no = int(raw_page) if raw_page.isdigit() and len(raw_page) <= 8 else 1
                self._send(search_page(conn, (query.get("q") or [""])[0], page_no, query, mode))
            elif rest == "/graph":
                self._send(graph_page(conn, mode))
            elif path == "/api/search":
                payload = catalog_search(conn, (query.get("q") or [""])[0])
                self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"), content_type="application/json; charset=utf-8")
            elif path.startswith("/map/law/"):
                body = map_law_payload(conn, path[len("/map/law/"):])
                self._send(json.dumps(body if body is not None else {"error": "missing"}, ensure_ascii=False).encode("utf-8"),
                           200 if body is not None else 404, "application/json; charset=utf-8")
            elif path == "/map":
                self._send(map_page(conn))
            elif path == "/audit":
                self._send(audit_page())
            elif path.startswith("/realm/"):
                self._send(realm_page(conn, path[len("/realm/"):]))
            elif path == "/cases":
                self._send(cases_page(query))
            elif path.startswith("/c/"):
                self._send(case_page(path[len("/c/"):], query))
            else:
                missing("页面")
        except HTTPProblem as exc:
            self._problem(exc)
        except ValueError:
            self._problem(HTTPProblem(400, f"<h1>{ui('请求参数无效', 'Invalid request parameters')}</h1>"))
        except Exception:
            self._problem(HTTPProblem(500, f"<h1>{ui('检索或读取未完成', 'Search or retrieval did not complete')}</h1><p>{ui('请保留原问题重试；没有据此生成法律结论。', 'Keep the original question and try again. No legal conclusion was generated.')}</p>",
                                      search_text=(locals().get("query", {}).get("q") or [""])[0]))
        finally:
            if conn is not None:
                conn.close()
            if token is not None:
                REVIEW_CONTEXT.reset(token)
            if locale is not None:
                UI_REQUEST.reset(locale)

    def do_POST(self) -> None:
        conn = None
        try:
            if not review_enabled():
                missing("审核入口（未启用）")
            self._origin()
            path = unquote(urlparse(self.path).path)
            if path == "/review/login":
                form = self._form()
                supplied = hashlib.sha256(form.get("token", "").encode("utf-8")).digest()
                expected = hashlib.sha256(os.environ["LAW_GRAPH_REVIEW_TOKEN"].encode("utf-8")).digest()
                if not hmac.compare_digest(supplied, expected):
                    raise HTTPProblem(401, "<h1>审核令牌无效</h1>")
                sid = secrets.token_urlsafe(32)
                with SESSION_LOCK:
                    if len(SESSIONS) >= 256:
                        oldest = min(SESSIONS, key=lambda key: SESSIONS[key]["expires"])
                        del SESSIONS[oldest]
                    SESSIONS[sid] = {"csrf": secrets.token_urlsafe(32), "expires": time.time() + SESSION_TTL,
                                     "operator": "reviewer:" + secrets.token_hex(8), "token_hash": expected.hex()}
                self._redirect(form.get("return", "/review"),
                               f"law_graph_review={sid}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL}")
                return
            session = self._session()
            if session is None:
                raise HTTPProblem(401, "<h1>请先登录审核</h1>")
            form = self._form()
            if not hmac.compare_digest(form.get("csrf", "").encode("utf-8"), session["csrf"].encode("utf-8")):
                raise HTTPProblem(403, "<h1>CSRF校验失败</h1>")
            if path == "/review/logout":
                with SESSION_LOCK:
                    SESSIONS.pop(session["sid"], None)
                self._redirect("/review/login", "law_graph_review=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
                return
            parts = path.strip("/").split("/")
            table, values, where = "", (), ""
            if len(parts) == 3 and parts[0] in ("finding", "comparison", "digest", "country_note") and parts[2] in ("accept", "reject"):
                table = parts[0]
                key = "id" if table == "finding" else "provision_id" if table == "digest" else "question_id"
                if table == "finding" and not parts[1].isdigit():
                    raise HTTPProblem(400, "<h1>摘录ID无效</h1>")
                where, values = f"{key} = ?", (parts[1],)
            elif len(parts) == 4 and parts[0] == "aspect" and parts[2] in DIM_KEYS and parts[3] in ("accept", "reject"):
                table, where, values = "aspect", "question_id = ? AND dimension = ?", (parts[1], parts[2])
            else:
                missing("审核对象")
            if form.get("expected_status") != "draft":
                raise HTTPProblem(409, "<h1>原状态无效，请刷新后审核</h1>")
            reason = form.get("reason", "").strip()
            if len(reason) > 2000 or (parts[-1] == "reject" and not reason):
                raise HTTPProblem(400, "<h1>排除必须填写理由，最多2000字符</h1>")
            conn = db(writable=True)
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(f"SELECT * FROM {table} WHERE {where}", values).fetchone()
            if row is None:
                missing("审核对象")
            if row["status"] != form["expected_status"]:
                raise HTTPProblem(409, "<h1>对象状态已改变，请刷新后审核</h1>")
            snapshot = dict(row)
            if table in ("finding", "digest"):
                original = conn.execute('''SELECT p.body, p.body_sha256, i.jurisdiction AS source_side
                                           FROM provision p JOIN instrument i ON i.id=p.instrument_id
                                           WHERE p.id=?''', (row["provision_id"],)).fetchone()
                snapshot["body_sha256"] = original["body_sha256"] if original else None
                if parts[-1] == "accept":
                    if original is None or not quote_source_valid(dict(row, **dict(original))):
                        raise HTTPProblem(409, "<h1>引文或正文版本无法核验，不能审定</h1>")
                    if table == "finding" and (row["jurisdiction"] != original["source_side"]
                            or conn.execute("SELECT id FROM question WHERE id=?", (row["question_id"],)).fetchone() is None):
                        raise HTTPProblem(409, "<h1>摘录的法域或问题来源无法核验，不能审定</h1>")
            if table == "comparison" and parts[-1] == "accept":
                if comparison_dependency_problem(conn, row, row["question_id"], accepted_only=True):
                    raise HTTPProblem(409, "<h1>对照说明的摘录依赖尚未全部审定或来源无法核验，不能审定</h1>")
            object_json = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
            version = hashlib.sha256(object_json.encode("utf-8")).hexdigest()
            status = "accepted" if parts[-1] == "accept" else "rejected"
            fields = "status = ?" + (", reject_reason = ?" if "reject_reason" in row.keys() else "")
            update_values = (status, reason if status == "rejected" else None) if "reject_reason" in row.keys() else (status,)
            changed = conn.execute(f"UPDATE {table} SET {fields} WHERE {where} AND status = ?", (*update_values, *values, "draft"))
            if changed.rowcount != 1:
                raise HTTPProblem(409, "<h1>并发审核冲突，请刷新</h1>")
            # Created only after authentication, CSRF, origin and object-state checks.
            conn.execute('''CREATE TABLE IF NOT EXISTS review_audit (
                            id INTEGER PRIMARY KEY, object_type TEXT NOT NULL, object_id TEXT NOT NULL,
                            operator TEXT NOT NULL, reviewed_at TEXT NOT NULL, old_status TEXT NOT NULL,
                            new_status TEXT NOT NULL, reason TEXT NOT NULL, object_version TEXT NOT NULL,
                            object_snapshot TEXT NOT NULL)''')
            conn.execute('''INSERT INTO review_audit
                            (object_type, object_id, operator, reviewed_at, old_status, new_status, reason, object_version, object_snapshot)
                            VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'), ?, ?, ?, ?, ?)''',
                         (table, ":".join(values), session["operator"], "draft", status, reason or "审定通过", version, object_json))
            conn.commit()
            target = "/review/q/" + route_id(row["question_id"]) if "question_id" in row.keys() else "/review"
            self._redirect(form.get("return", target))
        except HTTPProblem as exc:
            if conn is not None:
                conn.rollback()
            self._problem(exc)
        except (ValueError, UnicodeError):
            if conn is not None:
                conn.rollback()
            self._problem(HTTPProblem(400, "<h1>审核请求无效</h1>"))
        except Exception:
            if conn is not None:
                conn.rollback()
            self._problem(HTTPProblem(500, "<h1>审核未完成，未提交状态变更</h1>"))
        finally:
            if conn is not None:
                conn.close()

    def log_message(self, fmt: str, *args) -> None:
        # Do not put questions, tokens or cookies in request logs.
        print(f"viewer {self.address_string()} request", flush=True)


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"viewer http://127.0.0.1:{PORT}/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
