"""Memory probe (not the app's own data path): give a synthetic scan a rig_points.npz as the drift audit writes one for a
scan whose scanner rode a conveyance (pipeline._copy_points: per slab, the indices of the points that are equipment
copies, CSR, ptr int64 and idx int32), marking every k-th point of every slab (k = round(1 / frac)). From then on
scan.store(masked=True) is a MaskedStore carrying that idx, so the start data of every segmentation pool worker grows by
4 bytes per marked point, as on a real mobile scan with equipment copies. Run in the source's environment after the
correction check and before the layout is confirmed: uv run --frozen --no-dev python inflate.py <scan dir> <frac>."""
import json
import sys
import time
from pathlib import Path

import numpy as np

root, frac = Path(sys.argv[1]), float(sys.argv[2])
t0 = time.time()
counts = np.asarray(json.loads((root / "store" / "manifest.json").read_text())["counts"], np.int64)
k = max(1, int(round(1.0 / frac)))
parts = [np.arange(0, int(c), k, dtype=np.int32) for c in counts]
ptr = np.zeros(len(counts) + 1, np.int64)
ptr[1:] = np.cumsum([len(p) for p in parts])
idx = np.concatenate(parts) if parts else np.zeros(0, np.int32)
had = (root / "rig_points.npz").exists()
np.savez_compressed(root / "rig_points.npz", ptr=ptr, idx=idx)
print("INFLATE " + json.dumps({"every_k": k, "idx_len": int(len(idx)), "idx_bytes": int(idx.nbytes),
                               "points": int(counts.sum()), "had_rig_points": had, "seconds": round(time.time() - t0, 1)}),
      flush=True)
