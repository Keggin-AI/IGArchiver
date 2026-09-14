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


class WorkerSkipped(Exception):
    """Raised by the archiver's worker when the watchdog has flagged its
    item as stalled. The worker pool catches this; the item is recorded in
    the job's skipped list instead of killing the whole run."""

    def __init__(self, item: str, msg: str = "") -> None:
        super().__init__(msg or f"worker stalled on {item}")
        self.item = item
        self.msg = msg or f"worker stalled on {item}"


class SkipRegistry:
    """Thread-safe set of items the watchdog has flagged as stalled. The
    archiver's workers consult it at their checkpoints (between HTTP
    requests) and raise WorkerSkipped for their own item only. Pass
    `is_skipped` down into the archiver as its `skip` callback."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: set = set()

    def skip(self, item: str) -> None:
        with self._lock:
            self._items.add(str(item))

    def is_skipped(self, item: str) -> bool:
        with self._lock:
            return str(item) in self._items

    def items(self) -> list:
        with self._lock:
            return sorted(self._items)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# A worker whose activity tile hasn't changed for this long is considered
# hung: it gets flagged and its thread marked cancelled. The archiver loops
# check the cancel event between requests so the stall actually unwinds.
STALL_LIMIT_SECONDS = 300
WATCHDOG_TICK_SECONDS = 15


def _fb_cooldown_active() -> bool:
    """True while Facebook's rate-limit gate is holding every request.
    Imported lazily: archivr.fb imports this module."""
    try:
        from .fb import FB_COOLDOWN
        return bool(FB_COOLDOWN.state().get("active"))
    except Exception:
        return False


class SkipGate:
    """Per-job bridge between the watchdog and the archiver's workers.

    The archiver receives `gate.cancel` as its `cancel` callable and calls it
    at its checkpoints (between HTTP requests). It raises WorkerSkipped when
    the *calling thread's own item* was flagged by the watchdog (the thread's
    current item is tracked through the activity callback), and returns True
    only for a real whole-run cancellation. So a stalled post unwinds just
    its own worker; the rest of the run continues."""

    def __init__(self, mgr: "JobManager", jid: str) -> None:
        self._mgr = mgr
        self._jid = jid
        self.registry = SkipRegistry()
        self._tl = threading.local()

    def wrap_activity(self, activity: ActivityFn) -> ActivityFn:
        """Track each worker thread's current item from its own activity
        calls, so watchdog flags map back to the right thread."""
        def cb(worker: str, msg: Optional[str], item: Optional[str] = None):
            if msg is None:
                self._tl.item = None
            elif item is not None:
                self._tl.item = str(item)
            activity(worker, msg, item)
        return cb

    def cancel(self) -> bool:
        """Checkpoint callable passed to the archiver as its `cancel`.
        Raises WorkerSkipped when the calling thread's item was flagged;
        refreshes the thread's activity tile first, so a healthy worker that
        calls this between every request never trips the watchdog even if a
        single logical step (e.g. a long comment walk) runs past the limit
        between explicit activity updates."""
        if self._mgr.is_cancelled(self._jid):
            return True
        item = getattr(self._tl, "item", None)
        if item is not None:
            if self.registry.is_skipped(item):
                raise WorkerSkipped(item)
            self._mgr.touch_activity(self._jid, item)
        return False


class JobManager:
    def __init__(self) -> None:
        self._jobs: Dict[str, dict] = {}
        self._lock = threading.Lock()
        self._watchdog: Optional[threading.Thread] = None

    def start(self, title: str, fn: JobFn,
              skip_registry: Optional[SkipRegistry] = None,
              meta: Optional[dict] = None) -> str:
        jid = uuid.uuid4().hex[:12]
        cancel_event = threading.Event()
        with self._lock:
            self._jobs[jid] = {
                "id": jid, "title": title, "status": "running",
                "progress": 0.0, "message": "Starting\u2026", "created": utcnow(),
                "activity": {},  # worker name -> {"msg", "since", "epoch"}
                "cancelled": False,
                "skip_registry": skip_registry,
                "result": None,  # fn's return value, kept for rerun actions
                # caller-supplied labels (e.g. {"platform": "facebook"}) so the
                # API can attach platform-specific extras to the right jobs
                "meta": dict(meta or {}),
            }

        def run() -> None:
            try:
                def report(pct: float, msg: str) -> None:
                    with self._lock:
                        j = self._jobs.get(jid)
                        if j:
                            j["progress"] = max(0.0, min(100.0, pct))
                            j["message"] = msg

                def activity(worker: str, msg: Optional[str],
                             item: Optional[str] = None) -> None:
                    """Per-worker status line. msg=None marks the worker done
                    (its tile disappears from the UI). `item` names the thing
                    being worked on (e.g. a post id) so the watchdog can skip
                    exactly that item if this worker stalls."""
                    with self._lock:
                        j = self._jobs.get(jid)
                        if not j:
                            return
                        act = j["activity"]
                        if msg is None:
                            act.pop(worker, None)
                        else:
                            act[worker] = {"msg": str(msg)[:120], "since": utcnow(),
                                           "epoch": time.time(), "item": item}

                result = fn(report, activity, lambda: self.is_cancelled(jid))
                with self._lock:
                    j = self._jobs.get(jid)
                    if j:
                        j["status"] = "done"
                        j["progress"] = 100.0
                        j["message"] = "Finished"
                        j["finished"] = utcnow()
                        j["result"] = result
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

    def start_with_skip(self, title: str, fn, meta: Optional[dict] = None) -> str:
        """Like start(), but the job fn receives a SkipGate-backed cancel
        callable so watchdog stall-flags skip only the stalled item. fn
        signature: (report, activity, cancel, gate) -> result."""
        jid = uuid.uuid4().hex[:12]
        with self._lock:
            self._jobs[jid] = {
                "id": jid, "title": title, "status": "running",
                "progress": 0.0, "message": "Starting\u2026", "created": utcnow(),
                "activity": {},
                "cancelled": False,
                "result": None,
                "meta": dict(meta or {}),
            }
        gate = SkipGate(self, jid)
        with self._lock:
            self._jobs[jid]["gate"] = gate
            self._jobs[jid]["skip_registry"] = gate.registry

        def run() -> None:
            try:
                def report(pct: float, msg: str) -> None:
                    with self._lock:
                        j = self._jobs.get(jid)
                        if j:
                            j["progress"] = max(0.0, min(100.0, pct))
                            j["message"] = msg

                def activity(worker: str, msg: Optional[str],
                             item: Optional[str] = None) -> None:
                    with self._lock:
                        j = self._jobs.get(jid)
                        if not j:
                            return
                        act = j["activity"]
                        if msg is None:
                            act.pop(worker, None)
                        else:
                            act[worker] = {"msg": str(msg)[:120], "since": utcnow(),
                                           "epoch": time.time(), "item": item}

                result = fn(report, gate.wrap_activity(activity), gate.cancel, gate)
                with self._lock:
                    j = self._jobs.get(jid)
                    if j:
                        j["status"] = "done"
                        j["progress"] = 100.0
                        j["message"] = "Finished"
                        j["finished"] = utcnow()
                        j["result"] = result
            except JobCancelled:
                with self._lock:
                    j = self._jobs.get(jid)
                    if j:
                        j["status"] = "cancelled"
                        j["message"] = j.pop("cancel_reason", None) or "Cancelled by user"
                        j["finished"] = utcnow()
                        j["activity"] = {}
            except Exception as e:  # noqa: BLE001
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

    def touch_all_activity(self) -> None:
        """Reset the stall clock of every running job's worker tiles."""
        now = time.time()
        with self._lock:
            for j in self._jobs.values():
                if j.get("status") != "running":
                    continue
                for a in (j.get("activity") or {}).values():
                    a["epoch"] = now

    def _watchdog_loop(self) -> None:
        """Every few seconds, find running jobs whose per-worker activity
        tiles have been static longer than STALL_LIMIT_SECONDS and flag just
        those items as skipped — a hung HTTP call on one post must not kill
        the whole run. The archiver's workers observe the flag through their
        cancel fn and raise WorkerSkipped for that item only.
        Module-level STALL_LIMIT_SECONDS / WATCHDOG_TICK_SECONDS are read
        each tick so tests can shrink them."""
        while True:
            time.sleep(globals()["WATCHDOG_TICK_SECONDS"])
            # While Facebook's rate-limit gate holds every request, a static
            # tile is correct behaviour, not a stall: workers are parked in
            # the cooldown by design. Counting that time as a stall made the
            # watchdog skip every worker mid-comment-walk (and, before the
            # connections went autocommit, left a write transaction open that
            # locked out all the other workers). Give them a fresh clock.
            if _fb_cooldown_active():
                self.touch_all_activity()
            with self._lock:
                stalled = []
                for j in self._jobs.values():
                    if j["status"] != "running" or j.get("cancelled"):
                        continue
                    now = time.time()
                    reg = j.get("skip_registry")
                    # iterate a copy: the gate's activity callback runs on
                    # other threads and the dict must stay stable
                    for w, a in list((j.get("activity") or {}).items()):
                        epoch = a.get("epoch") or 0
                        if now - epoch > globals()["STALL_LIMIT_SECONDS"]:
                            item = a.get("item")
                            reason = (f"worker '{w}' stuck: "
                                      f"{a.get('msg', '')[:60]}")
                            if reg is not None and item:
                                # per-item skip: flag it and move on — the
                                # worker raises WorkerSkipped at its next
                                # checkpoint and the run continues
                                reg.skip(str(item))
                                stalled.append((j["id"], w, j["title"], reason))
                                (j["activity"] or {}).pop(w, None)
                            else:
                                # no item recorded (archiver has no per-item
                                # checkpoints wired) — kill the whole job as
                                # before
                                stalled.append((j["id"], w, j["title"], reason))
                                j["cancelled"] = True
                                j["cancel_reason"] = (
                                    f"Auto-cancelled — worker '{w}' "
                                    f"stuck on '{a.get('msg', '')[:60]}'")
                                j["message"] = (f"Cancelling — worker '{w}' "
                                                f"stuck: {a.get('msg', '')[:60]}")
            for jid, w, title, reason in stalled:
                log.warning("job %s (%s): %s", jid, title, reason)

    @staticmethod
    def _snapshot(j: dict) -> dict:
        """A copy safe to hand to API threads: nested dicts must be copied
        too, and live objects (gate/registry) must not leak into JSON."""
        d = dict(j)
        d.pop("gate", None)
        d.pop("skip_registry", None)
        d["activity"] = {k: dict(v) for k, v in (j.get("activity") or {}).items()}
        d["skipped"] = ((j.get("skip_registry") or SkipRegistry()).items()
                        if j.get("skip_registry") is not None else [])
        return d

    def is_cancelled(self, jid: str) -> bool:
        with self._lock:
            j = self._jobs.get(jid)
            return bool(j and j.get("cancelled"))

    def skipped_items(self, jid: str) -> list:
        """Items this job auto-skipped (watchdog stall-flags), sorted."""
        with self._lock:
            j = self._jobs.get(jid)
            reg = (j or {}).get("skip_registry")
            return reg.items() if reg is not None else []

    def touch_activity(self, jid: str, item: str) -> None:
        """Bump the epoch of the activity tile(s) whose item matches — the
        gate's checkpoint calls this so watchdog staleness means 'no progress
        at all', not just 'no explicit status change'."""
        now = time.time()
        with self._lock:
            j = self._jobs.get(jid)
            if not j:
                return
            for a in (j.get("activity") or {}).values():
                if a.get("item") == item:
                    a["epoch"] = now

    def make_skip_registry(self) -> SkipRegistry:
        return SkipRegistry()

    def get(self, jid: str) -> Optional[dict]:
        with self._lock:
            j = self._jobs.get(jid)
            return self._snapshot(j) if j else None

    def list(self, limit: int = 20) -> list:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j["created"], reverse=True)
            return [self._snapshot(j) for j in jobs[:limit]]

    def running_platform(self, platform: str) -> Optional[dict]:
        """The running job for `platform`, newest first, or None.

        Facebook's logged-out rate limiter is process-wide (one request budget
        for this IP), so a second concurrent Facebook job does not go any
        faster — it just doubles the requests that trip the limiter, and the
        shared cooldown gate then parks BOTH jobs. A fresh archive started
        while a refresh sweep is mid-flight therefore sits at "walking feed…"
        the moment it begins, which looks like a hang. Callers use this to
        refuse the second job with an explanation instead.
        """
        if not platform:
            return None
        with self._lock:
            running = [j for j in self._jobs.values()
                       if j.get("status") == "running"
                       and not j.get("cancelled")
                       and (j.get("meta") or {}).get("platform") == platform]
        if not running:
            return None
        newest = max(running, key=lambda j: j["created"])
        return {"id": newest["id"], "title": newest.get("title"),
                "message": newest.get("message")}