import json
import os
import tempfile
import time
import unittest

from app import create_app
from app.seed import SEED_RU_FIXED, SEED_RU_MINIMAL_FIX, SEED_RU


def wait_precheck(client, revision_id, timeout=10.0, expect=None):
    """Poll GET /api/revisions/<id> until the background precheck settles."""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        r = client.get(f"/api/revisions/{revision_id}")
        last = r.get_json()["revision"]
        status = (last.get("precheck") or {}).get("status")
        if status in ("done", "failed", "cancelled"):
            if expect is None or status == expect:
                return last
            raise AssertionError(
                f"precheck {revision_id} settled as {status}, expected {expect}: "
                + json.dumps(last.get("precheck"), ensure_ascii=False)[:500]
            )
        time.sleep(0.02)
    raise AssertionError(f"precheck {revision_id} did not settle in {timeout}s: "
                         + json.dumps(last and last.get("precheck"), ensure_ascii=False)[:500])


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="icu-test-")
        self.app = create_app(data_dir=self.tmp)
        self.client = self.app.test_client()

    def tearDown(self):
        # Stop the background precheck worker before removing the data dir.
        manager = self.app.config.get("PRECHECK")
        if manager is not None:
            manager.shutdown()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_index_and_assets(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        for needle in ("校稿台", "直播", "回放", "俄文", "修订"):
            self.assertIn(needle, html)
        for path in ("/static/app.js", "/static/styles.css"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            resp.close()
        self.assertEqual(self.client.get("/api/health").get_json()["ok"], True)

    def test_seed_state_has_headline_defect(self):
        j = self.client.get("/api/state").get_json()
        self.assertTrue(j["ok"])
        self.assertIn("replayUrl", j["current"]["zh"])
        self.assertIn("hostName", j["current"]["ru"])
        self.assertEqual(j["report"]["summary"]["groups"], 3)

    def test_analyze_endpoint_range_and_parse(self):
        r = self.client.post("/api/analyze", json={
            "zh": "{a}", "ru": "{a}", "max_count": 100_000_000})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["report"]["summary"]["groups"], 0)

        r = self.client.post("/api/analyze", json={"zh": "{a}", "ru": "{a}", "max_count": 100_000_001})
        self.assertEqual(r.status_code, 400)

        r = self.client.post("/api/analyze", json={"zh": "{bad", "ru": "{a}"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["report"]["parse"]["zh"]["ok"])

    def test_render_endpoint_uses_current_and_validates(self):
        r = self.client.post("/api/render", json={"state": "replay", "n": 1})
        self.assertEqual(r.status_code, 200)
        render = r.get_json()["render"]
        self.assertNotIn("http", render["columns"]["ru"]["text"])
        self.assertIn("https://demo.example/replay/", render["columns"]["zh"]["text"])

        r = self.client.post("/api/render", json={"state": "mars", "n": 1})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/render", json={"state": "live", "n": 999_999_999})
        self.assertEqual(r.status_code, 400)

    def test_full_accept_flow_minimal_then_full(self):
        # Submit the minimal surgical fix from a second "tab" client.
        tab_b = self.app.test_client()
        r = tab_b.post("/api/revisions", json={
            "ru": SEED_RU_MINIMAL_FIX, "author": "译员-测试", "note": "补 one 分支链接",
            "tab_id": "tab-test-b",
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        rev = r.get_json()["revision"]
        rid = rev["id"]
        # The revision number is issued immediately; precheck starts async.
        self.assertTrue(rid.startswith("rev_"))
        self.assertEqual(rev["precheck"]["status"], "running")
        self.assertEqual(rev["precheck_snapshot"]["max_count"], 100_000)
        self.assertIn("one {Запись эфира уже посмотрел # зритель.}",
                      rev["precheck_snapshot"]["ru"])

        # The background precheck fills the same card with the original gate
        # result computed against the submission-time snapshot.
        settled = wait_precheck(self.client, rid, expect="done")
        self.assertTrue(settled["precheck"]["result"]["accepted"])
        self.assertEqual(len(settled["precheck"]["result"]["fixed_groups"]), 2)

        # The original tab sees the submission via shared server state, with
        # the precheck status and a (non-stale) snapshot view.
        seen = self.client.get("/api/state").get_json()
        card = next(x for x in seen["revisions"] if x["id"] == rid)
        self.assertEqual(card["precheck"]["status"], "done")
        self.assertFalse(card["precheck_stale"]["stale"])

        r = self.client.post(f"/api/revisions/{rid}/accept")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertEqual(body["revision"]["status"], "accepted")
        self.assertIn("Ссылка на запись: {replayUrl}", body["current"]["ru"])
        # D2 (extra hostName) remains: exactly one group left.
        self.assertEqual(body["report"]["summary"]["groups"], 1)

        # Double accept is a conflict.
        r = self.client.post(f"/api/revisions/{rid}/accept")
        self.assertEqual(r.status_code, 409)

        # Now submit and accept the complete fix from another tab.  Accept is
        # allowed even if the background precheck has not finished yet.
        tab_c = self.app.test_client()
        r = tab_c.post("/api/revisions", json={"ru": SEED_RU_FIXED, "tab_id": "tab-test-c"})
        rid2 = r.get_json()["revision"]["id"]
        r = tab_c.post(f"/api/revisions/{rid2}/accept")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["report"]["summary"]["groups"], 0)

        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["current"]["ru"], SEED_RU_FIXED)
        kinds = [e["kind"] for e in state["ledger"]]
        self.assertIn("revision_submitted", kinds)
        self.assertIn("revision_accepted", kinds)
        self.assertIn("accepted_into_current", kinds)
        # The second card's in-flight precheck is fenced/cancelled by accept
        # (or had already landed); either way the card stays consistent.
        rev2 = next(x for x in state["revisions"] if x["id"] == rid2)
        self.assertIn(rev2["precheck"]["status"], ("done", "cancelled"))

    def test_bad_revision_is_rejected_with_examples_and_current_unchanged(self):
        before = self.client.get("/api/state").get_json()["current"]["ru"]
        bad = SEED_RU.replace("# зрителя. Ссылка", "# зрителя! Ссылка")
        r = self.client.post("/api/revisions", json={"ru": bad, "tab_id": "tab-bad"})
        rid = r.get_json()["revision"]["id"]
        # The async precheck independently flags the good-branch mutation.
        settled = wait_precheck(self.client, rid, expect="done")
        self.assertFalse(settled["precheck"]["result"]["accepted"])
        self.assertTrue(settled["precheck"]["result"]["violations"])

        r = self.client.post(f"/api/revisions/{rid}/accept")
        self.assertEqual(r.status_code, 422)
        body = r.get_json()
        self.assertEqual(body["code"], "GATE_REJECTED")
        self.assertTrue(body["gate"]["violations"])
        self.assertTrue(body["revision"]["examples"])
        self.assertEqual(body["revision"]["status"], "rejected")

        after = self.client.get("/api/state").get_json()
        self.assertEqual(after["current"]["ru"], before)
        # Current draft still trial-renderable.
        r = self.client.post("/api/render", json={"state": "replay", "n": 2})
        self.assertEqual(r.status_code, 200)
        self.assertIn("https://demo.example/replay/", r.get_json()["render"]["columns"]["ru"]["text"])

    def test_identical_revision_rejected_for_no_fix(self):
        r = self.client.post("/api/revisions", json={"ru": SEED_RU})
        rid = r.get_json()["revision"]["id"]
        settled = wait_precheck(self.client, rid, expect="done")
        self.assertFalse(settled["precheck"]["result"]["accepted"])
        r = self.client.post(f"/api/revisions/{rid}/accept")
        self.assertEqual(r.status_code, 422)
        self.assertIn("至少修好一组", r.get_json()["message"])

    def test_malformed_revision_rejected_at_submission(self):
        before = self.client.get("/api/state").get_json()["revisions"]
        r = self.client.post("/api/revisions", json={"ru": "{c, plural, one {"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("parse_errors", r.get_json())
        after = self.client.get("/api/state").get_json()["revisions"]
        self.assertEqual(len(after), len(before))  # no card / revision number issued

    def test_manual_reject_requires_reason(self):
        r = self.client.post("/api/revisions", json={"ru": SEED_RU_MINIMAL_FIX})
        rid = r.get_json()["revision"]["id"]
        r = self.client.post(f"/api/revisions/{rid}/reject", json={"reason": "   "})
        self.assertEqual(r.status_code, 400)
        r = self.client.post(f"/api/revisions/{rid}/reject",
                             json={"reason": "语气不符合品牌要求，请重译"})
        self.assertEqual(r.status_code, 200)
        rev = self.client.get(f"/api/revisions/{rid}").get_json()["revision"]
        self.assertEqual(rev["status"], "rejected")
        self.assertIn("语气", rev["reason"])
        # The late/early precheck can be done or cancelled; it must never
        # resurrect the rejected card.
        self.assertIn(rev["precheck"]["status"], ("done", "cancelled"))

    def test_stale_snapshot_flagged_after_draft_or_settings_change(self):
        r = self.client.post("/api/revisions", json={"ru": SEED_RU_MINIMAL_FIX})
        rid = r.get_json()["revision"]["id"]
        wait_precheck(self.client, rid, expect="done")

        # Change the viewer cap and the state mapping after submission.
        r = self.client.put("/api/current", json={
            "zh": self.client.get("/api/state").get_json()["current"]["zh"],
            "ru": SEED_RU, "max_count": 50_000,
            "state_cfg": {
                "zh": {"var": "scene", "live": "live", "replay": "replay", "locale": "zh"},
                "ru": {"var": "scene", "live": "live", "replay": "replay", "locale": "ru"},
            },
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

        state = self.client.get("/api/state").get_json()
        card = next(x for x in state["revisions"] if x["id"] == rid)
        stale = card["precheck_stale"]
        self.assertTrue(stale["stale"])
        self.assertIn("max_count", stale["reasons"])
        self.assertIn("state_cfg", stale["reasons"])
        self.assertIn("人数上限", stale["labels"])
        # The stored conclusion still references the old snapshot cap.
        self.assertEqual(card["precheck_snapshot"]["max_count"], 100_000)

        # Changing the active Russian draft text flags the old draft too.
        r = self.client.put("/api/current", json={
            "zh": state["current"]["zh"], "ru": SEED_RU_MINIMAL_FIX,
            "max_count": 50_000,
            "state_cfg": state["current"]["state"],
        })
        self.assertEqual(r.status_code, 200)
        card = next(x for x in self.client.get("/api/state").get_json()["revisions"]
                    if x["id"] == rid)
        self.assertIn("ru", card["precheck_stale"]["reasons"])

        # Formal acceptance still checks against the THEN-current draft
        # (minimal fix is now itself the current RU with cap 50k), so the
        # candidate identical to it does not fix a remaining group -> 422,
        # proving the accept gate did not use the stale snapshot.
        r = self.client.post(f"/api/revisions/{rid}/accept")
        self.assertEqual(r.status_code, 422)

    def test_current_save_validation_and_persistence(self):
        r = self.client.put("/api/current", json={
            "zh": "{a}", "ru": "{a}", "max_count": 12345})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["current"]["max_count"], 12345)
        # A fresh app instance on the same data dir reads persisted state and
        # recovers any interrupted precheck markers.
        app2 = create_app(data_dir=self.tmp)
        try:
            c2 = app2.test_client()
            j = c2.get("/api/state").get_json()
            self.assertEqual(j["current"]["max_count"], 12345)
            self.assertEqual(j["current"]["zh"], "{a}")
        finally:
            app2.config["PRECHECK"].shutdown()

        r = self.client.put("/api/current", json={"zh": "{bad", "ru": "{a}"})
        self.assertEqual(r.status_code, 400)

    def test_reset_restores_seed(self):
        self.client.put("/api/current", json={"zh": "x", "ru": "y", "max_count": 1})
        r = self.client.post("/api/reset")
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertIn("scene", j["current"]["zh"])
        self.assertEqual(j["report"]["summary"]["groups"], 3)


if __name__ == "__main__":
    unittest.main()
