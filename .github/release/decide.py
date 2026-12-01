#!/usr/bin/env python3
"""What a run of release.yml does with the source commit it is given: build a new version (a release or a pre-release),
promote a pre-release of the same code to the latest release, or nothing. The one place these rules live: the
workflow's decide job, its 5-minute schedule and tools/release.sh's rehearsal (--plan) all run this file.

  decide.py [--ref REF] [--prerelease] [--force] [--dry-run] [--output FILE]
      reads both repositories through the GitHub CLI (gh), prints the decision, and writes it as key=value lines to
      FILE ($GITHUB_OUTPUT in the workflow). Exit 1 when the run must not go on (a pre-release or a dry run is the only
      use of --ref; a version that would not be newer than the latest release).

The rules:
- The latest release is what github.com/<repo>/releases/latest names: the newest release that is neither a draft nor a
  pre-release. Installed copies update to it, and only to it; a pre-release is never offered to them.
- The same code: the same commit, or a commit with the same tree (a merge to main that changes no file counts).
- A release of the latest release's code does nothing (force: a new version).
- A release of a pre-release's code promotes that pre-release: its tag and files become the latest release, nothing is
  rebuilt (force: a new version instead). Only a pre-release newer than the latest release is promoted; a scheduled
  run follows the same rule, so a merge of the pre-released code to main promotes it within one schedule.
- A pre-release of code that is already the latest release, or already a pre-release, does nothing (force: a new one).
- Anything else is a new version: the next patch of the source's VERSION above every version that a release (drafts
  and pre-releases included) or a tag of either repository holds. A version once handed out, also a pre-release deleted
  since (its tags stay), never names other code: a copy that installed it would never update to a release that reused
  its number.
- A dry run with --ref is a rehearsal of that code and always builds (else every check skips and it looks green).

Environment: SOURCE_REPO, RELEASES_REPO (the repositories); SOURCE_GH_TOKEN, RELEASES_GH_TOKEN (each one's token;
unset: gh's own login).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass, field

COMMIT_RE = re.compile(r"Commit: ([0-9a-f]{40})")


@dataclass
class Release:
    tag: str
    draft: bool = False
    prerelease: bool = False
    commit: str = ""   # the source commit its notes name ("Commit: <sha>"); "" when they name none
    tree: str = ""     # that commit's tree; "" when unknown


@dataclass
class State:
    sha: str                      # the source commit this run is about
    tree: str                     # its tree
    base: str                     # the source's VERSION at that commit (MAJOR.MINOR)
    releases: list[Release]       # every release of the releases repository
    latest: str = ""              # the tag /releases/latest names ("" when there is none)
    tags: list[str] = field(default_factory=list)   # tags of both repositories


@dataclass
class Decision:
    action: str                   # build | promote | none
    version: str = ""             # build: the new version; promote: the pre-release made the latest
    prerelease: bool = False      # build: published as a pre-release
    message: str = ""


def vparts(v: str) -> tuple[int, ...] | None:
    m = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", v)
    return tuple(int(x) for x in m.groups()) if m else None


def newer(a: str, b: str) -> bool:
    """a is a later version than b (b "" or not a version: a is newer when it is a version)."""
    pa, pb = vparts(a), vparts(b)
    return pa is not None and (pb is None or pa > pb)


def next_version(base: str, taken: list[str]) -> str:
    n = 0
    for t in taken:
        m = re.fullmatch(r"v" + re.escape(base) + r"\.(\d+)", t)
        if m:
            n = max(n, int(m.group(1)))
    return f"v{base}.{n + 1}"


def decide(st: State, *, prerelease: bool, force: bool, dry_run: bool, ref_given: bool) -> Decision:
    if ref_given and not (dry_run or prerelease):
        raise SystemExit("decide: a branch or commit other than main is for dry runs and pre-releases only")
    if ref_given and dry_run and not force:
        # a rehearsal of that code always runs; when a real pre-release of it would not build, the message says so, so
        # the version the rehearsal names is never taken for the one the real run would publish
        d = decide(st, prerelease=prerelease, force=True, dry_run=True, ref_given=True)
        if prerelease:
            real = decide(st, prerelease=True, force=False, dry_run=False, ref_given=True)
            if real.action != "build":
                d.message += f" (but a real run would not build: {real.message})"
        return d
    by_tag = {r.tag: r for r in st.releases}
    latest = by_tag.get(st.latest)

    def same(r: Release | None) -> bool:
        return r is not None and bool(r.commit) and (r.commit == st.sha or (bool(r.tree) and r.tree == st.tree))

    pres = sorted((r for r in st.releases if r.prerelease and not r.draft and same(r)),
                  key=lambda r: vparts(r.tag) or (-1,), reverse=True)
    taken = [r.tag for r in st.releases] + st.tags
    version = next_version(st.base, taken)
    stays = st.latest or "none"
    if prerelease:
        if same(latest) and not force:
            return Decision("none", st.latest, message=f"{st.sha} is already released as {st.latest}, the latest release; nothing to pre-release")
        if pres and not force:
            return Decision("none", pres[0].tag, True, f"{st.sha} is already pre-release {pres[0].tag}")
        verb = "would publish" if dry_run else "publish"
        return Decision("build", version, True, f"{verb} {version} as a pre-release; latest stays {stays}")
    if same(latest) and not force:
        return Decision("none", st.latest, message=f"{st.sha} is already released as {st.latest}")
    promotable = [r for r in pres if newer(r.tag, st.latest)]
    if promotable and not force:
        p = promotable[0]
        verb = "would promote" if dry_run else "promote"
        return Decision("promote", p.tag, message=f"{verb} pre-release {p.tag} to the latest release (the same files, nothing rebuilt); latest was {stays}")
    if st.latest and not newer(version, st.latest):
        raise SystemExit(f"decide: the next version {version} would not be newer than the latest release {st.latest}")
    verb = "would publish" if dry_run else "publish"
    return Decision("build", version, False, f"{verb} {version} as the latest release (was {stays})")


# ---- reading GitHub ---------------------------------------------------------------------------------------------------

class NotFound(Exception):
    pass


def gh(path: str, jq: str, token: str | None, paginate: bool = False) -> str:
    env = dict(os.environ)
    if token:
        env["GH_TOKEN"] = token
    cmd = ["gh", "api", path, "--jq", jq] + (["--paginate"] if paginate else [])
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env)
    if p.returncode != 0:
        if "HTTP 404" in p.stderr or "HTTP 422" in p.stderr:
            raise NotFound(path)
        raise SystemExit(f"decide: gh api {path}: {p.stderr.strip()}")
    return p.stdout


def gather(ref: str) -> State:
    src, rel = os.environ["SOURCE_REPO"], os.environ["RELEASES_REPO"]
    stok, rtok = os.environ.get("SOURCE_GH_TOKEN") or None, os.environ.get("RELEASES_GH_TOKEN") or None
    try:
        sha, tree = gh(f"repos/{src}/commits/{urllib.parse.quote(ref, safe='')}", ".sha, .commit.tree.sha", stok).split()
    except (NotFound, ValueError):
        raise SystemExit(f"decide: cannot resolve {ref} in {src}")
    raw = gh(f"repos/{src}/contents/VERSION?ref={sha}", ".content", stok)
    base = base64.b64decode(raw).decode("utf-8").strip()
    releases = []
    for line in gh(f"repos/{rel}/releases?per_page=100", ".[] | {tag: .tag_name, draft, prerelease, body}", rtok, True).splitlines():
        if line.strip():
            j = json.loads(line)
            m = COMMIT_RE.search(j.get("body") or "")
            releases.append(Release(j["tag"], bool(j["draft"]), bool(j["prerelease"]), m.group(1) if m else ""))
    try:
        latest = gh(f"repos/{rel}/releases/latest", ".tag_name", rtok).strip()
    except NotFound:
        latest = ""
    tags = []
    for repo, tok in ((rel, rtok), (src, stok)):
        try:
            tags += [r.removeprefix("refs/tags/") for r in gh(f"repos/{repo}/git/matching-refs/tags/v", ".[].ref", tok, True).split()]
        except NotFound:
            pass
    trees: dict[str, str] = {sha: tree}
    for r in releases:   # trees only where the same code could matter: the latest release and the pre-releases
        if r.commit and (r.tag == latest or (r.prerelease and not r.draft)):
            if r.commit not in trees:
                try:
                    trees[r.commit] = gh(f"repos/{src}/commits/{r.commit}", ".commit.tree.sha", stok).strip()
                except NotFound:
                    trees[r.commit] = ""   # a commit no longer in the source: compared by its id only
            r.tree = trees[r.commit]
    return State(sha, tree, base, releases, latest, tags)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ref", default="")
    ap.add_argument("--prerelease", default="false")
    ap.add_argument("--force", default="false")
    ap.add_argument("--dry-run", default="false")
    ap.add_argument("--output", default="")
    a = ap.parse_args(argv)
    flag = lambda v: str(v).lower() == "true"   # noqa: E731  (workflow inputs arrive as "true"/"false"/"")
    st = gather(a.ref or "main")
    d = decide(st, prerelease=flag(a.prerelease), force=flag(a.force), dry_run=flag(a.dry_run), ref_given=bool(a.ref))
    out = {
        "go": "true" if d.action == "build" else "false",
        "action": d.action,
        "sha": st.sha,
        "version": d.version if d.action == "build" else "",
        "prerelease": "true" if d.prerelease and d.action == "build" else "false",
        "promote": d.version if d.action == "promote" else "",
        "latest": st.latest,
        "message": d.message,
    }
    print(f"{a.ref or 'main'} {st.sha} (tree {st.tree}) · latest release {st.latest or 'none'}")
    print(f"decision: {d.action} {d.version}{' pre-release' if out['prerelease'] == 'true' else ''}")
    print(d.message)
    if a.output:
        with open(a.output, "a", encoding="utf-8") as f:
            f.writelines(f"{k}={v}\n" for k, v in out.items())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
