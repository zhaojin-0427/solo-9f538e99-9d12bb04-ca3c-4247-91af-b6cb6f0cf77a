#!/usr/bin/env python3
"""End-to-end self-check for the ICU proofreading demo over HTTP.

Usage:
    python scripts/e2e_check.py [BASE_URL]

Default BASE_URL is http://127.0.0.1:8000.  The script resets the demo data
at start and at end so a running server returns to the seeded scenario.
It uses only the Python standard library.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES: list[str] = []
CHECKS = 0


def call(method: str, path: str, body=None, expect: int | None = None):
    global CHECKS
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = {"_raw": raw[:500]}
    CHECKS += 1
    if expect is not None and status != expect:
        FAILURES.append(f"{method} {path}: expected HTTP {expect}, got {status}: {raw[:300]}")
    return status, parsed


def check(name: str, condition: bool, detail: str = ""):
    global CHECKS
    CHECKS += 1
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(f"{name}: {detail}")


def wait_precheck(rid: str, timeout: float = 20.0, want: str | None = None):
    """Poll the revision detail until the background precheck settles."""
    import time
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        status, parsed = call("GET", f"/api/revisions/{rid}")
        last = parsed.get("revision") or {}
        pc = last.get("precheck") or {}
        if pc.get("status") in ("done", "failed", "cancelled"):
            if want is None or pc.get("status") == want:
                return last
        time.sleep(0.15)
    raise AssertionError(f"precheck {rid} did not settle: {json.dumps(last, ensure_ascii=False)[:400]}")


def main() -> int:
    print(f"== ICU proofreader e2e against {BASE} ==")

    status, health = call("GET", "/api/health", expect=200)
    check("health endpoint", status == 200 and health.get("ok") is True)

    call("POST", "/api/reset", expect=200)
    status, state = call("GET", "/api/state", expect=200)
    cur = state["current"]
    seed_ru = cur["ru"]
    report = state["report"]
    check("seed has 3 diff groups", report["summary"]["groups"] == 3,
          f"groups={report['summary']['groups']}")
    headline = next((g for g in report["groups"]
                     if g["state"] == "replay" and g["example_n"] == 1), None)
    check("headline group: replay n=1 missing replayUrl",
          headline is not None and headline["missing"] == ["replayUrl"],
          json.dumps(headline and headline["missing"], ensure_ascii=False))
    extra_group = next((g for g in report["groups"]
                        if g["state"] == "live" and g["extra"] == ["hostName"]), None)
    check("second group: live branch extra hostName", extra_group is not None)

    status, r = call("POST", "/api/render", {"state": "replay", "n": 1}, expect=200)
    ru1 = r["render"]["columns"]["ru"]["text"]
    zh1 = r["render"]["columns"]["zh"]["text"]
    check("buggy RU replay n=1 has no replay URL", "http" not in ru1, ru1.strip()[:120])
    check("ZH replay n=1 has replay URL", "https://demo.example/replay/" in zh1)

    status, r21 = call("POST", "/api/render", {"state": "replay", "n": 21}, expect=200)
    check("buggy RU replay n=21 also missing link",
          "http" not in r21["render"]["columns"]["ru"]["text"])

    status, big = call("POST", "/api/analyze",
                       {"zh": cur["zh"], "ru": seed_ru, "max_count": 100_000_000}, expect=200)
    check("max count 100,000,000 accepted", big["report"]["max_count"] == 100_000_000)
    status, _ = call("POST", "/api/analyze",
                      {"zh": cur["zh"], "ru": seed_ru, "max_count": 100_000_001}, expect=400)
    check("max count over 100m rejected", status == 400)
    status, _ = call("POST", "/api/render", {"state": "live", "n": 100_000_001}, expect=400)
    check("trial count over cap rejected", status == 400)

    # --- bad revision: touches an originally good branch -------------------
    bad_ru = seed_ru.replace("# зрителя. Ссылка", "# зрителя! Ссылка")
    check("bad revision mutation applied", bad_ru != seed_ru)
    status, rev = call("POST", "/api/revisions",
                       {"ru": bad_ru, "author": "译员-坏例子", "tab_id": "tab-e2e-bad"}, expect=200)
    bad_id = rev["revision"]["id"]
    check("submit issues revision id immediately", isinstance(bad_id, str) and bad_id.startswith("rev_"))
    check("card saved with running background precheck",
          rev["revision"]["precheck"]["status"] == "running")
    bad_settled = wait_precheck(bad_id)
    check("background precheck flags good-branch mutation",
          bad_settled["precheck"]["status"] == "done"
          and bad_settled["precheck"]["result"]["accepted"] is False
          and len(bad_settled["precheck"]["result"].get("violations", [])) >= 1,
          json.dumps(bad_settled["precheck"].get("result", {}).get("reasons"), ensure_ascii=False)[:300])
    status, rejected = call("POST", f"/api/revisions/{bad_id}/accept", expect=422)
    gate = rejected.get("gate", {})
    check("good-branch edit blocked at accept",
          rejected.get("code") == "GATE_REJECTED" and len(gate.get("violations", [])) >= 1,
          json.dumps(gate.get("reasons"), ensure_ascii=False)[:300])
    check("rejection carries example input", bool(rejected.get("revision", {}).get("examples")))
    status, state2 = call("GET", "/api/state", expect=200)
    check("current draft unchanged after blocked accept",
          state2["current"]["ru"] == seed_ru)
    status, rr = call("POST", "/api/render", {"state": "replay", "n": 2}, expect=200)
    check("current draft still trial-renderable after rejection",
          "https://demo.example/replay/" in rr["render"]["columns"]["ru"]["text"])

    # --- identical revision: fixes nothing ---------------------------------
    status, rev = call("POST", "/api/revisions",
                       {"ru": seed_ru, "author": "译员-原样", "tab_id": "tab-e2e-same"}, expect=200)
    same_id = rev["revision"]["id"]
    same_settled = wait_precheck(same_id)
    check("snapshot precheck says identical revision not acceptable",
          same_settled["precheck"]["result"]["accepted"] is False)
    status, rejected = call("POST", f"/api/revisions/{same_id}/accept", expect=422)
    check("identical revision rejected (no fix)",
          "至少修好一组" in rejected.get("message", ""), rejected.get("message", "")[:200])

    # --- minimal surgical fix: headline group only -------------------------
    minimal = seed_ru.replace(
        "one {Запись эфира уже посмотрел # зритель.}",
        "one {Запись эфира уже посмотрел # зритель. Ссылка на запись: {replayUrl}}",
    )
    check("minimal fix mutation applied", minimal != seed_ru)
    status, rev = call("POST", "/api/revisions",
                       {"ru": minimal, "author": "译员-标签页A",
                        "note": "只补 replay one 分支链接", "tab_id": "tab-e2e-A"}, expect=200)
    min_id = rev["revision"]["id"]
    min_settled = wait_precheck(min_id)
    check("background snapshot precheck says minimal fix acceptable",
          min_settled["precheck"]["status"] == "done"
          and min_settled["precheck"]["result"]["accepted"] is True
          and len(min_settled["precheck"]["result"]["fixed_groups"]) == 2,
          json.dumps(min_settled["precheck"].get("result", {}).get("fixed_groups"), ensure_ascii=False)[:300])
    check("precheck snapshot captured submission-time settings",
          min_settled["precheck_snapshot"]["max_count"] == 100_000
          and min_settled["precheck_snapshot"]["ru"] == seed_ru)
    status, accepted = call("POST", f"/api/revisions/{min_id}/accept", expect=200)
    check("minimal fix accepted", accepted.get("ok") is True)
    check("minimal fix repairs both replay one groups",
          len(accepted["gate"]["fixed_groups"]) == 2,
          json.dumps([g["id"] for g in accepted["gate"]["fixed_groups"]]))
    check("remaining diff groups == 1 (hostName)",
          accepted["report"]["summary"]["groups"] == 1,
          f"groups={accepted['report']['summary']['groups']}")
    status, r = call("POST", "/api/render", {"state": "replay", "n": 1}, expect=200)
    check("accepted draft now renders replay link at n=1",
          "https://demo.example/replay/" in r["render"]["columns"]["ru"]["text"])

    # --- full fix from another tab -----------------------------------------
    full = minimal.replace("Ведёт эфир {hostName}. ", "")
    check("full fix removes extra hostName", "{hostName}" not in full)
    status, rev = call("POST", "/api/revisions",
                       {"ru": full, "author": "译员-标签页B", "tab_id": "tab-e2e-B"}, expect=200)
    full_id = rev["revision"]["id"]
    full_settled = wait_precheck(full_id)
    # The minimal fix was already accepted and is now the active draft, so the
    # full-fix snapshot baseline has only the remaining hostName group.
    check("background precheck accepts full fix against the then-current draft",
          full_settled["precheck"]["status"] == "done"
          and full_settled["precheck"]["result"]["accepted"] is True
          and len(full_settled["precheck"]["result"]["fixed_groups"]) == 1
          and full_settled["precheck"]["result"]["fixed_groups"][0]["state"] == "live",
          json.dumps([g["id"] for g in full_settled["precheck"]["result"]["fixed_groups"]]))
    status, accepted = call("POST", f"/api/revisions/{full_id}/accept", expect=200)
    check("full fix accepted and report all green",
          accepted["report"]["summary"]["groups"] == 0
          and accepted["report"]["summary"]["failing"] == 0,
          json.dumps(accepted["report"]["summary"]))

    # --- manual reject with reason -----------------------------------------
    status, rev = call("POST", "/api/revisions",
                       {"ru": full, "author": "译员-待退", "tab_id": "tab-e2e-C"}, expect=200)
    rej_id = rev["revision"]["id"]
    call("GET", f"/api/revisions/{rej_id}")  # let the fast precheck land
    status, _ = call("POST", f"/api/revisions/{rej_id}/reject", {"reason": "   "}, expect=400)
    status, rej = call("POST", f"/api/revisions/{rej_id}/reject",
                       {"reason": "译文语气需要调整，暂不入账"}, expect=200)
    check("manual reject records reason",
          rej["revision"]["status"] == "rejected" and "语气" in rej["revision"]["reason"])

    # --- cross-tab visibility + async precheck status in shared state -------
    status, state3 = call("GET", "/api/state", expect=200)
    cards = {x["id"]: x for x in state3["revisions"]}
    ids = set(cards)
    check("all tab submissions visible in shared state",
          {bad_id, same_id, min_id, full_id, rej_id} <= ids)
    check("every card carries a precheck envelope",
          all(isinstance(c.get("precheck"), dict) and c["precheck"].get("status")
              in ("running", "done", "failed", "cancelled") for c in cards.values()))
    check("completed cards expose snapshot precheck results",
          cards[min_id]["precheck"]["status"] == "done"
          and cards[min_id]["precheck"]["result"]["accepted"] is True
          and cards[full_id]["precheck"]["status"] == "done")
    kinds = [e["kind"] for e in state3["ledger"]]
    check("ledger records submit/precheck/accept/reject",
          {"revision_submitted", "revision_precheck_done", "revision_accepted",
           "revision_rejected"} <= set(kinds))

    # --- stale snapshot marking after settings change ----------------------
    status, rev = call("POST", "/api/revisions",
                       {"ru": seed_ru, "author": "译员-换稿", "tab_id": "tab-e2e-stale"}, expect=200)
    stale_id = rev["revision"]["id"]
    wait_precheck(stale_id)
    status, cur0 = call("GET", "/api/state", expect=200)
    status, _ = call("PUT", "/api/current", {
        "zh": cur0["current"]["zh"], "ru": seed_ru, "max_count": 77_777,
        "actor": "e2e-换稿",
    }, expect=200)
    status, st = call("GET", "/api/state", expect=200)
    stale_card = next(x for x in st["revisions"] if x["id"] == stale_id)
    check("old card flagged stale after cap change",
          stale_card["precheck_stale"]["stale"]
          and "max_count" in stale_card["precheck_stale"]["reasons"]
          and "人数上限" in stale_card["precheck_stale"]["labels"],
          json.dumps(stale_card["precheck_stale"], ensure_ascii=False))
    status, rev_new = call("POST", "/api/revisions",
                           {"ru": seed_ru, "author": "译员-换稿后", "tab_id": "tab-e2e-stale2"}, expect=200)
    check("new submission snapshots the changed cap",
          rev_new["revision"]["precheck_snapshot"]["max_count"] == 77_777)

    # Restore the pristine seeded scenario for the next demo user.
    call("POST", "/api/reset", expect=200)
    status, final_state = call("GET", "/api/state", expect=200)
    check("reset restores seed groups", final_state["report"]["summary"]["groups"] == 3)
    check("reset clears revision inbox", final_state["revisions"] == [])

    print(f"\n== {CHECKS} checks, {len(FAILURES)} failure(s) ==")
    if FAILURES:
        print("FAILED:")
        for f in FAILURES:
            print(" -", f)
        return 1
    print("ALL E2E CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
