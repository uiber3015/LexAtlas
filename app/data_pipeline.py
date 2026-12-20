"""只读原文库与离线抽取器之间的交接工具（仅 Python 标准库）。

API: audit_source, release_manifest, export_records, export_batch, import_jsonl,
inspect_staging, repair_offsets。新清单只登记研究材料，不发布或生成发行包。
运行 ``python app/data_pipeline.py schema`` 获取完整契约和可修改的示例。
所有坐标是未归一化 Python str 的 Unicode code point，区间 [start, end)。
字段的 evidence 是单元 evidence 数组的零基索引；它只登记支持关系，
不会用字符串匹配断言译文、规则含义、适用范围或法律版本已经审核。
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from typing import Any, Iterator, TextIO

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "data" / "pilot.sqlite"
DEFAULT_STAGING = ROOT / "data" / "annotations.sqlite"
SCHEMA_VERSION = 1
DEFAULT_LIMIT = 5
MAX_BATCH = 100
MAX_IMPORT_RECORDS = 50
MAX_SELECTION_IDS = 100000  # Complete task IDs, not the per-batch record budget.
MAX_TOTAL_UNITS = 500
MAX_UNITS = 50
MAX_EVIDENCE = 64
MAX_ITEMS = 32
MAX_FIELD_CHARS = 4096
MAX_QUOTE_CHARS = 20000
MAX_BODY_CHARS = 200000
MAX_LINE_BYTES = 1024 * 1024
MAX_INPUT_BYTES = 10 * 1024 * 1024
KINDS = ("rule", "definition", "procedure", "exception", "deadline")
MODALITIES = ("obligation", "prohibition", "permission", "definition", "procedure", "declarative")
REVIEW_DIMENSIONS = ("text_integrity", "semantic", "applicability", "version", "translation")
TASK_QUESTIONS = ("q5", "q15", "q17", "q21")
NOTICE = "机械校验只证明原文 hash 与指定连续 span；语义、适用性、翻译及法律版本均待人工复核。"


class PipelineError(ValueError):
    """可向 CLI 或集成调用者报告的契约/数据错误。"""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(text: str) -> str:
    try:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    except UnicodeEncodeError as exc:
        raise PipelineError("文本包含无效 Unicode surrogate") from exc


def _content_id(prefix: str, value: Any) -> str:
    return prefix + _hash(_json(value))


def _limit(value: int, maximum: int = MAX_BATCH) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise PipelineError(f"limit 必须是 1..{maximum} 的整数")
    return value


def _ident(value: Any, label: str = "id") -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200 or "\x00" in value:
        raise PipelineError(f"{label} 必须是非空字符串（最多 200 字符，无 NUL）")
    _hash(value)
    return value


def _quoted(name: str) -> str:
    # SQL identifiers only come from sqlite_master / fixed internal names.
    return '"' + name.replace('"', '""') + '"'


def _tables(conn: sqlite3.Connection) -> dict[str, set[str]]:
    return {row[0]: {col[1] for col in conn.execute(f"PRAGMA table_info({_quoted(row[0])})")}
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


@contextmanager
def _readonly(path: Path | str) -> Iterator[sqlite3.Connection]:
    path = Path(path).resolve()
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")  # One consistent source snapshot for the whole operation.
        yield conn
    finally:
        conn.close()


def _file_sha256(path: Path | str) -> str:
    """Hash file bytes in bounded chunks, never loading a database into memory."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_state(path: Path) -> tuple:
    states = []
    # SHM is a reader coordination file, not source content; WAL contains content.
    for file in (path, Path(str(path) + "-wal")):
        try:
            stat = file.stat()
            states.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        except FileNotFoundError:
            states.append(None)
    return tuple(states)


def _assert_file_state(path: Path, before: tuple) -> None:
    if _file_state(path) != before:
        raise PipelineError(f"source_changed: 操作期间数据库/WAL/发行包文件发生变化: {path}")


@contextmanager
def _observed_readonly(path: Path | str) -> Iterator[sqlite3.Connection]:
    path = Path(path).resolve()
    before = _file_state(path)
    with _readonly(path) as conn:
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()  # Pin the read snapshot now.
        yield conn
        _assert_file_state(path, before)


def _sql_json(value: Any) -> Any:
    return {"sqlite_blob_hex": value.hex()} if isinstance(value, bytes) else value


def _table_info(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(f"PRAGMA table_xinfo({_quoted(table)})")]


def _row_fingerprints(conn: sqlite3.Connection, table: str) -> Iterator[str]:
    info = _table_info(conn, table)
    columns = [row["name"] for row in info if row["hidden"] != 1]
    primary = [row["name"] for row in sorted(info, key=lambda r: r["pk"]) if row["pk"]]
    # Primary keys avoid sorting large body columns; keyless tables use all fields.
    order = primary or columns
    projection = ",".join(_quoted(name) for name in columns)
    sorting = ",".join(_quoted(name) + " COLLATE BINARY" for name in order)
    for row in conn.execute(f"SELECT {projection} FROM {_quoted(table)} ORDER BY {sorting}"):
        yield _hash(_json([_sql_json(value) for value in row]))


def _schema_details(conn: sqlite3.Connection) -> dict[str, Any]:
    objects = [dict(row) for row in conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
    pragmas = {name: conn.execute(f"PRAGMA {name}").fetchone()[0]
               for name in ("user_version", "application_id")}
    return {"objects": objects, **pragmas}


def _database_manifest(conn: sqlite3.Connection, path: Path | str) -> dict[str, Any]:
    path = Path(path).resolve()
    tables = {}
    for table in sorted(_tables(conn)):
        digest = hashlib.sha256()
        count = 0
        for row_hash in _row_fingerprints(conn, table):
            digest.update(bytes.fromhex(row_hash))
            count += 1
        tables[table] = {"count": count, "content_fingerprint": digest.hexdigest(),
                         "columns": _table_info(conn, table)}
    schema = _schema_details(conn)
    schema_fingerprint = _hash(_json(schema))
    content = {name: {"count": item["count"], "content_fingerprint": item["content_fingerprint"]}
               for name, item in tables.items()}
    wal = Path(str(path) + "-wal")
    return {"sha256": _file_sha256(path),
            "wal_sha256": _file_sha256(wal) if wal.exists() else None,
            "sha256_scope": "数据库文件字节；若有 WAL，逻辑内容以一致 SQLite 读快照指纹为准",
            "schema_fingerprint": schema_fingerprint, "schema": schema, "tables": tables,
            "counts": {name: item["count"] for name, item in tables.items()},
            "content_fingerprint": _hash(_json({"schema": schema_fingerprint, "tables": content}))}


def _release_partition(database: dict[str, Any], names: list[str], prefix: str) -> str:
    return _content_id(prefix, {name: database["tables"][name] for name in sorted(names)
                                if name in database["tables"]})


def _compare_databases(runtime: dict[str, Any], packaged: dict[str, Any],
                       runtime_conn: sqlite3.Connection, package_conn: sqlite3.Connection) -> dict[str, Any]:
    differences = {}
    for name in sorted(runtime["tables"].keys() | packaged["tables"].keys()):
        left, right = runtime["tables"].get(name), packaged["tables"].get(name)
        same_columns = left is not None and right is not None and left["columns"] == right["columns"]
        same_content = same_columns and left["content_fingerprint"] == right["content_fingerprint"]
        stat = {"runtime_count": left["count"] if left else 0,
                "package_count": right["count"] if right else 0,
                "runtime_content_fingerprint": left["content_fingerprint"] if left else None,
                "package_content_fingerprint": right["content_fingerprint"] if right else None,
                "schema_match": same_columns, "content_match": same_content}
        stat["count_delta"] = stat["runtime_count"] - stat["package_count"]
        if not same_content:
            # Only row digests are retained, never full bodies. Counts are multiset
            # differences (a modified row contributes one on each side).
            a = Counter(_row_fingerprints(runtime_conn, name)) if left else Counter()
            b = Counter(_row_fingerprints(package_conn, name)) if right else Counter()
            stat.update({"runtime_only_rows": sum((a - b).values()),
                         "package_only_rows": sum((b - a).values())})
        else:
            stat.update({"runtime_only_rows": 0, "package_only_rows": 0})
        differences[name] = stat
    return {"runtime_match": runtime["content_fingerprint"] == packaged["content_fingerprint"],
            "byte_match": runtime["sha256"] == packaged["sha256"] and runtime["wal_sha256"] is None,
            "schema_match": runtime["schema_fingerprint"] == packaged["schema_fingerprint"],
            "different_table_count": sum(not s["content_match"] for s in differences.values()),
            "tables": differences}


def _material_boundary(conn: sqlite3.Connection, cases_conn: sqlite3.Connection | None) -> dict[str, Any]:
    tables = _tables(conn)
    jurisdictions = [row[0] for row in conn.execute(
        "SELECT DISTINCT jurisdiction FROM instrument WHERE jurisdiction IS NOT NULL ORDER BY jurisdiction")
        ] if "jurisdiction" in tables.get("instrument", set()) else []
    reviewed = {}
    for table in ("finding", "digest", "comparison", "aspect", "country_note"):
        if "status" in tables.get(table, set()):
            reviewed[table] = conn.execute(f"SELECT COUNT(*) FROM {_quoted(table)} WHERE status='accepted'").fetchone()[0]
    return {"jurisdictions": jurisdictions, "stored_accepted_counts": reviewed,
            "legal_version_validity": "not_checked", "semantic_review": "not_checked",
            "cases": "not_supplied" if cases_conn is None else "research_materials_completeness_not_checked",
            "stored_status_is_not_legal_review": True, "publishable": False, "notice": NOTICE}


def release_manifest(source: Path | str = DEFAULT_SOURCE, *, cases: Path | str | None = None,
                     source_package: Path | str | None = None,
                     cases_package: Path | str | None = None) -> dict[str, Any]:
    """只读清单；可在自建临时目录检查已有 .xz，绝不覆盖运行库或写新发行包。"""
    if cases_package is not None and cases is None:
        raise PipelineError("cases_package 需要显式 cases 运行库")
    with ExitStack() as stack:
        src = stack.enter_context(_observed_readonly(source))
        _require_source(src)
        case_conn = stack.enter_context(_observed_readonly(cases)) if cases is not None else None
        runtime = {"source": _database_manifest(src, source)}
        if case_conn is not None:
            runtime["cases"] = _database_manifest(case_conn, cases)
        packages = {}
        for label, archive, conn in (("source", source_package, src), ("cases", cases_package, case_conn)):
            if archive is None:
                continue
            archive = Path(archive).resolve()
            if archive.suffix.lower() != ".xz":
                raise PipelineError("只能检查已有 .xz 发行包")
            before = _file_state(archive)
            compressed_hash = _file_sha256(archive)
            stack.callback(_assert_file_state, archive, before)
            temporary = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="law-manifest-")))
            unpacked = temporary / "package.sqlite"
            try:
                with lzma.open(archive, "rb") as incoming, unpacked.open("xb") as outgoing:
                    for chunk in iter(lambda: incoming.read(1024 * 1024), b""):
                        outgoing.write(chunk)
            except (lzma.LZMAError, EOFError) as exc:
                raise PipelineError(f"无效 .xz 发行包: {archive}") from exc
            if _file_state(archive) != before:
                raise PipelineError(f"source_changed: 检查期间发行包变化: {archive}")
            packed_conn = stack.enter_context(_observed_readonly(unpacked))
            packed = _database_manifest(packed_conn, unpacked)
            packages[label] = {"compressed_sha256": compressed_hash, "decompressed": packed,
                               **_compare_databases(runtime[label], packed, conn, packed_conn)}
        database = runtime["source"]
        source_names = [name for name in ("instrument", "provision") if name in database["tables"]]
        annotation_names = [name for name in database["tables"] if name not in (*source_names, "question")]
        result = {"manifest_version": 1, "schema_version": SCHEMA_VERSION,
                  "generated_at": datetime.now(timezone.utc).isoformat(),
                  "generator": "data_pipeline/release-manifest-1", "read_only": True,
                  "published": False, "new_package_written": False,
                  "source_release_id": _release_partition(database, source_names, "source-release-"),
                  "annotation_release_id": _release_partition(database, annotation_names, "annotation-release-"),
                  "question_catalog_version": _release_partition(database, ["question"], "questions-"),
                  "runtime": runtime, "packages": packages,
                  "runtime_match": all(p["runtime_match"] for p in packages.values()) if packages else None,
                  "material_boundary": _material_boundary(src, case_conn)}
    return result


def _require_source(conn: sqlite3.Connection) -> dict[str, set[str]]:
    tables = _tables(conn)
    for name, fields in (("provision", {"id", "instrument_id", "body", "body_sha256"}),
                         ("instrument", {"id"})):
        if not fields <= tables.get(name, set()):
            raise PipelineError(f"源库缺少 {name} 表或必要字段 {sorted(fields)}")
    return tables


def _source_record(conn: sqlite3.Connection, source: Path | str, provision_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM provision WHERE id=?", (provision_id,)).fetchone()
    if row is None:
        raise PipelineError(f"原文不存在: {provision_id}")
    provision = dict(row)
    body = provision.pop("body")
    if not isinstance(body, str) or not body or len(body) > MAX_BODY_CHARS:
        raise PipelineError(f"{provision_id}: body 必须非空且不超过 {MAX_BODY_CHARS} 字符；请另行划分原文范围")
    actual = _hash(body)
    if provision["body_sha256"] != actual:
        raise PipelineError(f"{provision_id}: 源库 body_sha256 与实际正文不一致")
    row = conn.execute("SELECT * FROM instrument WHERE id=?", (provision["instrument_id"],)).fetchone()
    if row is None:
        raise PipelineError(f"{provision_id}: 孤立 instrument 引用")
    instrument = dict(row)
    source_identity = Path(source).resolve().as_uri()
    snapshot = {"source_identity": source_identity, "instrument": instrument, "provision": provision}
    snapshot_id = _content_id("snapshot-", snapshot)
    return {
        "schema_version": SCHEMA_VERSION,
        "provision_id": provision_id,
        "body": body,
        "body_sha256": actual,
        "source_snapshot_id": snapshot_id,
        "source_metadata": snapshot,
        "version": {
            "snapshot_id": snapshot_id,
            "legal_version_id": instrument.get("version_id"),
            "published_date": instrument.get("published_date"),
            "effective_date": instrument.get("effective_date"),
            "source_observed_at": instrument.get("source_observed_at"),
            "version_review": "pending",
            "basis": "原文及元数据内容快照，不表示法律有效版本已确认",
        },
    }


def _span_valid(body: Any, quote: Any, start: Any, end: Any) -> bool:
    return (isinstance(body, str) and isinstance(quote, str) and bool(quote)
            and type(start) is int and type(end) is int
            and 0 <= start < end <= len(body) and body[start:end] == quote)


def _quote_rows(conn: sqlite3.Connection, tables: dict[str, set[str]], table: str):
    if not {"provision_id", "quote", "quote_start", "quote_end"} <= tables.get(table, set()):
        return
    identifier = "t.id" if "id" in tables[table] else "t.provision_id"
    yield from conn.execute(
        f"SELECT {identifier} AS record_id,t.provision_id,t.quote,t.quote_start,t.quote_end,"
        f"p.body,p.body_sha256 FROM {_quoted(table)} t LEFT JOIN provision p ON p.id=t.provision_id")


def audit_source(source: Path | str = DEFAULT_SOURCE, *, sample_limit: int = 20,
                 strict: bool = False) -> dict[str, Any]:
    """扫描全库，返回统计及有限问题样本；不初始化 schema、不写源库。"""
    _limit(sample_limit)
    with _readonly(source) as conn:
        tables = _require_source(conn)
        counts = {name: conn.execute(f"SELECT COUNT(*) FROM {_quoted(name)}").fetchone()[0]
                  for name in tables}
        hashes: dict[str, Any] = {"checked": 0, "mismatch": 0, "missing_hash": 0, "invalid_body": 0, "samples": []}
        for row in conn.execute("SELECT id,body,body_sha256 FROM provision"):
            hashes["checked"] += 1
            try:
                actual = _hash(row["body"]) if isinstance(row["body"], str) else None
            except PipelineError:
                actual = None
            reason = None
            if actual is None or not row["body"]:
                hashes["invalid_body"] += 1
                reason = "invalid_body"
            if not row["body_sha256"]:
                hashes["missing_hash"] += 1
                reason = reason or "missing_hash"
            if actual != row["body_sha256"]:
                hashes["mismatch"] += 1
                reason = reason or "hash_mismatch"
            if reason and len(hashes["samples"]) < sample_limit:
                hashes["samples"].append({"provision_id": row["id"], "reason": reason})
        offsets = {}
        for table in ("finding", "digest"):
            stat: dict[str, Any] = {"checked": 0, "valid": 0, "invalid": 0, "orphan": 0,
                                    "empty_quote": 0, "found_elsewhere": 0, "samples": []}
            for row in _quote_rows(conn, tables, table):
                stat["checked"] += 1
                if _span_valid(row["body"], row["quote"], row["quote_start"], row["quote_end"]):
                    stat["valid"] += 1
                    continue
                stat["invalid"] += 1
                if row["body"] is None:
                    stat["orphan"] += 1
                if not isinstance(row["quote"], str) or not row["quote"]:
                    stat["empty_quote"] += 1
                elif isinstance(row["body"], str) and row["quote"] in row["body"]:
                    stat["found_elsewhere"] += 1
                if len(stat["samples"]) < sample_limit:
                    stat["samples"].append({"record_id": row["record_id"], "provision_id": row["provision_id"],
                                             "start": row["quote_start"], "end": row["quote_end"]})
            offsets[table] = stat
        orphans = {}
        relations = [("provision", "instrument_id", "instrument"), ("candidate", "provision_id", "provision"),
                     ("candidate", "question_id", "question"), ("finding", "provision_id", "provision"),
                     ("finding", "question_id", "question"), ("digest", "provision_id", "provision")]
        relations += [(name, "question_id", "question") for name in
                      ("gap", "comparison", "aspect", "country_note")]
        for table, field, target in relations:
            if field in tables.get(table, set()) and "id" in tables.get(target, set()):
                base = f"FROM {_quoted(table)} t LEFT JOIN {_quoted(target)} p ON t.{_quoted(field)}=p.id"
                orphans[f"{table}.{field}"] = {
                    "dangling": conn.execute(f"SELECT COUNT(*) {base} WHERE t.{_quoted(field)} IS NOT NULL AND trim(CAST(t.{_quoted(field)} AS TEXT))<>'' AND p.id IS NULL").fetchone()[0],
                    "null": conn.execute(f"SELECT COUNT(*) FROM {_quoted(table)} WHERE {_quoted(field)} IS NULL").fetchone()[0],
                }
        if {"src_id", "dst_id"} <= tables.get("edge", set()):
            node_query = " UNION ".join(f"SELECT id FROM {_quoted(t)}" for t in
                                      ("instrument", "provision", "question") if "id" in tables.get(t, set()))
            for field in ("src_id", "dst_id"):
                orphans[f"edge.{field}"] = {
                    "dangling": conn.execute(f"SELECT COUNT(*) FROM edge e WHERE e.{_quoted(field)} IS NOT NULL AND trim(CAST(e.{_quoted(field)} AS TEXT))<>'' AND NOT EXISTS (SELECT 1 FROM ({node_query}) n WHERE n.id=e.{_quoted(field)})").fetchone()[0],
                    "null": conn.execute(f"SELECT COUNT(*) FROM edge WHERE {_quoted(field)} IS NULL").fetchone()[0],
                }
        if "finding_ids" in tables.get("comparison", set()) and "id" in tables.get("finding", set()):
            finding_ids = {r[0] for r in conn.execute("SELECT id FROM finding")}
            bad_json = dangling = 0
            for row in conn.execute("SELECT finding_ids FROM comparison"):
                try:
                    ids = json.loads(row[0])
                    if not isinstance(ids, list) or any(type(i) is not int for i in ids):
                        raise ValueError("not an integer array")
                    dangling += sum(i not in finding_ids for i in ids)
                except (ValueError, TypeError):
                    bad_json += 1
            orphans["comparison.finding_ids"] = {"dangling": dangling, "invalid_json": bad_json}
        statuses = {}
        for table, columns in tables.items():
            if "status" in columns:
                statuses[table] = {str(row[0]) if row[0] is not None else "<null>": row[1]
                                   for row in conn.execute(f"SELECT status,COUNT(*) FROM {_quoted(table)} GROUP BY status")}
        fields = ("version_id", "published_date", "effective_date", "source_observed_at", "official_source_url", "language")
        missing = {}
        for field in fields:
            present = field in tables["instrument"]
            n = conn.execute(f"SELECT COUNT(*) FROM instrument WHERE {_quoted(field)} IS NULL OR trim(CAST({_quoted(field)} AS TEXT))='' ").fetchone()[0] if present else counts["instrument"]
            missing[field] = {"column_present": present, "missing": n}
        source_kinds = {"http_url": 0, "local_path": 0, "text_or_unknown": 0}
        if "in_force_source" in tables["instrument"]:
            for row in conn.execute("SELECT in_force_source FROM instrument"):
                value = row[0] or ""
                key = "http_url" if re.search(r"https?://", value) else (
                    "local_path" if re.search(r"(?:^/|[A-Za-z]:[\\/]|/home/)", value) else "text_or_unknown")
                source_kinds[key] += 1
        job_targets = None
        if "question_id" in tables.get("job", set()) and "id" in tables.get("question", set()):
            # Historical jobs reuse question_id for provisions and opaque work labels.
            job_targets = {
                "question": conn.execute("SELECT COUNT(*) FROM job j WHERE EXISTS (SELECT 1 FROM question q WHERE q.id=j.question_id)").fetchone()[0],
                "provision": conn.execute("SELECT COUNT(*) FROM job j WHERE EXISTS (SELECT 1 FROM provision p WHERE p.id=j.question_id)").fetchone()[0],
                "other_work_labels": conn.execute("SELECT COUNT(*) FROM job j WHERE NOT EXISTS (SELECT 1 FROM question q WHERE q.id=j.question_id) AND NOT EXISTS (SELECT 1 FROM provision p WHERE p.id=j.question_id)").fetchone()[0],
                "note": "job.question_id 是多类加工对象/作业标签，不按 question 外键报告孤立引用",
            }
        gap_overlap = None
        if {"question_id", "jurisdiction"} <= tables.get("gap", set()) and {"question_id", "jurisdiction"} <= tables.get("finding", set()):
            gap_overlap = conn.execute("SELECT COUNT(*) FROM gap g WHERE EXISTS (SELECT 1 FROM finding f WHERE f.question_id=g.question_id AND f.jurisdiction=g.jurisdiction)").fetchone()[0]
        mechanical_errors = {"hash_mismatch": hashes["mismatch"], "missing_hash": hashes["missing_hash"],
                             "invalid_body": hashes["invalid_body"],
                             "invalid_offsets": sum(item["invalid"] for item in offsets.values()),
                             "nonempty_dangling": sum(item["dangling"] for item in orphans.values()),
                             "invalid_reference_json": sum(item.get("invalid_json", 0) for item in orphans.values())}
        return {"source_identity": Path(source).resolve().as_uri(), "read_only": True, "counts": counts,
                "hashes": hashes, "offsets": offsets, "orphan_references": orphans, "statuses": statuses,
                "mechanical_ok": not any(mechanical_errors.values()), "mechanical_errors": mechanical_errors,
                "strict_requested": strict,
                "research_gaps": {"version_metadata_missing": any(item["missing"] for item in missing.values()),
                                  "cases": "not_checked_by_source_audit", "legal_version_validity": "not_checked"},
                "version_missing_fields": missing, "in_force_source_kinds": source_kinds,
                "gap_finding_overlap": gap_overlap, "job_targets": job_targets, "notice": NOTICE}


def _selection(conn: sqlite3.Connection, tables: dict[str, set[str]], ids: list[str] | None,
               instrument: str | None, limit: int | None) -> list[str]:
    if ids is not None:
        maximum = MAX_BATCH if limit is not None else MAX_SELECTION_IDS
        if not isinstance(ids, list) or not ids or len(ids) > maximum:
            raise PipelineError(f"ids 必须是 1..{maximum} 项的非空列表")
        ids = list(dict.fromkeys(_ident(i, "provision_id") for i in ids))
        if limit is not None and len(ids) > limit:
            raise PipelineError("ids 数量超过 limit；不会静默丢弃指定条文")
        for pid in ids:
            row = conn.execute("SELECT instrument_id FROM provision WHERE id=?", (pid,)).fetchone()
            if row is None or (instrument is not None and row[0] != instrument):
                raise PipelineError(f"指定条文不存在或不属于 instrument: {pid}")
        return ids
    if instrument is not None:
        query = "SELECT id FROM provision WHERE instrument_id=? ORDER BY id"
        args = [instrument]
        if limit is not None:
            query += " LIMIT ?"
            args.append(limit)
        return [r[0] for r in conn.execute(query, args)]
    # First pilot task: Vietnam q5/q15/q17/q21, never fall back to the whole corpus.
    queries = []
    args: list[Any] = []
    for table in ("candidate", "finding"):
        if {"question_id", "provision_id"} <= tables.get(table, set()):
            queries.append(f"SELECT p.id AS id FROM {_quoted(table)} t JOIN provision p ON p.id=t.provision_id "
                           "JOIN instrument i ON i.id=p.instrument_id WHERE i.jurisdiction='vn' "
                           "AND t.question_id IN (?,?,?,?)")
            args.extend(TASK_QUESTIONS)
    if not queries or "jurisdiction" not in tables["instrument"]:
        return []
    query = " UNION ".join(queries) + " ORDER BY id"
    if limit is not None:
        query += " LIMIT ?"
        args.append(limit)
    return [r[0] for r in conn.execute(query, args)]


def _export_limit(limit: int) -> int:
    if type(limit) is int and MAX_IMPORT_RECORDS < limit <= MAX_BATCH:
        raise PipelineError(f"export 单批安全上限 {MAX_IMPORT_RECORDS}；请用 export-batch 分批续跑，不会静默丢条")
    return _limit(limit, MAX_IMPORT_RECORDS)


def _export_selected(conn: sqlite3.Connection, tables: dict[str, set[str]], source: Path | str,
                     selected: list[str]) -> list[dict[str, Any]]:
    records = []
    for pid in selected:
        record = _source_record(conn, source, pid)
        evidence = []
        for table in ("finding", "digest"):
            columns = tables.get(table, set())
            if not {"provision_id", "quote", "quote_start", "quote_end"} <= columns:
                continue
            for row in conn.execute(f"SELECT * FROM {_quoted(table)} WHERE provision_id=?", (pid,)):
                if len(evidence) >= MAX_EVIDENCE:
                    raise PipelineError(f"{pid}: 现有 evidence 超过 {MAX_EVIDENCE}，请缩小批次或单独检查")
                evidence.append({"origin": table, "record_id": row["id"] if "id" in columns else pid,
                                 "question_id": row["question_id"] if "question_id" in columns else None,
                                 "status": row["status"] if "status" in columns else None,
                                 "quote": row["quote"], "start": row["quote_start"], "end": row["quote_end"],
                                 "span_valid": _span_valid(record["body"], row["quote"], row["quote_start"], row["quote_end"])})
        record.update({"candidate_status": "draft", "offset_unit": "Unicode code point [start,end)",
                       "evidence": evidence, "notice": NOTICE})
        if len(_json(record).encode("utf-8")) + 1 > MAX_LINE_BYTES:
            raise PipelineError(f"{pid}: 导出单行超过 {MAX_LINE_BYTES} bytes")
        records.append(record)
    if sum(len(_json(r).encode("utf-8")) + 1 for r in records) > MAX_INPUT_BYTES:
        raise PipelineError("导出批次超过总字节上限；请降低 limit 后从首批重新开始")
    return records


def _check_instrument(conn: sqlite3.Connection, instrument: str | None) -> None:
    if instrument is not None:
        _ident(instrument, "instrument")
        if conn.execute("SELECT 1 FROM instrument WHERE id=?", (instrument,)).fetchone() is None:
            raise PipelineError(f"instrument 不存在: {instrument}")


def export_records(source: Path | str = DEFAULT_SOURCE, *, ids: list[str] | None = None,
                   instrument: str | None = None, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    """原 schema1 JSONL；单批最多 50，默认仍仅越南试点，不改变快照 ID 算法。"""
    _export_limit(limit)
    with _readonly(source) as conn:
        tables = _require_source(conn)
        _check_instrument(conn, instrument)
        return _export_selected(conn, tables, source, _selection(conn, tables, ids, instrument, limit))


def _portable_metadata(record: dict[str, Any]) -> dict[str, Any]:
    metadata = record["source_metadata"]
    provision = {key: value for key, value in metadata["provision"].items() if key != "path"}
    instrument = {key: value for key, value in metadata["instrument"].items() if key != "directory"}
    value = instrument.get("in_force_source")
    if isinstance(value, str):
        stripped = value.strip()
        if (re.match(r"^(?:file://|[A-Za-z]:[\\/]|\\\\|/(?!/)|~[\\/]|\.{1,2}[\\/])", stripped, re.IGNORECASE)
                or re.fullmatch(r"(?:(?:[\w.-]+[\\/])+[^:，。；;]+|[\w.-]+)\.(?:md|pdf|txt|html?|docx?)",
                                stripped, re.IGNORECASE)):
            # Entire field is a local locator; spaces in filenames remain local.
            value = ""
        else:
            value = re.sub(r'''["'](?:file:///?|[A-Za-z]:[\\/]|\\\\|/|~[\\/]|\.{1,2}[\\/])[^"']*["']''', "", value)
        # Remove location tokens, preserving official URLs, prose and legal numbers
        # such as 83/2015/QH13. Both POSIX and Windows paths are handled on either OS.
        value = re.sub(r"(?<![\w:/])(?:file:///?|[A-Za-z]:[\\/]|\\\\|/|~[\\/]|\.{1,2}[\\/])[^\s，。；;]+",
                       "", value, flags=re.IGNORECASE)
        value = re.sub(r"(?<![\w:/])(?:[\w.-]+[\\/])+[\w.-]+\.(?:md|pdf|txt|html?|docx?)(?!\w)", "", value)
        instrument["in_force_source"] = value.strip()
    return {"provision_id": record["provision_id"], "body_sha256": record["body_sha256"],
            "instrument": instrument, "provision": provision}


def _batch_cursor(context: str, offset: int) -> str:
    # Opaque, deterministic checkpoint. Only valid boundaries for this exact task
    # are accepted; this is content integrity, not an authorization credential.
    return _content_id("cursor-", {"context": context, "offset": offset})


def export_batch(source: Path | str = DEFAULT_SOURCE, *, ids: list[str] | None = None,
                 instrument: str | None = None, limit: int = DEFAULT_LIMIT,
                 cursor: str | None = None) -> dict[str, Any]:
    """有限 schema1 records 加清单。selected_ids 是完整任务；batch_selected_ids 是本页。"""
    _export_limit(limit)
    with _observed_readonly(source) as conn:
        tables = _require_source(conn)
        _check_instrument(conn, instrument)
        selected = _selection(conn, tables, ids, instrument, None)
        if len(selected) > MAX_SELECTION_IDS:
            raise PipelineError(f"完整选择超过 {MAX_SELECTION_IDS} 条；请按 instrument 拆任务")
        database = _database_manifest(conn, source)
        portable = hashlib.sha256()
        for pid in selected:
            portable.update(bytes.fromhex(_hash(_json(_portable_metadata(_source_record(conn, source, pid))))))
        portable_snapshot_id = "portable-snapshot-" + portable.hexdigest()
        selection = {"ids": selected if ids is not None else None, "instrument": instrument,
                     "default_task": {"jurisdiction": "vn", "questions": list(TASK_QUESTIONS)}
                     if ids is None and instrument is None else None}
        input_fingerprint = _content_id("input-", {"source_identity": Path(source).resolve().as_uri(),
            "source_sha256": database["sha256"], "wal_sha256": database["wal_sha256"],
            "source_content_fingerprint": database["content_fingerprint"], "selection": selection,
            "selected_ids": selected, "portable_snapshot_id": portable_snapshot_id})
        context = _content_id("task-", {"input_fingerprint": input_fingerprint, "limit": limit,
                                       "batch_contract_version": 1})
        offset = 0
        if cursor is not None:
            if not isinstance(cursor, str) or not re.fullmatch(r"cursor-[0-9a-f]{64}", cursor):
                raise PipelineError("cursor 无效或被篡改")
            offsets = range(limit, len(selected), limit)
            offset = next((n for n in offsets if _batch_cursor(context, n) == cursor), -1)
            if offset < 0:
                raise PipelineError("cursor 无效：来源/内容/筛选/limit 已变更，或属于其他任务")
        page_ids = selected[offset:offset + limit]
        records = _export_selected(conn, tables, source, page_ids)
        end = offset + len(records)
        next_cursor = _batch_cursor(context, end) if end < len(selected) else None
        batch_id = _content_id("batch-", {"context": context, "offset": offset, "ids": page_ids,
                                          "records_fingerprint": _hash(_json(records))})
        result = {"batch_manifest_version": 1, "schema_version": SCHEMA_VERSION, "read_only": True,
                  "input_fingerprint": input_fingerprint, "portable_snapshot_id": portable_snapshot_id,
                  "batch_id": batch_id, "selection": selection, "selected_ids": selected,
                  "batch_selected_ids": page_ids, "cursor": cursor, "next_cursor": next_cursor,
                  "offset": offset, "limit": limit, "returned_count": len(records),
                  "remaining_count": len(selected) - end, "records": records,
                  "records_jsonl": "".join(_json(record) + "\n" for record in records),
                  "snapshot_validation": "schema1 source_snapshot_id 仍可选；缺省只验证正文 hash/span，不验证提交时元数据",
                  "portable_scope": "选定正文、正式条号、法域、标题和全部法律版本元数据；排除本机 URI 与路径字段",
                  "publishable": False, "notice": NOTICE}
        if len(_json(result).encode("utf-8")) > MAX_INPUT_BYTES:
            raise PipelineError("export-batch 封装超过总字节上限；请缩小选择或 limit，不会静默丢条")
    return result


def _keys(value: Any, required: set[str], label: str, optional: set[str] | None = None) -> dict:
    if not isinstance(value, dict):
        raise PipelineError(f"{label} 必须是 object")
    missing = required - value.keys()
    extra = value.keys() - required - (optional or set())
    if missing or extra:
        raise PipelineError(f"{label}: 缺少字段 {sorted(missing)}；未知字段 {sorted(extra)}")
    return value


def _array(value: Any, label: str, maximum: int, *, nonempty: bool = False) -> list:
    if not isinstance(value, list) or len(value) > maximum or (nonempty and not value):
        raise PipelineError(f"{label} 必须是 {'非空' if nonempty else ''}array（最多 {maximum} 项）")
    return value


def _text(value: Any, label: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise PipelineError(f"{label} 必须是非空字符串（最多 {maximum} 字符，无 NUL）")
    _hash(value)  # Reject lone surrogates even if loaded from escaped JSON.
    return value


def _field(value: Any, label: str, evidence_count: int, *, modality: bool = False) -> None:
    field = _keys(value, {"value", "evidence"}, label)
    _text(field["value"], label + ".value", MAX_FIELD_CHARS)
    if modality and field["value"] not in MODALITIES:
        raise PipelineError(f"{label}.value 必须是 {MODALITIES}")
    refs = _array(field["evidence"], label + ".evidence", MAX_EVIDENCE, nonempty=True)
    if any(type(i) is not int or not 0 <= i < evidence_count for i in refs) or len(refs) != len(set(refs)):
        raise PipelineError(f"{label}.evidence 必须是有效且不重复的零基 evidence 索引")


def _validate_record(value: Any, conn: sqlite3.Connection, source: Path | str) -> tuple[dict, list[dict]]:
    record = _keys(value, {"schema_version", "provision_id", "body_sha256", "units"}, "record", {"source_snapshot_id"})
    if type(record["schema_version"]) is not int or record["schema_version"] != SCHEMA_VERSION:
        raise PipelineError(f"schema_version 必须是整数 {SCHEMA_VERSION}")
    pid = _ident(record["provision_id"], "provision_id")
    if not isinstance(record["body_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", record["body_sha256"]):
        raise PipelineError("body_sha256 必须是小写 64 位 SHA-256")
    trusted = _source_record(conn, source, pid)
    if record["body_sha256"] != trusted["body_sha256"]:
        raise PipelineError(f"{pid}: source_changed，旧 hash 不允许导入")
    if "source_snapshot_id" in record and record["source_snapshot_id"] != trusted["source_snapshot_id"]:
        raise PipelineError(f"{pid}: source_changed，原文/条号/来源元数据快照已变更")
    units = _array(record["units"], "units", MAX_UNITS, nonempty=True)
    for n, value in enumerate(units):
        label = f"units[{n}]"
        unit = _keys(value, {"kind", "subject", "action", "modality", "conditions", "exceptions", "consequence", "evidence"}, label)
        if not isinstance(unit["kind"], str) or unit["kind"] not in KINDS:
            raise PipelineError(f"{label}.kind 必须是 {KINDS}")
        evidence = _array(unit["evidence"], label + ".evidence", MAX_EVIDENCE, nonempty=True)
        for i, item in enumerate(evidence):
            ev = _keys(item, {"quote", "start", "end"}, f"{label}.evidence[{i}]")
            _text(ev["quote"], "quote", MAX_QUOTE_CHARS)
            if not _span_valid(trusted["body"], ev["quote"], ev["start"], ev["end"]):
                raise PipelineError(f"{pid}: {label}.evidence[{i}] 不是指定 Unicode span 的连续原文")
        for name in ("subject", "action", "modality"):
            _field(unit[name], f"{label}.{name}", len(evidence), modality=name == "modality")
        for name in ("conditions", "exceptions"):
            for i, field in enumerate(_array(unit[name], label + "." + name, MAX_ITEMS)):
                _field(field, f"{label}.{name}[{i}]", len(evidence))
        if unit["consequence"] is not None:
            _field(unit["consequence"], label + ".consequence", len(evidence))
    return trusted, units


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise PipelineError(f"JSON 重复字段: {key}")
        result[key] = value
    return result


def _bad_constant(value: str) -> None:
    raise PipelineError(f"JSON 不允许 {value}")


def _read_jsonl(path: Path | str) -> list[Any]:
    records = []
    total = 0
    with Path(path).open("rb") as stream:
        line_number = 0
        while True:
            line = stream.readline(MAX_LINE_BYTES + 1)
            if not line:
                break
            line_number += 1
            total += len(line)
            if len(line) > MAX_LINE_BYTES or total > MAX_INPUT_BYTES:
                raise PipelineError(f"JSONL 第 {line_number} 行或批次字节超限")
            if len(records) >= MAX_IMPORT_RECORDS:
                raise PipelineError(f"JSONL 超过 {MAX_IMPORT_RECORDS} 行")
            try:
                records.append(json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_bad_constant))
            except (ValueError, UnicodeError, RecursionError) as exc:
                raise PipelineError(f"JSONL 第 {line_number} 行: {exc}") from exc
    if not records:
        raise PipelineError("JSONL 不得为空；空行也不是合法记录")
    return records


STAGING_SCHEMA = (
    "CREATE TABLE staging_meta (schema_version INTEGER NOT NULL CHECK(schema_version=1))",
    "INSERT INTO staging_meta VALUES (1)",
    """CREATE TABLE source_snapshot (
        snapshot_id TEXT PRIMARY KEY, source_identity TEXT NOT NULL,
        provision_id TEXT NOT NULL, body_sha256 TEXT NOT NULL,
        body TEXT NOT NULL, metadata_json TEXT NOT NULL, version_json TEXT NOT NULL,
        captured_at TEXT NOT NULL)""",
    """CREATE TABLE annotation_candidate (
        content_id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL REFERENCES source_snapshot(snapshot_id),
        provision_id TEXT NOT NULL, body_sha256 TEXT NOT NULL, unit_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'draft' CHECK(status='draft'), created_at TEXT NOT NULL)""",
    """CREATE TABLE annotation_review (
        content_id TEXT NOT NULL REFERENCES annotation_candidate(content_id),
        dimension TEXT NOT NULL CHECK(dimension IN ('text_integrity','semantic','applicability','version','translation')),
        result TEXT NOT NULL CHECK(result IN ('passed','pending')),
        reviewer TEXT, reviewed_at TEXT, reason TEXT NOT NULL,
        CHECK(result='pending' OR dimension='text_integrity'),
        PRIMARY KEY(content_id,dimension))""",
    "CREATE INDEX candidate_provision ON annotation_candidate(provision_id)",
)


def _check_staging(conn: sqlite3.Connection) -> None:
    tables = _tables(conn)
    required = {
        "staging_meta": {"schema_version"},
        "source_snapshot": {"snapshot_id", "source_identity", "provision_id", "body_sha256", "body", "metadata_json", "version_json", "captured_at"},
        "annotation_candidate": {"content_id", "snapshot_id", "provision_id", "body_sha256", "unit_json", "status", "created_at"},
        "annotation_review": {"content_id", "dimension", "result", "reviewer", "reviewed_at", "reason"},
    }
    if any(not fields <= tables.get(name, set()) for name, fields in required.items()):
        raise PipelineError("不是本工具的独立 staging DB；不会初始化或迁移现有其他数据库")
    if [r[0] for r in conn.execute("SELECT schema_version FROM staging_meta")] != [SCHEMA_VERSION]:
        raise PipelineError("staging schema_version 不兼容")


def _staging_path(staging: Path | str, source: Path | str) -> Path:
    path = Path(staging).resolve()
    for protected in (Path(source).resolve(), DEFAULT_SOURCE.resolve(), (ROOT / "data" / "cases.sqlite").resolve()):
        if path == protected or (path.exists() and protected.exists() and path.samefile(protected)):
            raise PipelineError("staging 必须与正式原文/案例库分离")
    if not path.parent.is_dir():
        raise PipelineError("staging 父目录必须已存在；不会自动创建目录")
    return path


@contextmanager
def _staging_transaction(path: Path) -> Iterator[sqlite3.Connection]:
    temporary = None
    try:
        if path.exists():
            with _readonly(path) as existing:
                _check_staging(existing)
            database = path
        else:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.",
                                             suffix=".sqlite", delete=False) as stream:
                temporary = Path(stream.name)
            database = temporary
        conn = sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=10, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            if temporary is not None:
                for statement in STAGING_SCHEMA:
                    conn.execute(statement)
            _check_staging(conn)
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        if temporary is not None:
            os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def import_jsonl(input_path: Path | str, *, source: Path | str = DEFAULT_SOURCE,
                 staging: Path | str = DEFAULT_STAGING) -> dict[str, Any]:
    """全批次验证后单事务写独立候选；失败回滚，重复内容不覆盖候选或审核。"""
    path = _staging_path(staging, source)
    if path == Path(input_path).resolve() or (path.exists() and path.samefile(input_path)):
        raise PipelineError("staging 不能是输入 JSONL 文件")
    records = _read_jsonl(input_path)
    with _readonly(source) as src:
        _require_source(src)
        validated = []
        total_units = 0
        for number, record in enumerate(records, 1):
            try:
                trusted, units = _validate_record(record, src, source)
            except PipelineError as exc:
                raise PipelineError(f"JSONL 第 {number} 行: {exc}") from exc
            total_units += len(units)
            if total_units > MAX_TOTAL_UNITS:
                raise PipelineError(f"批次超过 {MAX_TOTAL_UNITS} 个单元")
            validated.append((trusted, units))
        # Hold the source snapshot through commit and exclusive publication.
        with _staging_transaction(path) as conn:
            now = datetime.now(timezone.utc).isoformat()
            inserted = duplicates = 0
            content_ids = []
            for trusted, units in validated:
                snapshot_id = trusted["source_snapshot_id"]
                conn.execute("INSERT INTO source_snapshot VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(snapshot_id) DO NOTHING",
                             (snapshot_id, trusted["source_metadata"]["source_identity"], trusted["provision_id"],
                              trusted["body_sha256"], trusted["body"], _json(trusted["source_metadata"]), _json(trusted["version"]), now))
                for unit in units:
                    content_id = _content_id("unit-", {"schema_version": SCHEMA_VERSION, "snapshot_id": snapshot_id, "unit": unit})
                    content_ids.append(content_id)
                    cursor = conn.execute("INSERT INTO annotation_candidate VALUES (?,?,?,?,?,'draft',?) ON CONFLICT(content_id) DO NOTHING",
                                          (content_id, snapshot_id, trusted["provision_id"], trusted["body_sha256"], _json(unit), now))
                    if not cursor.rowcount:
                        duplicates += 1
                        continue
                    inserted += 1
                    for dimension in REVIEW_DIMENSIONS:
                        mechanical = dimension == "text_integrity"
                        conn.execute("INSERT INTO annotation_review VALUES (?,?,?,?,?,?)",
                                     (content_id, dimension, "passed" if mechanical else "pending",
                                      "data_pipeline/schema-1" if mechanical else None, now if mechanical else None,
                                      "hash 与指定 Unicode 连续 span 通过；字段已登记证据索引" if mechanical else "尚未人工审核"))
    return {"staging": str(path), "records": len(records), "inserted": inserted, "duplicates": duplicates,
            "content_ids": list(dict.fromkeys(content_ids)), "candidate_status": "draft",
            "snapshot_validation": {"metadata_pinned_records": sum("source_snapshot_id" in r for r in records),
                                    "body_only_records": sum("source_snapshot_id" not in r for r in records),
                                    "note": "缺 source_snapshot_id 只验证正文 hash/span，不验证提交时元数据；不改变 schema1 可选协议"},
            "notice": NOTICE}


def inspect_staging(staging: Path | str = DEFAULT_STAGING, *, source: Path | str = DEFAULT_SOURCE,
                    ids: list[str] | None = None, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """只读暂存库；展示分维度待审状态、原文快照及相对当前源的变化。"""
    _limit(limit)
    if ids is not None:
        if not isinstance(ids, list) or not ids or len(ids) > MAX_BATCH:
            raise PipelineError("ids 必须是有限非空列表")
        ids = [_ident(i, "provision_id") for i in ids]
    with _readonly(staging) as conn, _readonly(source) as src:
        _check_staging(conn)
        _require_source(src)
        where = " WHERE c.provision_id IN (" + ",".join("?" for _ in ids) + ")" if ids else ""
        candidates = []
        for row in conn.execute("SELECT c.*,s.source_identity,s.metadata_json,s.version_json,s.captured_at "
                                "FROM annotation_candidate c JOIN source_snapshot s ON c.snapshot_id=s.snapshot_id" +
                                where + " ORDER BY c.content_id LIMIT ?", [*(ids or []), limit]):
            current_state = "unchanged"
            if row["source_identity"] != Path(source).resolve().as_uri():
                current_state = "different_source"
            else:
                try:
                    current = _source_record(src, source, row["provision_id"])
                    if current["source_snapshot_id"] != row["snapshot_id"]:
                        current_state = "source_changed"
                except PipelineError as exc:
                    current_state = "source_unavailable_or_invalid: " + str(exc)
            reviews = [dict(r) for r in conn.execute("SELECT dimension,result,reviewer,reviewed_at,reason FROM annotation_review WHERE content_id=? ORDER BY dimension", (row["content_id"],))]
            candidates.append({"content_id": row["content_id"], "provision_id": row["provision_id"],
                               "body_sha256": row["body_sha256"], "snapshot_id": row["snapshot_id"],
                               "status": row["status"], "unit": json.loads(row["unit_json"]), "reviews": reviews,
                               "source_metadata": json.loads(row["metadata_json"]), "version": json.loads(row["version_json"]),
                               "snapshot_captured_at": row["captured_at"], "source_state": current_state})
        return {"staging": str(Path(staging).resolve()), "read_only": True,
                "total_candidates": conn.execute("SELECT COUNT(*) FROM annotation_candidate").fetchone()[0],
                "total_snapshots": conn.execute("SELECT COUNT(*) FROM source_snapshot").fetchone()[0],
                "candidates": candidates, "limit": limit, "notice": NOTICE}


def _occurrences(body: str, quote: str) -> tuple[list[dict[str, int]], bool]:
    spans = []
    start = 0
    while len(spans) <= MAX_EVIDENCE:
        found = body.find(quote, start)
        if found < 0:
            return spans, False
        spans.append({"start": found, "end": found + len(quote)})
        start = found + 1  # Include overlapping matches; never silently select the first.
    return spans[:MAX_EVIDENCE], True


def repair_offsets(source: Path | str = DEFAULT_SOURCE, *, limit: int = 20) -> dict[str, Any]:
    """输出错误偏移的拟修计划；歧义只列候选，不执行源库 UPDATE。"""
    _limit(limit)
    with _readonly(source) as conn:
        tables = _require_source(conn)
        plans = []
        invalid_count = 0
        for table in ("finding", "digest"):
            for row in _quote_rows(conn, tables, table):
                if _span_valid(row["body"], row["quote"], row["quote_start"], row["quote_end"]):
                    continue
                invalid_count += 1
                if len(plans) >= limit:
                    continue
                spans, truncated = ([], False)
                if isinstance(row["body"], str) and isinstance(row["quote"], str) and row["quote"]:
                    spans, truncated = _occurrences(row["body"], row["quote"])
                try:
                    current_hash = _hash(row["body"]) if isinstance(row["body"], str) else None
                except PipelineError:
                    current_hash = None
                hash_valid = current_hash is not None and current_hash == row["body_sha256"]
                state = "orphan" if row["body"] is None else ("source_hash_invalid" if not hash_valid else
                         ("ambiguous" if len(spans) > 1 or truncated else
                          ("unique_match" if spans else "not_found_or_empty")))
                plans.append({"table": table, "record_id": row["record_id"], "provision_id": row["provision_id"],
                              "quote": row["quote"], "old_start": row["quote_start"], "old_end": row["quote_end"],
                              "state": state, "body_sha256": current_hash, "stored_body_sha256": row["body_sha256"],
                              "hash_valid": hash_valid, "candidate_spans": spans, "matches_truncated": truncated,
                              "proposed_span": spans[0] if state == "unique_match" else None,
                              "requires_review": True})
        return {"read_only": True, "executed": False, "invalid_count": invalid_count,
                "plans": plans, "truncated": invalid_count > len(plans), "notice": NOTICE}


def schema_contract() -> dict[str, Any]:
    """返回明确字段类型、枚举、边界、证据关联约定以及合法输入示例。"""
    body = "公司应当登记。公司应当登记。"
    field = lambda value: {"value": value, "evidence": [0]}
    return {
        "schema_version": SCHEMA_VERSION,
        "record_required": ["schema_version", "provision_id", "body_sha256", "units"],
        "record_optional": ["source_snapshot_id"],
        "unit_required": ["kind", "subject", "action", "modality", "conditions", "exceptions", "consequence", "evidence"],
        "kind": list(KINDS), "modality.value": list(MODALITIES),
        "field_type": "subject/action/modality = {value: 非空字符串, evidence: 非空且不重复的单元 evidence 零基整数索引数组}",
        "conditions_exceptions_type": "array of {value,evidence}；每项单独绑定证据；空数组表示未抽取到，不表示法律上没有条件/例外",
        "consequence_type": "null 或 {value,evidence}；null 表示未抽取到",
        "evidence_type": "非空 array of {quote: 非空原文字符串, start: integer, end: integer}；Unicode code point [start,end)，允许正确的非首次匹配",
        "kind_evidence": "kind 是组织标签；主体、行为、模态以及每项条件、例外和后果必须显式引用 evidence。登记证据不等于语义支持通过。",
        "unknown_fields": "任何层级未知字段、重复 JSON key 均拒绝；不接受 status/review 等审核或发布输入",
        "source": "body_sha256 必须等于当前可信原文的 UTF-8 SHA-256；建议回传 export 的 source_snapshot_id 以固定来源元数据/条号快照；缺省只验证正文，不验证提交时元数据",
        "batch": "export-batch 在清单级提供 portable_snapshot_id、完整 selected_ids、input_fingerprint、batch_id 和 next_cursor；records_jsonl 沿用 schema1，不要求模型回传新字段",
        "release_manifest": "只读枚举 schema/字段、SHA256/内容指纹/计数；只在临时副本检查已有 .xz，不发布、不创建新发行包",
        "limits": {"export_default": DEFAULT_LIMIT, "export_max": MAX_IMPORT_RECORDS,
                   "export_batch_max": MAX_IMPORT_RECORDS, "import_records": MAX_IMPORT_RECORDS,
                   "units_per_record": MAX_UNITS, "total_units": MAX_TOTAL_UNITS, "evidence_per_unit": MAX_EVIDENCE,
                   "conditions_or_exceptions": MAX_ITEMS, "field_chars": MAX_FIELD_CHARS, "quote_chars": MAX_QUOTE_CHARS,
                   "body_chars": MAX_BODY_CHARS, "line_bytes": MAX_LINE_BYTES, "batch_bytes": MAX_INPUT_BYTES},
        "example_body": body,
        "example": {"schema_version": SCHEMA_VERSION, "provision_id": "example-1", "body_sha256": _hash(body),
                    "units": [{"kind": "rule", "subject": field("公司"), "action": field("登记"),
                               "modality": field("obligation"), "conditions": [], "exceptions": [], "consequence": None,
                               "evidence": [{"quote": "公司应当登记。", "start": 7, "end": 14}]}]},
        "notice": NOTICE,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="离线数据交接：源库全程只读，无模型 API。仅显式 import 创建独立 staging。",
                                     epilog="输入契约: schema 子命令。可用 --source 读取临时/其他原文库；各子命令也支持 --source。")
    parser.add_argument("--source", default=str(DEFAULT_SOURCE), help="只读源 SQLite（默认 data/pilot.sqlite）")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (
        ("audit", "全库只读：hash、保存 offset、孤立引用、状态、版本缺字段统计"),
        ("release-manifest", "只读发行基线及可选现有 .xz 核对；不发布、不写新包"),
        ("export-batch", "schema1 有限批次封装，完整选择清单与稳定续跑 cursor，单批最多 50"),
        ("export", "输出有限 JSONL 批次；默认越南 q5/q15/q17/q21 候选，limit=5；不回退全库"),
        ("import", "验证 JSONL 后原子/幂等导入独立候选库，状态强制 draft"),
        ("inspect", "只读 staging，检查候选、分项审核、当前源与快照变化"),
        ("repair-offsets", "只输出拟修计划；歧义标明，不执行写入"),
        ("schema", "输出字段类型、合法枚举、上限、逐字段证据及 JSON 示例"),
    ):
        sub = commands.add_parser(name, help=description, description=description)
        sub.add_argument("--source", default=argparse.SUPPRESS, help="只读原文库路径")
        if name == "audit":
            sub.add_argument("--sample-limit", type=int, default=20, help="每类问题样本上限，1..100；统计仍扫描全库")
            sub.add_argument("--strict", action="store_true", help="机械错误退出 1；缺法律版本/未核对案例不算机械错误")
        if name == "release-manifest":
            sub.add_argument("--cases", help="可选，只读 cases SQLite；不自动读取默认案例库")
            sub.add_argument("--source-package", help="可选现有原文 .xz；只在自建 temp 解压核对")
            sub.add_argument("--cases-package", help="可选现有 cases .xz，须同时指定 --cases")
        if name in ("export", "export-batch"):
            sub.add_argument("--ids", nargs="+", help="明确条文 ID，空格/逗号分隔；batch 清单保留完整选择")
            sub.add_argument("--instrument", help="instrument ID；单独指定时在该文件内按 ID 选取")
            sub.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="1..50，默认 5；export 100 请改用 export-batch")
        if name == "export-batch":
            sub.add_argument("--cursor", help="上一批 next_cursor；来源/选择/limit 改变将拒绝")
        if name == "import":
            sub.add_argument("input", help="UTF-8 JSONL 文件；schema 子命令提供契约")
            sub.add_argument("--staging", default=str(DEFAULT_STAGING), help="独立 SQLite，默认 ROOT/data/annotations.sqlite；父目录须存在")
        if name == "inspect":
            sub.add_argument("--staging", default=str(DEFAULT_STAGING), help="现有独立候选 SQLite；不存在时报错，不创建")
            sub.add_argument("--ids", nargs="+", help="按 provision ID 检查，空格/逗号分隔")
            sub.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="最多显示 1..100 个候选，默认 5")
        if name == "repair-offsets":
            sub.add_argument("--limit", type=int, default=20, help="1..100，默认输出 20 个计划；总错误数仍全库统计")
    return parser


def _cli_ids(values: list[str] | None) -> list[str] | None:
    return [part for value in values for part in value.split(",")] if values is not None else None


def main(argv: list[str] | None = None, *, stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    for supplied, stream, original in ((stdout, sys.stdout, sys.__stdout__),
                                       (stderr, sys.stderr, sys.__stderr__)):
        if supplied is None and stream is original and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    try:
        if args.command == "audit":
            result = audit_source(args.source, sample_limit=args.sample_limit, strict=args.strict)
        elif args.command == "release-manifest":
            result = release_manifest(args.source, cases=args.cases, source_package=args.source_package,
                                      cases_package=args.cases_package)
        elif args.command == "export-batch":
            result = export_batch(args.source, ids=_cli_ids(args.ids), instrument=args.instrument,
                                  limit=args.limit, cursor=args.cursor)
        elif args.command == "export":
            records = export_records(args.source, ids=_cli_ids(args.ids), instrument=args.instrument, limit=args.limit)
            for record in records:
                print(_json(record), file=out)
            if not records:
                print("没有范围内候选；未回退全库。请显式指定 --ids 或 --instrument。", file=err)
            return 0
        elif args.command == "import":
            result = import_jsonl(args.input, source=args.source, staging=args.staging)
        elif args.command == "inspect":
            result = inspect_staging(args.staging, source=args.source, ids=_cli_ids(args.ids), limit=args.limit)
        elif args.command == "repair-offsets":
            result = repair_offsets(args.source, limit=args.limit)
        else:
            result = schema_contract()
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), file=out)
        return 1 if args.command == "audit" and args.strict and not result["mechanical_ok"] else 0
    except (PipelineError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=err)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
