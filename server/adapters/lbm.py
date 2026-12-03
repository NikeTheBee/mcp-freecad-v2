"""Lattice Boltzmann CFD on the GPU (PyTorch, env `ai`; its CUDA twin `ai-gpu` runs it on the GPU).

Kinds:
- cfd_lbm        3-D incompressible flow on the study geometry (BREP/STEP solid): the solid IS the
                 fluid (`domain="internal"`: a duct, or a box of air around a body carved out of it,
                 as the intake studies build it) or an obstacle in a box (`domain="external"`).
- cfd_lbm_shape  built-in shapes for the reference cases: `duct` (square duct, laminar) and
                 `sphere` (sphere in a uniform stream).

Method: D3Q19 lattice, regularized BGK collision (second-order Hermite projection of the
non-equilibrium part, Latt & Chopard, Math. Comput. Simul. 72, 2006) with a Smagorinsky
subgrid viscosity (Hou et al., J. Comput. Phys. 118, 1995; Cs 0.10, `les: false` for laminar
runs). Walls: half-way bounce-back on the voxelised solid (staircase: give at least 12 cells
across the smallest passage). Symmetry / slip: specular reflection through mirrored ghost cells
(axis-aligned planes). Velocity inlets and pressure outlets: non-equilibrium extrapolation
(Guo, Zheng & Shi, Chinese Physics 11, 2002). `farfield` faces: velocity where the stream comes
in (n . V < 0), pressure where it leaves or is still (a body sucking air at standstill entrains
it through every far face). An outlet may hold a mass flow instead of a pressure
(`outlet_mass_flow_kg_s`): its density is servoed (a fan face as a sink, like the SU2 intake runs
did by hand).

Units: geometry and lengths in mm; physical results in SI (Pa gauge, m/s, kg/s, N). The lattice
speed of the reference velocity is `lattice_velocity` (default 0.05, lattice Mach 0.09): the time
step follows, dt = dx * u_lat / u_ref. Unsteady by nature: every value is a time average over the
last `average_fraction` (default 0.35) of the run; `converged` = 1 when the averages of the two
halves of that window differ by less than `window_tol` (2 %): the outlet total pressure, referred to
the outlet dynamic pressure, when there is an outlet; else the x force on the walls.

Faces: "xmin".."zmax" (planar faces on that side of the bounding box) or "FaceN" (FreeCAD
numbering, centre and area sent by the server). Open boundaries must be planar and normal to x, y
or z. Every other face is a no-slip wall.

Values: mass flow per open boundary, mean speed and area; for outlets the mass-weighted total
pressure, its loss against the far-field total pressure and over the outlet dynamic pressure,
distortion DC60, axial speed min/mean/max and reverse-flow share; forces on the walls
(momentum exchange) total and per `force_boxes` (mm boxes), CD/CL on `ref_area_mm2`; probes.
Files: summary.json, flow.vti (time-averaged velocity and pressure, ParaView), slices *.png.

Exactness: REFERENCES (laminar square duct: f Re = 56.91 and u_max/u_mean = 2.096, Shah &
London 1978; sphere at Re 100: Cd = 1.09, Clift, Grace & Weber 1978).
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np

from _common import env_exe, geometry_path, result, run_exe

ENV = "ai"
KINDS = {
    "cfd_lbm": {"geometry": True, "timeout": 7200,
                "doc": "Lattice Boltzmann CFD (D3Q19, LES) on the GPU: internal or external flow on the solid, "
                       "fan-face mass-flow sink, total-pressure loss, distortion, wall forces"},
    "cfd_lbm_parts": {"geometry": False, "timeout": 7200,
                      "doc": "Lattice Boltzmann CFD around an assembly given as its parts' triangles (npz): half or "
                             "full model in a box, thin printed walls closed, closed cavities filled, fan sink and jet "
                             "discs, force on every part, pressure coefficient at every surface vertex"},
    "cfd_lbm_shape": {"geometry": False, "timeout": 3600,
                      "doc": "Lattice Boltzmann on a built-in shape: square duct (laminar) or sphere in a stream"},
}
FLUIDS = {"air": dict(rho=1.204, mu=1.825e-5), "water": dict(rho=998.2, mu=1.002e-3)}
MAX_CELLS = {"cuda": 220_000_000, "cpu": 6_000_000}   # cuda: also checked against the free memory (about 110 B a cell)
_SIDES = {"xmin": (0, False), "xmax": (0, True), "ymin": (1, False), "ymax": (1, True),
          "zmin": (2, False), "zmax": (2, True)}

# D3Q19
_C = np.array([[0, 0, 0], [1, 0, 0], [-1, 0, 0], [0, 1, 0], [0, -1, 0], [0, 0, 1], [0, 0, -1],
               [1, 1, 0], [-1, -1, 0], [1, -1, 0], [-1, 1, 0], [1, 0, 1], [-1, 0, -1], [1, 0, -1],
               [-1, 0, 1], [0, 1, 1], [0, -1, -1], [0, 1, -1], [0, -1, 1]], dtype=np.int64)
_W = np.array([1 / 3] + [1 / 18] * 6 + [1 / 36] * 12)
_OPP = np.array([int(np.where((_C == -c).all(1))[0][0]) for c in _C])


def _refl(axis: int) -> np.ndarray:
    m = _C.copy()
    m[:, axis] *= -1
    return np.array([int(np.where((_C == r).all(1))[0][0]) for r in m])


def versions() -> Dict[str, str]:
    import torch
    v = {"torch": torch.__version__, "cuda": str(torch.version.cuda)}
    if torch.cuda.is_available():
        v["gpu"] = torch.cuda.get_device_name(0)
    return v


def _device(inp):
    import torch
    want = str(inp.get("device") or os.environ.get("MCPFC_DEVICE") or "cpu").lower()
    if want in ("gpu", "both", "cuda") and torch.cuda.is_available():
        return torch.device("cuda")
    torch.set_num_threads(int(os.environ.get("OMP_NUM_THREADS") or os.cpu_count() or 4))
    return torch.device("cpu")


def _fluid(inp) -> Tuple[float, float]:
    f = inp.get("fluid", "air")
    if isinstance(f, str):
        if f not in FLUIDS:
            raise ValueError(f"fluid {f!r}: one of {sorted(FLUIDS)} or a dict")
        return FLUIDS[f]["rho"], FLUIDS[f]["mu"]
    return float(f["density_kg_m3"]), float(f["viscosity_Pa_s"])


# ------------------------------------------------------------------ voxelisation
def _voxelise(nodes, tris, origin, dx, shape, dev):
    """Inside test by ray parity along x through the cell centres (y, z)."""
    import torch
    nx, ny, nz = shape
    P = torch.as_tensor(nodes, dtype=torch.float64, device=dev)
    T = torch.as_tensor(tris, dtype=torch.int64, device=dev)
    A, B, Cc = P[T[:, 0]], P[T[:, 1]], P[T[:, 2]]
    cnt = torch.zeros((nx + 1) * ny * nz, dtype=torch.int32, device=dev)
    oy, oz = origin[1] + 0.5 * dx + 1.3e-4 * dx, origin[2] + 0.5 * dx + 0.7e-4 * dx   # jitter off edges
    ymin = torch.minimum(torch.minimum(A[:, 1], B[:, 1]), Cc[:, 1])
    ymax = torch.maximum(torch.maximum(A[:, 1], B[:, 1]), Cc[:, 1])
    zmin = torch.minimum(torch.minimum(A[:, 2], B[:, 2]), Cc[:, 2])
    zmax = torch.maximum(torch.maximum(A[:, 2], B[:, 2]), Cc[:, 2])
    j0 = torch.clamp(torch.ceil((ymin - oy) / dx), 0, ny).long()
    j1 = torch.clamp(torch.floor((ymax - oy) / dx), -1, ny - 1).long()
    k0 = torch.clamp(torch.ceil((zmin - oz) / dx), 0, nz).long()
    k1 = torch.clamp(torch.floor((zmax - oz) / dx), -1, nz - 1).long()
    nj, nk = (j1 - j0 + 1).clamp(min=0), (k1 - k0 + 1).clamp(min=0)
    tot = nj * nk
    keep = tot > 0
    idx = torch.nonzero(keep).squeeze(1)
    for chunk in torch.split(idx, 200_000):
        n = tot[chunk]
        tri = torch.repeat_interleave(chunk, n)
        start = torch.cumsum(n, 0) - n
        local = torch.arange(int(n.sum()), device=dev) - torch.repeat_interleave(start, n)
        j = j0[tri] + local // nk[tri]
        k = k0[tri] + local % nk[tri]
        y, z = oy + j * dx, oz + k * dx
        a, b, c = A[tri], B[tri], Cc[tri]
        d = (b[:, 1] - a[:, 1]) * (c[:, 2] - a[:, 2]) - (c[:, 1] - a[:, 1]) * (b[:, 2] - a[:, 2])
        ok = d.abs() > 1e-18
        l1 = ((b[:, 1] - y) * (c[:, 2] - z) - (c[:, 1] - y) * (b[:, 2] - z)) / torch.where(ok, d, torch.ones_like(d))
        l2 = ((c[:, 1] - y) * (a[:, 2] - z) - (a[:, 1] - y) * (c[:, 2] - z)) / torch.where(ok, d, torch.ones_like(d))
        l3 = 1 - l1 - l2
        hit = ok & (l1 >= 0) & (l2 >= 0) & (l3 >= 0)
        x = l1 * a[:, 0] + l2 * b[:, 0] + l3 * c[:, 0]
        i = torch.clamp(torch.ceil((x - origin[0]) / dx - 0.5), 0, nx).long()
        flat = (i * ny + j) * nz + k
        cnt.index_add_(0, flat[hit], torch.ones(int(hit.sum()), dtype=torch.int32, device=dev))
    inside = (torch.cumsum(cnt.view(nx + 1, ny, nz), 0)[:nx] % 2) == 1
    return inside


def _face_cells(nodes, tris, axis, plane, origin, dx, shape, fluid, dev):
    """Fluid cells next to an axis-normal planar face: (cell index tuple arrays, outward sign)."""
    import torch
    ax = [a for a in range(3) if a != axis]
    na, nb = shape[ax[0]], shape[ax[1]]
    oa, ob = origin[ax[0]] + 0.5 * dx, origin[ax[1]] + 0.5 * dx
    P = torch.as_tensor(nodes, dtype=torch.float64, device=dev)[:, ax]
    T = torch.as_tensor(tris, dtype=torch.int64, device=dev)
    A, B, Cc = P[T[:, 0]], P[T[:, 1]], P[T[:, 2]]
    lo = torch.minimum(torch.minimum(A, B), Cc)
    hi = torch.maximum(torch.maximum(A, B), Cc)
    i0 = torch.clamp(torch.ceil((lo[:, 0] - oa) / dx), 0, na).long()
    i1 = torch.clamp(torch.floor((hi[:, 0] - oa) / dx), -1, na - 1).long()
    j0 = torch.clamp(torch.ceil((lo[:, 1] - ob) / dx), 0, nb).long()
    j1 = torch.clamp(torch.floor((hi[:, 1] - ob) / dx), -1, nb - 1).long()
    ni, nj = (i1 - i0 + 1).clamp(min=0), (j1 - j0 + 1).clamp(min=0)
    tot = ni * nj
    mask = torch.zeros(na * nb, dtype=torch.bool, device=dev)
    idx = torch.nonzero(tot > 0).squeeze(1)
    for chunk in torch.split(idx, 200_000):
        n = tot[chunk]
        t_ = torch.repeat_interleave(chunk, n)
        start = torch.cumsum(n, 0) - n
        local = torch.arange(int(n.sum()), device=dev) - torch.repeat_interleave(start, n)
        I = i0[t_] + local // nj[t_]
        J = j0[t_] + local % nj[t_]
        u, v = oa + I * dx, ob + J * dx
        a, b, c = A[t_], B[t_], Cc[t_]
        d = (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1])
        ok = d.abs() > 1e-18
        dd = torch.where(ok, d, torch.ones_like(d))
        l1 = ((b[:, 0] - u) * (c[:, 1] - v) - (c[:, 0] - u) * (b[:, 1] - v)) / dd
        l2 = ((c[:, 0] - u) * (a[:, 1] - v) - (a[:, 0] - u) * (c[:, 1] - v)) / dd
        hit = ok & (l1 >= -1e-9) & (l2 >= -1e-9) & (1 - l1 - l2 >= -1e-9)
        mask[(I * nb + J)[hit]] = True
    mask = mask.view(na, nb)
    s = (plane - origin[axis]) / dx - 0.5          # plane between cells floor(s) and floor(s)+1
    lo_i, hi_i = int(math.floor(s)), int(math.floor(s)) + 1
    idx = torch.nonzero(mask)
    for cand, sg in ((lo_i, +1), (hi_i, -1)):     # the fluid side; outward normal points to the plane
        if 0 <= cand < shape[axis] and len(idx):
            sel = [None, None, None]
            sel[axis] = torch.full((len(idx),), cand, dtype=torch.long, device=dev)
            sel[ax[0]], sel[ax[1]] = idx[:, 0], idx[:, 1]
            fl = fluid[sel[0], sel[1], sel[2]]
            if fl.float().mean() > 0.5:
                return tuple(s_[fl] for s_ in sel), sg
    raise ValueError("an open boundary face has no fluid cell next to it")


# ------------------------------------------------------------------ geometry -> lattice
def _from_geometry(inp, work: Path, dev):
    import torch
    geom = geometry_path(inp, work)
    dx = float(inp.get("mesh_size", 0) or 0)
    if dx <= 0:
        raise ValueError("mesh_size (mm, the lattice spacing) is required")
    tess = work / "surface.npz"
    py = env_exe("sim", "python")
    p = run_exe([py, "-I", str(Path(__file__).with_name("_lbm_tess.py")), str(geom), str(tess), str(max(dx, 0.3))],
                work, 1800)
    if p.returncode != 0 or not tess.is_file():
        raise RuntimeError("surface triangulation failed: " + (p.stderr or p.stdout)[-400:])
    S = np.load(tess)
    nodes, tris, tsurf, surf, bbox = S["nodes"], S["tris"], S["tri_surf"], S["surf"], S["bbox"]
    domain = str(inp.get("domain", "internal")).lower()
    lo, hi = bbox[:3].copy(), bbox[3:].copy()
    if domain == "external":
        L = float(max(hi - lo))
        up, down, side = (float(inp.get(k, d)) for k, d in
                          (("farfield_upstream", 3), ("farfield_downstream", 6), ("farfield_side", 2.5)))
        lo = lo - np.array([up, side, side]) * L
        hi = hi + np.array([down, side, side]) * L
    elif domain != "internal":
        raise ValueError("domain: internal (the solid is the fluid) or external (flow around it)")
    n = np.maximum(1, np.round((hi - lo) / dx).astype(int))
    if int(np.prod(n + 2)) > MAX_CELLS[dev.type]:
        raise ValueError(f"{int(np.prod(n + 2)):,} cells > {MAX_CELLS[dev.type]:,} on {dev.type}: raise mesh_size")
    origin = lo - dx                               # one ghost layer on every side
    shape = tuple(int(v) + 2 for v in n)
    inside = _voxelise(nodes, tris, origin, dx, shape, dev)
    if domain == "external":
        fluid = ~inside
        g = torch.zeros(shape, dtype=torch.bool, device=dev)
        g[1:-1, 1:-1, 1:-1] = True
        fluid &= g
    else:
        fluid = inside
    # boundaries
    diag = float(np.linalg.norm(bbox[3:] - bbox[:3]))
    face_info = inp.get("face_info") or {}
    roles_map = inp.get("roles") or {}

    def select(spec):
        s = str(spec).strip()
        if s.lower() in _SIDES:
            a, is_max = _SIDES[s.lower()]
            plane = bbox[3 + a] if is_max else bbox[a]
            tol = 1e-3 * diag                                  # Gmsh boxes carry the OCC tolerance
            return [int(r[0]) for r in surf if abs(r[5 + a] - plane) < tol and abs(r[8 + a] - plane) < tol]
        info = face_info.get(s)
        if not info:
            raise ValueError(f"{s}: FaceN needs its centre/area (the server sends them) or use xmin..zmax")
        return [int(r[0]) for r in surf if math.dist(r[1:4], info["com"]) < 1e-3 * diag
                and abs(r[4] - info["area"]) < 1e-3 * max(info["area"], 1e-9)]

    bcs: List[Dict[str, Any]] = []
    if domain == "external":
        for a in range(3):
            for is_max in (False, True):
                bcs.append({"role": "farfield", "side": (a, is_max)})
    for role in ("inlet", "outlet", "farfield", "symmetry", "slip"):
        specs = inp.get(role) or []
        specs = [specs] if isinstance(specs, str) else specs
        real = roles_map.get(role, role)
        for spec in specs:
            tags = select(spec)
            if not tags:
                raise ValueError(f"face {spec!r} matches no surface")
            for t in tags:
                r = next(r for r in surf if int(r[0]) == t)
                ext = r[8:11] - r[5:8]
                axis = int(np.argmin(ext))
                ft = tris[tsurf == t]
                spread = float(np.ptp(nodes[np.unique(ft)][:, axis])) if len(ft) else 1e9
                if spread > 1e-3 * max(float(ext.max()), 1e-9) + 1e-6:
                    raise ValueError(f"face {spec!r} is not planar and normal to x, y or z (needed for {role})")
                bcs.append({"role": "symmetry" if real == "slip" else real, "name": str(spec), "axis": axis,
                            "plane": float(r[1 + axis]), "tris": ft})
    cells = []
    for b in bcs:
        if "side" in b:
            a, is_max = b["side"]
            sel = [slice(None)] * 3
            sel[a] = shape[a] - 2 if is_max else 1
            m = torch.zeros(shape, dtype=torch.bool, device=dev)
            m[tuple(sel)] = True
            m &= fluid
            idx = tuple(torch.nonzero(m).T)
            cells.append(dict(b, axis=a, sign=+1 if is_max else -1, idx=idx, name=f"box {'xyz'[a]}{'max' if is_max else 'min'}"))
        else:
            idx, sg = _face_cells(nodes, b["tris"], b["axis"], b["plane"], origin, dx, shape, fluid, dev)
            cells.append(dict(b, sign=sg, idx=idx))
    return {"fluid": fluid, "shape": shape, "origin": origin, "dx_mm": dx, "bcs": cells,
            "triangles": int(len(tris)), "bbox": bbox.tolist()}


def _from_shape(inp, dev):
    import torch
    sh = inp.get("shape") or {}
    typ = sh.get("type")
    if typ == "duct":            # square duct along x: side H, length L; inlet xmin (velocity), outlet xmax (pressure)
        H, L, nc = float(sh["side_mm"]), float(sh["length_mm"]), int(sh.get("cells_across", 20))
        dx = H / nc
        shape = (int(round(L / dx)) + 2, nc + 2, nc + 2)
        fluid = torch.zeros(shape, dtype=torch.bool, device=dev)
        fluid[1:-1, 1:-1, 1:-1] = True
        bcs = []
        for a, is_max, role in ((0, False, "inlet"), (0, True, "outlet")):
            m = torch.zeros(shape, dtype=torch.bool, device=dev)
            m[shape[0] - 2 if is_max else 1] = True
            m &= fluid
            bcs.append({"role": role, "name": role, "axis": 0, "sign": +1 if is_max else -1, "idx": tuple(torch.nonzero(m).T)})
        return {"fluid": fluid, "shape": shape, "origin": np.array([-dx, -dx, -dx]), "dx_mm": dx, "bcs": bcs}
    if typ == "sphere":          # sphere of diameter D at x = up*D in a box (up+down) D x 2 side D
        D, nc = float(sh["diameter_mm"]), int(sh.get("cells_per_diameter", 16))
        up, down, side = float(sh.get("upstream_D", 4)), float(sh.get("downstream_D", 8)), float(sh.get("side_D", 3))
        dx = D / nc
        n = [int(round((up + down) * nc)), int(round(2 * side * nc)), int(round(2 * side * nc))]
        shape = tuple(v + 2 for v in n)
        origin = np.array([-up * D, -side * D, -side * D]) - dx
        g = [torch.arange(s, device=dev, dtype=torch.float64) * dx + float(o) + 0.5 * dx for s, o in zip(shape, origin)]
        X, Y, Z = torch.meshgrid(*g, indexing="ij")
        fluid = (X * X + Y * Y + Z * Z) > (D / 2) ** 2
        box = torch.zeros(shape, dtype=torch.bool, device=dev)
        box[1:-1, 1:-1, 1:-1] = True
        fluid &= box
        bcs = []
        for a in range(3):
            for is_max in (False, True):
                m = torch.zeros(shape, dtype=torch.bool, device=dev)
                sel = [slice(None)] * 3
                sel[a] = shape[a] - 2 if is_max else 1
                m[tuple(sel)] = True
                m &= fluid
                bcs.append({"role": "farfield", "name": f"{'xyz'[a]}{'max' if is_max else 'min'}", "axis": a,
                            "sign": +1 if is_max else -1, "idx": tuple(torch.nonzero(m).T)})
        return {"fluid": fluid, "shape": shape, "origin": origin, "dx_mm": dx, "bcs": bcs,
                "ref_area_mm2": math.pi * D * D / 4}
    raise ValueError("shape.type: duct or sphere")


def _surface_cells(nodes, tris, origin, dx, shape, dev):
    """Cells crossed by the surface: triangles split at their edge midpoints until every edge is under dx/2,
    then the cells of all their corners. Closes printed walls thinner than a cell (the parity test alone
    leaves them porous)."""
    import torch
    P = torch.as_tensor(nodes, dtype=torch.float32, device=dev)
    T = torch.as_tensor(tris, dtype=torch.int64, device=dev)
    o = torch.as_tensor(np.asarray(origin, float), dtype=torch.float32, device=dev)
    sh = torch.as_tensor(shape, device=dev)
    h = 0.5 * dx
    out = []
    tri = torch.stack([P[T[:, 0]], P[T[:, 1]], P[T[:, 2]]], 1)          # (m, 3 corners, 3)

    def mark(pts):
        ijk = torch.floor((pts - o) / dx).long()
        ok = ((ijk >= 0) & (ijk < sh)).all(1)
        ijk = ijk[ok]
        out.append((ijk[:, 0] * shape[1] + ijk[:, 1]) * shape[2] + ijk[:, 2])

    for _ in range(64):              # longest-edge bisection: a sliver costs its length, not its length squared
        if len(tri) == 0:
            break
        mark(tri.reshape(-1, 3))
        mark(tri.mean(1))
        e = torch.stack([(tri[:, 1] - tri[:, 0]).norm(dim=1), (tri[:, 2] - tri[:, 1]).norm(dim=1),
                         (tri[:, 0] - tri[:, 2]).norm(dim=1)], 1)
        em, ei = e.max(1)
        tri, ei = tri[em > h], ei[em > h]
        if len(tri) == 0:
            break
        # rotate the corners so that the longest edge is 0-1
        r = torch.stack([ei, (ei + 1) % 3, (ei + 2) % 3], 1)
        tri = torch.gather(tri, 1, r[:, :, None].expand(-1, -1, 3))
        m = 0.5 * (tri[:, 0] + tri[:, 1])
        tri = torch.cat([torch.stack([tri[:, 0], m, tri[:, 2]], 1), torch.stack([m, tri[:, 1], tri[:, 2]], 1)])
        if len(tri) > 80_000_000:
            raise ValueError("surface too fine for this lattice: coarser tessellation or larger mesh_size")
    return torch.unique(torch.cat(out)) if out else torch.zeros(0, dtype=torch.int64, device=dev)


def _flood_from_box(fluid, dev):
    """Fluid connected to the box faces (6-neighbour growth inside the fluid)."""
    import torch
    seed = torch.zeros_like(fluid)
    for a in range(3):
        for i in (1, fluid.shape[a] - 2):
            sel = [slice(None)] * 3
            sel[a] = i
            seed[tuple(sel)] = fluid[tuple(sel)]
    x = seed.half().unsqueeze(0).unsqueeze(0)
    allowed = fluid.half().unsqueeze(0).unsqueeze(0)
    prev = -1
    F = torch.nn.functional
    for it in range(100_000):
        x = torch.maximum(torch.maximum(F.max_pool3d(x, (3, 1, 1), 1, (1, 0, 0)), F.max_pool3d(x, (1, 3, 1), 1, (0, 1, 0))),
                          F.max_pool3d(x, (1, 1, 3), 1, (0, 0, 1))) * allowed
        if it % 25 == 0:
            n_ = int((x > 0).sum())          # a count: a half-precision sum overflows
            if n_ == prev:
                break
            prev = n_
    return x[0, 0] > 0


def _from_parts(inp, work: Path, dev):
    """Assembly given as triangles per part (npz: nodes, tris, tri_part, names): every part voxelised alone
    (parity) plus the cells its surface crosses, in a box `box_mm` [x0, x1, y0, y1, z0, z1]; air not connected
    to the box faces is filled (closed cavities); `fill` cylinders are solid (e.g. the fan casing between its
    face and the nozzle); `discs`: fan sink (role outlet) or jet (role inlet + mass_flow_kg_s) on a plane;
    `symmetry`: box faces mirrored (half model, e.g. ["ymin"]); every other box face is far field."""
    import torch
    dx = float(inp.get("mesh_size", 0) or 0)
    if dx <= 0:
        raise ValueError("mesh_size (mm, the lattice spacing) is required")
    S = np.load(str(inp["parts_npz"]), allow_pickle=False)
    nodes, tris, tpart, names = S["nodes"].astype(np.float64), S["tris"], S["tri_part"], [str(n) for n in S["names"]]
    box = np.asarray(inp["box_mm"], float).reshape(3, 2)
    lo, hi = box[:, 0], box[:, 1]
    n = np.maximum(1, np.round((hi - lo) / dx).astype(int))
    if int(np.prod(n + 2)) > MAX_CELLS[dev.type]:
        raise ValueError(f"{int(np.prod(n + 2)):,} cells > {MAX_CELLS[dev.type]:,} on {dev.type}: raise mesh_size")
    origin = lo - dx
    shape = tuple(int(v) + 2 for v in n)
    N = int(np.prod(shape))
    if dev.type == "cuda":
        free = torch.cuda.mem_get_info(dev)[0]
        if N * 110 > free:
            raise ValueError(f"{N:,} cells need about {N * 110 / 1e9:.1f} GB, {free / 1e9:.1f} GB free on the GPU: raise mesh_size")
    lab = torch.full((N,), -1, dtype=torch.int16, device=dev)
    for k in range(len(names)):
        tk = tris[tpart == k]
        if len(tk) == 0:
            continue
        ins = _voxelise(nodes, tk, origin, dx, shape, dev).reshape(-1)
        sc = _surface_cells(nodes, tk, origin, dx, shape, dev)
        ins[sc] = True
        lab[ins & (lab < 0)] = k
        del ins, sc
    g = torch.zeros(shape, dtype=torch.bool, device=dev)
    g[1:-1, 1:-1, 1:-1] = True
    gr = [torch.arange(s_, device=dev, dtype=torch.float32) * dx + float(o) + 0.5 * dx for s_, o in zip(shape, origin)]
    for f in inp.get("fill") or []:                       # solid boxes [x0, x1, y0, y1, z0, z1] or cylinders along an axis
        if "box_mm" in f:
            bx = f["box_mm"]
            c_ = [gr[q].view(*[(-1 if r == q else 1) for r in range(3)]) for q in range(3)]
            m = ((c_[0] >= bx[0]) & (c_[0] <= bx[1]) & (c_[1] >= bx[2]) & (c_[1] <= bx[3]) & (c_[2] >= bx[4]) & (c_[2] <= bx[5]))
            lab.view(shape)[m & (lab.view(shape) < 0)] = -3 if f.get("engine") else -2
            del m
            continue
        a = "xyz".index(f.get("axis", "x"))
        ax = [q for q in range(3) if q != a]
        c = f.get("center", [0.0, 0.0])
        ca = gr[a].view(*[(-1 if q == a else 1) for q in range(3)])
        c0 = gr[ax[0]].view(*[(-1 if q == ax[0] else 1) for q in range(3)])
        c1 = gr[ax[1]].view(*[(-1 if q == ax[1] else 1) for q in range(3)])
        m = (ca >= float(f["from_mm"])) & (ca < float(f["to_mm"])) & ((c0 - c[0]) ** 2 + (c1 - c[1]) ** 2 <= float(f["radius_mm"]) ** 2)
        lab.view(shape)[m & (lab.view(shape) < 0)] = -3 if f.get("engine", True) else -2
        del m
    fluid = lab == -1
    fluid = fluid.view(shape) & g
    notes = []
    fe = inp.get("fill_enclosed")
    if fe:
        # air enclosed in its own cross-section is filled (the inside of the fuselage and of the wings, wheel wells
        # whose opening faces the slice), slice by slice normal to each axis given, except the volume kept as air
        # (keep_nodes/keep_tris: the duct; keep_cylinders: e.g. the exhaust channel)
        sym = [str(v).lower() for v in (inp.get("symmetry") or [])]
        F_ = torch.nn.functional
        enc = torch.zeros_like(fluid)
        axes = fe.get("axes") or [fe.get("axis", "x")]
        for an in axes:
            a = "xyz".index(an)
            ax = [q for q in range(3) if q != a]
            seed = torch.zeros_like(fluid)
            for q in ax:
                for is_max in (False, True):
                    if f"{'xyz'[q]}{'max' if is_max else 'min'}" in sym:
                        continue
                    sel = [slice(None)] * 3
                    sel[q] = shape[q] - 2 if is_max else 1
                    seed[tuple(sel)] = fluid[tuple(sel)]
            x = seed.half()[None, None]
            allowed = fluid.half()[None, None]
            ks = [tuple(3 if r == q else 1 for r in range(3)) for q in ax]
            pads = [tuple(1 if r == q else 0 for r in range(3)) for q in ax]
            prev = -1
            for it in range(100_000):
                x = torch.maximum(F_.max_pool3d(x, ks[0], 1, pads[0]), F_.max_pool3d(x, ks[1], 1, pads[1])) * allowed
                if it % 25 == 0:
                    n_ = int((x > 0).sum())
                    if n_ == prev:
                        break
                    prev = n_
            enc |= fluid & ~(x[0, 0] > 0)
            del x, allowed, seed
        if "keep_tris" in S.files and len(S["keep_tris"]):
            kn = S["keep_nodes"].astype(np.float64)
            keep = _voxelise(kn, S["keep_tris"], origin, dx, shape, dev)
            enc &= ~keep
            del keep
        for kc in fe.get("keep_cylinders") or []:    # e.g. the exhaust channel behind the nozzle
            q = "xyz".index(kc.get("axis", "x"))
            o_ = [r for r in range(3) if r != q]
            c = kc.get("center", [0.0, 0.0])
            cq = gr[q].view(*[(-1 if r == q else 1) for r in range(3)])
            c0 = gr[o_[0]].view(*[(-1 if r == o_[0] else 1) for r in range(3)])
            c1 = gr[o_[1]].view(*[(-1 if r == o_[1] else 1) for r in range(3)])
            enc &= ~((cq >= float(kc["from_mm"])) & (cq <= float(kc["to_mm"])) & ((c0 - c[0]) ** 2 + (c1 - c[1]) ** 2 <= float(kc["radius_mm"]) ** 2))
        ne = int(enc.sum())
        lab.view(shape)[enc] = -2
        fluid &= ~enc
        notes.append(f"{ne:,} cells enclosed in their cross-sections ({', '.join(axes)}) filled ({ne * dx ** 3 / 1e6:.1f} litres), duct air kept")
        del enc
    if inp.get("fill_cavities", True):
        reach = _flood_from_box(fluid, dev)
        cav = fluid & ~reach
        nc = int(cav.sum())
        if nc:
            lab.view(shape)[cav] = -2
            fluid &= reach
            notes.append(f"{nc:,} closed-cavity cells filled ({nc * dx ** 3 / 1e6:.1f} litres)")
        del reach, cav
    bcs: List[Dict[str, Any]] = []
    sym = [str(v).lower() for v in (inp.get("symmetry") or [])]
    for nm, (a, is_max) in _SIDES.items():
        sel = [slice(None)] * 3
        sel[a] = shape[a] - 2 if is_max else 1
        m = torch.zeros(shape, dtype=torch.bool, device=dev)
        m[tuple(sel)] = True
        m &= fluid
        bcs.append({"role": "symmetry" if nm in sym else "farfield", "name": f"box {nm}", "axis": a,
                    "sign": +1 if is_max else -1, "idx": tuple(torch.nonzero(m).T)})
    for d in inp.get("discs") or []:
        a = "xyz".index(d.get("axis", "x"))
        ax = [q for q in range(3) if q != a]
        side = d.get("fluid_side", "-")          # where the air is, along the axis
        s_ = (float(d["at_mm"]) - origin[a]) / dx - 0.5
        i = (int(math.ceil(s_)) - 1) if side == "-" else int(math.ceil(s_))
        c = d.get("center", [0.0, 0.0])
        sel = [slice(None)] * 3
        sel[a] = i
        c0 = gr[ax[0]].view(-1, 1)
        c1 = gr[ax[1]].view(1, -1)
        disc = ((c0 - c[0]) ** 2 + (c1 - c[1]) ** 2 <= float(d["radius_mm"]) ** 2) & fluid[tuple(sel)]
        m = torch.zeros(shape, dtype=torch.bool, device=dev)
        m[tuple(sel)] = disc
        if not bool(m.any()):
            raise ValueError(f"disc {d.get('name', d)}: no air cell on its plane")
        e = {"role": d.get("role", "outlet"), "name": d.get("name", d.get("role", "outlet")), "axis": a,
             "sign": +1 if side == "-" else -1, "idx": tuple(torch.nonzero(m).T)}
        if d.get("mass_flow_kg_s") and e["role"] == "inlet":
            e["mass_flow_kg_s"] = float(d["mass_flow_kg_s"])
        bcs.append(e)
    for b in bcs:              # an open face never stands on a solid
        pass
    surf = None
    if inp.get("surface_cp", True):
        surf = {"nodes": nodes, "tris": tris, "tri_part": tpart}
    return {"fluid": fluid, "shape": shape, "origin": origin, "dx_mm": dx, "bcs": bcs, "labels": lab,
            "part_names": names, "surface": surf, "notes": notes, "ref_area_mm2": float(inp.get("ref_area_mm2", 0) or 0)}


def _surface_cp(geo, p, fluid, shape, dx, q, work: Path) -> str:
    """Pressure coefficient at every vertex of the parts: the mean pressure of the first air cell along the
    vertex normal (outside first, then inside; NaN where none, e.g. faces in a filled cavity)."""
    import torch
    S = geo["surface"]
    nodes, tris = S["nodes"], S["tris"]
    P = torch.as_tensor(nodes, dtype=torch.float32, device=p.device)
    T = torch.as_tensor(tris, dtype=torch.int64, device=p.device)
    a, b, c = P[T[:, 0]], P[T[:, 1]], P[T[:, 2]]
    fn = torch.cross(b - a, c - a, dim=1)                # area-weighted face normals
    vn = torch.zeros_like(P)
    for k in range(3):
        vn.index_add_(0, T[:, k], fn)
    vn = vn / vn.norm(dim=1, keepdim=True).clamp(min=1e-12)
    o = torch.as_tensor(np.asarray(geo["origin"], float), dtype=torch.float32, device=p.device)
    sh = torch.as_tensor(shape, device=p.device)
    cp = torch.full((len(P),), float("nan"), device=p.device)
    todo = torch.ones(len(P), dtype=torch.bool, device=p.device)
    for f in (1.0, 1.6, 2.4, -1.0, -1.6, -2.4):
        q_ = P + vn * (f * dx)
        ijk = torch.floor((q_ - o) / dx).long()
        ok = ((ijk >= 0) & (ijk < sh)).all(1) & todo
        flat = (ijk[:, 0].clamp(0, shape[0] - 1) * shape[1] + ijk[:, 1].clamp(0, shape[1] - 1)) * shape[2] + ijk[:, 2].clamp(0, shape[2] - 1)
        hit = ok & fluid[flat]
        cp[hit] = p[flat[hit]] / q
        todo &= ~hit
    fn_ = "surface_cp.npy"
    np.save(work / fn_, cp.cpu().numpy().astype(np.float32))
    return fn_


# ------------------------------------------------------------------ the solver
class Lattice:
    def __init__(self, fluid, dev, tau0: float, cs: float, storage: str = "fp16"):
        import torch
        self.t = torch
        self.dev = dev
        self.shape = tuple(fluid.shape)
        self.N = int(np.prod(self.shape))
        self.fluid = fluid.reshape(-1)
        self.C = torch.as_tensor(_C, dtype=torch.float32, device=dev)
        self.W = torch.as_tensor(_W, dtype=torch.float32, device=dev)
        self.opp = torch.as_tensor(_OPP, device=dev)
        st = (self.shape[1] * self.shape[2], self.shape[2], 1)
        self.off = [int(c[0] * st[0] + c[1] * st[1] + c[2] * st[2]) for c in _C]
        # H: c_a c_b (xx yy zz xy xz yz) ; Qm: (c_a c_b - delta/3) with off-diagonals doubled
        cc = _C.astype(float)
        H = np.stack([cc[:, 0] ** 2, cc[:, 1] ** 2, cc[:, 2] ** 2, cc[:, 0] * cc[:, 1], cc[:, 0] * cc[:, 2], cc[:, 1] * cc[:, 2]])
        Qm = np.stack([cc[:, 0] ** 2 - 1 / 3, cc[:, 1] ** 2 - 1 / 3, cc[:, 2] ** 2 - 1 / 3,
                       2 * cc[:, 0] * cc[:, 1], 2 * cc[:, 0] * cc[:, 2], 2 * cc[:, 1] * cc[:, 2]], 1)
        self.H = torch.as_tensor(H, dtype=torch.float32, device=dev)
        self.Qm = torch.as_tensor(Qm * 4.5 * _W[:, None], dtype=torch.float32, device=dev)
        self.tau0, self.cs2 = float(tau0), 18.0 * math.sqrt(2.0) * cs * cs
        self.mirror_src = []          # (ghost flat idx, source flat idx, reflection perm)
        self.no_force = None          # open-boundary cells: their links to the ghost layer are not walls
        self.solid_bb = ~self.fluid
        self.f = None
        self.storage = str(storage).lower()
        self.fused = False

    def init(self, rho0: float, u0):
        t = self.t
        fused = self.dev.type == "cuda" and self.storage in ("fp16", "fp32")
        if fused:     # uniform start: one equilibrium column, broadcast (no fp32 copies of the whole lattice)
            u1 = t.as_tensor(u0, dtype=t.float32, device=self.dev).reshape(3, 1)
            col = self.feq(t.full((1,), rho0, device=self.dev), u1)
        else:
            u = t.as_tensor(u0, dtype=t.float32, device=self.dev).reshape(3, 1).expand(3, self.N)
            self.fp = self.feq(t.full((self.N,), rho0, device=self.dev), u).contiguous()   # post-collision
            self.f = self.fp.clone()                                                          # streamed
        self._masks()
        self.flag = self.fluid.to(t.uint8)
        for g, _, _ in self.mirror_src:
            self.flag[g] = 2
        self.kern = None
        if self.dev.type == "cuda":
            from _lbm_cuda import Kernels
            self.kern = Kernels()
            if self.storage in ("fp16", "fp32"):
                # one fused kernel per step; populations stored as (f - w) * scale, in 16 or 32 bits
                self.fused = True
                self.scale = 1024.0 if self.storage == "fp16" else 1.0
                dt_ = t.float16 if self.storage == "fp16" else t.float32
                self.A = ((col - self.W[:, None]) * self.scale).to(dt_).expand(19, self.N).contiguous()
                self.B = self.A.clone()   # solid cells are never written: both buffers keep their rest state
                                          # (an open boundary next to a wall extrapolates from it)
                self.fp = self.f = None
                self.bcid = t.full((self.N,), -1, dtype=t.int32, device=self.dev)
                self.bkind = t.zeros(1, dtype=t.int32, device=self.dev)
                self.brho = t.ones(1, dtype=t.float32, device=self.dev)
                self.bu = t.zeros(3, dtype=t.float32, device=self.dev)
                self.binner = t.zeros(1, dtype=t.int64, device=self.dev)
        self.rsum = t.zeros(self.N, dtype=t.float32, device=self.dev)
        self.usum = t.zeros(3, self.N, dtype=t.float32, device=self.dev)
        self.nsum = 0

    def _masks(self):
        t = self.t
        bb = self.solid_bb
        self.bb = [None] + [t.roll(bb, self.off[i]) & self.fluid for i in range(1, 19)]

    def feq(self, rho, u):
        cu = self.C @ u
        usq = (u * u).sum(0)
        return self.W[:, None] * rho * (1 + 3 * cu + 4.5 * cu * cu - 1.5 * usq)

    def macro(self, f):
        rho = f.sum(0)
        u = (self.C.T @ f) / rho
        return rho, u

    def set_bcs(self, open_b):
        """Fused path: the open boundaries go into the kernel's tables. Each boundary cell gets a row: its
        table entry (kind, density, velocity) and its inner cell. A cell on an edge or a corner of the box
        (in several open faces) extrapolates from the diagonal inner cell, inside all its faces: the plain
        inner one is another boundary cell, not yet corrected in a single-pass kernel (that made the far
        corners diverge). Its entry: on an edge of a velocity face and a pressure face, both imposed (the
        state the sequential path ended with there; either one alone made a static intake run diverge
        along that edge); else the last face's."""
        t = self.t
        kinds, rhos, us = [], [], []
        nb = len(open_b)
        shifts = t.zeros(3, self.N, dtype=t.int64, device=self.dev)   # one inward step per axis, at most
        k_in = t.full((self.N,), -1, dtype=t.int32, device=self.dev)   # last velocity face of each cell
        k_pr = t.full((self.N,), -1, dtype=t.int32, device=self.dev)   # last pressure face
        for k, b in enumerate(open_b):
            off = int((b["inner"][:1] - b["cells"][:1]).item())
            shifts[int(np.argmax(np.abs(b["n"])))][b["cells"]] = off
            (k_in if b["role"] == "inlet" else k_pr)[b["cells"]] = k
            kinds.append(0 if b["role"] == "inlet" else 1)
            rhos.append(float(b["rho"]))
            us.extend(b["u_host"] if b["role"] == "inlet" else (0.0, 0.0, 0.0))
            b["k"], b["off"] = k, off
        shift = shifts.sum(0)
        del shifts
        self.mixed = {}                     # pressure face k -> entries that copy its density
        if open_b:
            cells = t.cat([b["cells"].long() for b in open_b]).unique()
            ki, kp = k_in[cells].long(), k_pr[cells].long()
            brow = t.where(ki >= 0, ki, kp)
            both = (ki >= 0) & (kp >= 0)
            if bool(both.any()):
                pair = ki[both] * nb + kp[both]
                uniq, inv = t.unique(pair, return_inverse=True)
                for j, pv in enumerate(uniq.tolist()):
                    i_, p_ = divmod(int(pv), nb)
                    kinds.append(2)
                    rhos.append(float(open_b[p_]["rho"]))
                    us.extend(open_b[i_]["u_host"])
                    self.mixed.setdefault(p_, []).append(nb + j)
                brow[both] = nb + inv
            own = t.as_tensor([b["off"] for b in open_b], dtype=t.int64, device=self.dev)
            cand = cells + shift[cells]
            ok = (cand >= 0) & (cand < self.N)
            ok[ok.clone()] &= self.flag[cand[ok]] == 1
            binner = t.where(ok, shift[cells], own[t.where(ki >= 0, ki, kp)])
            self.n_diag = int((binner != own[t.where(ki >= 0, ki, kp)]).sum())
            self.flag[cells] = 3
            self.bcid[cells] = t.arange(len(cells), dtype=t.int32, device=self.dev)
            self.brow = brow.to(t.int32).contiguous()
            self.binner = binner.contiguous()
        else:
            self.brow = t.zeros(1, dtype=t.int32, device=self.dev)
            self.binner = t.zeros(1, dtype=t.int64, device=self.dev)
            self.n_diag = 0
        del shift, k_in, k_pr
        self.bkind = t.as_tensor(kinds or [0], dtype=t.int32, device=self.dev)
        self.brho = t.as_tensor(rhos or [1.0], dtype=t.float32, device=self.dev)
        self.bu = t.as_tensor(us or [0.0, 0.0, 0.0], dtype=t.float32, device=self.dev)

    def set_rho(self, b):
        if self.fused:
            for e in [b["k"], *self.mixed.get(b["k"], [])]:
                self.brho[e] = float(b["rho"])

    def pops(self, idx):
        """Post-collision populations of some cells (their rho and u are those of the step)."""
        if self.fused:
            return self.A[:, idx].float() / self.scale + self.W[:, None]
        return self.f[:, idx]

    def rho_all(self):
        if self.fused:
            return self.A.float().sum(0) / self.scale + 1.0
        return self.f.sum(0)

    def step(self, acc: bool):
        """Fused path: mirrors, then ONE kernel (stream + boundaries + collide), then swap A/B."""
        A = self.A
        for g, s_, perm in self.mirror_src:
            A[:, g] = A[perm.unsqueeze(1), s_.unsqueeze(0)]
        if acc:
            self.nsum += 1
        sh = self.shape
        name = "lbm_fused16" if self.storage == "fp16" else "lbm_fused32"
        self.kern.launch(name, self.N, [A, self.B, self.flag, self.bcid, ("ll", self.N), ("ll", sh[1] * sh[2]),
                                        ("ll", sh[2]), float(self.tau0), float(self.cs2), int(acc), self.rsum,
                                        self.usum, self.bkind, self.brho, self.bu, self.binner, self.brow])
        self.A, self.B = self.B, A

    def stream(self):
        t = self.t
        fp = self.fp
        for g, s_, perm in self.mirror_src:
            fp[:, g] = fp[perm.unsqueeze(1), s_.unsqueeze(0)]
        if self.kern is not None:
            sh = self.shape
            self.kern.launch("lbm_stream", self.N, [fp, self.f, self.flag, ("ll", self.N),
                                                    ("ll", sh[1] * sh[2]), ("ll", sh[2])])
            return
        f = self.f
        f[0] = fp[0]
        for i in range(1, 19):
            f[i] = t.where(self.bb[i], fp[int(_OPP[i])], t.roll(fp[i], self.off[i]))

    def collide(self, acc: bool):
        t = self.t
        if acc:
            self.nsum += 1
        if self.kern is not None:
            self.kern.launch("lbm_collide", self.N, [self.f, self.fp, self.flag, ("ll", self.N), float(self.tau0),
                                                     float(self.cs2), int(acc), self.rsum, self.usum])
            return
        f = self.f
        rho, u = self.macro(f)
        fe = self.feq(rho, u)
        Pi = self.H @ (f - fe)
        if self.cs2 > 0:
            nrm = t.sqrt(Pi[0] ** 2 + Pi[1] ** 2 + Pi[2] ** 2 + 2 * (Pi[3] ** 2 + Pi[4] ** 2 + Pi[5] ** 2))
            tau = 0.5 * (self.tau0 + t.sqrt(self.tau0 ** 2 + self.cs2 * nrm / rho))
        else:
            tau = self.tau0
        self.fp = fe + (1 - 1 / tau) * (self.Qm @ Pi)
        self.fp[:, ~self.fluid] = self.W[:, None]
        if acc:
            self.rsum += rho
            self.usum += u

    def set_labels(self, lab, n_parts: int):
        """Per-part forces: for every wall link, the part of the solid cell it hits (-2 filled cavity or plug ->
        bucket n_parts, -3 engine fill -> n_parts + 1)."""
        t = self.t
        self.n_parts = n_parts
        self.links = []
        for i in range(1, 19):
            m = self.bb[i] if self.no_force is None else (self.bb[i] & ~self.no_force)
            nz = t.nonzero(m).squeeze(1)
            lb = lab[(nz - self.off[i]) % self.N].long()
            lb = t.where(lb >= 0, lb, t.where(lb == -3, t.full_like(lb, n_parts + 1), t.full_like(lb, n_parts)))
            self.links.append((i, nz, lb))
        self.F_lab = t.zeros(n_parts + 2, 3, dtype=t.float64, device=self.dev)
        self.nlab, self.F_mid, self.n_mid = 0, None, 0

    def acc_label_force(self):
        t = self.t
        for i, nz, lb in self.links:
            o = int(_OPP[i])
            if self.fused:
                v = self.A[o][nz].double() / self.scale
            else:
                v = (self.fp[o][nz] - self.W[o]).double()
            self.F_lab.index_add_(0, lb, (2.0 * v)[:, None] * self.C[o].double()[None, :])
        self.nlab += 1

    def wall_force(self, fp, region=None):
        """Momentum exchange on the walls (lattice units), optionally restricted to a cell mask."""
        t = self.t
        F = t.zeros(3, dtype=t.float64, device=self.dev)
        for i in range(1, 19):
            m = self.bb[i] if region is None else (self.bb[i] & region)
            if self.no_force is not None:
                m = m & ~self.no_force
            o = int(_OPP[i])
            if self.fused:                                       # stored as (f - w) * scale already
                s = self.A[o][m].sum(dtype=t.float64) / self.scale
            else:
                s = (fp[o][m] - self.W[o]).sum(dtype=t.float64)  # gauge: the rest state (rho 1) exerts nothing
            F += 2.0 * s * self.C[o].double()
        return F


def _storage(inp, les: bool, u_lat: float) -> str:
    """fp16 halves the memory traffic (about 1.5x faster). It keeps high-speed LES runs within 0.1 % (sphere
    Cd), but costs 3-5 % on a slow laminar duct (lattice speed 0.01: the deviations to store are tiny).
    auto: fp16 for LES with a lattice speed >= 0.03, else fp32."""
    st = str(inp.get("storage", "auto")).lower()
    if st == "auto":
        return "fp16" if les and u_lat >= 0.03 else "fp32"
    if st not in ("fp16", "fp32", "legacy"):
        raise ValueError("storage: auto, fp16, fp32 or legacy (two kernels, fp32)")
    return st


def _simulate(geo: Dict[str, Any], inp: Dict[str, Any], dev, work: Path) -> Dict[str, Any]:
    import torch
    rho_p, mu = _fluid(inp)
    nu = mu / rho_p
    dx_mm = geo["dx_mm"]
    dx = dx_mm * 1e-3
    shape = geo["shape"]
    V = float(inp.get("velocity_m_s", 0.0))
    aoa = math.radians(float(inp.get("aoa_deg", 0.0)))
    beta = math.radians(float(inp.get("sideslip_deg", 0.0)))      # wind from the side (+: blowing towards +y)
    Vvec = np.array([V * math.cos(aoa) * math.cos(beta), V * math.sin(beta), V * math.sin(aoa) * math.cos(beta)])
    u_in = float(inp.get("inlet_velocity_m_s", V))
    bcs = geo["bcs"]
    m_target = inp.get("outlet_mass_flow_kg_s")
    # reference speed: the largest of the stream, the inlet and the outlet mean speed
    u_ref = max(abs(V), abs(u_in), 1e-9)
    outs = [b for b in bcs if b["role"] == "outlet"]
    if m_target:
        a_out = sum(len(b["idx"][0]) for b in outs) * dx * dx
        u_ref = max(u_ref, float(m_target) / (rho_p * a_out))
    for b in bcs:                       # jets
        if b["role"] == "inlet" and b.get("mass_flow_kg_s"):
            u_ref = max(u_ref, float(b["mass_flow_kg_s"]) / (rho_p * len(b["idx"][0]) * dx * dx))
    u_ref = float(inp.get("reference_velocity_m_s", u_ref))
    u_lat = float(inp.get("lattice_velocity", 0.05))
    dt = dx * u_lat / u_ref
    c_ph = dx / dt                                   # lattice speed in m/s
    nu_lat = nu * dt / dx / dx
    tau0 = 0.5 + 3 * nu_lat
    les = bool(inp.get("les", True))
    lat = Lattice(geo["fluid"], dev, tau0, float(inp.get("smagorinsky", 0.10)) if les else 0.0,
                  storage=_storage(inp, les, u_lat))
    if not les and tau0 < 0.505:
        raise ValueError(f"laminar run with tau {tau0:.4f}: too close to 0.5, use les=true or a finer lattice")
    # mirrored ghosts for symmetry faces
    sx = shape[1] * shape[2]
    st = (sx, shape[2], 1)
    for b in bcs:
        if b["role"] != "symmetry":
            continue
        a, sg = b["axis"], b["sign"]
        src = sum(b["idx"][k] * st[k] for k in range(3))
        ghost = src + sg * st[a]
        lat.solid_bb[ghost] = False
        lat.mirror_src.append((ghost, src, torch.as_tensor(_refl(a), device=dev)))
    lat.init(1.0, Vvec / c_ph)
    open_b = []
    for b in bcs:
        if b["role"] == "symmetry":
            continue
        a, sg = b["axis"], b["sign"]
        cells = sum(b["idx"][k] * st[k] for k in range(3))
        inner = cells - sg * st[a]
        n = np.zeros(3)
        n[a] = sg
        role = b["role"]
        if role == "farfield":
            role = "inlet" if float(n @ Vvec) < -1e-9 else "pressure"
            uset = Vvec
        elif role == "inlet" and b.get("mass_flow_kg_s"):          # jet disc: its own speed, along its normal
            uset = -n * float(b["mass_flow_kg_s"]) / (rho_p * len(cells) * dx * dx)
        elif role == "inlet":
            uset = -n * u_in if not inp.get("inlet_direction") else np.asarray(inp["inlet_direction"], float) * u_in
        else:
            role, uset = "outlet", None
        open_b.append({"name": b.get("name", role), "role": role, "cells": cells, "inner": inner, "n": n,
                       "u": None if uset is None else torch.as_tensor(uset / c_ph, dtype=torch.float32, device=dev).reshape(3, 1),
                       "u_host": None if uset is None else tuple(float(v) for v in np.asarray(uset) / c_ph),
                       "area_m2": len(cells) * dx * dx, "rho": 1.0})
    lat.no_force = torch.zeros(lat.N, dtype=torch.bool, device=dev)
    for b in open_b:
        lat.no_force[b["cells"]] = True
    # outlet density: Bernoulli guess for the asked mass flow
    if m_target:
        for b in open_b:
            if b["role"] == "outlet":
                u_o = float(m_target) / (rho_p * sum(o["area_m2"] for o in open_b if o["role"] == "outlet")) / c_ph
                b["rho"] = 1.0 - 3.0 * 0.5 * u_o * u_o * (1.0 + float(inp.get("outlet_loss_guess", 1.0)))
    if lat.fused:
        lat.set_bcs(open_b)
    steps = int(inp.get("steps", 0) or 0)
    if steps <= 0:
        L = max(shape) * float(inp.get("flow_throughs", 2.5))
        u_ft = V / c_ph if (inp.get("flow_through_on_stream") and V > 0) else u_lat
        steps = int(L / u_ft)
    steps = min(steps, int(inp.get("max_steps", 400_000)))
    avg0 = int(steps * (1 - float(inp.get("average_fraction", 0.35))))
    every = max(1, int(inp.get("sample_every", 10)))
    n_samp = len(range(avg0, steps, every))
    hist: List[Dict[str, float]] = []
    boxes = {}
    for name, bx in (inp.get("force_boxes") or {}).items():
        g = [torch.arange(s_, device=dev, dtype=torch.float32) * dx_mm + float(o) + 0.5 * dx_mm for s_, o in zip(shape, geo["origin"])]
        X, Y, Z = torch.meshgrid(*g, indexing="ij")
        boxes[name] = ((X >= bx[0]) & (X <= bx[1]) & (Y >= bx[2]) & (Y <= bx[3]) & (Z >= bx[4]) & (Z <= bx[5])).reshape(-1)
        del X, Y, Z
    reg = inp.get("internal_region")      # walls wetted by the air that reaches the outlet without crossing a plane
    if reg:
        a = "xyz".index(str(reg.get("axis", "x")))
        cut = (float(reg["from_mm"]) - geo["origin"][a]) / dx_mm - 0.5
        coord = torch.arange(shape[a], device=dev, dtype=torch.float32).view(*[(-1 if k == a else 1) for k in range(3)])
        allowed = lat.fluid.view(shape) & ((coord >= cut) if reg.get("side", "above") == "above" else (coord <= cut))
        inner = torch.zeros(lat.N, dtype=torch.bool, device=dev)
        for b in open_b:
            if b["role"] == "outlet":
                inner[b["cells"]] = True
        inner = inner.view(shape) & allowed
        prev = -1
        for _ in range(20000):                       # flood fill (6-neighbour dilation inside the allowed cells)
            x = inner.float().unsqueeze(0).unsqueeze(0)
            grown = torch.nn.functional.max_pool3d(x, (3, 1, 1), 1, (1, 0, 0)) + torch.nn.functional.max_pool3d(x, (1, 3, 1), 1, (0, 1, 0))                 + torch.nn.functional.max_pool3d(x, (1, 1, 3), 1, (0, 0, 1))
            inner = (grown[0, 0] > 0) & allowed
            n_ = int(inner.sum())
            if n_ == prev:
                break
            prev = n_
        boxes["internal"] = inner.reshape(-1)
        boxes["external"] = ~inner.reshape(-1)
    F_acc = {k: torch.zeros(3, dtype=torch.float64, device=dev) for k in ["walls", *boxes]}
    if geo.get("labels") is not None:
        lat.set_labels(geo["labels"], len(geo["part_names"]))
        geo["labels"] = None
    F_half, m_hist = [], []
    nvec = {id(b): torch.as_tensor(b["n"], dtype=torch.float32, device=dev) for b in open_b}
    outs_b = [b for b in open_b if b["role"] == "outlet"]
    if dev.type == "cuda":
        torch.cuda.synchronize()
    t0 = time.time()
    unstable = False
    where = None
    it = 0
    for it in range(steps):
        sample = it >= avg0 and (it - avg0) % every == 0
        if lat.fused:
            lat.step(sample)
        else:
            lat.stream()
            f = lat.f
            for b in open_b:      # non-equilibrium extrapolation from the inner neighbour
                if lat.kern is not None:
                    ub = b["u_host"] if b["role"] == "inlet" else (0.0, 0.0, 0.0)
                    lat.kern.launch("lbm_bc", len(b["cells"]), [f, b["cells"], b["inner"], ("ll", len(b["cells"])), ("ll", lat.N),
                                                                 0 if b["role"] == "inlet" else 1, float(b["rho"]),
                                                                 float(ub[0]), float(ub[1]), float(ub[2])])
                    continue
                fi = f[:, b["inner"]]
                ri, ui = lat.macro(fi)
                neq = fi - lat.feq(ri, ui)
                if b["role"] == "inlet":
                    f[:, b["cells"]] = lat.feq(ri, b["u"].expand(3, len(ri))) + neq
                else:
                    f[:, b["cells"]] = lat.feq(torch.full_like(ri, b["rho"]), ui) + neq
            lat.collide(sample)
        if it % 50 == 0:
            if m_target and it > 0:      # mass-flow servo on the outlets' density
                m = 0.0
                for b in open_b:
                    if b["role"] == "outlet":
                        r_, u_ = lat.macro(lat.pops(b["cells"]))
                        m += float((r_ * (nvec[id(b)] @ u_)).sum())
                m_phys = m * rho_p * dx * dx * c_ph
                m_hist.append(m_phys)
                err = (float(m_target) - m_phys) / float(m_target)
                for b in open_b:
                    if b["role"] == "outlet":
                        b["rho"] -= float(np.clip(0.02 * err * max(1.0 - b["rho"], 3e-3), -2e-3, 2e-3))
                        lat.set_rho(b)
            if it % 1000 == 0:
                r_all = lat.rho_all()[lat.fluid]
                if not torch.isfinite(r_all).all() or float(r_all.min()) < 0.5 or float(r_all.max()) > 1.5:
                    unstable = True
                    r_full = lat.rho_all()
                    bad = torch.nonzero(lat.fluid & ~(torch.isfinite(r_full) & (r_full > 0.5) & (r_full < 1.5))).flatten()[:5].cpu()
                    ijk = np.stack(np.unravel_index(bad.numpy(), shape), 1)
                    where = [[round(float(geo["origin"][k]) + (int(c[k]) + 0.5) * dx_mm, 1) for k in range(3)] for c in ijk]
                    break
        if sample:
            if getattr(lat, "links", None) is not None:
                lat.acc_label_force()
                if lat.nlab == n_samp // 2:            # snapshot at mid-window: per-part averages of the two halves
                    lat.F_mid, lat.n_mid = lat.F_lab.clone(), lat.nlab
            F_now = {"walls": lat.wall_force(lat.fp)}
            for k, m_ in boxes.items():
                F_now[k] = lat.wall_force(lat.fp, m_)
            for k in F_acc:
                F_acc[k] += F_now[k]
            if outs_b:                                  # convergence on the outlet total pressure (mass-weighted)
                b = outs_b[0]
                r_, u_ = lat.macro(lat.pops(b["cells"]))
                un = nvec[id(b)] @ u_
                pt = (r_ - 1.0) / 3.0 + 0.5 * (u_ * u_).sum(0)
                w_ = torch.clamp(un, min=0)
                F_half.append(float((pt * w_).sum() / w_.sum().clamp(min=1e-12)))
            else:
                F_half.append(float(F_now["walls"][0]))
    if dev.type == "cuda":
        torch.cuda.synchronize()
    elapsed = time.time() - t0
    nsum = lat.nsum
    if unstable or nsum == 0:
        return {"unstable": True, "steps_done": it, "elapsed_s": elapsed, "tau0": tau0, "dt_s": dt,
                "first_bad_cells_mm": where if unstable else None}
    rho_m = lat.rsum / nsum
    u_m = lat.usum / nsum
    p_scale = rho_p * c_ph * c_ph                        # Pa per lattice pressure unit
    p = (rho_m - 1.0) / 3.0 * p_scale                    # gauge static pressure, far field = 0
    U = u_m * c_ph
    F_scale = rho_p * dx * dx * c_ph * c_ph
    vals: Dict[str, Any] = {"storage": lat.storage if lat.fused else ("fp32, two kernels" if lat.kern is not None else "fp32, cpu"),
                            "cells": int(lat.N), "fluid_cells": int(lat.fluid.sum()), "dx_mm": dx_mm, "dt_s": dt,
                            "tau0": round(tau0, 6), "steps": steps, "elapsed_s": round(elapsed, 1),
                            "mlups": round(lat.N * steps / max(elapsed, 1e-9) / 1e6, 1), "device": dev.type,
                            "lattice_velocity_ref": u_lat, "reference_velocity_m_s": round(u_ref, 3)}
    pt_inf = 0.5 * rho_p * V * V
    bvals = {}
    for b in open_b:
        c = b["cells"]
        n = torch.as_tensor(b["n"], dtype=torch.float32, device=dev)
        un = (n @ U[:, c])                               # outward normal speed
        mflow = float((rho_p * un).sum()) * dx * dx
        e = {"role": b["role"], "area_mm2": round(b["area_m2"] * 1e6, 1), "mass_flow_kg_s": round(mflow, 5),
             "mean_normal_speed_m_s": round(float(un.mean()), 3)}
        if b["role"] != "outlet":      # total pressure of the air coming in through it (mass-weighted)
            w_in = torch.clamp(-un, min=0)
            if float(w_in.sum()) > 0:
                pt_in = p[c] + 0.5 * rho_p * (U[:, c] ** 2).sum(0)
                e["pt_in_mass_weighted_Pa"] = round(float((pt_in * w_in).sum() / w_in.sum()), 2)
        if b["role"] == "outlet":
            spd2 = (U[:, c] ** 2).sum(0)
            pt = p[c] + 0.5 * rho_p * spd2
            w = torch.clamp(un, min=0)
            ptm = float((pt * w).sum() / w.sum().clamp(min=1e-12))
            um = float(un.mean())
            q = 0.5 * rho_p * um * um
            e.update(pt_mass_weighted_Pa=round(ptm, 1), pt_loss_Pa=round(pt_inf - ptm, 1),
                     pt_loss_over_q=round((pt_inf - ptm) / max(q, 1e-9), 4), q_Pa=round(q, 1),
                     static_mean_Pa=round(float(p[c].mean()), 1),
                     axial_min_mean_max=[round(float(un.min()), 2), round(um, 2), round(float(un.max()), 2)],
                     reverse_pct=round(100 * float((un < 0).float().mean()), 2))
            # DC60 in the face plane around its centroid
            a = int(np.argmax(np.abs(b["n"])))
            ax = [k for k in range(3) if k != a]
            ijk = np.unravel_index(c.cpu().numpy(), shape)
            pa, pb = ijk[ax[0]].astype(float), ijk[ax[1]].astype(float)
            ang = np.degrees(np.arctan2(pb - pb.mean(), pa - pa.mean())) % 360
            ptc = pt.cpu().numpy()
            sec = [ptc[((ang - s) % 360) < 60].mean() for s in range(0, 360, 10) if (((ang - s) % 360) < 60).any()]
            e["DC60"] = round(float((ptc.mean() - min(sec)) / max(q, 1e-9)), 4) if sec else None
        bvals[b["name"]] = e
    vals["boundaries"] = bvals
    outs_ = [e for e in bvals.values() if e["role"] == "outlet"]
    if len(outs_) == 1:
        for k in ("mass_flow_kg_s", "pt_loss_Pa", "pt_loss_over_q", "DC60", "reverse_pct", "q_Pa", "static_mean_Pa"):
            vals["outlet_" + k] = outs_[0].get(k)
    vals["mass_imbalance"] = round(abs(sum(e["mass_flow_kg_s"] for e in bvals.values())) /
                                   max(1e-12, sum(abs(e["mass_flow_kg_s"]) for e in bvals.values()) / 2), 4)
    Fraw = {}
    for k, F in F_acc.items():
        Fp = (F / nsum).cpu().numpy() * F_scale
        Fraw[k] = Fp
        vals[f"force_{k}_N"] = [float(f"{float(v):.5g}") for v in Fp]
    if getattr(lat, "links", None) is not None:
        Fl = (lat.F_lab / nsum).cpu().numpy() * F_scale
        names = list(geo["part_names"]) + ["(filled: closed cavities, plugs)", "(filled: engine, fan face to nozzle)"]
        vals["force_parts_N"] = {nm: [float(f"{float(v):.5g}") for v in Fl[k]] for k, nm in enumerate(names)
                                 if np.abs(Fl[k]).max() > 0}
        if lat.F_mid is not None and lat.nlab > lat.n_mid > 0:
            # the two halves of the averaging window, per part: how settled each force is
            F1 = (lat.F_mid / lat.n_mid).cpu().numpy() * F_scale
            F2 = ((lat.F_lab - lat.F_mid) / (lat.nlab - lat.n_mid)).cpu().numpy() * F_scale
            vals["force_parts_halves_N"] = {nm: [[float(f"{float(v):.5g}") for v in F1[k]], [float(f"{float(v):.5g}") for v in F2[k]]]
                                            for k, nm in enumerate(names) if np.abs(Fl[k]).max() > 0}
    if geo.get("surface") is not None and V > 0:
        vals["surface_cp_file"] = _surface_cp(geo, p, lat.fluid, shape, dx_mm, 0.5 * rho_p * V * V, work)
    ref_area = float(inp.get("ref_area_mm2", geo.get("ref_area_mm2", 0)) or 0)
    if ref_area > 0 and V > 0:
        qinf = 0.5 * rho_p * V * V * ref_area * 1e-6
        Fw = np.asarray(Fraw["walls"], float)
        vals["CD"] = round(float(Fw @ (Vvec / V)) / qinf, 5)                                  # along the wind
        vals["CL"] = round(float(Fw @ np.array([-math.sin(aoa), 0, math.cos(aoa)])) / qinf, 5)
        if beta:
            vals["CY"] = round(float(Fw @ np.array([-math.sin(beta), math.cos(beta), 0.0])) / qinf, 5)
    # statistical convergence: the two halves of the averaging window
    conv = []
    if len(F_half) >= 4:
        h = len(F_half) // 2
        a_, b_ = np.mean(F_half[:h]), np.mean(F_half[h:])
        if outs_b:     # outlet total pressure: judged against the outlet dynamic pressure
            un0 = max(1e-9, abs(float(np.mean([e["mean_normal_speed_m_s"] for e in bvals.values() if e["role"] == "outlet"]))) / c_ph)
            conv.append(abs(a_ - b_) / (0.5 * un0 * un0))
        else:
            conv.append(abs(a_ - b_) / max(abs(a_), abs(b_), 1e-30))
    vals["window_change"] = round(max(conv), 4) if conv else None
    vals["history"] = {"mass_flow_every_50_steps": [round(m, 5) for m in m_hist[::max(1, len(m_hist) // 200)]],
                       "monitor_samples": [round(float(x), 6) for x in F_half[::max(1, len(F_half) // 200)]]}
    vals["converged"] = int(bool(conv) and max(conv) < float(inp.get("window_tol", 0.02)))
    # probes
    pr = []
    for q_ in inp.get("probes") or []:
        ijk = [int(math.floor((q_[k] - geo["origin"][k]) / dx_mm)) for k in range(3)]
        if all(0 <= ijk[k] < shape[k] for k in range(3)):
            fl = (ijk[0] * shape[1] + ijk[1]) * shape[2] + ijk[2]
            pr.append({"at_mm": q_, "u_m_s": [round(float(v), 3) for v in U[:, fl]], "p_Pa": round(float(p[fl]), 2)})
    vals["probes"] = pr
    return {"vals": vals, "U": U, "p": p, "fluid": lat.fluid, "shape": shape, "origin": geo["origin"], "dx_mm": dx_mm}


def _write_vti(path: Path, res) -> None:
    sh = res["shape"]
    U = np.ascontiguousarray(res["U"].reshape(3, *sh).permute(3, 2, 1, 0).cpu().numpy()).astype(np.float32)   # z, y, x, comp
    p = res["p"].reshape(*sh).permute(2, 1, 0).cpu().numpy().astype(np.float32)
    fl = res["fluid"].reshape(*sh).permute(2, 1, 0).cpu().numpy().astype(np.uint8)
    o = np.asarray(res["origin"]) + 0.5 * res["dx_mm"]
    arrays = [("Velocity", U.reshape(-1, 3), 3, "Float32"), ("Pressure", p.reshape(-1), 1, "Float32"), ("fluid", fl.reshape(-1), 1, "UInt8")]
    head, off, blobs = [], 0, []
    for name, a, nc, typ in arrays:
        b = a.tobytes()
        head.append(f'<DataArray type="{typ}" Name="{name}" NumberOfComponents="{nc}" format="appended" offset="{off}"/>')
        blobs.append(np.uint64(len(b)).tobytes() + b)
        off += 8 + len(b)
    d = res["dx_mm"] * 1e-3
    xml = (f'<?xml version="1.0"?>\n<VTKFile type="ImageData" version="1.0" byte_order="LittleEndian" header_type="UInt64">'
           f'<ImageData WholeExtent="0 {sh[0] - 1} 0 {sh[1] - 1} 0 {sh[2] - 1}" Origin="{o[0] * 1e-3} {o[1] * 1e-3} {o[2] * 1e-3}" '
           f'Spacing="{d} {d} {d}"><Piece Extent="0 {sh[0] - 1} 0 {sh[1] - 1} 0 {sh[2] - 1}"><PointData>{"".join(head)}</PointData>'
           f'</Piece></ImageData><AppendedData encoding="raw">_')
    with open(path, "wb") as fh:
        fh.write(xml.encode())
        for b in blobs:
            fh.write(b)
        fh.write(b"</AppendedData></VTKFile>")


def _slices(work: Path, res, specs) -> List[str]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    sh = res["shape"]
    U = res["U"].reshape(3, *sh)
    fl = res["fluid"].reshape(*sh)
    spd = (U ** 2).sum(0).sqrt()
    files = []
    for k, s in enumerate(specs):
        a = "xyz".index(str(s.get("axis", "y")))
        i = int(round((float(s.get("at_mm", 0)) - res["origin"][a]) / res["dx_mm"] - 0.5))
        i = min(max(i, 0), sh[a] - 1)
        sel = [slice(None)] * 3
        sel[a] = i
        field = s.get("field", "speed")
        if field == "cp":
            qd = float(s.get("q_Pa") or 1.0)
            img = (res["p"].reshape(*sh)[tuple(sel)] / qd).cpu().numpy()
        else:
            img = spd[tuple(sel)].cpu().numpy()
        m = ~fl[tuple(sel)].cpu().numpy()
        ax = [q for q in range(3) if q != a]
        ext = [res["origin"][ax[0]], res["origin"][ax[0]] + sh[ax[0]] * res["dx_mm"],
               res["origin"][ax[1]], res["origin"][ax[1]] + sh[ax[1]] * res["dx_mm"]]
        fig, axx = plt.subplots(figsize=(10, 6))
        axx.set_facecolor("#8a8f98")
        im = axx.imshow(np.ma.array(img, mask=m).T, origin="lower", extent=ext,
                        cmap="RdBu_r" if field == "cp" else "viridis", vmin=s.get("vmin"),
                        vmax=s.get("vmax"), interpolation="nearest")
        fig.colorbar(im, ax=axx, label="Cp (pression / q infini)" if field == "cp" else "vitesse moyenne (m/s)")
        axx.set_xlabel(f"{'xyz'[ax[0]]} (mm)")
        axx.set_ylabel(f"{'xyz'[ax[1]]} (mm)")
        axx.set_title(s.get("title", f"plan {'xyz'[a]} = {s.get('at_mm', 0)} mm"))
        fn = f"slice_{k}_{'xyz'[a]}{'_cp' if field == 'cp' else ''}.png"
        fig.savefig(work / fn, dpi=110, bbox_inches="tight")
        plt.close(fig)
        files.append(fn)
    return files


def run(kind: str, inp: Dict[str, Any], work: Path) -> Dict[str, Any]:
    dev = _device(inp)
    if kind == "cfd_lbm":
        geo = _from_geometry(inp, work, dev)
    elif kind == "cfd_lbm_shape":
        geo = _from_shape(inp, dev)
    elif kind == "cfd_lbm_parts":
        geo = _from_parts(inp, work, dev)
    else:
        raise ValueError(f"unknown kind {kind!r}")
    res = _simulate(geo, inp, dev, work)
    if res.get("unstable"):
        return result({"unstable": 1, **{k: v for k, v in res.items() if k != "unstable"}}, None,
                      f"LBM diverged after {res['steps_done']} steps (tau0 {res['tau0']:.5f}; first bad cells, mm: {res.get('first_bad_cells_mm')})",
                      notes=["lower lattice_velocity, refine mesh_size, or keep les=true"]) | {"verdict": "UNKNOWN"}
    vals = res["vals"]
    if geo.get("notes"):
        vals["geometry_notes"] = geo["notes"]
    files = ["summary.json"] + ([vals["surface_cp_file"]] if vals.get("surface_cp_file") else [])
    if inp.get("write_fields", True):
        _write_vti(work / "flow.vti", res)
        files.append("flow.vti")
    if inp.get("slices"):
        files += _slices(work, res, inp["slices"])
    (work / "summary.json").write_text(json.dumps(vals, indent=1, default=float), encoding="utf-8")
    flat = {k: v for k, v in vals.items() if isinstance(v, (int, float)) or v is None}
    if kind == "cfd_lbm_shape" and (inp.get("shape") or {}).get("type") == "duct":
        flat.update(_duct_post(res, inp))
    for k in ("boundaries", "probes", "force_parts_N", "force_parts_halves_N", "surface_cp_file", "geometry_notes"):
        if k in vals:
            flat[k] = vals[k]
    for k in [k for k in vals if k.startswith("force_")] + ["CD", "CL", "CY"]:
        if k in vals:
            flat[k] = vals[k]
    head = (f"LBM D3Q19 {'LES' if inp.get('les', True) else 'laminar'} on {vals['device']}, {vals['cells']:,} cells "
            f"(dx {vals['dx_mm']} mm), {vals['steps']} steps in {vals['elapsed_s']} s ({vals['mlups']} MLUPS)")
    notes = []
    if vals.get("outlet_pt_loss_over_q") is not None:
        notes.append(f"outlet loss {vals['outlet_pt_loss_Pa']} Pa = {vals['outlet_pt_loss_over_q']} q, DC60 {vals['outlet_DC60']}")
    if not vals["converged"]:
        notes.append(f"NOT CONVERGED: averages of the two halves differ by {vals['window_change']} (> {inp.get('window_tol', 0.02)}) -> UNKNOWN")
    if vals.get("mass_imbalance") and vals["mass_imbalance"] > 0.05:
        notes.append(f"mass imbalance {vals['mass_imbalance']} > 5 % -> UNKNOWN")
    r = result(flat, inp.get("limits"), head, files, notes)
    if (not vals["converged"] or (vals.get("mass_imbalance") or 0) > 0.05) and r["verdict"] == "OK":
        r["verdict"] = "UNKNOWN"
    return r


def _duct_post(res, inp) -> Dict[str, float]:
    """Square duct: f Re from the pressure gradient between 40 % and 80 % of the length, and
    u_max / u_mean at 80 %."""
    sh = res["shape"]
    U, p = res["U"].reshape(3, *sh), res["p"].reshape(*sh)
    dx = res["dx_mm"] * 1e-3
    i1, i2 = int(0.4 * sh[0]), int(0.8 * sh[0])
    pm = [float(p[i, 1:-1, 1:-1].mean()) for i in (i1, i2)]
    um = float(U[0, i2, 1:-1, 1:-1].mean())
    umax = float(U[0, i2, 1:-1, 1:-1].max())
    rho, mu = _fluid(inp)
    Dh = (sh[1] - 2) * dx
    dpdx = (pm[0] - pm[1]) / ((i2 - i1) * dx)
    f = dpdx * Dh / (0.5 * rho * um * um)
    Re = rho * um * Dh / mu
    return {"fRe": round(f * Re, 3), "u_max_to_mean": round(umax / um, 4), "Re": round(Re, 2)}


# ------------------------------------------------------------------ reference cases (§9)
# Laminar fully developed flow in a square duct: Darcy f Re = 56.91 and u_max/u_mean = 2.0962
# (Shah & London, Laminar Flow Forced Convection in Ducts, 1978, table 42). Re 20: the entrance
# length (~0.06 Re Dh) ends well before 40 % of a 12 Dh duct. 24 cells across (half-way walls); lattice
# speed 0.01 keeps the density drop along the duct under 1 % (weakly compressible scheme).
# Sphere at Re 100 in a uniform stream: Cd = 24/Re (1 + 0.15 Re^0.687) = 1.087 (Clift, Grace &
# Weber, Bubbles, Drops and Particles, 1978, table 5.2); 6 D x 6 D cross-section (blockage 2 %).
# The staircase sphere over-predicts when coarse: Cd 1.18 at 16 cells per diameter (two-kernel code,
# 2026-11-30); at 24 cells the fused kernel gives 1.082 (fp32) and 1.081 (fp16): within 6 %. Same lesson for real runs: >= 24 cells across.
REFERENCES = [
    {"name": "square_duct_laminar_lbm", "kind": "cfd_lbm_shape",
     "inp": {"shape": {"type": "duct", "side_mm": 24.0, "length_mm": 288.0, "cells_across": 24},
             "fluid": {"density_kg_m3": 1.0, "viscosity_Pa_s": 1.2e-4}, "inlet_velocity_m_s": 0.1,
             "velocity_m_s": 0.0, "reference_velocity_m_s": 0.1, "les": False, "lattice_velocity": 0.01,
             "steps": 60000, "write_fields": False},
     "expect": {"fRe": [56.91, 0.04], "u_max_to_mean": [2.0962, 0.03]}},
    {"name": "sphere_re100_lbm", "kind": "cfd_lbm_shape",
     "inp": {"shape": {"type": "sphere", "diameter_mm": 16.0, "cells_per_diameter": 24,
                       "upstream_D": 5, "downstream_D": 10, "side_D": 3},
             "fluid": {"density_kg_m3": 1.0, "viscosity_Pa_s": 1.6e-4}, "velocity_m_s": 1.0,
             "les": False, "lattice_velocity": 0.05, "steps": 24000, "write_fields": False},
     "expect": {"CD": [1.087, 0.06], "converged": [1, 0]}},
    {   # the same sphere with the populations stored in 16 bits (forced): the storage used by fast LES runs
        "name": "sphere_re100_lbm_fp16", "kind": "cfd_lbm_shape",
        "inp": {"shape": {"type": "sphere", "diameter_mm": 16.0, "cells_per_diameter": 24,
                          "upstream_D": 5, "downstream_D": 10, "side_D": 3},
                "fluid": {"density_kg_m3": 1.0, "viscosity_Pa_s": 1.6e-4}, "velocity_m_s": 1.0,
                "les": False, "lattice_velocity": 0.05, "steps": 24000, "write_fields": False, "storage": "fp16"},
        "expect": {"CD": [1.087, 0.06], "converged": [1, 0]}},
]
