import hashlib
import json
import sqlite3

DIMENSIONS = ("适用主体", "核心规则", "触发条件", "程序与期限", "例外", "法律后果")
RELATIONS = {"definition_for": "定义适用", "exception_to": "例外于", "prerequisite_for": "前提于", "procedure_for": "程序适用", "consequence_of": "法律后果"}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def cell_source(conn, question_id, side):
    question = conn.execute("SELECT * FROM question WHERE id=?", (question_id,)).fetchone()
    if question is None:
        return None
    question = dict(question)
    meta = dict(conn.execute("SELECT * FROM qset_question WHERE question_id=?", (question_id,)).fetchone() or {}) if has_table(conn, "qset_question") else {}
    rows = [dict(r) for r in conn.execute("""SELECT f.*,p.body,p.body_sha256,p.instrument_id,p.number_label,
        i.title AS law_title,i.jurisdiction AS source_side FROM finding f
        JOIN provision p ON p.id=f.provision_id JOIN instrument i ON i.id=p.instrument_id
        WHERE f.question_id=? AND f.jurisdiction=? ORDER BY f.id""", (question_id, side))]
    checks = dict(conn.execute("SELECT c.finding_id,c.verdict FROM qset_finding_check c JOIN finding f ON f.id=c.finding_id WHERE f.question_id=?", (question_id,))) if has_table(conn, "qset_finding_check") else {}
    return {"question": question, "meta": meta, "findings": rows, "checks": checks, "side": side}


def valid_finding(row):
    start, end, body = row.get("quote_start"), row.get("quote_end"), row.get("body")
    return (row.get("status") != "rejected" and row.get("jurisdiction") == row.get("source_side")
            and isinstance(body, str) and type(start) is int and type(end) is int
            and 0 <= start < end <= len(body) and body[start:end] == row.get("quote")
            and hashlib.sha256(body.encode()).hexdigest() == row.get("body_sha256"))


def evidence_valid(conn, evidence, accepted_only=False):
    if not isinstance(evidence, dict):
        return False
    row = conn.execute("SELECT p.*,i.jurisdiction AS side FROM provision p JOIN instrument i ON i.id=p.instrument_id WHERE p.id=?", (evidence.get("provision_id"),)).fetchone()
    if row is None:
        return False
    row = dict(row)
    start, end = evidence.get("start"), evidence.get("end")
    if not (type(start) is int and type(end) is int and 0 <= start < end <= len(row["body"])
            and row["body"][start:end] == evidence.get("quote") and row["body_sha256"] == evidence.get("body_sha256")
            and hashlib.sha256(row["body"].encode()).hexdigest() == row["body_sha256"]):
        return False
    fid = evidence.get("finding_id")
    if fid is not None:
        finding = conn.execute("SELECT f.*,p.body,p.body_sha256,i.jurisdiction AS source_side FROM finding f JOIN provision p ON p.id=f.provision_id JOIN instrument i ON i.id=p.instrument_id WHERE f.id=?", (fid,)).fetchone()
        if (finding is None or finding["provision_id"] != row["id"] or not valid_finding(dict(finding))
                or (accepted_only and finding["status"] != "accepted")):
            return False
    return not accepted_only or fid is not None


def summary_identity(conn, question_id, side):
    source = cell_source(conn, question_id, side)
    if source is None:
        return None
    ids = sorted({row["instrument_id"] for row in source["findings"]})
    instruments = [dict(conn.execute("SELECT * FROM instrument WHERE id=?", (key,)).fetchone()) for key in ids]
    return fingerprint([source, instruments])


def relation_identity(conn, src, dst):
    endpoints = []
    for key in (src, dst):
        row = conn.execute("SELECT * FROM provision WHERE id=?", (key,)).fetchone()
        if row is None:
            return None
        instrument = conn.execute("SELECT * FROM instrument WHERE id=?", (row["instrument_id"],)).fetchone()
        endpoints.append([dict(row), dict(instrument)])
    findings = [dict(row) for row in conn.execute("SELECT * FROM finding WHERE provision_id IN (?,?) ORDER BY id", (src, dst))]
    checks = [dict(row) for row in conn.execute("SELECT * FROM qset_finding_check WHERE finding_id IN (SELECT id FROM finding WHERE provision_id IN (?,?)) ORDER BY finding_id", (src, dst))] if has_table(conn, "qset_finding_check") else []
    return fingerprint([endpoints, findings, checks])


def conflicting_summary_subject(question, subject):
    other_forms = ('股份有限公司', '股份公司', '合伙', '独资')
    return ('有限责任公司' in question and not any(form in question for form in other_forms)
            and any(form in subject for form in other_forms))


def summary_valid(conn, question_id, side, value):
    if not isinstance(value, dict) or not isinstance(value.get("overall"), str):
        return False
    evidence, claims = value.get("evidence"), value.get("claims")
    if (value.get("state") not in {"draft", "no_evidence", "out_of_scope", "insufficient"}
            or not isinstance(evidence, dict) or not isinstance(claims, list)):
        return False
    source = cell_source(conn, question_id, side)
    allowed = {r["provision_id"] for r in source["findings"] if valid_finding(r) and source["checks"].get(r["id"]) != "unrelated"} if source else set()
    for proof in evidence.values():
        if not evidence_valid(conn, proof) or proof["provision_id"] not in allowed:
            return False
        fid = proof.get("finding_id")
        if fid is not None and not any(r["id"] == fid and r["question_id"] == question_id and r["jurisdiction"] == side for r in source["findings"]):
            return False
    for claim in claims:
        if (not isinstance(claim, dict) or claim.get("dimension") not in DIMENSIONS
                or not isinstance(claim.get("subject"), str) or not isinstance(claim.get("text"), str)
                or conflicting_summary_subject(source["question"]["text"], claim["subject"])
                or not isinstance(claim.get("evidence"), list) or not claim["evidence"]
                or any(not isinstance(key, str) or key not in evidence for key in claim["evidence"])):
            return False
    return (value["state"] == "draft") == bool(claims)


def relation_valid(conn, value):
    if (not isinstance(value, dict) or value.get("kind") not in RELATIONS
            or not isinstance(value.get("src"), str) or not isinstance(value.get("dst"), str)
            or value["src"] == value["dst"] or value.get("status") != "draft"
            or value.get("origin") != "model_inferred" or not isinstance(value.get("reason"), str)):
        return False
    proofs = value.get("evidence")
    if (not isinstance(proofs, list) or len(proofs) != 2 or not all(evidence_valid(conn, e) for e in proofs)
            or {e["provision_id"] for e in proofs} != {value["src"], value["dst"]}):
        return False
    return all(conn.execute("SELECT instrument_id FROM provision WHERE id=?", (key,)).fetchone()[0] == value.get("instrument_id") for key in (value["src"], value["dst"]))


def case_question_identity(conn, qid):
    question = conn.execute("SELECT * FROM question WHERE id=?", (qid,)).fetchone()
    meta = conn.execute("SELECT * FROM qset_question WHERE question_id=?", (qid,)).fetchone() if has_table(conn, "qset_question") else None
    return fingerprint([dict(question), dict(meta) if meta else {}]) if question else None


def legacy_stale(conn, kind, key):
    return has_table(conn, "research_legacy_state") and conn.execute("SELECT 1 FROM research_legacy_state WHERE kind=? AND (object_key=? OR object_key LIKE ?) AND state='stale'", (kind, key, key + ":%" )).fetchone() is not None


def case_identity(row):
    keys = ("id", "origin", "jurisdiction", "title", "focus", "summary", "facts", "reasoning", "full_text", "citations", "topics")
    return fingerprint({key: dict(row).get(key) or "" for key in keys})


def case_metadata_identity(row):
    data = dict(row)
    keys = ("category", "category_zh", "case_number", "decided", "case_type", "source_url", "source_sha256")
    return fingerprint({key: data.get(key) or "" for key in keys})


def case_quality_valid(row, value):
    data = dict(row)
    if not isinstance(value, dict) or value.get("source_hash") != case_identity(data) or value.get("status") != "draft":
        return False
    passages, relations = value.get("passages"), value.get("relations")
    if (not isinstance(passages, list) or not isinstance(relations, list)
            or any(not isinstance(p, dict) or p.get("kind") not in {"facts", "issue", "reasoning", "holding"} for p in passages)
            or any(not isinstance(r, dict) or not isinstance(r.get("question_id"), str)
                   or not isinstance(r.get("question_source_hash"), str) or not isinstance(r.get("reason"), str)
                   or r.get("status") != "draft" or r.get("origin") != "model_inferred"
                   or not isinstance(r.get("evidence"), dict) for r in relations)
            or ("source_metadata_hash" in value and value["source_metadata_hash"] != case_metadata_identity(data))):
        return False
    for proof in passages + [r["evidence"] for r in relations]:
        if not isinstance(proof, dict) or proof.get("field") not in {"full_text", "focus", "summary", "facts", "reasoning"}:
            return False
        text = data.get(proof["field"]) or ""
        start, end = proof.get("start"), proof.get("end")
        if not (type(start) is int and type(end) is int and 0 <= start < end <= len(text)
                and text[start:end] == proof.get("quote") and hashlib.sha256(text.encode()).hexdigest() == proof.get("body_sha256")):
            return False
    return True


def load_case_quality(conn, row):
    if not has_table(conn, "research_case_quality"):
        return None
    record = conn.execute("SELECT payload FROM research_case_quality WHERE case_id=?", (row["id"],)).fetchone()
    try:
        value = json.loads(record[0]) if record else None
        return value if case_quality_valid(row, value) and value.get("source_metadata_hash") == case_metadata_identity(row) else None
    except (ValueError, KeyError, TypeError):
        return None


def load_summary(conn, question_id, side, accepted_only=False):
    if accepted_only or not has_table(conn, "research_summary"):
        return None
    row = conn.execute("SELECT source_hash,payload FROM research_summary WHERE question_id=? AND jurisdiction=?", (question_id, side)).fetchone()
    if row is None:
        return None
    if summary_identity(conn, question_id, side) != row[0]:
        return None
    try:
        value = json.loads(row[1])
        return value if summary_valid(conn, question_id, side, value) else None
    except (ValueError, KeyError, TypeError):
        return None


def load_version(conn, instrument_id):
    if not has_table(conn, "research_version"):
        return None
    row = conn.execute("SELECT source_hash,payload FROM research_version WHERE instrument_id=?", (instrument_id,)).fetchone()
    instrument = conn.execute("SELECT * FROM instrument WHERE id=?", (instrument_id,)).fetchone()
    if row is None or instrument is None:
        return None
    entries = [(r["id"], r["body_sha256"]) for r in conn.execute("SELECT id,body_sha256 FROM provision WHERE instrument_id=? ORDER BY number", (instrument_id,))]
    if row[0] != fingerprint([dict(instrument), entries]):
        return None
    try:
        value = json.loads(row[1])
        if (value["instrument_id"] != instrument_id or value["history_available"] is not False
                or value["official_review"] != "not_checked" or not isinstance(value["events"], list)):
            return None
        for event in value["events"]:
            if event["kind"] not in {"published", "amended", "effective", "repealed", "phased"} or not evidence_valid(conn, event["evidence"]):
                return None
            proof = event["evidence"]
            if conn.execute("SELECT instrument_id FROM provision WHERE id=?", (proof["provision_id"],)).fetchone()[0] != instrument_id:
                return None
        return value
    except (ValueError, KeyError, TypeError):
        return None


def load_relations(conn, law_id):
    if not has_table(conn, "research_relation"):
        return []
    result = []
    for row in conn.execute("SELECT source_hash,payload FROM research_relation WHERE instrument_id=? ORDER BY id", (law_id,)):
        try:
            value = json.loads(row[1])
            if relation_valid(conn, value) and relation_identity(conn, value["src"], value["dst"]) == row[0]:
                result.append(value)
        except (ValueError, KeyError, TypeError):
            continue
    return result
