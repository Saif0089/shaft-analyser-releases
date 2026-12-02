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
    if len(done) >= 2:
        files = sorted(set().union(*[set(s["digests"]) for s in done]))
        lines += ["| file | " + " | ".join(s["leg"] for s in done) + " | equal |",
                  "|" + "---|" * (len(done) + 2)]
        for f in files:
            groups: dict = {}
            for s in done:
                groups.setdefault((s["digests"].get(f) or {}).get("sha256"), []).append(s["leg"])
            letters = {h: chr(65 + i) for i, h in enumerate(groups)}
            row = [letters[(s["digests"].get(f) or {}).get("sha256")] if (s["digests"].get(f) or {}).get("sha256") else "missing"
                   for s in done]
            eq = len(groups) == 1
            comp["files"][f] = {"equal": eq, "groups": {letters[h]: v for h, v in groups.items()}}
            lines.append(f"| {f} | " + " | ".join(row) + f" | {'yes' if eq else 'NO'} |")
            if not eq:
                ref = done[0]
                for s in done[1:]:
                    da, db = ref["digests"].get(f) or {}, s["digests"].get(f) or {}
                    if da.get("sha256") == db.get("sha256"):
                        continue
                    why = []
                    if da.get("kind") == "json":
                        pa, pb = ref["_dir"] / "canonical" / f, s["_dir"] / "canonical" / f
                        if pa.exists() and pb.exists():
                            why = jdiff(json.loads(pa.read_text()), json.loads(pb.read_text()))
                    elif da.get("kind") == "npz":
                        ma, mb = da.get("members", {}), db.get("members", {})
                        why = [m for m in sorted(set(ma) | set(mb)) if ma.get(m) != mb.get(m)][:20]
                        why = [f"{len([m for m in set(ma) | set(mb) if ma.get(m) != mb.get(m)])} members differ: "
                               + ", ".join(why)]
                    elif da.get("kind") == "npy-set":
                        kind = f.rsplit("_", 1)[-1]
                        fa = {k: v["sha256"] for k, v in ref["_digests"].get("segment", {}).items()
                              if k.startswith("labels/") and k.endswith("_" + kind)}
                        fb = {k: v["sha256"] for k, v in s["_digests"].get("segment", {}).items()
                              if k.startswith("labels/") and k.endswith("_" + kind)}
                        diff = sorted(k for k in set(fa) | set(fb) if fa.get(k) != fb.get(k))
                        why = [f"{len(diff)} of {len(set(fa) | set(fb))} slab files differ: " + ", ".join(diff[:12])]
                    comp["files"][f].setdefault("why", {})[f"{ref['leg']} vs {s['leg']}"] = why
                    lines.append(f"|  ↳ {ref['leg']} vs {s['leg']} | " + "; ".join(why)[:900].replace("|", "/")
                                 + " |" + " |" * len(done))
        lines.append("")
        stripped = {}
        for s in done:
            for f, d in s["digests"].items():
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


def main() -> int:
    root = Path(sys.argv[1])
    legs = []
    for f in sorted(root.glob("*/summary.json")):
        s = json.loads(f.read_text(encoding="utf-8"))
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
        out = s.get("outcome")
        if s.get("hang"):
            out += f" at {s['hang'].get('stage')} {s['hang'].get('pct')}% ({s['hang'].get('message')})"
        elif s.get("error"):
            out += f": {s['error'][:80]}"
        lines.append(f"| {s['leg']} | {s['ref']} | {s.get('platform')} | {s.get('workers') or 'default'} | "
                     f"{s.get('hold_s') or 0:g} | {s.get('points', 0):,} | {str(s.get('laz_sha256'))[:12]} | "
                     + " | ".join(st) + " | "
                     + " | ".join(g((pk.get(k) or {}).get("value")) for k in ("tree_ws", "tree_private", "sys_used",
                                                                               "sys_avail_min", "swap_used", "commit_total"))
                     + f" | {out} |")
    lines.append("")
    by_laz: dict = {}
    for s in legs:
        by_laz.setdefault(s.get("laz_sha256"), []).append(s["leg"])
    lines.append("Inputs: " + "; ".join(f"LAZ {str(k)[:16]}: {', '.join(v)}" for k, v in by_laz.items()))
    lines.append("")
    for s in legs:
        extra = []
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

    comp: dict = {"groups": {}}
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
