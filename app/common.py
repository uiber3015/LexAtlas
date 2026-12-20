"""路径、数据库和摘录核对。"""
from __future__ import annotations

import hashlib
import html
import os
import re
import sqlite3
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

APP = Path(__file__).resolve().parent
ROOT = APP.parent
DB = Path(os.environ.get("LAW_GRAPH_DB", ROOT / "data" / "pilot.sqlite"))
LAW = ROOT / "sources"
RAW = ROOT / "data" / "raw.jsonl"
MODEL_NAME = "qwen3.8-flash-next-q2_0"
MODEL_QUANT = "Q2"

SCHEMA = """
CREATE TABLE IF NOT EXISTS instrument (
  id TEXT PRIMARY KEY,
  jurisdiction TEXT NOT NULL,
  title TEXT NOT NULL,
  language TEXT NOT NULL,
  directory TEXT NOT NULL,
  rank_label TEXT NOT NULL,
  in_force_label TEXT NOT NULL,
  in_force_source TEXT NOT NULL,
  limitation TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provision (
  id TEXT PRIMARY KEY,
  instrument_id TEXT NOT NULL,
  number INTEGER NOT NULL,
  number_label TEXT NOT NULL,
  path TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  body_sha256 TEXT NOT NULL,
  FOREIGN KEY (instrument_id) REFERENCES instrument(id)
);
CREATE TABLE IF NOT EXISTS edge (
  id INTEGER PRIMARY KEY,
  src_id TEXT NOT NULL,
  dst_id TEXT,
  kind TEXT NOT NULL,
  snippet TEXT NOT NULL,
  status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS question (
  id TEXT PRIMARY KEY,
  text TEXT NOT NULL,
  cn_terms TEXT NOT NULL,
  vn_terms TEXT NOT NULL,
  cn_instruments TEXT NOT NULL,
  vn_instruments TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidate (
  question_id TEXT NOT NULL,
  provision_id TEXT NOT NULL,
  side TEXT NOT NULL,
  score INTEGER NOT NULL,
  rank INTEGER NOT NULL,
  PRIMARY KEY (question_id, provision_id)
);
CREATE TABLE IF NOT EXISTS finding (
  id INTEGER PRIMARY KEY,
  question_id TEXT NOT NULL,
  jurisdiction TEXT NOT NULL,
  provision_id TEXT,
  quote TEXT,
  quote_start INTEGER,
  quote_end INTEGER,
  gloss_zh TEXT,
  model_name TEXT,
  model_quant TEXT,
  status TEXT NOT NULL,
  reject_reason TEXT,
  UNIQUE (question_id, provision_id, quote)
);
CREATE TABLE IF NOT EXISTS gap (
  question_id TEXT NOT NULL,
  jurisdiction TEXT NOT NULL,
  kind TEXT NOT NULL,
  PRIMARY KEY (question_id, jurisdiction)
);
CREATE TABLE IF NOT EXISTS comparison (
  question_id TEXT PRIMARY KEY,
  conclusion TEXT,
  note_zh TEXT,
  finding_ids TEXT NOT NULL,
  model_name TEXT,
  model_quant TEXT,
  status TEXT NOT NULL,
  reject_reason TEXT
);
CREATE TABLE IF NOT EXISTS job (
  question_id TEXT NOT NULL,
  side TEXT NOT NULL,
  status TEXT NOT NULL,
  detail TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (question_id, side)
);
CREATE TABLE IF NOT EXISTS aspect (
  question_id TEXT NOT NULL,
  dimension TEXT NOT NULL,
  note_zh TEXT NOT NULL,
  status TEXT NOT NULL,
  reject_reason TEXT,
  PRIMARY KEY (question_id, dimension)
);
CREATE TABLE IF NOT EXISTS country_note (
  question_id TEXT PRIMARY KEY,
  conclusion TEXT,
  note_zh TEXT,
  status TEXT NOT NULL,
  model_name TEXT,
  model_quant TEXT
);
CREATE TABLE IF NOT EXISTS digest (
  provision_id TEXT PRIMARY KEY,
  quote TEXT,
  quote_start INTEGER,
  quote_end INTEGER,
  gloss_zh TEXT,
  status TEXT NOT NULL,
  FOREIGN KEY (provision_id) REFERENCES provision(id)
);
"""

_CN_DIGIT = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def cn_number(text: str) -> int | None:
    text = text.strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    total = 0
    current = 0
    seen = False
    for ch in text:
        if ch in _CN_DIGIT:
            current = _CN_DIGIT[ch]
            seen = True
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
            seen = True
        elif ch in ("百", "千"):
            total += (current or 1) * {"百": 100, "千": 1000}[ch]
            current = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    return total + current


def connect(*, writable: bool = False) -> sqlite3.Connection:
    mode = "rw" if writable else "ro"
    conn = sqlite3.connect(f"{DB.resolve().as_uri()}?mode={mode}", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if not writable:
        conn.execute("PRAGMA query_only = ON")
    return conn


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def split_heading(raw: str) -> tuple[str, str]:
    lines = raw.splitlines()
    if lines and lines[0].startswith("#"):
        title = lines[0].lstrip("#").strip()
        body = "\n".join(lines[1:]).strip()
        return title, body
    return "", raw.strip()


_CITE_CN = re.compile(r"第([0-9０-９一二三四五六七八九十百千零〇]+)条")
_CITE_VN = re.compile(r"Điều\s+(\d+)([a-z]?)\b", re.IGNORECASE)


def citation_numbers(body: str, language: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    if language not in ("zh", "vi", "vn"):
        return found
    pattern = _CITE_CN if language == "zh" else _CITE_VN
    for match in pattern.finditer(body):
        if language != "zh" and match.group(2):
            continue
        number = cn_number(match.group(1)) if language == "zh" else int(match.group(1))
        if number is None or number <= 0:
            continue
        found.append((number, match.group(0)))
    return found


def text_segments(body: str) -> list[dict]:
    segments = []
    start = 0
    for number, quote in enumerate(body.splitlines(keepends=True), 1):
        end = start + len(quote)
        segments.append({"index": number, "quote": quote, "start": start, "end": end,
                         "kind": "text_block", "offset_unit": "Unicode code point [start,end)"})
        start = end
    return segments


def citation_occurrences(body: str, language: str) -> list[dict]:
    if language not in ("zh", "vi", "vn"):
        return []
    pattern = _CITE_CN if language == "zh" else _CITE_VN
    result = []
    for match in pattern.finditer(body):
        number = cn_number(match.group(1)) if language == "zh" else int(match.group(1))
        if not number or number < 0:
            continue
        suffix = "" if language == "zh" else match.group(2).lower()
        result.append({"number": str(number) + suffix, "quote": match.group(),
                       "start": match.start(), "end": match.end(), "status": "parsed"})
    return result


def citation_quarantined(src_id: str, dst_id: str, body: str) -> bool:
    if src_id != "vn-enterprise-217":
        return False
    source_law = {
        "vn-enterprise-35": "83/2015/QH13",
        "vn-enterprise-37": "83/2015/QH13",
        "vn-enterprise-23": "08/2017/QH14",
        "vn-enterprise-74": "92/2015/QH13",
        "vn-enterprise-43": "14/2017/QH14",
        "vn-enterprise-19": "25/2018/QH14",
        "vn-enterprise-3": "36/2018/QH14",
    }.get(dst_id)
    return bool(source_law and source_law in body)


class _DisplayText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "p", "div", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("p", "div", "li"):
            self.parts.append("\n")


def display_text(value: str) -> str:
    text = value or ""
    if re.search(r"</?(?:p|div|span|br|b|strong|em|i|ul|ol|li|a)\b", text, re.I):
        parser = _DisplayText()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    else:
        text = html.unescape(text)
    return text.strip() if text.strip() != "-" else ""


def case_material_info(row) -> dict:
    data = dict(row)
    body = data.get("full_text") or ""
    signals = []
    if body.rstrip().endswith(("…", "...")):
        signals.append("末尾存在省略标记")
    if len(body) == 12001:
        signals.append("存在固定长度截取信号")
    if "公开的裁判要旨" in (body.strip().splitlines() or [""])[0]:
        kind, label = "catchwords", "裁判要旨材料"
    elif data.get("origin") == "guiding":
        kind, label = "guiding_case_text", "指导案例材料"
    elif signals:
        kind, label = "excerpt", "裁判节选材料"
    else:
        kind, label = "unverified", "库内案例材料（类型待核实）"
    sources = []
    for raw in re.findall(r"https?://[^\s<>\"'，。；）)]+", (data.get("source_url") or "") + "\n" + (data.get("citations") or "")):
        url = raw.rstrip(".,;")
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
        except ValueError:
            continue
        if (hostname and not parsed.username and not parsed.password and
                not any(ord(ch) < 32 or ord(ch) == 127 for ch in url) and url not in sources):
            sources.append(url)
    return {"material_type": kind, "material_label": label, "completeness": "unverified",
            "completeness_signals": signals, "source_urls": sources,
            "source_review": "not_checked", "body_sha256": sha256(body),
            "offset_unit": "Unicode code point [start,end)",
            "citation_conflict": ("第四十三条第四款" in body and
                                  "第四十三条第一款" in (data.get("citations") or ""))}


def locate_quote(body: str, quote: str) -> tuple[int, int] | None:
    quote = (quote or "").strip()
    if len(quote) < 8:
        return None
    start = body.find(quote)
    if start < 0:
        return None
    return start, start + len(quote)
