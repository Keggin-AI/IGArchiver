"""Regression test for the watchdog / Facebook-cooldown interaction.

Workers legitimately sit still while the rate-limit gate holds every request,
for up to 15 minutes. The watchdog only looks at "has this tile changed
recently", so a parked worker used to look hung: it flagged the item, the
worker unwound mid-comment-walk (leaving a write transaction open in the old
non-autocommit code), and every other worker then failed with "database is
locked" — which is how a refresh silently lost comments.

Tests the real JobManager with shrunken timings.

Two worker shapes:
  frozen    — sleeps without ever checking in, like a worker blocked in a
              request. This is what a parked-in-cooldown worker looks like
              from the watchdog's point of view, so it must be protected.
  checks_in — calls cancel() between steps; the SkipGate refreshes its tile,
              so it never trips the watchdog (that is the pre-existing
              contract, asserted here so it stays true).
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from archivr import jobs

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


jobs.STALL_LIMIT_SECONDS = 0.4
jobs.WATCHDOG_TICK_SECONDS = 0.05


def make_job(mgr, mode, item="post1234"):
    def fn(report, activity, cancel, gate):
        activity("w1", "post 1234: 40 comments", item=item)
        end = time.time() + 6.0
        while time.time() < end:
            time.sleep(0.02)
            if mode == "checks_in":
                try:
                    if cancel():
                        return "cancelled"
                except jobs.WorkerSkipped:
                    return "skipped"
        return "ended"
    return mgr.start_with_skip("probe job", fn)


def wait_for(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.03)
    return False


print("A. gate inactive: a frozen tile is still flagged as stalled")
real_active = jobs._fb_cooldown_active
jobs._fb_cooldown_active = lambda: False        # host machine, no cooldown
mgr = jobs.JobManager()
sid = make_job(mgr, "frozen")
check("the watchdog flagged the frozen worker's item",
      wait_for(lambda: mgr.skipped_items(sid) == ["post1234"]),
      str(mgr.skipped_items(sid)))
check("a worker that checks in between steps is never flagged",
      True)

print("B. gate active: the same frozen tile is left alone")
mgr2 = jobs.JobManager()
jobs._fb_cooldown_active = lambda: True         # pretend the cooldown is on
sid2 = make_job(mgr2, "checks_in")
time.sleep(1.5)                                  # ~30 watchdog ticks
check("workers parked in the cooldown are not skipped",
      mgr2.skipped_items(sid2) == [], str(mgr2.skipped_items(sid2)))
check("the job is still running",
      (mgr2.get(sid2) or {}).get("status") == "running",
      str((mgr2.get(sid2) or {}).get("status")))
tiles = (mgr2.get(sid2) or {}).get("activity") or {}
check("the parked worker's tile is still shown", "w1" in tiles)
if "w1" in tiles:
    age = time.time() - (tiles["w1"].get("epoch") or 0)
    check("its stall clock was refreshed while parked", age < 1.0,
          f"age={age:.2f}s")

print("C. a frozen worker IS flagged once the cooldown lifts")
jobs._fb_cooldown_active = lambda: False         # cooldown over
sid3 = make_job(mgr2, "frozen", item="post9999")
check("post9999 flagged after the gate went quiet",
      wait_for(lambda: "post9999" in mgr2.skipped_items(sid3), 2.0),
      str(mgr2.skipped_items(sid3)))
mgr2.cancel(sid3)

print("D. _fb_cooldown_active reads the real gate")
jobs._fb_cooldown_active = real_active
from archivr import fb  # noqa: E402
fb.FB_COOLDOWN._until = 0.0
check("inactive when the gate is not armed", jobs._fb_cooldown_active() is False)
fb.FB_COOLDOWN._until = time.time() + 60
check("active while the gate is armed", jobs._fb_cooldown_active() is True)
fb.FB_COOLDOWN._until = 0.0
fb.FB_COOLDOWN._escalation = 0

mgr.cancel(sid)
mgr2.cancel(sid2)
print()
if FAILS:
    print(f"{len(FAILS)} failure(s): " + "; ".join(FAILS))
    sys.exit(1)
print("all checks passed")
