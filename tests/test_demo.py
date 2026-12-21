from html import unescape
import hashlib
import json
import lzma
import os
import re
import shlex
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import install_demo
import stage_demo


class DemoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / '独立 目录'
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)

    def full_archives(self):
        expected = {}
        for name in ('pilot', 'cases'):
            archive = lzma.compress(name.encode())
            (self.data / f'{name}.full.xz').write_bytes(archive)
            expected[name] = hashlib.sha256(archive).hexdigest()
        patcher = patch.dict(install_demo.FULL_ARCHIVES, expected, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return {f'data/{name}.full.xz' for name in expected}

    def test_full_install_restores_both_databases_without_touching_existing_files(self):
        self.full_archives()
        pilot, cases = install_demo.install_full(self.data)
        self.assertEqual(pilot.read_bytes(), b'pilot')
        self.assertEqual(cases.read_bytes(), b'cases')
        with self.assertRaises(FileExistsError):
            install_demo.install_full(self.data)
        self.assertEqual(cases.read_bytes(), b'cases')

    def test_missing_or_invalid_full_archive_never_installs_partial_or_sample_data(self):
        self.full_archives()
        shutil.copyfile(ROOT / 'data/demo.json', self.data / 'demo.json')
        archive = self.data / 'cases.full.xz'
        archive.unlink()
        with self.assertRaises(FileNotFoundError):
            install_demo.install_full(self.data)
        archive.write_bytes(b'wrong bytes')
        with self.assertRaisesRegex(ValueError, 'cases.full.xz'):
            install_demo.install_full(self.data)
        self.assertFalse(list(self.data.glob('*.sqlite')))

    def test_corrupt_sample_does_not_create_a_database(self):
        (self.data / 'demo.json').write_text('{"cases": []}', encoding='utf-8')
        with self.assertRaises(ValueError):
            install_demo.install(self.data)
        self.assertEqual(list(self.data.iterdir()), [self.data / 'demo.json'])

    def test_existing_libraries_archives_and_journals_are_never_reused(self):
        (self.data / 'demo.json').write_text('{}', encoding='utf-8')
        with patch.object(install_demo, 'SAMPLE_SHA256', install_demo.sha256('{}')):
            for name in ('pilot.sqlite', 'cases.sqlite', 'cases.sqlite.xz', 'pilot.sqlite-wal'):
                with self.subTest(name=name):
                    path = self.data / name
                    path.write_bytes(b'untouched')
                    with self.assertRaises(FileExistsError):
                        install_demo.install(self.data)
                    self.assertEqual(path.read_bytes(), b'untouched')
                    path.unlink()

    def test_missing_source_does_not_create_staging_or_a_library(self):
        with self.assertRaises(sqlite3.Error):
            stage_demo.stage(self.root)
        self.assertFalse(list(self.data.iterdir()))

    def test_only_selected_files_are_staged(self):
        for name in stage_demo.FILES:
            target = self.root / name
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(ROOT / name, target)
        for name in ('.git/config', 'data/cases.sqlite.xz', 'data/preview/cases.sqlite',
                     'app/private.py', 'skill/statute-compare/wiki/_index.md', '.env', 'docs/internal.md'):
            target = self.root / name
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(b'private-placeholder')
        archives = self.full_archives()
        with patch.object(stage_demo, 'extract', return_value='{}'):
            candidate = stage_demo.stage(self.root)
        names = {p.relative_to(candidate).as_posix() for p in candidate.rglob('*') if p.is_file()}
        self.assertEqual(names, set(stage_demo.FILES) | archives | {'data/demo.json'})
        self.assertEqual({n for n in names if n.startswith('data/')}, archives | {'data/README.md', 'data/demo.json'})
        for path in archives:
            self.assertEqual((candidate / path).read_bytes(), (self.root / path).read_bytes())
        self.assertFalse(any(n.startswith(('.git/', 'skill/statute-compare/wiki/')) for n in names))
        self.assertTrue({'LICENSE', 'LICENSE-DATA', 'SOURCES.md', 'LIMITATIONS.md'} <= names)

    def test_readme_links_and_screenshots_ship_in_both_packages(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        chinese_demo = readme.split('## 演示视频\n', 1)[1].split('\n## ', 1)[0]
        english_demo = readme.split('### Demo video\n', 1)[1].split('\n### ', 1)[0]
        attachment = r'\n\nhttps://github\.com/user-attachments/assets/([0-9a-f-]{36})\n\n'
        self.assertEqual(re.findall(attachment, chinese_demo), ['a3627e80-8296-45c1-a1fb-49e7376cdea1'])
        self.assertEqual(re.findall(attachment, english_demo), ['f15e437d-9b1b-4c66-9919-c8cb73f1e73a'])
        links = re.findall(r'\]\(([^)]+)\)', readme)
        for link in links:
            if link.startswith(('https://', 'http://', 'mailto:', '#')):
                continue
            path = link.partition('#')[0].partition('?')[0]
            with self.subTest(path=path):
                self.assertIn(path, stage_demo.FILES)
                self.assertTrue((ROOT / path).is_file())
        images = set(re.findall(r'!\[[^\]]*\]\(([^)]+)\)', readme))
        self.assertTrue(images)
        self.assertLessEqual(images, {p for p in stage_demo.FILES if p.startswith('docs/screenshots/')})
        videos = {link.partition('?')[0] for link in links if link.partition('?')[0].endswith('.mp4')}
        self.assertEqual(videos, {p for p in stage_demo.FILES if p.endswith('.mp4')})

    def test_readme_language_panels_share_one_page_and_default_to_chinese(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        links = '[中文](#user-content-chinese-readme) · [English](#user-content-english-readme)'
        chinese = '<details name="readme-language" open>\n<summary>中文</summary>\n\n<a id="chinese-readme"></a>'
        english = '<details name="readme-language">\n<summary>English</summary>\n\n<a id="english-readme"></a>'
        self.assertLess(readme.index(links), readme.index(chinese))
        self.assertLess(readme.index(chinese), readme.index(english))
        self.assertNotIn('[English](README.en.md)', readme)
        english_content = readme.split(english, 1)[1]
        for asset in ('docs/screenshots/home.en.png', 'docs/screenshots/compare.en.png',
                      'docs/video/LexAtlas-demo.en-online.mp4', 'docs/video/LexAtlas-demo.en.srt'):
            self.assertIn(asset, english_content)
        self.assertIn('README.md#user-content-english-readme', (ROOT / 'README.en.md').read_text(encoding='utf-8'))
        video = ROOT / 'docs/video/LexAtlas-demo.en-online.mp4'
        self.assertTrue(0 < video.stat().st_size < 10_000_000)

    def test_video_variants_include_hd_and_under_10_mb_copy(self):
        hd = ROOT / 'docs/video/LexAtlas-demo-1080p.mp4'
        online = ROOT / 'docs/video/LexAtlas-demo-online.mp4'
        self.assertGreater(online.stat().st_size, 0)
        self.assertLess(online.stat().st_size, 10_000_000)
        self.assertGreater(hd.stat().st_size, online.stat().st_size)

    def test_source_package_includes_public_tests_but_not_private_files(self):
        for name in (*stage_demo.SOURCE_FILES, 'tests/private.py', 'tools/annotate/internal.py',
                     'data/cases.sqlite', '.git/config', '.env', 'data/preview/pilot.sqlite'):
            target = self.root / name
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_text('placeholder', encoding='utf-8')
        bundled = self.data / 'demo.json'
        bundled.write_text('{}', encoding='utf-8')
        with self.assertRaises(ValueError):
            stage_demo.stage(self.root, source=True)
        with patch.object(stage_demo, 'SAMPLE_SHA256', install_demo.sha256('{}')):
            with self.assertRaisesRegex(ValueError, 'pilot.full.xz'):
                stage_demo.stage(self.root, source=True)
            archives = self.full_archives()
            candidate = stage_demo.stage(self.root, source=True)
        names = {p.relative_to(candidate).as_posix() for p in candidate.rglob('*') if p.is_file()}
        self.assertEqual(names, set(stage_demo.SOURCE_FILES) | archives | {'data/demo.json'})
        self.assertTrue({'tests/test_demo.py', 'tests/test_query.py', 'tests/test_map.js'} <= names)
        self.assertEqual({n for n in names if n.startswith('data/')}, archives | {'data/README.md', 'data/demo.json'})

    @unittest.skipUnless((ROOT / 'data/preview/pilot.sqlite').is_file() or (ROOT / 'data/demo.json').is_file(),
                         '需要开发预览库或固定示例')
    def test_clean_install_and_real_skill(self):
        source = ROOT / 'data/preview/pilot.sqlite'
        payload = stage_demo.sample_payload(ROOT)
        sample = json.loads(payload)
        self.assertEqual(set(sample), {'instrument', 'question', 'provision'})
        self.assertEqual(len(sample['provision']), 9)
        self.assertNotIn(str(ROOT), payload)
        if not (ROOT / 'data/demo.json').is_file():
            with patch.object(stage_demo, 'SELECTION', {**stage_demo.SELECTION, 'question': ('id', ('q5',))}):
                with self.assertRaises(ValueError):
                    stage_demo.extract(source)
        for name in stage_demo.FILES:
            target = self.root / name
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(ROOT / name, target)
        (self.data / 'demo.json').write_text(payload, encoding='utf-8')
        env = dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
        for key in ('LAW_GRAPH_DB', 'LAW_GRAPH_CASES', 'PYTHONPATH'):
            env.pop(key, None)

        def run(*args, bundle=None):
            proc = subprocess.run([sys.executable, '-B', *args], cwd=self.root, env=env, timeout=30,
                                  input=json.dumps(bundle) if bundle else None, encoding='utf-8', capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout

        run('tools/install_demo.py', '--sample')
        with closing(sqlite3.connect((self.data / 'pilot.sqlite').as_uri() + '?mode=ro', uri=True)) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertFalse(tables & {'cases', 'case_provision', 'research_case_quality', 'research_summary', 'research_run'})
            self.assertEqual(conn.execute('SELECT status,count(*) FROM finding GROUP BY status').fetchall(), [('draft', 8)])
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        scripts = 'skill/statute-compare/scripts/'
        for qid in ('q5', 'q15', 'q29'):
            result = json.loads(run(scripts + 'query.py', '--id', qid, '--side', 'cn', '--side', 'vn'))
            self.assertEqual({hit['jurisdiction'] for hit in result['hits']}, {'cn', 'vn'})
            self.assertIsNone(result['catalog'])
        question = '中国和越南的有限责任公司股东对公司债务承担什么责任？'
        guide = run('-c', 'from app.agent_guide import guide_body; print(guide_body())')

        def guide_args(key):
            snippet = re.search(fr'<code id="{key}">(.*?)</code>', guide, re.S)[1]
            parts = shlex.split(unescape(snippet).replace('\\\n', ' '))
            self.assertEqual(parts[1], scripts + 'retrieve.py')
            return parts[1:]

        for key in ('powershell', 'catalog-example'):
            page = json.loads(run(*guide_args(key)))
            self.assertEqual(page['questions'][0]['id'], 'q29')
        page = json.loads(run(*guide_args('search-example')))
        self.assertEqual(page['request']['question'], question)
        self.assertEqual({hit['provision_id'] for hit in page['hits']}, {'cn-company-4', 'vn-enterprise-46'})
        run(scripts + 'build_wiki.py')
        result = json.loads(run(scripts + 'query.py', '--id', 'q29', '--side', 'cn', '--side', 'vn'))
        index = self.root / result['catalog']
        catalog = json.loads(run(scripts + 'retrieve.py', 'catalog', '--question', question))
        self.assertEqual({p.stem for p in (index.parent / 'questions').glob('*.md')},
                         {q['id'] for q in catalog['questions']})
        self.assertIn('3 道在用问题', index.read_text(encoding='utf-8'))
        self.assertNotIn('preview', index.read_text(encoding='utf-8'))
        get_args = guide_args('get-example')
        self.assertEqual(get_args[-2:], ['>', 'query.json'])
        for pid in ('cn-company-4', 'vn-enterprise-46'):
            result = json.loads(run(*(pid if arg == '命中的条文ID' else arg for arg in get_args[:-2])))
            self.assertEqual(result['request']['question'], question)
            self.assertEqual(result['request']['company_type'], '有限责任公司')
            claim = {key: result['hits'][0][key] for key in ('provision_id', 'quote', 'quote_start', 'quote_end', 'body_sha256')}
            check = json.loads(run(scripts + 'check.py', '--bundle', '-', '--format', 'json',
                                   bundle={'query': result, 'claims': [claim]}))
            self.assertEqual(check['outcome'], 'passed')
            self.assertFalse(check['assurance']['publishable'])
        self.assertFalse((self.data / 'cases.sqlite').exists())
