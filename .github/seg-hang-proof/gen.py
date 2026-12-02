"""Generate a synthetic shaft with the checked-out source's own generator (shaft.testing.synth), in that source's own
environment: uv run --frozen --no-dev python gen.py <out.laz> <depth_m> <density>. Prints one JSON line."""
import json
import sys
import time

from shaft.testing.synth import SynthParams, generate

path, depth, density = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
t0 = time.time()
truth = generate(path, SynthParams(depth_m=depth, density=density))
print("GEN " + json.dumps({"points": int(truth["points"]), "seconds": round(time.time() - t0, 1),
                           "depth_m": depth, "density": density}), flush=True)
