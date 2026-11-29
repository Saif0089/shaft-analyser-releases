#!/usr/bin/env python3
"""The notes of a release (what its page on github.com says).

  notes.py make VERSION COMMIT SCORES [--prerelease]   the notes of a new release; SCORES: the folder of the self-check
                                                        scores (score-<platform>/score.json), one table row each
  notes.py promote VERSION < OLD > NEW                  a pre-release's notes, made the latest release's: the
                                                        pre-release paragraph goes, the one-command install comes in

A pre-release's paragraph sits between two HTML comments (not shown on the page), so that a promotion removes exactly
it. Every release's notes end with "Commit: <sha>": the release workflow and tools/release.sh read the source commit
from that line.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

RELEASES = "https://github.com/Saif0089/shaft-analyser-releases/releases"
PRE_START, PRE_END = "<!-- pre-release -->", "<!-- /pre-release -->"


def install_block() -> list[str]:
    return [
        "Install or upgrade with one command:",
        "",
        f"- macOS / Linux: `curl -fsSL {RELEASES}/latest/download/install.sh | sh`",
        f"- Windows PowerShell: `irm {RELEASES}/latest/download/install.ps1 | iex`",
        f'- Windows cmd: `powershell -NoProfile -c "irm {RELEASES}/latest/download/install.ps1 | iex"`',
        "",
        "Installed copies update themselves to this version (verified against checksums.txt).",
    ]


def pre_block(v: str) -> list[str]:
    d = f"{RELEASES}/download/{v}"
    return [
        PRE_START,
        f"**Pre-release, for testing.** Installed copies do not update to {v} by themselves: they stay on the latest release.",
        "",
        "Install this version (an install already on the computer is upgraded in place; its shafts and results are kept):",
        "",
        f"- macOS / Linux: `curl -fsSL {d}/install.sh | SHAFT_VERSION={v} sh`",
        f'- Windows PowerShell: `$env:SHAFT_VERSION="{v}"; irm {d}/install.ps1 | iex`',
        f"- Windows cmd: `powershell -NoProfile -c \"$env:SHAFT_VERSION='{v}'; irm {d}/install.ps1 | iex\"`",
        PRE_END,
    ]


def score_rows(scores: Path) -> list[str]:
    rows = []
    for d in sorted(scores.glob("score-*")):
        s = json.loads((d / "score.json").read_text(encoding="utf-8"))
        checks = [v for v in s.values() if isinstance(v, dict) and "pass" in v]
        ok = sum(1 for c in checks if c["pass"])
        w = next((v.get("wrong_pct") for k, v in s.items() if "four classes" in k), None)
        rows.append(f"| {d.name.removeprefix('score-')} | {ok}/{len(checks)} criteria passed | {w} % |")
    return rows


def make(v: str, commit: str, scores: Path, prerelease: bool) -> str:
    out = [f"Shaft Analyser {v} — passed every check before release.", ""]
    if prerelease:
        out += pre_block(v) + [""]
    out += ["| Platform | Self-check on the synthetic shaft | Four classes wrong |", "|---|---|---|"]
    out += score_rows(scores) + [""]
    if not prerelease:
        out += install_block() + [""]
    out += [f"Commit: {commit}"]
    return "\n".join(out) + "\n"


def promote(old: str) -> str:
    lines = old.replace("\r\n", "\n").split("\n")
    if PRE_START not in lines or PRE_END not in lines:
        raise SystemExit("notes: these notes have no pre-release paragraph")
    a, b = lines.index(PRE_START), lines.index(PRE_END)
    lines = lines[:a] + lines[b + 1:]
    if a < len(lines) and lines[a] == "":   # the blank line that followed the paragraph
        del lines[a]
    at = next((i for i, l in enumerate(lines) if l.startswith("Commit: ")), None)
    if at is None:
        raise SystemExit("notes: these notes name no commit")
    lines = lines[:at] + install_block() + [""] + lines[at:]
    return "\n".join(lines).rstrip("\n") + "\n"


def main(argv: list[str]) -> int:
    if len(argv) >= 4 and argv[0] == "make":
        sys.stdout.write(make(argv[1], argv[2], Path(argv[3]), "--prerelease" in argv[4:]))
        return 0
    if len(argv) == 2 and argv[0] == "promote":
        sys.stdout.write(promote(sys.stdin.read()))
        return 0
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
