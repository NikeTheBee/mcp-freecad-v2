"""3D inspector of the open document: one self-contained HTML page (Three.js from a pinned CDN).

What the page offers:
- exploded view (slider);
- solid, X-ray and ghost rendering;
- section plane along X, Y or Z;
- part names (none / bought only / all);
- reference objects (`Source == "ref"`, e.g. a gear shown extended) on a toggle;
- a sheet per part: size, centre, mass, minimum clearance to the nearest neighbour, catalogue note.

Where the data comes from:
- groups: the part's DocumentObjectGroup / App::Part, else its Source (make / buy / ref);
- masses: an optional CSV (label;mass_g, the project's mass sheet), else a `Masse_g` property;
- catalogue notes: an optional `Catalogue` string property on the object (the verified online size).

The page embeds the meshes (float32 / uint16|32, base64) and stays under MAX_BYTES by coarsening the
tessellation. It loads nothing but three.js and Google Fonts and holds no personal data.
"""
from __future__ import annotations

import base64
import csv
import html
import json
import time
from array import array
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import project_dir, safe_out_path, safe_under

TEMPLATE = Path(__file__).with_name("viewer_template.html")
MAX_BYTES = 15_000_000
CLEAR_RANGE_MM = 4.0       # neighbours farther than this are not measured
CLEAR_BUDGET_S = 90.0      # wall time for all clearance measurements
SOURCE_GROUP = {"make": "Fabriquées", "buy": "Achetées", "ref": "Références"}


def _doc():
    import FreeCAD
    doc = FreeCAD.ActiveDocument
    if doc is None:
        raise ValueError("no open document: open or create one first")
    return doc


def _parts(doc, targets: Optional[List[str]]) -> list:
    if targets:
        objs = []
        for name in targets:
            o = doc.getObject(name) or next(iter(doc.getObjectsByLabel(name)), None)
            if o is None:
                raise ValueError(f"no object named {name!r}")
            objs.append(o)
    else:
        objs = [o for o in doc.Objects if hasattr(o, "Shape") and getattr(o, "Visibility", True)]
    out = []
    for o in objs:
        sh = getattr(o, "Shape", None)
        if sh is None or not hasattr(sh, "Solids") or sh.isNull() or not sh.Solids:
            continue
        # a body's features or a feature used by another solid would show twice: keep leaves
        if not targets and any(p.TypeId.startswith(("PartDesign::Body", "Part::Boolean", "Part::Multi"))
                               or (hasattr(p, "Shape") and p.TypeId.startswith("Part::") and p.TypeId != "Part::Feature")
                               for p in o.InList):
            continue
        out.append(o)
    if not out:
        raise ValueError("no solid to show")
    return out


def _source(o) -> str:
    s = str(getattr(o, "Source", "") or "").lower()
    return s if s in SOURCE_GROUP else "make"


def _group(o) -> str:
    for p in o.InList:
        if p.TypeId in ("App::DocumentObjectGroup", "App::Part"):
            return p.Label
    return SOURCE_GROUP[_source(o)]


def _masses(csv_path: Optional[str]) -> Dict[str, float]:
    if not csv_path:
        return {}
    p = safe_under(project_dir(), csv_path)
    out: Dict[str, float] = {}
    with p.open(encoding="utf-8") as f:
        for row in csv.reader(f, delimiter=";"):
            if len(row) >= 2:
                try:
                    out[row[0]] = float(str(row[1]).replace(",", "."))
                except ValueError:
                    pass
    return out


def _mesh(shape, tol: float):
    pts, tris = shape.tessellate(tol)
    fa = array("f", [c for p in pts for c in (p.x, p.y, p.z)])
    ia = array("I" if len(pts) > 65535 else "H", [i for t in tris for i in t])
    return (base64.b64encode(fa.tobytes()).decode("ascii"), base64.b64encode(ia.tobytes()).decode("ascii"),
            ia.typecode, len(tris))


def _clearances(objs: list) -> Dict[str, tuple]:
    """Minimum distance of every non-structural part to its nearest neighbour (0 = in contact)."""
    import FreeCAD
    t0 = time.time()
    out: Dict[str, tuple] = {}
    solid = [o for o in objs if _source(o) != "ref"]
    for a in solid:
        if _source(a) != "buy" and a.Shape.BoundBox.DiagonalLength > 300:
            continue                               # big structure: its neighbours report the fit
        if time.time() - t0 > CLEAR_BUDGET_S:
            break
        bb = FreeCAD.BoundBox(a.Shape.BoundBox)
        bb.enlarge(CLEAR_RANGE_MM)
        best = None
        for b in solid:
            if b is a or not bb.intersect(b.Shape.BoundBox):
                continue
            try:
                d = a.Shape.distToShape(b.Shape)[0]
            except Exception:  # noqa: BLE001 - one odd pair must not stop the page
                continue
            if best is None or d < best[0]:
                best = (round(d, 2), b.Label)
        if best is not None and best[0] <= CLEAR_RANGE_MM:
            out[a.Name] = best
    return out


def build(targets: Optional[List[str]] = None, path: Optional[str] = None, masses_csv: Optional[str] = None,
          overwrite: bool = False, clearance: bool = True) -> Dict[str, Any]:
    doc = _doc()
    objs = _parts(doc, targets)
    masses = _masses(masses_csv)
    clear = _clearances(objs) if clearance else {}
    diag = max(o.Shape.BoundBox.DiagonalLength for o in objs)
    page = TEMPLATE.read_text(encoding="utf-8")
    tol_scale = 1.0
    for _ in range(6):
        parts, tris = [], 0
        for o in objs:
            sh = o.Shape
            tol = max(0.05, sh.BoundBox.DiagonalLength / 600.0, diag / 4000.0) * tol_scale
            p64, i64, it, nt = _mesh(sh, tol)
            tris += nt
            ob = sh.optimalBoundingBox()
            try:
                c = sh.CenterOfMass
            except Exception:  # noqa: BLE001 - compounds of solids have no single centre
                c = ob.Center
            m = masses.get(o.Label)
            if m is None and hasattr(o, "Masse_g"):
                m = float(o.Masse_g)
            cl = clear.get(o.Name)
            parts.append({"n": o.Name, "l": o.Label, "s": _source(o), "g": _group(o),
                          "d": [round(ob.XLength, 1), round(ob.YLength, 1), round(ob.ZLength, 1)],
                          "c": [round(c.x, 1), round(c.y, 1), round(c.z, 1)], "m": m,
                          "cl": cl[0] if cl else None, "nb": cl[1] if cl else None,
                          "cat": str(getattr(o, "Catalogue", "") or "") or None,
                          "p": p64, "i": i64, "it": it})
        data = {"doc": doc.Label, "generated": time.strftime("%Y-%m-%d %H:%M"), "parts": parts}
        blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        out = page.replace("__TITLE__", html.escape(f"Inspecteur {doc.Label}")).replace("__DATA__", blob)
        if len(out.encode("utf-8")) <= MAX_BYTES:
            break
        tol_scale *= 2.0
    else:
        raise ValueError("the model is too heavy for one page even with a coarse mesh: pass targets")
    default = path is None
    dest = safe_out_path(path or (project_dir() / "viewer" / f"{doc.Name}_inspecteur.html"), [".html"],
                         overwrite=overwrite or default)
    dest.write_text(out, encoding="utf-8")
    return {"path": str(dest), "parts": len(parts), "bought": sum(p["s"] == "buy" for p in parts),
            "triangles": tris, "bytes": dest.stat().st_size, "clearances": len(clear),
            "tight": sorted((v[0], k, v[1]) for k, v in clear.items() if 0 < v[0] < 0.6)}


def summary(r: Dict[str, Any]) -> str:
    tight = "; ".join(f"{n} {d} mm from {nb}" for d, n, nb in r["tight"][:8]) or "none"
    return (f"OK inspector {r['path']}: {r['parts']} parts ({r['bought']} bought), {r['triangles']} triangles, "
            f"{r['bytes'] / 1e6:.1f} MB; clearances measured on {r['clearances']} parts, tight (< 0.6 mm): {tight}. "
            "Open it in a browser (needs the jsDelivr CDN for three.js).")
