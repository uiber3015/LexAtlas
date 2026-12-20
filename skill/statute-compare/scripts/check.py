"""只读核对摘录来源，不认证调用方陈述的法律含义。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DB = Path(os.environ.get("LAW_GRAPH_DB", ROOT / "data" / "pilot.sqlite"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import query as query_api  # noqa: E402

WRAPPERS = (
    "arguments", "params", "input", "query", "result", "draft", "args",
    "functionCall", "function_call",
)
NOTICE = "按 request 从当前数据库重新查询；调用方的命中、关联、元数据、空白和案例不作为依据。"
DISCLAIMER = (
    "这里只核对摘录关联、连续原文、偏移和 SHA-256。语义支持、适用性与版本有效性未核查，"
    "可发布：false。调用方 statement 是未经语义审校的草稿，本次不输出，也不生成法律结论。"
)
RAW_STATUS_NOTICE = (
    "原文窗口是 raw_provision 材料，状态 raw，原文（非审定解释）；不是 accepted 解释，"
    "也不证明语义支持、适用条件或所问日期的有效性。catalog/search 仅用于发现材料，不能提交为核对证据。"
)
RAW_REQUEST_FIELDS = (
    "tool", "operation", "question", "keywords", "sides", "provision_id", "start", "length",
    "limit", "offset", "match", "company_type", "as_of", "byte_budget",
)
STATUS_NOTICE = (
    "draft 表示摘录尚未完成人工审定，研究预览可核对其原文；rejected 摘录不得保留。"
    "accepted_only 请求只允许 accepted。这些审核状态与材料空白分别报告；"
    "即使记录为 accepted，本次也不认证语义或版本。"
)


class CheckError(ValueError):
    """输入、查询协议或数据库核对无法完成。"""


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CheckError(message)


def loads_loose(text: str):
    """兼容 BOM、代码围栏和 JSON 前后的工具说明文字。"""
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


def load(path: str):
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    return loads_loose(text)


def objects_of(payload) -> list[dict]:
    found = []
    queue = [(payload, 0)]
    seen = set()
    for obj, depth in queue:
        if not isinstance(obj, dict) or id(obj) in seen:
            continue
        if depth > 16:
            raise CheckError("JSON 工具包装嵌套过深")
        seen.add(id(obj))
        found.append(obj)
        for key in WRAPPERS:
            inner = obj.get(key)
            if isinstance(inner, str):
                try:
                    inner = loads_loose(inner)
                except json.JSONDecodeError:
                    continue
            if isinstance(inner, dict):
                queue.append((inner, depth + 1))
    return found


def as_query(payload) -> dict | None:
    objects = objects_of(payload)
    candidates = [obj for obj in objects if "request" in obj]
    if len(candidates) > 1:
        raise CheckError("包含多份 query request，无法确定本次请求")
    if candidates:
        return candidates[0]
    # 旧输入仍能解析，但 validate 会明确拒绝缺 request 的结果。
    return next((obj for obj in objects if isinstance(obj.get("hits"), list)), None)


def as_claims(payload) -> list | None:
    if isinstance(payload, list):
        return payload
    objects = objects_of(payload)
    candidates = []
    for obj in objects:
        for key in ("claims", "draft"):
            value = obj.get(key)
            if isinstance(value, list):
                if not any(value is item for item in candidates):
                    candidates.append(value)
            elif key == "claims" and key in obj:
                raise CheckError("claims 必须是数组")
    if len(candidates) > 1:
        raise CheckError("包含多份 claims，无法确定本次草稿")
    if candidates:
        return candidates[0]
    return next(([obj] for obj in objects if "provision_id" in obj and "quote" in obj), None)


def mapped_request(query: dict) -> dict:
    if not isinstance(query, dict) or not isinstance(query.get("request"), dict):
        raise CheckError("query 必须包含 request 对象，不能只提交 hits")
    request = query["request"]
    required = ("question", "id", "sides", "accepted_only", "include_cases", "max_hits", "byte_budget", "cursor")
    if not all(key in request for key in required):
        raise CheckError("request 必须包含 " + "、".join(required))
    if not isinstance(request["question"], str) or not isinstance(request["id"], str):
        raise CheckError("request.question 和 request.id 必须是字符串")
    if not request["question"].strip() and not request["id"].strip():
        raise CheckError("request.question 和 request.id 不能同时为空")
    sides = request["sides"]
    if sides is not None and (not isinstance(sides, list) or any(
        not isinstance(side, str) or not side.strip() for side in sides
    )):
        raise CheckError("request.sides 必须是字符串数组或 null")
    if type(request["accepted_only"]) is not bool or type(request["include_cases"]) is not bool:
        raise CheckError("request.accepted_only 和 request.include_cases 必须是布尔值")
    try:
        query_api.validate_page_args(request["max_hits"], request["byte_budget"], request["cursor"])
    except ValueError as exc:
        raise CheckError(str(exc)) from exc
    return {
        "question": request["question"],
        "question_id": request["id"],
        "sides": list(sides) if sides is not None else None,
        "accepted_only": request["accepted_only"],
        **{key: request[key] for key in ("include_cases", "max_hits", "byte_budget", "cursor")},
    }


def mapped_raw_request(query: dict) -> dict:
    """原文协议不接受默认补字段、额外参数或 annotated 查询参数。"""
    if not isinstance(query, dict) or not isinstance(query.get("request"), dict):
        raise CheckError("retrieve 必须包含完整 request 对象")
    request = query["request"]
    if set(request) != set(RAW_REQUEST_FIELDS):
        raise CheckError("retrieve request 必须精确包含 " + "、".join(RAW_REQUEST_FIELDS))
    if request["tool"] != "retrieve" or request["operation"] not in ("catalog", "search", "get"):
        raise CheckError("retrieve request.tool 或 operation 无效")
    for key in ("question", "provision_id", "match", "company_type", "as_of"):
        if not isinstance(request[key], str) or "\x00" in request[key]:
            raise CheckError(f"request.{key} 必须是不含 NUL 的字符串")
    if not request["question"].strip():
        raise CheckError("request.question 必须保留完整非空原问题")
    for key in ("keywords", "sides"):
        value = request[key]
        if key == "sides" and value is None:
            continue
        if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
            raise CheckError(f"request.{key} 必须是非空字符串的数组" + ("或 null" if key == "sides" else ""))
    if len(request["keywords"]) > 16 or any(len(word) > 200 or chr(0) in word for word in request["keywords"]):
        raise CheckError("request.keywords 最多 16 项，每项最多 200 字符且不含 NUL")
    for key, minimum, maximum in (
        ("start", 0, 2**63 - 1), ("length", 1, 8000), ("limit", 1, 50),
        ("offset", 0, 10000), ("byte_budget", 1, 1048576),
    ):
        if type(request[key]) is not int or not minimum <= request[key] <= maximum:
            raise CheckError(f"request.{key} 必须是 {minimum}..{maximum} 范围内的整数")
    if request["match"] not in ("any", "all"):
        raise CheckError("request.match 必须是 any 或 all")
    if request["operation"] != "get":
        raise CheckError("只有 retrieve get 原文窗口允许核对；catalog/search 命中不是证据")
    if not request["provision_id"].strip():
        raise CheckError("retrieve get 必须包含非空 provision_id")
    return {key: list(value) if isinstance(value, list) else value
            for key, value in request.items() if key != "tool"}


def canonical_retrieval(mapped: dict, conn: sqlite3.Connection) -> dict:
    # retrieve.py 可由同工作区另一任务交付；annotated 路径不依赖此模块。
    try:
        import retrieve
    except ImportError as exc:
        raise CheckError("retrieve.py 尚未提供 run_retrieval API，请使用配套版本") from exc
    run_retrieval = getattr(retrieve, "run_retrieval", None)
    if not callable(run_retrieval):
        raise CheckError("retrieve.py 缺少 run_retrieval API，请使用配套版本")
    try:
        canonical = run_retrieval(**mapped, conn=conn)
    except ValueError as exc:
        raise CheckError(f"可信原文检索未完成：{exc}") from exc
    if not isinstance(canonical, dict) or canonical.get("status") != "ok":
        raise CheckError("可信原文检索失败，未取得 status=ok 的结果")
    if not isinstance(canonical.get("outcome"), str) or not canonical["outcome"]:
        raise CheckError("可信原文检索缺少 outcome")
    if mapped_raw_request(canonical) != mapped:
        raise CheckError("可信原文检索 request 与本次完整请求不一致")
    for key in ("questions", "hits", "gaps", "cases", "trace", "intents", "clarifications", "scope_coverage", "overviews"):
        if not isinstance(canonical.get(key), list):
            raise CheckError(f"可信原文检索缺少 {key} 数组")
        if not all(isinstance(row, str if key == "trace" else dict) for row in canonical[key]):
            raise CheckError(f"可信原文检索 {key} 记录格式错误")
    for key in ("scope", "material_coverage", "task_coverage", "pagination"):
        if not isinstance(canonical.get(key), dict):
            raise CheckError(f"可信原文检索缺少 {key} 对象")
    if query_api.wire_size(canonical) > mapped["byte_budget"]:
        raise CheckError("可信原文检索超过 byte_budget")
    if len(canonical["hits"]) > 1:
        raise CheckError("retrieve get 只能返回唯一连续原文窗口")
    for hit in canonical["hits"]:
        if "question_id" not in hit or hit["question_id"] is not None or hit.get("material_type") != "raw_provision" or hit.get("status") != "raw" or hit.get("status_label") != "原文（非审定解释）" or hit.get("cites") != []:
            raise CheckError("可信 get hit 必须是无题目关联的 raw_provision 原文（非审定解释）")
        if not all(isinstance(hit.get(key), str) and hit[key] for key in (
            "provision_id", "jurisdiction", "jurisdiction_name", "instrument_id", "quote", "body_sha256", "source_url", "map_url"
        )) or not isinstance(hit.get("instrument", hit.get("instrument_name")), str):
            raise CheckError("可信 get hit 缺少原文、来源、法律、法域或哈希")
        if not all(key in hit for key in ("number", "number_label", "quote_start", "quote_end", "in_force_label", "in_force_source", "limitation")):
            raise CheckError("可信 get hit 缺少偏移、条号或来源版本元数据")
    return canonical


def raw_source_error(conn: sqlite3.Connection, hit: dict, mapped: dict, scope: dict) -> tuple[str, str] | None:
    """独立从原库核对 get 的完整窗口，不依赖 finding 或调用方 scope。"""
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        """SELECT p.id, p.instrument_id, p.body, p.body_sha256, i.jurisdiction
           FROM provision p JOIN instrument i ON i.id=p.instrument_id WHERE p.id=?""",
        (hit["provision_id"],),
    ).fetchone()
    if row is None or row["id"] != mapped["provision_id"] or any(
        row[key] != hit.get(key) for key in ("instrument_id", "jurisdiction")
    ):
        return "source_association", "原文窗口的条文、法律或法域不属于本次 get 请求"
    resolved = scope.get("raw_searched", scope.get("resolved", scope.get("searched")))
    if (mapped["sides"] and row["jurisdiction"] not in mapped["sides"]) or (
        isinstance(resolved, list) and row["jurisdiction"] not in resolved
    ):
        return "source_scope", "原文窗口不在本次可信重取的法域范围内"
    body, digest = row["body"], row["body_sha256"]
    if not isinstance(body, str) or not isinstance(digest, str) or hashlib.sha256(body.encode("utf-8")).hexdigest() != digest or hit["body_sha256"] != digest:
        return "source_hash", "原文实际 SHA-256、数据库保存值或此次重取哈希不一致"
    start, end = hit["quote_start"], hit["quote_end"]
    expected_start = mapped["start"]
    expected_end = min(expected_start + mapped["length"], len(body))
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(body) or start != expected_start or end != expected_end or hit["quote"] != body[start:end]:
        return "source_offsets", "重取原文必须等于请求的完整连续窗口及 Unicode 字符坐标，不能裁剪或移动"
    return None


def validate_raw(query: dict, claims: list, *, conn: sqlite3.Connection | None = None) -> dict:
    mapped = mapped_raw_request(query)
    if not isinstance(claims, list):
        raise CheckError("claims 必须是数组")
    owned = conn is None
    if owned:
        conn = connect()
    snapshot_owned = not conn.in_transaction
    cursor = conn.cursor()
    cursor.row_factory = None
    was_query_only = cursor.execute("PRAGMA query_only").fetchone()[0]
    try:
        conn.execute("PRAGMA query_only=ON")
        if snapshot_owned:
            conn.execute("BEGIN")
        canonical = canonical_retrieval(mapped, conn)
        extracts, blocked = [], []
        for index, claim in enumerate(claims, 1):
            def block(code: str, reason: str) -> None:
                blocked.append({"index": index, "code": code, "reason": reason})

            if not isinstance(claim, dict):
                block("invalid_claim", "claim 必须是对象")
                continue
            invalid = next((key for key in ("provision_id", "quote", "body_sha256")
                            if not isinstance(claim.get(key), str) or not claim[key]
                            or (key != "quote" and not claim[key].strip())), None)
            if invalid:
                block("invalid_" + invalid, f"原文 claim 必须包含非空字符串 {invalid}")
                continue
            if any(type(claim.get(key)) is not int for key in ("quote_start", "quote_end")) or not 0 <= claim["quote_start"] < claim["quote_end"]:
                block("invalid_offsets", "原文 claim 必须包含合法整数 quote_start 和 quote_end")
                continue
            if claim.get("question_id") is not None or "finding_id" in claim:
                block("invalid_association", "原文窗口不能冒充带 question_id/finding_id 的审定解释")
                continue
            if "statement" in claim and not isinstance(claim["statement"], str):
                block("invalid_statement", "可选 statement 必须是字符串；只视为未经语义审校的草稿")
                continue
            hit = next((row for row in canonical["hits"] if row["provision_id"] == claim["provision_id"]), None)
            if hit is None:
                block("not_in_query", "条文不在此次可信 get 窗口中；调用方拼入的 hit、来源及范围不作为依据")
                continue
            if any(claim[key] != hit[key] for key in ("quote", "quote_start", "quote_end", "body_sha256")):
                block("window_mismatch", "claim 须逐字等于此次重取的完整原文窗口、坐标及哈希，不能裁剪或跨窗口")
                continue
            problem = raw_source_error(conn, hit, mapped, canonical["scope"])
            if problem:
                block(*problem)
                continue
            extracts.append({
                "index": index, "hit": dict(hit), "quote": hit["quote"],
                "start": hit["quote_start"], "end": hit["quote_end"], "body_sha256": hit["body_sha256"],
                "validation": "source_matched", "assurance": assurance("passed"),
            })
        outcome = "no_claims" if not claims else ("partial" if extracts and blocked else "passed" if extracts else "blocked")
        return {
            "status": "ok", "outcome": outcome, "query_outcome": canonical["outcome"],
            **{key: canonical[key] for key in (
                "request", "material_coverage", "task_coverage", "pagination", "questions", "intents",
                "clarifications", "scope", "scope_coverage", "overviews", "gaps", "cases", "trace",
            )},
            "extracts": extracts, "blocked": blocked,
            "counts": {"submitted": len(claims), "kept": len(extracts), "blocked": len(blocked)},
            "assurance": assurance("passed" if extracts and not blocked else "partial" if extracts else "not_checked"),
            "notices": [NOTICE, DISCLAIMER, RAW_STATUS_NOTICE],
        }
    finally:
        if owned:
            conn.close()
        else:
            if snapshot_owned and conn.in_transaction:
                conn.rollback()
            if not was_query_only:
                conn.execute("PRAGMA query_only=OFF")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    # 重新查询与后续原文核对共用只读快照。
    conn.execute("BEGIN")
    return conn


def canonical_query(mapped: dict, conn: sqlite3.Connection) -> dict:
    run_query = getattr(query_api, "run_query", None)
    if not callable(run_query):
        raise CheckError("query.py 缺少 run_query API，请使用配套版本")
    try:
        canonical = run_query(**mapped, conn=conn)
    except ValueError as exc:
        raise CheckError(f"可信查询未完成：{exc}") from exc
    if not isinstance(canonical, dict) or canonical.get("status") != "ok":
        raise CheckError("可信查询失败，未取得 status=ok 的结果")
    if not isinstance(canonical.get("outcome"), str) or not canonical["outcome"]:
        raise CheckError("可信查询缺少 outcome")
    for key in ("questions", "hits", "gaps", "cases", "trace", "intents", "clarifications", "scope_coverage", "overviews"):
        if not isinstance(canonical.get(key), list):
            raise CheckError(f"可信查询缺少 {key} 数组")
    if not isinstance(canonical.get("scope"), dict):
        raise CheckError("可信查询缺少 scope 对象")
    if not all(isinstance(row, dict) for key in ("questions", "hits", "gaps", "cases", "intents", "clarifications") for row in canonical[key]):
        raise CheckError("可信查询包含格式错误的记录")
    for row in canonical["clarifications"]:
        if type(row.get("intent_index")) is not int or not all(
            isinstance(row.get(key), str) for key in ("text", "reason")
        ) or not isinstance(row.get("options"), list):
            raise CheckError("可信查询 clarifications 记录格式错误")
        if not all(isinstance(option, dict) and all(
            isinstance(option.get(key), str) for key in ("question_id", "title", "question")
        ) for option in row["options"]):
            raise CheckError("可信查询 clarifications.options 记录格式错误")
    for row in canonical["scope_coverage"]:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), str) for key in ("jurisdiction", "jurisdiction_name", "sentence")
        ) or type(row.get("question_flow_supported")) is not bool or not all(
            type(row.get(key)) is int and row[key] >= 0
            for key in ("raw_instrument_count", "raw_provision_count", "stored_extract_count")
        ) or not isinstance(row.get("status"), str) or row["status"] not in (
            "question_flow_supported", "raw_only", "not_collected", "question_flow_unavailable"
        ):
            raise CheckError("可信查询 scope_coverage 记录格式错误")
    for row in canonical["overviews"]:
        if not isinstance(row, dict) or type(row.get("intent_index")) is not int or row["intent_index"] < 0 or not all(
            isinstance(row.get(key), str) for key in ("text", "topic", "title")
        ) or not isinstance(row.get("dimensions"), list):
            raise CheckError("可信查询 overviews 记录格式错误")
        for dimension in row["dimensions"]:
            if not isinstance(dimension, dict) or not all(
                isinstance(dimension.get(key), str) for key in ("question_id", "title", "question")
            ) or not isinstance(dimension.get("coverage"), list):
                raise CheckError("可信查询 overviews.dimensions 记录格式错误")
            for coverage in dimension["coverage"]:
                if not isinstance(coverage, dict) or not all(
                    isinstance(coverage.get(key), str) for key in ("jurisdiction", "jurisdiction_name", "sentence")
                ) or type(coverage.get("hit_count")) is not int or coverage["hit_count"] < 0 or not isinstance(
                    coverage.get("status"), str
                ) or coverage["status"] not in ("materials_available", "no_materials", "unsupported_scope"):
                    raise CheckError("可信查询 overviews.dimensions.coverage 记录格式错误")
    if not all(isinstance(step, str) for step in canonical["trace"]):
        raise CheckError("可信查询 trace 必须是字符串数组")
    mapped_request(canonical)
    for key in ("material_coverage", "task_coverage", "pagination"):
        if not isinstance(canonical.get(key), dict):
            raise CheckError(f"可信查询缺少 {key} 对象")
    if query_api.wire_size(canonical) > mapped["byte_budget"]:
        raise CheckError("可信查询超过 byte_budget")
    return canonical


def source_error(conn: sqlite3.Connection, hit: dict, accepted_only: bool) -> tuple[str, str] | None:
    """核对当前 finding 关联、完整摘录及其原始偏移和正文哈希。"""
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        """SELECT f.question_id, f.provision_id, f.jurisdiction, f.status,
                  f.quote, f.quote_start, f.quote_end, p.body, p.body_sha256,
                  p.instrument_id, i.jurisdiction AS source_jurisdiction
           FROM finding f JOIN provision p ON p.id = f.provision_id
           JOIN instrument i ON i.id = p.instrument_id WHERE f.id = ?""",
        (hit["finding_id"],),
    ).fetchone()
    if row is None or any(row[key] != hit.get(key) for key in (
        "question_id", "provision_id", "jurisdiction", "instrument_id", "status"
    )) or row["source_jurisdiction"] != row["jurisdiction"]:
        return "finding_association", "摘录记录与题目、条文、法域、法律或状态不一致"
    if row["status"] == "rejected":
        return "rejected", "该摘录已被拒绝（rejected），不能作为保留材料"
    if accepted_only and row["status"] != "accepted":
        return "not_accepted", "本次只允许 accepted；draft 摘录尚未审定，不能保留"
    body, stored_hash = row["body"], row["body_sha256"]
    if not isinstance(body, str) or not isinstance(stored_hash, str) or hashlib.sha256(body.encode("utf-8")).hexdigest() != stored_hash:
        return "source_hash", "原文 SHA-256 与数据库保存值不一致"
    if hit.get("body_sha256") != stored_hash:
        return "source_hash", "可信摘录的原文哈希与当前记录不一致"
    full_quote = row["quote"]
    start, end = row["quote_start"], row["quote_end"]
    if not isinstance(full_quote, str) or not full_quote.strip() or type(start) is not int or type(end) is not int:
        return "finding_offsets", "保存的摘录或偏移格式无效"
    if not 0 <= start < end <= len(body) or body[start:end] != full_quote:
        return "finding_offsets", "保存的完整摘录与原文偏移不一致"
    hit_start, hit_end = hit.get("quote_start"), hit.get("quote_end")
    if type(hit_start) is not int or type(hit_end) is not int:
        return "source_offsets", "可信摘录的偏移必须是整数"
    if hit_start != start or hit_end != end or hit["quote"] != full_quote:
        return "source_offsets", "可信摘录须逐字等于保存的完整摘录，且使用相同的原始偏移"
    return None


def assurance(source_integrity: str) -> dict:
    return {
        "source_integrity": source_integrity,
        "semantic_entailment": "not_checked",
        "version_validity": "not_checked",
        "conditions_and_exceptions": "not_checked",
        "complete_legal_answer": False,
        "publishable": False,
        "legal_conclusions": "not_produced",
        "caller_statements": "unreviewed_draft_omitted",
    }


def validate(query: dict, claims: list, *, conn: sqlite3.Connection | None = None) -> dict:
    """只返回可信来源摘录；外部连接的生命周期由调用方管理。"""
    if isinstance(query, dict) and isinstance(query.get("request"), dict) and query["request"].get("tool") == "retrieve":
        return validate_raw(query, claims, conn=conn)
    mapped = mapped_request(query)
    if not isinstance(claims, list):
        raise CheckError("claims 必须是数组")
    owned = conn is None
    if owned:
        conn = connect()
    try:
        canonical = canonical_query(mapped, conn)
        question_ids = {row.get("id") for row in canonical["questions"] if isinstance(row.get("id"), str)}
        allowed = {}
        for hit in canonical["hits"]:
            if not all(isinstance(hit.get(key), str) and hit[key] for key in (
                "question_id", "provision_id", "quote", "body_sha256"
            )) or type(hit.get("finding_id")) is not int:
                raise CheckError("可信 hit 缺少题目、条文、摘录、哈希或 finding_id")
            if hit["question_id"] not in question_ids:
                raise CheckError("可信 hit 不属于返回的功能问题")
            allowed.setdefault((hit["question_id"], hit["provision_id"]), []).append(hit)
        extracts, blocked = [], []
        for index, claim in enumerate(claims, 1):
            def block(code: str, reason: str) -> None:
                blocked.append({"index": index, "code": code, "reason": reason})

            if not isinstance(claim, dict):
                block("invalid_claim", "claim 必须是对象")
                continue
            invalid = next((key for key in ("question_id", "provision_id", "quote") if not isinstance(claim.get(key), str) or not claim[key].strip()), None)
            if invalid:
                block("invalid_" + invalid, f"claim 必须包含非空字符串 {invalid}")
                continue
            if "finding_id" in claim and (type(claim["finding_id"]) is not int or claim["finding_id"] <= 0):
                block("invalid_finding_id", "finding_id 必须是正整数")
                continue
            if "statement" in claim and not isinstance(claim["statement"], str):
                block("invalid_statement", "可选 statement 必须是字符串；只视为未经语义审校的草稿")
                continue
            candidates = allowed.get((claim["question_id"], claim["provision_id"]), [])
            if "finding_id" in claim:
                candidates = [hit for hit in candidates if hit["finding_id"] == claim["finding_id"]]
            if not candidates:
                block("not_in_query", "题目、条文或 finding 关联不在本次可信查询中；不会使用调用方拼入的 hit（draft/rejected 状态另见审核说明）")
                continue
            matches = [hit for hit in candidates if hit["quote"] == claim["quote"]]
            if len(matches) != 1:
                block("quote_mismatch" if not matches else "ambiguous_finding", "引文须逐字等于本次可信摘录，且唯一对应一个 finding")
                continue
            hit = matches[0]
            problem = source_error(conn, hit, mapped["accepted_only"])
            if problem:
                block(*problem)
                continue
            extracts.append({
                "index": index,
                "hit": dict(hit),
                "quote": hit["quote"],
                "start": hit["quote_start"],
                "end": hit["quote_end"],
                "body_sha256": hit["body_sha256"],
                "validation": "source_matched",
                "assurance": assurance("passed"),
            })
        outcome = "no_claims" if not claims else ("partial" if extracts and blocked else "passed" if extracts else "blocked")
        return {
            "status": "ok",
            "outcome": outcome,
            "query_outcome": canonical["outcome"],
            "request": canonical["request"],
            "material_coverage": canonical["material_coverage"],
            "task_coverage": canonical["task_coverage"],
            "pagination": canonical["pagination"],
            "questions": canonical["questions"],
            "intents": canonical["intents"],
            "clarifications": canonical["clarifications"],
            "scope": canonical["scope"],
            "scope_coverage": canonical["scope_coverage"],
            "overviews": canonical["overviews"],
            "gaps": canonical["gaps"],
            "cases": canonical["cases"],
            "trace": canonical["trace"],
            "extracts": extracts,
            "blocked": blocked,
            "counts": {"submitted": len(claims), "kept": len(extracts), "blocked": len(blocked)},
            "assurance": assurance("passed" if extracts and not blocked else "partial" if extracts else "not_checked"),
            "notices": [NOTICE, DISCLAIMER, STATUS_NOTICE],
        }
    finally:
        if owned:
            conn.close()


def display_label(hit: dict) -> str:
    raw = re.sub(r"\s+", " ", hit.get("number_label") or "").strip()
    pid = str(hit.get("provision_id") or "")
    number = hit.get("number")
    if pid.startswith("kr-"):
        match = re.match(r"제\d+조(?:의\d+)?(?:\([^)]{1,48}\))?", raw)
        if match:
            return match.group(0)
        if number:
            return f"제{number}조"
    if pid.startswith("th-"):
        match = re.match(r"มาตรา\s*\S+", raw)
        if match and not raw.startswith("ส่วน"):
            return match.group(0)
        if number:
            return f"มาตรา {number}"
    if pid.startswith("vn-"):
        match = re.match(r"Điều\s+\d+", raw)
        if match:
            return match.group(0)
    if pid.startswith("sa-"):
        match = re.match(r"المادة\s*\S+", raw)
        if match:
            return match.group(0)
    for mark in ("①", "②"):
        at = raw.find(mark)
        if at > 0:
            raw = raw[:at].strip(" ·")
            break
    return raw[:31] + "…" if len(raw) > 32 else raw


def quote_block(text: str) -> str:
    return "\n".join("> " + line if line else ">" for line in (text.splitlines() or [""]))


def render(result: dict) -> str:
    raw_material = result["request"].get("tool") == "retrieve"
    status_notice = RAW_STATUS_NOTICE if raw_material else STATUS_NOTICE
    lines = [
        "## 来源摘录核对", "",
        f"摘录核对结果：{result['outcome']}。查询覆盖结果：{result['query_outcome']}。", "",
        DISCLAIMER, "",
    ]
    if result["scope_coverage"]:
        lines += ["## 法域覆盖与阻塞", "", "以下计数仅表示数据库存储数量，不表示来源已核验或有可用材料。", ""]
        # 先呈现阻塞法域，避免目录或存储数量掩盖查询能力缺口。
        rows = sorted(result["scope_coverage"], key=lambda row: row["status"] == "question_flow_supported")
        for row in rows:
            if raw_material:
                raw_count = row.get("raw_provision_count")
                raw_available = row.get("raw_flow_supported") is True or (type(raw_count) is int and raw_count > 0)
                label = "原文可查询（非审定解释）" if raw_available else "原文材料缺口"
            else:
                label = "问题流程支持" if row["status"] == "question_flow_supported" else "法域阻塞"
            sentence = row["sentence"]
            if raw_material and row["status"] == "raw_only":
                sentence = "问题摘录流程未支持该法域；原文可通过 retrieve 检索并核对 get 窗口，仍不是审定解释或法律结论。"
            laws, provisions, stored = (
                row.get(key) if row.get(key) is not None else "未统计"
                for key in ("raw_instrument_count", "raw_provision_count", "stored_extract_count")
            )
            lines += [
                f"- {row['jurisdiction_name']}（{row['jurisdiction']}）：{label} [{row['status']}]；{sentence}",
                f"  存储计数：法律 {laws}，条文 {provisions}，摘录 {stored}。",
            ]
        lines.append("")
    if result["overviews"]:
        lines += [
            "## 固定目录研究总览", "",
            "以下为固定目录研究维度，不是完整法律答案。材料数按完整检索统计，不是当前页数量；"
            "目录维度和计数不能授权提交摘录，仍须匹配当前页可信 hit 并核对数据库来源。", "",
        ]
        for row in result["overviews"]:
            lines += [f"### 第 {row['intent_index'] + 1} 个意图：{row['title']}", "", f"请求：{row['text']}；主题：{row['topic']}", ""]
            for dimension in row["dimensions"]:
                lines += [f"#### {dimension['title']}（{dimension['question_id']}）", "", dimension["question"], ""]
                for coverage in dimension["coverage"]:
                    label = "材料可检索" if coverage["status"] == "materials_available" else "材料缺口" if coverage["status"] == "no_materials" else "法域不支持"
                    lines.append(
                        f"- {coverage['jurisdiction_name']}（{coverage['jurisdiction']}）：{label} [{coverage['status']}]；"
                        f"完整检索材料数：{coverage['hit_count']}；{coverage['sentence']}"
                    )
                lines.append("")
    if not result["extracts"]:
        lines += ["本次没有通过原文核对的提交摘录，不作法律结论。", ""]
    titles = {row["id"]: row.get("title", row["id"]) for row in result["questions"]}
    by_question = {}
    for item in result["extracts"]:
        by_question.setdefault(item["hit"]["question_id"], []).append(item)
    for question_id, items in by_question.items():
        title = "原文窗口（非审定解释）" if question_id is None else titles.get(question_id, question_id)
        lines += [f"### {title}", ""]
        for item in items:
            hit = item["hit"]
            lines += [
                f"{hit['jurisdiction_name']} · {hit.get('instrument', hit.get('instrument_name', ''))} · {display_label(hit)} · {hit['status_label']}", "",
                "原文核对通过；语义、版本未核查；不可发布。", "",
                quote_block(item["quote"]), "", f"原文 {hit['source_url']}", f"图谱 {hit['map_url']}",
            ]
            for key, label in (("in_force_label", "来源有效性标签（未核查）"), ("limitation", "来源限制")):
                if hit.get(key):
                    lines.append(f"{label}：{hit[key]}")
            for cite in hit.get("cites") or []:
                lines.append(f"同一法律内的引用 {cite['url']}")
            lines.append("")
    if result["clarifications"]:
        lines += ["## 查询细化建议", "", "以下仅为查询细化选项，不是证据，也不构成法律结论。", ""]
        for row in result["clarifications"]:
            lines += [f"### 第 {row['intent_index'] + 1} 个意图：{row['text']}", "", f"需要细化：{row['reason']}", ""]
            for option in row["options"]:
                lines.append(f"- {option['title']}（{option['question_id']}）：{option['question']}")
            lines.append("")
    lines += ["## 审核状态说明", "", status_notice, ""]
    lines += ["## 查询覆盖（重新查询）", "", "```json", json.dumps({
        "questions": result["questions"], "scope": result["scope"], "intents": result["intents"],
        "clarifications": result["clarifications"],
        "scope_coverage": result["scope_coverage"], "overviews": result["overviews"],
        "material_coverage": result["material_coverage"], "task_coverage": result["task_coverage"],
        "pagination": result["pagination"],
    }, ensure_ascii=False, indent=2), "```", ""]
    if result["gaps"]:
        lines += ["## 材料空白", ""]
        for gap in result["gaps"]:
            context = " · ".join(value for value in (
                titles.get(gap.get("question_id"), ""),
                gap.get("jurisdiction_name") or gap.get("text", ""),
            ) if value)
            lines.append(f"- {context}：{gap['sentence']}")
        lines.append("")
    if result["cases"]:
        lines += ["## 案例线索（未核验摘要）", "", "以下案例从当前数据库重新检索；摘要未做本次原文、语义或版本核验，不作为法律规则。", ""]
        for case in result["cases"]:
            lines += [f"{case.get('jurisdiction', '')} · {case.get('case_number', '')} · 待审核", ""]
            for key in ("title", "summary"):
                if case.get(key):
                    lines += [case[key], ""]
            if case.get("url"):
                lines += [f"案例 {case['url']}", ""]
    if result["blocked"]:
        lines += ["## 未保留的提交摘录", ""]
        for item in result["blocked"]:
            lines.append(f"- 第 {item['index']} 条 [{item['code']}]：{item['reason']}")
        lines.append("")
    lines += ["以上仅为研究材料；原文匹配不等于人工审定，不构成法律意见。", ""]
    return "\n".join(lines)


def trace_text(result: dict) -> str:
    lines = ["本次来源核对", NOTICE]
    lines.extend("- " + step for step in result["trace"])
    counts = result["counts"]
    lines.append(f"- 摘录 {result['outcome']}；查询 {result['query_outcome']}：提交 {counts['submitted']}，保留 {counts['kept']}，拦截 {counts['blocked']}")
    lines.extend(f"- 第 {item['index']} 条 [{item['code']}]：{item['reason']}" for item in result["blocked"])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    json_output = "--format=json" in argv or any(argv[i:i + 2] == ["--format", "json"] for i in range(len(argv)))
    try:
        parser = Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
        parser.add_argument("--query", default="")
        parser.add_argument("--draft", default="")
        parser.add_argument("--bundle", default="")
        parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
        args = parser.parse_args(argv)
        if args.bundle:
            if args.query or args.draft:
                raise CheckError("--bundle 不能与 --query/--draft 同用")
            bundle = load(args.bundle)
            query, claims = as_query(bundle), as_claims(bundle)
        else:
            if not args.query or not args.draft:
                raise CheckError("需要 --query 与 --draft，或一份 --bundle")
            if args.query == "-" and args.draft == "-":
                raise CheckError("不能从同一标准输入读两份 JSON，请改用 --bundle -")
            query, claims = as_query(load(args.query)), as_claims(load(args.draft))
        if query is None:
            raise CheckError("query 必须包含 request 对象")
        if claims is None:
            raise CheckError("draft 必须包含 claims 数组")
        result = validate(query, claims)
        output = json.dumps(result, ensure_ascii=False) + "\n" if args.format == "json" else render(result)
        sys.stdout.write(output)
        sys.stderr.write(trace_text(result))
        return 0 if result["outcome"] == "passed" else 2
    except (OSError, UnicodeError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError) as exc:
        message = f"核对未完成：{exc}"
        if json_output:
            sys.stdout.write(json.dumps({"status": "error", "outcome": "error", "message": message}, ensure_ascii=False) + "\n")
        sys.stderr.write(message + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
