#!/usr/bin/env python3
"""Slow-background-precheck self-test for the async revision workflow.

This script boots the REAL gunicorn WSGI app as subprocesses (the same
command the Docker image uses) with ``ICU_PRECHECK_DELAY_MS`` /
``ICU_PRECHECK_FAIL`` drill knobs and verifies, over HTTP and across real
process restarts:

  1. 送审: POST /api/revisions returns the revision id immediately while the
      card shows ``running``; the slow background precheck later fills the
      card with the original gate result computed from the submission snapshot.
  2. 换稿: saving a new cap / state mapping / active Russian draft after
      submission makes the card report ``precheck_stale`` ("结论用的是旧稿或
      旧设置"); a revision submitted afterwards snapshots the new settings.
  3. 退回: a manual reject issued while the slow precheck is still running
      cancels the marker and the late result is discarded.
  4. 重启: a revision whose precheck is in flight when the server is killed
      is recovered after restart on the SAME data directory, with the SAME
      revision id and a completed result.
  5. 预检失败: with ICU_PRECHECK_FAIL=1 the card is marked failed but accept
      still runs the real gate and promotes the revision.

Usage:
    python scripts/slow_precheck_check.py            # self-managed servers
    python scripts/slow_precheck_check.py --keep     # keep temp data dirs

Only the Python standard library is required (Flask/gunicorn must be
importable by the interpreter, e.g. via the project venv or PYTHONPATH).
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILURES: list[str] = []
CHECKS = 0
KEEP = "--keep" in sys.argv


def check(name: str, condition: bool, detail: str = "") -> bool:
    global CHECKS
    CHECKS += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not condition else ""), flush=True)
    if not condition:
        FAILURES.append(f"{name}: {detail}")
    return bool(condition)


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def call(base: str, method: str, path: str, body=None, timeout: float = 30.0):
    url = base + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8", errors="replace")
    elapsed = time.time() - started
    try:
        parsed = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = {"_raw": raw[:500]}
    return status, parsed, elapsed


def wait_health(base: str, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _, _ = call(base, "GET", "/api/health", timeout=5)
            if status == 200:
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def wait_revision(base: str, rid: str, timeout: float = 25.0,
                  terminal=("done", "failed", "cancelled")):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        status, parsed, _ = call(base, "GET", f"/api/revisions/{rid}", timeout=10)
        last = (parsed or {}).get("revision")
        pc = (last or {}).get("precheck") or {}
        if pc.get("status") in terminal:
            return last
        time.sleep(0.2)
    raise AssertionError(f"revision {rid} did not reach {terminal}: "
                         + json.dumps((last or {}).get("precheck"), ensure_ascii=False)[:500])


class GunicornServer:
    def __init__(self, port: int, data_dir: str, extra_env: dict[str, str], tag: str):
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.data_dir = data_dir
        self.extra_env = extra_env
        self.tag = tag
        self.log_path = os.path.join(data_dir, f"server-{tag}.log")
        self.proc: subprocess.Popen | None = None
        self.log_fh = None

    def start(self) -> None:
        env = os.environ.copy()
        env["DATA_DIR"] = self.data_dir
        env["PYTHONUNBUFFERED"] = "1"
        # Explicit defaults so a parent shell's drill vars cannot leak.
        env.setdefault("ICU_PRECHECK_DELAY_MS", "0")
        env.setdefault("ICU_PRECHECK_FAIL", "0")
        env.update(self.extra_env)
        self.log_fh = open(self.log_path, "ab")
        self.log_fh.write(
            f"\n===== server[{self.tag}] starting on port {self.port} "
            f"at {time.strftime('%Y-%m-%d %H:%M:%S')} env={self.extra_env} =====\n".encode()
        )
        self.log_fh.flush()
        cmd = [sys.executable, "-m", "gunicorn",
               "--bind", f"127.0.0.1:{self.port}",
               "--workers", "1", "--threads", "8",
               "--timeout", "120",
               "--access-logfile", "-", "--error-logfile", "-",
               "app.wsgi:app"]
        self.proc = subprocess.Popen(
            cmd, cwd=ROOT, env=env, stdout=self.log_fh, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        if not wait_health(self.base):
            self.stop()
            raise RuntimeError(f"[{self.tag}] server did not become healthy; see {self.log_path}")
        print(f"  server[{self.tag}] up on {self.base} (data={self.data_dir}, "
              f"env={self.extra_env}) log={self.log_path}", flush=True)

    def stop(self, sig=signal.SIGTERM, wait: float = 15.0) -> None:
        if self.proc is None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self.proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            self.proc.wait(timeout=10)
        if self.log_fh:
            self.log_fh.close()
        self.proc = None

    def restart(self, extra_env: dict[str, str]) -> None:
        self.stop()
        self.extra_env = extra_env
        self.start()


def seed_texts(base: str) -> tuple[str, str]:
    _, state, _ = call(base, "GET", "/api/state")
    cur = state["current"]
    return cur["zh"], cur["ru"]


def main() -> int:
    print(f"== slow precheck self-test (python {sys.executable}, root {ROOT}) ==", flush=True)
    workdir = tempfile.mkdtemp(prefix="icu-slow-precheck-")
    slow_dir = os.path.join(workdir, "slow-data")
    fault_dir = os.path.join(workdir, "fault-data")
    os.makedirs(slow_dir, exist_ok=True)
    os.makedirs(fault_dir, exist_ok=True)
    print(f"workdir: {workdir}", flush=True)

    slow_port = free_port()
    fault_port = free_port()
    slow = GunicornServer(slow_port, slow_dir,
                          {"ICU_PRECHECK_DELAY_MS": "3000", "ICU_PRECHECK_FAIL": "0"},
                          "slow")
    fault = GunicornServer(fault_port, fault_dir,
                           {"ICU_PRECHECK_DELAY_MS": "0", "ICU_PRECHECK_FAIL": "1"},
                           "fault")
    try:
        slow.start()
        status, reset, _ = call(slow.base, "POST", "/api/reset")
        check("slow server reset to seed", status == 200 and reset["report"]["summary"]["groups"] == 3)
        zh_seed, ru_seed = seed_texts(slow.base)
        minimal = ru_seed.replace(
            "one {Запись эфира уже посмотрел # зритель.}",
            "one {Запись эфира уже посмотрел # зритель. Ссылка на запись: {replayUrl}}",
        )
        full = minimal.replace("Ведёт эфир {hostName}. ", "")

        # ------------------------------------------------------------ 1) 送审
        t0 = time.time()
        status, rev1, dt = call(slow.base, "POST", "/api/revisions", {
            "ru": minimal, "author": "慢测-送审", "note": "慢预检下送审",
            "tab_id": "tab-slow-1",
        })
        submit_dt = time.time() - t0
        rid1 = (rev1 or {}).get("revision", {}).get("id")
        check("送审 HTTP 200 且立即返回修订号", status == 200 and bool(rid1),
              f"status={status} body={str(rev1)[:200]}")
        check("送审响应不等预检（< 2s，慢预检 3s）", submit_dt < 2.0, f"elapsed={submit_dt:.2f}s")
        check("送审即保存、卡片预检状态 running",
              rev1["revision"]["precheck"]["status"] == "running",
              json.dumps(rev1["revision"].get("precheck"), ensure_ascii=False))

        settled1 = wait_revision(slow.base, rid1, timeout=20)
        pc1 = settled1["precheck"]
        check("慢预检完成后结果自动填回（done）", pc1["status"] == "done",
              json.dumps(pc1, ensure_ascii=False)[:300])
        check("慢预检结论与原预检一致：最小修复可入账、修 2 组",
              pc1["result"]["accepted"] is True
              and len(pc1["result"]["fixed_groups"]) == 2,
              json.dumps(pc1.get("result", {}).get("fixed_groups"), ensure_ascii=False)[:300])
        check("快照锁定送审时上限 100000 / 自动映射",
              settled1["precheck_snapshot"]["max_count"] == 100_000
              and settled1["precheck_snapshot"]["state"] is None)

        # A second "tab" sees the same card + status through /api/state.
        _, state_a, _ = call(slow.base, "GET", "/api/state")
        card_a = next((c for c in state_a["revisions"] if c["id"] == rid1), None)
        check("其他标签页的修订箱可见该卡与预检状态",
              card_a is not None and card_a["precheck"]["status"] == "done"
              and "precheck_stale" in card_a)

        # ------------------------------------------------------------ 2) 换稿
        status, rev2, _ = call(slow.base, "POST", "/api/revisions", {
            "ru": minimal, "author": "慢测-换稿", "tab_id": "tab-slow-2",
        })
        rid2 = rev2["revision"]["id"]
        check("换稿前第二张卡进入 running",
              rev2["revision"]["precheck"]["status"] == "running")

        # While rid2's 3s job is in flight, change cap + explicit mapping.
        explicit_cfg = {
            "zh": {"var": "scene", "live": "live", "replay": "replay", "locale": "zh"},
            "ru": {"var": "scene", "live": "live", "replay": "replay", "locale": "ru"},
        }
        status, saved, _ = call(slow.base, "PUT", "/api/current", {
            "zh": zh_seed, "ru": ru_seed, "max_count": 50_000,
            "state_cfg": explicit_cfg, "actor": "慢测-换设置",
        })
        check("换设置保存成功（上限 50000 + 自定义映射）", status == 200,
              f"status={status} body={str(saved)[:200]}")

        settled2 = wait_revision(slow.base, rid2, timeout=20)
        check("rid2 预检仍按旧快照完成", settled2["precheck"]["status"] == "done")
        stale2 = settled2.get("precheck_stale") or {}
        check("换设置后卡片注明旧设置（max_count + state_cfg）",
              stale2.get("stale") and "max_count" in stale2.get("reasons", [])
              and "state_cfg" in stale2.get("reasons", [])
              and {"人数上限", "状态键映射"} <= set(stale2.get("labels", [])),
              json.dumps(stale2, ensure_ascii=False))
        check("rid2 结论确实基于旧上限快照",
              settled2["precheck_snapshot"]["max_count"] == 100_000
              and settled2["precheck_snapshot"]["state"] is None)

        # Now also swap the active Russian draft text to the minimal fix.
        status, _, _ = call(slow.base, "PUT", "/api/current", {
            "zh": zh_seed, "ru": minimal, "max_count": 50_000,
            "state_cfg": explicit_cfg, "actor": "慢测-换稿",
        })
        check("换俄文现用稿保存成功", status == 200)
        _, state_b, _ = call(slow.base, "GET", "/api/state")
        card1_now = next(c for c in state_b["revisions"] if c["id"] == rid1)
        stale1 = card1_now["precheck_stale"]
        check("已完成的旧卡也标注旧稿 / 旧设置（ru+max+cfg）",
              stale1["stale"] and {"ru", "max_count", "state_cfg"} <= set(stale1["reasons"]),
              json.dumps(stale1, ensure_ascii=False))

        # A revision submitted after the swap snapshots the NEW draft/settings.
        status, rev3, _ = call(slow.base, "POST", "/api/revisions", {
            "ru": minimal, "author": "慢测-换稿后", "tab_id": "tab-slow-3",
        })
        rid3 = rev3["revision"]["id"]
        snap3 = rev3["revision"]["precheck_snapshot"]
        check("换稿后新修订的快照使用新稿 / 新设置",
              snap3["max_count"] == 50_000 and snap3["state"] == explicit_cfg
              and snap3["ru"] == minimal,
              json.dumps({k: snap3.get(k) for k in ("max_count", "state")}, ensure_ascii=False)[:200])
        wait_revision(slow.base, rid3, timeout=20)

        # ------------------------------------------------------------ 3) 退回
        status, rev4, _ = call(slow.base, "POST", "/api/revisions", {
            "ru": minimal, "author": "慢测-待退", "tab_id": "tab-slow-4",
        })
        rid4 = rev4["revision"]["id"]
        check("退回场景卡片已创建且预检 running",
              rev4["revision"]["precheck"]["status"] == "running")
        # Reject well before the 3s precheck completes.
        status, rej4, dt_rej = call(slow.base, "POST",
                                   f"/api/revisions/{rid4}/reject",
                                   {"reason": "慢预检未完成，校对先行退回"})
        check("预检完成前退回成功（200）", status == 200
              and rej4["revision"]["status"] == "rejected",
              f"status={status} body={str(rej4)[:200]}")
        check("退回响应把预检标记为 cancelled",
              rej4["revision"]["precheck"]["status"] == "cancelled",
              json.dumps(rej4["revision"].get("precheck"), ensure_ascii=False))
        # Wait out the slow job window plus analysis time.
        time.sleep(4.5)
        status, detail4, _ = call(slow.base, "GET", f"/api/revisions/{rid4}")
        pc4 = detail4["revision"]["precheck"]
        check("迟到的预检结果被舍弃：仍 cancelled 且无 result",
              detail4["revision"]["status"] == "rejected"
              and pc4["status"] == "cancelled" and "result" not in pc4,
              json.dumps(pc4, ensure_ascii=False)[:300])
        _, state_c, _ = call(slow.base, "GET", "/api/state")
        ledgers = state_c["ledger"]
        check("被舍弃的预检不写 precheck_done 台账",
              not any(e["kind"] == "revision_precheck_done"
                      and e.get("detail", {}).get("revision_id") == rid4 for e in ledgers))
        check("退回原因持久化并可见",
              next(c for c in state_c["revisions"] if c["id"] == rid4)["reason"]
              == "慢预检未完成，校对先行退回")

        # ------------------------------------------------------------ 4) 重启
        status, rev5, _ = call(slow.base, "POST", "/api/revisions", {
            "ru": full, "author": "慢测-重启恢复", "tab_id": "tab-slow-5",
        })
        rid5 = rev5["revision"]["id"]
        check("重启场景卡片已创建（full 修复候选）",
              rev5["revision"]["precheck"]["status"] == "running")
        # Let the marker hit disk and the job enter its slow sleep.
        time.sleep(1.2)
        check("重启前 rid5 仍在预检中",
              (call(slow.base, "GET", f"/api/revisions/{rid5}")[1]["revision"]
               ["precheck"]["status"]) == "running")

        print("  -- killing slow server to simulate restart --", flush=True)
        slow.stop()
        check("慢服务器进程已停止", slow.proc is None)

        # Restart on the SAME port + SAME data dir, now with a fast precheck.
        slow.restart({"ICU_PRECHECK_DELAY_MS": "0", "ICU_PRECHECK_FAIL": "0"})
        check("重启后健康检查通过", wait_health(slow.base, timeout=40))

        recovered = wait_revision(slow.base, rid5, timeout=25)
        check("重启后未完预检自动恢复并完成（done）",
              recovered["precheck"]["status"] == "done",
              json.dumps(recovered.get("precheck"), ensure_ascii=False)[:300])
        check("原修订号照用（id 不变、仍为 pending）",
              recovered["id"] == rid5 and recovered["status"] == "pending")
        check("恢复的预检按持久化快照（换稿后基线）判定 full 可入账",
              recovered["precheck"]["result"]["accepted"] is True
              and len(recovered["precheck"]["result"]["fixed_groups"]) >= 1,
              json.dumps(recovered["precheck"].get("result", {}).get("fixed_groups"),
                         ensure_ascii=False)[:300])

        _, state_d, _ = call(slow.base, "GET", "/api/state")
        ids_d = {c["id"] for c in state_d["revisions"]}
        check("重启后修订箱仍含全部历史卡（rid1..rid5）",
              {rid1, rid2, rid3, rid4, rid5} <= ids_d)
        card4_after = next(c for c in state_d["revisions"] if c["id"] == rid4)
        check("重启后已退回卡保持退回且不复活预检",
              card4_after["status"] == "rejected"
              and card4_after["precheck"]["status"] == "cancelled")

        # Accept the recovered revision against the then-current draft
        # (baseline = minimal fix; candidate = full -> repairs hostName group).
        status, acc5, _ = call(slow.base, "POST", f"/api/revisions/{rid5}/accept")
        check("恢复后的修订可正常入账（按当时现用稿闸门）",
              status == 200 and acc5.get("ok") is True
              and acc5["report"]["summary"]["groups"] == 0,
              f"status={status} body={str(acc5)[:300]}")

        slow.stop()

        # ------------------------------------------------------------ 5) 失败
        fault.start()
        call(fault.base, "POST", "/api/reset")
        status, frev, _ = call(fault.base, "POST", "/api/revisions", {
            "ru": minimal, "author": "故障注入译员", "tab_id": "tab-fault",
        })
        fid = frev["revision"]["id"]
        failed = wait_revision(fault.base, fid, timeout=15, terminal=("failed",))
        check("预检出错标明 failed 且带错误信息",
              failed["precheck"]["status"] == "failed"
              and "故障注入" in (failed["precheck"]["error"] or ""),
              json.dumps(failed["precheck"], ensure_ascii=False)[:300])
        check("预检失败时修订仍为 pending 可处理", failed["status"] == "pending")
        status, facc, _ = call(fault.base, "POST", f"/api/revisions/{fid}/accept")
        check("预检失败后入账仍成功（入账走实时闸门）",
              status == 200 and facc.get("ok") is True
              and "Ссылка на запись: {replayUrl}" in facc["current"]["ru"],
              f"status={status} body={str(facc)[:300]}")
        _, fstate, _ = call(fault.base, "GET", "/api/state")
        check("失败台账已记录 revision_precheck_failed",
              any(e["kind"] == "revision_precheck_failed"
                  and e.get("detail", {}).get("revision_id") == fid
                  for e in fstate["ledger"]))
        fault.stop()

    finally:
        slow.stop()
        fault.stop()
        if KEEP:
            print(f"保留自测目录：{workdir}", flush=True)
        else:
            import shutil
            shutil.rmtree(workdir, ignore_errors=True)

    print(f"\n== slow precheck: {CHECKS} checks, {len(FAILURES)} failure(s) ==", flush=True)
    if FAILURES:
        print("FAILED:")
        for f in FAILURES:
            print(" -", f)
        return 1
    print("ALL SLOW PRECHECK CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
