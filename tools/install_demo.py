"""从固定中越样本新建独立阅读库，不接触开发库和案例库。"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from common import SCHEMA, sha256
from data_pipeline import audit_source

SAMPLE_SHA256 = '6796b75ce6320f65cae49c227ec9332cd3f2a2b6ad6221fc24e738f6ff1f9918'
TOPICS = {
    'cn-company-4': 'q29', 'vn-enterprise-46': 'q29',
    'cn-company-59': 'q5', 'cn-company-67': 'q5',
    'vn-enterprise-138': 'q5', 'vn-enterprise-153': 'q5',
    'cn-company-66': 'q15', 'vn-enterprise-59': 'q15',
}


def populate(conn, sample):
    conn.executescript(SCHEMA)
    for field in ('official_source_url', 'version_id', 'effective_date', 'source_observed_at'):
        conn.execute(f'ALTER TABLE instrument ADD COLUMN {field} TEXT')
    for law, side, title, lang, source, url, version, date, observed in sample['instrument']:
        conn.execute('INSERT INTO instrument VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (law, side, title, lang, law, '法律', '示例节选，未核对当前效力', source,
                      '只收录演示条文，未核对全部条件、例外和历史版本。', url, version, date, observed))
    conn.executemany('INSERT INTO question VALUES (?,?,?,?,?,?)', sample['question'])
    for pid, law, number, label, body, digest in sample['provision']:
        if sha256(body) != digest:
            raise ValueError(f'{pid} 正文校验失败')
        conn.execute('INSERT INTO provision VALUES (?,?,?,?,?,?,?,?)',
                     (pid, law, number, label, f'{law}/{pid}', label, body, digest))
        conn.execute("INSERT INTO edge(src_id,dst_id,kind,snippet,status) VALUES (?,?,'contains','','resolved')", (law, pid))
        if pid not in TOPICS:
            continue
        topic = TOPICS[pid]
        side = law.split('-')[0]
        note = '示例全文，须回源核对适用主体、条件及例外。'
        if side == 'vn':
            note = ('越南股份公司条文，不可直接套用于有限责任公司。' if topic == 'q5' else
                    '越南两名以上成员有限责任公司条文，须另核对章程和例外。')
        conn.execute('''INSERT INTO finding(question_id,jurisdiction,provision_id,quote,quote_start,
                        quote_end,gloss_zh,status) VALUES (?,?,?,?,0,?,?,'draft')''',
                     (topic, side, pid, body, len(body), note))
    conn.execute("INSERT INTO edge(src_id,dst_id,kind,snippet,status) VALUES (?,?, 'cites',?,'resolved')",
                 ('vn-enterprise-46', 'vn-enterprise-47', 'khoản 4 Điều 47'))


def install(data: Path) -> Path:
    source = (data / 'demo.json').read_text(encoding='utf-8')
    if sha256(source) != SAMPLE_SHA256:
        raise ValueError('示例文件与固定版本不符，未创建数据库')
    if any(data.glob('cases.sqlite*')) or any(data.glob('pilot.sqlite*')):
        raise FileExistsError('目标目录已有数据库或旧包，请在干净的演示目录运行')
    target = data / 'pilot.sqlite'
    with TemporaryDirectory(dir=data) as tmp:
        draft = Path(tmp) / target.name
        with closing(sqlite3.connect(draft)) as conn, conn:
            conn.execute('PRAGMA foreign_keys=ON')
            populate(conn, json.loads(source))
        if not audit_source(draft, strict=True)['mechanical_ok']:
            raise ValueError('演示库未通过机械检查')
        # 同目录硬链接让并发安装也不能覆盖先完成的数据库。
        target.hardlink_to(draft)
    return target


if __name__ == '__main__':
    try:
        print(install(ROOT / 'data'))
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise SystemExit(f'未安装演示库：{exc}') from exc
