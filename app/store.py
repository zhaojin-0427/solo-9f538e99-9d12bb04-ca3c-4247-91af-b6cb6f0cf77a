"""JSON-file persistence for current drafts, revision inbox and ledger.

A single process (gunicorn with 1 worker / Flask dev server) owns the file;
a re-entrant lock serialises mutations and writes are atomic
(temp file + os.replace).  A bind-mounted ``data/`` directory keeps state
across ``docker compose restart`` / container recreation when the same host
directory is mounted.
"""
from __future__ import annotations

import copy
import json
import os
import threading
import uuid
from typing import Any

from .seed import initial_data, now_iso


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


class Store:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        self._data: dict[str, Any] | None = None
        self._load()

    # ------------------------------------------------------------- persistence
    def _load(self) -> None:
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    self._data = json.load(fh)
                if not isinstance(self._data, dict) or "current" not in self._data:
                    raise ValueError("store file missing 'current'")
                if self._migrate_locked():
                    self._save_locked()
                return
            except (json.JSONDecodeError, ValueError, OSError):
                # Keep a broken file aside instead of silently destroying it.
                backup = self.path + ".broken." + new_id("bak")
                try:
                    os.replace(self.path, backup)
                except OSError:
                    pass
        self._data = initial_data()
        self._save_locked()

    def _migrate_locked(self) -> bool:
        """Backfill async-precheck fields for stores written by older versions.

        Returns True when the document was changed and must be persisted.
        """
        changed = False
        if not isinstance(self._data.get("rev_seq"), int):
            self._data["rev_seq"] = len(self._data.get("revisions") or [])
            changed = True
        for rev in self._data.get("revisions") or []:
            if not isinstance(rev, dict):
                continue
            if "seq" not in rev:
                rev["seq"] = None
                changed = True
            if "precheck_snapshot" not in rev:
                cur = self._data.get("current") or {}
                rev["precheck_snapshot"] = {
                    "zh": cur.get("zh") or "",
                    "ru": cur.get("ru") or "",
                    "max_count": int(cur.get("max_count") or 0),
                    "state": cur.get("state"),
                    "captured_at": rev.get("created_at"),
                    "current_updated_at": cur.get("updated_at"),
                    "legacy": True,
                }
                changed = True
            pc = rev.get("precheck")
            if not isinstance(pc, dict):
                # Old flow ran the gate synchronously and stored it as ``gate``.
                rev["precheck"] = {
                    "status": "done" if rev.get("gate") is not None else "failed",
                    "attempt": 1,
                    "started_at": rev.get("created_at"),
                    "finished_at": rev.get("decided_at") or rev.get("created_at"),
                    "error": None if rev.get("gate") is not None
                    else "历史修订缺少预检结果，请以入账时的现用稿校验为准",
                    "result": rev.get("gate"),
                    "migrated": True,
                }
                changed = True
        return changed

    def _save_locked(self) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return copy.deepcopy(self._data)

    # ------------------------------------------------------------------ ledger
    def add_ledger(self, kind: str, detail: dict[str, Any]) -> dict[str, Any]:
        entry = {"id": new_id("L"), "ts": now_iso(), "kind": kind, "detail": detail}
        self._data["ledger"].append(entry)
        self._save_locked()
        return entry

    # ----------------------------------------------------------------- current
    def get_current(self) -> dict[str, Any]:
        with self.lock:
            return copy.deepcopy(self._data["current"])

    def save_current(self, zh: str, ru: str, max_count: int,
                      state_cfg: dict[str, Any] | None, actor: str = "editor") -> dict[str, Any]:
        with self.lock:
            ts = now_iso()
            self._data["current"] = {
                "zh": zh,
                "ru": ru,
                "max_count": int(max_count),
                "state": state_cfg,
                "updated_at": ts,
                "updated_by": actor,
            }
            self.add_ledger(
                "current_saved",
                {"actor": actor, "max_count": int(max_count),
                 "zh_chars": len(zh), "ru_chars": len(ru)},
            )
            return copy.deepcopy(self._data["current"])

    def set_current_ru(self, ru: str, revision_id: str, actor: str) -> dict[str, Any]:
        """Promote an accepted Russian revision to the active draft."""
        with self.lock:
            ts = now_iso()
            self._data["current"]["ru"] = ru
            self._data["current"]["updated_at"] = ts
            self._data["current"]["updated_by"] = actor
            self.add_ledger(
                "accepted_into_current",
                {"revision_id": revision_id, "actor": actor, "ru_chars": len(ru)},
            )
            return copy.deepcopy(self._data["current"])

    # --------------------------------------------------------------- revisions
    def add_revision(self, ru: str, author: str, note: str, tab_id: str,
                     snapshot: dict[str, Any]) -> dict[str, Any]:
        """Persist a newly submitted revision.

        The syntax check has already passed in the route.  The card is saved
        with a ``running`` pre-check marker and the full submission-time
        snapshot; the caller enqueues the background job.  The revision id is
        the stable 修订号 returned to the translator immediately.
        """
        with self.lock:
            ts = now_iso()
            seq = int(self._data.get("rev_seq") or 0) + 1
            self._data["rev_seq"] = seq
            rev = {
                "id": new_id("rev"),
                "seq": seq,
                "tab_id": tab_id or "",
                "author": author or "匿名译员",
                "note": note or "",
                "ru": ru,
                "created_at": ts,
                "status": "pending",  # pending | accepted | rejected
                "decided_at": None,
                "reason": "",
                "examples": [],
                # Accept-time gate result (written by decide_revision); the
                # submission-time background pre-check lives in ``precheck``.
                "gate": None,
                "precheck": {
                    "status": "running",  # running | done | failed | cancelled
                    "attempt": 1,
                    "started_at": ts,
                    "finished_at": None,
                    "error": None,
                },
                "precheck_snapshot": snapshot,
            }
            self._data["revisions"].append(rev)
            self.add_ledger(
                "revision_submitted",
                {"revision_id": rev["id"], "seq": seq, "author": rev["author"],
                 "tab_id": rev["tab_id"], "ru_chars": len(ru),
                 "precheck": "background",
                 "snapshot_max_count": int(snapshot.get("max_count") or 0)},
            )
            return copy.deepcopy(rev)

    def get_revision(self, revision_id: str) -> dict[str, Any] | None:
        with self.lock:
            for rev in self._data["revisions"]:
                if rev["id"] == revision_id:
                    return copy.deepcopy(rev)
        return None

    def list_revisions(self) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(self._data["revisions"])

    def recover_prechecks(self) -> list[str]:
        """Ids of pending cards whose background pre-check never finished.

        Used at process startup: a job may have died with the process while
        its marker was still ``running``.  Decided cards (rejected / accepted
        before completion) are never re-run.
        """
        with self.lock:
            ids = []
            for rev in self._data["revisions"]:
                pc = rev.get("precheck") or {}
                if rev.get("status") == "pending" and pc.get("status") == "running":
                    ids.append(rev["id"])
            return ids

    def note_precheck_recovery(self, revision_id: str) -> None:
        """Mark a running pre-check as a restart-recovered attempt."""
        with self.lock:
            for rev in self._data["revisions"]:
                if rev["id"] != revision_id:
                    continue
                pc = rev.get("precheck") or {}
                if rev.get("status") == "pending" and pc.get("status") == "running":
                    rev["precheck"] = {
                        **pc,
                        "attempt": int(pc.get("attempt") or 1) + 1,
                        "recovered": True,
                        "started_at": now_iso(),
                    }
                    self._save_locked()
                return

    def complete_precheck(self, revision_id: str, result: dict[str, Any]) -> bool:
        """Fill the pre-check result onto the card.

        Fencing: the result is applied only while the card is still
        ``pending`` and its marker is ``running``.  If the proofreader already
        rejected (or accepted) the card, the late result is discarded and
        this returns ``False``.
        """
        with self.lock:
            for rev in self._data["revisions"]:
                if rev["id"] != revision_id:
                    continue
                pc = rev.get("precheck") or {}
                if rev.get("status") != "pending" or pc.get("status") != "running":
                    return False
                rev["precheck"] = {
                    **pc,
                    "status": "done",
                    "finished_at": now_iso(),
                    "error": None,
                    "result": result,
                }
                self.add_ledger(
                    "revision_precheck_done",
                    {"revision_id": revision_id, "seq": rev.get("seq"),
                     "accepted": bool(result.get("accepted")),
                     "fixed_groups": len(result.get("fixed_groups") or []),
                     "reasons": len(result.get("reasons") or [])},
                )
                return True
            return False

    def fail_precheck(self, revision_id: str, error: str) -> bool:
        """Mark a pre-check as failed (the revision itself stays processable)."""
        with self.lock:
            for rev in self._data["revisions"]:
                if rev["id"] != revision_id:
                    continue
                pc = rev.get("precheck") or {}
                if rev.get("status") != "pending" or pc.get("status") != "running":
                    return False
                rev["precheck"] = {
                    **pc,
                    "status": "failed",
                    "finished_at": now_iso(),
                    "error": str(error)[:1000],
                }
                self.add_ledger(
                    "revision_precheck_failed",
                    {"revision_id": revision_id, "seq": rev.get("seq"),
                     "error": str(error)[:300]},
                )
                return True
            return False

    def decide_revision(self, revision_id: str, status: str, reason: str = "",
                       examples: list[dict[str, Any]] | None = None,
                       gate: dict[str, Any] | None = None) -> dict[str, Any] | None:
        with self.lock:
            for rev in self._data["revisions"]:
                if rev["id"] == revision_id:
                    rev["status"] = status
                    rev["decided_at"] = now_iso()
                    rev["reason"] = reason
                    if examples is not None:
                        rev["examples"] = examples
                    if gate is not None:
                        rev["gate"] = gate
                    # A decision made while the background pre-check is still
                    # running terminates it: any late result must be discarded.
                    pc = rev.get("precheck") or {}
                    precheck_cancelled = False
                    if isinstance(pc, dict) and pc.get("status") == "running":
                        rev["precheck"] = {
                            **pc,
                            "status": "cancelled",
                            "finished_at": now_iso(),
                            "error": None,
                            "discarded_late_result": True,
                        }
                        precheck_cancelled = True
                    self.add_ledger(
                        "revision_" + status,
                        {"revision_id": revision_id, "reason": reason[:500],
                         "examples": len(examples or []),
                         "precheck_cancelled": precheck_cancelled},
                    )
                    return copy.deepcopy(rev)
        return None

    def reset(self) -> dict[str, Any]:
        with self.lock:
            self._data = initial_data()
            self._save_locked()
            return copy.deepcopy(self._data)
