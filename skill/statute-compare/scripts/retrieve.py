"""只读分步检索；目录和原文候选不认证法律相关性。"""
from __future__ import annotations

import argparse
from collections import Counter
from functools import lru_cache
import json
import math
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import query as query_api
from search_index import FIELDS, PROJECTION, SOURCE_FROM, _execute, _snapshot, search_candidates

STOP_WORDS = query_api.GENERIC_TERMS | {
    "公司", "企业", "股东", "法律", "规定", "问题", "不同", "异同", "比较", "对比", "保护",
    "the", "and", "of", "a", "an", "in", "is", "are", "what", "how", "different", "difference",
}
REQUEST_FIELDS = (
    "operation", "question", "keywords", "sides", "provision_id", "start", "length", "limit",
    "offset", "match", "company_type", "as_of", "byte_budget",
)
NOTICE = "目录和搜索结果仅是候选；须阅读条文并核对来源。原文不是审定解释，语义、条件例外及版本仍需复核。"


def _tokens(text):
    found = []
    for run in re.findall(r"[\u3400-\u9fff]+|[^\W_]+", text.casefold()):
        if re.fullmatch(r"[\u3400-\u9fff]+", run):
            found.extend(run[i:i + 2] for i in range(len(run) - 1))
        elif len(run) > 1:
            found.append(run)
    return [word for word in found if word not in STOP_WORDS]


@lru_cache(maxsize=4)
def _catalog_index(documents):
    frequencies = [Counter(_tokens(text)) for _, text in documents]
    lengths = [sum(items.values()) for items in frequencies]
    df = Counter(word for items in frequencies for word in items)
    return frequencies, lengths, df, sum(lengths) / max(len(lengths), 1) or 1


def _catalog(conn, keywords, limit, offset):
    rows, _ = query_api.questions(conn)
    documents = tuple((row["id"], " ".join((row["title"], row["text"], *row["terms"]))) for row in rows)
    frequencies, lengths, df, average = _catalog_index(documents)
    terms = set(_tokens(" ".join(keywords)))
    ranked = []
    for row, freq, size in zip(rows, frequencies, lengths):
        matched = sorted(terms & freq.keys())
        if keywords and not matched:
            continue
        score = 0.0
        for word in matched:
            weight = math.log(1 + (len(rows) - df[word] + 0.5) / (df[word] + 0.5))
            score += weight * freq[word] * 2.2 / (freq[word] + 1.2 * (0.25 + 0.75 * size / average))
        ranked.append({"id": row["id"], "title": row["title"], "question": row["text"],
                       "score": round(score, 6), "matched_terms": matched,
                       "material_type": "catalog_candidate"})
    ranked.sort(key=lambda row: (-row["score"], int(row["id"][1:])))
    page = ranked[offset:offset + limit]
    more = offset + len(page) < len(ranked)
    return page, more, offset + len(page) if more else None


def _keywords(values):
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > 16 or any(
        not isinstance(value, str) or not value.strip() or len(value) > 200 or "\x00" in value
        for value in values
    ):
        raise ValueError("keywords 需要最多16个非空字符串，每项最多200字符且不能含NUL")
    return list(dict.fromkeys(value.strip() for value in values))


def _bounds(name, value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} 需要 {minimum}..{maximum} 范围内的整数")


def _context(question, explicit, keywords):
    scope = query_api.resolve_scope(question, explicit)
    selected = explicit or scope["requested"] or list(query_api.SIDES)
    raw_sides = [side for side in selected if side not in scope["excluded"]]
    scope["raw_searched"] = raw_sides if not scope["conflicts"] else []
    intents = query_api.split_intents(question, [])
    excluded = [item["text"].casefold() for item in intents if item["status"] == "excluded"]
    positive = [item["text"].casefold() for item in intents if item["status"] not in ("excluded", "background")]
    for keyword in keywords:
        term = keyword.casefold()
        if any(term in item for item in excluded) and not any(term in item for item in positive):
            scope["conflicts"].append({"parameter": "keywords", "keyword": keyword,
                                       "resolution": "关键词出现在原话排除项中，未检索；请确认范围。"})
    if scope["conflicts"]:
        scope["raw_searched"] = []
    for item in intents:
        if item["status"] not in ("excluded", "background"):
            item["status"] = "retrieval_context"
            item["question_ids"] = []
    return scope, intents


def _hit(row, start, end):
    body = row["body"]
    digest = query_api.sha256(body)
    if digest != row["body_sha256"]:
        raise ValueError(f"条文 {row['id']} 的正文与保存哈希不一致，未返回来源")
    code = row["jurisdiction"]
    return {
        "question_id": None, "provision_id": row["id"], "jurisdiction": code,
        "jurisdiction_name": query_api.CASE_PLACE.get(code, code), "instrument_id": row["instrument_id"],
        "instrument": row["instrument"], "number": row["number"], "number_label": row["number_label"],
        "title": row["title"], "quote": body[start:end], "quote_start": start, "quote_end": end,
        "body_sha256": digest, "material_type": "raw_provision", "status": "raw",
        "status_label": "原文（非审定解释）", "in_force_label": row["in_force_label"],
        "in_force_source": row.get("in_force_source", ""), "limitation": row["limitation"],
        "source_url": f"{query_api.BASE}/p/{row['id']}?start={start}&end={end}",
        "map_url": f"{query_api.BASE}/map#{row['id']}", "cites": [],
    }


def _preview(row, keywords):
    positions = [match.start() for term in keywords
                 for match in [re.search(re.escape(term), row["body"], re.IGNORECASE | re.ASCII)] if match]
    first = min(positions, default=0)
    start = max(0, first - 80)
    hit = _hit(row, start, min(len(row["body"]), start + 480))
    hit["material_type"] = "raw_candidate"
    hit["score"] = row["score"]
    hit["body_length"] = len(row["body"])
    return hit


def _scope_coverage(conn, scope):
    codes = list(dict.fromkeys(scope["requested"] + scope["resolved"] + scope["raw_searched"]))
    slots = ",".join("?" for _ in codes)
    counts = dict(_execute(conn, f"SELECT jurisdiction, COUNT(*) FROM instrument WHERE jurisdiction IN ({slots}) GROUP BY jurisdiction", codes)) if codes else {}
    result = []
    for code in codes:
        laws = counts.get(code, 0)
        supported = code in query_api.SIDES
        status = "question_flow_supported" if supported else "raw_only" if laws else "not_collected"
        sentence = ("本库登记有法律来源，可检索原文；实际条文、主题及版本须按返回材料复核。"
                    if laws else "未登记该法域法律来源，未扩大到其他法域；不表示该法域没有相关规定。")
        if not supported:
            sentence += "问题摘录流程未支持该法域，不能宣称有对应审定解释。"
        result.append({"jurisdiction": code, "jurisdiction_name": query_api.CASE_PLACE.get(code, code),
                       "question_flow_supported": supported, "raw_flow_supported": bool(laws),
                       "raw_instrument_count": laws, "raw_provision_count": None, "stored_extract_count": None,
                       "counts_status": "provisions_and_extracts_not_counted", "status": status, "sentence": sentence})
    return result


def _get(conn, provision_id, sides, start, length):
    cursor = _execute(conn, f"SELECT {PROJECTION}, i.in_force_source FROM {SOURCE_FROM} WHERE p.id = ?", (provision_id,))
    value = cursor.fetchone()
    if value is None:
        return [], None, "not_found"
    row = dict(zip((*FIELDS, "in_force_source"), value))
    if row["jurisdiction"] not in sides:
        return [], None, "out_of_scope"
    if start >= len(row["body"]):
        return [], None, "window_out_of_range"
    end = min(len(row["body"]), start + length)
    hit = _hit(row, start, end)
    hit["body_length"] = len(row["body"])
    return [hit], end if end < len(row["body"]) else None, ""


def run_retrieval(operation, question, keywords=None, sides=None, *, provision_id="", start=0,
                  length=2000, limit=12, offset=0, match="any", company_type="", as_of="",
                  byte_budget=65536, conn=None):
    if operation not in ("catalog", "search", "get"):
        raise ValueError("operation 需要 catalog、search 或 get")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question 必须是完整的非空原问题")
    for name, value in (("provision_id", provision_id), ("company_type", company_type), ("as_of", as_of)):
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError(f"{name} 必须是不含NUL的字符串")
    if "\x00" in question:
        raise ValueError("question 不能包含NUL")
    words = _keywords(keywords)
    explicit = query_api.parse_sides(sides)
    _bounds("start", start, 0, 2**63 - 1)
    _bounds("length", length, 1, 8000)
    _bounds("limit", limit, 1, 50)
    _bounds("offset", offset, 0, 10000)
    _bounds("byte_budget", byte_budget, 1, 1048576)
    if match not in ("any", "all"):
        raise ValueError("match 需要 any 或 all")
    if operation == "search" and not words:
        raise ValueError("search 需要明确的检索关键词，不能自动把整句原问题当作关键词")
    if operation == "get" and not provision_id.strip():
        raise ValueError("get 需要 provision_id")
    if conn is not None and not isinstance(conn, sqlite3.Connection):
        raise ValueError("conn 需要 sqlite3.Connection")
    request = {"tool": "retrieve", "operation": operation, "question": question, "keywords": words,
               "sides": explicit if sides is not None else None, "provision_id": provision_id,
               "start": start, "length": length, "limit": limit, "offset": offset, "match": match,
               "company_type": company_type, "as_of": as_of, "byte_budget": byte_budget}
    scope, intents = _context(question, explicit, words)
    result = {"status": "ok", "outcome": "no_match", "request": request, "hits": [], "questions": [],
              "gaps": [], "cases": [], "trace": [], "intents": intents, "clarifications": [],
              "scope": scope, "scope_coverage": [], "overviews": [], "message": NOTICE,
              "material_coverage": {"status": "raw_window_only" if operation == "get" else "candidates_only", "hit_count": 0},
              "task_coverage": query_api.task_coverage(), "pagination": {"returned_count": 0,
              "has_more": False, "next_offset": None, "next_start": None, "byte_budget": byte_budget}}
    own = conn is None
    if own:
        conn = query_api.connect()
    original_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        with _snapshot(conn):
            result["scope_coverage"] = _scope_coverage(conn, scope)
            raw_sides = scope["raw_searched"]
            if scope["conflicts"]:
                result["outcome"] = "needs_clarification"
            elif not raw_sides:
                result["gaps"].append({"kind": "no_selected_scope", "sentence": "原话没有可检索的正向法域，未扩大范围。"})
            elif operation == "catalog":
                page, more, next_offset = _catalog(conn, words, limit, offset)
                result["questions"] = page
                result["outcome"] = "candidates_available" if page else "no_match"
                result["pagination"].update(returned_count=len(page), has_more=more, next_offset=next_offset)
                result["trace"].append("目录采用BM25词法候选排名，不自动指定题号，不作为法律依据。")
            elif operation == "search":
                page = search_candidates(conn, words, jurisdictions=raw_sides, match=match, limit=limit, offset=offset)
                result["hits"] = [_preview(row, words) for row in page["rows"]]
                result["outcome"] = "candidates_available" if result["hits"] else "no_match"
                result["pagination"].update(returned_count=len(result["hits"]), has_more=page["has_more"], next_offset=page["next_offset"])
                result["trace"].extend(page["warnings"])
                result["trace"].append("明确关键词、法域限定、字面匹配；仅取当前页正文，无全库指纹或隐藏索引写入。")
            else:
                hits, next_start, gap = _get(conn, provision_id, raw_sides, start, length)
                result["hits"] = hits
                result["outcome"] = "raw_material_available" if hits else "no_match"
                result["pagination"].update(returned_count=len(hits), has_more=next_start is not None, next_start=next_start)
                if gap:
                    result["gaps"].append({"kind": gap, "sentence": "条文不存在、超出原话法域或窗口超界，未返回材料；不表示没有相关规定。"})
                result["trace"].append("直接读取条文窗口，按实际正文核对保存哈希；仅此get窗口可提交原文来源核对。")
            result["material_coverage"]["hit_count"] = len(result["hits"])
            result["trace"].append("每页独立只读快照；分页保持原问题、关键词、法域和条件不变，来源变化时重新查询。")
            result["trace"].append("company_type和as_of仅保留为研究条件，未自动验证适用性或历史版本。")
        if query_api.wire_size(result) > byte_budget:
            raise ValueError("byte_budget不足以保留完整原问题、范围与当前页；请减小limit/length或增大预算，未截断来源")
        return result
    finally:
        conn.row_factory = original_factory
        if own:
            conn.close()


def main(argv=None):
    parser = query_api.QueryParser(description=__doc__)
    parser.add_argument("operation", nargs="?", choices=("catalog", "search", "get"))
    parser.add_argument("--question", default=None)
    parser.add_argument("--keyword", action="append", default=None)
    parser.add_argument("--side", action="append", default=None)
    parser.add_argument("--provision-id", default=None)
    parser.add_argument("--start", type=int, default=None)
    parser.add_argument("--length", type=int, default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--offset", type=int, default=None)
    parser.add_argument("--match", choices=("any", "all"), default=None)
    parser.add_argument("--company-type", default=None)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--byte-budget", type=int, default=None)
    parser.add_argument("--args", default=None)
    try:
        args = parser.parse_args(argv)
        payload = {}
        if args.args is not None:
            if args.args == "-":
                raw = sys.stdin.read()
            elif args.args.lstrip("\ufeff \t\r\n").startswith(("{", "```")):
                raw = args.args
            else:
                raw = Path(args.args).read_text(encoding="utf-8")
            payload = query_api.unwrap(query_api.loads_loose(raw))
            if not isinstance(payload, dict) or any(key not in (*REQUEST_FIELDS, "tool") for key in payload):
                raise ValueError("args包含未知字段")
            if "tool" in payload and payload["tool"] != "retrieve":
                raise ValueError("args.tool需要retrieve")
            payload = {key: value for key, value in payload.items() if key != "tool"}
        for name in REQUEST_FIELDS:
            flag = getattr(args, {"keywords": "keyword", "sides": "side"}.get(name, name))
            if flag is not None:
                if name in payload and payload[name] != flag:
                    raise ValueError(f"CLI与args的{name}冲突，请确认；未静默覆盖")
                payload[name] = flag
        if payload.get("question") == "-":
            if args.args == "-":
                raise ValueError("question与args不能同时读取stdin")
            payload["question"] = sys.stdin.read()
        if "operation" not in payload or "question" not in payload:
            raise ValueError("需要operation与完整question")
        result = run_retrieval(**payload)
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 0
    except (ValueError, OSError, sqlite3.Error, TypeError) as exc:
        sys.stdout.write(json.dumps({"status": "error", "outcome": "error", "message": str(exc)}, ensure_ascii=False) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
