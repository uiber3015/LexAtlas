import argparse
from contextlib import closing
import hashlib
import hmac
import json
import re
import sys

import query
from refined_data import load_summary, fingerprint


def read_summary(conn, question_id, side, *, cursor="", byte_budget=65536, limit=10):
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN")
    try:
        return _read_summary(conn, question_id, side, cursor=cursor, byte_budget=byte_budget, limit=limit)
    finally:
        if started:
            conn.rollback()


def _read_summary(conn, question_id, side, *, cursor="", byte_budget=65536, limit=10):
    if side not in query.SIDES or not re.fullmatch(r"q\d+", question_id):
        raise ValueError("需要有效目录题号及七法域代码")
    if type(limit) is not int or not 1 <= limit <= 50 or type(byte_budget) is not int or byte_budget < 1:
        raise ValueError("limit需1..50，byte_budget需正整数")
    summary = load_summary(conn, question_id, side)
    if summary is None:
        return {"status": "unavailable", "question_id": question_id, "jurisdiction": side, "claims": [], "evidence": {},
                "message": "综合概括尚未生成或依赖已失效；不表示没有规定。"}
    identity = fingerprint([question_id, side, summary])
    def token(offset):
        return f"v1.{offset}." + hashlib.sha256(f"summary-v1:{identity}:{offset}".encode()).hexdigest()
    start = 0
    if cursor:
        match = re.fullmatch(r"v1\.([1-9]\d{0,11})\.([0-9a-f]{64})", cursor)
        if not match or not hmac.compare_digest(cursor, token(int(match[1]))):
            raise ValueError("游标失效或来源改变，请从首页重新读取")
        start = int(match[1])
        if start >= len(summary["claims"]):
            raise ValueError("游标超出范围")
    result = {"status": "draft", "question_id": question_id, "jurisdiction": side, "state": summary["state"],
              "overall": summary["overall"], "claims": [], "evidence": {}, "semantic_review": "not_expert_reviewed",
              "version_review": "not_checked", "message": "目录题研究草稿；不认证完整原问题、公司类型或日期适用，不可作为审定法律意见。"}
    def page(end):
        left = len(summary["claims"]) - end
        result["pagination"] = {"returned_count": end - start, "remaining_count": left,
                                "next_cursor": token(end) if left else "", "byte_budget": byte_budget}
    page(start)
    if query.wire_size(result) > byte_budget:
        raise ValueError("预算不足以保留综合概括和元数据")
    end = start
    for claim in summary["claims"][start:start + limit]:
        proof = {key: summary["evidence"][key] for key in claim["evidence"]}
        previous = dict(result["evidence"])
        result["claims"].append(claim)
        result["evidence"].update(proof)
        page(end + 1)
        if query.wire_size(result) > byte_budget:
            result["claims"].pop()
            result["evidence"] = previous
            page(end)
            break
        end += 1
    if summary["claims"] and end == start:
        raise ValueError("预算不足以容纳下一条完整声明及原文证据")
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", required=True)
    parser.add_argument("--side", required=True)
    parser.add_argument("--cursor", default="")
    parser.add_argument("--byte-budget", type=int, default=65536)
    parser.add_argument("--limit", type=int, default=10)
    try:
        args = parser.parse_args()
        with closing(query.connect()) as conn:
            value = read_summary(conn, args.id, args.side, cursor=args.cursor, byte_budget=args.byte_budget, limit=args.limit)
        print(json.dumps(value, ensure_ascii=False))
        return 0
    except (ValueError, OSError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
