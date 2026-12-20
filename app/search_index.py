"""Optional, disposable raw-provision FTS5 sidecar; never initializes the source DB.

Only the explicit ``build`` command (or build_index call) writes an index. Search
opens it read-only and returns source rows, not index payloads or digest glosses.
Terms are OR-ed lexical candidates: words/symbols and overlapping CJK trigrams,
not intent parsing, translation, Chinese semantic segmentation or legal advice.
Both modes recheck literal LIKE predicates against the source (ASCII-insensitive,
otherwise SQLite's LIKE semantics). Raw text and Unicode coordinates are intact.

Freshness deliberately hashes all returned source fields, including the actual
body rather than trusting body_sha256 or row counts. The index payload is also
verified. This costs O(corpus bytes) per indexed request; no unsafe mtime/count
cache or promise of end-to-end speedup is made.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unicodedata
import uuid

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "data" / "pilot.sqlite"
DEFAULT_INDEX = ROOT / "data" / "search.sqlite"
FORMAT_VERSION = "1"
MAX_TERMS = 128
MAX_CANDIDATE_KEYWORDS = 16
MAX_CANDIDATE_KEYWORD_LENGTH = 200
MAX_CANDIDATE_LIMIT = 50
MAX_CANDIDATE_OFFSET = 10_000
FIELDS = (
    "id", "instrument_id", "number", "number_label", "title", "body",
    "body_sha256", "path", "jurisdiction", "instrument", "in_force_label",
    "limitation",
)
PROJECTION = """p.id, p.instrument_id, p.number, p.number_label, p.title,
    p.body, p.body_sha256, p.path, i.jurisdiction, i.title AS instrument,
    i.in_force_label, i.limitation"""
SOURCE_FROM = "main.provision p JOIN main.instrument i ON i.id = p.instrument_id"
SEARCH_FIELDS = ("p.number_label", "p.title", "p.body", "i.title")
ORDER = "i.jurisdiction, p.instrument_id, p.number, p.id"
LEXICAL_WARNING = "词法命中仅是原文研究线索，不证明法律结论、适用范围或版本有效性。"
RAW_WARNING = "仅返回原文及来源元数据；本接口没有审定解释，不返回摘要或其他派生结论。"


def _execute(conn, sql, args=()):
    # Do not mutate the caller's row_factory or transaction/permission settings.
    cursor = conn.cursor()
    cursor.row_factory = None
    return cursor.execute(sql, args)


def _uri(path):
    return Path(path).resolve().as_uri() + "?mode=ro"


@contextmanager
def _snapshot(conn):
    name = "lg_snapshot_" + uuid.uuid4().hex
    _execute(conn, f"SAVEPOINT {name}")
    try:
        yield
    finally:
        # All operations in this scope are reads; preserve any outer transaction.
        _execute(conn, f"RELEASE SAVEPOINT {name}")


def probe_fts5():
    """Probe virtual tables and MATCH in an isolated memory DB, never the source."""
    result = {"fts5": False, "trigram": False, "warnings": []}
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE plain USING fts5(body)")
        result["fts5"] = True
        conn.execute("CREATE VIRTUAL TABLE tri USING fts5(body, tokenize='trigram')")
        conn.execute("INSERT INTO tri VALUES (?)", ("股东有限责任 AbC 100%",))
        chinese = conn.execute("SELECT count(*) FROM tri WHERE tri MATCH ?", ('"有限责"',)).fetchone()[0]
        english = conn.execute("SELECT count(*) FROM tri WHERE tri MATCH ?", ('"abc"',)).fetchone()[0]
        result["trigram"] = chinese == 1 and english == 1
        if not result["trigram"]:
            result["warnings"].append("FTS5 trigram 能力探测未通过；使用扫描。")
    except sqlite3.Error as exc:
        result["warnings"].append(f"FTS5/trigram 不可用；使用扫描：{exc}")
    finally:
        conn.close()
    return result


def _is_cjk(ch):
    value = ord(ch)
    return (
        0x3400 <= value <= 0x4DBF or 0x4E00 <= value <= 0x9FFF
        or 0xF900 <= value <= 0xFAFF or 0x20000 <= value <= 0x323AF
    )


def _terms(text):
    """No 300-character truncation; reject excessive distinct terms explicitly."""
    runs = []
    run = ""
    kind = None
    for ch in text:
        category = unicodedata.category(ch)
        next_kind = (
            "cjk" if _is_cjk(ch) else
            "word" if (category[0] in "LNM" or ch in "_%\\"
                       or (ch == ":" and len(run) == 1 and run.isascii() and run.isalpha())) else
            "symbol" if category[0] == "S" else None
        )
        if next_kind != kind or next_kind is None:
            if run:
                runs.append((kind, run))
            run = ""
        if next_kind is not None:
            run += ch
        kind = next_kind
    if run:
        runs.append((kind, run))
    terms = []
    seen = set()
    for kind, run in runs:
        pieces = [run] if kind != "cjk" or len(run) <= 3 else (
            run[pos:pos + 3] for pos in range(len(run) - 2)
        )
        for term in pieces:
            if term not in seen:
                seen.add(term)
                terms.append(term)
    if not terms and text.strip():
        terms = [text.strip()]  # Punctuation-only input is a literal, not MATCH syntax.
    if len(terms) > MAX_TERMS:
        raise ValueError(f"检索词元超过 {MAX_TERMS} 个；请拆分问题，输入未被静默截断。")
    return terms


def _like(term):
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _predicate(terms, jurisdiction, fields=SEARCH_FIELDS, jurisdiction_field="i.jurisdiction"):
    clauses = []
    args = []
    for term in terms:
        clauses.append("(" + " OR ".join(f"{field} LIKE ? ESCAPE '\\'" for field in fields) + ")")
        args.extend([_like(term)] * len(fields))
    where = "(" + " OR ".join(clauses) + ")"
    if jurisdiction:
        if jurisdiction_field == "i.jurisdiction":
            # Reject other jurisdictions by cheap instrument IDs before body
            # LIKEs, even when the pilot has no provision.instrument_id index.
            where = ("p.instrument_id IN (SELECT id FROM main.instrument WHERE jurisdiction = ?) "
                     "AND i.jurisdiction = ? AND " + where)
            args = [jurisdiction, jurisdiction, *args]
        else:
            where = f"{jurisdiction_field} = ? AND " + where
            args = [jurisdiction, *args]
    return where, args


def _page(conn, terms, jurisdiction, limit, offset):
    where, args = _predicate(terms, jurisdiction)
    total = _execute(conn, f"SELECT count(*) FROM {SOURCE_FROM} WHERE {where}", args).fetchone()[0]
    cursor = _execute(
        conn,
        f"SELECT {PROJECTION} FROM {SOURCE_FROM} WHERE {where} ORDER BY {ORDER} LIMIT ? OFFSET ?",
        [*args, limit, offset],
    )
    return {"rows": [dict(zip(FIELDS, row)) for row in cursor.fetchall()], "total": total}


def search_candidates(source_conn, keywords, *, jurisdictions, match='any', limit=12, offset=0):
    """Read a jurisdiction-bounded page of literal research leads, not digests.

    Keywords are 1..16 intact, nonblank phrases of at most 200 characters;
    keywords/jurisdictions must be nonempty lists or tuples. No normalization,
    translation, segmentation, fingerprinting or sidecar access is performed.
    LIKE retains the source's case semantics. Limits are 1..50 and offsets
    0..10,000; out-of-budget requests raise ValueError rather than truncating.
    Score is a field-presence bitmask: provision title=4, instrument title=2,
    body=1 (number-label-only hits=0), not a legal relevance assessment.
    Only page keys and scores, including one lookahead key, are materialized;
    complete source bodies are joined for the current page alone.
    """
    if (not isinstance(keywords, (list, tuple))
            or not 1 <= len(keywords) <= MAX_CANDIDATE_KEYWORDS):
        raise ValueError(f"keywords 必须是 1..{MAX_CANDIDATE_KEYWORDS} 个非空字符串的列表。")
    for keyword in keywords:
        if (not isinstance(keyword, str) or not keyword.strip() or "\x00" in keyword
                or len(keyword) > MAX_CANDIDATE_KEYWORD_LENGTH):
            raise ValueError(f"每个 keyword 必须是非空、无 NUL、最多 {MAX_CANDIDATE_KEYWORD_LENGTH} 字符的完整短语。")
    if not isinstance(jurisdictions, (list, tuple)) or not jurisdictions:
        raise ValueError("jurisdictions 必须是非空法域代码列表；不会默认扩大到全库。")
    for jurisdiction in jurisdictions:
        if not isinstance(jurisdiction, str) or not jurisdiction.strip() or "\x00" in jurisdiction:
            raise ValueError("每个 jurisdiction 必须是非空、无 NUL 的字符串代码。")
    if not isinstance(match, str) or match not in ('any', 'all'):
        raise ValueError("match 必须是 'any' 或 'all'。")
    if type(limit) is not int or not 1 <= limit <= MAX_CANDIDATE_LIMIT:
        raise ValueError(f"limit 必须是 1..{MAX_CANDIDATE_LIMIT} 的整数；不会静默截断。")
    if type(offset) is not int or not 0 <= offset <= MAX_CANDIDATE_OFFSET:
        raise ValueError(f"offset 必须是 0..{MAX_CANDIDATE_OFFSET} 的整数；请拆分检索范围。")

    patterns = [_like(keyword) for keyword in keywords]
    clauses = []
    predicate_args = []
    for pattern in patterns:
        clauses.append("(" + " OR ".join(f"{field} LIKE ? ESCAPE '\\'" for field in SEARCH_FIELDS) + ")")
        predicate_args.extend([pattern] * len(SEARCH_FIELDS))
    predicate = (" OR " if match == 'any' else " AND ").join(clauses)
    slots = ",".join("?" for _ in jurisdictions)
    # Keep both checks: cheap instrument IDs exclude foreign bodies before
    # LIKE even on sources without an instrument_id index; the join rechecks
    # the authoritative instrument jurisdiction using its source collation.
    scope = (f"p.instrument_id IN (SELECT id FROM main.instrument WHERE jurisdiction IN ({slots})) "
             f"AND i.jurisdiction IN ({slots})")
    score_parts = []
    score_args = []
    for field, weight in (("p.title", 4), ("i.title", 2), ("p.body", 1)):
        matches = " OR ".join(f"{field} LIKE ? ESCAPE '\\'" for _ in patterns)
        score_parts.append(f"CASE WHEN ({matches}) THEN {weight} ELSE 0 END")
        score_args.extend(patterns)
    score = " + ".join(score_parts)
    sql = f"""WITH candidate_keys AS (
        SELECT p.id, p.instrument_id, p.number, i.jurisdiction, ({score}) AS score
        FROM {SOURCE_FROM}
        WHERE {scope} AND ({predicate})
        ORDER BY score DESC, {ORDER} LIMIT ? OFFSET ?
    )
    SELECT {PROJECTION}, page.score,
        EXISTS(SELECT 1 FROM candidate_keys LIMIT 1 OFFSET ?) AS has_more
    FROM (
        SELECT * FROM candidate_keys
        ORDER BY score DESC, jurisdiction, instrument_id, number, id LIMIT ?
    ) page
    JOIN main.provision p ON p.id = page.id
    JOIN main.instrument i ON i.id = p.instrument_id
    ORDER BY page.score DESC, {ORDER}"""
    args = [*score_args, *jurisdictions, *jurisdictions, *predicate_args,
            limit + 1, offset, limit, limit]
    with _snapshot(source_conn):
        records = _execute(source_conn, sql, args).fetchall()
    rows = [dict(zip((*FIELDS, "score"), record[:-1])) for record in records]
    has_more = bool(records and records[0][-1])
    next_offset = offset + len(rows) if has_more else None
    warnings = [LEXICAL_WARNING, RAW_WARNING,
                "按完整字面短语及字段命中排序；未分词或翻译，score 不是法律相关性认证。"]
    if next_offset is not None and next_offset > MAX_CANDIDATE_OFFSET:
        warnings.append(f"仍有候选，但下一页 offset 超过 {MAX_CANDIDATE_OFFSET}；请拆分检索范围，越界请求将被拒绝。")
    return {"rows": rows, "has_more": has_more, "next_offset": next_offset,
            "mode": "bounded_scan", "warnings": warnings}


def _records(conn):
    return _execute(conn, f"SELECT {PROJECTION} FROM {SOURCE_FROM} ORDER BY p.id")


def _fingerprint(cursor):
    digest = hashlib.sha256()
    count = 0
    while True:
        rows = cursor.fetchmany(256)
        if not rows:
            break
        for row in rows:
            payload = json.dumps(list(row), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            digest.update(len(payload).to_bytes(8, "big"))
            digest.update(payload)
            count += 1
    return digest.hexdigest(), count


def _source_fingerprint(conn):
    payload, count = _fingerprint(_records(conn))
    # Also include instrument fields that are not returned (e.g. official
    # in_force_source), unreferenced instruments and source schema changes.
    instruments, _ = _fingerprint(_execute(conn, "SELECT * FROM main.instrument ORDER BY id"))
    schema, _ = _fingerprint(_execute(conn, """SELECT name, sql FROM main.sqlite_schema
        WHERE type = 'table' AND name IN ('provision', 'instrument') ORDER BY name"""))
    digest = hashlib.sha256(json.dumps([payload, count, instruments, schema]).encode("utf-8")).hexdigest()
    return digest, payload, count


def _source_identity(conn):
    for _, name, filename in _execute(conn, "PRAGMA database_list"):
        if name == "main":
            return str(Path(filename).resolve()) if filename else f"memory:{id(conn)}"
    raise ValueError("source_conn 必须有 main 数据库。")


def _protect_source(conn, target):
    paths = [DEFAULT_SOURCE]
    paths.extend(Path(row[2]) for row in _execute(conn, "PRAGMA database_list") if row[2])
    for source in paths:
        if target == source.resolve() or (
            target.exists() and source.exists() and target.samefile(source)
        ):
            raise ValueError("旁路索引不能覆盖正式 pilot 或 source_conn 的任何源数据库。")


def build_index(source_conn, index_path=None):
    """Build a new sidecar exclusively; rebuilding requires a new index_path."""
    capability = probe_fts5()
    if not capability["trigram"]:
        raise RuntimeError("FTS5 trigram 不可用，未创建索引：" + "; ".join(capability["warnings"]))
    requested = Path(index_path if index_path is not None else DEFAULT_INDEX)
    target = requested.parent.resolve() / requested.name
    _protect_source(source_conn, target)
    if not target.parent.is_dir():
        raise ValueError("索引父目录不存在；请明确选择已有目录。")
    if os.path.lexists(target):
        raise ValueError("索引目标已存在；请显式选择新的 index_path 重建，现有文件保持不动。")
    fd, filename = tempfile.mkstemp(prefix=".search-", suffix=".sqlite", dir=target.parent)
    os.close(fd)
    temporary = Path(filename)
    index = None
    try:
        index = sqlite3.connect(temporary)
        index.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        index.execute("""CREATE VIRTUAL TABLE provision_fts USING fts5(
            id UNINDEXED, instrument_id UNINDEXED, number UNINDEXED,
            number_label, title, body, body_sha256 UNINDEXED, path UNINDEXED,
            jurisdiction UNINDEXED, instrument, in_force_label UNINDEXED,
            limitation UNINDEXED, tokenize='trigram', detail=full
        )""")
        with _snapshot(source_conn):
            source_fingerprint, payload_fingerprint, count = _source_fingerprint(source_conn)
            cursor = _records(source_conn)
            while True:
                rows = cursor.fetchmany(256)
                if not rows:
                    break
                index.executemany(
                    "INSERT INTO provision_fts VALUES (" + ",".join("?" for _ in FIELDS) + ")", rows,
                )
            index_fingerprint, index_count = _fingerprint(
                index.execute("SELECT " + ",".join(FIELDS) + " FROM provision_fts ORDER BY id")
            )
            if (index_fingerprint, index_count) != (payload_fingerprint, count):
                raise RuntimeError("索引与源记录不一致，未发布索引。")
            metadata = {
                "kind": "law_graph_search", "format_version": FORMAT_VERSION,
                "tokenizer": "trigram", "source_identity": _source_identity(source_conn),
                "source_fingerprint": source_fingerprint, "row_count": str(count),
            }
            index.executemany("INSERT INTO metadata VALUES (?, ?)", metadata.items())
        index.commit()
        index.close()
        index = None
        try:
            os.link(temporary, target)
        except FileExistsError as exc:
            raise ValueError("索引目标已存在；请显式选择新的 index_path 重建，现有文件保持不动。") from exc
        return {"index_path": str(target), "rows": count, "fingerprint": source_fingerprint}
    finally:
        if index is not None:
            index.close()
        temporary.unlink(missing_ok=True)


def _indexed_page(conn, index, terms, jurisdiction, limit, offset, warnings):
    metadata = dict(_execute(index, "SELECT key, value FROM metadata"))
    if (metadata.get("kind") != "law_graph_search"
            or metadata.get("format_version") != FORMAT_VERSION
            or metadata.get("tokenizer") != "trigram"):
        warnings.append("索引格式或分词器不兼容；回退扫描。")
        return None
    if metadata.get("source_identity") != _source_identity(conn):
        warnings.append("索引来源与 source_conn 不一致；回退扫描。")
        return None
    fingerprint, payload_fingerprint, count = _source_fingerprint(conn)
    if (metadata.get("source_fingerprint") != fingerprint
            or metadata.get("row_count") != str(count)):
        warnings.append("源内容或版本元数据已更改，索引陈旧；回退扫描，请显式选择新的 index_path build 重建。")
        return None
    # Validate payload too: missing/duplicate/foreign page IDs and altered raw
    # text cannot masquerade as this source just by retaining its metadata.
    index_fingerprint, index_count = _fingerprint(_execute(
        index, f"SELECT {','.join(FIELDS)} FROM provision_fts ORDER BY id",
    ))
    if (index_fingerprint, index_count) != (payload_fingerprint, count):
        warnings.append("索引记录与源版本不一致；回退扫描，请显式选择新的 index_path build 重建。")
        return None
    expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
    # Keep the sidecar on its own explicitly read-only connection: ATTACH URI
    # handling depends on the caller's sqlite3 open flags, and must not confer
    # accidental write permissions or leak attachments into caller transactions.
    index_where, index_args = _predicate(
        terms, jurisdiction, ("f.number_label", "f.title", "f.body", "f.instrument"), "f.jurisdiction",
    )
    index_where = "provision_fts MATCH ? AND " + index_where
    index_args = [expression, *index_args]
    indexed_total = _execute(
        index, f"SELECT count(*) FROM provision_fts f WHERE {index_where}", index_args,
    ).fetchone()[0]
    where, args = _predicate(terms, jurisdiction)
    total = _execute(conn, f"SELECT count(*) FROM {SOURCE_FROM} WHERE {where}", args).fetchone()[0]
    if indexed_total != total:
        # Catches posting corruption and customized source LIKE semantics too.
        warnings.append("索引命中数量与源 query 不一致；回退扫描。")
        return None
    picked = [row[0] for row in _execute(
        index,
        f"SELECT f.id FROM provision_fts f WHERE {index_where} "
        "ORDER BY f.jurisdiction, f.instrument_id, f.number, f.id LIMIT ? OFFSET ?",
        [*index_args, limit, offset],
    )]
    # Verify the complete source page, including its actual collation and offset.
    cursor = _execute(
        conn, f"SELECT {PROJECTION} FROM {SOURCE_FROM} WHERE {where} "
        f"ORDER BY {ORDER} LIMIT ? OFFSET ?", [*args, limit, offset],
    )
    rows = [dict(zip(FIELDS, row)) for row in cursor.fetchall()]
    if [row["id"] for row in rows] != picked:
        warnings.append("索引页与源 query 的条文、顺序或范围不一致；回退扫描。")
        return None
    return {"rows": rows, "total": total}


def search_provisions(source_conn, text, *, jurisdiction='', accepted_only=False,
                      limit=24, offset=0, index_path=None, use_index=True):
    """Return {rows, total, mode: 'fts'|'scan', warnings}; no implicit writes.

    accepted_only never broadens hits via draft digests. This raw-only API reads
    no derived tables even in preview mode; raw matches remain available but are
    explicitly NOT described as accepted interpretations. A viewer must obtain
    accepted explanations separately through its publication-policy layer.
    """
    if not isinstance(text, str) or not isinstance(jurisdiction, str):
        raise ValueError("text 和 jurisdiction 必须是字符串。")
    if "\x00" in text or "\x00" in jurisdiction:
        raise ValueError("检索输入不能包含 NUL。")
    if not isinstance(accepted_only, bool):
        raise ValueError("accepted_only 必须是布尔值。")
    if not isinstance(use_index, bool):
        raise ValueError("use_index 必须是布尔值。")
    for name, value in (("limit", limit), ("offset", offset)):
        if type(value) is not int or not 0 <= value <= 2**63 - 1:
            raise ValueError(f"{name} 必须是非负 SQLite 整数。")
    warnings = [LEXICAL_WARNING, RAW_WARNING]
    if accepted_only:
        warnings.append("accepted_only：原文不等于审定解释；草稿 digest 不参与命中或筛选。")
    terms = _terms(text)
    if not terms:
        return {"rows": [], "total": 0, "mode": "scan", "warnings": warnings + ["检索输入为空。"]}
    if len(terms) > 1:
        warnings.append("按词元 OR 宽召回，未解析否定、多问题意图或跨语言同义词。")
    if not use_index:
        with _snapshot(source_conn):
            return {**_page(source_conn, terms, jurisdiction, limit, offset), "mode": "scan", "warnings": warnings}
    target = Path(index_path if index_path is not None else DEFAULT_INDEX).resolve()
    index = None
    if any(len(term) < 3 for term in terms):
        warnings.append("包含不足三字符的短词；为避免漏检，整次查询回退扫描。")
        use_index = False
    elif not target.is_file():
        warnings.append("旁路索引不存在；只读扫描，不自动创建索引。")
        use_index = False
    if use_index:
        capability = probe_fts5()
        if not capability["trigram"]:
            warnings.extend(capability["warnings"] or ["FTS5 trigram 不可用；回退扫描。"])
            use_index = False
    if use_index:
        try:
            index = sqlite3.connect(_uri(target), uri=True, timeout=1)
            index.execute("PRAGMA query_only = ON")
        except sqlite3.Error as exc:
            warnings.append(f"无法只读打开索引；回退扫描：{exc}")
            if index is not None:
                index.close()
                index = None
    try:
        with _snapshot(source_conn):
            if index is not None:
                try:
                    with _snapshot(index):
                        result = _indexed_page(source_conn, index, terms, jurisdiction, limit, offset, warnings)
                    if result is not None:
                        return {**result, "mode": "fts", "warnings": warnings}
                except (sqlite3.Error, ValueError, TypeError) as exc:
                    warnings.append(f"索引不可用；回退扫描：{exc}")
            result = _page(source_conn, terms, jurisdiction, limit, offset)
            return {**result, "mode": "scan", "warnings": warnings}
    finally:
        if index is not None:
            index.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("probe", help="仅在内存探测 FTS5/trigram")
    for name in ("build", "search"):
        command = commands.add_parser(name)
        command.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
        command.add_argument("--index-path", type=Path, default=DEFAULT_INDEX,
                             help="旁路索引路径；build 仅创建新文件，重建须选择不存在的新路径")
        if name == "search":
            command.add_argument("text")
            command.add_argument("--jurisdiction", default="")
            command.add_argument("--accepted-only", action="store_true")
            command.add_argument("--limit", type=int, default=24)
            command.add_argument("--offset", type=int, default=0)
    args = parser.parse_args(argv)
    conn = None
    try:
        if args.command == "probe":
            result = probe_fts5()
        else:
            conn = sqlite3.connect(_uri(args.source), uri=True, timeout=10)
            conn.execute("PRAGMA query_only = ON")
            if args.command == "build":
                result = build_index(conn, args.index_path)
            else:
                result = search_provisions(
                    conn, args.text, jurisdiction=args.jurisdiction,
                    accepted_only=args.accepted_only, limit=args.limit,
                    offset=args.offset, index_path=args.index_path,
                )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
