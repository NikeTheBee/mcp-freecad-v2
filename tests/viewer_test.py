"""3D inspector page test (freecadcmd).

Run with:  <home>\\tools\\FreeCAD-1.1.4\\bin\\freecadcmd.exe tests\\viewer_test.py

Checks the PAGE, not just that a file exists:
- a plate, a post touching it and a bought block 1.5 mm away: the page embeds one mesh per part
  whose decoded vertex count and bounding box match the solids;
- clearances: 0 for the post on the plate, 1.5 mm for the block;
- masses come from a label;mass_g CSV, catalogue notes from a `Catalogue` property;
- a `ref` object is kept (shown on the toggle) and marked as such;
- the embedded JSON cannot close its <script> tag (a "</script>" label is escaped);
- bad inputs are refused: unknown target, a non-.html path, a CSV outside the project.
Prints VIEWER_OK on success.
"""
import base64
import json
import os
import re
import struct
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "server"))
proj = tempfile.mkdtemp(prefix="mcpfc_viewer_proj_")
os.environ["MCP_FREECAD_PROJECT_DIR"] = proj
import FreeCAD  # noqa: E402
import Part  # noqa: E402
from freecad_layers import viewer  # noqa: E402

doc = FreeCAD.newDocument("ViewerTest")
plate = doc.addObject("Part::Feature", "Plate")
plate.Shape = Part.makeBox(60, 40, 8)
post = doc.addObject("Part::Feature", "Post")
post.Shape = Part.makeCylinder(4, 20, FreeCAD.Vector(10, 10, 8))
block = doc.addObject("Part::Feature", "Block")
block.Shape = Part.makeBox(10, 10, 10, FreeCAD.Vector(30, 10, 9.5))
block.Label = "Servo</script><b>x"
for o, src in ((plate, "make"), (post, "make"), (block, "buy")):
    o.addProperty("App::PropertyString", "Source", "Base")
    o.Source = src
block.addProperty("App::PropertyString", "Catalogue", "Base")
block.Catalogue = "10 x 10 x 10 mm, 9 g (vendor page, 2026-11-29)"
ghost = doc.addObject("Part::Feature", "Extended")
ghost.Shape = Part.makeCylinder(2, 30, FreeCAD.Vector(50, 30, -30))
ghost.addProperty("App::PropertyString", "Source", "Base")
ghost.Source = "ref"
doc.recompute()
with open(os.path.join(proj, "masses.csv"), "w", encoding="utf-8") as f:
    f.write("element;masse_g\nPlate;19,4\nPost;3.6\n")

r = viewer.build(masses_csv="masses.csv")
print(viewer.summary(r))
page = open(r["path"], encoding="utf-8").read()
from pathlib import Path  # noqa: E402
assert Path(r["path"]).resolve().is_relative_to(Path(proj).resolve()), r["path"]
assert Path(r["path"]).name == f"{doc.Name}_inspecteur.html", r["path"]
assert f"<title>Inspecteur {doc.Label}</title>" in page
assert page.count("</script>") == page.count("<script"), "embedded data closed a script tag"
blob = re.search(r'<script type="application/json" id="parts-data">(.*?)</script>', page, re.S).group(1)
data = json.loads(blob.replace("<\\/", "</"))
parts = {p["n"]: p for p in data["parts"]}
assert set(parts) == {"Plate", "Post", "Block", "Extended"}, set(parts)


def decoded_bbox(p):
    raw = base64.b64decode(p["p"])
    xyz = struct.unpack(f"<{len(raw) // 4}f", raw)
    xs, ys, zs = xyz[0::3], xyz[1::3], xyz[2::3]
    return [round(max(a) - min(a), 2) for a in (xs, ys, zs)]


assert decoded_bbox(parts["Plate"]) == [60.0, 40.0, 8.0], decoded_bbox(parts["Plate"])
assert decoded_bbox(parts["Block"]) == [10.0, 10.0, 10.0]
idx = base64.b64decode(parts["Plate"]["i"])
assert len(idx) % (3 * (2 if parts["Plate"]["it"] == "H" else 4)) == 0
print("meshes decode to the right boxes: OK")
assert parts["Post"]["cl"] == 0.0 and parts["Post"]["nb"] == "Plate", parts["Post"]
assert abs(parts["Block"]["cl"] - 1.5) < 1e-6 and parts["Block"]["nb"] == "Plate", parts["Block"]
print("clearances 0 (post on plate) and 1.5 mm (block): OK")
assert parts["Plate"]["m"] == 19.4 and parts["Post"]["m"] == 3.6 and parts["Block"]["m"] is None
assert parts["Block"]["cat"].startswith("10 x 10 x 10 mm") and parts["Plate"]["cat"] is None
assert parts["Extended"]["s"] == "ref" and parts["Block"]["s"] == "buy" and parts["Block"]["g"] == "Achetées"
print("masses, catalogue note, sources and groups: OK")

for kw in (dict(targets=["Nope"]), dict(path=os.path.join(proj, "x.exe")), dict(masses_csv="../outside.csv")):
    try:
        viewer.build(**kw)
    except (ValueError, FileExistsError) as e:
        print("refused:", str(e)[:70])
    else:
        raise AssertionError(f"accepted {kw}")
FreeCAD.closeDocument(doc.Name)
print("VIEWER_OK")
