"""Stand-in for security software that holds new processes: put on PYTHONPATH of the app's server only.

In a multiprocessing spawn child ('--multiprocessing-fork' on its command line) and only while the file named by
PROOF_HOLD_FLAG exists, the child sleeps up to PROOF_HOLD_S seconds at interpreter start, before it reads its start data
from the parent's pipe, and appends one line per child to PROOF_HOLD_LOG (held / released, pid, parent pid, time) so the
run can show that it fired. Every other process (the server itself, uv, any tool) is untouched."""
import os
import sys
import time


def _hold() -> None:
    argv = list(getattr(sys, "orig_argv", None) or sys.argv or [])
    if "--multiprocessing-fork" not in argv:
        return
    flag = os.environ.get("PROOF_HOLD_FLAG")
    if not flag or not os.path.exists(flag):
        return
    try:
        hold = float(os.environ.get("PROOF_HOLD_S") or 3600)
    except ValueError:
        hold = 3600.0
    log = os.environ.get("PROOF_HOLD_LOG")

    def note(what: str) -> None:
        if log:
            try:
                with open(log, "a", encoding="utf-8") as f:
                    f.write(f"{what} pid={os.getpid()} ppid={os.getppid()} t={time.time():.3f}\n")
            except OSError:
                pass

    t0 = time.time()
    note("held")
    while time.time() - t0 < hold and os.path.exists(flag):
        time.sleep(1.0)
    note(f"released after={time.time() - t0:.1f}s")


_hold()
