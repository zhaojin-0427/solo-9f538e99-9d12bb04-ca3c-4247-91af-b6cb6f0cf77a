"""Asynchronous revision pre-check (后台预检).

When a translator submits a Russian revision the HTTP request only runs the
synchronous ICU syntax check, persists the card and returns the revision id
immediately ("语法检查通过并保存后就给修订号，无需等预检").  The actual
pre-check — the same :func:`app.gate.gate_check` that used to run inside the
submit request — is then executed by a single background worker thread using
the *snapshot* of the China/Russia active drafts, the state-key mapping and
the max viewer count captured at submission time.

Design points required by the workflow:

* The snapshot (full ``zh`` / ``ru`` texts, ``max_count`` and ``state_cfg``)
  is persisted on the revision, so a process restart can re-run the exact same
  pre-check and the original revision id stays in use.
* Results are written back through :meth:`Store.complete_precheck`, which
  fences on the revision still being ``pending`` with the pre-check still
  ``running``.  A card rejected (or accepted) before the job finishes has
  its pre-check marked ``cancelled``; a late result is discarded.
* A pre-check that raises is marked ``failed`` with the error message; the
  revision stays actionable (accept runs the real gate against the *current*
  drafts at accept time; manual reject is always available).
* ``PrecheckManager.start`` recovers every ``pending`` revision whose
  pre-check marker is still ``running`` (process died mid-job) and re-enqueues
  it.
* Test / drill knobs (environment variables, also constructor parameters):
  ``ICU_PRECHECK_DELAY_MS`` slows every job down, ``ICU_PRECHECK_FAIL=1``
  makes every job fail.  The Docker Compose file passes both through with
  safe defaults (``0`` / off).
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import traceback
from typing import Any

from .gate import gate_check
from .seed import now_iso

PC_RUNNING = "running"
PC_DONE = "done"
PC_FAILED = "failed"
PC_CANCELLED = "cancelled"

STALENESS_LABELS = {
    "zh": "中文源稿",
    "ru": "俄文现用稿",
    "max_count": "人数上限",
    "state_cfg": "状态键映射",
}

_SENTINEL = object()


def env_delay_ms() -> float:
    """Read the slow-precheck delay (milliseconds) from the environment."""
    raw = os.environ.get("ICU_PRECHECK_DELAY_MS", "0")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 0.0
    return max(0, value) / 1000.0


def env_fail_enabled() -> bool:
    return str(os.environ.get("ICU_PRECHECK_FAIL", "0")).strip().lower() in (
        "1", "true", "yes", "on",
    )


def canonical_cfg(cfg: Any) -> str:
    """Stable JSON form of a state mapping (``None`` and ``{}`` both mean auto)."""
    if not cfg:
        return ""
    return json.dumps(cfg, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def build_snapshot(current: dict[str, Any]) -> dict[str, Any]:
    """Capture the submission-time baseline settings from the active draft."""
    return {
        "zh": current.get("zh") or "",
        "ru": current.get("ru") or "",
        "max_count": int(current.get("max_count") or 0),
        "state": current.get("state"),
        "captured_at": now_iso(),
        "current_updated_at": current.get("updated_at"),
    }


def snapshot_staleness(rev: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Compare the revision's submission snapshot with the live current draft.

    Returns ``{"stale": bool, "reasons": [...keys...], "labels": [...中文...]}``.
    The conclusion stored on a ``done`` pre-check was computed from the
    snapshot; whenever the active drafts or settings differ the card must say
    so ("结论用的是旧稿或旧设置").
    """
    snap = rev.get("precheck_snapshot") or {}
    reasons: list[str] = []
    if snap.get("zh", "") != (current.get("zh") or ""):
        reasons.append("zh")
    if snap.get("ru", "") != (current.get("ru") or ""):
        reasons.append("ru")
    try:
        snap_max = int(snap.get("max_count") or 0)
    except (TypeError, ValueError):
        snap_max = -1
    try:
        cur_max = int(current.get("max_count") or 0)
    except (TypeError, ValueError):
        cur_max = -2
    if snap_max != cur_max:
        reasons.append("max_count")
    if canonical_cfg(snap.get("state")) != canonical_cfg(current.get("state")):
        reasons.append("state_cfg")
    return {
        "stale": bool(reasons),
        "reasons": reasons,
        "labels": [STALENESS_LABELS[r] for r in reasons if r in STALENESS_LABELS],
    }


class PrecheckManager:
    """Single background worker serialising pre-check jobs for one process."""

    def __init__(self, store: Any, delay: float | None = None,
                 fail: bool | None = None) -> None:
        self.store = store
        # Constructor arguments take precedence (unit tests); None => env.
        self.delay = env_delay_ms() if delay is None else max(0.0, float(delay))
        self.fail = env_fail_enabled() if fail is None else bool(fail)
        self._q: "queue.Queue[Any]" = queue.Queue()
        self._queued: set[str] = set()
        self._queued_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Recover interrupted jobs and start the worker thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        recovered = self.store.recover_prechecks()
        for rid in recovered:
            if hasattr(self.store, "note_precheck_recovery"):
                self.store.note_precheck_recovery(rid)
            self.submit(rid)
        self._thread = threading.Thread(
            target=self._worker_loop, name="icu-precheck", daemon=True,
        )
        self._thread.start()

    def shutdown(self, timeout: float = 2.0) -> None:
        """Ask the worker to stop; queued jobs are abandoned (daemon thread)."""
        self._stop.set()
        try:
            self._q.put_nowait(_SENTINEL)
        except queue.Full:  # pragma: no cover - unbounded queue
            pass
        thread = self._thread
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=timeout)

    # ------------------------------------------------------------------ enqueue
    def submit(self, revision_id: str) -> None:
        """Enqueue a revision for background pre-check (duplicates coalesced)."""
        with self._queued_lock:
            if revision_id in self._queued:
                return
            self._queued.add(revision_id)
        self._q.put(revision_id)

    def pending_count(self) -> int:
        return self._q.qsize()

    # ------------------------------------------------------------------ worker
    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is _SENTINEL:
                break
            rid = str(item)
            try:
                self._run_job(rid)
            except Exception as exc:  # never let the worker thread die
                traceback.print_exc()
                try:
                    self.store.fail_precheck(rid, f"后台预检发生未预期错误：{exc}")
                except Exception:
                    traceback.print_exc()
            finally:
                with self._queued_lock:
                    self._queued.discard(rid)
                self._q.task_done()

    def _run_job(self, rid: str) -> None:
        rev = self.store.get_revision(rid)
        if rev is None:
            return  # reset wiped the card; nothing to fill
        snapshot = rev.get("precheck_snapshot") or {}
        if not snapshot:
            # Defensive fallback for records created before snapshots existed.
            current = self.store.get_current()
            snapshot = build_snapshot(current)

        # Slow-precheck drill hook: the marker stays "running" (and the card
        # shows 预检中) for this window, so callers can reject / restart.
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError(
                "已开启 ICU_PRECHECK_FAIL 故障注入，预检按计划失败"
                "（修订仍可入账 / 退回）"
            )

        result = gate_check(
            snapshot.get("zh", ""),
            snapshot.get("ru", ""),
            rev.get("ru", ""),
            int(snapshot.get("max_count") or 0),
            snapshot.get("state"),
        )
        # complete_precheck fences on status: a decided card discards the
        # late result (returns False).
        self.store.complete_precheck(rid, result)
