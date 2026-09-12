"""Tiny in-memory job runner with per-worker watchdogs and cancellation.

Archive/refresh runs can take minutes (media downloads), so they run on a
daemon thread and the web UI polls /api/jobs/<id> for progress. Jobs are
kept in memory only — a restart clears them, which is fine for a local tool.
"""

import logging
import threading
import time
import uuid

from datetime import datetime, timezone
from typing import Callable, Dict, Optional

log = logging.getLogger("igarchive")

ProgressFn = Callable[[float, str], None]
ActivityFn = Callable[[str, Optional[str]], None]
IsCancelledFn = Callable[[], bool]
JobFn = Callable[[ProgressFn, ActivityFn, IsCancelledFn], None]


class JobCancelled(Exception):
    """Raised inside a job (and propagated through worker threads) when the
    user cancels the run from the UI."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# A worker whose activity tile hasn't changed for this long is considered
# hung: it gets flagged and its thread marked cancelled. The archiver loops
# check the cancel event between requests so the stall actually unwinds.
STALL_LIMIT_SECONDS = 300
WATCHDOG_TICK_SECONDS = 15


class JobManager:
    def __init__(self) -> None:
        self._jobs: Dict[str, dict] = {}
        self._lock = threading.Lock()
        self._watchdog: Optional[threading.Thread] = None

    def start(self, title: str, fn: JobFn) -> str:
        jid = uuid.uuid4().hex[:12]
        cancel_event = threading.Event()
        with self._lock:
            self._jobs[jid] = {
                "id": jid, "title": title, "status": "running",
                "progress": 0.0, "message": "Starting\u2026", "created": utcnow(),
                "activity": {},  # worker name -> {"msg", "since", "epoch"}
                "cancelled": False,
            }

        def run() -> None:
            try:
                def report(pct: float, msg: str) -> None:
                    with self._lock:
                        j = self._jobs.get(jid)
                        if j:
                            j["progress"] = max(0.0, min(100.0, pct))
                            j["message"] = msg

                def activity(worker: str, msg: Optional[str]) -> None:
                    """Per-worker status line. msg=None marks the worker done
                    (its tile disappears from the UI)."""
                    with self._lock:
                        j = self._jobs.get(jid)
                        if not j:
                            return
                        act = j["activity"]
                        if msg is None:
                            act.pop(worker, None)
                        else:
                            act[worker] = {"msg": str(msg)[:120], "since": utcnow(),
                                           "epoch": time.time()}

                fn(report, activity, lambda: self.is_cancelled(jid))
                with self._lock:
                    j = self._jobs.get(jid)
                    if j:
                        j["status"] = "done"
                        j["progress"] = 100.0
                        j["message"] = "Finished"
                        j["finished"] = utcnow()
            except JobCancelled:
                with self._lock:
                    j = self._jobs.get(jid)
                    if j:
                        j["status"] = "cancelled"
                        # distinguish a real user cancel from the watchdog's
                        # stall-kill — "Cancelled by user" was shown even when
                        # the watchdog had stopped a hung run
                        j["message"] = j.pop("cancel_reason", None) or "Cancelled by user"
                        j["finished"] = utcnow()
                        j["activity"] = {}
            except Exception as e:  # noqa: BLE001 — surface any failure to the UI
                with self._lock:
                    j = self._jobs.get(jid)
                    if j:
                        j["status"] = "error"
                        j["message"] = str(e)
                        j["finished"] = utcnow()

        threading.Thread(target=run, daemon=True, name=f"job-{jid}").start()
        self._ensure_watchdog()
        return jid

    def cancel(self, jid: str) -> bool:
        """Mark a running job cancelled. Worker threads observe the event at
        their next checkpoint (between HTTP requests) and unwind; the main
        job thread converts the resulting JobCancelled into status='cancelled'."""
        with self._lock:
            j = self._jobs.get(jid)
            if not j or j["status"] != "running":
                return False
            j["cancelled"] = True
            j["message"] = "Cancelling\u2026"
            j["cancel_reason"] = "Cancelled by user"
        return True

    def _ensure_watchdog(self) -> None:
        if self._watchdog and self._watchdog.is_alive():
            return
        self._watchdog = threading.Thread(
            target=self._watchdog_loop, daemon=True, name="job-watchdog")
        self._watchdog.start()

    def _watchdog_loop(self) -> None:
        """Every few seconds, find running jobs whose per-worker activity
        tiles have been static longer than STALL_LIMIT_SECONDS and cancel
        those jobs — a hung HTTP call otherwise blocks the whole run forever.
        Module-level STALL_LIMIT_SECONDS / WATCHDOG_TICK_SECONDS are read
        each tick so tests can shrink them."""
        while True:
            time.sleep(globals()["WATCHDOG_TICK_SECONDS"])
            with self._lock:
                stalled = []
                for j in self._jobs.values():
                    if j["status"] != "running" or j.get("cancelled"):
                        continue
                    now = time.time()
                    for w, a in (j.get("activity") or {}).items():
                        epoch = a.get("epoch") or 0
                        if now - epoch > globals()["STALL_LIMIT_SECONDS"]:
                            stalled.append((j["id"], w, j["title"], a.get("msg")))
                            j["cancelled"] = True
                            j["cancel_reason"] = (f"Auto-cancelled — worker '{w}' "
                                                  f"stuck on '{a.get('msg', '')[:60]}'")
                            j["message"] = (f"Cancelling — worker '{w}' stuck: "
                                            f"{a.get('msg', '')[:60]}")
            for jid, w, title, msg in stalled:
                log.warning("job %s (%s): worker '%s' stalled on '%s' — cancelling",
                            jid, title, w, msg)

    @staticmethod
    def _snapshot(j: dict) -> dict:
        """A copy safe to hand to API threads: the nested activity dict must
        be copied too, or it mutates under the reader."""
        d = dict(j)
        d["activity"] = {k: dict(v) for k, v in (j.get("activity") or {}).items()}
        return d

    def is_cancelled(self, jid: str) -> bool:
        with self._lock:
            j = self._jobs.get(jid)
            return bool(j and j.get("cancelled"))

    def get(self, jid: str) -> Optional[dict]:
        with self._lock:
            j = self._jobs.get(jid)
            return self._snapshot(j) if j else None

    def list(self, limit: int = 20) -> list:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j["created"], reverse=True)
            return [self._snapshot(j) for j in jobs[:limit]]