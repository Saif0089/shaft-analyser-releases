#!/usr/bin/env bash
# One release CI scenario: scenario.sh <name>. Exits non-zero (and prints diagnostics) when the scenario fails.
# Environment: N (this build's version), DIST (this build's files: release-common + this platform's zip), PLAT,
# RELEASES_REPO, GH_TOKEN; PREV (the release before this build) for the scenarios that start from it.
#
#   self-update-holders  Windows. The previous release, running, updates itself to this build while an orphaned
#                        Python of its own (.tools) and a foreign program (cmd.exe, and a process holding a file open)
#                        work in its app folder (app-<prev>\backend). Must install: this build serves.
#   self-update / self-update-export   the same, with the segmented-cloud export running when the update arrives:
#                        the update waits for it; it finishes whole, not interrupted (the release gate).
#   legacy-orphan        Windows, Darryl's case. v0.3.7's full zip (the old app\ layout), started; its launcher dies
#                        and leaves its uv and Python serving from app\backend (plus an orphaned worker there). This
#                        build's one-liner, then a start: this build serves, alone, the workspace is kept.
#   legacy-foreign       the same, but the old app is closed and only foreign programs (cmd.exe, an open file) and an
#                        orphaned .tools Python hold app\backend.
#   running              The one-liner while the previous release is running: on 8765, and on 8766 with 8765 held by
#                        another program. Then a start: this build serves, one backend for the install, workspace kept.
#   single-instance      8765 held by another program; the app started twice 0.3 s apart, then again 10 s later.
#                        Exactly one backend serves the install; the later launches exit 0 and name its URL.
#   profile-paths        A profile/home with a space and non-ASCII characters (Windows: USERPROFILE; macOS/Linux:
#                        HOME): one-liner (default folder), version, doctor, self-check (not on macOS: verify runs it),
#                        serve, uninstall (workspace kept; program, shortcuts, PATH entry, link gone).
#   offline              After the install, started with every proxy variable pointing at a proxy that refuses all:
#                        the app serves, the update check went to the proxy and failed; checks failing three times in
#                        a row are said once, in plain words (could not reach GitHub, run the doctor), no raw error.
#                        macOS also: the install's files (all but the launcher) carry the download quarantine
#                        first; start clears it (S15). Linux also: started with no xdg-open, notify-send or DISPLAY,
#                        browser and notifications on: serves, prints the URL (S16); a read-only install folder and a
#                        64 MB install folder: refused with a clear message, nothing changed (S13).
#   rollback             This build installed; a broken next version v9.9.9 (its backend exits on import) is served.
#                        The launcher installs it, it does not come up, it is rolled back: this build serves again,
#                        skip.txt and the error status name v9.9.9, it is not installed a second time.
#                        Also the bad downloads: truncated, a flipped byte, a proxy's HTML page, for the one-liner
#                        and for `shaft-analyser update`: each refused, the install untouched.
# Windows, what a person sees of the launcher (the proofs v0.3.18's sweep owed). A window is a console of its own, as
# the desktop shortcut opens one (wincon.go: it reads the window's text and its input mode, and types Enter); what a
# command starts is traced with Win32_ProcessStartTrace (trace.ps1). Each step's line names its S number.
#   win-uninstall        S17. The install's desktop kept by OneDrive; the user PATH a REG_EXPAND_SZ with %VARS%, this
#                        install in it also as %USERPROFILE%\ShaftAnalyser\. `uninstall`: exit 0, no PowerShell, pwsh,
#                        rundll32 or script host started, the closing line asked for, shaft-analyser.exe stays, the app,
#                        .tools and both shortcuts gone, the workspace kept, the PATH entry gone with the value's kind
#                        and every other entry as written, an Explorer window at the folder.
#   win-doctor           S18. .tools\venv\Scripts\python.exe renamed: `doctor` and Doctor.bat say FAIL for the app's
#                        Python and exit non-zero; a start then (said). An app that stops at once with an error: the
#                        window says its code, points to Doctor.bat and stays until Enter, with QuickEdit off meanwhile
#                        and given back after.
#   win-install-log      S19. install.ps1 with its release address on a dead port: it fails, names its log file in
#                        %TEMP%, which holds the failure. A desktop it may not write to: it installs and says it could not
#                        add the shortcuts.
#   win-already-running  S20, S22. An app of the install left running on a port a launch does not look on, its launcher
#                        gone: a start's app refuses (code 3); the window says where the running one is, opens it, stays
#                        until Enter (QuickEdit off meanwhile, back after) and exits 3. A second start while the app runs:
#                        says where it is, opens it, closes by itself after 10 s, exit 0. The page opened through the
#                        shell: a browser started by the launcher itself, no rundll32 (S22).
#   win-starting         S21, S22. A second start during the first one's preparation, and again while its app starts:
#                        "starting in another window", the window stays 10 s and closes by itself, exit 0. The first
#                        start opens its page through the shell: a browser started by the launcher itself, no rundll32.
#   win-held-launcher    S23. While an update (to v9.9.9: this build's app and launcher) is installed, the running
#                        launcher's file is held open by another program: the window says the new launcher could not be
#                        put in place and this one keeps running; v9.9.9 serves, started by it. A start during the
#                        update's first start says that version is still starting after its update, and closes by itself.
SCENARIO=$1
. "$(dirname "$0")/lib.sh"
say "scenario $SCENARIO on $RUNNER_OS: this build $N${PREV:+, previous release $PREV}"
export SHAFT_NOTIFY=0
UP=240   # seconds for a start to serve (first start of a version prepares Python: ~30 s here)

# ---- process helpers -------------------------------------------------------------------------------------------------
winpid() { cat "/proc/$1/winpid" 2> /dev/null || echo "$1"; }
# kill_tree <pid>: a process started here and everything it started (an app closed with its window)
kill_tree() {
  if $WIN; then taskkill //T //F //PID "$(winpid "$1")" > /dev/null 2>&1 || true; return 0; fi
  local kids k; kids=$(pgrep -P "$1" || true)
  kill -9 "$1" 2> /dev/null || true
  for k in $kids; do kill_tree "$k"; done
}
# kill_only <pid>: the process alone; what it started lives on (a launcher that crashed)
kill_only() { if $WIN; then taskkill //F //PID "$(winpid "$1")" > /dev/null 2>&1 || true; else kill -9 "$1" 2> /dev/null || true; fi; }
# wait_exit <pid> <seconds>: until it exits; sets RC to its exit status (124: still running)
wait_exit() {
  local i; RC=124
  for i in $(seq $(($2 * 5))); do alive "$1" || { wait "$1" && RC=0 || RC=$?; return 0; }; sleep 0.2; done
}
# Windows holders of a folder. tools: the install's own Python sleeping there (an orphaned worker); foreign: cmd.exe +
# ping there, and a PowerShell holding one of its files open (an editor, an antivirus scan)
hold_tools() {
  (cd "$2" && exec "$1/.tools/venv/Scripts/python.exe" -c "import time; time.sleep(1500)") &
  HOLDERS+=($!); SA_PIDS+=($!)
}
hold_foreign() {
  (cd "$1" && exec cmd //c "ping -n 1500 127.0.0.1 >nul") &
  HOLDERS+=($!); SA_PIDS+=($!)
  # the marker is written once the file is open: a PowerShell that could not open it stops there, and the scenario fails
  local f m; f=$(wp "$1/pyproject.toml"); m="$T/holding-${#OPENED[@]}"
  powershell -NoProfile -Command "\$ErrorActionPreference = 'Stop'; \$f = [IO.File]::Open('$f', 'Open', 'Read', 'Read');
    if (\$f) { [IO.File]::WriteAllText('$(wp "$m")', 'open') }; Start-Sleep 1500" &
  HOLDERS+=($!); SA_PIDS+=($!); OPENED+=("$m")
}
holders_alive() {
  local p m; sleep 2
  for m in ${OPENED[@]+"${OPENED[@]}"}; do
    for _ in $(seq 60); do [ -f "$m" ] && break; sleep 0.5; done
    [ -f "$m" ] || fail "the PowerShell holder never opened its file in $1: the scenario would prove nothing"
  done
  for p in "${HOLDERS[@]}"; do alive "$p" || fail "holder pid $p is not running: the scenario would prove nothing"; done
  ok "${#HOLDERS[@]} holders running in $1"
}
HOLDERS=(); OPENED=()

# ---- Windows: a window as the desktop shortcut opens one; what a command starts --------------------------------------
# wincon <name> [wincon.go's options and steps] -- <program> [args]: the program in a console window of its own, watched
# as a person watches it (wincon.go's header): its report in $LOGS/<name>.con, the window's text in $LOGS/<name>.window.
# Built from wincon.go by wincon_build (at a scenario's start: a window watched at a given moment must not wait for a
# build). Its arguments are passed as they are (Windows paths: wp).
WINCON=""
wincon_build() {
  [ -z "$WINCON" ] || return 0
  WINCON="$T/wincon.exe"
  go build -o "$(wp "$WINCON")" "$(wp "$HERE/wincon.go")" > "$LOGS/wincon-build.log" 2>&1 \
    || fail "the console helper wincon.go did not build: $(cat "$LOGS/wincon-build.log")"
}
wincon() {
  local name=$1 rc=0; shift
  wincon_build
  MSYS2_ARG_CONV_EXCL='*' "$WINCON" -out "$(wp "$LOGS/$name.window")" "$@" > "$LOGS/$name.con" 2>&1 || rc=$?
  sed "s/^/    $name| /" "$LOGS/$name.con"
  return $rc
}
con() { sed -n "s/^$2=//p" "$LOGS/$1.con" | tail -1 | tr -d '\r'; }   # con <name> <key>: a value wincon printed
# trace_on <name>: every process started on this computer from now (trace.ps1: Win32_ProcessStartTrace, the kernel's
# process-start events; the runners run as administrator) until trace_off <name>, which writes what the launchers
# started to $LOGS/<name>.tree (probe.py tree) and prints it. A control (cmd.exe) is started as soon as the trace is on:
# a trace that did not see it proves nothing.
trace_on() {
  local n=$1 i
  rm -f "$T/$n.ready" "$T/$n.stop"
  powershell -NoProfile -ExecutionPolicy Bypass -File "$(wp "$HERE/trace.ps1")" "$(wp "$LOGS/$n.procs")" "$(wp "$T/$n.ready")" \
    "$(wp "$T/$n.stop")" > "$LOGS/$n.trace" 2>&1 &
  TRACER=$!; SA_PIDS+=($!)
  for i in $(seq 300); do [ -f "$T/$n.ready" ] && break; alive "$TRACER" || break; sleep 0.2; done
  [ -f "$T/$n.ready" ] || fail "the process-start trace (Win32_ProcessStartTrace) did not start: $(cat "$LOGS/$n.trace")"
  cmd //c "exit 0"
  say "process-start trace on ($n): Win32_ProcessStartTrace"
}
trace_off() {
  local n=$1
  touch "$T/$n.stop"
  wait_exit "$TRACER" 60
  [ "$RC" = 0 ] || fail "the process-start trace did not end (exit $RC): $(cat "$LOGS/$n.trace")"
  probe tree "$(wp "$LOGS/$n.procs")" | tr -d '\r' > "$LOGS/$n.tree" || fail "the process-start trace could not be read"
  sed "s/^/    trace $n| /" "$LOGS/$n.tree"
  grep -qi '^other .* cmd\.exe$' "$LOGS/$n.tree" || fail "the process-start trace did not see its control (cmd.exe): it would prove nothing"
}
# no_script_host <name>: no launcher in that trace started a PowerShell, rundll32 or script host, itself or through
# what it started
no_script_host() {
  local bad; bad=$(grep -iE '^child .* (powershell|pwsh|rundll32|wscript|cscript|mshta)\.exe ' "$LOGS/$1.tree" || true)
  [ -z "$bad" ] || fail "a launcher started a program security software flags: $(echo "$bad" | tr '\n' ';')"
}
# opened_browser <name>: the browser a launcher started itself to open its page (the one the shell chose), else fails
opened_browser() {
  local o; o=$(grep -iE '^opened [0-9]+ [0-9]+ (msedge|chrome|firefox|iexplore|brave|opera|launcher)\.exe$' "$LOGS/$1.tree" || true)
  [ -n "$o" ] || fail "no browser was started by a launcher ($(probe browser | tr -d '\r'); it started: $(grep -E '^(opened|child)' "$LOGS/$1.tree" | tr '\n' ';'))"
  echo "$o" | head -1
}
# kill_install <home>: every process running from that install (an app left running with no launcher)
kill_install() {
  SC_HOME="$(wp "$1")" powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { \$_.ExecutablePath -and
    \$_.ExecutablePath.StartsWith(\$env:SC_HOME + '\\', [StringComparison]::OrdinalIgnoreCase) } |
    ForEach-Object { Stop-Process -Id \$_.ProcessId -Force -ErrorAction SilentlyContinue }" || true
  sleep 2
}
# wait_line <file> <regex> <seconds>: until a line of that log matches
wait_line() {
  local end=$((SECONDS + $3))
  while [ $SECONDS -lt $end ]; do grep -qE "$2" "$1" 2> /dev/null && return 0; sleep 0.1; done
  return 1
}
# next_release <dir> <tag> [slow]: this build as a later release <tag>: its app zip with app/VERSION <tag> (slow: its
# app takes 30 s longer to start, as a first start reading every file does), this build's Windows launcher, checksums
next_release() {
  mkdir -p "$1"
  "$PY" -I -c "
import hashlib, os, shutil, sys, zipfile
src, dst, tag, slow, exe = sys.argv[1:6]
with zipfile.ZipFile(src) as zi, zipfile.ZipFile(os.path.join(dst, 'shaft-analyser-app.zip'), 'w', zipfile.ZIP_DEFLATED) as zo:
    for i in zi.infolist():
        d = zi.read(i.filename)
        if i.filename == 'app/VERSION': d = (tag + '\n').encode()
        if slow and i.filename == 'app/backend/src/shaft/__init__.py': d = b'import time as _t; _t.sleep(30)\n' + d
        zo.writestr(i, d)
shutil.copy(exe, dst)
with open(os.path.join(dst, 'checksums.txt'), 'w') as f:
    for n in ('shaft-analyser-app.zip', os.path.basename(exe)):
        f.write(hashlib.sha256(open(os.path.join(dst, n), 'rb').read()).hexdigest() + '  ' + n + '\n')
" "$(wp "$DIST/shaft-analyser-app.zip")" "$(wp "$1")" "$2" "${3:-}" "$(wp "$DIST/shaft-analyser-windows-amd64.exe")"
}

# ---- the scenarios -------------------------------------------------------------------------------------------------
self_update() {   # self-update-holders / self-update-export (Windows)
  local H; H="$(up "$USERPROFILE")/ShaftAnalyser"
  install_prev "$H"; plant_shaft "$H"
  local gate="$T/allow-update"
  serve "$DIST" "$N" 8012 --gate "$(wp "$gate")"
  SHAFT_UPDATE_BASE=http://127.0.0.1:8012 SHAFT_UPDATE_CHECK_S=2 launch prev "$(exe_of "$H")" start --no-browser
  local port; port=$(wait_up "$H" $UP) || fail "$PREV did not come up"
  ok "$PREV serves on $port"
  local app; app=$(app_in_use "$H")
  if [ "$1" = export ]; then
    "$PY" -I "$(wp "$HERE/job.py")" "$port" "$(wp "$H/sample_input/synthetic_shaft.laz")" "$(wp "$T")" start || fail "the job could not be started"
  fi
  hold_tools "$H" "$app/backend"; hold_foreign "$app/backend"; holders_alive "$app/backend"
  touch "$gate"; say "update allowed: /latest -> $N"
  if [ "$1" = export ]; then
    # the update must be downloaded and waiting while the export still runs, or this proves nothing
    field_wait=$(probe watch "$(wp "$H/updates/status.json")" ready "$N" 120) || fail "$N was not downloaded within 2 min"
    local busy; busy=$(curl -s "http://127.0.0.1:$port/api/jobs" | "$PY" -I -c "import json,sys; print(sum(j.get('status') in ('queued','running') for j in json.load(sys.stdin)))")
    say "$N downloaded and waiting ('$field_wait'); jobs queued or running: $busy"
    [ "$busy" -ge 1 ] || fail "the export had already ended when $N was ready: the scenario proved nothing"
    "$PY" -I "$(wp "$HERE/job.py")" "$port" "" "$(wp "$T")" finish || fail "the exports running during the update did not finish whole"
    ok "the exports finished whole while $N was waiting to install"
  fi
  port=$(wait_version "$H" "$N" 480) || fail "$PREV did not update itself to $N with $(basename "$app")\\backend held"
  holders_alive "$app/backend"
  local st i; for i in $(seq 20); do st=$(field "$H/updates/status.json" state); [ "$st" = updated ] || [ "$st" = current ] && break; sleep 1; done
  [ "$st" = updated ] || [ "$st" = current ] || fail "status.json state is '$st', expected updated"
  [ "$(field "$H/updates/status.json" current)" = "$N" ] || fail "status.json current is not $N"
  [ "$(tr -d '[:space:]' < "$H/app.current")" = "app-$N" ] || fail "app.current is '$(cat "$H/app.current")', expected app-$N"
  "$(exe_of "$H")" version | grep -F "$N" || fail "the launcher was not replaced by $N's"
  exactly_one "$H"; shaft_kept "$H"
  ok "$PREV updated itself to $N while held (port $port, status $st)"
}

legacy() {   # legacy-orphan / legacy-foreign (Windows)
  local H; H="$(up "$USERPROFILE")/ShaftAnalyser" L=v0.3.7
  mkdir -p "$T/legacy"
  gh release download "$L" --repo "$RELEASES_REPO" --dir "$T/legacy" --pattern "ShaftAnalyser-$L-windows-x64.zip"
  unzip -q "$T/legacy/ShaftAnalyser-$L-windows-x64.zip" -d "$(dirname "$H")"
  HOMES+=("$H"); [ -f "$H/app/VERSION" ] && [ ! -e "$H/app.current" ] || fail "$L's zip is not the app\\ layout"
  SHAFT_AUTO_UPDATE=0 launch legacy "$(exe_of "$H")" start --no-browser
  local lpid=$LAUNCHED port; port=$(wait_up "$H" $UP) || fail "$L did not come up"
  ok "$L serves on $port from $H\\app"
  plant_shaft "$H"
  if [ "$1" = orphan ]; then
    kill_only "$lpid"; sleep 2
    [ -n "$(ours "$H")" ] || fail "the orphaned server is not answering (nothing left to test)"
    ok "launcher killed; its uv and Python still serve on $port from app\\backend"
    hold_tools "$H" "$H/app/backend"; holders_alive "$H/app/backend"
  else
    kill_tree "$lpid"; sleep 2
    [ -z "$(ours "$H")" ] || fail "$L still serves after it was closed"
    hold_tools "$H" "$H/app/backend"; hold_foreign "$H/app/backend"; holders_alive "$H/app/backend"
  fi
  serve_this
  one_liner "$H" "$(this_base)" "$LOGS/install-this.log" || fail "this build's one-liner failed over $L with app\\backend held"
  SHAFT_AUTO_UPDATE=0 launch new "$(exe_of "$H")" start --no-browser
  port=$(wait_version "$H" "$N" $UP) || fail "after the one-liner over $L the install does not serve $N (serves: $(ours "$H" | tr '\n' ';'))"
  exactly_one "$H"; shaft_kept "$H"
  [ "$(tr -d '[:space:]' < "$H/app.current")" = "app-$N" ] || fail "app.current is '$(cat "$H/app.current" 2> /dev/null)', expected app-$N"
  "$(exe_of "$H")" version | grep -F "$N" || fail "shaft-analyser.exe is not $N's"
  "$(exe_of "$H")" doctor || fail "doctor fails after the upgrade over $L"
  ok "$L ($1 holder) upgraded to $N by the one-liner; serves on $port"
}

running_case() {   # running_case <home>: 8765 held by another program (moved) or not
  local H=$1 moved=false port0 port old new
  [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8765/api/health)" = 404 ] && moved=true
  install_prev "$H"; plant_shaft "$H"
  SHAFT_AUTO_UPDATE=0 launch "prev-$(basename "$(dirname "$H")")" "$(exe_of "$H")" start --no-browser; old=$LAUNCHED
  port0=$(wait_up "$H" $UP) || fail "$PREV did not come up"
  if $moved; then [ "$port0" != 8765 ] || fail "$PREV took 8765 although it is held"; fi
  ok "$PREV running from $H on $port0 (launcher pid $old)"
  local t0; t0=$(date +%s)
  one_liner "$H" "$(this_base)" "$LOGS/install-this-$(basename "$(dirname "$H")").log" \
    || fail "the one-liner failed while $PREV was running on $port0"
  SHAFT_AUTO_UPDATE=0 launch "new-$(basename "$(dirname "$H")")" "$(exe_of "$H")" start --no-browser; new=$LAUNCHED
  port=$(wait_version "$H" "$N" $UP) \
    || fail "after the one-liner (run while $PREV served on $port0) the install does not serve $N; it serves: $(ours "$H" | tr '\n' ';') (installer: $(grep -iE 'running|close|failed' "$LOGS/install-this-$(basename "$(dirname "$H")").log" | head -2 | tr '\n' ' '))"
  # an old app whose files were replaced under it reports the new VERSION from disk: settle, then judge processes
  sleep 15
  exactly_one "$H"; shaft_kept "$H"
  port=$(ours "$H" | head -1 | cut -d' ' -f1)
  local ts; ts=$(listener_start "$port")
  say "the backend on $port started at $ts; the one-liner started at $t0"
  [ -n "$ts" ] && [ "$ts" -ge "$t0" ] || fail "the backend serving the install on $port is $PREV's, started before the one-liner (its files were replaced under it, so it reports $N): the old app was never stopped"
  alive "$new" || probe version "$port" > /dev/null || fail "nothing serves after the new launch"
  ok "one-liner while $PREV ran on $port0: $PREV stopped, $N serves on $port"
}
running() {   # both cases, each reported (a subshell each: its failure prints its diagnostics and ends only it)
  local r1=0 r2=0
  serve_this
  dummy_listener 8765; local dummy=$DUMMY
  ( trap on_exit EXIT; SCENARIO="running (8765 held, app on a moved port)"; running_case "$T/moved/ShaftAnalyser" ) || r1=$?
  kill "$dummy" 2> /dev/null || true; sleep 1
  ( trap on_exit EXIT; SCENARIO="running (app on 8765)"; running_case "$T/default/ShaftAnalyser" ) || r2=$?
  [ "$r1" = 0 ] && [ "$r2" = 0 ] || fail "one-liner while the previous release runs: moved port $([ $r1 = 0 ] && echo passed || echo FAILED), 8765 $([ $r2 = 0 ] && echo passed || echo FAILED)"
}

single_instance() {   # both launch patterns are judged, each problem reported, then the scenario fails if any
  local H="$T/single/ShaftAnalyser" port a b c probs=()
  serve_this; install_this "$H"; plant_shaft "$H"
  dummy_listener 8765
  SHAFT_AUTO_UPDATE=0 launch first "$(exe_of "$H")" start --no-browser; a=$LAUNCHED
  sleep 0.3
  SHAFT_AUTO_UPDATE=0 launch second "$(exe_of "$H")" start --no-browser; b=$LAUNCHED
  port=$(wait_up "$H" $UP) || fail "the app did not come up"
  ok "serving on $port"
  wait_exit "$b" 90; local rb=$RC ra=124
  if [ "$rb" = 124 ]; then wait_exit "$a" 5; ra=$RC; fi
  if [ "$rb" = 124 ] && [ "$ra" = 124 ]; then
    probs+=("S6: two launches 0.3 s apart both kept running ($(ours "$H" | tr '\n' ';'))")
  else
    local rsecond=$rb; [ "$rb" = 124 ] && rsecond=$ra
    [ "$rsecond" = 0 ] || probs+=("S6: of two launches 0.3 s apart the second exited $rsecond, not 0 ('already running'): $(grep -iE 'error|already' "$LOGS/second.log" "$LOGS/first.log" | head -2 | tr '\n' ' ')")
  fi
  port=$(wait_up "$H" 30) || fail "nothing serves the install after the first two launches"
  sleep 10
  SHAFT_AUTO_UPDATE=0 launch third "$(exe_of "$H")" start --no-browser; c=$LAUNCHED
  wait_exit "$c" 90
  if [ "$RC" = 124 ]; then probs+=("S5: a launch 10 s later kept running: a second backend ($(ours "$H" | tr '\n' ';'))")
  elif [ "$RC" != 0 ]; then probs+=("S5: a launch 10 s later exited $RC, not 0")
  elif ! grep -qF "127.0.0.1:$port" "$LOGS/third.log"; then probs+=("S5: a launch 10 s later did not name the running app's URL http://127.0.0.1:$port")
  fi
  local n; n=$(ours "$H" | grep -c . || true)
  [ "$n" = 1 ] || probs+=("$n backends serve the install's workspace at the end: $(ours "$H" | tr '\n' ';')")
  if [ ${#probs[@]} -gt 0 ]; then
    local p; for p in "${probs[@]}"; do printf '::error::single-instance: %s\n' "$p"; done
    fail "${#probs[@]} problem(s): ${probs[*]}"
  fi
  ok "one backend on $port; the later launches said so and exited 0"
}

profile_paths() {
  local P
  if $WIN; then
    P="$(up 'C:\Users')/J$(printf '\xc3\xb6')rg M$(printf '\xc3\xbc')ller"
    mkdir -p "$P/Desktop"; export USERPROFILE; USERPROFILE="$(wp "$P")"
  else
    P="$T/J$(printf '\xc3\xb6')rg M$(printf '\xc3\xbc')ller"; mkdir -p "$P"; export HOME="$P"
  fi
  local H="$P/ShaftAnalyser"
  say "profile: $(wp "$P")"
  serve_this
  ONE_LINER_DEFAULT_HOME=1 one_liner "$H" "$(this_base)" "$LOGS/install-this.log" || fail "the one-liner failed with the profile $(wp "$P")"
  HOMES+=("$H")
  [ -x "$(exe_of "$H")" ] || fail "the default install folder is not $(wp "$H")"
  plant_shaft "$H"
  "$(exe_of "$H")" version | grep -F "$N" || fail "version"
  "$(exe_of "$H")" doctor || fail "doctor fails in $(wp "$H")"
  if [ "$RUNNER_OS" != macOS ]; then "$(exe_of "$H")" check || fail "the self-check fails in $(wp "$H")"; fi
  SHAFT_AUTO_UPDATE=0 launch app "$(exe_of "$H")" start --no-browser; local a=$LAUNCHED port
  port=$(wait_version "$H" "$N" $UP) || fail "the app does not serve from $(wp "$H")"
  probe page "$port" || fail "the app's page is not served"
  kill_tree "$a"; sleep 3
  "$(exe_of "$H")" uninstall | tee "$LOGS/uninstall.log" || fail "uninstall failed"
  if $WIN; then
    # the running launcher cannot delete its own file, and starts nothing to do it afterwards (a script host started by
    # an unsigned program is a detection rule of security software): it stays, and its closing line names the folder
    # to delete (S17 has the rest)
    [ -e "$(exe_of "$H")" ] || fail "uninstall deleted the running program on Windows"
    grep -qF "Delete the folder $(wp "$H") to finish" "$LOGS/uninstall.log" || fail "the uninstall's closing line does not name the folder $(wp "$H")"
  else
    local i; for i in $(seq 30); do [ -e "$(exe_of "$H")" ] || break; sleep 1; done
    [ ! -e "$(exe_of "$H")" ] || fail "uninstall left the program $(exe_of "$H")"
  fi
  for d in .tools updates sample_input "app-$N" app app.current; do [ ! -e "$H/$d" ] || fail "uninstall left $d"; done
  shaft_kept "$H"
  if $WIN; then
    SC_DIR="$(wp "$H")" powershell -NoProfile -Command "if (([Environment]::GetEnvironmentVariable('Path','User') -split ';') -contains \$env:SC_DIR) { exit 1 }" \
      || fail "uninstall left $(wp "$H") in the user PATH"
    [ ! -e "$(up "$(powershell -NoProfile -Command "[Environment]::GetFolderPath('Desktop')" | tr -d '\r')")/Shaft Analyser.lnk" ] || fail "uninstall left the desktop shortcut"
  else
    [ ! -e "$HOME/.local/bin/shaft-analyser" ] && [ ! -L "$HOME/.local/bin/shaft-analyser" ] || fail "uninstall left ~/.local/bin/shaft-analyser"
  fi
  ok "install, doctor, check, serve and uninstall with the profile $(wp "$P")"
}

offline() {
  local H="$T/offline/ShaftAnalyser" port
  serve_this; install_this "$H"
  [ "$RUNNER_OS" = macOS ] && plant_quarantine "$H"   # G7 (S15): started from a quarantined folder, offline too
  "$PY" -I -c "
import socket, sys, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(('127.0.0.1', 18080)); s.listen(50)
while True:
    c, _ = s.accept(); open(sys.argv[1], 'a').write(time.strftime('%H:%M:%S') + ' refused\n'); c.close()
" "$(wp "$LOGS/proxy.log")" &
  SA_PIDS+=($!); sleep 1
  HTTPS_PROXY=http://127.0.0.1:18080 HTTP_PROXY=http://127.0.0.1:18080 ALL_PROXY=http://127.0.0.1:18080 SHAFT_UPDATE_CHECK_S=5 \
    launch offline "$(exe_of "$H")" start --no-browser
  local a=$LAUNCHED
  port=$(wait_version "$H" "$N" $UP) || fail "the app does not start offline"
  probe page "$port" || fail "the app's page is not served offline"
  sleep 30
  alive "$a" || fail "the launcher exited while offline"
  [ -s "$LOGS/proxy.log" ] || fail "the update check never went to the proxy (the scenario would prove nothing)"
  local st msg n; st=$(field "$H/updates/status.json" state); msg=$(field "$H/updates/status.json" message)
  n=$(grep -c "could not reach GitHub" "$LOGS/offline.log" || true)
  if [ "$st" = error ]; then
    # checks failing three times in a row are said (since v0.3.18: an update that can never arrive is not silent), in
    # plain words and once: what is wrong and the doctor, not the error Go gave (that goes to the window's next line)
    case "$msg" in *"could not reach GitHub to look for updates since"*) ;; *) fail "offline, status.json says error, not that the check could not reach GitHub: $msg";; esac
    printf '%s' "$msg" | grep -qi "doctor" || fail "offline, the banner does not name the doctor: $msg"
    ! printf '%s' "$msg" | grep -qiE 'proxyconnect|dial tcp|Head "|127\.0\.0\.1|EOF|connection' || fail "offline, the banner shows the raw error: $msg"
    [ "$n" = 1 ] || fail "offline, the window said the failing check $n times, not once"
  elif [ "$st" = unchecked ]; then
    # since v0.3.18's fix: a check that keeps failing is a quiet note, not an error (an offline computer is normal);
    # plain words and once, naming the doctor, never the error Go gave
    case "$msg" in *"Not checked for updates since"*) ;; *) fail "offline, status.json says unchecked without saying since when: $msg";; esac
    printf '%s' "$msg" | grep -qi "doctor" || fail "offline, the note does not name the doctor: $msg"
    ! printf '%s' "$msg" | grep -qiE 'proxyconnect|dial tcp|Head "|127\.0\.0\.1|EOF|connection' || fail "offline, the note shows the raw error: $msg"
    n=$(grep -c "Not checked for updates since" "$LOGS/offline.log" || true)
    [ "$n" = 1 ] || fail "offline, the window said the failing check $n times, not once"
  fi
  probe version "$port" > /dev/null || fail "the app stopped answering"
  ok "offline: serves $N on $port; $(wc -l < "$LOGS/proxy.log" | tr -d ' ') update checks refused by the proxy, status '${st:-none}'${msg:+: $msg}"
  [ "$RUNNER_OS" = macOS ] && quarantine_cleared "$H"
  kill_tree "$a"; sleep 2
  [ "$RUNNER_OS" = Linux ] || return 0
  headless "$H"   # G7 (S16)
  # S13: a read-only install folder: the one-liner refuses, the install is untouched
  local before after rc=0
  before=$(cd "$H" && find . -path ./workspace -prune -o -print | sort | md5sum)
  chmod -R a-w "$H"
  one_liner "$H" "$(this_base)" "$LOGS/install-readonly.log" || rc=$?
  chmod -R u+w "$H"
  after=$(cd "$H" && find . -path ./workspace -prune -o -print | sort | md5sum)
  [ "$rc" != 0 ] || fail "the one-liner into a read-only folder reported success"
  [ "$before" = "$after" ] || fail "the one-liner into a read-only folder changed it"
  "$(exe_of "$H")" version | grep -F "$N" || fail "the install does not run after the read-only attempt"
  ok "read-only folder: refused (exit $rc: $(grep -iE 'denied|read-only|writ' "$LOGS/install-readonly.log" | head -1)), untouched"
  # S13: a 64 MB install folder: refused with a clear message
  local S="$T/small"; mkdir -p "$S"; sudo mount -t tmpfs -o size=64m tmpfs "$S"; sudo chown "$(id -u):$(id -g)" "$S"
  rc=0; one_liner "$S/ShaftAnalyser" "$(this_base)" "$LOGS/install-small.log" || rc=$?
  [ "$rc" != 0 ] || fail "the one-liner into a 64 MB folder reported success"
  grep -qiE 'space|disk|free|full' "$LOGS/install-small.log" || fail "the one-liner into a 64 MB folder failed without saying the disk is full"
  ok "64 MB folder: refused (exit $rc: $(grep -iE 'space|disk|free|full' "$LOGS/install-small.log" | head -1))"
  sudo umount "$S" || true
}

rollback() {
  local H="$T/rb/ShaftAnalyser" B="$T/broken" port
  serve_this; install_this "$H"; plant_shaft "$H"
  # the broken next version: this build's app zip, app/VERSION v9.9.9, its backend exits on import
  mkdir -p "$B"
  "$PY" -I -c "
import hashlib, sys, zipfile
src, dst = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst + '/shaft-analyser-app.zip', 'w', zipfile.ZIP_DEFLATED) as zo:
    for i in zi.infolist():
        d = zi.read(i.filename)
        if i.filename == 'app/VERSION': d = b'v9.9.9\n'
        if i.filename == 'app/backend/src/shaft/__init__.py': d = b'raise SystemExit(\"CI: this release is broken on purpose\")\n'
        zo.writestr(i, d)
h = hashlib.sha256(open(dst + '/shaft-analyser-app.zip', 'rb').read()).hexdigest()
open(dst + '/checksums.txt', 'w').write(h + '  shaft-analyser-app.zip\n')
" "$(wp "$DIST/shaft-analyser-app.zip")" "$(wp "$B")"
  serve "$B" v9.9.9 8012 --gate "$(wp "$T/allow-broken")"
  SHAFT_UPDATE_BASE=http://127.0.0.1:8012 SHAFT_UPDATE_CHECK_S=10 launch rb "$(exe_of "$H")" start --no-browser
  local a=$LAUNCHED
  port=$(wait_version "$H" "$N" $UP) || fail "$N did not come up"
  ok "$N serves on $port; v9.9.9 (broken) is the newest release"
  touch "$T/allow-broken"; say "v9.9.9 offered: /latest -> v9.9.9"
  local msg   # the error status lasts until the next update check (~10 s): watched every 0.1 s
  msg=$(probe watch "$(wp "$H/updates/status.json")" error v9.9.9 450) || { alive "$a" || fail "the launcher exited during the bad update"; fail "no error status for v9.9.9 within 7.5 min"; }
  grep -q "Installed v9.9.9" "$LOGS/rb.log" || fail "the launcher never installed v9.9.9 (the scenario would prove nothing)"
  ok "error status: $msg"
  port=$(wait_version "$H" "$N" $UP) || fail "after the roll back $N does not serve again (serves: $(ours "$H" | tr '\n' ';'))"
  grep -qx v9.9.9 "$H/updates/skip.txt" || fail "skip.txt does not name v9.9.9"
  [ "$(installed_version "$H")" = "$N" ] || fail "the app folder in use is $(installed_version "$H"), not $N"
  sleep 40   # two more update checks: v9.9.9 is not installed again
  [ "$(grep -c "Installed v9.9.9" "$LOGS/rb.log")" = 1 ] || fail "v9.9.9 was installed again after its roll back"
  probe version "$port" | grep -qx "$N" || fail "$N stopped serving after the roll back"
  exactly_one "$H"; shaft_kept "$H"
  ok "v9.9.9 rolled back; $N serves on $port; skipped from now on"
  kill_tree "$a"; sleep 2
  bad_downloads "$H"
}

snapshot() { (cd "$1" && find . -path ./workspace -prune -o -path ./.tools -prune -o -type f -print | sort | while read -r f; do cksum "$f"; done) | cksum; }
bad_downloads() {
  local H=$1 mode before rc port=8020 out
  before=$(snapshot "$H")
  for mode in truncate flip html; do
    port=$((port + 1))
    serve "$DIST" "$N" "$port" --mode "$mode"
    rc=0; ONE_LINER_SCRIPT_BASE="$(this_base)" one_liner "$H" "http://127.0.0.1:$port/download/$N" "$LOGS/install-$mode.log" || rc=$?
    [ "$rc" != 0 ] || fail "the one-liner reported success with a $mode download"
    [ "$(snapshot "$H")" = "$before" ] || fail "the one-liner with a $mode download changed the install"
    ok "one-liner, $mode download: refused (exit $rc: $(grep -iE 'checksum|cannot|no package|fail' "$LOGS/install-$mode.log" | head -1)), install untouched"
    port=$((port + 1))
    serve "$DIST" v9.9.9 "$port" --mode "$mode"
    rc=0; out=$(SHAFT_UPDATE_BASE="http://127.0.0.1:$port" "$(exe_of "$H")" update 2>&1) || rc=$?
    echo "$out" | sed 's/^/    update| /'
    [ "$rc" != 0 ] || fail "shaft-analyser update reported success with a $mode download"
    [ ! -e "$H/updates/staged/READY" ] || fail "a $mode download was staged for installing"
    [ "$(snapshot "$H")" = "$before" ] || fail "shaft-analyser update with a $mode download changed the install"
    ok "update, $mode download: refused (exit $rc), install untouched"
  done
  "$(exe_of "$H")" version | grep -F "$N" || fail "the install does not run after the bad downloads"
}

plant_quarantine() {   # every file and folder of the install but the launcher, as a browser-downloaded zip gives them
  local H=$1 n
  find "$H" -path "$H/workspace" -prune -o \( -type f -o -type d \) ! -path "$(exe_of "$H")" -print0 \
    | xargs -0 xattr -w com.apple.quarantine "0083;$(printf %x "$(date +%s)");Safari;CI" 2> /dev/null || true   # (planting; counted below)
  n=$(xattr -r -l "$H" 2> /dev/null | grep -c com.apple.quarantine || true)
  [ "$n" -gt 100 ] || fail "quarantine was not planted ($n files)"
  ok "quarantine planted on $n files"
}
quarantine_cleared() {
  local n; n=$(xattr -r -l "$1" 2> /dev/null | grep -c com.apple.quarantine || true)
  [ "$n" = 0 ] || fail "$n files still carry the quarantine after start"
  ok "start cleared the quarantine"
}

headless() {   # headless <home>: an installed copy started with browser and notifications on, no desktop
  local H=$1 port bin="$T/bin" d f p
  mkdir -p "$bin"
  for d in /usr/local/bin /usr/bin /bin; do
    for f in "$d"/*; do
      case "$(basename "$f")" in xdg-open|notify-send|x-www-browser|www-browser|sensible-browser|gio|firefox|google-chrome*|chromium*|microsoft-edge*) continue;; esac
      p="$bin/$(basename "$f")"
      # (-L as well as -e: a dangling link, like grub-ntldr-img in ubuntu-26.04's /usr/bin, is a link that exists but
      # fails -e; /bin is /usr/bin, so every name is met twice)
      [ -e "$p" ] || [ -L "$p" ] || ln -s "$f" "$p"
    done
  done
  if PATH="$bin" command -v xdg-open > /dev/null; then fail "xdg-open still on the PATH"; fi
  launch hl env -u DISPLAY -u WAYLAND_DISPLAY -u BROWSER PATH="$bin" SHAFT_NOTIFY=1 SHAFT_AUTO_UPDATE=0 "$(exe_of "$H")" start
  local a=$LAUNCHED
  port=$(wait_version "$H" "$N" $UP) || fail "the app does not start without a desktop"
  sleep 5
  alive "$a" || fail "the launcher exited without a desktop"
  grep -F "http://127.0.0.1:$port" "$LOGS/hl.log" || fail "the URL was not printed"
  ok "headless: serves $N on $port, URL printed, no browser or notifier needed"
  kill_tree "$a"
}

# ---- Windows: the launcher's proofs that v0.3.18's sweep owed (S17-S23) ----------------------------------------------
win_uninstall() {   # S17
  local H OD SF='Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders' desk0 menu desk want rc=0 last line
  H="$(up "$USERPROFILE")/ShaftAnalyser"; OD="$(up "$USERPROFILE")/OneDrive/Desktop"
  serve_this
  # a desktop kept by OneDrive, not the profile's own Desktop: the installer puts its shortcut there, the uninstall must
  # find it there
  desk0=$(probe reg get "$SF" Desktop | tr -d '\r')
  mkdir -p "$OD"
  probe reg set "$SF" Desktop ExpandString '%USERPROFILE%\OneDrive\Desktop'
  ONE_LINER_DEFAULT_HOME=1 one_liner "$H" "$(this_base)" "$LOGS/install-this.log" || fail "this build's one-liner failed"
  HOMES+=("$H")
  menu="$(up "$(powershell -NoProfile -Command "[Environment]::GetFolderPath('Programs')" | tr -d '\r')")/Shaft Analyser.lnk"
  desk="$OD/Shaft Analyser.lnk"
  [ -f "$desk" ] || fail "the installer did not put its desktop shortcut in the OneDrive desktop $(wp "$OD") (the scenario would prove nothing)"
  [ -f "$menu" ] || fail "the installer made no Start-menu shortcut $(wp "$menu") (the scenario would prove nothing)"
  plant_shaft "$H"
  # the user PATH: a REG_EXPAND_SZ with %VAR% entries of its own, this install as the installer wrote it, and again
  # written with a %VAR% and a trailing backslash
  want=$(probe userpath plant "$(wp "$H")" | tr -d '\r') || fail "the user PATH could not be planted"
  say "user PATH planted (REG_EXPAND_SZ); the uninstall must leave: $want"
  trace_on uninstall
  "$(exe_of "$H")" uninstall < /dev/null > "$LOGS/uninstall.log" 2>&1 || rc=$?
  trace_off uninstall
  sed 's/^/    uninstall| /' "$LOGS/uninstall.log"
  [ "$rc" = 0 ] || fail "S17: uninstall exited $rc"
  grep -q '^root ' "$LOGS/uninstall.tree" || fail "the process-start trace did not see the uninstall start (it would prove nothing)"
  no_script_host uninstall
  local started; started=$({ grep -E '^child ' "$LOGS/uninstall.tree" || true; } | awk '{print $4}' | sort -u | tr '\n' ' ')
  ok "S17: the uninstall started no PowerShell, pwsh, rundll32 or script host (Win32_ProcessStartTrace); it started: ${started:-nothing}"
  grep '^note ' "$LOGS/uninstall.tree" | sed 's/^/S17: meanwhile, by another program: /' || true
  last=$({ grep -v '^[[:space:]]*$' "$LOGS/uninstall.log" || true; } | tail -1 | tr -d '\r')
  line="Shaft Analyser is removed. Delete the folder $(wp "$H") to finish (your workspace with its shafts is in it: keep it if you want them)."
  [ "$last" = "$line" ] || fail "S17: the closing line is '$last', not '$line'"
  ok "S17: the closing line: $last"
  [ -f "$(exe_of "$H")" ] || fail "S17: the uninstall deleted shaft-analyser.exe (it runs then: it must stay, for the person to delete the folder)"
  for d in .tools updates sample_input "app-$N" app app.current Doctor.bat Self-check.bat README.txt; do [ ! -e "$H/$d" ] || fail "S17: uninstall left $d"; done
  shaft_kept "$H"
  ok "S17: shaft-analyser.exe stays; the app, .tools, updates and sample_input are gone; the workspace is kept"
  [ ! -e "$menu" ] || fail "S17: uninstall left the Start-menu shortcut $(wp "$menu")"
  [ ! -e "$desk" ] || fail "S17: uninstall left the desktop shortcut in the OneDrive desktop $(wp "$desk")"
  ok "S17: both shortcuts are gone (Start menu; the OneDrive desktop)"
  probe userpath check "$want" || fail "S17: the user PATH after the uninstall is not what it held less this install, as a REG_EXPAND_SZ with its %VARS%"
  ok "S17: the user PATH entry is gone; the value is still a REG_EXPAND_SZ and every other entry is as written, %VARS% kept"
  if explorer_at "$H"; then ok "S17: an Explorer window shows $(wp "$H")"
  else fail "S17: no Explorer window shows $(wp "$H") after the uninstall"; fi
  probe reg set "$SF" Desktop "${desk0%%$'\t'*}" "${desk0#*$'\t'}"
}
# explorer_at <folder>: an Explorer window shows that folder (the shell's windows, asked through Shell.Application)
explorer_at() {
  local w
  for _ in $(seq 20); do
    w=$(powershell -NoProfile -Command "(New-Object -ComObject Shell.Application).Windows() | ForEach-Object { try { \$_.Document.Folder.Self.Path } catch { } }" 2> /dev/null | tr -d '\r')
    printf '%s\n' "$w" | grep -qixF "$(wp "$1")" && return 0
    sleep 1
  done
  say "Explorer windows: ${w:-none}; $(tasklist //FI 'IMAGENAME eq explorer.exe' //NH 2>&1 | tr -d '\r' | grep -v '^$' | head -3 | tr '\n' ' ')"
  return 1
}

win_doctor() {   # S18
  local H="$T/doc/ShaftAnalyser" py rc how app
  wincon_build; serve_this; install_this "$H"; plant_shaft "$H"
  py="$H/.tools/venv/Scripts/python.exe"
  [ -f "$py" ] && [ -f "$H/Doctor.bat" ] || fail "no app Python or no Doctor.bat in $(wp "$H") (the scenario would prove nothing)"
  mv "$py" "$py.ci-renamed"
  say "the app's Python renamed: $(wp "$py") -> python.exe.ci-renamed"
  for how in shaft-analyser.exe Doctor.bat; do
    rc=0
    if [ "$how" = Doctor.bat ]; then cmd //c "$(wp "$H/Doctor.bat")" < /dev/null > "$LOGS/doctor-$how.log" 2>&1 || rc=$?
    else "$(exe_of "$H")" doctor < /dev/null > "$LOGS/doctor-$how.log" 2>&1 || rc=$?; fi
    sed "s/^/    $how| /" "$LOGS/doctor-$how.log"
    grep -qF "FAIL ] the app's Python is missing (" "$LOGS/doctor-$how.log" || fail "S18: $how did not say FAIL for the app's Python"
    ! grep -q "All good" "$LOGS/doctor-$how.log" || fail "S18: $how said All good with the app's Python missing"
    [ "$rc" != 0 ] || fail "S18: $how exited 0 with the app's Python missing"
    ok "S18: $how, the app's Python missing: exit $rc, $(grep -F "FAIL ] the app's Python" "$LOGS/doctor-$how.log" | head -1 | sed 's/^ *//')"
  done
  # a start with the app's Python missing: the window says why and keeps it until Enter, or the start puts the Python
  # back (uv makes the environment again) and the app serves
  wincon nopython 'expect:Shaft Analyser running at http|Doctor\.bat' 'alive:10' 'enter' 'exit?:30' -- \
    "$(wp "$(exe_of "$H")")" start --no-browser || fail "S18: the start with the app's Python missing (above)"
  if grep -q 'Shaft Analyser running at http' "$LOGS/nopython.window"; then
    [ -f "$py" ] || fail "S18: the app serves but its Python is still missing?"
    ok "S18: a start with the app's Python missing puts it back itself (uv makes the environment again) and the app serves: no window to keep"
  else
    [ "$(con nopython exit)" != running ] && [ "$(con nopython exit)" != 0 ] || fail "S18: the failed start's window did not keep its code until Enter (exit $(con nopython exit))"
    ok "S18: a start with the app's Python missing keeps its window until Enter, pointing to Doctor.bat (exit $(con nopython exit))"
  fi
  kill_install "$H"
  [ -f "$py" ] || mv "$py.ci-renamed" "$py"
  # an app that stops at once with an error (its code broken): the window keeps the code and points to Doctor.bat until
  # Enter, with QuickEdit off while it waits and given back after
  app=$(app_in_use "$H")
  printf 'raise SystemExit("CI: this app is broken on purpose")\n' > "$app/backend/src/shaft/__init__.py"
  touch "$H/updates/reinstall"
  wincon broken -quickedit 'expect:stopped with an error \(code [0-9]+\)' 'expect:Doctor\.bat in' 'expect:Press Enter to close' \
    'alive:10' 'enter' 'exit:30' -- "$(wp "$(exe_of "$H")")" start --no-browser || fail "S18: the failed start's window did not stay until Enter (above)"
  grep -qF "Doctor.bat in $(wp "$H")" "$LOGS/broken.window" || fail "S18: the failed start's window does not point to Doctor.bat in $(wp "$H")"
  [ "$(con broken exit)" != 0 ] || fail "S18: the failed start exited 0"
  case "$(con broken mode_running)" in *quickedit=0*) ;; *) fail "S18: QuickEdit is on while the window waits: $(con broken mode_running)";; esac
  case "$(con broken mode_after)" in *quickedit=1*) ;; *) fail "S18: QuickEdit is not given back: $(con broken mode_after)";; esac
  ok "S18: a start that fails keeps its window until Enter, says its code and points to Doctor.bat (exit $(con broken exit)); QuickEdit off while it waits ($(con broken mode_running)), back after ($(con broken mode_after))"
}

win_install_log() {   # S19
  local H="$T/il/ShaftAnalyser" rc=0 log desk
  serve_this
  # the release address on a dead port: the install fails, names its log file in %TEMP%, and that file holds it
  ONE_LINER_SCRIPT_BASE="$(this_base)" one_liner "$H" "http://127.0.0.1:9/download/$N" "$LOGS/install-dead.log" || rc=$?
  [ "$rc" != 0 ] || fail "S19: install.ps1 reported success with its release address on a dead port"
  grep -q "shaft-analyser install failed (install.ps1 line" "$LOGS/install-dead.log" || fail "S19: install.ps1 failed without its failure line"
  log=$(sed -n 's/^.*What it did is written in \(.*\.log\).*$/\1/p' "$LOGS/install-dead.log" | tail -1 | tr -d '\r')
  [ -n "$log" ] || fail "S19: install.ps1's failure does not name its log file"
  "$PY" -I -c "
import os, sys, tempfile
p = sys.argv[1]
norm = lambda d: os.path.normcase(os.path.realpath(d))
b = open(p, 'rb').read() if os.path.isfile(p) else b''
text = b.decode('utf-16') if b[:2] in (b'\xff\xfe', b'\xfe\xff') else b.decode('utf-8', 'replace')
print('log %s: in %s; %%TEMP%% is %s; %d bytes; holds the failure: %s' % (p, norm(os.path.dirname(p)), norm(tempfile.gettempdir()), len(b), 'install failed' in text))
sys.exit(0 if norm(os.path.dirname(p)) == norm(tempfile.gettempdir()) and 'install failed' in text else 1)
" "$log" || fail "S19: the log file it names ($log) is not in %TEMP%, does not exist or does not hold the failure"
  ok "S19: a failed install names its log file in %TEMP% ($log), which holds what it did and the failure"
  # a desktop no one may write to (a locked-down company desktop): the install goes on and says it made no shortcuts
  desk=$(powershell -NoProfile -Command "[Environment]::GetFolderPath('Desktop')" | tr -d '\r')
  icacls "$desk" //deny "$USERNAME:(W)" > /dev/null || fail "could not deny writing to the desktop (the scenario would prove nothing)"
  rc=0; one_liner "$H" "$(this_base)" "$LOGS/install-desk.log" || rc=$?
  icacls "$desk" //remove:d "$USERNAME" > /dev/null || true
  HOMES+=("$H")
  [ "$rc" = 0 ] || fail "S19: the install failed when only its desktop shortcut could not be made"
  grep -q "Could not add the Start-menu and desktop shortcuts (" "$LOGS/install-desk.log" || fail "S19: the install did not say it could not add its shortcuts"
  [ ! -e "$(up "$desk")/Shaft Analyser.lnk" ] || fail "S19: a desktop shortcut was made after all (the scenario proved nothing)"
  "$(exe_of "$H")" version | grep -F "$N" || fail "S19: the install does not run"
  ok "S19: a desktop it cannot write to: the install goes on and says '$(grep -o "Could not add the Start-menu and desktop shortcuts ([^)]*)" "$LOGS/install-desk.log" | head -1)'"
}

win_running() {   # S20, S22
  local H="$T/ar/ShaftAnalyser" a pid port=8790
  wincon_build; serve_this; install_this "$H"; plant_shaft "$H"
  say "$(probe browser | tr -d '\r')"
  # an app of this install left running on a port a launch does not look on (8765-8784), its launcher and its port
  # file gone: it holds the workspace, so the app a new start runs refuses (code 3)
  SHAFT_AUTO_UPDATE=0 launch left "$(exe_of "$H")" start --no-browser --port $port; a=$LAUNCHED
  for _ in $(seq $UP); do probe version $port > /dev/null 2>&1 && break; sleep 1; done
  probe version $port > /dev/null || fail "the app did not come up on $port"
  kill_only "$a"; sleep 2
  rm -f "$H/updates/port.txt"
  probe version $port > /dev/null || fail "the app stopped with its launcher (the scenario would prove nothing)"
  pid=$(netstat -ano | tr -d '\r' | awk -v p="127.0.0.1:$port" '$2 == p && $4 == "LISTENING" {print $5; exit}')
  if [ -f "$H/workspace/.serve.json" ]; then
    say "the app wrote .serve.json: $(cat "$H/workspace/.serve.json")"
    pid=$(probe field "$(wp "$H/workspace/.serve.json")" pid | tr -d '\r')
  else
    printf '{"pid": %s, "port": %s}\n' "$pid" "$port" > "$H/workspace/.serve.json"
    say "this build's app writes no .serve.json (the backend's half of it is not in this build): written here as the app will, {\"pid\": $pid, \"port\": $port}"
  fi
  ok "an app of the install left running on $port (process $pid), its launcher gone"
  trace_on running
  SHAFT_AUTO_UPDATE=0 wincon exit3 -quickedit "expect:already running at http://127\\.0\\.0\\.1:$port \\(process $pid\\), so this window started nothing new" \
    'expect:Opening it in your browser' 'expect:Press Enter to close' 'alive:15' 'enter' 'exit:30' -- "$(wp "$(exe_of "$H")")" start \
    || fail "S20: the window of a start whose app found the workspace served (code 3) did not say where it runs, or did not stay until Enter (above)"
  sleep 3
  trace_off running
  [ "$(con exit3 exit)" = 3 ] || fail "S20: the start exited $(con exit3 exit), not 3 (the app's code when another app serves its workspace, which the launcher passes on)"
  case "$(con exit3 mode_running)" in *quickedit=0*) ;; *) fail "S20: QuickEdit is on while the window waits: $(con exit3 mode_running)";; esac
  case "$(con exit3 mode_after)" in *quickedit=1*) ;; *) fail "S20: QuickEdit is not given back: $(con exit3 mode_after)";; esac
  ok "S20: the app already running: the window says 'already running at http://127.0.0.1:$port (process $pid)', opens it, stays until Enter (still open 15 s later), exit 3; QuickEdit off while it waits ($(con exit3 mode_running)), back after ($(con exit3 mode_after))"
  no_script_host running
  ok "S22: the running app opened through the shell, by $(opened_browser running); no rundll32, PowerShell or script host (Win32_ProcessStartTrace)"
  # a second start while the launcher's app runs: it says where the app is, opens it, and its window closes by itself
  kill_install "$H"; rm -f "$H/workspace/.serve.json"
  SHAFT_AUTO_UPDATE=0 launch app "$(exe_of "$H")" start --no-browser; a=$LAUNCHED
  port=$(wait_up "$H" $UP) || fail "the app did not come up"
  SHAFT_AUTO_UPDATE=0 wincon second "expect:already running at http://127\\.0\\.0\\.1:$port; opening it in your browser" \
    'expect:closes by itself in 10 seconds' 'alive:7' 'exit:10' -- "$(wp "$(exe_of "$H")")" start \
    || fail "S20: a second start while the app runs did not say where it is, or its window did not close by itself (above)"
  [ "$(con second exit)" = 0 ] || fail "S20: a second start while the app runs exited $(con second exit), not 0"
  ok "S20: a second start while the app runs says 'already running at http://127.0.0.1:$port', opens it, stays 10 s and closes by itself, exit 0"
  kill_tree "$a"
}

win_starting() {   # S21, S22
  local H="$T/st/ShaftAnalyser" a port
  wincon_build; serve_this; install_this "$H"; plant_shaft "$H"
  say "$(probe browser | tr -d '\r')"
  trace_on starting
  # during the first start's preparation (the app's package linked again: a few seconds), a second start: the app is
  # starting in another window; it waits for it, then says where it is, and its window closes by itself
  touch "$H/updates/reinstall"
  SHAFT_AUTO_UPDATE=0 launch first "$(exe_of "$H")" start; a=$LAUNCHED   # the browser allowed, as the shortcut starts it
  wait_line "$LOGS/first.log" 'Preparing Python' 60 || fail "the first start never prepared"
  SHAFT_AUTO_UPDATE=0 wincon second 'expect:starting in another window; waiting for it' \
    'expect:it opens in your browser when ready|already running at http' 'expect:closes by itself in 10 seconds' 'alive:7' 'exit:10' \
    -- "$(wp "$(exe_of "$H")")" start || fail "S21: a start during another's preparation did not say so, or its window did not stay 10 s and close (above)"
  [ "$(con second exit)" = 0 ] || fail "S21: the second start exited $(con second exit), not 0"
  ok "S21: a start during another's preparation: '$(grep -o 'Shaft Analyser is starting in another window; waiting for it' "$LOGS/second.window" | head -1)', then '$(grep -oE 'it opens in your browser when ready[^)]*\)|already running at http[^;]*' "$LOGS/second.window" | head -1)'; stayed 10 s, closed by itself, exit 0"
  port=$(wait_up "$H" $UP) || fail "the first start's app did not come up"
  sleep 5   # its launcher opens the browser at the app's first answer
  kill_tree "$a"; kill_install "$H"
  # after the first start wrote where its app will be, before the app answers: the second start says it opens in the
  # browser when ready, and its window closes by itself
  rm -f "$H/updates/port.txt"
  SHAFT_AUTO_UPDATE=0 launch first2 "$(exe_of "$H")" start; a=$LAUNCHED
  wait_line "$H/updates/port.txt" '^answered=0' 120 || fail "the first start never wrote its port file"
  grep -q '^browser=1' "$H/updates/port.txt" || fail "the first start's port file does not say it opens the browser"
  SHAFT_AUTO_UPDATE=0 wincon third 'expect:starting in another window; it opens in your browser when ready \(http://127\.0\.0\.1:[0-9]+\)' \
    'expect:closes by itself in 10 seconds' 'alive:7' 'exit:10' -- "$(wp "$(exe_of "$H")")" start \
    || fail "S21: a start while another's app was starting did not say so, or its window did not stay 10 s and close (above)"
  [ "$(con third exit)" = 0 ] || fail "S21: the third start exited $(con third exit), not 0"
  ok "S21: a start while another's app starts says '$(grep -o 'starting in another window; it opens in your browser when ready ([^)]*)' "$LOGS/third.window" | head -1)', stays 10 s, closes by itself, exit 0"
  port=$(wait_up "$H" $UP) || fail "the first start's app did not come up"
  sleep 5
  trace_off starting
  no_script_host starting
  ok "S22: the first start opened its app through the shell, by $(opened_browser starting); no rundll32, PowerShell or script host (Win32_ProcessStartTrace)"
  kill_tree "$a"
}

win_held_launcher() {   # S23
  local H="$T/hl/ShaftAnalyser" B="$T/next" a port f m
  wincon_build; serve_this; install_this "$H"; plant_shaft "$H"
  next_release "$B" v9.9.9 slow
  serve "$B" v9.9.9 8012 --gate "$(wp "$T/allow-next")"
  SHAFT_UPDATE_BASE=http://127.0.0.1:8012 SHAFT_UPDATE_CHECK_S=2 launch hl "$(exe_of "$H")" start --no-browser; a=$LAUNCHED
  port=$(wait_version "$H" "$N" $UP) || fail "$N did not come up"
  ok "$N serves on $port; v9.9.9 (this build's app and launcher) is the next release"
  # the running launcher's file held as an antivirus scan holds it: open, reading, sharing no deletion (no rename)
  f=$(wp "$(exe_of "$H")"); m="$T/holding-launcher"
  powershell -NoProfile -Command "\$ErrorActionPreference = 'Stop'; \$f = [IO.File]::Open('$f', 'Open', 'Read', 'Read');
    if (\$f) { [IO.File]::WriteAllText('$(wp "$m")', 'open') }; Start-Sleep 900" > "$LOGS/holder.log" 2>&1 &
  HOLDERS+=($!); SA_PIDS+=($!)
  for _ in $(seq 60); do [ -f "$m" ] && break; sleep 0.5; done
  [ -f "$m" ] || fail "the launcher's file could not be held open ($(cat "$LOGS/holder.log")): the scenario would prove nothing"
  ok "shaft-analyser.exe held open by another program (read, shared for reading only)"
  touch "$T/allow-next"; say "update allowed: /latest -> v9.9.9"
  wait_line "$LOGS/hl.log" 'could not be put in place' 300 || fail "S23: no word about the new launcher within 5 min (the update: $(grep -iE 'v9\.9\.9|update' "$LOGS/hl.log" | tail -3 | tr '\n' ' '))"
  grep -q "Installed v9.9.9" "$LOGS/hl.log" || fail "S23: v9.9.9 was not installed (the scenario would prove nothing)"
  local said; said=$({ grep -m1 'could not be put in place' "$LOGS/hl.log" || true; } | tr -d '\r')
  case "$said" in "The new launcher of v9.9.9 could not be put in place ("*"); this one keeps running."*) ;;
    *) fail "S23: the window said '$said'";; esac
  ok "S23: the window says: $said"
  # a launch during that update's first start (its app reading every file for the first time)
  wait_line "$H/updates/port.txt" '^updating=v9\.9\.9' 180 || fail "the start of v9.9.9 after its update never wrote its port file"
  SHAFT_AUTO_UPDATE=0 wincon during 'expect:Version v9\.9\.9 is still starting after its update' 'expect:closes by itself in 10 seconds' \
    'alive:7' 'exit:10' -- "$(wp "$(exe_of "$H")")" start || fail "S23: a start during the update's first start did not say it is still starting, or its window did not stay 10 s and close (above)"
  [ "$(con during exit)" = 0 ] || fail "S23: the start during the update exited $(con during exit), not 0"
  ok "S23: a start during the update's first start says '$(grep -o 'Version v9\.9\.9 is still starting after its update ([^)]*)' "$LOGS/during.window" | head -1)', stays 10 s, exit 0"
  port=$(wait_version "$H" v9.9.9 $UP) || fail "S23: v9.9.9 did not come up with the launcher that kept running"
  "$(exe_of "$H")" version | tee "$LOGS/version.log" | grep -qF "(launcher $N)" || fail "S23: the launcher in use is not $N's: $(cat "$LOGS/version.log")"
  holders_alive "$(wp "$H")"
  exactly_one "$H"; shaft_kept "$H"
  ok "S23: v9.9.9 serves on $port, started by $N's launcher, which kept running while held"
  kill_tree "$a"
}

case $SCENARIO in
  self-update-holders) self_update holders ;;
  self-update-export|self-update) self_update export ;;
  legacy-orphan) legacy orphan ;;
  legacy-foreign) legacy foreign ;;
  running) running ;;
  single-instance) single_instance ;;
  profile-paths) profile_paths ;;
  offline) offline ;;
  rollback) rollback ;;
  win-uninstall) win_uninstall ;;
  win-doctor) win_doctor ;;
  win-install-log) win_install_log ;;
  win-already-running) win_running ;;
  win-starting) win_starting ;;
  win-held-launcher) win_held_launcher ;;
  *) fail "unknown scenario $SCENARIO" ;;
esac
