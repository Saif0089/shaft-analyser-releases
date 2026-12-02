"""Compare the legs of a seg-hang-proof run: python compare.py <folder holding one proof-<leg>/ folder per leg>.
Prints (and appends to $GITHUB_STEP_SUMMARY) the legs' table, which legs had equal inputs, and for every segment output
file which legs have equal results, with what differs where they do not. Writes comparison.json beside the legs."""
import json
import os
import sys
from pathlib import Path

GB = 1 << 30
STAGES = ["gen", "ingest", "audit", "layout", "qc", "segment"]


def g(v):
    return f"{v / GB:.2f}" if isinstance(v, (int, float)) else "-"


def jdiff(a, b, path="", out=None, limit=12):
    out = [] if out is None else out
    if len(out) >= limit:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                out.append(f"{path}.{k}: only in {'first' if k in a else 'second'}")
            else:
                jdiff(a[k], b[k], f"{path}.{k}", out, limit)
            if len(out) >= limit:
                break
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: {len(a)} vs {len(b)} items")
        for i, (x, y) in enumerate(zip(a, b)):
            jdiff(x, y, f"{path}[{i}]", out, limit)
            if len(out) >= limit:
                break
    elif a != b:
        d = ""
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
            d = f" (diff {b - a:.3g})"
        out.append(f"{path}: {str(a)[:60]} vs {str(b)[:60]}{d}")
    return out


def _outputs(done: list, lines: list, comp: dict) -> None:
    if len(done) < 2:
        lines.append("(one leg: nothing to compare)")
        return
    lines += ["Inputs of segmentation (the steps' outputs when qc had finished):", ""]
    table(done, "upstream", lines, comp.setdefault("upstream", {}), "canonical-upstream")
    lines += ["Segmentation's outputs:", ""]
    table(done, "digests", lines, comp.setdefault("files", {}), "canonical")
    stripped = {}
    for s in done:
        for key in ("upstream", "digests"):
            for f, d in (s.get(key) or {}).items():
                for k, n in (d.get("stripped") or {}).items():
                    stripped.setdefault(f, {}).setdefault(k, n)
                if d.get("left_out"):
                    stripped.setdefault(f, {})["npz members left out"] = d["left_out"]
    lines.append("Stripped before hashing (JSON keys by path, count; npz members): " + json.dumps(stripped))
    others = {}
    for s in done:
        for f in s.get("other_changed") or {}:
            others.setdefault(f, []).append(s["leg"])
    if others:
        lines.append("")
        lines.append(f"Other files changed during segment (not its outputs; not compared): {sorted(others)[:30]}")
    lines.append("")


def jnum(a, b, acc=None):
    """Over two JSON trees: (differing leaves, max |diff| of numeric leaves, max relative diff, non-numeric differences)."""
    acc = acc if acc is not None else {"n": 0, "abs": 0.0, "rel": 0.0, "other": 0}
    if isinstance(a, dict) and isinstance(b, dict):
        for k in set(a) | set(b):
            if k in a and k in b:
                jnum(a[k], b[k], acc)
            else:
                acc["n"] += 1
                acc["other"] += 1
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for x, y in zip(a, b):
            jnum(x, y, acc)
    elif a != b:
        acc["n"] += 1
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
            d = abs(b - a)
            acc["abs"] = max(acc["abs"], d)
            acc["rel"] = max(acc["rel"], d / max(abs(a), abs(b), 1e-300))
        else:
            acc["other"] += 1
    return acc


def npz_diff(pa: Path, pb: Path, members: list) -> list:
    """For each differing member: shape, elements differing, max |diff|, max relative diff, NaN pattern equal."""
    try:
        import numpy as np
    except ImportError:
        return ["(numpy not installed: no magnitudes)"]
    out = []
    with np.load(pa, allow_pickle=False) as A, np.load(pb, allow_pickle=False) as B:
        for m in members:
            k = m[:-4] if m.endswith(".npy") else m
            if k not in A.files or k not in B.files:
                out.append(f"{k}: only in one")
                continue
            a, b = A[k], B[k]
            if a.shape != b.shape or a.dtype != b.dtype:
                out.append(f"{k}: {a.dtype}{a.shape} vs {b.dtype}{b.shape}")
                continue
            if a.dtype.kind in "fc":
                na, nb = np.isnan(a), np.isnan(b)
                ok = ~na & ~nb
                d = np.abs(a[ok].astype(np.float64) - b[ok].astype(np.float64))
                rel = d / np.maximum(np.maximum(np.abs(a[ok]), np.abs(b[ok])), 1e-300)
                out.append(f"{k}: {int((d > 0).sum())} of {a.size} differ, max |d| {d.max() if d.size else 0:.3g}, "
                           f"max rel {rel.max() if rel.size else 0:.3g}, NaN pattern {'equal' if (na == nb).all() else 'DIFFERS'}")
            else:
                out.append(f"{k}: {int((a != b).sum())} of {a.size} differ")
    return out


def table(done: list, key: str, lines: list, comp: dict, kept_dir: str) -> None:
    files = sorted(set().union(*[set(s.get(key) or {}) for s in done]))
    lines += ["| file | " + " | ".join(s["leg"] for s in done) + " | equal |", "|" + "---|" * (len(done) + 2)]
    for f in files:
        groups: dict = {}
        for s in done:
            groups.setdefault(((s.get(key) or {}).get(f) or {}).get("sha256"), []).append(s["leg"])
        letters = {h: chr(65 + i) for i, h in enumerate(groups)}
        row = [letters[((s.get(key) or {}).get(f) or {}).get("sha256")] for s in done]
        eq = len(groups) == 1
        comp[f] = {"equal": eq, "groups": {letters[h]: v for h, v in groups.items()}}
        lines.append(f"| {f} | " + " | ".join(row) + f" | {'yes' if eq else 'NO'} |")
        if eq:
            continue
        ref = done[0]
        for s in done[1:]:
            da, db = (ref.get(key) or {}).get(f) or {}, (s.get(key) or {}).get(f) or {}
            if da.get("sha256") == db.get("sha256"):
                continue
            why = []
            if da.get("kind") == "json":
                for sub in (kept_dir, "kept"):
                    pa, pb = ref["_dir"] / sub / f, s["_dir"] / sub / f
                    if pa.exists() and pb.exists():
                        ja, jb = json.loads(pa.read_text()), json.loads(pb.read_text())
                        acc = jnum(ja, jb)
                        why = [f"{acc['n']} leaves differ ({acc['other']} not numeric), max |d| {acc['abs']:.3g}, "
                               f"max rel {acc['rel']:.3g}"] + jdiff(ja, jb, limit=4)
                        break
            elif da.get("kind") == "npz":
                ma, mb = da.get("members", {}), db.get("members", {})
                diff = [m for m in sorted(set(ma) | set(mb)) if ma.get(m) != mb.get(m)]
                pa, pb = ref["_dir"] / "kept" / f, s["_dir"] / "kept" / f
                why = [f"{len(diff)} of {len(set(ma) | set(mb))} members differ"]
                why += npz_diff(pa, pb, diff[:12]) if pa.exists() and pb.exists() else diff[:12]
            elif da.get("kind") == "npy-set":
                kind = f.rsplit("_", 1)[-1]
                fa = {k: v["sha256"] for k, v in ref["_digests"].get("segment", {}).items()
                      if k.startswith("labels/") and k.endswith("_" + kind)}
                fb = {k: v["sha256"] for k, v in s["_digests"].get("segment", {}).items()
                      if k.startswith("labels/") and k.endswith("_" + kind)}
                diff = sorted(k for k in set(fa) | set(fb) if fa.get(k) != fb.get(k))
                why = [f"{len(diff)} of {len(set(fa) | set(fb))} slab files differ: " + ", ".join(diff[:12])]
            comp[f].setdefault("why", {})[f"{ref['leg']} vs {s['leg']}"] = why
            lines.append(f"|  ↳ {ref['leg']} vs {s['leg']} | " + "; ".join(why)[:1200].replace("|", "/")
                         + " |" + " |" * len(done))
    lines.append("")


def main() -> int:
    root = Path(sys.argv[1])
    legs = []
    for f in sorted(root.rglob("summary.json")):
        if {"kept", "canonical", "canonical-upstream", "logs"} & set(f.relative_to(root).parts):
            continue                                     # the app's own labels/summary.json, kept for the diff
        s = json.loads(f.read_text(encoding="utf-8"))
        if "leg" not in s:
            continue
        s["_dir"] = f.parent
        dj = f.parent / "digests.json"
        s["_digests"] = json.loads(dj.read_text(encoding="utf-8")) if dj.exists() else {}
        legs.append(s)
    lines = ["## Segmentation hang proof: comparison", ""]
    lines += ["| leg | ref | OS | workers | hold s | points | LAZ sha256 | " + " | ".join(f"{x} s" for x in STAGES)
              + " | peak tree WS GB | peak tree private GB | peak sys used GB | min sys avail GB | peak swap GB | "
                "peak commit GB | outcome |",
              "|" + "---|" * 20]
    for s in legs:
        t = s.get("stage_times", {})
        pk = s.get("memory", {}).get("peaks", {})
        st = []
        for x in STAGES:
            v = (t.get(x) or {}).get("app_seconds")
            if v is None and isinstance(s.get("app_stages"), dict):
                v = (s["app_stages"].get(x) or {}).get("seconds")
            st.append(str(v) if v is not None else "-")
        out = str(s.get("outcome"))
        if s.get("hang"):
            out += f" at {s['hang'].get('stage')} {s['hang'].get('pct')}% ({s['hang'].get('message')})"
        elif s.get("error"):
            out += f": {s['error'][:80]}"
        lines.append(f"| {s['leg']} | {s.get('label') or s.get('ref')} | {s.get('platform')} | {s.get('workers') or 'default'} | "
                     f"{s.get('hold_s') or 0:g} | {s.get('points', 0):,} | {str(s.get('laz_sha256'))[:12]} | "
                     + " | ".join(st) + " | "
                     + " | ".join(g((pk.get(k) or {}).get("value")) for k in ("tree_ws", "tree_private", "sys_used",
                                                                               "sys_avail_min", "swap_used", "commit_total"))
                     + f" | {out} |")
    lines.append("")
    by_laz: dict = {}
    for s in legs:
        by_laz.setdefault(s.get("laz_sha256"), []).append(s["leg"])
    same: dict = {}
    for s in legs:
        if (s.get("runs_in_job") or 1) > 1:
            same.setdefault(s.get("job_leg"), []).append(s)
    lines.append("Inputs: " + "; ".join(f"LAZ {str(k)[:16]}: {', '.join(v)}" for k, v in by_laz.items()))
    lines.append("")
    for s in legs:
        extra = [f"CPU {s.get('cpu_model', '?')}"]
        if isinstance(s.get("defender"), dict):
            extra.append(f"Defender real-time {s['defender'].get('RealTimeProtectionEnabled')}")
        if s.get("hold"):
            extra.append(f"hold fired: {s['hold']}")
        if s.get("pool_warnings"):
            extra.append(f"{len(s['pool_warnings'])} pool fallback warnings")
        if s.get("par_trace_count") is not None:
            extra.append(f"{s['par_trace_count']} [par] trace lines")
        if s.get("ctx_probe"):
            c = s["ctx_probe"]
            extra.append("ctx probe: " + (c.get("error", "")[:200] if c.get("error") else
                                          f"measure ctx {c.get('ctx_pickle_bytes', 0) / 1e6:.1f} MB (lut {c.get('lut_bytes', 0) / 1e6:.1f} MB, "
                                          f"store {c.get('store_type')} idx {c.get('rig_idx_len')}), {c.get('windows_10m')} windows"))
        if extra:
            lines.append(f"- {s['leg']}: " + "; ".join(extra))
    lines.append("")

    comp: dict = {"groups": {}, "same_machine": {}}
    for job, runs in same.items():
        done = [s for s in sorted(runs, key=lambda s: s.get("run_index") or 0)
                if s.get("outcome") == "completed" and s.get("digests")]
        lines.append(f"### Same machine: {job} ({len(runs)} runs in turn on one runner, CPU {runs[0].get('cpu_model')}, "
                     f"one scan {str(runs[0].get('laz_sha256'))[:16]}; {len(done)} completed)")
        lines.append("")
        comp["same_machine"][job] = sm = {}
        _outputs(done, lines, sm)
    groups_in: dict = {}
    for s in legs:
        if s.get("outcome") == "completed" and s.get("digests"):
            groups_in.setdefault((s.get("depth_m"), s.get("density"), s.get("rig_frac") or 0), []).append(s)
    for gkey, done in groups_in.items():
        lines.append(f"### Segment outputs, depth {gkey[0]} m, density {gkey[1]}, rig_frac {gkey[2]}: "
                     f"{len(done)} completed legs")
        lines.append("")
        comp["groups"][str(gkey)] = gcomp = {"files": {}}
        _outputs(done, lines, gcomp)
    text = "\n".join(lines) + "\n"
    print(text)
    comp["legs"] = [{k: v for k, v in s.items() if not k.startswith("_")} for s in legs]
    (root / "comparison.json").write_text(json.dumps(comp, indent=1, default=str), encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
