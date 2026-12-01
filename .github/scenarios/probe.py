"""Small probes for the release CI scenarios (no proxy, short timeouts; stdlib only).

  probe.py ours <workspace>      one line per port 8765..8784 whose Shaft Analyser serves <workspace>: "<port> <version>"
  probe.py all                   one line per port 8765..8784 that answers /api/health: "<port> <workspace>"
  probe.py version <port>        the version that port serves (exit 1 if none)
  probe.py page <port>           exit 0 when / is the app's page
  probe.py field <json file> <key>[.<key>...]   one value of a JSON file ('' when missing)
  probe.py watch <status.json> <state> <latest> <s>   until status.json has that state and latest; prints its message
  probe.py listen <port>         a foreign program: an HTTP server on 127.0.0.1:<port> that answers 404 to everything
Windows:
  probe.py tree <trace>          the processes trace.ps1 saw start, one line each: "root <pid> <ppid> <name>" for a
                                 launcher (shaft-analyser*), "child <pid> <ppid> <name> launcher=<root pid>" for what it
                                 started (and they started), "opened <pid> <ppid> <name>" for a program a launcher
                                 started itself other than the app's own (uv, python, conhost, taskkill: the browser,
                                 the folder window), "other <pid> <ppid> <name>" for the rest
  probe.py reg get <key> <name>  HKCU\\<key> <name>: "<kind> TAB <raw value>" (never expanded; kind none when not set)
  probe.py reg set <key> <name> <kind> <value>   kind String, ExpandString, or none (removes it)
  probe.py browser               what opens an http link for this user (the program the shell starts)
  probe.py userpath plant <home> the user PATH (HKCU\\Environment Path) becomes a REG_EXPAND_SZ holding what it held, two
                                 %VAR% entries of its own and <home> again, written with %USERPROFILE% and a trailing \\;
                                 prints what an uninstall of <home> must leave: every other entry, exactly as written
  probe.py userpath check <want> exit 0 when the user PATH is a REG_EXPAND_SZ holding exactly <want>; prints it
"""
import concurrent.futures
import http.server
import json
import os
import sys
import time
import urllib.request

OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PORTS = range(8765, 8785)


def get(port, path, timeout=3):
    with OPEN.open("http://127.0.0.1:%d%s" % (port, path), timeout=timeout) as r:
        return r.read()


def health(port):
    try:
        h = json.loads(get(port, "/api/health"))
        return h.get("workspace") if h.get("ok") else None
    except Exception:
        return None


def scan():
    """{port: workspace} of every Shaft Analyser on 8765..8784, probed side by side (on Windows a closed port takes
    about 2 s to refuse)"""
    with concurrent.futures.ThreadPoolExecutor(len(PORTS)) as ex:
        return {p: ws for p, ws in zip(PORTS, ex.map(health, PORTS)) if ws}


def norm(p):
    return os.path.normcase(os.path.realpath(os.path.abspath(p)))


def version(port):
    try:
        return json.loads(get(port, "/api/version")).get("version", "")
    except Exception:
        return ""


cmd = sys.argv[1]
if cmd == "ours":
    want = norm(sys.argv[2])
    for p, ws in sorted(scan().items()):
        if norm(ws) == want:
            print(p, version(p))
elif cmd == "all":
    for p, ws in sorted(scan().items()):
        print(p, ws)
elif cmd == "version":
    v = version(int(sys.argv[2]))
    print(v)
    sys.exit(0 if v else 1)
elif cmd == "page":
    try:
        sys.exit(0 if b"Shaft Analyser" in get(int(sys.argv[2]), "/") else 1)
    except Exception:
        sys.exit(1)
elif cmd == "field":
    try:
        v = json.load(open(sys.argv[2], encoding="utf-8"))
        for k in sys.argv[3].split("."):
            v = v.get(k) if isinstance(v, dict) else None
        print("" if v is None else v)
    except Exception:
        print("")
elif cmd == "watch":   # watch <status.json> <state> <latest> <seconds>: until it says so; prints its message
    end = time.time() + float(sys.argv[5])
    while time.time() < end:
        try:
            st = json.load(open(sys.argv[2], encoding="utf-8"))
            if st.get("state") == sys.argv[3] and st.get("latest") == sys.argv[4]:
                print(st.get("message", ""))
                sys.exit(0)
        except Exception:
            pass
        time.sleep(0.1)
    sys.exit(1)
elif cmd == "listen":
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass
    http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[2])), H).serve_forever()
elif cmd == "tree":
    rows = []
    with open(sys.argv[2], encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            f = line.rstrip("\r\n").split("\t")
            if len(f) >= 3 and f[0].isdigit() and f[1].isdigit():
                rows.append((int(f[0]), int(f[1]), f[2], f[3] if len(f) > 3 else "", f[4] if len(f) > 4 else ""))
    # in the order they started, each process judged when it starts (Windows reuses process ids: a later process with
    # the id of an earlier one is a process of its own, and an earlier one is never taken for the later one's)
    under, roots = {}, set()
    own = ("uv.exe", "python.exe", "pythonw.exe", "conhost.exe", "taskkill.exe", "shaft.exe")
    flagged = ("powershell.exe", "pwsh.exe", "rundll32.exe", "wscript.exe", "cscript.exe", "mshta.exe")
    for pid, ppid, name, pname, cmdline in rows:
        roots.discard(pid)
        under.pop(pid, None)
        if name.lower().startswith("shaft-analyser"):
            roots.add(pid)
            under[pid] = pid
            print("root", pid, ppid, name)
        elif ppid in under:
            under[pid] = under[ppid]
            print("child", pid, ppid, name, "launcher=%d" % under[pid])
            if ppid in roots and name.lower() not in own:
                print("opened", pid, ppid, name)
        else:
            print("other", pid, ppid, name)
            if name.lower() in flagged:   # not a launcher's: who started it, and how
                print("note %d started by %d (%s), not by a launcher: %s" % (pid, ppid, pname or "?", cmdline or "(gone before it was read)"))
elif cmd == "reg":
    import winreg
    kinds = {winreg.REG_SZ: "String", winreg.REG_EXPAND_SZ: "ExpandString"}
    if sys.argv[2] == "get":
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sys.argv[3]) as k:
                v, t = winreg.QueryValueEx(k, sys.argv[4])
            print("%s\t%s" % (kinds.get(t, "type%d" % t), v))
        except FileNotFoundError:
            print("none\t")
    elif sys.argv[2] == "set":
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, sys.argv[3], 0, winreg.KEY_SET_VALUE) as k:
            if sys.argv[5] == "none":
                try:
                    winreg.DeleteValue(k, sys.argv[4])
                except FileNotFoundError:
                    pass
            else:
                winreg.SetValueEx(k, sys.argv[4], 0, {"String": winreg.REG_SZ, "ExpandString": winreg.REG_EXPAND_SZ}[sys.argv[5]], sys.argv[6])
    else:
        sys.exit("reg get|set")
elif cmd == "browser":
    import winreg
    prog = ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice") as k:
            prog = winreg.QueryValueEx(k, "ProgId")[0]
    except OSError:
        pass
    command = ""
    for key in ([prog] if prog else []) + ["http"]:
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, key + r"\shell\open\command") as k:
                command = winreg.QueryValueEx(k, "")[0]
            break
        except OSError:
            continue
    print("http links open with: %s (%s)" % (prog or "no choice of this user", command or "no command"))
elif cmd == "userpath":
    import ntpath
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as k:
        try:
            raw, kind = winreg.QueryValueEx(k, "Path")
        except FileNotFoundError:
            raw, kind = "", None
        if sys.argv[2] == "plant":
            home = sys.argv[3].rstrip("\\")
            prof = os.environ.get("USERPROFILE", "").rstrip("\\")
            under = prof and home.lower().startswith(prof.lower() + "\\")
            again = ("%USERPROFILE%" + home[len(prof):] if under else home) + "\\"
            entries = raw.split(";") if raw else []
            while entries and entries[-1] == "":
                entries.pop()
            value = ";".join(entries + ["%USERPROFILE%\\ci-keep-a", again, "%SystemRoot%\\ci-keep-b"])
            winreg.SetValueEx(k, "Path", 0, winreg.REG_EXPAND_SZ, value)

            def names_home(e):   # the launcher's rule: the entry, or what it expands to, is the folder (a trailing \ aside)
                e = e.strip().rstrip("\\")
                return e != "" and home.lower() in (e.lower(), ntpath.expandvars(e).rstrip("\\").lower())
            print(";".join(e for e in value.split(";") if not names_home(e)))
        elif sys.argv[2] == "check":
            names = {winreg.REG_SZ: "REG_SZ", winreg.REG_EXPAND_SZ: "REG_EXPAND_SZ"}
            print("user PATH: %s %s" % (names.get(kind, kind), raw))
            sys.exit(0 if kind == winreg.REG_EXPAND_SZ and raw == sys.argv[3] else 1)
        else:
            sys.exit("userpath plant|check")
else:
    sys.exit("unknown probe " + cmd)
