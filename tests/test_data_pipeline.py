"""离线交接工具回归测试；只写 TemporaryDirectory 内的小 SQLite/JSONL。"""
from contextlib import contextmanager
import copy
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import common  # noqa: E402
import data_pipeline as pipeline  # noqa: E402


@contextmanager
def temporary_db(path):
    conn = sqlite3.connect(path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "source.sqlite"
        self.staging = self.root / "annotations.sqlite"
        self.input = self.root / "input.jsonl"
        self.body = "😀公司应登记。\n😀公司应登记。\n条件：经许可。例外：紧急。"
        self.quote = "😀公司应登记。"
        self.second = self.body.index(self.quote, 1)
        with temporary_db(self.source) as conn:
            conn.executescript(common.SCHEMA)
            for iid, jurisdiction in (("vn-law", "vn"), ("cn-law", "cn")):
                conn.execute("INSERT INTO instrument VALUES (?,?,?,?,?,?,?,?,?)",
                             (iid, jurisdiction, "原文法规", "vi" if jurisdiction == "vn" else "zh",
                              "/home/original/laws", "法律", "现行工作文本", "/home/original/README.md", "无历史版本"))
            for qid in ("q5", "q15", "q17", "q21", "q8", "q99"):
                conn.execute("INSERT INTO question VALUES (?,?,?,?,?,?)", (qid, "问题", "[]", "[]", "[]", "[]"))
            for i in range(1, 9):
                pid = f"vn-law-{i}"
                self.add_provision(conn, pid, "vn-law", self.body)
                conn.execute("INSERT INTO candidate VALUES (?,?,?,?,?)", ("q5", pid, "vn", 10, i))
            self.add_provision(conn, "vn-outside", "vn-law", self.body)
            self.add_provision(conn, "cn-law-1", "cn-law", self.body)
            conn.execute("INSERT INTO candidate VALUES (?,?,?,?,?)", ("q5", "cn-law-1", "cn", 10, 1))
            conn.execute("INSERT INTO candidate VALUES (?,?,?,?,?)", ("q99", "vn-outside", "vn", 10, 1))
            conn.execute("INSERT INTO finding (id,question_id,jurisdiction,provision_id,quote,quote_start,quote_end,status) VALUES (1,'q5','vn','vn-law-1',?,?,?,'draft')",
                         (self.quote, self.second, self.second + len(self.quote)))
            conn.execute("INSERT INTO digest VALUES (?,?,?,?,?,?)",
                         ("vn-law-1", self.quote, 1, 1 + len(self.quote), "草稿说明", "draft"))
            conn.execute("INSERT INTO digest VALUES (?,?,?,?,?,?)",
                         ("cn-law-1", "条件：经许可。", 0, 7, "草稿说明", "draft"))
            conn.execute("INSERT INTO edge VALUES (1,'vn-law','vn-law-1','contains','','resolved')")
            conn.execute("INSERT INTO edge VALUES (2,'vn-law-1',NULL,'cites','未解析','unresolved')")
            conn.execute("INSERT INTO edge VALUES (3,'nonexistent','also-missing','cites','','resolved')")
            conn.execute("INSERT INTO gap VALUES ('q5','vn','partial')")
        self.original = self.source.read_bytes()

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def add_provision(conn, pid, iid, body):
        conn.execute("INSERT INTO provision VALUES (?,?,?,?,?,?,?,?)",
                     (pid, iid, 1, "第一条", "第一章/第一条", "", body, common.sha256(body)))

    def record(self, pid="vn-law-1"):
        field = lambda value: {"value": value, "evidence": [0]}
        return {"schema_version": 1, "provision_id": pid, "body_sha256": common.sha256(self.body),
                "units": [{"kind": "rule", "subject": field("公司"), "action": field("登记"),
                           "modality": field("obligation"), "conditions": [], "exceptions": [], "consequence": None,
                           "evidence": [{"quote": self.quote, "start": self.second, "end": self.second + len(self.quote)}]}]}

    def write_records(self, records):
        self.input.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")

    def import_records(self, records, **kwargs):
        self.write_records(records)
        return pipeline.import_jsonl(self.input, source=self.source, staging=self.staging, **kwargs)

    def assert_source_untouched(self):
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertFalse(Path(str(self.source) + "-journal").exists())
        self.assertFalse(Path(str(self.source) + "-wal").exists())

    def assert_invalid(self, record):
        self.write_records([record])
        with self.assertRaises(pipeline.PipelineError):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertFalse(self.staging.exists())
        self.assert_source_untouched()

    def test_default_export_is_small_task_batch(self):
        records = pipeline.export_records(self.source)
        self.assertEqual(len(records), pipeline.DEFAULT_LIMIT)
        self.assertEqual([r["provision_id"] for r in records], [f"vn-law-{i}" for i in range(1, 6)])
        record = records[0]
        self.assertEqual(record["body"], self.body)
        self.assertEqual(record["body_sha256"], common.sha256(self.body))
        self.assertEqual(record["candidate_status"], "draft")
        self.assertEqual(record["version"]["version_review"], "pending")
        self.assertIsNone(record["version"]["effective_date"])
        self.assertIsNone(record["version"]["source_observed_at"])
        self.assertEqual(record["source_metadata"]["instrument"]["limitation"], "无历史版本")
        finding = next(e for e in record["evidence"] if e["origin"] == "finding")
        self.assertTrue(finding["span_valid"])  # Correct second occurrence is valid.
        self.assertEqual(finding["start"], self.second)
        self.assertFalse(next(e for e in record["evidence"] if e["origin"] == "digest")["span_valid"])
        self.assert_source_untouched()
        self.assertFalse(self.staging.exists())

    def test_export_selectors_and_boundaries(self):
        self.assertEqual(pipeline.export_records(self.source, ids=["cn-law-1"])[0]["provision_id"], "cn-law-1")
        self.assertEqual(len(pipeline.export_records(self.source, instrument="vn-law", limit=2)), 2)
        self.assertEqual(len(pipeline.export_records(self.source, ids=["vn-law-1", "vn-law-1"])), 1)
        for kwargs in ({"limit": 0}, {"limit": True}, {"limit": 101}, {"ids": []},
                       {"ids": ["missing"]}, {"instrument": "missing"},
                       {"ids": ["vn-law-1"], "instrument": "cn-law"},
                       {"ids": ["vn-law-1", "vn-law-2"], "limit": 1}, {"ids": "vn-law-1"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(pipeline.PipelineError):
                pipeline.export_records(self.source, **kwargs)
        self.assert_source_untouched()

    def test_default_export_does_not_fall_back_to_corpus(self):
        with temporary_db(self.source) as conn:
            conn.execute("DELETE FROM candidate")
            conn.execute("DELETE FROM finding")
        self.assertEqual(pipeline.export_records(self.source), [])
        self.assertEqual(len(pipeline.export_records(self.source, instrument="cn-law")), 1)

    def test_export_missing_task_tables_is_empty(self):
        with temporary_db(self.source) as conn:
            conn.execute("DROP TABLE candidate")
            conn.execute("DROP TABLE finding")
        self.assertEqual(pipeline.export_records(self.source), [])

    def test_audit_all_read_only_and_status_not_review(self):
        report = pipeline.audit_source(self.source, sample_limit=1)
        self.assertTrue(report["read_only"])
        self.assertEqual(report["hashes"]["checked"], 10)
        self.assertEqual(report["hashes"]["mismatch"], 0)
        self.assertEqual(report["offsets"]["finding"]["valid"], 1)
        self.assertEqual(report["offsets"]["digest"]["invalid"], 2)
        self.assertEqual(report["offsets"]["digest"]["found_elsewhere"], 2)
        self.assertEqual(len(report["offsets"]["digest"]["samples"]), 1)
        self.assertEqual(report["orphan_references"]["edge.src_id"]["dangling"], 1)
        self.assertEqual(report["orphan_references"]["edge.dst_id"]["null"], 1)
        self.assertEqual(report["orphan_references"]["edge.dst_id"]["dangling"], 1)
        self.assertEqual(report["statuses"]["digest"], {"draft": 2})
        self.assertEqual(report["gap_finding_overlap"], 1)
        self.assertEqual(report["version_missing_fields"]["effective_date"], {"column_present": False, "missing": 2})
        self.assertEqual(report["in_force_source_kinds"]["local_path"], 2)
        self.assert_source_untouched()
        self.assertFalse(self.staging.exists())

    def test_polymorphic_job_targets_not_false_orphans(self):
        with temporary_db(self.source) as conn:
            conn.execute("INSERT INTO job VALUES ('q5','vn','done','', '2026-12-07')")
            conn.execute("INSERT INTO job VALUES ('vn-law-1','sweep','done','', '2026-12-07')")
            conn.execute("INSERT INTO job VALUES ('finish-meta','reset_compare','done','', '2026-12-07')")
        report = pipeline.audit_source(self.source)
        self.assertNotIn("job.question_id", report["orphan_references"])
        self.assertEqual(report["job_targets"]["question"], 1)
        self.assertEqual(report["job_targets"]["provision"], 1)
        self.assertEqual(report["job_targets"]["other_work_labels"], 1)

    def test_unicode_percent_space_and_hash_source_path(self):
        special = self.root / "法条 %_# 库.sqlite"
        special.write_bytes(self.source.read_bytes())
        self.assertEqual(len(pipeline.export_records(special)), pipeline.DEFAULT_LIMIT)
        self.assertEqual(pipeline.audit_source(special)["hashes"]["mismatch"], 0)
        self.write_records([self.record()])
        special_staging = self.root / "暂存 %_# 库.sqlite"
        self.assertEqual(pipeline.import_jsonl(self.input, source=special, staging=special_staging)["inserted"], 1)
        self.assertEqual(pipeline.inspect_staging(special_staging, source=special)["candidates"][0]["source_state"], "unchanged")
        self.assertEqual(special.read_bytes(), self.original)
        self.assert_source_untouched()

    def test_audit_dirty_hashes_and_orphans(self):
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE provision SET body_sha256='' WHERE id='vn-law-2'")
            conn.execute("UPDATE provision SET body_sha256=? WHERE id='vn-law-3'", ("0" * 64,))
            conn.execute("INSERT INTO candidate VALUES ('missing','missing','vn',1,1)")
            conn.execute("INSERT INTO digest VALUES ('missing','x',0,1,'','draft')")
            conn.execute("INSERT INTO comparison (question_id,finding_ids,status) VALUES ('q15','[1,999]','draft')")
            conn.execute("INSERT INTO comparison (question_id,finding_ids,status) VALUES ('q17','wrong','draft')")
        report = pipeline.audit_source(self.source)
        self.assertEqual(report["hashes"]["mismatch"], 2)
        self.assertEqual(report["hashes"]["missing_hash"], 1)
        self.assertEqual(report["orphan_references"]["candidate.provision_id"]["dangling"], 1)
        self.assertEqual(report["orphan_references"]["candidate.question_id"]["dangling"], 1)
        self.assertEqual(report["offsets"]["digest"]["orphan"], 1)
        self.assertEqual(report["orphan_references"]["comparison.finding_ids"], {"dangling": 1, "invalid_json": 1})

    def test_repair_plan_ambiguity_and_unique_no_write(self):
        result = pipeline.repair_offsets(self.source)
        self.assertEqual(result["invalid_count"], 2)
        self.assertFalse(result["executed"])
        plans = {p["provision_id"]: p for p in result["plans"]}
        ambiguous = plans["vn-law-1"]
        self.assertEqual(ambiguous["state"], "ambiguous")
        self.assertEqual(len(ambiguous["candidate_spans"]), 2)
        self.assertIsNone(ambiguous["proposed_span"])
        unique = plans["cn-law-1"]
        self.assertEqual(unique["state"], "unique_match")
        self.assertEqual(self.body[unique["proposed_span"]["start"]:unique["proposed_span"]["end"]], "条件：经许可。")
        self.assertTrue(unique["requires_review"])
        limited = pipeline.repair_offsets(self.source, limit=1)
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["invalid_count"], 2)
        self.assert_source_untouched()

    def test_repair_does_not_propose_against_corrupt_source_hash(self):
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE provision SET body_sha256=? WHERE id='cn-law-1'", ("0" * 64,))
        result = pipeline.repair_offsets(self.source)
        plan = next(p for p in result["plans"] if p["provision_id"] == "cn-law-1")
        self.assertEqual(plan["state"], "source_hash_invalid")
        self.assertFalse(plan["hash_valid"])
        self.assertIsNone(plan["proposed_span"])
        self.assertFalse(result["executed"])

    def test_repair_overlapping_matches_capped(self):
        spans, truncated = pipeline._occurrences("aaaa", "aa")
        self.assertEqual([s["start"] for s in spans], [0, 1, 2])
        self.assertFalse(truncated)
        spans, truncated = pipeline._occurrences("a" * 100, "a")
        self.assertEqual(len(spans), pipeline.MAX_EVIDENCE)
        self.assertTrue(truncated)

    def test_repair_orphan_empty_and_no_match(self):
        with temporary_db(self.source) as conn:
            conn.execute("INSERT INTO digest VALUES ('missing','x',0,1,'','draft')")
            conn.execute("UPDATE digest SET quote='' WHERE provision_id='vn-law-1'")
            conn.execute("UPDATE digest SET quote='不在正文' WHERE provision_id='cn-law-1'")
        states = {p["provision_id"]: p["state"] for p in pipeline.repair_offsets(self.source)["plans"]}
        self.assertEqual(states, {"missing": "orphan", "cn-law-1": "not_found_or_empty", "vn-law-1": "not_found_or_empty"})

    def test_import_second_unicode_span_and_review_separation(self):
        result = self.import_records([self.record()])
        self.assertEqual(result["inserted"], 1)
        self.assertEqual(result["duplicates"], 0)
        self.assertEqual(result["candidate_status"], "draft")
        inspection = pipeline.inspect_staging(self.staging, source=self.source)
        self.assertEqual(inspection["total_candidates"], 1)
        candidate = inspection["candidates"][0]
        self.assertEqual(candidate["status"], "draft")
        self.assertEqual(candidate["source_state"], "unchanged")
        reviews = {r["dimension"]: r for r in candidate["reviews"]}
        self.assertEqual(reviews["text_integrity"]["result"], "passed")
        for name in ("semantic", "applicability", "version", "translation"):
            self.assertEqual(reviews[name]["result"], "pending")
            self.assertIsNone(reviews[name]["reviewer"])
            self.assertIsNone(reviews[name]["reviewed_at"])
        self.assertIsNone(candidate["version"]["source_observed_at"])
        with temporary_db(self.staging) as conn:
            self.assertEqual(conn.execute("SELECT body FROM source_snapshot").fetchone()[0], self.body)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE annotation_candidate SET status='accepted'")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE annotation_review SET result='passed' WHERE dimension='semantic'")
        self.assert_source_untouched()

    def test_each_field_uses_individual_valid_evidence(self):
        record = self.record()
        unit = record["units"][0]
        condition = "条件：经许可。"
        exception = "例外：紧急。"
        for quote in (condition, exception):
            start = self.body.index(quote)
            unit["evidence"].append({"quote": quote, "start": start, "end": start + len(quote)})
        unit["conditions"] = [{"value": "经许可", "evidence": [1]}]
        unit["exceptions"] = [{"value": "紧急情况", "evidence": [2]}]
        unit["consequence"] = {"value": "候选后果仍需审校", "evidence": [0]}
        self.assertEqual(self.import_records([record])["inserted"], 1)

    def test_semantic_nonsense_remains_pending(self):
        record = self.record()
        record["units"][0]["action"]["value"] = "月亮由纸张折成"
        self.import_records([record])
        candidate = pipeline.inspect_staging(self.staging, source=self.source)["candidates"][0]
        self.assertEqual(next(r for r in candidate["reviews"] if r["dimension"] == "semantic")["result"], "pending")
        self.assertEqual(candidate["status"], "draft")

    def test_idempotent_content_and_no_review_overwrite(self):
        record = self.record()
        first = self.import_records([record, record])
        self.assertEqual((first["inserted"], first["duplicates"]), (1, 1))
        with temporary_db(self.staging) as conn:
            conn.execute("UPDATE annotation_review SET reason='保留独立复核备注' WHERE dimension='semantic'")
        # JSON key order and formatting do not affect content identity.
        reordered = {key: record[key] for key in reversed(record)}
        second = self.import_records([reordered])
        self.assertEqual((second["inserted"], second["duplicates"]), (0, 1))
        self.assertEqual(first["content_ids"], second["content_ids"])
        with temporary_db(self.staging) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_snapshot").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM annotation_review").fetchone()[0], 5)
            self.assertEqual(conn.execute("SELECT reason FROM annotation_review WHERE dimension='semantic'").fetchone()[0], "保留独立复核备注")

    def test_independent_candidates_do_not_merge_or_overwrite(self):
        a = self.record()
        b = copy.deepcopy(a)
        b["units"][0]["action"]["value"] = "另一抽取器的登记说明"
        self.assertEqual(self.import_records([a, b])["inserted"], 2)
        inspection = pipeline.inspect_staging(self.staging, source=self.source)
        self.assertEqual(inspection["total_candidates"], 2)
        self.assertEqual(inspection["total_snapshots"], 1)
        self.assertEqual(len({c["content_id"] for c in inspection["candidates"]}), 2)
        self.assert_source_untouched()

    def test_batch_validation_is_atomic_new_and_existing(self):
        good = self.record()
        bad = self.record("missing")
        self.write_records([good, bad])
        with self.assertRaises(pipeline.PipelineError):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertFalse(self.staging.exists())
        self.import_records([good])
        before = self.staging.read_bytes()
        different = copy.deepcopy(good)
        different["units"][0]["action"]["value"] = "另一个候选"
        self.write_records([different, bad])
        with self.assertRaises(pipeline.PipelineError):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertEqual(self.staging.read_bytes(), before)
        self.assert_source_untouched()

    def test_database_failure_rolls_back_whole_import(self):
        self.import_records([self.record()])
        with temporary_db(self.staging) as conn:
            conn.execute("CREATE TRIGGER reject_action BEFORE INSERT ON annotation_candidate WHEN instr(NEW.unit_json,'FAIL')>0 BEGIN SELECT RAISE(ABORT,'test failure'); END")
        good = self.record("vn-law-2")
        bad = self.record("vn-law-3")
        bad["units"][0]["action"]["value"] = "FAIL"
        self.write_records([good, bad])
        with self.assertRaises(sqlite3.IntegrityError):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        with temporary_db(self.staging) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM annotation_candidate").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_snapshot").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM annotation_review").fetchone()[0], 5)
        self.assert_source_untouched()

    def test_first_staging_initialization_failure_is_retryable(self):
        self.write_records([self.record()])
        before = set(self.root.iterdir())
        broken_schema = (*pipeline.STAGING_SCHEMA[:2], "CREATE TABLE")
        with mock.patch.object(pipeline, "STAGING_SCHEMA", broken_schema):
            with self.assertRaises(sqlite3.OperationalError):
                pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertFalse(self.staging.exists())
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertEqual(pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)["inserted"], 1)
        self.assert_source_untouched()

    def test_first_staging_connection_failure_cleans_temporary_file(self):
        self.write_records([self.record()])
        before = set(self.root.iterdir())
        connect = sqlite3.connect

        def fail_staging(*args, **kwargs):
            if "isolation_level" in kwargs:
                raise sqlite3.OperationalError("test connection failure")
            return connect(*args, **kwargs)

        with mock.patch.object(pipeline.sqlite3, "connect", side_effect=fail_staging):
            with self.assertRaisesRegex(sqlite3.OperationalError, "test connection failure"):
                pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertFalse(self.staging.exists())
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertEqual(pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)["inserted"], 1)
        self.assert_source_untouched()

    def test_first_staging_mid_batch_write_failure_is_retryable(self):
        self.write_records([self.record(), self.record("vn-law-2")])
        before = set(self.root.iterdir())
        connect = sqlite3.connect
        review_writes = []

        class FailingConnection(sqlite3.Connection):
            def execute(self, statement, parameters=()):
                if statement.startswith("INSERT INTO annotation_review"):
                    review_writes.append(parameters)
                    if len(review_writes) == 7:
                        raise sqlite3.OperationalError("test mid-batch failure")
                return super().execute(statement, parameters)

        with mock.patch.object(pipeline.sqlite3, "connect",
                               side_effect=lambda *a, **kw: connect(*a, **kw, factory=FailingConnection)):
            with self.assertRaisesRegex(sqlite3.OperationalError, "test mid-batch failure"):
                pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertEqual(len(review_writes), 7)
        self.assertFalse(self.staging.exists())
        self.assertEqual(set(self.root.iterdir()), before)
        result = pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertEqual((result["inserted"], result["duplicates"]), (2, 0))
        inspection = pipeline.inspect_staging(self.staging, source=self.source)
        self.assertEqual((inspection["total_candidates"], inspection["total_snapshots"]), (2, 2))
        self.assertTrue(all(len(c["reviews"]) == 5 for c in inspection["candidates"]))
        self.assert_source_untouched()

    def test_first_staging_publication_failure_is_retryable(self):
        self.write_records([self.record()])
        before = set(self.root.iterdir())
        with mock.patch.object(pipeline.os, "link", side_effect=OSError("test publication failure")):
            with self.assertRaisesRegex(OSError, "test publication failure"):
                pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertFalse(self.staging.exists())
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertEqual(pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)["inserted"], 1)
        self.assert_source_untouched()

    def test_concurrent_staging_publication_never_overwrites_target(self):
        self.write_records([self.record()])
        link = os.link
        targets = (b"", self.original, b"user-owned file")
        for number, contents in enumerate(targets):
            target = self.root / f"concurrent-{number}.sqlite"
            before = set(self.root.iterdir())

            def publish(temporary, destination):
                self.assertEqual(Path(temporary).parent.resolve(), target.parent.resolve())
                self.assertEqual(Path(destination), target.resolve())
                with pipeline._readonly(temporary) as conn:
                    pipeline._check_staging(conn)
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM annotation_candidate").fetchone()[0], 1)
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM annotation_review").fetchone()[0], 5)
                target.write_bytes(contents)
                return link(temporary, destination)

            with self.subTest(target=number), mock.patch.object(pipeline.os, "link", side_effect=publish):
                with self.assertRaises(FileExistsError):
                    pipeline.import_jsonl(self.input, source=self.source, staging=target)
            self.assertEqual(target.read_bytes(), contents)
            self.assertEqual(set(self.root.iterdir()), before | {target})
        self.assert_source_untouched()

    def test_concurrent_valid_staging_is_not_merged_during_publication(self):
        self.write_records([self.record()])
        link = os.link
        concurrent_bytes = []
        before = set(self.root.iterdir())

        def publish(temporary, destination):
            self.write_records([self.record("vn-law-2")])
            with mock.patch.object(pipeline.os, "link", new=link):
                pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
            concurrent_bytes.append(self.staging.read_bytes())
            return link(temporary, destination)

        with mock.patch.object(pipeline.os, "link", side_effect=publish):
            with self.assertRaises(FileExistsError):
                pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertEqual(self.staging.read_bytes(), concurrent_bytes[0])
        self.assertEqual(set(self.root.iterdir()), before | {self.staging})
        inspection = pipeline.inspect_staging(self.staging, source=self.source)
        self.assertEqual(inspection["total_candidates"], 1)
        self.assertEqual(inspection["candidates"][0]["provision_id"], "vn-law-2")
        self.assert_source_untouched()

    def test_stale_hash_rejected_and_new_snapshot_preserved(self):
        old = self.record()
        self.import_records([old])
        new_body = self.body + "新增文本。"
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE provision SET body=?,body_sha256=? WHERE id='vn-law-1'", (new_body, common.sha256(new_body)))
        self.write_records([old])
        with self.assertRaisesRegex(pipeline.PipelineError, "source_changed"):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertEqual(pipeline.inspect_staging(self.staging, source=self.source)["candidates"][0]["source_state"], "source_changed")
        new = copy.deepcopy(old)
        new["body_sha256"] = common.sha256(new_body)
        self.assertEqual(self.import_records([new])["inserted"], 1)
        inspection = pipeline.inspect_staging(self.staging, source=self.source)
        self.assertEqual(inspection["total_snapshots"], 2)
        self.assertEqual({c["source_state"] for c in inspection["candidates"]}, {"unchanged", "source_changed"})
        with temporary_db(self.staging) as conn:
            self.assertEqual({r[0] for r in conn.execute("SELECT body FROM source_snapshot")}, {self.body, new_body})

    def test_metadata_snapshot_pinning_detects_same_body_version_change(self):
        exported = pipeline.export_records(self.source, ids=["vn-law-1"])[0]
        old = self.record()
        old["source_snapshot_id"] = exported["source_snapshot_id"]
        self.import_records([old])
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE provision SET number_label='第二条' WHERE id='vn-law-1'")
            conn.execute("UPDATE instrument SET in_force_label='效力尚待核查' WHERE id='vn-law'")
        self.write_records([old])
        with self.assertRaisesRegex(pipeline.PipelineError, "source_changed"):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        new = self.record()
        new["source_snapshot_id"] = pipeline.export_records(self.source, ids=["vn-law-1"])[0]["source_snapshot_id"]
        self.assertEqual(self.import_records([new])["inserted"], 1)
        self.assertEqual(pipeline.inspect_staging(self.staging, source=self.source)["total_snapshots"], 2)

    def test_real_source_metadata_dates_are_retained_without_inference(self):
        with temporary_db(self.source) as conn:
            conn.execute("ALTER TABLE instrument ADD COLUMN effective_date TEXT")
            conn.execute("ALTER TABLE instrument ADD COLUMN source_observed_at TEXT")
            conn.execute("UPDATE instrument SET effective_date='2025-01-01',source_observed_at='2026-12-07' WHERE id='vn-law'")
        record = pipeline.export_records(self.source, ids=["vn-law-1"])[0]
        self.assertEqual(record["version"]["effective_date"], "2025-01-01")
        self.assertEqual(record["version"]["source_observed_at"], "2026-12-07")
        report = pipeline.audit_source(self.source)
        self.assertEqual(report["version_missing_fields"]["effective_date"], {"column_present": True, "missing": 1})

    def test_input_hash_forgery_and_corrupt_source_hash_rejected(self):
        record = self.record()
        record["body_sha256"] = "0" * 64
        self.assert_invalid(record)
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE provision SET body_sha256=? WHERE id='vn-law-1'", ("0" * 64,))
        self.write_records([self.record()])
        with self.assertRaisesRegex(pipeline.PipelineError, "源库 body_sha256"):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        with self.assertRaises(pipeline.PipelineError):
            pipeline.export_records(self.source, ids=["vn-law-1"])
        self.assertFalse(self.staging.exists())

    def test_schema_and_type_errors(self):
        mutations = [
            lambda r: r.update(schema_version=2), lambda r: r.update(schema_version=True),
            lambda r: r.update(schema_version=1.0), lambda r: r.update(provision_id=""),
            lambda r: r.update(provision_id="missing"), lambda r: r.update(body_sha256="ABC"),
            lambda r: r.update(units=[]), lambda r: r.update(units={}),
            lambda r: r.update(source_snapshot_id=None),
            lambda r: r["units"][0].update(kind="unknown"),
            lambda r: r["units"][0].update(kind=[]),
            lambda r: r["units"][0]["modality"].update(value="accepted"),
            lambda r: r["units"][0].update(modality="obligation"),
            lambda r: r["units"][0].update(subject="公司"),
            lambda r: r["units"][0]["action"].update(value=" "),
            lambda r: r["units"][0].update(conditions=None),
            lambda r: r["units"][0].update(exceptions="紧急"),
            lambda r: r["units"][0].update(consequence="处罚"),
            lambda r: r["units"][0].update(evidence=[]),
        ]
        for n, mutate in enumerate(mutations):
            record = self.record()
            mutate(record)
            with self.subTest(n=n):
                self.assert_invalid(record)

    def test_unknown_or_accepted_fields_rejected_at_every_level(self):
        for location in ("record", "unit", "field", "evidence"):
            record = self.record()
            target = {"record": record, "unit": record["units"][0], "field": record["units"][0]["subject"],
                      "evidence": record["units"][0]["evidence"][0]}[location]
            target["status"] = "accepted"
            with self.subTest(location=location):
                self.assert_invalid(record)
        for field in ("schema_version", "provision_id", "body_sha256", "units"):
            record = self.record()
            del record[field]
            with self.subTest(field=field):
                self.assert_invalid(record)
        record = self.record()
        record["source_metadata"] = {"jurisdiction": "forged", "review": "accepted"}
        self.assert_invalid(record)

    def test_per_field_evidence_mandatory(self):
        for name in ("subject", "action", "modality", "conditions", "exceptions", "consequence"):
            for refs in ([], [-1], [1], [True], [0.0], ["0"], [0, 0]):
                record = self.record()
                field = {"value": "obligation" if name == "modality" else "待审说明", "evidence": refs}
                record["units"][0][name] = [field] if name in ("conditions", "exceptions") else field
                with self.subTest(name=name, refs=refs):
                    self.assert_invalid(record)
        record = self.record()
        del record["units"][0]["subject"]["evidence"]
        self.assert_invalid(record)

    def test_unicode_offsets_strict_and_no_normalization(self):
        changes = ({"start": True}, {"start": float(self.second)}, {"start": str(self.second)},
                   {"start": -1}, {"end": len(self.body) + 1}, {"end": self.second},
                   {"start": self.second + 1}, {"quote": self.quote + "。"}, {"quote": ""},
                   {"quote": self.quote.replace("😀", "")},
                   {"start": len(self.body[:self.second].encode("utf-8"))})
        for change in changes:
            record = self.record()
            record["units"][0]["evidence"][0].update(change)
            with self.subTest(change=change):
                self.assert_invalid(record)
        decomposed = "e\u0301"
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE provision SET body=?,body_sha256=? WHERE id='vn-law-1'", (decomposed, common.sha256(decomposed)))
        record = self.record()
        record["body_sha256"] = common.sha256(decomposed)
        record["units"][0]["evidence"] = [{"quote": "é", "start": 0, "end": 1}]
        self.write_records([record])
        with self.assertRaises(pipeline.PipelineError):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)

    def test_contract_size_limits(self):
        mutations = [
            lambda r: r.update(units=r["units"] * (pipeline.MAX_UNITS + 1)),
            lambda r: r["units"][0].update(evidence=r["units"][0]["evidence"] * (pipeline.MAX_EVIDENCE + 1)),
            lambda r: r["units"][0]["action"].update(value="字" * (pipeline.MAX_FIELD_CHARS + 1)),
            lambda r: r["units"][0]["evidence"][0].update(quote="字" * (pipeline.MAX_QUOTE_CHARS + 1)),
            lambda r: r["units"][0].update(conditions=[{"value": "条件", "evidence": [0]}] * (pipeline.MAX_ITEMS + 1)),
            lambda r: r["units"][0].update(exceptions=[{"value": "例外", "evidence": [0]}] * (pipeline.MAX_ITEMS + 1)),
        ]
        for n, mutate in enumerate(mutations):
            record = self.record()
            mutate(record)
            with self.subTest(n=n):
                self.assert_invalid(record)
        self.write_records([self.record()] * (pipeline.MAX_IMPORT_RECORDS + 1))
        with self.assertRaisesRegex(pipeline.PipelineError, "超过 50 行"):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertFalse(self.staging.exists())
        record = self.record()
        record["units"] *= pipeline.MAX_UNITS
        self.write_records([record] * 11)
        with self.assertRaisesRegex(pipeline.PipelineError, "超过 500 个单元"):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertFalse(self.staging.exists())

    def test_line_bytes_and_total_bytes_are_bounded(self):
        self.input.write_bytes(b" " * (pipeline.MAX_LINE_BYTES + 1))
        with self.assertRaisesRegex(pipeline.PipelineError, "字节超限"):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.write_records([self.record(), self.record()])
        with mock.patch.object(pipeline, "MAX_INPUT_BYTES", self.input.stat().st_size - 1):
            with self.assertRaisesRegex(pipeline.PipelineError, "字节超限"):
                pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertFalse(self.staging.exists())

    def test_malformed_json_empty_duplicate_and_invalid_unicode(self):
        cases = [b"", b"\n", b"{}\n\n", b"not-json", b"[]", b"null", b"\xff", b"\xef\xbb\xbf{}",
                 b'{"schema_version":1,"schema_version":1}', b'{"a":NaN}',
                 b'{"a":Infinity}', b"[" * 2000 + b"]" * 2000]
        for data in cases:
            self.input.write_bytes(data)
            with self.subTest(data=data[:40]), self.assertRaises(pipeline.PipelineError):
                pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
            self.assertFalse(self.staging.exists())
        for text in ("\ud800", "x\x00y"):
            record = self.record()
            record["units"][0]["action"]["value"] = text
            self.input.write_text(json.dumps(record) + "\n", encoding="utf-8")
            with self.assertRaises(pipeline.PipelineError):
                pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
            record = self.record()
            record["provision_id"] = text
            self.input.write_text(json.dumps(record) + "\n", encoding="utf-8")
            with self.assertRaises(pipeline.PipelineError):
                pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assert_source_untouched()

    def test_oversized_body_never_truncated(self):
        body = "长" * (pipeline.MAX_BODY_CHARS + 1)
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE provision SET body=?,body_sha256=? WHERE id='vn-law-1'", (body, common.sha256(body)))
        with self.assertRaisesRegex(pipeline.PipelineError, "划分原文范围"):
            pipeline.export_records(self.source, ids=["vn-law-1"])
        record = self.record()
        record["body_sha256"] = common.sha256(body)
        self.write_records([record])
        with self.assertRaises(pipeline.PipelineError):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertFalse(self.staging.exists())
        self.assertEqual(pipeline.audit_source(self.source)["hashes"]["mismatch"], 0)

    def test_staging_cannot_be_source_or_other_existing_db(self):
        self.write_records([self.record()])
        for path in (self.source, self.input):
            with self.subTest(path=path), self.assertRaises(pipeline.PipelineError):
                pipeline.import_jsonl(self.input, source=self.source, staging=path)
        other = self.root / "other.sqlite"
        with temporary_db(other) as conn:
            conn.execute("CREATE TABLE do_not_touch (x)")
        before = other.read_bytes()
        with self.assertRaises(pipeline.PipelineError):
            pipeline.import_jsonl(self.input, source=self.source, staging=other)
        self.assertEqual(other.read_bytes(), before)
        with self.assertRaises(pipeline.PipelineError):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.root / "missing" / "stage.sqlite")
        self.assert_source_untouched()

    def test_existing_empty_staging_is_never_adopted_or_deleted(self):
        self.write_records([self.record()])
        self.staging.write_bytes(b"")
        before = set(self.root.iterdir())
        with self.assertRaisesRegex(pipeline.PipelineError, "不是本工具"):
            pipeline.import_jsonl(self.input, source=self.source, staging=self.staging)
        self.assertTrue(self.staging.exists())
        self.assertEqual(self.staging.read_bytes(), b"")
        self.assertEqual(set(self.root.iterdir()), before)
        self.assert_source_untouched()

    def test_missing_read_only_db_never_created(self):
        missing = self.root / "missing.sqlite"
        for operation in (lambda: pipeline.audit_source(missing), lambda: pipeline.export_records(missing),
                          lambda: pipeline.repair_offsets(missing),
                          lambda: pipeline.inspect_staging(missing, source=self.source)):
            with self.assertRaises(sqlite3.OperationalError):
                operation()
            self.assertFalse(missing.exists())
        self.assertFalse(self.staging.exists())

    def test_read_only_connection_cannot_write(self):
        with pipeline._readonly(self.source) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM provision")
        self.assert_source_untouched()

    def test_inspect_limits_filter_source_identity_and_no_mutation(self):
        self.import_records([self.record(), self.record("vn-law-2")])
        before = self.staging.read_bytes()
        result = pipeline.inspect_staging(self.staging, source=self.source, ids=["vn-law-2"], limit=1)
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(result["candidates"][0]["provision_id"], "vn-law-2")
        self.assertEqual(result["total_candidates"], 2)
        duplicate_source = self.root / "other-source.sqlite"
        duplicate_source.write_bytes(self.source.read_bytes())
        result = pipeline.inspect_staging(self.staging, source=duplicate_source)
        self.assertTrue(all(c["source_state"] == "different_source" for c in result["candidates"]))
        for kwargs in ({"limit": 0}, {"ids": []}, {"ids": "vn-law-2"}):
            with self.assertRaises(pipeline.PipelineError):
                pipeline.inspect_staging(self.staging, source=self.source, **kwargs)
        self.assertEqual(self.staging.read_bytes(), before)
        self.assert_source_untouched()

    def test_schema_example_is_valid_for_corresponding_source(self):
        contract = pipeline.schema_contract()
        with temporary_db(self.source) as conn:
            self.add_provision(conn, "example-1", "vn-law", contract["example_body"])
        self.assertEqual(self.import_records([contract["example"]])["inserted"], 1)
        self.assertEqual(contract["kind"], list(pipeline.KINDS))
        self.assertEqual(contract["modality.value"], list(pipeline.MODALITIES))

    def test_cli_all_commands_and_help(self):
        parser = pipeline.build_parser()
        self.assertEqual(parser.parse_args(["--source", str(self.source), "audit"]).source, str(self.source))
        self.assertEqual(parser.parse_args(["audit", "--source", str(self.source)]).source, str(self.source))
        for name in ("audit", "export", "import", "inspect", "repair-offsets", "schema"):
            with self.subTest(help=name), mock.patch("sys.stdout", new=io.StringIO()):
                with self.assertRaises(SystemExit) as exit_code:
                    parser.parse_args([name, "--help"])
                self.assertEqual(exit_code.exception.code, 0)
        out, err = io.StringIO(), io.StringIO()
        code = pipeline.main(["export", "--source", str(self.source), "--ids", "vn-law-1,vn-law-2", "--limit", "2"], stdout=out, stderr=err)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(out.getvalue().splitlines()), 2)
        self.assertIn("😀", out.getvalue())
        self.assertEqual(json.loads(out.getvalue().splitlines()[0])["body"], self.body)
        self.write_records([self.record()])
        out, err = io.StringIO(), io.StringIO()
        code = pipeline.main(["import", str(self.input), "--source", str(self.source), "--staging", str(self.staging)], stdout=out, stderr=err)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["inserted"], 1)
        for command in (["audit"], ["repair-offsets"], ["inspect", "--staging", str(self.staging)], ["schema"]):
            out, err = io.StringIO(), io.StringIO()
            code = pipeline.main([*command, "--source", str(self.source)], stdout=out, stderr=err)
            self.assertEqual(code, 0, err.getvalue())
            self.assertIsInstance(json.loads(out.getvalue()), dict)
        self.assert_source_untouched()

    def test_cli_errors_use_stderr_and_no_partial_export(self):
        out, err = io.StringIO(), io.StringIO()
        code = pipeline.main(["export", "--source", str(self.source), "--ids", "vn-law-1", "missing"], stdout=out, stderr=err)
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(json.loads(err.getvalue())["status"], "error")
        out, err = io.StringIO(), io.StringIO()
        code = pipeline.main(["inspect", "--source", str(self.source), "--staging", str(self.staging)], stdout=out, stderr=err)
        self.assertEqual(code, 2)
        self.assertFalse(self.staging.exists())
        self.assert_source_untouched()

    def test_cli_does_not_reconfigure_injected_or_replaced_streams(self):
        for injected in (True, False):
            out, err = io.StringIO(), io.StringIO()
            out.reconfigure = mock.Mock(side_effect=AssertionError("injected stdout was reconfigured"))
            err.reconfigure = mock.Mock(side_effect=AssertionError("injected stderr was reconfigured"))
            with self.subTest(injected=injected), mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
                kwargs = {"stdout": out, "stderr": err} if injected else {}
                self.assertEqual(pipeline.main(["schema"], **kwargs), 0)
            self.assertEqual(json.loads(out.getvalue())["schema_version"], 1)
            self.assertEqual(err.getvalue(), "")
            out.reconfigure.assert_not_called()
            err.reconfigure.assert_not_called()

    def test_cli_cp1252_redirected_export_is_utf8_and_importable(self):
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "cp1252"}
        command = [sys.executable, "-B", str(Path(pipeline.__file__))]
        exported = self.root / "export.jsonl"
        with exported.open("wb") as out:
            result = subprocess.run([*command, "export", "--source", str(self.source), "--ids", "vn-law-1"],
                                    stdout=out, stderr=subprocess.PIPE, env=env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
        self.assertEqual(result.stderr, b"")
        self.assertIn(self.quote.encode("utf-8"), exported.read_bytes())
        exported_record = pipeline._read_jsonl(exported)[0]
        self.assertEqual(exported_record["body"], self.body)
        record = self.record(exported_record["provision_id"])
        record["body_sha256"] = exported_record["body_sha256"]
        record["source_snapshot_id"] = exported_record["source_snapshot_id"]
        record["units"][0]["action"]["value"] = "登记😀"
        record["units"][0]["evidence"] = [{"quote": exported_record["body"], "start": 0,
                                           "end": len(exported_record["body"])}]
        self.write_records([record])
        imported = subprocess.run([*command, "import", str(self.input), "--source", str(self.source),
                                   "--staging", str(self.staging)], capture_output=True, env=env, check=False)
        self.assertEqual(imported.returncode, 0, imported.stderr.decode("utf-8"))
        self.assertEqual(imported.stderr, b"")
        self.assertEqual(json.loads(imported.stdout.decode("utf-8"))["inserted"], 1)
        candidate = pipeline.inspect_staging(self.staging, source=self.source)["candidates"][0]
        self.assertEqual(candidate["unit"], record["units"][0])
        self.assert_source_untouched()

    def test_cli_cp1252_stderr_and_help_are_utf8(self):
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "cp1252"}
        command = [sys.executable, "-B", str(Path(pipeline.__file__))]
        result = subprocess.run([*command, "export", "--source", str(self.source), "--ids", "不存在😀"],
                                capture_output=True, env=env, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertIn("不存在😀".encode("utf-8"), result.stderr)
        self.assertEqual(json.loads(result.stderr.decode("utf-8"))["status"], "error")
        help_result = subprocess.run([*command, "--help"], capture_output=True, env=env, check=False)
        self.assertEqual(help_result.returncode, 0, help_result.stderr.decode("utf-8"))
        self.assertIn("离线数据交接".encode("utf-8"), help_result.stdout)
        self.assertEqual(help_result.stderr, b"")
        self.assertFalse(self.staging.exists())
        self.assert_source_untouched()

    def test_release_manifest_readonly_versions_schema_and_material_boundary(self):
        before = set(self.root.iterdir())
        result = pipeline.release_manifest(self.source)
        database = result["runtime"]["source"]
        self.assertEqual(database["sha256"], hashlib.sha256(self.original).hexdigest())
        self.assertIsNone(database["wal_sha256"])
        self.assertEqual(database["counts"]["provision"], 10)
        self.assertEqual(len(database["schema_fingerprint"]), 64)
        self.assertEqual(len(database["content_fingerprint"]), 64)
        columns = {col["name"] for col in database["tables"]["provision"]["columns"]}
        self.assertIn("number_label", columns)
        self.assertIn("body_sha256", columns)
        self.assertTrue(result["question_catalog_version"].startswith("questions-"))
        self.assertFalse(result["published"])
        self.assertFalse(result["new_package_written"])
        self.assertIsNone(result["runtime_match"])
        self.assertEqual(result["material_boundary"]["jurisdictions"], ["cn", "vn"])
        self.assertEqual(result["material_boundary"]["legal_version_validity"], "not_checked")
        self.assertEqual(result["material_boundary"]["cases"], "not_supplied")
        self.assertFalse(result["material_boundary"]["publishable"])
        again = pipeline.release_manifest(self.source)
        for key in ("source_release_id", "annotation_release_id", "question_catalog_version"):
            self.assertEqual(result[key], again[key])
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE question SET text='更改题库' WHERE id='q5'")
        updated = pipeline.release_manifest(self.source)
        self.assertNotEqual(result["question_catalog_version"], updated["question_catalog_version"])
        self.assertEqual(result["source_release_id"], updated["source_release_id"])
        self.assertEqual(result["annotation_release_id"], updated["annotation_release_id"])
        self.assertEqual(before, set(self.root.iterdir()))

    def test_release_manifest_existing_packages_counts_and_content_differences(self):
        archive = self.root / "existing.sqlite.xz"
        archive.write_bytes(lzma.compress(self.original))
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE instrument SET title='运行库新标题' WHERE id='vn-law'")
            conn.execute("INSERT INTO gap VALUES ('q15','vn','partial')")
        runtime_bytes, archive_bytes = self.source.read_bytes(), archive.read_bytes()
        before = set(self.root.iterdir())
        result = pipeline.release_manifest(self.source, source_package=archive)
        package = result["packages"]["source"]
        self.assertFalse(result["runtime_match"])
        self.assertFalse(package["byte_match"])
        self.assertTrue(package["schema_match"])
        self.assertEqual(package["different_table_count"], 2)
        self.assertEqual(package["compressed_sha256"], hashlib.sha256(archive_bytes).hexdigest())
        self.assertEqual(package["decompressed"]["sha256"], hashlib.sha256(self.original).hexdigest())
        self.assertEqual(package["tables"]["gap"]["count_delta"], 1)
        self.assertEqual(package["tables"]["gap"]["runtime_only_rows"], 1)
        self.assertEqual(package["tables"]["instrument"]["runtime_only_rows"], 1)
        self.assertEqual(package["tables"]["instrument"]["package_only_rows"], 1)
        self.assertEqual(package["tables"]["provision"]["runtime_only_rows"], 0)
        self.assertEqual(before, set(self.root.iterdir()))
        self.assertEqual(self.source.read_bytes(), runtime_bytes)
        self.assertEqual(archive.read_bytes(), archive_bytes)

    def test_release_manifest_cases_package_and_temp_cleanup(self):
        cases = self.root / "cases.sqlite"
        with temporary_db(cases) as conn:
            conn.execute("CREATE TABLE cases (id TEXT PRIMARY KEY, full_text TEXT, material BLOB)")
            conn.execute("INSERT INTO cases VALUES ('c1','公开要旨',?)", (b"\x00\xff",))
        case_bytes = cases.read_bytes()
        archive = self.root / "cases.sqlite.xz"
        archive.write_bytes(lzma.compress(case_bytes))
        source_archive = self.root / "source.sqlite.xz"
        source_archive.write_bytes(lzma.compress(self.original))
        before = set(self.root.iterdir())
        result = pipeline.release_manifest(self.source, cases=cases, source_package=source_archive,
                                           cases_package=archive)
        self.assertTrue(result["runtime_match"])
        self.assertTrue(result["packages"]["cases"]["byte_match"])
        self.assertEqual(result["runtime"]["cases"]["counts"], {"cases": 1})
        self.assertEqual(result["material_boundary"]["cases"], "research_materials_completeness_not_checked")
        self.assertEqual(cases.read_bytes(), case_bytes)
        self.assertEqual(before, set(self.root.iterdir()))
        self.assert_source_untouched()
        for kwargs in ({"cases_package": archive}, {"source_package": self.source}):
            with self.assertRaises(pipeline.PipelineError):
                pipeline.release_manifest(self.source, **kwargs)
        invalid = self.root / "invalid.xz"
        invalid.write_bytes(b"not xz")
        with self.assertRaisesRegex(pipeline.PipelineError, "无效 .xz"):
            pipeline.release_manifest(self.source, source_package=invalid)
        self.assertEqual(set(self.root.iterdir()), before | {invalid})

    def test_release_manifest_schema_difference_and_keyless_order_stable(self):
        other = self.root / "other.sqlite"
        other.write_bytes(self.original)
        with temporary_db(other) as conn:
            conn.execute("ALTER TABLE instrument ADD COLUMN legal_version_id TEXT")
        archive = self.root / "other.sqlite.xz"
        archive.write_bytes(lzma.compress(other.read_bytes()))
        result = pipeline.release_manifest(self.source, source_package=archive)
        self.assertFalse(result["runtime_match"])
        self.assertFalse(result["packages"]["source"]["schema_match"])
        with temporary_db(other) as conn:
            conn.execute("CREATE TABLE keyless (a TEXT, b INTEGER)")
            conn.executemany("INSERT INTO keyless VALUES (?,?)", [("b", 2), ("a", 1), ("a", 1)])
        with pipeline._readonly(other) as conn:
            first = list(pipeline._row_fingerprints(conn, "keyless"))
        with temporary_db(other) as conn:
            conn.execute("DELETE FROM keyless")
            conn.executemany("INSERT INTO keyless VALUES (?,?)", [("a", 1), ("a", 1), ("b", 2)])
        with pipeline._readonly(other) as conn:
            self.assertEqual(first, list(pipeline._row_fingerprints(conn, "keyless")))
        self.assert_source_untouched()

    def test_manifest_sha_streaming_and_operation_change_detection(self):
        original_open = Path.open
        reads = []

        class BoundedReader:
            def __init__(self, file):
                self.file = file
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.file.close()
            def read(self, size=-1):
                self_outer.assertGreater(size, 0)
                self_outer.assertLessEqual(size, 1024 * 1024)
                reads.append(size)
                return self.file.read(size)

        self_outer = self
        with mock.patch.object(Path, "open", side_effect=lambda path, *a, **kw: BoundedReader(original_open(path, *a, **kw)), autospec=True):
            self.assertEqual(pipeline._file_sha256(self.source), hashlib.sha256(self.original).hexdigest())
        self.assertTrue(reads)
        state = pipeline._file_state(self.source)
        for operation in (lambda: pipeline.release_manifest(self.source), lambda: pipeline.export_batch(self.source)):
            with mock.patch.object(pipeline, "_file_state", side_effect=[state, ("changed",)]):
                with self.assertRaisesRegex(pipeline.PipelineError, "source_changed"):
                    operation()
        self.assert_source_untouched()

    def test_manifest_reads_consistent_sqlite_snapshot_and_detects_wal_change(self):
        # WAL lets a second writer commit while the first connection keeps its snapshot.
        with temporary_db(self.source) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        writer = sqlite3.connect(self.source)
        writer.execute("PRAGMA journal_mode=WAL")
        original_manifest = pipeline._database_manifest
        observed = []

        def concurrent(conn, path):
            title_before = conn.execute("SELECT title FROM instrument WHERE id='vn-law'").fetchone()[0]
            writer.execute("UPDATE instrument SET title='并发变更' WHERE id='vn-law'")
            writer.commit()
            title_after = conn.execute("SELECT title FROM instrument WHERE id='vn-law'").fetchone()[0]
            observed.append((title_before, title_after))
            return original_manifest(conn, path)

        try:
            with mock.patch.object(pipeline, "_database_manifest", side_effect=concurrent):
                with self.assertRaisesRegex(pipeline.PipelineError, "source_changed"):
                    pipeline.release_manifest(self.source)
            self.assertEqual(observed, [("原文法规", "原文法规")])
        finally:
            writer.close()

    def test_export_batch_default_complete_selection_and_resume(self):
        first = pipeline.export_batch(self.source, limit=3)
        self.assertEqual(first["selected_ids"], [f"vn-law-{i}" for i in range(1, 9)])
        self.assertEqual(first["batch_selected_ids"], ["vn-law-1", "vn-law-2", "vn-law-3"])
        self.assertEqual(first["remaining_count"], 5)
        self.assertEqual(first["offset"], 0)
        self.assertEqual(first, pipeline.export_batch(self.source, limit=3))
        records = list(first["records"])
        current = first
        while current["next_cursor"]:
            current = pipeline.export_batch(self.source, limit=3, cursor=current["next_cursor"])
            records.extend(current["records"])
            self.assertEqual(first["input_fingerprint"], current["input_fingerprint"])
            self.assertEqual(first["portable_snapshot_id"], current["portable_snapshot_id"])
        self.assertEqual([r["provision_id"] for r in records], first["selected_ids"])
        self.assertEqual(current["remaining_count"], 0)
        self.assertEqual(len({r["provision_id"] for r in records}), 8)
        self.assertEqual(first["records"], pipeline.export_records(self.source, limit=3))
        self.assertEqual([json.loads(line) for line in first["records_jsonl"].splitlines()], first["records"])
        self.assertNotIn("portable_snapshot_id", first["records"][0])
        self.assertIn("不验证提交时元数据", first["snapshot_validation"])
        self.assert_source_untouched()

    def test_export_batch_instrument_more_than_50_and_explicit_ids(self):
        with temporary_db(self.source) as conn:
            for i in range(9, 109):
                self.add_provision(conn, f"vn-law-{i}", "vn-law", self.body)
        baseline = self.source.read_bytes()
        current = pipeline.export_batch(self.source, instrument="vn-law", limit=50)
        selected, returned = current["selected_ids"], []
        self.assertEqual(len(selected), 109)
        batch_ids = set()
        while True:
            returned += current["batch_selected_ids"]
            self.assertLessEqual(current["returned_count"], 50)
            self.assertNotIn(current["batch_id"], batch_ids)
            batch_ids.add(current["batch_id"])
            if not current["next_cursor"]:
                break
            current = pipeline.export_batch(self.source, instrument="vn-law", limit=50, cursor=current["next_cursor"])
        self.assertEqual(returned, selected)
        self.assertEqual(len(set(returned)), len(selected))
        ids = ["vn-law-9", "vn-law-1", "vn-law-9", "vn-outside"]
        explicit = pipeline.export_batch(self.source, ids=ids, limit=2)
        self.assertEqual(explicit["selected_ids"], ["vn-law-9", "vn-law-1", "vn-outside"])
        resumed = pipeline.export_batch(self.source, ids=ids, limit=2, cursor=explicit["next_cursor"])
        self.assertEqual(resumed["batch_selected_ids"], ["vn-outside"])
        self.assertEqual(self.source.read_bytes(), baseline)

    def test_portable_cross_machine_paths_only_and_legacy_snapshot_unchanged(self):
        first = pipeline.export_batch(self.source, ids=["vn-law-1"])
        other = self.root / "另一设备.sqlite"
        other.write_bytes(self.original)
        with temporary_db(other) as conn:
            conn.execute("UPDATE provision SET path='D:/remote/source.txt'")
            conn.execute("UPDATE instrument SET directory='C:/remote/laws',in_force_source='C:\\remote\\README.md'")
        remote = pipeline.export_batch(other, ids=["vn-law-1"])
        self.assertEqual(first["portable_snapshot_id"], remote["portable_snapshot_id"])
        self.assertNotEqual(first["input_fingerprint"], remote["input_fingerprint"])
        self.assertNotEqual(first["records"][0]["source_snapshot_id"], remote["records"][0]["source_snapshot_id"])
        record = first["records"][0]
        self.assertEqual(record["source_snapshot_id"], pipeline._content_id("snapshot-", record["source_metadata"]))
        self.assert_source_untouched()

    def test_portable_prose_urls_and_formal_law_number_not_stripped(self):
        exported = pipeline.export_records(self.source, ids=["vn-law-1"])[0]
        for source in ("https://official.example/law/83/2015/QH13", "版本依据 83/2015/QH13 第35条"):
            exported["source_metadata"]["instrument"]["in_force_source"] = source
            portable = pipeline._portable_metadata(exported)
            self.assertEqual(portable["instrument"]["in_force_source"], source)
        for path in ("/home/person/source.md", "C:/law/source.md", "C:\\law\\source.md", "file:///D:/law/source.md", "../law/source.md"):
            exported["source_metadata"]["instrument"]["in_force_source"] = "说明 " + path
            portable = pipeline._portable_metadata(exported)
            self.assertEqual(portable["instrument"]["in_force_source"], "说明")

    def test_portable_full_local_paths_with_spaces_and_quoted_mixed_prose(self):
        exported = pipeline.export_records(self.source, ids=["vn-law-1"])[0]
        for source in ("D:/another device/law source.pdf", "/home/other device/README.md", "README.md",
                       "sources/law source.pdf"):
            exported["source_metadata"]["instrument"]["in_force_source"] = source
            self.assertEqual(pipeline._portable_metadata(exported)["instrument"]["in_force_source"], "")
        for source in ('依据 "D:/another device/law source.pdf" 版本待查',
                       '依据 "/home/other device/law source.pdf" 版本待查'):
            exported["source_metadata"]["instrument"]["in_force_source"] = source
            self.assertEqual(pipeline._portable_metadata(exported)["instrument"]["in_force_source"], "依据  版本待查")
        self.assert_source_untouched()

    def test_release_manifest_archive_changes_during_comparison_rejected(self):
        archive = self.root / "changing.sqlite.xz"
        archive.write_bytes(lzma.compress(self.original))
        before = set(self.root.iterdir())
        compare = pipeline._compare_databases

        def change_archive(*args):
            result = compare(*args)
            # Simulate an independent publisher modifying an existing package.
            archive.write_bytes(b"changed independently")
            return result

        with mock.patch.object(pipeline, "_compare_databases", side_effect=change_archive):
            with self.assertRaisesRegex(pipeline.PipelineError, "source_changed"):
                pipeline.release_manifest(self.source, source_package=archive)
        self.assertEqual(set(self.root.iterdir()), before)
        self.assert_source_untouched()

    def test_portable_changes_for_body_formal_number_jurisdiction_title_and_version(self):
        original = pipeline.export_batch(self.source, ids=["vn-law-1"])["portable_snapshot_id"]
        for table, field, value in (("provision", "number_label", "第25a条"),
                                    ("provision", "title", "新条文标题"),
                                    ("instrument", "jurisdiction", "th"),
                                    ("instrument", "title", "新法律名称"),
                                    ("instrument", "in_force_label", "版本待查"),
                                    ("instrument", "in_force_source", "https://official.example/version")):
            other = self.root / "metadata.sqlite"
            other.write_bytes(self.original)
            pid = "vn-law-1" if table == "provision" else "vn-law"
            with temporary_db(other) as conn:
                conn.execute(f"UPDATE {table} SET {field}=? WHERE id=?", (value, pid))
            with self.subTest(field=field):
                self.assertNotEqual(original, pipeline.export_batch(other, ids=["vn-law-1"])["portable_snapshot_id"])
        for field in ("version_id", "published_date", "effective_date", "source_observed_at", "official_source_url"):
            other.write_bytes(self.original)
            with temporary_db(other) as conn:
                conn.execute(f"ALTER TABLE instrument ADD COLUMN {field} TEXT")
                conn.execute(f"UPDATE instrument SET {field}='新增法律版本元数据' WHERE id='vn-law'")
            with self.subTest(field=field):
                self.assertNotEqual(original, pipeline.export_batch(other, ids=["vn-law-1"])["portable_snapshot_id"])
        other.write_bytes(self.original)
        with temporary_db(other) as conn:
            body = self.body + "新增正文"
            conn.execute("UPDATE provision SET body=?,body_sha256=? WHERE id='vn-law-1'", (body, common.sha256(body)))
        self.assertNotEqual(original, pipeline.export_batch(other, ids=["vn-law-1"])["portable_snapshot_id"])
        self.assert_source_untouched()

    def test_export_batch_cursor_rejects_tamper_cross_task_filters_limit_and_source(self):
        first = pipeline.export_batch(self.source, limit=2)
        cursor = first["next_cursor"]
        for kwargs in ({"cursor": "cursor-" + "0" * 64}, {"cursor": cursor[:-1]},
                       {"cursor": True}, {"cursor": cursor, "limit": 3},
                       {"cursor": cursor, "instrument": "vn-law", "limit": 2},
                       {"cursor": cursor, "ids": first["selected_ids"], "limit": 2}):
            with self.subTest(kwargs=kwargs), self.assertRaises(pipeline.PipelineError):
                pipeline.export_batch(self.source, **kwargs)
        other = self.root / "other-device.sqlite"
        other.write_bytes(self.original)
        with self.assertRaises(pipeline.PipelineError):
            pipeline.export_batch(other, limit=2, cursor=cursor)
        # Changes outside the returned page, including annotation-only data, bind the task.
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE digest SET gloss_zh='新派生注释' WHERE provision_id='cn-law-1'")
        with self.assertRaisesRegex(pipeline.PipelineError, "cursor 无效"):
            pipeline.export_batch(self.source, limit=2, cursor=cursor)
        second = pipeline.export_batch(self.source, limit=2)
        with temporary_db(self.source) as conn:
            conn.execute("DELETE FROM candidate WHERE provision_id='vn-law-8'")
        with self.assertRaises(pipeline.PipelineError):
            pipeline.export_batch(self.source, limit=2, cursor=second["next_cursor"])

    def test_batch_no_default_fallback_and_cursor_terminal_empty(self):
        with temporary_db(self.source) as conn:
            conn.execute("DELETE FROM candidate")
            conn.execute("DELETE FROM finding")
        result = pipeline.export_batch(self.source)
        self.assertEqual(result["selected_ids"], [])
        self.assertEqual(result["records"], [])
        self.assertEqual(result["remaining_count"], 0)
        self.assertIsNone(result["next_cursor"])
        explicit = pipeline.export_batch(self.source, instrument="cn-law")
        self.assertEqual(explicit["selected_ids"], ["cn-law-1"])
        self.assertIsNone(explicit["next_cursor"])
        with self.assertRaises(pipeline.PipelineError):
            pipeline.export_batch(self.source, cursor="cursor-" + "0" * 64)

    def test_export_batch_and_original_export_budgets_never_drop_records(self):
        for operation in (pipeline.export_records, pipeline.export_batch):
            for limit in (51, 100):
                with self.subTest(operation=operation.__name__, limit=limit), self.assertRaisesRegex(pipeline.PipelineError, "export-batch"):
                    operation(self.source, limit=limit)
            for kwargs in ({"limit": 0}, {"limit": True}, {"ids": []}, {"ids": ["missing"]},
                           {"instrument": "missing"}, {"ids": ["vn-law-1"], "instrument": "cn-law"}):
                with self.assertRaises(pipeline.PipelineError):
                    operation(self.source, **kwargs)
            with mock.patch.object(pipeline, "MAX_LINE_BYTES", 20):
                with self.assertRaisesRegex(pipeline.PipelineError, "单行"):
                    operation(self.source)
            with mock.patch.object(pipeline, "MAX_INPUT_BYTES", 10):
                with self.assertRaisesRegex(pipeline.PipelineError, "总字节"):
                    operation(self.source)
        current = pipeline.export_batch(self.source, limit=1)
        records_size = len(current["records_jsonl"].encode("utf-8"))
        with mock.patch.object(pipeline, "MAX_INPUT_BYTES", records_size + 1):
            with self.assertRaisesRegex(pipeline.PipelineError, "封装超过"):
                pipeline.export_batch(self.source, limit=1)
        self.assertEqual(pipeline.schema_contract()["limits"]["export_max"], 50)
        self.assertEqual(pipeline.schema_contract()["record_optional"], ["source_snapshot_id"])
        self.assert_source_untouched()

    def test_import_reports_optional_snapshot_body_only_without_protocol_change(self):
        record = self.record()
        with temporary_db(self.source) as conn:
            conn.execute("UPDATE instrument SET title='提交前更改元数据' WHERE id='vn-law'")
        result = self.import_records([record])
        self.assertEqual(result["snapshot_validation"]["body_only_records"], 1)
        self.assertEqual(result["snapshot_validation"]["metadata_pinned_records"], 0)
        record["source_snapshot_id"] = pipeline.export_records(self.source, ids=["vn-law-1"])[0]["source_snapshot_id"]
        result = self.import_records([record])
        self.assertEqual(result["snapshot_validation"]["metadata_pinned_records"], 1)

    def test_audit_strict_mechanical_failure_and_research_gaps_separate(self):
        dirty = pipeline.audit_source(self.source, strict=True)
        self.assertFalse(dirty["mechanical_ok"])
        self.assertEqual(dirty["mechanical_errors"]["invalid_offsets"], 2)
        self.assertEqual(dirty["mechanical_errors"]["nonempty_dangling"], 2)
        for strict, expected in ((False, 0), (True, 1)):
            out, err = io.StringIO(), io.StringIO()
            command = ["audit", "--source", str(self.source)] + (["--strict"] if strict else [])
            self.assertEqual(pipeline.main(command, stdout=out, stderr=err), expected)
            self.assertFalse(json.loads(out.getvalue())["mechanical_ok"])
            self.assertEqual(err.getvalue(), "")
        with temporary_db(self.source) as conn:
            conn.execute("DELETE FROM digest")
            conn.execute("DELETE FROM edge WHERE id=3")
            conn.execute("INSERT INTO edge VALUES (4,'vn-law-1','','cites','未解析','unresolved')")
            conn.execute("INSERT INTO job VALUES ('opaque-work','vn','done','','2026-12-09')")
        clean = pipeline.audit_source(self.source, strict=True)
        self.assertTrue(clean["mechanical_ok"])
        self.assertTrue(clean["research_gaps"]["version_metadata_missing"])
        self.assertEqual(clean["research_gaps"]["cases"], "not_checked_by_source_audit")
        self.assertEqual(clean["orphan_references"]["edge.dst_id"]["dangling"], 0)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(pipeline.main(["audit", "--source", str(self.source), "--strict"], stdout=out, stderr=err), 0)
        self.assertFalse(self.staging.exists())

    def test_audit_empty_body_and_invalid_reference_json_strict_errors(self):
        with temporary_db(self.source) as conn:
            conn.execute("DELETE FROM digest")
            conn.execute("DELETE FROM edge WHERE id=3")
            conn.execute("UPDATE provision SET body='',body_sha256=? WHERE id='vn-law-2'", (common.sha256(""),))
            conn.execute("INSERT INTO comparison (question_id,finding_ids,status) VALUES ('q15','wrong','draft')")
        result = pipeline.audit_source(self.source)
        self.assertEqual(result["hashes"]["mismatch"], 0)
        self.assertEqual(result["mechanical_errors"]["invalid_body"], 1)
        self.assertEqual(result["mechanical_errors"]["invalid_reference_json"], 1)
        self.assertFalse(result["mechanical_ok"])

    def test_new_cli_commands_json_and_errors_no_partial_output(self):
        for name in ("release-manifest", "export-batch"):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(pipeline.main([name, "--source", str(self.source)], stdout=out, stderr=err), 0, err.getvalue())
            self.assertTrue(json.loads(out.getvalue())["read_only"])
            self.assertEqual(err.getvalue(), "")
            with mock.patch("sys.stdout", new=io.StringIO()), self.assertRaises(SystemExit) as exit_code:
                pipeline.build_parser().parse_args([name, "--help"])
            self.assertEqual(exit_code.exception.code, 0)
        for command in (["export-batch", "--cursor", "bad"], ["export", "--limit", "100"],
                        ["release-manifest", "--cases-package", "missing.xz"]):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(pipeline.main([*command, "--source", str(self.source)], stdout=out, stderr=err), 2)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(json.loads(err.getvalue())["status"], "error")
        self.assert_source_untouched()

    def test_cli_module_subprocess(self):
        result = subprocess.run([sys.executable, "-B", str(Path(pipeline.__file__)), "export", "--source", str(self.source),
                                 "--ids", "vn-law-1"], capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["body_sha256"], hashlib.sha256(self.body.encode("utf-8")).hexdigest())
        self.assert_source_untouched()


if __name__ == "__main__":
    unittest.main()
