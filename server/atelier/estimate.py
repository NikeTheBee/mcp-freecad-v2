"""How long will a simulation take? Learned from what every run measured on this machine.

Every finished run appends one line to <MCPFC_HOME>/timings.jsonl: kind, device, the wall time, the solver's own
numbers when it gives them (cells, steps, elapsed_s), and the SIZE this module predicted from the inputs before the
run. A duration is then estimated per (kind, device):
- with a size model (`_SIZE`, pure arithmetic on the params: no solver import, no GPU): wall = a + b x size, fitted on
  the history (a = setup, b = seconds per unit). A biased size model (a step count 12 % short, say) is absorbed by b;
- without one: the runs of the same kind with the same mesh and domain, else every run of that kind;
- interval: the largest relative miss of the fit on its own history, never below +-15 %;
- no history: "unknown", with the size when there is a model (never a made-up number).
Pure Python (the server's venv has no numpy)."""
from __future__ import annotations

import json
import math
import statistics
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

MIN_BAND = 0.15          # the narrowest interval ever announced
FILE = "timings.jsonl"


# ------------------------------------------------------------------ size models (inputs -> work units)
def _lbm_parts(p: Dict[str, Any]):
    """cfd_lbm_parts: (cells, steps before the cap, cap), the adapter's arithmetic (shape, reference speed,
    flow-throughs). The discs are taken as full circles: the solid hub of a fan face makes the real sink smaller and
    the lattice slower; the history learns that ratio (`steps_ratio`)."""
    dx = float(p.get("mesh_size") or 0)
    box = p.get("box_mm")
    if dx <= 0 or not box or len(box) != 6:
        return None
    n = [max(1, round((box[2 * i + 1] - box[2 * i]) / dx)) + 2 for i in range(3)]
    cells = n[0] * n[1] * n[2]
    cap = int(p.get("max_steps", 400_000))
    if p.get("steps"):
        return cells, int(p["steps"]), cap
    V = abs(float(p.get("velocity_m_s") or 0))
    u_lat = float(p.get("lattice_velocity", 0.05))
    half = bool(p.get("symmetry"))
    u_ref = max(V, 1e-9)
    for d in p.get("discs") or []:                # the fan sink and the jet set the fastest speed of the lattice
        a = math.pi * (float(d.get("radius_mm", 0)) * 1e-3) ** 2 * (0.5 if half else 1.0)
        m = d.get("mass_flow_kg_s") or (p.get("outlet_mass_flow_kg_s") if d.get("role") == "outlet" else None)
        if a > 0 and m:
            u_ref = max(u_ref, float(m) / (1.204 * a))
    u_ref = float(p.get("reference_velocity_m_s", u_ref))
    L = max(n) * float(p.get("flow_throughs", 2.5))
    u_ft = V * u_lat / u_ref if (p.get("flow_through_on_stream") and V > 0) else u_lat
    return cells, int(L / u_ft), cap


_SIZE: Dict[str, Callable[[Dict[str, Any]], Any]] = {"cfd_lbm_parts": _lbm_parts}
_SIZE_UNIT = {"cfd_lbm_parts": "cell updates"}


def _parts(kind: str, params: Dict[str, Any]):
    f = _SIZE.get(kind)
    try:
        return f(params) if f else None
    except (TypeError, ValueError, KeyError, ZeroDivisionError):
        return None


def size(kind: str, params: Dict[str, Any], steps_ratio: float = 1.0) -> Optional[float]:
    """Predicted work (cells x steps); steps_ratio corrects the uncapped step count (learned)."""
    t = _parts(kind, params)
    if not t:
        return None
    cells, steps, cap = t
    return float(cells) * min(cap, int(steps * steps_ratio))


# ------------------------------------------------------------------ history
def _signature(params: Dict[str, Any]) -> str:
    """What fixes the cost when there is no size model: the mesh and the domain, nothing else."""
    keep = {k: params.get(k) for k in ("mesh_size", "box_mm", "domain", "steps", "max_steps", "flow_throughs", "n_elements")
            if params.get(k) is not None}
    return json.dumps(keep, sort_keys=True, default=str)


def record(home: Optional[Path], kind: str, device: str, params: Dict[str, Any], wall_s: float,
           res: Dict[str, Any], predicted: Optional[Dict[str, Any]] = None) -> None:
    """Append one measured run. Never raises: an estimate must not break a simulation."""
    if home is None:
        return
    try:
        row = {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, "device": device, "wall_s": round(wall_s, 2),
               "sig": _signature(params), "verdict": res.get("verdict"),
               "failed": not res.get("values")}          # UNKNOWN only means "no criteria"; no values = no real run
        row.update(_measured(kind, params, res.get("values") or res))
        if predicted and predicted.get("seconds"):
            row["predicted_s"] = predicted["seconds"]
        with open(Path(home) / FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _measured(kind: str, params: Dict[str, Any], v: Dict[str, Any]) -> Dict[str, Any]:
    """The solver's own numbers, the work it really did, and how far the step model was off."""
    row = {k: v[k] for k in ("cells", "steps", "elapsed_s", "mlups") if isinstance(v.get(k), (int, float))}
    t = _parts(kind, params)
    row["size"] = size(kind, params)
    if t and not (row.get("cells") and row.get("steps")):
        row["size"] = None                       # stopped early (diverged): its time says nothing about the full run
    elif t:
        row["size"] = float(row["cells"]) * row["steps"]                 # the real work, for the fit
        if row["steps"] < t[2] and t[1] > 0:                             # not capped: the step model can learn
            row["steps_ratio"] = round(row["steps"] / t[1], 4)
    return row


def history(home: Optional[Path], kind: str, device: str) -> List[Dict[str, Any]]:
    if home is None or not (Path(home) / FILE).is_file():
        return []
    out = []
    for line in (Path(home) / FILE).read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == kind and r.get("device") == device and r.get("wall_s", 0) > 0 and not r.get("failed"):
            out.append(r)
    return out


# ------------------------------------------------------------------ estimate
def _fit(xs: List[float], ys: List[float]):
    """wall = a + b x size; a single size (or no spread) -> proportional, a >= 0."""
    if len(xs) >= 2 and max(xs) > 1.05 * min(xs):
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
        a = my - b * mx
        if b > 0 and a >= 0:
            return a, b
    return 0.0, statistics.median(y / x for x, y in zip(xs, ys))


def estimate(home: Optional[Path], kind: str, params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """{"seconds", "low", "high", "basis", "runs"} or {"seconds": None, "basis": why}."""
    hist = history(home, kind, device)
    sig = _signature(params)
    ratios = [r["steps_ratio"] for r in hist if r.get("steps_ratio") and r.get("sig") == sig] or              [r["steps_ratio"] for r in hist if r.get("steps_ratio")]
    sz = size(kind, params, statistics.median(ratios) if ratios else 1.0)
    unit = _SIZE_UNIT.get(kind, "")
    if sz is not None:
        pts = [(r["size"], r["wall_s"]) for r in hist if r.get("size")]
        if pts:
            a, b = _fit([p[0] for p in pts], [p[1] for p in pts])
            miss = max(abs(a + b * x - y) / y for x, y in pts)
            sec = a + b * sz
            band = max(MIN_BAND, miss)
            return {"seconds": round(sec), "low": round(sec * (1 - band)), "high": round(sec * (1 + band)),
                    "basis": f"{len(pts)} run{'s' if len(pts) > 1 else ''} of {kind} on {device}: {a:.0f} s setup + {sz:.3g} {unit} "
                             f"at {1 / b:.3g} per s", "runs": len(pts), "size": sz}
        return {"seconds": None, "size": sz, "runs": 0,
                "basis": f"no {kind} run on {device} measured yet ({sz:.3g} {unit} to do)"}
    same = [r["wall_s"] for r in hist if r.get("sig") == sig] or [r["wall_s"] for r in hist]
    if not same:
        return {"seconds": None, "runs": 0, "basis": f"no {kind} run on {device} measured yet"}
    med = statistics.median(same)
    lo, hi = min(same), max(same)
    return {"seconds": round(med), "low": round(min(lo, med * (1 - MIN_BAND))), "high": round(max(hi, med * (1 + MIN_BAND))),
            "basis": f"median of {len(same)} {kind} runs on {device}"
                     + (" with the same mesh and domain" if any(r.get("sig") == sig for r in hist) else " (other meshes)"),
            "runs": len(same)}


def fmt(e: Dict[str, Any]) -> str:
    """'about 12 min (10-14 min), ends ~21:40; 8 runs of ...' or the reason it is unknown."""
    if not e or e.get("seconds") is None:
        return "duration unknown: " + (e or {}).get("basis", "no estimate")

    def hm(s):
        s = int(s)
        return f"{s // 3600} h {s % 3600 // 60:02d}" if s >= 3600 else f"{max(1, round(s / 60))} min" if s >= 90 else f"{s} s"
    end = time.strftime("%H:%M", time.localtime(time.time() + e["seconds"]))
    return f"about {hm(e['seconds'])} ({hm(e['low'])} to {hm(e['high'])}), ends ~{end}; {e['basis']}"


def backfill(home: Path, studies: Path, kinds=("cfd_lbm_parts",)) -> int:
    """Seed the history from finished runs already on disk (input.json + output.json in each work folder). The wall
    time is unknown there: the solver's elapsed_s is used (setup missing), and marked so."""
    n = 0
    seen = {json.loads(l).get("work") for l in (home / FILE).read_text(encoding="utf-8").splitlines()
            if l.strip()} if (home / FILE).is_file() else set()
    for out in sorted(list(studies.glob("*/*/output.json")) + list(studies.glob("*/*/last_failure.json"))):
        work = out.parent
        if str(work) in seen or work.name.split("-")[0] not in kinds:
            continue
        try:
            res = json.loads(out.read_text(encoding="utf-8"))
            inp = json.loads((work / "input.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        v = res.get("values") or {}
        wall = res.get("wall_s") or v.get("elapsed_s")
        if not wall:
            continue
        row = {"when": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(out.stat().st_mtime)), "kind": inp.get("kind"),
               "device": res.get("device", inp.get("device")), "wall_s": float(wall),
               "sig": _signature(inp), "verdict": res.get("verdict"), "work": str(work), "failed": not v,
               "backfilled": "solver time only" if not res.get("wall_s") else "wall"}
        row.update(_measured(inp.get("kind"), inp, v))
        with open(home / FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        n += 1
    return n
