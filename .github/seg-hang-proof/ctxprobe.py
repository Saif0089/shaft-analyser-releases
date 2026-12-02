"""How big is the start data a pool of segmentation's first pass (segment/profiles.measure) sends each worker? Rebuilds
that pass's ctx from a scan's own files exactly as pipeline.run_segmentation and profiles.measure build it (no point is
read) and measures its pickle. Run in the source's environment: uv run --frozen --no-dev python ctxprobe.py <scan dir>.
Prints one JSON line."""
import json
import math
import pickle
import sys
import traceback
from pathlib import Path

out: dict = {}
try:
    import numpy as np
    from multiprocessing.reduction import ForkingPickler

    from shaft import parallel
    from shaft import pipeline as pl
    from shaft.segment import profiles as P

    root = Path(sys.argv[1])
    scan = pl.Scan(root)
    store, frame = scan.store(masked=True), scan.frame()
    layout = scan.read("layout.json")
    mp = np.load(root / "maps.npz")
    g = pl.Grid(float(mp["px"]), float(mp["half"]))
    Pv = mp["Pv"].astype(np.float32)
    members = pl.members_from_layout(layout)
    faces = pl.guide_faces(layout, members, Pv, g)
    ids = list(faces)
    lut = P._face_lut([faces[i] for i in ids], g)
    ctx = (store, frame, lut, len(ids), g, True)
    ctx_b = bytes(ForkingPickler.dumps(ctx))
    initargs_b = bytes(ForkingPickler.dumps((P._window_points, ctx)))
    d_max = float(frame.depths[-1])
    out.update({
        "faces": len(ids), "grid_n": int(g.n), "lut_bytes": int(lut.nbytes), "lut_dtype": str(lut.dtype),
        "store_type": type(store).__name__,
        "store_pickle_bytes": len(pickle.dumps(store, protocol=pickle.HIGHEST_PROTOCOL)),
        "frame_pickle_bytes": len(pickle.dumps(frame, protocol=pickle.HIGHEST_PROTOCOL)),
        "ctx_pickle_bytes": len(ctx_b), "initargs_pickle_bytes": len(initargs_b),
        "depth_m": d_max, "windows_10m": int(math.ceil(d_max / 10.0)), "workers_default": parallel.workers(),
    })
    if hasattr(store, "idx"):
        out.update({"rig_idx_len": int(len(store.idx)), "rig_idx_dtype": str(store.idx.dtype),
                    "rig_idx_bytes": int(store.idx.nbytes), "rig_ptr_len": int(len(store.ptr))})
    else:
        out["rig_points_npz"] = (root / "rig_points.npz").exists()
except Exception:                                   # noqa: BLE001 - a probe says what went wrong
    out["error"] = traceback.format_exc()[-2000:]
print("CTX " + json.dumps(out), flush=True)
