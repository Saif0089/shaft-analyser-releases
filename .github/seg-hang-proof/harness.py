"""Drive the app's own server through a large synthetic scan and measure it: stage times, memory, hang or not.

Runs under its own Python (psutil, py-spy), never the app's environment. Steps:
 1. generates the synthetic shaft with the source's own generator (gen.py, in the source's environment), its points and
    sha256 printed;
 2. starts the app's server (uv run --frozen --no-dev python -c "...main(['serve', ...])") on a fresh workspace, with
    SHAFT_REPORTS=0 and a settings file whose jobs.stall_minutes makes the app's own stall watchdog log every thread's
    stack sooner; drives it through its HTTP API as tools/make_synthkink.py's make_shaft() does (shaft, scan, wait for
    ingest/audit/layout/qc, confirm the layout, wait for segment);
 3. every ~2 s samples the server's process tree (working set and private/commit bytes, process count) and the system
    (memory used/available, pagefile/swap, commit charge), with peaks and the stage they happened in;
 4. a running stage whose progress and message have not changed for --hang-min minutes is a hang: py-spy dumps of every
    python process of the tree, the app's own stall stack from its log, then the tree is ended (outcome "hung");
 5. once segment has finished: digests of its outputs (timing and stamp fields stripped, listed), a probe of the size of
    its first pool's start data (ctxprobe.py), summary.json and a table for the job summary.
With --hold-s > 0 the app's server runs with hold/sitecustomize.py on PYTHONPATH and the hold's flag file is created
right before the layout is confirmed: from segmentation on, every new worker process waits before it reads its start
data, as security software holding new processes would make it. Exit 0 whatever the outcome (a measurement); 1 only on
a harness error."""
from __future__ import annotations

import argparse
import csv
import ctypes
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import psutil

T0 = time.time()
WIN = os.name == "nt"
FIRST = ["ingest", "audit", "layout", "qc"]
# JSON keys whose values are when or how long something ran, or which build made it: never a result. Stripped (at any depth)
# before a JSON output is hashed, and every path stripped is listed in the digests.
STRIP_KEYS = {"seconds", "started", "finished", "elapsed", "elapsed_s", "created", "updated", "version", "app_version",
              "stamp", "mtime", "mtime_ns", "timestamp", "took_s", "duration_s", "time_s", "ingest_seconds"}
# the steps' own outputs before segmentation (stages.py `outputs` of ingest, audit, layout, qc), digested when qc has
# finished, so that a difference in segment's outputs can be traced to its inputs; the store's slabs as one set
UPSTREAM = ["store/manifest.json", "audit.json", "frame.json", "state.pkl", "rig.npz", "rig_points.npz", "layout.json",
            "maps.npz", "sections.npz", "qc.json", "qc_windows.json"]
# kept whole in the artifact (small numeric files) so that the comparison can say by how much two legs differ
KEEP = ["profiles.npz", "frame.json", "layout.json", "maps.npz", "sections.npz", "audit.json", "qc.json", "segment.json",
        "labels/summary.json", "rig_points.npz"]
KEEP_MAX = 64 << 20
# npz members that hold the stamps (mtimes and sizes) of the files a cache was made from: facestrip.py's face_strips.npz
STRIP_NPZ = {"stamp.npy"}


def say(msg: str) -> None:
    print(f"[{(time.time() - T0) / 60:6.1f} min] {msg}", flush=True)


# ---- the system's memory -----------------------------------------------------------------------------------------------
class _PerfInfo(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("CommitTotal", ctypes.c_size_t), ("CommitLimit", ctypes.c_size_t),
                ("CommitPeak", ctypes.c_size_t), ("PhysicalTotal", ctypes.c_size_t),
                ("PhysicalAvailable", ctypes.c_size_t), ("SystemCache", ctypes.c_size_t),
                ("KernelTotal", ctypes.c_size_t), ("KernelPaged", ctypes.c_size_t),
                ("KernelNonpaged", ctypes.c_size_t), ("PageSize", ctypes.c_size_t),
                ("HandleCount", ctypes.c_ulong), ("ProcessCount", ctypes.c_ulong), ("ThreadCount", ctypes.c_ulong)]


def commit() -> tuple[int | None, int | None]:
    """The system's commit charge and its limit, bytes (Windows: GetPerformanceInfo; Linux: /proc/meminfo)."""
    try:
        if WIN:
            pi = _PerfInfo()
            pi.cb = ctypes.sizeof(pi)
            if ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(pi), pi.cb):
                return pi.CommitTotal * pi.PageSize, pi.CommitLimit * pi.PageSize
            return None, None
        got = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            if k in ("Committed_AS", "CommitLimit"):
                got[k] = int(v.split()[0]) * 1024
        return got.get("Committed_AS"), got.get("CommitLimit")
    except Exception:                                   # noqa: BLE001
        return None, None


def tree(root_pid: int | None) -> list[psutil.Process]:
    if not root_pid:
        return []
    try:
        p = psutil.Process(root_pid)
        return [p] + p.children(recursive=True)
    except psutil.Error:
        return []


def mem_of(p: psutil.Process) -> tuple[int, int]:
    """(working set / rss, private bytes): Windows private = commit (pagefile-backed) bytes; elsewhere rss - shared."""
    m = p.memory_info()
    if WIN:
        return m.rss, getattr(m, "private", m.vms)
    return m.rss, max(0, m.rss - getattr(m, "shared", 0))


GB = 1 << 30


def cpu_model() -> str:
    """The CPU's name: floating-point results can differ in their last bits between CPU models (SIMD paths)."""
    try:
        if WIN:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except Exception:                                   # noqa: BLE001
        pass
    return platform.processor()


class Sampler:
    """Every `every` s: the tree's memory and the system's, kept in a CSV, peaks with the stage they happened in."""

    FIELDS = ["t_min", "stage", "pct", "message", "procs", "python_procs", "tree_ws", "tree_private", "max_proc_ws",
              "sys_used", "sys_avail", "swap_used", "commit_total", "commit_limit"]

    def __init__(self, out: Path, every: float = 2.0):
        self.out, self.every = out, every
        self.root_pid: int | None = None
        self.stage, self.pct, self.message = "setup", 0.0, ""
        self.peaks: dict = {}
        self.by_stage: dict = {}
        self.pids_by_stage: dict = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.f = open(out, "w", newline="", encoding="utf-8")
        self.w = csv.DictWriter(self.f, self.FIELDS)
        self.w.writeheader()
        self.t = threading.Thread(target=self.run, daemon=True)

    def set(self, stage: str, pct: float = 0.0, message: str = "") -> None:
        with self.lock:
            self.stage, self.pct, self.message = stage, pct, message

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.sample()
            except Exception:                           # noqa: BLE001 - sampling never stops the run
                pass
            self.stop.wait(self.every)

    def sample(self) -> None:
        with self.lock:
            stage, pct, msg, root = self.stage, self.pct, self.message, self.root_pid
        ws = pv = mx = 0
        n = npy = 0
        pids = set()
        for p in tree(root):
            try:
                a, b = mem_of(p)
                name = p.name().lower()
            except psutil.Error:
                continue
            n += 1
            ws += a
            pv += b
            mx = max(mx, a)
            if name.startswith("python"):
                npy += 1
                pids.add(p.pid)
        vm, sw = psutil.virtual_memory(), psutil.swap_memory()
        ct, cl = commit()
        row = {"t_min": round((time.time() - T0) / 60, 3), "stage": stage, "pct": round(pct, 2), "message": msg[:80],
               "procs": n, "python_procs": npy, "tree_ws": ws, "tree_private": pv, "max_proc_ws": mx,
               "sys_used": vm.total - vm.available, "sys_avail": vm.available, "swap_used": sw.used,
               "commit_total": ct, "commit_limit": cl}
        with self.lock:
            self.w.writerow(row)
            self.f.flush()
            self.pids_by_stage.setdefault(stage, set()).update(pids)
            for key in ("tree_ws", "tree_private", "max_proc_ws", "sys_used", "swap_used", "commit_total", "python_procs"):
                v = row[key]
                if v is None:
                    continue
                if key not in self.peaks or v > self.peaks[key]["value"]:
                    self.peaks[key] = {"value": v, "t_min": row["t_min"], "stage": stage, "pct": row["pct"], "message": msg}
                st = self.by_stage.setdefault(stage, {})
                if v > st.get(key, -1):
                    st[key] = v
            low = self.peaks.get("sys_avail_min")
            if low is None or row["sys_avail"] < low["value"]:
                self.peaks["sys_avail_min"] = {"value": row["sys_avail"], "t_min": row["t_min"], "stage": stage,
                                               "pct": row["pct"], "message": msg}

    def close(self) -> dict:
        self.stop.set()
        self.t.join(10)
        self.f.close()
        with self.lock:
            return {"peaks": self.peaks, "by_stage": self.by_stage,
                    "python_pids_by_stage": {k: len(v) for k, v in self.pids_by_stage.items()}}


# ---- the app's server --------------------------------------------------------------------------------------------------
class App:
    def __init__(self, src: Path, ws: Path, port: int, env: dict, console: Path):
        self.src, self.ws, self.port, self.env, self.console = src, ws, port, env, console
        self.url = f"http://127.0.0.1:{port}"
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.proc: subprocess.Popen | None = None

    def call(self, method: str, path: str, body=None, timeout: float = 120.0):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data is not None else {})
        try:
            with self.http.open(req, timeout=timeout) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method} {path}: HTTP {e.code}: {e.read().decode(errors='replace')[:2000]}") from None

    def start(self) -> None:
        code = f"from shaft.cli import main; raise SystemExit(main(['serve', '--port', '{self.port}', '--no-browser']))"
        uv = shutil.which("uv") or "uv"
        self.log = open(self.console, "ab")
        kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WIN else {"start_new_session": True}
        self.proc = subprocess.Popen([uv, "run", "--frozen", "--no-dev", "python", "-c", code], cwd=self.src,
                                     env=self.env, stdout=self.log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kw)
        say(f"app server: pid {self.proc.pid}, {self.url}, workspace {self.ws}")
        t0 = time.time()
        while True:
            if self.proc.poll() is not None:
                raise RuntimeError(f"the app server stopped as it started (exit {self.proc.returncode})")
            try:
                health = self.call("GET", "/api/health", timeout=5.0)
                break
            except (OSError, RuntimeError):
                if time.time() - t0 > 300:
                    raise RuntimeError(f"the app server did not answer on {self.url} within 300 s") from None
                time.sleep(1.0)
        if Path(health["workspace"]).resolve() != self.ws.resolve():
            raise RuntimeError(f"{self.url} answers for {health['workspace']}, not {self.ws}")
        say(f"app server answers after {time.time() - t0:.0f} s")

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        if self.proc is None:
            return
        procs = tree(self.proc.pid)
        if WIN:
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True)
        for p in procs:
            try:
                p.kill()
            except psutil.Error:
                pass
        psutil.wait_procs(procs, timeout=30)
        try:
            self.proc.wait(30)
        except subprocess.TimeoutExpired:
            pass
        left = [p.pid for p in procs if p.is_running()]
        say(f"app server stopped (pid {self.proc.pid}; {len(procs)} processes ended{', still running: ' + str(left) if left else ''})")
        self.log.close()


# ---- outputs' digests --------------------------------------------------------------------------------------------------
def sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


def canon_json(obj, roots: list[str], stripped: list, path: str = ""):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in STRIP_KEYS:
                stripped.append(f"{path}.{k}")
                continue
            out[k] = canon_json(v, roots, stripped, f"{path}.{k}")
        return out
    if isinstance(obj, list):
        return [canon_json(v, roots, stripped, f"{path}[]") for v in obj]
    if isinstance(obj, str):
        s = obj
        for r in roots:
            s = s.replace(r, "<WS>")
        return s.replace("\\", "/")
    return obj


def digest(p: Path, roots: list[str], keep_json: Path | None) -> dict:
    """{kind, sha256, ...}: .json canonical (sorted keys, stripped keys listed, workspace path as <WS>), .npz per member
    (uncompressed bytes; zip times ignored; stamp members left out), else the file's bytes."""
    if p.suffix == ".json":
        stripped: list = []
        c = canon_json(json.loads(p.read_text(encoding="utf-8")), roots, stripped)
        text = json.dumps(c, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        if keep_json is not None:
            keep_json.parent.mkdir(parents=True, exist_ok=True)
            keep_json.write_text(json.dumps(c, sort_keys=True, indent=1), encoding="utf-8")
        uniq = sorted(set(stripped))
        return {"kind": "json", "sha256": hashlib.sha256(text.encode()).hexdigest(), "raw_sha256": sha_file(p),
                "stripped": {u: stripped.count(u) for u in uniq}}
    if p.suffix == ".npz":
        members, left = {}, []
        with zipfile.ZipFile(p) as z:
            for info in sorted(z.infolist(), key=lambda i: i.filename):
                if info.filename in STRIP_NPZ:
                    left.append(info.filename)
                    continue
                h = hashlib.sha256()
                with z.open(info) as f:
                    for b in iter(lambda: f.read(1 << 22), b""):
                        h.update(b)
                members[info.filename] = h.hexdigest()
        all_h = hashlib.sha256(json.dumps(members, sort_keys=True).encode()).hexdigest()
        return {"kind": "npz", "sha256": all_h, "raw_sha256": sha_file(p), "members": members, "left_out": left}
    return {"kind": "bytes", "sha256": sha_file(p)}


def upstream(scan_dir: Path, roots: list[str], out: Path) -> dict:
    """Digests of the steps' outputs before segmentation, and of the store's slabs as one set."""
    got = {}
    for rel in UPSTREAM:
        p = scan_dir / rel
        if p.is_file():
            keep = out / "canonical-upstream" / rel if p.suffix == ".json" else None
            got[rel] = digest(p, roots, keep)
    slabs = sorted((scan_dir / "store" / "slabs").glob("*.bin"))
    lst = [(p.name, sha_file(p)) for p in slabs]
    got["store/slabs/*.bin"] = {"kind": "bin-set", "files": len(lst),
                                "sha256": hashlib.sha256(json.dumps(lst).encode()).hexdigest()}
    return got


def keep_files(scan_dir: Path, out: Path) -> list[str]:
    kept = []
    for rel in KEEP:
        p = scan_dir / rel
        if p.is_file() and p.stat().st_size <= KEEP_MAX:
            dst = out / "kept" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
            kept.append(rel)
    return kept


def snapshot(root: Path) -> dict:
    out = {}
    for p in root.rglob("*"):
        if p.is_file():
            st = p.stat()
            out[p.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns)
    return out


# ---- the run -----------------------------------------------------------------------------------------------------------
def stage_line(meta: dict, wanted: list) -> tuple[str, str, tuple]:
    st = meta.get("stages", {})
    for name in wanted:
        s = st.get(name) or {}
        if s.get("status") == "failed":
            return "failed", f"{name} failed: {s.get('error') or 'no reason given'}", (name, s.get("progress"), s.get("message"))
    running = None
    parts = []
    for name in wanted:
        s = st.get(name) or {}
        if s.get("status") == "running":
            running = (name, float(s.get("progress") or 0), s.get("message") or "")
            parts.append(f"{name} {100 * float(s.get('progress') or 0):.1f}% {s.get('message') or ''}".rstrip())
        else:
            parts.append(f"{name} {s.get('status', 'pending')}")
    done = all((st.get(n) or {}).get("status") == "done" for n in wanted)
    return ("done" if done else "waiting"), ", ".join(parts), running or ("", 0.0, "")


class Hung(Exception):
    def __init__(self, what: dict):
        super().__init__(what.get("line"))
        self.what = what


class Deadline(Exception):
    pass


class StageFailed(Exception):
    pass


class ServerDied(Exception):
    pass


def wait_for(app: App, scid: str, wanted: list, sampler: Sampler, hang_s: float, deadline: float, times: dict) -> dict:
    last_key, moved, shown, unanswered = None, time.time(), 0.0, None
    seen_running: dict = {}
    while True:
        if not app.alive():
            raise ServerDied(f"the app server ended (exit {app.proc.returncode}) while waiting for {', '.join(wanted)}")
        if time.time() > deadline:
            raise Deadline(f"the job's time ran out while waiting for {', '.join(wanted)}")
        try:
            meta = app.call("GET", f"/api/scans/{scid}", timeout=60.0)
            unanswered = None
        except (OSError, TimeoutError, RuntimeError, ValueError) as e:
            unanswered = unanswered or time.time()
            if time.time() - unanswered > hang_s:
                raise Hung({"line": f"the server has not answered for {hang_s / 60:.0f} min ({e})", "stage": sampler.stage,
                            "pct": sampler.pct, "message": sampler.message, "server_unanswered": True}) from None
            time.sleep(5)
            continue
        state, line, running = stage_line(meta, wanted)
        name, prog, msg = running
        now = time.time()
        for n in wanted:
            s = (meta.get("stages") or {}).get(n) or {}
            if s.get("status") == "running" and n not in seen_running:
                seen_running[n] = now
                times.setdefault(n, {})["running_at_min"] = round((now - T0) / 60, 2)
            if s.get("status") == "done" and "observed_s" not in times.get(n, {}):
                t = times.setdefault(n, {})
                t["observed_s"] = round(now - seen_running.get(n, now), 1)
                t["app_seconds"] = s.get("seconds")
        if name:
            sampler.set(name, 100 * prog, msg)
        key = (name, prog, msg)
        if state == "failed":
            raise StageFailed(line)
        if key != last_key:
            last_key, moved = key, now
        if state == "done" or now - shown >= 60:
            idle = [j.get("idle_s") for j in meta.get("jobs") or [] if j.get("status") == "running"]
            stalled = [j.get("stalled") for j in meta.get("jobs") or [] if j.get("stalled")]
            say(line + (f"  (app idle_s {idle[0]})" if idle else "") + ("  [app: STALLED]" if stalled else ""))
            shown = now
        if state == "done":
            return meta
        if name and now - moved > hang_s:
            jobs = meta.get("jobs") or []
            raise Hung({"line": line, "stage": name, "pct": round(100 * prog, 2), "message": msg,
                        "unchanged_min": round((now - moved) / 60, 1),
                        "app_jobs": [{k: j.get(k) for k in ("stage", "status", "progress", "message", "idle_s", "elapsed_s",
                                                            "stalled")} for j in jobs]})
        time.sleep(5)


def pyspy_dumps(app: App, out: Path) -> list[dict]:
    got = []
    exe = shutil.which("py-spy")
    for p in tree(app.proc.pid if app.proc else None):
        try:
            name = p.name()
            if not name.lower().startswith("python"):
                continue
            cmd = " ".join(p.cmdline())[:300]
        except psutil.Error:
            continue
        if not exe:
            got.append({"pid": p.pid, "error": "py-spy not found"})
            continue
        r = subprocess.run([exe, "dump", "--pid", str(p.pid)], capture_output=True, text=True, timeout=120,
                           encoding="utf-8", errors="replace")
        f = out / f"pyspy-{p.pid}.txt"
        f.write_text(f"$ py-spy dump --pid {p.pid}\n# {cmd}\n# exit {r.returncode}\n{r.stdout}\n{r.stderr}", encoding="utf-8")
        got.append({"pid": p.pid, "cmd": cmd, "exit": r.returncode, "file": f.name,
                    "head": (r.stdout or r.stderr)[:3000]})
    return got


STAMP_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} ")


def stall_stack(logs: Path) -> dict | None:
    """The app's own stall report (jobs.py: '... has made no progress for N minutes ... Every thread's stack:') from its
    log, with the job thread's last frames."""
    files = sorted(logs.glob("backend.log*"), key=lambda p: p.stat().st_mtime)
    for f in files:
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        for i, line in enumerate(lines):
            if "has made no progress for" in line:
                rec = [line]
                for nxt in lines[i + 1:]:
                    if STAMP_RE.match(nxt):
                        break
                    rec.append(nxt)
                text = "\n".join(rec)
                threads = re.split(r"\n(?=Thread )", text)
                job = ([t for t in threads if "run_segmentation" in t] or [t for t in threads if "stages.py" in t]
                       or [t for t in threads if "in _run" in t and "jobs.py" in t])
                frames = job[0].splitlines() if job else []
                return {"header": line, "file": f.name, "job_thread": "\n".join(frames[-40:]),
                        "threads": len(threads) - 1}
    return None


def write_summary_md(s: dict) -> str:
    g = lambda v: f"{v / GB:.2f}" if isinstance(v, (int, float)) and v is not None else "-"
    pk = s.get("memory", {}).get("peaks", {})
    rows = [
        f"### {s['leg']} ({s['ref']} on {s['os']}, workers {s['workers'] or 'default'}, hold {s['hold_s']} s"
        + (f", rig_frac {s['rig_frac']}" if s.get("rig_frac") else "") + ")",
        "",
        f"**Outcome: {s['outcome']}**" + (f" at {s['hang']['stage']} {s['hang']['pct']}% ({s['hang']['message']})"
                                         if s.get("hang") else "") + (f": {s.get('error')}" if s.get("error") else ""),
        "",
        f"points {s.get('points', 0):,}, LAZ sha256 {str(s.get('laz_sha256'))[:16]}, {s.get('laz_bytes', 0) / GB:.2f} GB; "
        f"generation {s.get('gen_seconds')} s",
        "",
        "| stage | app seconds | observed s | peak tree WS GB | peak tree private GB | peak sys used GB | peak swap GB | python procs seen |",
        "|---|---|---|---|---|---|---|---|",
    ]
    bs = s.get("memory", {}).get("by_stage", {})
    seen = s.get("memory", {}).get("python_pids_by_stage", {})
    for st in ["gen"] + FIRST + ["segment"]:
        t = s.get("stage_times", {}).get(st, {})
        b = bs.get(st, {})
        rows.append(f"| {st} | {t.get('app_seconds', '-')} | {t.get('observed_s', '-')} | {g(b.get('tree_ws'))} | "
                    f"{g(b.get('tree_private'))} | {g(b.get('sys_used'))} | {g(b.get('swap_used'))} | {seen.get(st, '-')} |")
    rows += ["", "Peaks: " + ", ".join(f"{k} {g(v['value']) if k != 'python_procs' else v['value']} "
                                        f"({v['stage']} {v['pct']}%)" for k, v in pk.items()), ""]
    if s.get("hold"):
        rows.append(f"Hold: {s['hold']}")
    if s.get("pool_warnings"):
        rows.append(f"Pool fallbacks logged: {len(s['pool_warnings'])}")
    if s.get("stall_stack"):
        rows += ["", "```", s["stall_stack"]["job_thread"][-3000:], "```"]
    return "\n".join(rows) + "\n"


def defender_state() -> dict | None:
    """Windows Defender's state as the run starts (real-time protection, exclusions); None elsewhere."""
    if not WIN:
        return None
    cmd = ("$s = Get-MpComputerStatus; $p = Get-MpPreference; [pscustomobject]@{RealTimeProtectionEnabled="
           "$s.RealTimeProtectionEnabled; AntivirusEnabled=$s.AntivirusEnabled; AMServiceEnabled=$s.AMServiceEnabled; "
           "BehaviorMonitorEnabled=$s.BehaviorMonitorEnabled; DisableRealtimeMonitoring=$p.DisableRealtimeMonitoring; "
           "ExclusionPath=($p.ExclusionPath -join ';'); ExclusionProcess=($p.ExclusionProcess -join ';')} | ConvertTo-Json")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=120)
        return json.loads(r.stdout) if r.stdout.strip() else {"error": r.stderr[-500:]}
    except Exception as e:                              # noqa: BLE001
        return {"error": repr(e)}


def run_one(a, r: dict, laz: Path, gen: dict, work: Path, out: Path, proof: Path, deadline: float, port: int) -> dict:
    """One run of the app's server on the scan: its summary (also written to out/summary.json)."""
    src = Path(r["src"]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    uv = shutil.which("uv") or "uv"
    vm, sw = psutil.virtual_memory(), psutil.swap_memory()
    ct, cl = commit()
    s: dict = {"leg": r["name"], "ref": r["ref"], "os": f"{platform.system()} {platform.release()} ({platform.version()})",
               "platform": sys.platform, "cpus": os.cpu_count(), "cpu_model": cpu_model(), "workers": r["workers"],
               "hold_s": r["hold"], "rig_frac": r["rig"], "depth_m": a.depth, "density": a.density,
               "hang_min": a.hang_min, "stall_min": a.stall_min, "ram_total": vm.total, "swap_total": sw.total,
               "commit_limit_start": cl, "commit_start": ct, "work": str(work),
               "work_free_start": psutil.disk_usage(str(work)).free, "outcome": "error", "stage_times": {},
               "github_run": os.environ.get("GITHUB_RUN_ID"), "job_leg": a.leg, "run_index": r["index"],
               "runs_in_job": r["of"], **{k: gen.get(k) for k in ("points", "gen_seconds", "laz_bytes", "laz_sha256",
                                                                  "truth_sha256")}}
    s["stage_times"]["gen"] = gen.get("stage")
    s["label"] = r.get("label") or r["ref"]
    s["defender"] = defender_state()
    say(f"Defender: {s['defender']}")
    say(f"===== run {r['index']} of {r['of']}: {r['name']} ({r['ref']}, workers {r['workers'] or 'default'}, "
        f"hold {r['hold']:g} s, rig_frac {r['rig']:g}) =====")
    sampler = Sampler(out / "samples.csv")
    sampler.t.start()
    app = None
    ws = work / f"ws{r['index']}"
    try:
        if ws.exists():
            shutil.rmtree(ws)
        ws.mkdir(parents=True)
        cfg = work / "settings.yaml"
        cfg.write_text(f"jobs:\n  stall_minutes: {a.stall_min:g}\n", encoding="utf-8")
        flag = work / "hold.flag"
        hold_log = out / "hold.log"
        env = {**os.environ, "SHAFT_WORKSPACE": str(ws), "SHAFT_REPORTS": "0", "SHAFT_CONFIG": str(cfg),
               "SHAFT_PAR_TRACE": "1", "PYTHONUNBUFFERED": "1"}
        env.pop("SHAFT_WORKERS", None)
        if r["workers"] > 0:
            env["SHAFT_WORKERS"] = str(r["workers"])
        if r["hold"] > 0:
            env.update({"PYTHONPATH": str(proof / "hold"), "PROOF_HOLD_FLAG": str(flag), "PROOF_HOLD_S": f"{r['hold']:g}",
                        "PROOF_HOLD_LOG": str(hold_log)})
        if flag.exists():
            flag.unlink()
        sampler.set("server")
        app = App(src, ws, port, env, out / "server-console.log")
        app.start()
        sampler.root_pid = app.proc.pid
        sid = app.call("POST", "/api/shafts", {"name": "Synthetic proof shaft", "mine": "Synthetic",
                                               "notes": "A synthetic shaft (no client data) for a timing proof."})["id"]
        scid = app.call("POST", f"/api/shafts/{sid}/scans", {"path": str(laz)})["id"]
        scan_dir = ws / "shafts" / sid / "scans" / scid
        say(f"shaft {sid}, scan {scid}: importing {laz}")
        before = None
        seg_t0 = None
        meta: dict = {}
        roots = sorted({str(ws), str(ws.resolve()), str(ws).replace("\\", "/"), str(work), str(laz)}, key=len, reverse=True)
        try:
            meta = wait_for(app, scid, FIRST, sampler, a.hang_min * 60, deadline, s["stage_times"])
            qc = (meta.get("qc_summary") or {}).get("status")
            s["qc"] = qc
            say(f"correction check: {qc}")
            if qc == "RED":
                raise StageFailed("correction check RED on the synthetic shaft: segmentation not started")
            s["upstream"] = upstream(scan_dir, roots, out)
            say("upstream digests: " + ", ".join(k + " " + v["sha256"][:10] for k, v in s["upstream"].items()))
            if r["rig"] > 0:
                rr = subprocess.run([uv, "run", "--frozen", "--no-dev", "python", str(proof / "inflate.py"), str(scan_dir),
                                     str(r["rig"])], cwd=src, capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=1800)
                line = next((x for x in rr.stdout.splitlines() if x.startswith("INFLATE ")), None)
                if line is None:
                    raise RuntimeError(f"inflate.py failed: {(rr.stdout + rr.stderr)[-2000:]}")
                s["inflate"] = json.loads(line[8:])
                say(f"memory probe: rig_points.npz written: {s['inflate']}")
            before = snapshot(scan_dir)
            if r["hold"] > 0:
                flag.write_text("hold\n", encoding="utf-8")
                say(f"hold flag created: every new worker process waits up to {r['hold']:g} s before reading its start data")
            app.call("POST", f"/api/scans/{scid}/layout/confirm")
            say("proposed layout confirmed: segmentation queued")
            seg_t0 = time.time()
            meta = wait_for(app, scid, ["segment"], sampler, a.hang_min * 60, deadline, s["stage_times"])
            s["outcome"] = "completed"
        except Hung as h:
            s["outcome"] = "hung"
            s["hang"] = h.what
            say(f"HANG: {h.what.get('line')} unchanged for {h.what.get('unchanged_min')} min")
            if seg_t0 is not None:
                stall_wait = max(0.0, a.stall_min * 60 + 60 - (time.time() - seg_t0))
                if stall_wait > 0:
                    say(f"waiting {stall_wait:.0f} s for the app's own stall report")
                    time.sleep(stall_wait)
            s["pyspy"] = pyspy_dumps(app, out)
        except Deadline as e:
            s["outcome"] = "deadline"
            s["error"] = str(e)
            s["pyspy"] = pyspy_dumps(app, out)
        except StageFailed as e:
            s["outcome"] = "stage_failed"
            s["error"] = str(e)
        except ServerDied as e:
            s["outcome"] = "server_died"
            s["error"] = str(e)
        if seg_t0 is not None:
            s["segment_wall_s"] = round(time.time() - seg_t0, 1)
        try:
            meta = app.call("GET", f"/api/scans/{scid}", timeout=60) if app.alive() else meta
            s["app_stages"] = {k: {kk: v.get(kk) for kk in ("status", "seconds", "progress", "message")}
                               for k, v in (meta.get("stages") or {}).items()}
            s["app_jobs_at_end"] = [{k: j.get(k) for k in ("stage", "status", "progress", "message", "idle_s",
                                                          "elapsed_s", "stalled")} for j in meta.get("jobs") or []]
        except Exception as e:                          # noqa: BLE001
            s["app_stages"] = f"unanswered: {e}"
        s["pids_at_end"] = []
        for p in tree(app.proc.pid):
            try:
                s["pids_at_end"].append({"pid": p.pid, "name": p.name(), "ppid": p.ppid(), "cmd": " ".join(p.cmdline())[:200]})
            except psutil.Error:
                pass
        app.stop()
        sampler.root_pid = None
        sampler.set("after")
        if flag.exists():
            flag.unlink()

        # 5. digests, ctx probe, logs
        if s["outcome"] == "completed" and before is not None:
            after = snapshot(scan_dir)
            changed = sorted(k for k, v in after.items() if before.get(k) != v and not k.startswith("store/"))
            seg_outputs = {"segment.json", "labels/summary.json", "profiles.npz", "face_strips.npz"}
            digests, others = {}, {}
            for rel in changed:
                p = scan_dir / rel
                if not p.is_file():
                    continue
                keep = out / "canonical" / rel if p.suffix == ".json" and not rel.startswith("tiles") else None
                d = digest(p, roots, keep)
                (digests if rel in seg_outputs or rel.startswith("labels/") else others)[rel] = d
            agg = {}
            for rel, d in digests.items():
                if rel.startswith("labels/") and rel.endswith(".npy"):
                    kind = rel.rsplit("_", 1)[-1]
                    agg.setdefault(kind, []).append((rel, d["sha256"]))
            s["digests"] = {rel: d for rel, d in digests.items() if not (rel.startswith("labels/") and rel.endswith(".npy"))}
            for kind, lst in agg.items():
                lst.sort()
                s["digests"][f"labels/*_{kind}"] = {"kind": "npy-set", "files": len(lst),
                                                    "sha256": hashlib.sha256(json.dumps(lst).encode()).hexdigest()}
            s["other_changed"] = {rel: d.get("sha256") for rel, d in others.items()}
            (out / "digests.json").write_text(json.dumps({"segment": digests, "other": others}, indent=1),
                                              encoding="utf-8")
            say(f"digests of {len(digests)} segment output files ({len(others)} other files changed during segment)")
        if before is not None:
            s["kept"] = keep_files(scan_dir, out)
        try:
            rr = subprocess.run([uv, "run", "--frozen", "--no-dev", "python", str(proof / "ctxprobe.py"), str(scan_dir)],
                                cwd=src, capture_output=True, text=True, timeout=900, encoding="utf-8", errors="replace")
            line = next((x for x in rr.stdout.splitlines() if x.startswith("CTX ")), None)
            s["ctx_probe"] = json.loads(line[4:]) if line else {"error": (rr.stdout + rr.stderr)[-2000:]}
            say(f"ctx probe: {s['ctx_probe']}")
        except Exception as e:                          # noqa: BLE001
            s["ctx_probe"] = {"error": repr(e)}
        collect_logs(ws, out, s)
        if hold_log.exists():
            hl = hold_log.read_text(encoding="utf-8").splitlines()
            s["hold"] = {"held": sum(1 for x in hl if x.startswith("held")),
                         "released": sum(1 for x in hl if x.startswith("released")), "first": hl[:3], "last": hl[-3:]}
    except Exception as e:                              # noqa: BLE001 - recorded; the job says so
        s["outcome"] = s.get("outcome") if s.get("outcome") not in (None, "error") else "error"
        s["error"] = f"{type(e).__name__}: {e}"
        s["traceback"] = traceback.format_exc()[-4000:]
        say(f"ERROR: {s['error']}")
        if app is not None and app.alive():
            try:
                s["pyspy"] = pyspy_dumps(app, out)
            except Exception:                           # noqa: BLE001
                pass
            app.stop()
        collect_logs(ws, out, s)
    finally:
        s["memory"] = sampler.close()
        s["work_free_end"] = psutil.disk_usage(str(work)).free
        s["total_min"] = round((time.time() - T0) / 60, 1)
        (out / "summary.json").write_text(json.dumps(s, indent=1, default=str), encoding="utf-8")
        md = write_summary_md(s)
        (out / "summary.md").write_text(md, encoding="utf-8")
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
                f.write(md)
        print(md, flush=True)
        shutil.rmtree(ws, ignore_errors=True)          # the next run's disk (a large scan's store is many GB)
    return s


def collect_logs(ws: Path, out: Path, s: dict) -> None:
    logs = ws / "logs"
    if logs.exists():
        shutil.copytree(logs, out / "logs", dirs_exist_ok=True)
        s["stall_stack"] = stall_stack(logs)
        warn = []
        for f in sorted(logs.glob("backend.log*")):
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                if "shaft.parallel" in line and ("did not start" in line or "stopped" in line or "lost a worker" in line):
                    warn.append(line[:400])
        s["pool_warnings"] = warn
    con = out / "server-console.log"
    if con.exists():
        par = [line.strip() for line in con.read_text(encoding="utf-8", errors="replace").splitlines()
               if line.startswith("[par]")]
        s["par_trace"] = par[-400:]
        s["par_trace_count"] = len(par)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--proof", required=True, help="this folder (gen.py, ctxprobe.py, hold/)")
    ap.add_argument("--work", required=True, nargs="+", help="candidate work folders: the one with most free space is used")
    ap.add_argument("--out", required=True)
    ap.add_argument("--leg", required=True)
    ap.add_argument("--runs", required=True, help="JSON list of {ref, src, workers, hold, rig, name}: run in turn on "
                    "this machine, on one generated scan (generated with the first run's source)")
    ap.add_argument("--depth", type=float, default=120.0)
    ap.add_argument("--density", type=float, default=9000.0)
    ap.add_argument("--hang-min", type=float, default=20.0)
    ap.add_argument("--stall-min", type=float, default=10.0)
    ap.add_argument("--deadline-min", type=float, default=300.0)
    ap.add_argument("--port", type=int, default=8795)
    a = ap.parse_args()

    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    proof = Path(a.proof).resolve()
    deadline = T0 + a.deadline_min * 60
    runs = json.loads(a.runs)
    for i, r in enumerate(runs):
        r.update(index=i + 1, of=len(runs), workers=int(r.get("workers") or 0), hold=float(r.get("hold") or 0),
                 rig=float(r.get("rig") or 0))
    cands = []
    for c in a.work:
        try:
            Path(c).mkdir(parents=True, exist_ok=True)
            cands.append((psutil.disk_usage(c).free, c))
        except OSError as e:
            say(f"work folder {c} not usable: {e}")
    work = Path(max(cands)[1]).resolve()
    for free, c in cands:
        say(f"work candidate {c}: {free / GB:.1f} GB free")
    say(f"work folder: {work}; CPU {cpu_model()}; runs: {[r['name'] for r in runs]}")

    # 1. the synthetic shaft, once for every run of this job
    gen: dict = {}
    laz = work / "synthetic_shaft.laz"
    sampler = Sampler(out / "samples-gen.csv")
    sampler.t.start()
    sampler.set("gen")
    t = time.time()
    try:
        genp = subprocess.Popen([shutil.which("uv") or "uv", "run", "--frozen", "--no-dev", "python",
                                 str(proof / "gen.py"), str(laz), str(a.depth), str(a.density)],
                                cwd=Path(runs[0]["src"]).resolve(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace")
        sampler.root_pid = genp.pid
        gen_out = genp.communicate()[0]
        (out / "gen.log").write_text(gen_out, encoding="utf-8")
        if genp.returncode != 0:
            raise RuntimeError(f"generation failed (exit {genp.returncode}): {gen_out[-2000:]}")
        got = json.loads(next(line for line in gen_out.splitlines() if line.startswith("GEN "))[4:])
        gen.update(points=got["points"], gen_seconds=got["seconds"], laz_bytes=laz.stat().st_size,
                   laz_sha256=sha_file(laz), truth_sha256=sha_file(Path(f"{laz}.truth.json")))
    except Exception as e:                              # noqa: BLE001
        mem = sampler.close()
        err = {"leg": a.leg, "outcome": "error", "error": f"generation: {e}", "memory": mem}
        (out / "summary.json").write_text(json.dumps(err, indent=1, default=str), encoding="utf-8")
        say(f"ERROR: generation: {e}")
        return 1
    mem = sampler.close()
    gen["stage"] = {"observed_s": round(time.time() - t, 1), "app_seconds": got["seconds"],
                    "peak_tree_ws": (mem["peaks"].get("tree_ws") or {}).get("value")}
    say(f"generated {gen['points']:,} points in {got['seconds']} s: {laz} {gen['laz_bytes'] / GB:.2f} GB, "
        f"sha256 {gen['laz_sha256']}")

    # 2-5. each run in turn, on this machine and this scan
    worst = 0
    for r in runs:
        sub = out if len(runs) == 1 else out / f"{r['index']}-{r['name']}"
        s = run_one(a, r, laz, gen, work, sub, proof, deadline, a.port + r["index"])
        worst = max(worst, 1 if s["outcome"] == "error" else 0)
    return worst


if __name__ == "__main__":
    sys.exit(main())
