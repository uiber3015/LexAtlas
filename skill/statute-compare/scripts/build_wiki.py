"""从 pilot.sqlite 生成只读问题目录。不写库，不调用模型，不写入条文原文。"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import query  # noqa: E402

WIKI = HERE.parent / "wiki"


def ordered_terms(terms: list[str]) -> list[str]:
    seen: list[str] = []
    for term in terms:
        text = (term or "").strip()
        if len(text) < 2 or text in seen:
            continue
        seen.append(text)
    cjk = [term for term in seen if re.search(r"[\u4e00-\u9fff]", term)]
    rest = [term for term in seen if term not in cjk]
    return cjk + rest


def clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def article_label(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    for mark in ("①", "②", "\n"):
        at = text.find(mark)
        if at > 0:
            text = text[:at].strip(" ·")
            break
    return clip(text, 42)


def hit_line(hit: dict) -> str:
    parts = [
        hit["provision_id"],
        hit["instrument"],
        article_label(hit["number_label"]),
        clip(hit.get("in_force_label") or "", 24),
        hit["status_label"],
    ]
    if hit.get("match_basis") == "summary_cited_span":
        parts.append("待审概括引用，须核对是否切题")
    limitation = clip(hit.get("limitation") or "", 36)
    if limitation:
        parts.append(limitation)
    return "- " + " · ".join(part for part in parts if part)


def question_page(question: dict, hits: list[dict], gaps: list[dict], stamp: str) -> str:
    lines = [
        f"# {question['id']} {question['title']}",
        "",
        f"本页列出生成时通过查询筛选的摘录，每个法域最多列出 {query.PER_SIDE} 条。未列出不等于没有规定。这里没有条文原文。",
        "来源核对后的研究材料见 `scripts/check.py` 的标准输出；核对器不生成法律结论，语义和版本仍待审校。",
        "",
        f"问句：{question['text']}",
        "",
        "检索词：" + ("、".join(ordered_terms(question["terms"])[:40]) or "无"),
        "",
        "选定本题后，在仓库根目录运行：",
        "",
        "```bash",
        f"python3 skill/statute-compare/scripts/query.py --question \"用户的完整原话\" --id {question['id']}",
        "```",
        "",
        "点名法域时追加 `--side`。`side` 只能是 `cn kr in sa mm th vn`。",
        "",
    ]
    by_side_hits: dict[str, list[dict]] = {side: [] for side in query.SIDES}
    for hit in hits:
        by_side_hits.setdefault(hit["jurisdiction"], []).append(hit)
    by_side_gaps = {gap["jurisdiction"]: gap for gap in gaps}
    for side in query.SIDES:
        lines.append(f"## {query.NAMES[side]}（{side}）")
        lines.append("")
        chosen = by_side_hits.get(side) or []
        if chosen:
            lines.append(f"已有摘录 {len(chosen)} 条。条号和引文以查询结果为准。")
            lines.append("")
            lines.extend(hit_line(hit) for hit in chosen)
        else:
            gap = by_side_gaps.get(side)
            sentence = gap["sentence"] if gap else query.gap_sentence(None)
            lines.append(sentence)
        lines.append("")
    lines.append(f"问题页：http://127.0.0.1:8092/q/{question['id']}")
    lines.append("")
    lines.append(stamp)
    lines.append("")
    return "\n".join(lines)


def index_page(rows: list[dict], grouped_hits: dict, grouped_gaps: dict, stamp: str) -> str:
    lines = [
        f"<!-- questions:{query.fingerprint(rows)} -->",
        "# 功能问题目录",
        "",
        stamp,
        "",
        "静态快照只用于导航。摘录数是查询筛选后的返回数，未列出不表示没有材料或规定。",
        "这里没有条文原文。来源核对后的研究材料见 `scripts/check.py` 的标准输出；核对器不生成法律结论。",
        "",
        "问题检索支持：中国 cn、韩国 kr、印度 in、沙特 sa、缅甸 mm、泰国 th、越南 vn，实际收录以当前库为准。",
        "",
        "保留用户完整原话，用 `scripts/retrieve.py catalog --question` 核对当前题库。",
        "缺少匹配时，用 `scripts/retrieve.py search` 检索原文，不要猜测题号。",
        "",
    ]
    for question in rows:
        hits = grouped_hits.get(question["id"], [])
        gaps = grouped_gaps.get(question["id"], [])
        have = []
        for side in query.SIDES:
            count = sum(1 for hit in hits if hit["jurisdiction"] == side)
            if count:
                have.append(f"{query.NAMES[side]} {count}")
        missing = [
            query.NAMES[gap["jurisdiction"]]
            for gap in gaps
            if gap["jurisdiction"] in query.SIDES
        ]
        lines.append(f"## {question['id']} {question['title']}")
        lines.append("")
        lines.append(f"问句：{clip(question['text'], 180)}")
        terms = "、".join(ordered_terms(question["terms"])[:16])
        lines.append("检索词：" + (terms or "无"))
        lines.append("摘录：" + ("、".join(have) if have else "无"))
        lines.append("未返回：" + ("、".join(missing) if missing else "无"))
        lines.append(f"[分题页](questions/{question['id']}.md)")
        lines.append("")
    return "\n".join(lines)


def build(*, replace: bool = False) -> None:
    if WIKI.is_symlink() or WIKI.resolve() != WIKI or (WIKI.exists() and not WIKI.is_dir()):
        raise ValueError("目录必须是本地 wiki 文件夹")
    if WIKI.exists() and not replace:
        raise FileExistsError("已有静态目录。确认所选数据库后，追加 --replace 备份并重建。")
    source = "自定义数据库"
    for name in ("data/pilot.sqlite", "data/preview/pilot.sqlite"):
        if query.DB.resolve() == query.ROOT / name:
            source = f"`{name}`"
    conn = query.connect()
    try:
        conn.execute("BEGIN")
        rows, faces = query.questions(conn)
        if not rows or any(not re.fullmatch(r"q[1-9][0-9]*", row["id"]) for row in rows):
            raise ValueError("没有在用问题或题号格式错误")
        hits, gaps = query.collect(conn, rows, list(query.SIDES), faces)
    finally:
        conn.close()
    stamp = f"生成自{source}，共 {len(rows)} 道在用问题。以当前数据库的实际查询为准。"
    grouped_hits: dict[str, list] = {}
    grouped_gaps: dict[str, list] = {}
    for hit in hits:
        grouped_hits.setdefault(hit["question_id"], []).append(hit)
    for gap in gaps:
        grouped_gaps.setdefault(gap["question_id"], []).append(gap)
    with TemporaryDirectory(dir=WIKI.parent) as tmp:
        candidate = Path(tmp) / "wiki"
        (candidate / "questions").mkdir(parents=True)
        index = index_page(rows, grouped_hits, grouped_gaps, stamp)
        for question in rows:
            qid = question["id"]
            selected = grouped_hits.get(qid, [])
            page = question_page(question, selected, grouped_gaps.get(qid, []), stamp)
            for hit in selected:
                quote = hit["quote"]
                if len(quote) >= 8 and (quote in page or quote in index):
                    raise ValueError(f"{qid} 写入了条文原文")
            write(candidate / "questions" / f"{qid}.md", page)
        write(candidate / "_index.md", index)
        if replace and WIKI.exists():
            staging = query.ROOT / "data/staging"
            staging.mkdir(exist_ok=True)
            backup = Path(mkdtemp(prefix="wiki-", dir=staging)) / "wiki"
            WIKI.rename(backup)
            try:
                candidate.rename(WIKI)
            except OSError:
                backup.rename(WIKI)
                raise
            print(f"旧目录已备份：{backup}")
        else:
            candidate.rename(WIKI)
    print(f"questions {len(rows)} hits {len(hits)} gaps {len(gaps)} -> {WIKI}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replace", action="store_true", help="将已有目录备份到 data/staging 后重建")
    try:
        build(replace=parser.parse_args().replace)
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
