"""Tiny in-memory job runner.

Archive/refresh runs can take minutes (media downloads), so they run on a
daemon thread and the web UI polls /api/jobs/<id> for progress. Jobs are
kept in memory only — a restart clears them, which is fine for a local tool.
"""

import threading
import uuid

from datetime import datetime, timezone
from typing import Callable, Dict, Optional

ProgressFn = Callable[[float, str], None]
ActivityFn = Callable[[str, Optional[str]], None]
JobFn = Callable[[ProgressFn, ActivityFn], None]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class JobManager:
    def __init__(self) -> None:
        self._jobs: Dict[str, dict] = {}
        self._lock = threading.Lock()

    def start(self, title: str, fn: JobFn) -> str:
        jid = uuid.uuid4().hex[:12]
        with self._lock:
            self._jobs[jid] = {
                "id": jid, "title": title, "status": "running",
                "progress": 0.0, "message": "Starting\u2026", "created": utcnow(),
                "activity": {},  # worker name -> {"msg", "since"}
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
                            act[worker] = {"msg": str(msg)[:120], "since": utcnow()}

                fn(report, activity)
                with self._lock:
                    j = self._jobs.get(jid)
                    if j:
                        j["status"] = "done"
                        j["progress"] = 100.0
                        j["message"] = "Finished"
                        j["finished"] = utcnow()
            except Exception as e:  # noqa: BLE001 — surface any failure to the UI
                with self._lock:
                    j = self._jobs.get(jid)
                    if j:
                        j["status"] = "error"
                        j["message"] = str(e)
                        j["finished"] = utcnow()

        threading.Thread(target=run, daemon=True, name=f"job-{jid}").start()
        return jid

    @staticmethod
    def _snapshot(j: dict) -> dict:
        """A copy safe to hand to API threads: the nested activity dict must
        be copied too, or it mutates under the reader."""
        d = dict(j)
        d["activity"] = {k: dict(v) for k, v in (j.get("activity") or {}).items()}
        return d

    def get(self, jid: str) -> Optional[dict]:
        with self._lock:
            j = self._jobs.get(jid)
            return self._snapshot(j) if j else None

    def list(self, limit: int = 20) -> list:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j["created"], reverse=True)
            return [self._snapshot(j) for j in jobs[:limit]]