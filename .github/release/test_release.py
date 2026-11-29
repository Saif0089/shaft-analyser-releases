"""The release rules of decide.py and the notes of notes.py, on made-up repositories (no network).

  python3 -I -m unittest discover -s .github/release -p 'test_*.py'
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decide as D  # noqa: E402
import notes as N  # noqa: E402

A, B, C, M = "a" * 40, "b" * 40, "c" * 40, "d" * 40       # commits: v0.3.16's, the pre-released code, other code, a merge
TA, TB, TC = "1" * 40, "2" * 40, "3" * 40                 # their trees (the merge M has B's tree)


def state(sha: str, tree: str, *releases: D.Release, latest: str = "v0.3.16", tags: tuple[str, ...] = ()) -> D.State:
    rel = [D.Release("v0.3.16", commit=A, tree=TA), D.Release("v0.3.15", commit="e" * 40)] + list(releases)
    return D.State(sha, tree, "0.3", rel, latest, list(tags))


def pre(tag: str = "v0.3.17", commit: str = B, tree: str = TB, **kw) -> D.Release:
    return D.Release(tag, prerelease=True, commit=commit, tree=tree, **kw)


def run(st: D.State, prerelease=False, force=False, dry_run=False, ref_given=False) -> D.Decision:
    return D.decide(st, prerelease=prerelease, force=force, dry_run=dry_run, ref_given=ref_given)


class Releases(unittest.TestCase):
    def test_the_latest_release_code_is_not_released_again(self):
        self.assertEqual(run(state(A, TA)).action, "none")

    def test_a_merge_that_changes_no_file_is_the_same_code(self):
        self.assertEqual(run(state(M, TA)).action, "none")

    def test_force_releases_the_same_code_as_the_next_version(self):
        d = run(state(A, TA), force=True)
        self.assertEqual((d.action, d.version, d.prerelease), ("build", "v0.3.17", False))

    def test_new_code_is_the_next_patch(self):
        d = run(state(C, TC))
        self.assertEqual((d.action, d.version), ("build", "v0.3.17"))
        self.assertIn("as the latest release (was v0.3.16)", d.message)

    def test_the_first_release_of_a_new_minor_is_patch_one(self):
        st = state(C, TC)
        st.base = "0.4"
        self.assertEqual(run(st).version, "v0.4.1")

    def test_no_release_yet(self):
        st = D.State(C, TC, "0.3", [], "", [])
        self.assertEqual((run(st).action, run(st).version), ("build", "v0.3.1"))

    def test_a_branch_is_released_only_as_a_pre_release_or_a_dry_run(self):
        with self.assertRaises(SystemExit):
            run(state(C, TC), ref_given=True)

    def test_a_dry_run_of_a_branch_always_builds(self):
        d = run(state(A, TA), dry_run=True, ref_given=True)
        self.assertEqual((d.action, d.version), ("build", "v0.3.17"))
        self.assertTrue(d.message.startswith("would publish v0.3.17"))


class PreReleases(unittest.TestCase):
    def test_a_pre_release_takes_the_next_patch_and_leaves_the_latest(self):
        d = run(state(B, TB), prerelease=True, ref_given=True)
        self.assertEqual((d.action, d.version, d.prerelease), ("build", "v0.3.17", True))
        self.assertEqual(d.message, "publish v0.3.17 as a pre-release; latest stays v0.3.16")

    def test_the_dry_run_line(self):
        d = run(state(B, TB), prerelease=True, dry_run=True, force=True, ref_given=True)
        self.assertEqual(d.message, "would publish v0.3.17 as a pre-release; latest stays v0.3.16")

    def test_a_rehearsal_of_code_already_pre_released_says_the_real_run_would_not_build(self):
        d = run(state(B, TB, pre()), prerelease=True, dry_run=True, ref_given=True)
        self.assertEqual((d.action, d.version), ("build", "v0.3.18"))
        self.assertEqual(d.message, "would publish v0.3.18 as a pre-release; latest stays v0.3.16 (but a real run would "
                                    f"not build: {B} is already pre-release v0.3.17)")
        # asked to force, the rehearsal is what the real run does: no note
        d = run(state(B, TB, pre()), prerelease=True, dry_run=True, force=True, ref_given=True)
        self.assertEqual(d.message, "would publish v0.3.18 as a pre-release; latest stays v0.3.16")
        # new code: the rehearsal is the real run
        self.assertEqual(run(state(C, TC, pre()), prerelease=True, dry_run=True, ref_given=True).message,
                         "would publish v0.3.18 as a pre-release; latest stays v0.3.16")

    def test_the_same_code_is_not_pre_released_twice(self):
        d = run(state(B, TB, pre()), prerelease=True, ref_given=True)
        self.assertEqual((d.action, d.version), ("none", "v0.3.17"))
        d = run(state(B, TB, pre()), prerelease=True, ref_given=True, force=True)
        self.assertEqual((d.action, d.version, d.prerelease), ("build", "v0.3.18", True))

    def test_the_latest_release_code_is_not_pre_released(self):
        self.assertEqual(run(state(A, TA), prerelease=True).action, "none")

    def test_main_can_be_pre_released(self):
        d = run(state(C, TC), prerelease=True)
        self.assertEqual((d.action, d.version, d.prerelease), ("build", "v0.3.17", True))


class Promotion(unittest.TestCase):
    def test_releasing_the_pre_released_commit_promotes_it(self):
        d = run(state(B, TB, pre()))
        self.assertEqual((d.action, d.version), ("promote", "v0.3.17"))
        self.assertIn("nothing rebuilt", d.message)

    def test_a_tree_identical_merge_to_main_promotes_it(self):
        self.assertEqual((run(state(M, TB, pre())).action, run(state(M, TB, pre())).version), ("promote", "v0.3.17"))

    def test_the_schedule_follows_the_same_rule(self):
        # a scheduled run has no inputs: every flag arrives as "", which is false
        st = state(M, TB, pre())
        D.gather, gather = (lambda ref: st), D.gather
        try:
            with tempfile.TemporaryDirectory() as t:
                out = Path(t) / "out"
                D.main(["--ref", "", "--prerelease", "", "--force", "", "--dry-run", "", "--output", str(out)])
                kv = dict(l.split("=", 1) for l in out.read_text(encoding="utf-8").splitlines())
        finally:
            D.gather = gather
        self.assertEqual((kv["action"], kv["promote"], kv["go"], kv["version"]), ("promote", "v0.3.17", "false", ""))

    def test_force_builds_a_new_version_instead(self):
        d = run(state(B, TB, pre()), force=True)
        self.assertEqual((d.action, d.version, d.prerelease), ("build", "v0.3.18", False))

    def test_other_code_takes_a_version_no_pre_release_holds(self):
        d = run(state(C, TC, pre()))
        self.assertEqual((d.action, d.version), ("build", "v0.3.18"))

    def test_a_deleted_pre_release_keeps_its_number(self):
        # deleted: no release any more, its tag stays (in the releases repository or the source's)
        for tags in (("v0.3.16", "v0.3.17"), ("v0.3.17",)):
            self.assertEqual(run(state(B, TB, tags=tags)).version, "v0.3.18")

    def test_a_draft_holds_its_number_but_is_never_promoted(self):
        d = run(state(B, TB, pre(draft=True)))
        self.assertEqual((d.action, d.version), ("build", "v0.3.18"))

    def test_a_pre_release_older_than_the_latest_is_not_promoted(self):
        st = state(B, TB, pre(), D.Release("v0.3.18", commit=C, tree=TC), latest="v0.3.18")
        d = run(st)
        self.assertEqual((d.action, d.version), ("build", "v0.3.19"))

    def test_the_newest_of_two_pre_releases_of_the_same_code(self):
        d = run(state(B, TB, pre(), pre("v0.3.18")))
        self.assertEqual(d.version, "v0.3.18")

    def test_a_pre_release_commit_gone_from_the_source_is_matched_by_id_only(self):
        self.assertEqual(run(state(M, TB, pre(tree=""))).action, "build")
        self.assertEqual(run(state(B, TB, pre(tree=""))).action, "promote")


class Notes(unittest.TestCase):
    def scores(self, t: str) -> Path:
        for p in ("linux-x64", "windows-x64"):
            d = Path(t) / f"score-{p}"
            d.mkdir()
            (d / "score.json").write_text(json.dumps({"a": {"pass": True}, "b": {"pass": False},
                                                     "four classes wrong": {"pass": True, "wrong_pct": 1.5}}), encoding="utf-8")
        return Path(t)

    def test_a_promoted_pre_release_has_exactly_a_release_notes(self):
        with tempfile.TemporaryDirectory() as t:
            s = self.scores(t)
            full, prer = N.make("v0.3.17", B, s, False), N.make("v0.3.17", B, s, True)
        self.assertIn("| linux-x64 | 2/3 criteria passed | 1.5 % |", full)
        self.assertNotIn("latest/download", prer)
        self.assertIn("releases/download/v0.3.17/install.ps1", prer)
        self.assertIn("SHAFT_VERSION=v0.3.17 sh", prer)
        self.assertTrue(prer.rstrip().endswith(f"Commit: {B}") and full.rstrip().endswith(f"Commit: {B}"))
        self.assertEqual(N.promote(prer), full)
        self.assertEqual(N.promote(prer.replace("\n", "\r\n")), full)   # github.com may hand the body back with CRLF

    def test_a_release_notes_are_as_before(self):
        # v0.3.16's notes, as the workflow's shell wrote them before notes.py
        want = """Shaft Analyser v0.3.16 — passed every check before release.

| Platform | Self-check on the synthetic shaft | Four classes wrong |
|---|---|---|
| linux-x64 | 25/25 criteria passed | 0.0632 % |
| macos-arm64 | 25/25 criteria passed | 0.0632 % |
| windows-x64 | 25/25 criteria passed | 0.0632 % |

Install or upgrade with one command:

- macOS / Linux: `curl -fsSL https://github.com/Saif0089/shaft-analyser-releases/releases/latest/download/install.sh | sh`
- Windows PowerShell: `irm https://github.com/Saif0089/shaft-analyser-releases/releases/latest/download/install.ps1 | iex`
- Windows cmd: `powershell -NoProfile -c "irm https://github.com/Saif0089/shaft-analyser-releases/releases/latest/download/install.ps1 | iex"`

Installed copies update themselves to this version (verified against checksums.txt).

Commit: dd86c0b3911527056f323336b81aa98b35fd2692
"""
        with tempfile.TemporaryDirectory() as t:
            for p in ("windows-x64", "linux-x64", "macos-arm64"):
                d = Path(t) / f"score-{p}"
                d.mkdir()
                s = {f"c{i}": {"pass": True} for i in range(24)}
                s["four classes wrong"] = {"pass": True, "wrong_pct": 0.0632}
                (d / "score.json").write_text(json.dumps(s), encoding="utf-8")
            self.assertEqual(N.make("v0.3.16", "dd86c0b3911527056f323336b81aa98b35fd2692", Path(t), False), want)

    def test_notes_without_a_pre_release_paragraph_are_refused(self):
        with tempfile.TemporaryDirectory() as t:
            full = N.make("v0.3.17", B, self.scores(t), False)
        with self.assertRaises(SystemExit):
            N.promote(full)


if __name__ == "__main__":
    unittest.main()
