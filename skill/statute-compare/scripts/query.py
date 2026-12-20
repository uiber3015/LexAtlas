"""只读查出一次对照所需的摘录。不写库，不调用模型。"""
from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import sys
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DB = Path(os.environ.get("LAW_GRAPH_DB", ROOT / "data" / "pilot.sqlite"))
VIEWER = ROOT / "app" / "viewer.py"
BASE = "http://127.0.0.1:8092"
sys.path.insert(0, str(ROOT / "app"))
from common import case_material_info, citation_quarantined, display_text, locate_quote, sha256  # noqa: E402
from refined_data import fingerprint, has_table, load_summary, load_case_quality, case_question_identity

SIDES = ("cn", "kr", "in", "sa", "mm", "th", "vn")
NAMES = {
    "cn": "中国", "kr": "韩国", "in": "印度", "sa": "沙特",
    "mm": "缅甸", "th": "泰国", "vn": "越南",
}
PER_SIDE = 5
HIDDEN = {"q8"}
GENERIC_TERMS = {
    "连带责任", "연대하여", "liable", "liability", "contribute", "contributory",
    "ความรับผิด", "责任", "책임", "事由", "事项", "内容", "差异", "区别", "权益", "权利", "有限责任",
}
CREDITOR_TERMS = {
    "债权人", "债权", "creditor", "creditors", "chủ nợ", "채권자", "เจ้าหนี้",
    "دائن", "دائني",
}
DISCLAIMER = re.compile(r"并未直接|而非直接|不是直接|不直接规定|并非直接|不构成直接")
CONSEQUENCE = re.compile(
    r"责任|赔偿|连带|债务|债权人|책임|손해|채무|채권|변제|liable|liability|debt|creditor|"
    r"مسؤول|دائن|دين|ความรับผิด|หนี้|เจ้าหนี้|chịu trách nhiệm|nghĩa vụ|chủ nợ"
)


def fail(message: str) -> None:
    json.dump({"status": "error", "message": message}, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    raise SystemExit(1)


def connect() -> sqlite3.Connection:
    if not DB.is_file():
        raise FileNotFoundError(f"找不到库 {DB}")
    conn = sqlite3.connect(f"{DB.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


@lru_cache(maxsize=2)
def _literal_tree(source: str):
    return ast.parse(source)


def literal(name: str):
    tree = _literal_tree(VIEWER.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == name:
                return ast.literal_eval(node.value)
    raise ValueError(f"viewer.py 里没有 {name}")


def norm(text: str) -> str:
    return re.sub(r"[\s，。、；：？！,.;:?!（）()《》〈〉「」“”\"']+", "", text or "")


def bigrams(text: str) -> set[str]:
    text = norm(text)
    return {text[i:i + 2] for i in range(len(text) - 1)}


# 原文收录的21法域不等于七国问题摘录已覆盖的范围。
ALIASES = (
    ("cn", ("中华人民共和国", "中国", "我国", "China")),
    ("kr", ("大韩民国", "韩国", "South Korea")),
    ("in", ("印度共和国", "印度", "India")),
    ("sa", ("沙特阿拉伯", "沙特", "Saudi Arabia")),
    ("mm", ("缅甸", "Myanmar")),
    ("th", ("泰王国", "泰国", "Thailand")),
    ("vn", ("越南", "Vietnam")),
    ("us", ("美利坚合众国", "美国", "United States", "USA", "US")),
    ("jp", ("日本", "Japan")),
    ("ru", ("俄罗斯联邦", "俄罗斯", "Russia")),
    ("de", ("德国", "Germany")),
    ("au", ("澳大利亚", "澳洲", "Australia")),
    ("my", ("马来西亚", "Malaysia")),
    ("br", ("巴西", "Brazil")),
    ("id", ("印度尼西亚", "印尼", "Indonesia")),
    ("sg", ("新加坡", "Singapore")),
    ("nl", ("荷兰", "Netherlands")),
    ("ae", ("阿拉伯联合酋长国", "阿联酋", "United Arab Emirates", "UAE")),
    ("gb", ("联合王国", "英国", "United Kingdom", "UK")),
    ("ca", ("加拿大", "Canada")),
    ("fr", ("法国", "France")),
)
# 常见未收录国名也应明确拒绝，不能当作未指定法域。
OUTSIDE_ALIASES = (
    ("es", ("西班牙", "Spain")), ("it", ("意大利", "Italy")),
    ("nz", ("新西兰", "New Zealand")), ("ph", ("菲律宾", "Philippines")),
)
ALIAS_CODES = {
    name.casefold(): code for code, names in ALIASES + OUTSIDE_ALIASES for name in names
}
COUNTRY_RE = re.compile("|".join(
    (r"(?<![A-Za-z])" + re.escape(name) + r"(?![A-Za-z])")
    if name.isascii() else re.escape(name)
    for name in sorted(ALIAS_CODES, key=len, reverse=True)
), re.I)
SHORT_COUNTRIES = {"美": "us", "韩": "kr", "印": "in", "越": "vn", "泰": "th",
                   "英": "gb", "日": "jp", "德": "de", "法": "fr"}
NEGATIVE_SCOPE = re.compile(
    r"不是|并非|不要|无需|不用|不必|不需要|不想|不(?:包括|包含|考虑|查询|查|问|讨论|比较|涉及)|排除|除去|除$|"
    r"\b(?:do\s+not|don't|exclude|excluding|ignore|not\s+(?:query|ask|include|discuss))\b", re.I
)
EXCLUDE_TOPIC = re.compile(
    r"^\s*(?:(?:但是|可是|不过|但|but\b|however\b)\s*)?(?:请|本次|这次)?\s*"
    r"(?:不要|无需|不用|不必|不需要|不讨论|不考虑|不问|不查|不想(?:讨论|问|查)?|"
    r"不包括|不包含|不涉及|除去|排除|忽略|别(?:谈|问|讨论)|"
    r"(?:do\s+not|don't)\s+(?:query|ask|include|discuss|compare)|exclude\b|ignore\b)", re.I
)
POSITIVE_CUE = re.compile(r"只(?:问|回答|讨论|查|考虑)|仅(?:问|回答|查)|而是|改问|\bonly\s+(?:query|ask|discuss)\b", re.I)


def besides_additive(text: str) -> bool:
    """有限词法识别补充询问，不推断法律语义。"""
    tail = re.split(r"[。？！?；;\n]", text, maxsplit=1)[0]
    return bool(re.search(r"还|也|另外|其他|其它", tail))


def topic_excluded(text: str) -> bool:
    if EXCLUDE_TOPIC.search(text):
        return True
    return bool(re.match(r"\s*除了", text) and not besides_additive(text) and
                re.search(r"之外|以外|除外|外", text))


UNMATURED = re.compile(
    r"(?:出资|缴资).{0,10}(?:还没|尚未|未|没有).{0,5}(?:到期|届期)|"
    r"(?:未届|未到|尚未届|尚未到).{0,5}(?:出资期限|缴资期限)|未届期"
)
EARLY_CONTRIBUTION = re.compile(r"提前.{0,4}(?:出资|缴纳|缴资)|出资.{0,4}加速到期")
DELAY_COMPENSATION = re.compile(r"授权.{0,6}(?:延迟|延误)|(?:延迟|延误).{0,6}授权")


def lexical_guards(text: str) -> list[str]:
    guards = []
    if UNMATURED.search(text) and EARLY_CONTRIBUTION.search(text):
        guards.append("unmatured_early_contribution")
    if DELAY_COMPENSATION.search(text) and re.search(r"补偿|赔偿", text):
        guards.append("authorization_delay_compensation")
    return guards


def country_mentions(text: str) -> list[dict]:
    matches = [(match.start(), match.end(), ALIAS_CODES[match.group().casefold()])
               for match in COUNTRY_RE.finditer(text)]
    for match in re.finditer(r"中[美韩印越泰英日德法]", text):
        if not any(start < match.end() and end > match.start() for start, end, _ in matches):
            matches.extend(((match.start(), match.start() + 1, "cn"),
                            (match.start() + 1, match.end(), SHORT_COUNTRIES[match.group()[1]])))
    result = []
    for start, end, code in sorted(matches):
        prefix = re.split(r"[。？！?；;，,\n]", text[:start])[-1]
        prefix = POSITIVE_CUE.split(prefix)[-1]
        # “除了韩国外中国”中的“外”结束排除范围。
        prefix = re.split(r"(?:之外|以外|除外|外)", prefix)[-1]
        besides = "除了" in prefix and not besides_additive(text[text.rfind("除了", 0, start):])
        negative = bool(NEGATIVE_SCOPE.search(prefix)) or besides or bool(re.match(
            r"\s*(?:的?法(?:律|域)?)?\s*(?:除外|不查|不考虑)", text[end:]
        ))
        result.append({"code": code, "start": start, "end": end, "excluded": negative})
    return result


def sides_in(text: str) -> list[str]:
    """兼容入口：返回正向点名的法域，包括问题层未支持的法域。"""
    return list(dict.fromkeys(item["code"] for item in country_mentions(text) if not item["excluded"]))


def catalog_path(rows: list[dict]) -> str | None:
    path = "skill/statute-compare/wiki/_index.md"
    try:
        with (ROOT / path).open(encoding="utf-8") as index:
            header = index.readline().strip()
    except (OSError, UnicodeError):
        return None
    return path if header == f"<!-- questions:{fingerprint(rows)} -->" else None


def questions(conn) -> tuple[list[dict], dict]:
    titles = literal("QUESTION_TITLE")
    faces = literal("LAW_FACE")
    metadata = {}
    if has_table(conn, "qset_question"):
        metadata = {item["question_id"]: dict(item) for item in conn.execute("SELECT * FROM qset_question")}
    rows = []
    for row in conn.execute("SELECT * FROM question"):
        meta = metadata.get(row["id"], {})
        if row["id"] in HIDDEN or meta.get("decision") == "retire":
            continue
        terms = []
        for column in row.keys():
            if column.endswith("_terms"):
                terms.extend(json.loads(row[column] or "[]"))
        side_terms = {}
        for code in SIDES:
            column = f"{code}_terms"
            side_terms[code] = [
                term for term in json.loads(row[column] or "[]") if term
            ] if column in row.keys() else []
        rows.append({
            "id": row["id"],
            "text": row["text"],
            "title": meta.get("title") or titles.get(row["id"], row["text"]),
            "terms": [term for term in terms if term],
            "side_terms": side_terms,
        })
    rows.sort(key=lambda item: int(item["id"][1:]))
    return rows, faces


COMPARISON_TERMS = {
    "不同", "异同", "差异", "区别", "差别", "不同之处", "不同点", "不一样",
    "相同", "相似", "比较", "对比", "对照", "请问", "有何",
}
FUNCTION_WORDS = sorted({
    *COMPARISON_TERMS,
    "有没有", "能不能", "要不要", "是不是", "可不可以", "算不算", "还不上",
    "什么样", "怎么样", "怎样", "怎么", "如何", "是否", "什么", "哪些",
    "可以", "能够", "不能", "不会", "没有", "不是", "还是", "之前", "之后",
    "以后", "以前", "里面", "其中", "我们", "他们", "你们", "帮我", "一份",
    "一下", "以及", "或者", "并且", "然后", "因为", "所以", "如果", "那么",
    "这个", "那个", "一个", "几个", "多少", "多久", "多长", "为什么", "怎么办",
    "干什么", "哪里", "这儿", "那里", "时候", "的话", "谁",
    *(name for _, names in ALIASES for name in names),
    *"了着过吗呢吧啊",
}, key=len, reverse=True)
FUNCTION_RE = re.compile("|".join(re.escape(word) for word in FUNCTION_WORDS), re.I)
# 只扩展检索视图；request和意图span始终保留用户原话。
SYNONYMS = (
    (re.compile(r"发明授权|invention patent", re.I), "发明专利"),
    (re.compile(r"独占权益.*(?:维持|多久)|发明专利.*(?:维持多久|有效期)", re.I), "发明专利期限"),
    (re.compile(r"商标.*(?:有效期|期限|续展)"), "注册商标"),
    (re.compile(r"利润分配|分配利润|利润分红"), "分红"),
    (re.compile(r"公司注册地址|公司注册地"), "公司住所"),
    (re.compile(r"trademark", re.I), "注册商标"),
)
NATURAL_RULES = {
    "q4": (r"外国人|外国企业|外国投资者|外商|外资|外方", r"成为股东|当股东|做股东|持股|入股|股东准入", r"转让|分红|股息|税率|质押|退出|表决"),
    "q27": (r"利润|分红|红利|股息|投资收益", r"汇出|汇回|汇往境外|汇到国外|转出境外", r"税率|扣税|预提税"),
    "q5": (r"股东会|股东大会|董事会|\b(?:directors?|board|shareholders?\s+meeting)\b", r"决定|决策|职权|权限|职责|分工|各.{0,3}(?:管|负责)|分别.{0,3}(?:管|负责)|能.{0,3}(?:做|管|干)|\b(?:authority|powers?|decide|decisions?)\b",
           r"任期|任职|选举|人数|成员|出席|票数|几票|几成|多少票|表决|投票|几个人|学校|大学|业主|劳动仲裁|business\s+judgment|商业判断"),
    "q6": (r"分红|派息|分配利润|利润分配|股息", r"亏损|补亏|补.{0,4}亏|亏.{0,5}补|公积金", r"汇出|汇回|境外|出境|税率|扣税"),
    "q10": (r"公司", r"住所|注册地址|注册地|办公.{0,6}(?:地点|地址|所在地)|办公.{0,6}(?:哪里|哪儿)", r"登记机关|哪个机关|哪个部门|登记费用"),
    "q13": (r"股权|股份", r"\A(?=.*(?:转让|出售|卖|转卖))(?=.*(?:其他股东|同意|点头|优先购买|先买|优先权))", r"增资|认缴|认购|所得税|税率|涨跌|交易所"),
    "q14": (r"股东|持股人|\b(?:shareholders?|stockholders?)\b", r"查阅权|知情权|\A(?=.*(?:查阅|查看|看|翻|调阅|阅读))(?=.*(?:账本|账簿|账册|章程|股东名册|财务报表|公司账))|\A(?=.*\b(?:inspect|inspection|view|access|examine)\b)(?=.*\b(?:books?\s+of\s+accounts?|(?:accounting|financial)\s+(?:books?|records)|(?:company|corporate)\s+(?:books?|records|articles)|articles\s+of\s+association|shareholders?\s+register)\b)", r"个人资料|个人信息|病历|医疗"),
    "q15": (r"股东会|股东大会", r"几成|几票|多少票|票数|多数|过半|三分之二|(?:表决|投票|同意|决议).{0,8}比例|比例.{0,8}(?:表决|投票|同意|决议)|多少.{0,8}(?:同意|表决)|几.{0,5}(?:同意|点头)|表决权.{0,6}多少", r"委托|代理投票|代为投票|任期|选举|出席|到场|召集|召开|通知"),
    "q21": (r"公司", r"\A(?=.*(?:签字|签约|签署|签合同|签协议))(?=.*(?:代表|谁|替|授权|越权|超出权限|超越权限))", r"代理投票|代为投票|股东投票|印花税|合同税|business\s+judgment|商业判断"),
    "q29": (r"股东(?!大会|会)", r"有限责任(?!\s*(?:公司|企业))|\A(?=.*有限责任\s*(?:公司|企业))(?=.*股东(?!大会|会).{0,16}(?:承担.{0,5}责任|偿还.{0,5}债务))|只.{0,8}(?:赔|付|承担|还).{0,10}(?:出资|认缴)|(?:出资|认缴).{0,12}(?:为限|上限)|责任.{0,5}上限", r"财产混同|人格混同|滥用|连带|未届期|未到期|尚未到期|加速到期"),
    "q60": (r"发明.{0,8}(?:专利|授权)|invention patent", r"几年|多少年|期限|多久|起算|申请日|授权日|到期|年限|years?|duration|term", r"著作权|作者|商标|诉讼时效|exhaustion|权穷竭"),
    "q64": (r"商标|trademark", r"几年|多少年|期限|多久|有效期|到期|续展|续期|还能续|年限|years?|duration|term|renew|expir", r"侵权|诉讼|近似|赔偿|撤销|无效宣告"),
    "q99": (r"仲裁裁决|仲裁结果|arbitral award", r"撤销|撤掉|set aside|annul", r"劳动仲裁|劳动争议|第三人|公司决议|多少钱|收费|诉讼费"),
    "q102": (r"注册资本|注册资金|最低资本|最低股本", r"最低|最少|下限|门槛|至少", r"缴纳期限|实缴期限|减资|资本充足率"),
    "q103": (r"董事会|董事", r"(?:最少|至少|最低).{0,8}(?:几人|几名|几位|几个|人数|多少人|多少名|多少位)|人数.{0,6}(?:最低|下限|最少)", r"独立董事|职工董事|出席|到场|投票|表决|同意|开会|决议|法定人数"),
    "q158": (r"外国投资者|外商投资企业|外资企业|外商|外资公司", r"\A(?=.*(?:租(?:用|赁)?(?:一块)?(?:土地|地块|地)|土地.{0,4}(?:租赁|承租)))(?=.*(?:最长|上限|多少年|几年|多久|多长时间|租期|租赁期限))", r"出租给|房租|房屋|租金|转租|续租|所有权|到期|提前解约"),
}
NATURAL_RULES = {qid: tuple(re.compile(pattern, re.I) for pattern in patterns)
                 for qid, patterns in NATURAL_RULES.items()}
CLARIFICATION_OPTIONS = {
    "shareholder_rights": ("股东权益涉及不同争点，请先选择要研究的具体问题；这些方向不是已命中的证据。",
                           ("q6", "q14", "q15", "q13", "q35", "q36", "q29")),
    "governance": ("请明确研究决策权限、表决门槛还是对外代表权限，不能仅按公司机关名称匹配。", ("q5", "q15", "q21")),
    "company_law": ("公司法包含设立、治理、股东权利和责任等多个争点，请选择具体研究方向。", ("q2", "q5", "q6", "q14", "q21", "q29")),
    "dividends": ("当前分红题主要研究补亏和公积金前提，请确认这是否是所问争点；不将它当作一般分红权答案。", ("q6",)),
    "patent_type": ("请先明确专利类型；当前期限题研究发明专利，不替代其他类型的期限。", ("q60",)),
}


def natural_ids(text: str) -> list[str]:
    if "unmatured_early_contribution" in lexical_guards(text):
        return []
    return [qid for qid, (subject, action, excluded) in NATURAL_RULES.items()
            if subject.search(text) and action.search(text) and not excluded.search(text)]


def broad_topic(text: str) -> str | None:
    if natural_ids(text):
        return None
    if re.search(r"(?:股东|持股人|投资人).{0,15}(?:权益|权利|权力)|(?:权益|权利).{0,10}股东", text):
        if not re.search(r"查阅|账簿|账本|优先购买|优先认缴|转让|有限责任(?!\s*(?:公司|企业))|公积金|亏损|认缴", text):
            return "shareholder_rights"
    if (re.search(r"公司治理|股东会|股东大会|董事会", text)
            and re.search(r"差异|区别|差别|不同|不一样|治理结构|有哪些权力|有哪些规定|有什么规定", text)
            and not re.search(r"任期|任职|成员|选举|出席|代理投票|决议|撤销|无效|回购|合并|分立|召集|通知", text)):
        return "governance"
    if (re.search(r"公司法|企业法", text) and re.search(r"差异|区别|差别|不同|不一样|有哪些|有什么|如何规定|怎么规定", text)
            and not re.search(r"出资|资本|股权|股份|股东会|董事会|债务|分红|查阅|账簿|代理|转让|住所|登记|设立|签字|签约|合并|分立|解散|清算", text)):
        return "company_law"
    if re.search(r"分红|分配利润|利润分配|股息|派息", text) and not re.search(r"公积金|亏损|补亏|亏.{0,5}补|汇出|汇回|出境|境外|税|工资", text):
        return "dividends"
    if re.search(r"专利", text) and re.search(r"期限|几年|多少年|多久|到期", text) and not re.search(r"发明|外观设计|实用新型|侵权|诉讼", text):
        return "patent_type"
    return None


OVERVIEW_TITLES = {"shareholder_rights": "股东权益研究维度", "governance": "公司治理研究维度",
                   "company_law": "公司法研究维度"}
OVERVIEW_WORDS = re.compile("|".join(re.escape(word) for word in sorted({
    "请问", "我想了解", "想了解", "帮我", "帮忙", "告诉我", "麻烦", "一下", "给我", "请",
    "梳理", "总结", "列出", "介绍", "说明", "有哪些", "哪些", "如何", "怎么", "什么",
    "体现在哪里", "体现在哪儿", "表现在哪里", "表现在哪儿", "反映在哪里", "反映在哪儿",
    "在哪里", "在哪儿", "在哪些方面", "在哪些地方", "体现", "哪里", "哪儿", "在哪", "之间", "两国", "两地", "各国", "分别", "各自", "方面", "维度",
    "比较", "对比", "对照", "总览", "概览", "概况", "差异", "区别", "差别", "异同", "不同之处", "不同点", "不同", "不一样", "具体", "都有哪些",
    "有限责任公司", "股份有限公司",
    "有什么不同", "有何不同", "有何", "有什么", "有", "吗", "呢", "公司法", "企业法", "公司治理", "治理结构", "公司", "企业",
    "股东", "持股人", "权益", "权利", "权力", "规定", "制度", "保护", "保障", "包括",
    "主要", "情况", "不包括", "除外", "排除", "之外", "以外", "只看", "仅", "的", "是", "在", "与", "和", "以及", "及",
}, key=len, reverse=True)))


def overview_topic(text: str) -> str | None:
    if topic_excluded(text):
        return None
    topic = broad_topic(text)
    if topic not in OVERVIEW_TITLES or not re.search(
        r"差异|区别|差别|比较|对比|对照|不同|不一样|异同|有哪些|什么|总览|概览|概况|梳理|总结|列出", text
    ):
        return None
    if topic == "shareholder_rights" and not re.search(r"股东|持股人", text):
        return None
    if topic == "governance" and not re.search(r"公司治理|治理结构", text):
        return None
    remaining = text
    for mention in reversed(country_mentions(text)):
        remaining = remaining[:mention["start"]] + " " + remaining[mention["end"]:]
    return topic if not norm(OVERVIEW_WORDS.sub("", remaining)) else None


ATOM_RE = re.compile(r"[\s，。、；：？！,.;:?!（）()《》〈〉「」“”\"'/与和或跟同及并的]+")


def page_terms(row: dict) -> set[str]:
    found = set()
    for text in (row["title"], row["text"]):
        for part in ATOM_RE.split(text or ""):
            part = part.strip()
            if len(part) >= 2:
                found.add(part)
    for term in row["terms"]:
        term = re.sub(r"\s+", " ", term).strip() if re.match(r"[a-z]", term, re.I) else norm(term)
        if len(term) >= 2:
            found.add(term)
    return found


def content_chunks(text: str) -> list[str]:
    cleaned = re.sub(r"[\s，。、；：？！,.;:?!（）()《》〈〉「」“”\"'/、]+", " ", text or "")
    cleaned = FUNCTION_RE.sub(" ", cleaned)
    cleaned = re.sub(r"(?<=[\u4e00-\u9fff])的(?=[\u4e00-\u9fff])", " ", cleaned)
    return [chunk for chunk in cleaned.split() if len(chunk) >= 2]


def search_text(text: str) -> str:
    # 不替换原句；添加的检索词有固定、可追溯的规则。
    extra = [term for pattern, term in SYNONYMS if pattern.search(text)]
    for mention in reversed(country_mentions(text)):
        text = text[:mention["start"]] + " " + text[mention["end"]:]
    return (text + " " + " ".join(extra)).casefold()


def catalog_question(text: str, rows: list[dict]) -> dict | None:
    original = text.strip()
    question = re.sub(r"^请问[，,]?\s*", "", original).rstrip("？?")
    question = question.replace("能不能", "能否").replace("是不是", "是否")
    variants = {original.rstrip("？?"), question}
    matches = [row for row in rows if row["text"].rstrip("？?") in variants]
    if question and len(matches) == 1 and not country_mentions(original) and not topic_excluded(original):
        return matches[0]
    return None


def rank(query: str, rows: list[dict], chosen: str | None) -> tuple[list[dict], list[str]]:
    """在目录的标题、问句和检索词上检索。对不上就空，不拿相近问题充数。"""
    if chosen:
        picked = [row for row in rows if row["id"] == chosen]
        if not picked:
            raise ValueError(f"没有功能问题 {chosen}")
        return picked, []
    exact = catalog_question(query, rows)
    if exact:
        return [exact], []
    if broad_topic(query):
        return [], []
    recognized = natural_ids(query)
    natural = [row for row in rows if row["id"] in recognized]
    if natural:
        return natural, []
    postings: dict[str, set[str]] = {}
    for row in rows:
        terms = page_terms(row)
        terms.update(content_chunks(row["title"]))
        terms.update(content_chunks(row["text"]))
        for term in terms:
            if len(term) >= 2:
                postings.setdefault(term.casefold(), set()).add(row["id"])
    by_id = {row["id"]: row for row in rows}
    owned: dict[str, dict[str, int]] = {}
    skipped = []
    retrieval_view = search_text(query)
    for term, qids in postings.items():
        if " " in term and re.match(r"[a-z]", term) and re.search(
                r"(?<!\w)" + re.escape(term) + r"(?!\w)", retrieval_view):
            for qid in qids:
                owned.setdefault(qid, {})[term] = len(qids)
    for word in content_chunks(retrieval_view):
        hits: dict[str, set[str]] = {}

        def add(credit: str, qids: set[str]) -> None:
            if len(credit) < 2 or credit in GENERIC_TERMS or credit in COMPARISON_TERMS or credit in {
                "公司", "企业", "股东", "股份", "股权", "法律", "规定", "问题", "期限", "有效期", "保护", "多少年", "时间"
            } or re.fullmatch(r"外国投资者(?:能否?|是否?|可以|在|与|的)?", credit):
                return
            hits.setdefault(credit, set()).update(qids)

        if word in postings:
            add(word, postings[word])
        for term, qids in postings.items():
            if term == word:
                continue
            if re.fullmatch(r"[a-z]+", word) and re.match(r"[a-z]", term):
                continue
            if word.startswith(term) or term.startswith(word):
                add(term if word.startswith(term) else word, qids)
                continue
            shared = 0
            for left, right in zip(word, term):
                if left != right:
                    break
                shared += 1
            if shared >= 4:
                add(word[:shared], qids)
                continue
            if len(term) >= 4 and term in word:
                add(term, qids)
        if not hits:
            skipped.append(word)
            continue
        for credit, qids in hits.items():
            for qid in qids:
                owned.setdefault(qid, {})
                owned[qid][credit] = max(owned[qid].get(credit, 0), len(qids))
    total = len(rows) or 1

    def specific(credits: dict[str, int]) -> bool:
        if any(len(credit) >= 4 or df <= 2 for credit, df in credits.items()):
            return True
        return len(credits) >= 2

    scored = []
    for qid, credits in owned.items():
        if qid == "q25" and re.search(r"[\u4e00-\u9fff]", query) and not all(
                re.search(pattern, query) for pattern in (r"母公司", r"子公司", r"债务|欠款|还钱|偿还")):
            continue
        if qid in NATURAL_RULES:
            subject, action, excluded = NATURAL_RULES[qid]
            if (excluded.search(query) or (subject.search(query) and not action.search(query))
                    or (qid in {"q102", "q103", "q158"} and re.search(r"[\u4e00-\u9fff]", query)
                        and not (subject.search(query) and action.search(query)))
                    or (qid == "q14" and not subject.search(query))
                    or (qid in {"q5", "q21"} and re.search(r"\b(?:directors?|board)\b", query, re.I)
                        and not action.search(query))
                    or (qid == "q29" and re.search(r"[\u4e00-\u9fff]", query) and not subject.search(query))
                    or (qid == "q99" and re.search(r"[\u4e00-\u9fff]", query) and not subject.search(query))):
                continue
        # 已知混题：未届期提前出资不能用到期未缴或减资的目录题冒充。
        if "unmatured_early_contribution" in lexical_guards(query):
            topic = by_id[qid]["text"] + " " + by_id[qid]["title"]
            if qid in {"q3", "q18"} or not (UNMATURED.search(topic) and EARLY_CONTRIBUTION.search(topic)):
                continue
        if not specific(credits):
            continue
        score = sum((math.log((total + 1) / (df + 1)) + 1) * len(credit) for credit, df in credits.items())
        scored.append((score, int(qid[1:]), by_id[qid]))
    scored.sort(key=lambda item: (-item[0], item[1]))
    if not scored:
        return [], skipped
    # 同一组词不重复推入相邻题；另有独立特征的题不受最强题的分数压制。
    picked = []
    used: set[str] = set()
    for _, _, row in scored:
        credits = {credit: df for credit, df in owned[row["id"]].items()
                   if not any(credit in previous or previous in credit for previous in used)}
        if picked and not specific(credits):
            continue
        picked.append(row)
        used.update(owned[row["id"]])
    return picked, skipped


BACKGROUND_RE = re.compile(
    r"^(?:背景(?:说明|信息)?|事实背景|本案背景|现状|此前|我们(?:是|有)|我是|公司(?:位于|成立于))"
)
ASK_RE = re.compile(r"[？?]|多少|多久|哪些|什么|如何|是否|能否|怎样|怎么办|请|只问|只回答|想了解")
OUTPUT_RE = re.compile(
    r"^(?:请|并请|并|同时|帮我|请帮我)?(?:列出|列明|提供|给出|附上|展示|整理|输出)"
    r"[^？?]*(?:依据|来源|引文|摘录|条文|原文|对照表|清单|链接|检索过程)[。\s]*$"
)


def split_intents(text: str, rows: list[dict]) -> list[dict]:
    """原文坐标按Python Unicode字符计数，不在归一化文本上计算。"""
    original = text.strip()
    exact = catalog_question(original, rows)
    if exact:
        start = text.index(original)
        return [{"text": original, "start": start, "end": start + len(original),
                 "question_ids": [exact["id"]], "status": "pending", "lexical_guards": lexical_guards(original)}]
    result = []
    cache = {}

    def matched(part: str) -> list[dict]:
        if part not in cache:
            cache[part] = rank(part, rows, None)[0]
        return cache[part]

    def emit(start: int, end: int, interrogative: bool = False) -> None:
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if start == end:
            return
        part = text[start:end]
        excluded = topic_excluded(part)
        guards = lexical_guards(part)
        # 仅拆出已识别的知情权追问；未知争点不能反向触发前半句概览。
        unresolved_focus = False
        for focus in re.finditer(r"(?:[，,]\s*)?(?:尤其是|尤其|特别是|重点是|重点关注)\s*", part):
            left, right = part[:focus.start()], part[focus.end():]
            if excluded or overview_topic(left) != "shareholder_rights" or not right.strip():
                continue
            unresolved_focus = True
            focus_excluded = topic_excluded(right)
            focus_view = right if NATURAL_RULES["q14"][0].search(right) else "股东" + right
            if natural_ids(focus_view) != ["q14"] or not any(row["id"] == "q14" for row in rows):
                continue
            remaining = right
            for mention in reversed(country_mentions(right)):
                remaining = remaining[:mention["start"]] + " " + remaining[mention["end"]:]
            if focus_excluded:
                remaining = EXCLUDE_TOPIC.sub("", remaining, count=1)
                remaining = re.sub(r"^\s*(?:讨论|查询|检索|比较|查|问)\s*", "", remaining)
            remaining = re.sub(
                r"知情权|查阅权|股东名册|财务报表|账本|账簿|账册|章程|公司账|会计|"
                r"能不能|可不可以|能否|是否|可以|能够|怎样|行使|查阅|查看|调阅|阅读|能|看|翻", "", remaining
            )
            if norm(OVERVIEW_WORDS.sub("", remaining)):
                continue
            if focus_excluded:
                # 概览会包含q14；显式排除该争点时先保留完整请求待澄清，不能偷偷检索它。
                result.append({"text": part, "start": start, "end": end, "question_ids": [],
                               "status": "needs_clarification", "lexical_guards": guards})
            else:
                emit(start, start + focus.start())
            focus_start = start + focus.start()
            while focus_start < end and (text[focus_start].isspace() or text[focus_start] in "，,"):
                focus_start += 1
            # 重叠原文span只用于继承本句范围；显式法域和排除语句保留独立span。
            if not country_mentions(right) and not focus_excluded:
                focus_start = start
            result.append({"text": text[focus_start:end], "start": focus_start, "end": end,
                           "question_ids": [] if focus_excluded else ["q14"],
                           "status": "excluded" if focus_excluded else "pending",
                           "lexical_guards": lexical_guards(right)})
            return
        # 已知事实链完整保留；只禁止链内逗号/连接词拆分，句号等仍分开独立任务。
        preserve_chain = unresolved_focus or "unmatured_early_contribution" in guards or bool(overview_topic(part)) or (
            "除了" in part and besides_additive(part)
        )
        # 排除语句直到新的正向请求，不把“有效期与续展”拆成待回答题。
        for separator in ([] if preserve_chain else re.finditer(
            r"[，,、]|(?:另外|此外|以及|并且|同时|还想问|还想了解|还要问|只回答|只问|仅问)|"
            r"\band\s+(?=(?:what|how|why|whether|can|may|do|does|is|are|explain)\b)|"
            r"并(?=解释|说明|分析|回答|询问)|[与和及]", part, re.I
        )):
            left, right = part[:separator.start()], part[separator.end():]
            if not left.strip() or not right.strip():
                continue
            positive = bool(POSITIVE_CUE.match(part[separator.end():].lstrip())) or bool(
                POSITIVE_CUE.fullmatch(separator.group())
            )
            if separator.group() in ('和', '与', '及', '、') and not excluded:
                countries = country_mentions(part)
                if any(a['end'] == separator.start() and b['start'] == separator.end()
                       and not a['excluded'] and not b['excluded'] for a, b in zip(countries, countries[1:])):
                    continue
            if 'q158' in natural_ids(part) and re.fullmatch(
                    r'(?:租期)?(?:最长)?(?:可以|能)?(?:租用|租赁|租)?(?:多少年|几年|多久|多长时间)', right.strip()):
                continue
            left_rows, right_rows = matched(left), matched(right)
            if (separator.group() in ("，", ",") and not left_rows and not right_rows
                    and broad_topic(left) and broad_topic(part) and not overview_topic(part)):
                continue
            if "q14" in natural_ids(part) and re.fullmatch(
                r"(?:(?:公司(?:的)?|会计)?(?:账本|账簿|账册|章程|股东名册|财务报表))"
                r"(?:(?:、|和|与|及|以及|，|,)\s*(?:公司(?:的)?|会计)?(?:账本|账簿|账册|章程|股东名册|财务报表))*(?:吗|呢|吧)?",
                right.strip(),
            ):
                continue
            if (separator.group() in ("，", ",") and natural_ids(part)
                    and not left_rows and not right_rows and not excluded and not positive
                    and not topic_excluded(right) and broad_topic(left) in (None, "dividends")
                    and not broad_topic(right)):
                continue
            distinct = (left_rows and right_rows and
                        {row["id"] for row in left_rows} != {row["id"] for row in right_rows})
            boundary = (excluded and positive) or (not excluded and (
                topic_excluded(right) or distinct or
                (not right_rows and not OUTPUT_RE.search(right.strip()) and (
                    (separator.group() in ("，", ",") and ASK_RE.search(right)) or
                    (separator.group() not in ("，", ",") and (left_rows or ASK_RE.search(part) or interrogative))
                ))
            ))
            if not boundary:
                continue
            emit(start, start + separator.start())
            # “只问/只回答”属于右侧原话，不能被分词改写删除。
            right_start = separator.start() if POSITIVE_CUE.fullmatch(separator.group()) else separator.end()
            emit(start + right_start, end, interrogative)
            return
        picked = [] if excluded else matched(part)
        bare = search_text(part)
        bare = re.sub(r"只问|只回答|仅问|比较|对照|法律|法域|回答|讨论|[\s与和及的]+", "", bare)
        if excluded:
            status = "excluded"
        elif picked:
            status = "pending"
        elif broad_topic(part):
            status = "needs_clarification"
        elif OUTPUT_RE.search(part) or (BACKGROUND_RE.search(part) and not (interrogative or ASK_RE.search(part))) or not bare:
            status = "background"
        elif country_mentions(part) and not content_chunks(bare):
            status = "background"
        else:
            status = "no_match"
        result.append({"text": part, "start": start, "end": end,
                       "question_ids": [row["id"] for row in picked], "status": status,
                       "lexical_guards": guards})

    start = 0
    for delimiter in re.finditer(r"[。？！?；;\n]+", text):
        emit(start, delimiter.start(), "?" in delimiter.group() or "？" in delimiter.group())
        start = delimiter.end()
    emit(start, len(text))
    return result


def clip(body: str, quote: str, start: int, end: int) -> tuple[str, int, int] | None:
    """保留完整已核验摘录及原始坐标；预算不足由分页明确报错。"""
    if body[start:end] != quote:
        return None
    if locate_quote(body, quote) is None:
        return None
    return quote, start, end


def gap_sentence(kind: str | None) -> str:
    if kind == "not_accepted":
        return "已形成待审摘录，尚无已审定的可用摘录。该结果不表示该法域没有相关规定。"
    if kind == "not_in_candidates":
        return "现行文本中未检索到候选条文。该结果不表示该法域没有相关规定。"
    if kind == "no_verified_quote":
        return "未能核验与原文逐字一致的摘录。该结果不表示该法域没有相关规定。"
    if kind == "unrelated":
        return "候选摘录已被标记为与本题无关，未采用。该结果不表示该法域没有相关规定。"
    if kind == "missing_terms":
        return "有原文位置可核对的摘录，但本题未配置该法域的检索词，标题匹配也不足。请另行检索原文。"
    if kind == "off_point":
        return "已有摘录未通过本题的词法筛选。该结果不表示该法域没有相关规定。"
    if kind is None:
        return "该法域尚未按此问题检索。"
    return "现行文本中未检索到与该问题直接对应的原文。该结果不表示该法域没有相关规定。"


def title_tokens(title: str) -> list[str]:
    tokens = []
    for part in re.split(r"[的对与和或及在中时后前为向、，]", title or ""):
        part = part.strip()
        if len(part) < 2 or part in GENERIC_TERMS:
            continue
        if len(part) <= 6:
            tokens.append(part)
        else:
            tokens.extend((part[:3], part[-4:]))
    return [token for token in tokens if token not in GENERIC_TERMS]


def usable_terms(terms: list[str]) -> list[str]:
    specific = [term for term in terms if term not in GENERIC_TERMS]
    return specific or list(terms)


def relevance(quote: str, terms: list[str], tokens: list[str]) -> int:
    usable = usable_terms(terms)
    matched = [term for term in usable if term.lower() in quote.lower()]
    if matched and all(term in CREDITOR_TERMS for term in matched):
        if any(term not in CREDITOR_TERMS for term in usable):
            matched = []
    found_tokens = [token for token in tokens if token in quote]
    if not matched and len(found_tokens) < 2:
        return 0
    if not matched and not found_tokens:
        return 0
    score = sum(len(term) for term in matched) + sum(len(token) for token in found_tokens)
    if matched and CONSEQUENCE.search(quote):
        score += 2
    if score < 2 or (score == 2 and len(quote) < 40):
        return 0
    return score


def pack_hit(conn, row, question_id: str, side: str, faces: dict, shown: str, start: int, stop: int) -> dict:
    cites = []
    for edge in conn.execute(
        """SELECT dst_id, snippet FROM edge
           WHERE kind = 'cites' AND status = 'resolved' AND dst_id IS NOT NULL AND src_id = ?
           LIMIT 6""",
        (row["provision_id"],),
    ):
        if citation_quarantined(row["provision_id"], edge["dst_id"], row["body"]):
            continue
        cites.append({
            "dst_id": edge["dst_id"],
            "snippet": edge["snippet"],
            "url": f"{BASE}/p/{edge['dst_id']}",
        })
    return {
        "finding_id": row["id"],
        "question_id": question_id,
        "provision_id": row["provision_id"],
        "jurisdiction": side,
        "jurisdiction_name": NAMES[side],
        "instrument_id": row["instrument_id"],
        "instrument": faces.get(row["instrument_id"], row["title"]),
        "number": row["number"],
        "number_label": row["number_label"],
        "quote": shown,
        "quote_start": start,
        "quote_end": stop,
        "status": row["status"],
        "status_label": "已审定" if row["status"] == "accepted" else "待审核",
        "body_sha256": row["body_sha256"],
        "in_force_label": row["in_force_label"],
        "in_force_source": row["in_force_source"],
        "limitation": row["limitation"],
        "version": {
            "instrument_id": row["instrument_id"],
            "body_sha256": row["body_sha256"],
            "in_force_label": row["in_force_label"],
            "in_force_source": row["in_force_source"],
            "limitation": row["limitation"],
        },
        "version_note": "版本标签和限制来自库内记录；原文匹配及审定状态不代表已核查所问日期的法律效力。",
        "source_url": f"{BASE}/p/{row['provision_id']}?start={start}&end={stop}",
        "map_url": f"{BASE}/map#{row['provision_id']}",
        "cites": cites,
    }


def cited_spans(summary: dict | None) -> set[tuple]:
    if not summary or summary["state"] != "draft":
        return set()
    return {
        (proof["finding_id"], proof["provision_id"], proof["start"], proof["end"], proof["quote"], proof["body_sha256"])
        for claim in summary["claims"] for key in claim["evidence"]
        if type((proof := summary["evidence"][key]).get("finding_id")) is int
    }


def collect(conn, picked: list[dict], sides: list[str], faces: dict, *, accepted_only: bool = False,
            summaries: dict | None = None) -> tuple[list, list]:
    hits = []
    gaps = []
    unrelated = set()
    if has_table(conn, 'qset_finding_check'):
        unrelated = {row[0] for row in conn.execute("SELECT finding_id FROM qset_finding_check WHERE verdict='unrelated'")}
    for question in picked:
        tokens = title_tokens(question["title"] if question["terms"] else question["text"])
        for side in sides:
            rows = conn.execute(
                """SELECT f.id, f.status, f.provision_id, f.quote, f.quote_start, f.quote_end,
                          f.gloss_zh, p.number, p.number_label, p.body, p.body_sha256,
                          i.id AS instrument_id, i.title, i.jurisdiction,
                          i.in_force_label, i.in_force_source, i.limitation
                   FROM finding f
                   JOIN provision p ON p.id = f.provision_id
                   JOIN instrument i ON i.id = p.instrument_id
                   WHERE f.question_id = ? AND f.jurisdiction = ? AND i.jurisdiction = f.jurisdiction
                     AND f.status != 'rejected' AND (? = 0 OR f.status = 'accepted')
                   ORDER BY p.number, f.id""",
                (question["id"], side, int(accepted_only)),
            ).fetchall()
            only_unrelated = bool(rows) and all(row['id'] in unrelated for row in rows)
            best = {}
            terms = question["side_terms"].get(side, [])
            unscored = []
            verified = 0
            for row in rows:
                if row['id'] in unrelated:
                    continue
                if DISCLAIMER.search(row["gloss_zh"] or ""):
                    continue
                if sha256(row["body"]) != row["body_sha256"]:
                    continue
                quote = row["quote"]
                start, end = row["quote_start"], row["quote_end"]
                if not (isinstance(quote, str) and quote.strip()
                        and type(start) is int and type(end) is int
                        and 0 <= start < end <= len(row["body"]) and row["body"][start:end] == quote):
                    continue
                # 用已保存的可信坐标核验，重复引文不能默默挪到第一次出现的位置。
                clipped = clip(row["body"], quote, start, end)
                if clipped is None:
                    continue
                verified += 1
                shown, start, stop = clipped
                score = relevance(shown, terms, tokens)
                if score <= 0:
                    if not terms and not accepted_only and row["status"] == "draft":
                        unscored.append(row)
                    continue
                current = best.get(row["provision_id"])
                if current is not None and (score, len(shown)) <= (current[0], current[1]):
                    continue
                best[row["provision_id"]] = (score, len(shown), pack_hit(
                    conn, row, question["id"], side, faces, shown, start, stop
                ))
            if not best and unscored:
                qid = question["id"]
                summary = load_summary(conn, qid, side) if summaries is None else summaries.get((qid, side))
                spans = cited_spans(summary)
                for row in unscored:
                    pid, start, end = row["provision_id"], row["quote_start"], row["quote_end"]
                    if (row["id"], pid, start, end, row["quote"], row["body_sha256"]) not in spans:
                        continue
                    if pid in best and best[pid][1] >= end - start:
                        continue
                    hit = pack_hit(conn, row, qid, side, faces, row["quote"], start, end)
                    hit["match_basis"] = "summary_cited_span"
                    best[pid] = (0, end - start, hit)
            ranked = sorted(best.values(), key=lambda item: (-item[0], -item[1], item[2]["provision_id"]))
            chosen = [item[2] for item in ranked[:PER_SIDE]]
            hits.extend(chosen)
            if chosen:
                continue
            if only_unrelated:
                kind = "unrelated"
            elif verified:
                kind = "off_point" if question["side_terms"].get(side) else "missing_terms"
            else:
                kind = "no_verified_quote" if rows else None
            if kind is None:
                gap = conn.execute(
                    "SELECT kind FROM gap WHERE question_id = ? AND jurisdiction = ?",
                    (question["id"], side),
                ).fetchone()
                kind = gap["kind"] if gap else None
            if accepted_only and not rows:
                draft = conn.execute(
                    "SELECT 1 FROM finding WHERE question_id = ? AND jurisdiction = ? "
                    "AND status NOT IN ('accepted', 'rejected') LIMIT 1", (question["id"], side)
                ).fetchone()
                if draft:
                    kind = "not_accepted"
            gaps.append({
                "question_id": question["id"],
                "jurisdiction": side,
                "jurisdiction_name": NAMES[side],
                "kind": kind or "not_searched",
                "sentence": gap_sentence(kind),
            })
    return hits, gaps


def loads_loose(text: str):
    raw = text.lstrip("\ufeff").strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", raw, re.S)
    if fenced:
        raw = fenced.group(1).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        starts = [index for index in (raw.find("{"), raw.find("[")) if index >= 0]
        if not starts:
            raise
        return json.JSONDecoder().raw_decode(raw[min(starts):])[0]


def unwrap(payload: dict, depth: int = 0) -> dict:
    if depth > 4:
        return payload
    for key in ("functionCall", "function_call"):
        inner = payload.get(key)
        if isinstance(inner, dict):
            raw = inner.get("args", inner.get("arguments", inner))
            if isinstance(raw, str):
                raw = loads_loose(raw)
            if isinstance(raw, dict):
                return unwrap(raw, depth + 1)
    for key in ("arguments", "params", "input", "result", "args"):
        inner = payload.get(key)
        if isinstance(inner, str):
            try:
                inner = loads_loose(inner)
            except json.JSONDecodeError:
                inner = None
        if isinstance(inner, dict) and any(
            name in inner for name in ("question", "query", "id", "question_id", "side", "sides")
        ):
            return unwrap(inner, depth + 1)
    return payload


def tool_call(payload: dict) -> tuple[str, str, list[str]]:
    if not isinstance(payload, dict):
        raise ValueError("args 需要 JSON 对象")
    obj = unwrap(payload)
    question = obj.get("question", obj.get("query", ""))
    question_id = obj.get("id", obj.get("question_id", ""))
    if not isinstance(question, str) or not isinstance(question_id, str):
        raise ValueError("question 和 id 需要字符串")
    return question, question_id, parse_sides(obj.get("sides", obj.get("side")))


def parse_sides(values: list[str] | str | None) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)) or any(not isinstance(value, str) for value in values):
        raise ValueError("sides 需要字符串或字符串数组")
    chosen = []
    known = {code for code, _ in ALIASES + OUTSIDE_ALIASES}
    for value in values:
        for piece in value.split(","):
            piece = piece.strip().casefold()
            if not piece:
                raise ValueError("sides 不能包含空法域")
            code = piece if piece in known else ALIAS_CODES.get(piece)
            if code is None:
                raise ValueError(f"无法识别法域 {piece}")
            if code not in chosen:
                chosen.append(code)
    return chosen


CASE_DB = Path(os.environ.get("LAW_GRAPH_CASES", DB.with_name("cases.sqlite")))
CASE_PLACE = {
    "cn": "中国", "us": "美国", "kr": "韩国", "jp": "日本", "vn": "越南",
    "ru": "俄罗斯", "de": "德国", "au": "澳大利亚", "my": "马来西亚",
    "br": "巴西", "id": "印度尼西亚", "in": "印度", "th": "泰国",
    "sg": "新加坡", "nl": "荷兰", "sa": "沙特", "ae": "阿联酋",
    "gb": "英国", "ca": "加拿大", "fr": "法国", "mm": "缅甸",
}


def case_public(row) -> dict:
    summary = display_text(row["summary"])
    summary_truncated = len(summary) > 280
    if summary_truncated:
        summary = summary[:280] + "…"
    return {
        "id": row["id"],
        "jurisdiction": CASE_PLACE.get(row["jurisdiction"], row["jurisdiction"]),
        "jurisdiction_code": row["jurisdiction"],
        "origin": row["origin"],
        "category": row["category_zh"],
        "case_number": row["case_number"],
        "title": row["title"],
        "decided": row["decided"] or "",
        "summary": summary,
        "summary_truncated": summary_truncated,
        **case_material_info(row),
        "date_review": "not_checked",
        "status": row["status"] if "status" in row.keys() else "draft",
        "status_label": "已审定" if "status" in row.keys() and row["status"] == "accepted" else "待审核",
        "limitation": "案例仅作独立检索线索；摘要完整性、裁判日期及适用范围需回源复核。",
        "url": f"{BASE}/c/{row['id']}",
    }


def case_issue_text(row) -> str:
    """当事人名称不充当争点；无结构字段时只使用可辨识的标题争点后缀。"""
    title = (row["title"] or "").casefold()
    if re.search(r"诉|\bvs\.?\b|\bv\.\s", title):
        title = re.split(r"诉|\bvs\.?\b|\bv\.\s", title)[-1]
        issue = re.search(r"[^，,。]{0,24}(?:纠纷|争议|争点)", title)
        title = issue.group() if issue else ""
    blob = f"{title} {row['focus'] or ''} {row['summary'] or ''}".casefold()
    # 有限名称屏蔽：不从软件企业名推断软件法律争点。
    return re.sub(r"[\w\u4e00-\u9fff]*软件[^，,。；;\s]{0,24}(?:公司|集团)", " ", blob)


def case_business_guard(question: str, blob: str) -> bool:
    if "仲裁" in question and "撤销" in question:
        return bool(re.search(r"仲裁.{0,8}(?:裁决|裁定)|arbitral.{0,8}award", blob))
    if "软件" in question:
        return bool(re.search(r"软件.{0,10}(?:著作权|版权|侵权|许可|开发|保护|登记)|"
                              r"(?:著作权|版权|许可|开发).{0,10}软件", blob))
    return True


def related_cases(question: str, limit: int = 5, *, sides=None,
                  accepted_only: bool = False, terms=(), _snapshots=None,
                  question_ids=(), catalog_conn=None) -> list[dict]:
    selected = list(SIDES) if sides is None else parse_sides(sides)
    if not selected or not CASE_DB.is_file() or not question.strip():
        return []
    conn = sqlite3.connect(f"{CASE_DB.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        rows = list(conn.execute(
            "SELECT * FROM cases WHERE jurisdiction IN (" + ",".join("?" for _ in selected) + ") ORDER BY id",
            selected,
        ))
        structured = has_table(conn, "research_case_quality")
        quality = {row["id"]: load_case_quality(conn, row) for row in rows} if structured else {}
        identities = {qid: case_question_identity(catalog_conn, qid) for qid in question_ids} if catalog_conn is not None else {}
        if _snapshots is not None:
            snapshot = {"sides": selected, "rows": [dict(row) for row in rows]}
            if structured:
                snapshot.update(quality=quality, question_sources=identities)
            _snapshots.append(snapshot)
    finally:
        conn.close()
    lexical = search_text(question)
    chunks = set(content_chunks(lexical))
    chunks.update(term.casefold() for term in terms if term.casefold() in lexical)
    chunks.difference_update({"公司", "股东", "责任", "商法", "案例", "规定", "有效期", "期限", "撤销"})
    scored = []
    for row in rows:
        status = row["status"] if "status" in row.keys() else "draft"
        if status == "rejected" or (accepted_only and status != "accepted"):
            continue
        title = (row["title"] or "").casefold()
        blob = case_issue_text(row)
        if not case_business_guard(lexical, blob):
            continue
        if structured:
            value = quality.get(row["id"])
            relations = [r for r in value["relations"] if r.get("status") == "draft"
                         and r.get("question_id") in identities
                         and r.get("question_source_hash") == identities[r["question_id"]]] if value else []
            if relations and not accepted_only:
                scored.append((len(relations) * 10, 0 if row["origin"] == "guiding" else 1, row["id"], row, relations))
            continue
        matched = [chunk for chunk in sorted(chunks) if chunk in blob]
        score = sum(len(chunk) * (3 if chunk in title else 1) for chunk in matched)
        if score >= 6:
            place = 0 if row["origin"] == "guiding" else 1
            scored.append((score, place, row["id"], row, matched))
    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    output = []
    for _, _, _, row, matched in scored[:limit]:
        item = case_public(row)
        if structured:
            item["case_relations"] = matched
            item["match_reason"] = "基于案例原文的争点关联草稿；不认证事实可比性或法律适用。"
            item["relation_review"] = "model_checked_not_expert_reviewed"
        else:
            item["matched_terms"] = matched
            item["match_reason"] = "本意图词项命中：" + "、".join(matched)
            item["relation_review"] = "lexical_draft"
        output.append(item)
    return output


def resolve_scope(question: str, explicit: list[str]) -> dict:
    mentions = country_mentions(question)
    requested = list(dict.fromkeys(item["code"] for item in mentions if not item["excluded"]))
    excluded = list(dict.fromkeys(item["code"] for item in mentions if item["excluded"]))
    conflicts = []
    if explicit and requested and set(explicit) != set(requested):
        conflicts.append({"parameter": "sides", "text": requested, "explicit": explicit,
                          "resolution": "显式sides优先；原话的法域差异需确认。"})
    overlap = sorted(set(excluded) & (set(explicit) | set(requested)))
    if overlap:
        conflicts.append({"parameter": "sides", "excluded": overlap,
                          "resolution": "法域同时被选择和排除，需确认；显式sides优先。"})
    all_requested = list(dict.fromkeys(requested + explicit))
    actual = explicit or (requested if requested else list(SIDES))
    resolved = [code for code in actual if code in SIDES and (explicit or code not in excluded)]
    return {"requested": all_requested, "resolved": resolved,
            "unsupported": [code for code in all_requested if code not in SIDES],
            "excluded": excluded, "conflicts": conflicts}


def scope_material_coverage(conn, scope: dict) -> list[dict]:
    result = []
    for code in dict.fromkeys(scope["requested"] + scope["resolved"]):
        name = CASE_PLACE.get(code, code)
        laws, provisions, extracts = conn.execute(
            "SELECT (SELECT COUNT(*) FROM instrument WHERE jurisdiction=?), "
            "(SELECT COUNT(*) FROM provision p JOIN instrument i ON i.id=p.instrument_id WHERE i.jurisdiction=?), "
            "(SELECT COUNT(*) FROM finding WHERE jurisdiction=? AND status != 'rejected')", (code, code, code)
        ).fetchone()
        supported = code in SIDES
        if supported:
            status = "question_flow_supported"
            sentence = "问题摘录流程支持该法域；存储数量不表示本题材料齐备，具体材料及缺口见各研究维度。"
        elif laws:
            status = "raw_only"
            sentence = "本库收录原文，但问题摘录流程未支持该法域；原文及摘要不能作为本题依据，选择争点也不会补齐该法域。"
        elif extracts:
            status = "question_flow_unavailable"
            sentence = "存在存储摘录，但问题摘录流程未支持该法域，不能视为可用依据；需核实来源及问题覆盖。"
        else:
            status = "not_collected"
            sentence = "问题摘录流程未支持该法域，且本库未收录该法域原文；需先补资料及对应问答标注。"
        result.append({"jurisdiction": code, "jurisdiction_name": name, "question_flow_supported": supported,
                       "raw_instrument_count": laws, "raw_provision_count": provisions,
                       "stored_extract_count": extracts, "status": status, "sentence": sentence})
    return result


def task_coverage(known_gaps=()) -> dict:
    return {"status": "not_verified", "semantic_entailment": "not_checked",
            "conditions_and_exceptions": "not_checked", "version_validity": "not_checked",
            "complete_legal_answer": False, "publishable": False,
            "known_uncovered_requirements": sorted({gap["requirement"] for gap in known_gaps
                                                    if "requirement" in gap})}


def wire_size(value: dict) -> int:
    """与 CLI 单个 JSON 文档（含末尾换行）的 UTF-8 字节数一致。"""
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8")) + 1


def validate_page_args(max_hits, byte_budget, cursor) -> None:
    if type(max_hits) is not int or max_hits < 1:
        raise ValueError("max_hits 需要正整数")
    if type(byte_budget) is not int or byte_budget < 1:
        raise ValueError("byte_budget 需要正整数")
    if not isinstance(cursor, str):
        raise ValueError("cursor 需要字符串")


def source_fingerprint(conn, targets, rows, faces, case_snapshots) -> str:
    """只读请求相关的完整来源，含未展示/过滤记录，不信任调用方指纹。"""
    digest = hashlib.sha256()

    def add(value):
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
        digest.update(str(len(encoded)).encode("ascii") + b":" + encoded)

    add({"catalog": rows, "faces": faces, "cases": case_snapshots,
         "database": [tuple(row) for row in conn.execute("PRAGMA database_list")]})
    for qid, sides in targets.items():
        add([qid, sides])
        for row in conn.execute("SELECT * FROM question WHERE id = ?", (qid,)):
            add(dict(row))
        for side in sides:
            # 全字段包括完整保存的摘录、正文及版本，不能仅对展示裁剪做指纹。
            for row in conn.execute(
                "SELECT f.*, p.*, i.* FROM finding f "
                "LEFT JOIN provision p ON p.id=f.provision_id "
                "LEFT JOIN instrument i ON i.id=p.instrument_id "
                "WHERE f.question_id=? AND f.jurisdiction=? ORDER BY f.id", (qid, side)
            ):
                add(tuple(row))
            for row in conn.execute(
                "SELECT * FROM gap WHERE question_id=? AND jurisdiction=? ORDER BY kind", (qid, side)
            ):
                add(dict(row))
            for row in conn.execute(
                "SELECT e.* FROM edge e JOIN finding f ON f.provision_id=e.src_id "
                "WHERE f.question_id=? AND f.jurisdiction=? ORDER BY e.id", (qid, side)
            ):
                add(tuple(row))
    return digest.hexdigest()


def paginate(result: dict, max_hits: int, byte_budget: int, cursor: str, source: str) -> dict:
    """稳定序列先 hits 后 cases；两类均计数和计费，不改原话或覆盖账本。"""
    request = dict(result["request"], cursor="")
    fingerprint = sha256(json.dumps({"source": source, "request": request,
                                     "result": dict(result, request=request)},
                                    ensure_ascii=False, sort_keys=True))
    records = [("hits", item) for item in result["hits"]] + [("cases", item) for item in result["cases"]]

    def token(offset):
        # 无状态一致性校验，不是授权凭证；权限仍由重查询审核范围决定。
        seal = sha256(f"query-page-v1:{fingerprint}:{offset}")
        return f"v1.{offset}.{seal}"

    start = 0
    if cursor:
        match = re.fullmatch(r"v1\.([1-9]\d{0,11})\.([0-9a-f]{64})", cursor)
        if not match or not hmac.compare_digest(cursor, token(int(match[1]))):
            raise ValueError("cursor 无效、请求参数不一致或来源已变化；请重新查询首页")
        start = int(match[1])
        if start >= len(records):
            raise ValueError("cursor 超出当前材料范围；请重新查询首页")
    full_hits, full_cases = result["hits"], result["cases"]
    full_outcome, full_message = result["outcome"], result["message"]
    result["hits"], result["cases"] = [], []

    def page(end):
        remaining = len(records) - end
        result["outcome"], result["message"] = full_outcome, full_message
        if remaining:
            if full_outcome == "materials_available":
                result["outcome"] = "partial"
            result["message"] += " 本页未展示全部材料，可继续取下一页；材料数量按完整检索报告。"
        result["pagination"] = {
            "returned_count": end - start, "remaining_count": remaining,
            "truncated": bool(remaining), "next_cursor": token(end) if remaining else "",
            "byte_budget": byte_budget, "max_hits": max_hits,
            "total_count": len(records), "offset": start,
            "returned_hits": len(result["hits"]), "returned_cases": len(result["cases"]),
            "sequence": "hits_then_cases",
        }

    page(start)
    if wire_size(result) > byte_budget:
        raise ValueError("byte_budget 不足以保留完整原话、scope、intents、gaps 和分页元数据；请增大预算")
    end = start
    for kind, item in records[start:start + max_hits]:
        result[kind].append(item)
        page(end + 1)
        if wire_size(result) > byte_budget:
            result[kind].pop()
            page(end)
            break
        end += 1
    if records and end == start:
        raise ValueError("byte_budget 不足以容纳元数据及下一条完整材料；请增大预算，不会静默丢弃材料")
    # 未展示不改变材料账本；页面不是完整法律任务的证明。
    assert len(full_hits) + len(full_cases) == result["pagination"]["total_count"]
    return result


def run_query(question='', question_id='', sides=None, *, conn=None,
              include_cases=True, accepted_only=False, max_hits=50, byte_budget=65536, cursor=''):
    """只读、无模型的共享查询入口。传入的连接及row_factory归调用方所有。"""
    if not isinstance(question, str) or not isinstance(question_id, str):
        raise ValueError("question 和 question_id 需要字符串")
    if not isinstance(include_cases, bool) or not isinstance(accepted_only, bool):
        raise ValueError("include_cases 和 accepted_only 需要布尔值")
    validate_page_args(max_hits, byte_budget, cursor)
    explicit = parse_sides(sides)
    chosen_id = question_id.strip()
    if not question.strip() and not chosen_id:
        raise ValueError("需要 question 或 question_id")
    if chosen_id and (not re.fullmatch(r"q[1-9]\d*", chosen_id) or chosen_id in HIDDEN):
        raise ValueError(f"没有功能问题 {chosen_id}")
    if conn is not None and not isinstance(conn, sqlite3.Connection):
        raise ValueError("conn 需要 sqlite3.Connection")
    owned_connection = conn is None
    if owned_connection:
        conn = connect()
    previous_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    started_snapshot = not conn.in_transaction
    try:
        if started_snapshot:
            conn.execute("BEGIN")
        rows, faces = questions(conn)
        by_id = {row["id"]: row for row in rows}
        if chosen_id and chosen_id not in by_id:
            raise ValueError(f"没有功能问题 {chosen_id}")
        scope = resolve_scope(question, explicit)
        intents = split_intents(question, rows)
        if not question.strip():
            intents = [{"text": question, "start": 0, "end": len(question),
                        "question_ids": [chosen_id], "status": "pending"}]
        active = [intent for intent in intents if intent["status"] not in ("excluded", "background")]
        scope_coverage = scope_material_coverage(conn, scope)
        if not chosen_id and not scope["conflicts"]:
            for intent in active:
                topic = overview_topic(intent["text"]) if intent["status"] == "needs_clarification" else None
                if topic:
                    intent["question_ids"] = [qid for qid in CLARIFICATION_OPTIONS[topic][1] if qid in by_id]
                    intent["retrieval_mode"] = "overview"
                    intent["overview_topic"] = topic
                    intent["status"] = "pending"
        if chosen_id and question.strip():
            natural_ids = list(dict.fromkeys(qid for intent in active for qid in intent["question_ids"]))
            if natural_ids != [chosen_id]:
                scope["conflicts"].append({"parameter": "id", "text": natural_ids,
                                           "explicit": chosen_id,
                                           "resolution": "显式id优先；不将未对应的原文意图当作已回答。"})
            for intent in active:
                if chosen_id in intent["question_ids"]:
                    intent["question_ids"] = [chosen_id]
                else:
                    intent["question_ids"] = []
                    intent["status"] = "needs_clarification"
        targets: dict[str, list[str]] = {}
        for intent in active:
            local = sides_in(intent["text"])
            intent_sides = scope["resolved"] if explicit or not local else [
                code for code in local if code in scope["resolved"]
            ]
            intent["jurisdictions"] = list(intent_sides)
            intent["unsupported"] = scope["unsupported"] if explicit or not local else [
                code for code in local if code not in SIDES
            ]
            for qid in intent["question_ids"]:
                targets.setdefault(qid, [])
                targets[qid].extend(code for code in intent_sides if code not in targets[qid])
        # --id仍能直接打开目录题；原话冲突在覆盖账本中保留。
        if chosen_id and chosen_id not in targets:
            targets[chosen_id] = list(scope["resolved"])
        picked = [by_id[qid] for qid in targets]
        hits, evidence_gaps = [], []
        has_summaries = not accepted_only and has_table(conn, "research_summary")
        summaries_by_cell = {(qid, side): load_summary(conn, qid, side)
                             for qid, selected in targets.items() for side in selected} if has_summaries else {}
        for qid, selected in targets.items():
            found, missing = collect(conn, [by_id[qid]], selected, faces, accepted_only=accepted_only,
                                     summaries=summaries_by_cell)
            hits.extend(found)
            evidence_gaps.extend(missing)
        cases_by_id = {}
        case_snapshots = [{"included": include_cases, "available": CASE_DB.is_file() if include_cases else False}]
        if include_cases:
            for index, intent in enumerate(intents):
                if (intent not in active or intent["status"] == "needs_clarification"
                        or intent.get("retrieval_mode") == "overview"):
                    continue
                terms = set()
                for qid in intent["question_ids"]:
                    terms.update(page_terms(by_id[qid]))
                ask = intent["text"] if question.strip() else by_id[chosen_id]["title"]
                for case in related_cases(ask, sides=intent["jurisdictions"],
                                          accepted_only=accepted_only, terms=terms, _snapshots=case_snapshots,
                                          question_ids=intent["question_ids"], catalog_conn=conn):
                    item = cases_by_id.setdefault(case["id"], case)
                    item.setdefault("intent_indexes", []).append(index)
                    item["question_ids"] = list(dict.fromkeys(
                        item.get("question_ids", []) + intent["question_ids"]
                    ))
        clarifications = []
        for index, intent in enumerate(intents):
            topic = broad_topic(intent["text"])
            if intent["status"] == "needs_clarification" and topic:
                reason, option_ids = CLARIFICATION_OPTIONS[topic]
                clarifications.append({"intent_index": index, "text": intent["text"], "reason": reason,
                                       "options": [{"question_id": qid, "title": by_id[qid]["title"],
                                                    "question": by_id[qid]["text"]}
                                                   for qid in option_ids if qid in by_id]})
        gaps = []
        for index, intent in enumerate(intents):
            if intent not in active:
                continue
            context = {"intent_index": index, "text": intent["text"],
                       "start": intent["start"], "end": intent["end"]}
            if not intent["question_ids"]:
                kind = "needs_clarification" if intent["status"] == "needs_clarification" else "unmatched_intent"
                gaps.append({**context, "question_id": None, "jurisdiction": None,
                             "kind": kind, "sentence": "本项未对应到可查询的问题；本次不作法律结论。"})
            for code in intent["unsupported"]:
                for qid in intent["question_ids"] or [None]:
                    gaps.append({**context, "question_id": qid, "jurisdiction": code,
                                 "jurisdiction_name": CASE_PLACE.get(code, code), "kind": "unsupported_scope",
                                 "sentence": "当前问题摘录流程不支持该法域；不表示原文库没有收录。"})
            matched_gaps = [gap for gap in evidence_gaps if gap["question_id"] in intent["question_ids"]
                            and gap["jurisdiction"] in intent["jurisdictions"]]
            gaps.extend({**gap, **context} for gap in matched_gaps)
            if intent["status"] == "needs_clarification":
                continue
            found = [hit for hit in hits if hit["question_id"] in intent["question_ids"]
                     and hit["jurisdiction"] in intent["jurisdictions"]]
            requirement_gaps = []
            if "unmatured_early_contribution" in lexical_guards(intent["text"]) and not found:
                requirement_gaps.append({**context, "question_id": None, "jurisdiction": None,
                                         "kind": "known_requirement_uncovered",
                                         "requirement": "unmatured_early_contribution",
                                         "sentence": "未届期提前出资的事实条件未取得对应材料；抑制到期未缴及减资候选，不作法律结论。"})
            if "authorization_delay_compensation" in lexical_guards(intent["text"]):
                for code in intent["jurisdictions"]:
                    quotes = [hit["quote"] for hit in found if hit["jurisdiction"] == code]
                    # 只检查有限词项是否进入已返回摘录，不从正文补写标注或认证条件。
                    if not any(DELAY_COMPENSATION.search(quote) and "补偿" in quote for quote in quotes):
                        requirement_gaps.append({**context, "question_id": "q60" if "q60" in intent["question_ids"] else None,
                                                 "jurisdiction": code, "jurisdiction_name": NAMES[code],
                                                 "kind": "known_requirement_uncovered",
                                                 "requirement": "authorization_delay_compensation",
                                                 "sentence": "授权延迟补偿争点未取得对应摘录；不从未标注正文补写结论，条件及例外仍未核验。"})
            gaps.extend(requirement_gaps)
            intent["material_coverage"] = {
                "status": "partial" if found and (matched_gaps or intent["unsupported"] or requirement_gaps) else "available" if found else "none",
                "hit_count": len(found),
            }
            intent["task_coverage"] = task_coverage(requirement_gaps)
            if not intent["jurisdictions"] and intent["unsupported"]:
                intent["status"] = "unsupported_scope"
            elif not intent["question_ids"] or not found:
                intent["status"] = "no_match"
            else:
                intent["status"] = "partial" if matched_gaps or intent["unsupported"] or requirement_gaps else "materials_available"
        overviews = []
        scope_by_code = {item["jurisdiction"]: item for item in scope_coverage}
        for index, intent in enumerate(intents):
            if intent.get("retrieval_mode") != "overview":
                continue
            dimensions = []
            codes = list(dict.fromkeys(scope["requested"] + intent["jurisdictions"] + intent["unsupported"]))
            codes = [code for code in codes if code in intent["jurisdictions"] + intent["unsupported"]]
            for qid in intent["question_ids"]:
                coverage = []
                for code in codes:
                    count = sum(hit["question_id"] == qid and hit["jurisdiction"] == code for hit in hits)
                    missing = [gap for gap in gaps if gap["intent_index"] == index
                               and gap["question_id"] == qid and gap["jurisdiction"] == code]
                    status = "unsupported_scope" if code in intent["unsupported"] else "materials_available" if count else "no_materials"
                    sentence = (scope_by_code[code]["sentence"] if code in intent["unsupported"] else
                                "已取得该目录维度的研究材料；语义、条件和版本仍未核验。" if count else
                                "；".join(dict.fromkeys(gap["sentence"] for gap in missing)) or "本次未取得可用摘录，不表示没有相关规定。")
                    coverage.append({"jurisdiction": code, "jurisdiction_name": CASE_PLACE.get(code, code),
                                     "status": status, "hit_count": count, "sentence": sentence})
                dimensions.append({"question_id": qid, "title": by_id[qid]["title"],
                                   "question": by_id[qid]["text"], "coverage": coverage})
            topic = intent["overview_topic"]
            overviews.append({"intent_index": index, "text": intent["text"], "topic": topic,
                              "title": OVERVIEW_TITLES[topic], "dimensions": dimensions})
        if scope["conflicts"] or not active or (not scope["resolved"] and not scope["unsupported"]):
            outcome = "needs_clarification"
        elif not scope["resolved"] and scope["unsupported"]:
            outcome = "unsupported_scope"
        elif not hits:
            outcome = "needs_clarification" if clarifications else "no_match"
        elif scope["unsupported"] or any(intent["status"] != "materials_available" for intent in active):
            outcome = "partial"
        else:
            outcome = "materials_available"
        labels = {"materials_available": "已取得目录题对应的研究材料；语义、条件及版本未核验，不能视为完整法律回答。",
                  "partial": "仅取得部分研究材料，请查看缺口；语义、条件及版本未核验。",
                  "no_match": "本次未取得对应的可用摘录，不表示没有相关规定。",
                  "unsupported_scope": "所请求法域未被问题摘录流程支持；没有替换成其他国家。",
                  "needs_clarification": "请明确具体争点或确认查询范围，查看细化选项与范围提示。"}
        message = labels[outcome]
        if overviews:
            message = "已按固定目录维度检索研究材料，并逐法域列出缺口；维度不代表完整的股东权利清单或法律结论。 " + message
        if scope["unsupported"]:
            message += " " + " ".join(CASE_PLACE.get(code, code) + "：" + scope_by_code[code]["sentence"] for code in scope["unsupported"])
            if overviews and "us" in scope["unsupported"]:
                message += " 美国公司权益研究还需明确州别、公司形式及版本，不以银行等专门规则替代一般公司法。"
        trace = ["实际查询法域：" + ("、".join(NAMES[code] for code in scope["resolved"]) or "无")]
        if scope["unsupported"]:
            trace.append("未支持法域：" + "、".join(CASE_PLACE.get(code, code) for code in scope["unsupported"]))
        trace.extend("参数冲突：" + json.dumps(conflict, ensure_ascii=False) for conflict in scope["conflicts"])
        trace.extend(f"意图[{index}] {intent['text']}：{intent['status']} " + "、".join(intent["question_ids"])
                     for index, intent in enumerate(intents) if intent["status"] != "background")
        trace.extend(f"未覆盖[{gap['intent_index']}] {gap['text']}：{gap['sentence']}" for gap in gaps)
        cited_count = sum(hit.get("match_basis") == "summary_cited_span" for hit in hits)
        if cited_count:
            trace.append(f"其中 {cited_count} 条因缺少法域检索词，按同题待审概括的完整引用定位；须逐条核对是否切题。")
        trace.append(f"收下摘录：{len(hits)}；案例线索：{len(cases_by_id)}（不替代条文依据）。")
        for intent in intents:
            intent.setdefault("material_coverage", {"status": "not_requested" if intent not in active else "none", "hit_count": 0})
            intent.setdefault("task_coverage", task_coverage())
        result = {"status": "ok", "outcome": outcome,
                "request": {"question": question, "id": question_id, "sides": explicit,
                            "accepted_only": accepted_only, "include_cases": include_cases,
                            "max_hits": max_hits, "byte_budget": byte_budget, "cursor": cursor},
                "material_coverage": {"status": "available" if outcome == "materials_available" else "partial" if hits else "none",
                                      "hit_count": len(hits), "case_count": len(cases_by_id),
                                      "accepted_hit_count": sum(hit["status"] == "accepted" for hit in hits),
                                      "draft_hit_count": sum(hit["status"] != "accepted" for hit in hits),
                                      "basis": "catalog_with_summary_citations" if cited_count else "catalog_lexical_source_matched"},
                "task_coverage": task_coverage(gaps),
                "questions": [{"id": row["id"], "title": row["title"], "url": f"{BASE}/q/{row['id']}"}
                              for row in picked],
                "hits": hits, "gaps": gaps, "cases": list(cases_by_id.values()), "trace": trace,
                "message": message, "intents": intents, "scope": scope, "clarifications": clarifications,
                "overviews": overviews, "scope_coverage": scope_coverage,
                "catalog": catalog_path(rows)}
        if has_summaries:
            summaries = []
            total = 0
            summary_budget = min(4096, byte_budget // 8)
            for (qid, side), summary in summaries_by_cell.items():
                if summary is None:
                    continue
                total += 1
                item = {"question_id": qid, "jurisdiction": side, "overall": summary["overall"],
                        "state": summary["state"], "claim_count": len(summary["claims"]),
                        "read_command": f"python skill/statute-compare/scripts/summary.py --id {qid} --side {side}"}
                if wire_size(summaries + [item]) <= summary_budget:
                    summaries.append(item)
            result["research_summaries"] = {"items": summaries, "remaining_count": total - len(summaries),
                                            "basis": "catalog_question_not_custom_conditions", "status": "draft"}
        return paginate(result, max_hits, byte_budget, cursor,
                        source_fingerprint(conn, targets, rows, faces, case_snapshots))
    finally:
        if started_snapshot and conn.in_transaction:
            conn.rollback()
        conn.row_factory = previous_factory
        if owned_connection:
            conn.close()


class QueryParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main() -> None:
    parser = QueryParser()
    parser.add_argument("--question", default="")
    parser.add_argument("--id", default="")
    parser.add_argument("--side", action="append", default=[])
    parser.add_argument("--args", default="", help="工具调用 JSON、JSON 文件路径或 -（stdin）")
    parser.add_argument("--accepted-only", action="store_true")
    parser.add_argument("--no-cases", action="store_true")
    parser.add_argument("--max-hits", type=int, default=None)
    parser.add_argument("--byte-budget", type=int, default=None)
    parser.add_argument("--cursor", default=None)
    try:
        args = parser.parse_args()
        if args.question == "-" and args.args == "-":
            raise ValueError("question 和 args 不能同时读取 stdin")
        if args.question == "-":
            args.question = sys.stdin.read()
        conflicts = []
        options = {"max_hits": 50, "byte_budget": 65536, "cursor": "", "include_cases": not args.no_cases}
        if args.args:
            if args.args == "-":
                text = sys.stdin.read()
            elif args.args.lstrip("\ufeff \t\r\n").startswith(("{", "[", "```")):
                text = args.args
            else:
                text = Path(args.args).read_text(encoding="utf-8")
            payload = loads_loose(text)
            question, question_id, sides = tool_call(payload)
            obj = unwrap(payload)
            accepted = obj.get("accepted_only", False)
            options.update({key: obj[key] for key in options if key in obj})
            validate_page_args(options["max_hits"], options["byte_budget"], options["cursor"])
            if not isinstance(options["include_cases"], bool):
                raise ValueError("include_cases 需要布尔值")
            if args.no_cases and options["include_cases"]:
                conflicts.append({"parameter": "include_cases", "cli": False, "args": True,
                                  "resolution": "命令行参数优先，参数差异需确认。"})
                options["include_cases"] = False
            if not isinstance(accepted, bool):
                raise ValueError("accepted_only 需要布尔值")
            for name, flag, value in (("question", args.question, question), ("id", args.id, question_id),
                                      ("sides", parse_sides(args.side), sides)):
                if flag and value and flag != value:
                    conflicts.append({"parameter": name, "cli": flag, "args": value,
                                      "resolution": "命令行参数优先，参数差异需确认。"})
            args.question = args.question or question
            args.id = args.id or question_id
            args.side = args.side or sides
            args.accepted_only = args.accepted_only or accepted
        for key in ("max_hits", "byte_budget", "cursor"):
            flag = getattr(args, key)
            if flag is not None:
                if args.args and key in obj and flag != options[key]:
                    conflicts.append({"parameter": key, "cli": flag, "args": options[key],
                                      "resolution": "命令行参数优先，参数差异需确认。"})
                options[key] = flag
        if conflicts and options["cursor"]:
            raise ValueError("分页请求存在 CLI/args 参数冲突；请确认参数后重新查询首页")
        result = run_query(args.question, args.id, args.side, accepted_only=args.accepted_only, **options)
        if conflicts:
            if result.get("pagination", {}).get("next_cursor"):
                raise ValueError("CLI/args 参数冲突不能生成可续取分页；请确认参数后重新查询首页")
            result["scope"]["conflicts"].extend(conflicts)
            result["outcome"] = "needs_clarification"
            result["message"] = "命令行参数与args内容冲突，请确认。"
            result["trace"].extend("参数冲突：" + json.dumps(item, ensure_ascii=False) for item in conflicts)
        if wire_size(result) > options["byte_budget"]:
            raise ValueError("byte_budget 不足以保留完整结果及参数冲突元数据；请增大预算")
    except (ValueError, OSError, sqlite3.Error) as exc:
        fail(str(exc))
    json.dump(result, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
