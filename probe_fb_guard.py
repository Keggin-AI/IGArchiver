"""Offline checks for the Facebook job guard: a second concurrent Facebook
job (or one started mid-cooldown) is refused with a reason, and Instagram is
left completely alone.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app as A  # noqa: E402  (importing runs nothing: the server is under __main__)

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


class FakeManager:
    def __init__(self, busy=None):
        self.busy = busy

    def running_platform(self, platform):
        if self.busy and self.busy.get("platform") == platform:
            return self.busy
        return None


class FakeCooldown:
    def __init__(self, left):
        self.left = left

    def state(self):
        return {"active": self.left > 0, "seconds_left": self.left, "trips": 1}


def run(platform, busy=None, cooldown=0):
    orig_mgr, orig_fb = A.jobs_mgr, sys.modules.get("archivr.fb")
    A.jobs_mgr = FakeManager(busy)
    import archivr.fb as fbm
    real_mgr = fbm
    fbm.FB_COOLDOWN = FakeCooldown(cooldown)
    try:
        with A.app.test_request_context("/"):
            return A._fb_busy_response(platform)
    finally:
        A.jobs_mgr = orig_mgr
        if orig_fb is not None:
            pass


print("1/4 instagram is never blocked")
check("an instagram archive passes through", run("instagram") is None)
check("an instagram archive is not blocked by a running FB job",
      run("instagram", busy={"platform": "facebook", "id": "x",
                             "title": "t", "message": "m"}) is None)

print("\n2/4 a second facebook job is refused, with a reason")
res = run("facebook", busy={"platform": "facebook", "id": "abc",
                            "title": "Refresh PSL Atlanta",
                            "message": "Comment sweep 3/488 posts"})
check("it answers instead of starting a doomed second job", res is not None)
body, status = res
check("status is 409 Conflict", status == 409, f"status={status}")
msg = (body.get_json() or {}).get("error", "")
check("the message names the job that is already running",
      "Refresh PSL Atlanta" in msg, msg[:110])
check("and explains why a second one would not help",
      "just park each other" in msg, msg[:110])

print("\n3/4 starting mid-cooldown is refused with the wait time")
res = run("facebook", cooldown=355)
check("it answers instead of parking the run", res is not None)
body, status = res
check("status is 429 Too Many Requests", status == 429, f"status={status}")
msg = (body.get_json() or {}).get("error", "")
check("the message carries the remaining cooldown", "5m 55s" in msg, msg[:110])

print("\n4/4 a short cooldown does not block a start")
check("under 30s of cooldown is allowed through (it only waits a moment)",
      run("facebook", cooldown=12) is None)
check("and a clean ip with no jobs is allowed", run("facebook") is None)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all facebook job-guard checks passed")
