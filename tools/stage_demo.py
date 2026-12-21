"""打包指定运行文件、完整数据库压缩包及中越样本。"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from install_demo import FULL_ARCHIVES, ROOT, SAMPLE_SHA256, sha256, verify_archive

FILES = (
    'README.md', 'README.en.md', 'LICENSE', 'LICENSE-DATA', 'SOURCES.md', 'LIMITATIONS.md', '.gitignore',
    'data/README.md', 'docs/使用说明.md', 'tools/install_demo.py',
    'docs/screenshots/home.png', 'docs/screenshots/home.en.png', 'docs/screenshots/workspace.png',
    'docs/screenshots/compare.png', 'docs/screenshots/compare.en.png',
    'docs/screenshots/article.png', 'docs/screenshots/export.png', 'docs/screenshots/map.png',
    'docs/screenshots/video-cover.png', 'docs/video/LexAtlas-demo-1080p.mp4',
    'docs/video/LexAtlas-demo-online.mp4', 'docs/video/LexAtlas-demo.zh-CN.srt',
    'docs/video/LexAtlas-demo.en-online.mp4', 'docs/video/LexAtlas-demo.en.srt',
    'app/agent_guide.py', 'app/common.py', 'app/data_pipeline.py', 'app/icon.png',
    'app/landing.css', 'app/landing.js', 'app/landing.py', 'app/map.js', 'app/refined_data.py',
    'app/research.css', 'app/research.js', 'app/search_index.py', 'app/viewer.py',
    'skill/statute-compare/SKILL.md', 'skill/statute-compare/references/citation.md',
    'skill/statute-compare/scripts/build_wiki.py', 'skill/statute-compare/scripts/check.py',
    'skill/statute-compare/scripts/query.py', 'skill/statute-compare/scripts/retrieve.py',
    'skill/statute-compare/scripts/summary.py',
)
SOURCE_FILES = FILES + (
    '.gitattributes', 'tools/stage_demo.py',
    'tests/test_check.py', 'tests/test_common.py', 'tests/test_data_pipeline.py',
    'tests/test_demo.py', 'tests/test_landing.py', 'tests/test_map.js', 'tests/test_query.py',
    'tests/test_research.js', 'tests/test_retrieve.py', 'tests/test_search_index.py',
    'tests/test_viewer.py', 'tests/test_workflow.py',
)
SELECTION = {
    'instrument': ('id,jurisdiction,title,language,in_force_source,official_source_url,version_id,effective_date,source_observed_at',
                   ('cn-company', 'vn-enterprise')),
    'provision': ('id,instrument_id,number,number_label,body,body_sha256',
                  ('cn-company-4', 'cn-company-59', 'cn-company-66', 'cn-company-67',
                   'vn-enterprise-46', 'vn-enterprise-47', 'vn-enterprise-59',
                   'vn-enterprise-138', 'vn-enterprise-153')),
    'question': ('id,text,cn_terms,vn_terms,cn_instruments,vn_instruments', ('q5', 'q15', 'q29')),
}


def extract(source: Path) -> str:
    sample = {}
    with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('BEGIN')
        for table, (fields, ids) in SELECTION.items():
            sql = f'SELECT {fields} FROM {table} WHERE id=?'
            sample[table] = [conn.execute(sql, (key,)).fetchone() for key in ids]
    payload = json.dumps(sample, ensure_ascii=False, indent=2) + '\n'
    if sha256(payload) != SAMPLE_SHA256:
        raise ValueError('示例字段缺失或内容发生变化，必须重新核对来源和授权')
    return payload


def sample_payload(root: Path) -> str:
    bundled = root / 'data/demo.json'
    if not bundled.is_file():
        return extract(root / 'data/preview/pilot.sqlite')
    payload = bundled.read_text(encoding='utf-8')
    if sha256(payload) != SAMPLE_SHA256:
        raise ValueError('示例文件与固定版本不符，未生成候选目录')
    return payload


def stage(root: Path, *, source: bool = False) -> Path:
    payload = sample_payload(root)
    archives = {f'data/{name}.full.xz': digest for name, digest in FULL_ARCHIVES.items()}
    staging = root / 'data/staging'
    staging.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=staging) as tmp:
        candidate = Path(tmp) / 'LexAtlas'
        paths = SOURCE_FILES if source else FILES
        for name in (*paths, *archives):
            original = root / name
            if original.resolve() != root.resolve() / name or not original.is_file():
                raise ValueError(f'发行文件缺失或不是原文件：{name}')
            target = candidate / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
            if name in archives:
                with target.open('rb') as archive:
                    verify_archive(archive, target.name, archives[name])
        (candidate / 'data/demo.json').write_text(payload, encoding='utf-8', newline='\n')
        output = Path(mkdtemp(prefix='source-' if source else 'demo-', dir=staging)) / 'LexAtlas'
        candidate.rename(output)
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', action='store_true', help='附带公开测试和打包脚本')
    try:
        print(stage(ROOT, source=parser.parse_args().source))
    except (OSError, ValueError, sqlite3.Error) as exc:
        sys.exit(f'候选包生成失败：{exc}')
