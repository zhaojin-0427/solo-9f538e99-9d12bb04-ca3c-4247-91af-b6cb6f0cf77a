"""Tests for the asynchronous background pre-check lifecycle.

Covers immediate revision ids, snapshot-based execution, fencing of late
results after reject/accept, failure marking, slow-job rejection and
startup recovery of interrupted jobs (same revision id).
"""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from app import create_app
from app.precheck import (
    PC_CANCELLED,
    PC_DONE,
    PC_FAILED,
    PrecheckManager,
    build_snapshot,
    snapshot_staleness,
)
from app.seed import SEED_RU, SEED_RU_MINIMAL_FIX
from app.store import Store


def wait_store_revision(store, rid, timeout=6.0, statuses=("done", "failed", "cancelled")):
    deadline = time.time() + timeout
    rev = None
    while time.time() < deadline:
        rev = store.get_revision(rid)
        if (rev.get("precheck") or {}).get("status") in statuses:
            return rev
        time.sleep(0.02)
    raise AssertionError(f"revision {rid} did not settle: "
                         + json.dumps((rev or {}).get("precheck"), ensure_ascii=False)[:400])


class ManagerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="icu-pc-test-")
        self.store = Store(os.path.join(self.tmp, "store.json"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add(self, ru=SEED_RU_MINIMAL_FIX):
        current = self.store.get_current()
        rev = self.store.add_revision(
            ru=ru, author="单测译员", note="", tab_id="tab-unit",
            snapshot=build_snapshot(current),
        )
        return rev["id"]

    def test_job_runs_original_gate_on_snapshot_and_fills_card(self):
        rid = self._add()
        manager = PrecheckManager(self.store, delay=0.0)
        try:
            manager.start()
            manager.submit(rid)
            rev = wait_store_revision(self.store, rid, statuses=(PC_DONE,))
            pc = rev["precheck"]
            self.assertEqual(pc["status"], PC_DONE)
            self.assertIsNotNone(pc["finished_at"])
            self.assertTrue(pc["result"]["accepted"])
            self.assertEqual(len(pc["result"]["fixed_groups"]), 2)
            # Snapshot is the pristine seed baseline (buggy replay one branch).
            self.assertEqual(rev["precheck_snapshot"]["max_count"], 100_000)
            self.assertIn("посмотрел # зритель.}", rev["precheck_snapshot"]["ru"])
            kinds = [e["kind"] for e in self.store.snapshot()["ledger"]]
            self.assertIn("revision_precheck_done", kinds)
        finally:
            manager.shutdown()

    def test_reject_before_completion_cancels_and_discards_late_result(self):
        rid = self._add()
        manager = PrecheckManager(self.store, delay=0.5)
        try:
            manager.start()
            manager.submit(rid)
            # Proofreader rejects while the slow job is still sleeping.
            decided = self.store.decide_revision(rid, "rejected", reason="预检没跑完也要退")
            self.assertEqual(decided["precheck"]["status"], PC_CANCELLED)
            self.assertTrue(decided["precheck"].get("discarded_late_result"))

            # Even if the worker then finishes, fencing drops the result.
            time.sleep(1.0)
            rev = self.store.get_revision(rid)
            self.assertEqual(rev["status"], "rejected")
            self.assertEqual(rev["precheck"]["status"], PC_CANCELLED)
            self.assertNotIn("result", rev["precheck"])
            # Direct completion call is fenced too.
            self.assertFalse(self.store.complete_precheck(rid, {"accepted": True}))
            self.assertNotIn("result", self.store.get_revision(rid)["precheck"])
        finally:
            manager.shutdown()

    def test_failed_job_is_marked_but_card_remains_pending(self):
        rid = self._add()
        manager = PrecheckManager(self.store, delay=0.0, fail=True)
        try:
            manager.start()
            manager.submit(rid)
            rev = wait_store_revision(self.store, rid, statuses=(PC_FAILED,))
            self.assertEqual(rev["precheck"]["status"], PC_FAILED)
            self.assertIn("故障注入", rev["precheck"]["error"])
            self.assertEqual(rev["status"], "pending")  # still processable
            kinds = [e["kind"] for e in self.store.snapshot()["ledger"]]
            self.assertIn("revision_precheck_failed", kinds)
        finally:
            manager.shutdown()

    def test_recovery_re_runs_running_marker_with_same_id(self):
        # Simulate a process that died right after persisting the card with a
        # running marker: no manager ever enqueued this revision.
        rid = self._add()
        self.assertEqual(self.store.get_revision(rid)["precheck"]["status"], "running")

        app = create_app(data_dir=self.tmp)  # startup recovery enqueues it
        try:
            client = app.test_client()
            deadline = time.time() + 8
            settled = None
            while time.time() < deadline:
                j = client.get(f"/api/revisions/{rid}").get_json()["revision"]
                if j["precheck"]["status"] in ("done", "failed"):
                    settled = j
                    break
                time.sleep(0.05)
            self.assertIsNotNone(settled, "recovered precheck did not finish")
            self.assertEqual(settled["id"], rid)  # 原修订号照用
            self.assertEqual(settled["precheck"]["status"], PC_DONE)
            self.assertTrue(settled["precheck"]["result"]["accepted"])
        finally:
            app.config["PRECHECK"].shutdown()

    def test_legacy_store_with_gate_is_migrated_to_done_precheck(self):
        path = os.path.join(self.tmp, "store.json")
        legacy = {
            "version": 1,
            "rev_seq": 1,
            "current": {
                "zh": "中文", "ru": SEED_RU, "max_count": 100000, "state": None,
                "updated_at": "2026-01-01T00:00:00+00:00", "updated_by": "seed",
            },
            "revisions": [{
                "id": "rev_legacy0001", "seq": 1, "tab_id": "tab-old",
                "author": "老译员", "note": "", "ru": SEED_RU_MINIMAL_FIX,
                "created_at": "2026-01-02T00:00:00+00:00",
                "status": "pending", "decided_at": None, "reason": "", "examples": [],
                "gate": {"accepted": True, "fixed_groups": [{"id": "BASE-G01"}]},
            }],
            "ledger": [],
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(legacy, fh, ensure_ascii=False)
        app = create_app(data_dir=self.tmp)
        try:
            rev = app.test_client().get("/api/revisions/rev_legacy0001").get_json()["revision"]
            self.assertEqual(rev["precheck"]["status"], PC_DONE)
            self.assertTrue(rev["precheck"]["result"]["accepted"])
            self.assertEqual(rev["precheck"]["result"]["fixed_groups"][0]["id"], "BASE-G01")
        finally:
            app.config["PRECHECK"].shutdown()


class StalenessTests(unittest.TestCase):
    def test_staleness_detects_each_snapshot_dimension(self):
        current = {"zh": "Z", "ru": "R", "max_count": 100, "state": None}
        rev = {"precheck_snapshot": build_snapshot(current)}
        self.assertFalse(snapshot_staleness(rev, current)["stale"])

        changed = dict(current, max_count=200)
        out = snapshot_staleness(rev, changed)
        self.assertTrue(out["stale"])
        self.assertEqual(out["reasons"], ["max_count"])
        self.assertIn("人数上限", out["labels"])

        changed = dict(current, ru="R2")
        self.assertEqual(snapshot_staleness(rev, changed)["reasons"], ["ru"])

        changed = dict(current, zh="Z2")
        self.assertEqual(snapshot_staleness(rev, changed)["reasons"], ["zh"])

        cfg = {"zh": {"var": "scene", "live": "l", "replay": "r", "locale": "zh"}}
        changed = dict(current, state=cfg)
        out = snapshot_staleness(rev, changed)
        self.assertIn("state_cfg", out["reasons"])
        self.assertIn("状态键映射", out["labels"])


class SlowHttpFlowTests(unittest.TestCase):
    """App-level checks with the delay / fault env knobs."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="icu-pc-http-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_reject_during_slow_precheck_via_http(self):
        with mock.patch.dict(os.environ, {"ICU_PRECHECK_DELAY_MS": "500"}):
            app = create_app(data_dir=self.tmp)
            try:
                client = app.test_client()
                r = client.post("/api/revisions",
                                 json={"ru": SEED_RU_MINIMAL_FIX, "tab_id": "tab-slow"})
                self.assertEqual(r.status_code, 200)
                rid = r.get_json()["revision"]["id"]
                self.assertEqual(r.get_json()["revision"]["precheck"]["status"], "running")

                rj = client.post(f"/api/revisions/{rid}/reject",
                                 json={"reason": "预检慢的时候先退回"})
                self.assertEqual(rj.status_code, 200, rj.get_data(as_text=True))
                self.assertEqual(rj.get_json()["revision"]["precheck"]["status"], PC_CANCELLED)

                # Wait past the 500ms slow job window; its completion is fenced.
                time.sleep(1.2)
                final = client.get(f"/api/revisions/{rid}").get_json()["revision"]
                self.assertEqual(final["status"], "rejected")
                self.assertEqual(final["precheck"]["status"], PC_CANCELLED)
                self.assertNotIn("result", final["precheck"])
            finally:
                app.config["PRECHECK"].shutdown()

    def test_precheck_failure_still_allows_accept_against_current(self):
        with mock.patch.dict(os.environ, {"ICU_PRECHECK_FAIL": "1"}):
            app = create_app(data_dir=self.tmp)
            try:
                client = app.test_client()
                r = client.post("/api/revisions",
                                 json={"ru": SEED_RU_MINIMAL_FIX, "tab_id": "tab-fail"})
                rid = r.get_json()["revision"]["id"]
                deadline = time.time() + 8
                failed = None
                while time.time() < deadline:
                    failed = client.get(f"/api/revisions/{rid}").get_json()["revision"]
                    if failed["precheck"]["status"] == PC_FAILED:
                        break
                    time.sleep(0.05)
                self.assertEqual(failed["precheck"]["status"], PC_FAILED)
                self.assertIn("故障注入", failed["precheck"]["error"])

                # The revision is still processable: accept runs the real gate
                # against the live seed draft and promotes the minimal fix.
                r = client.post(f"/api/revisions/{rid}/accept")
                self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
                self.assertEqual(r.get_json()["revision"]["status"], "accepted")
                self.assertIn("Ссылка на запись: {replayUrl}",
                              r.get_json()["current"]["ru"])
            finally:
                app.config["PRECHECK"].shutdown()


if __name__ == "__main__":
    unittest.main()
