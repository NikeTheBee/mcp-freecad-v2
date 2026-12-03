"""Duration estimator (server/atelier/estimate.py): pure Python, no FreeCAD, no GPU.

- the Boltzmann size model reproduces the adapter's grid (Stilet half model at 2.5 mm: 56,843,304 cells);
- a history of measured runs gives an estimate inside its own interval, the setup time and the throughput
  recovered from a + b x size;
- the step model's bias is learned (steps_ratio) and corrects the next estimate;
- runs that stopped early (no step count) and failed runs are ignored;
- no history: "unknown", never a made-up number;
- runner.run(..., estimate_only) answers without launching or validating anything.
Sentinel: ESTIMATE_OK"""
import json
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "server"))
from atelier import estimate as E  # noqa: E402

P = {"box_mm": [-260, 1300, 0, 800, -300, 400], "mesh_size": 2.5, "symmetry": ["ymin"], "velocity_m_s": 35.0,
     "lattice_velocity": 0.05, "flow_through_on_stream": True, "flow_throughs": 6, "max_steps": 400000,
     "discs": [{"role": "outlet", "radius_mm": 35.3}, {"role": "inlet", "radius_mm": 30, "mass_flow_kg_s": 0.099}],
     "outlet_mass_flow_kg_s": 0.099}

cells, steps, cap = E._parts("cfd_lbm_parts", P)
assert cells == 56_843_304, cells
assert 100_000 < steps < 160_000, steps                 # the solver did 141,893 (hub: smaller sink, faster lattice)
assert E.size("cfd_lbm_parts", dict(P, max_steps=90000)) == cells * 90000
assert E.size("cfd_lbm_parts", {"mesh_size": 0}) is None and E.size("structure", P) is None

home = Path(tempfile.mkdtemp())
e0 = E.estimate(home, "cfd_lbm_parts", P, "gpu")
assert e0["seconds"] is None and "no cfd_lbm_parts run" in e0["basis"], e0
assert "unknown" in E.fmt(e0)

# measured history: 60 s setup + 12.5 G cell updates per second, three sizes, the step model 13.7 % short
RATE, SETUP, TRUE_RATIO = 12.5e9, 60.0, 1.137
for ms, v in ((400000, 35.0), (400000, 30.0), (90000, 35.0)):
    p = dict(P, max_steps=ms, velocity_m_s=v)
    c, s, k = E._parts("cfd_lbm_parts", p)
    done = min(k, int(s * TRUE_RATIO))
    res = {"verdict": "UNKNOWN", "values": {"cells": c, "steps": done, "elapsed_s": c * done / RATE}}
    E.record(home, "cfd_lbm_parts", "gpu", p, SETUP + c * done / RATE, res)
# noise that must be ignored: a run that diverged early (no steps), a failed launch, another device
E.record(home, "cfd_lbm_parts", "gpu", P, 50.0, {"verdict": "UNKNOWN", "values": {"CD": 1.0}})
E.record(home, "cfd_lbm_parts", "gpu", P, 3.0, {"verdict": "UNKNOWN", "summary": "no result"})
E.record(home, "cfd_lbm_parts", "cpu", P, 99999.0, {"verdict": "OK", "values": {"cells": cells, "steps": 10}})
rows = [json.loads(x) for x in (home / E.FILE).read_text(encoding="utf-8").splitlines()]
assert len(rows) == 6 and rows[3]["size"] is None and rows[4]["failed"], rows
assert abs(rows[0]["steps_ratio"] - TRUE_RATIO) < 0.002, rows[0]

want = SETUP + cells * min(cap, int(steps * TRUE_RATIO)) / RATE
e = E.estimate(home, "cfd_lbm_parts", P, "gpu")
assert e["runs"] == 3 and abs(e["seconds"] - want) / want < 0.01, (e, want)
assert e["low"] < want < e["high"] and e["high"] / e["seconds"] - 1 >= E.MIN_BAND - 1e-9, e
assert "60 s setup" in e["basis"] and "1.25e+10 per s" in e["basis"], e["basis"]
txt = E.fmt(e)
assert txt.startswith("about ") and "ends ~" in txt, txt
print("estimate from history:", txt)

# no size model: the median of the same mesh and domain
for t in (100, 110, 120):
    E.record(home, "fem_x", "cpu", {"mesh_size": 2}, t, {"verdict": "OK", "values": {"sf": 2}})
E.record(home, "fem_x", "cpu", {"mesh_size": 1}, 900, {"verdict": "OK", "values": {"sf": 2}})
e = E.estimate(home, "fem_x", {"mesh_size": 2}, "cpu")
assert e["seconds"] == 110 and "same mesh" in e["basis"], e

# the runner answers estimate_only without launching or validating anything
os.environ["MCPFC_HOME"] = str(home)
from atelier import runner  # noqa: E402
proj = Path(tempfile.mkdtemp())
r = runner.run("cfd_lbm_parts", dict(P, estimate_only=True, device="gpu"), proj, study="est")
assert r["verdict"] == "UNKNOWN" and "estimate" in r and "cfd_lbm_parts on" in r["summary"], r
assert not (proj / "studies" / "est").exists(), "estimate_only must not create a work folder"
print("runner estimate_only:", r["summary"][:160])
print("ESTIMATE_OK")
