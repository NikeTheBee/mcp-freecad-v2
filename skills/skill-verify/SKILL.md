# skill-verify

**Load when:** you need to confirm produced geometry is sound before continuing, gate an STL export, check an assembly for overlaps, save a checkpoint / roll back, recover after a crash, or read/update project memory. These are the home-grown robustness layers (cahier des charges §7).

## Use the `freecad-layers` MCP tools first
| Tool | Does |
|---|---|
| `project_status` | memory + contract + recovery copies + open documents (session start) |
| `project_init(name, intent)` | create a NEW project (own memory, contract, checkpoints); never overwrites |
| `project_switch(name)` | reopen a project (`default` = the original one) |
| `recipe(save/list/show)` | keep a verified design (refused unless the contract is OK) / reuse its steps |
| `require(target, kind, params)` | record a user requirement (bbox, holes, hole_at, volume, mass, solids, min_wall, no_interference, valid); unknown or malformed params are refused. The user changed it: `replaces="S3"` swaps it; `kind="remove", replaces="S3"` deletes it |
| `check(target)` | geometry verdict + the target's requirements; autosaves when all OK. Check the **Body**, not one of its steps (a step is said so; export/printability/FEM/plans refuse a step). A feature after the Tip or suppressed is FAIL. For a sketch: DoF, open wires, loops that cross (figure-8, overlap) |
| `analyze(target)` | holes (Ø, position, through/blind, depth, axis), min wall estimate. A counterbore or a stepped bore is one bore per diameter (coaxial): give `diameter` in a `holes` requirement |
| `check_assembly([...])`, `printability(target)` | overlaps between parts; FDM checks |
| `export(target, format, path)` | STL/3MF/STEP/BREP/IGES, only when `check` is OK; the file is read back and compared with the solid (volume, size, position, closed mesh) |
| `fem_static(target, fixed, loads, material)` | CalculiX stress analysis: displacement, von Mises, safety factor (see `skill-fem`) |
| `render_views(targets, views)` | shaded front/top/right/iso picture, headless - on request or at a milestone only; not a measurement |
| `render_views(targets, page=True, masses_csv?)` | one HTML page with the whole assembly in Three.js: exploded view, X-ray, ghost, section, part names, references toggle, and per part its size, mass, catalogue note (`Catalogue` property) and min clearance to the nearest neighbour (0 = in contact, < 0.6 mm flagged). For the user to SEE fits; `check_assembly` stays the proof |
| `record_step(feature, ftype, params, decision)` | memory + autosave after a validated step (refused if the part is broken) |
| `checkpoint(save/restore/list)`, `recover(list/open)` | rollback; reopen after a crash |
| `bill_of_materials`, `drawing_sheet`, `pd_hole` | see `skill-bom`, `skill-techdraw`, `skill-partdesign` |

The Python API below is the same code, for use inside `execute_python` when a tool is missing.

## Python API
Python package at `server/freecad_layers/` (tracked, first-party). Import it inside FreeCAD / the MCP server's `execute_python`:
```python
import sys; sys.path.insert(0, r"<repo>\server")
from freecad_layers import state, verify, checkpoint, recovery
```
Paths resolve to `<repo>/project_state`, `<repo>/checkpoints`, `<repo>/recovery` (override with the `MCP_FREECAD_PROJECT_DIR` env var).

## verify - deterministic verdicts (§7.2)
The code decides, not you. Three outcomes:
- `OK`: every check ran, none found a problem.
- `FAIL`: a problem was found: **fix it before continuing**.
- `UNKNOWN`: a check could not run: treat as **not verified**, never as OK.
```python
verify.verdict("Box")   # "OK Box: valid=True solids=1 closed=True V=6000 bbox=10x20x30"
verify.check("Box")     # dict: status, ok, issues[], unchecked[], volume, bbox,
                        #       center_of_mass, faces, edges, vertexes, solids, closed
verify.watertight("Box")                     # bool - GATE THIS before any STL export
verify.check_assembly(["Base", "Arm", "Pin"])  # overlaps between separate parts (mm3)
verify.verdict("Sketch", expect_solid=False)   # sketches/wires: "no solid" is expected
```
Checks: recompute state of the object **and its dependencies** (a failed recompute keeps the last
good shape - that is reported, not passed), shape validity, solid present, closed shells,
inverted/degenerate volume, OCCT self-intersection per solid, one solid per PartDesign result,
and overlap volume between solids. Touching parts (shared faces) are not an overlap.

**Compare the measurements with what the user asked** (bbox, volume, centre of mass): a valid
solid can still be the wrong part.

## checkpoint - named saves + rollback (§7.3)
```python
checkpoint.save("before_fins", note="clean body+nose", doc=FreeCAD.ActiveDocument)
checkpoint.list_checkpoints()                         # [{name, file, at, note, ...}]
checkpoint.restore("before_fins")                     # reloads FROM DISK, returns the doc
checkpoint.restore("before_fins", replace_active=True)  # true rollback: the open doc it was
                                                        # taken from is saved to recovery/, closed
```
Different names never share a file; re-saving the same name replaces that checkpoint.

## recovery - never lose work
```python
recovery.autosave()            # after each validated step (keeps the 5 newest per document)
recovery.list_recovery()       # newest first
recovery.open_latest("MyDoc")  # after a crash: reopen the last autosaved copy
```

## state - project memory (§7.1)
Read at session start; update **after each validated step** (never before).
```python
print(state.summary())                       # compact digest to read at session start
state.init_project("quad450", intent="...")  # once, at project creation
state.record_feature("Arm", "Part::Box", {"length": 200})  # after a validated step
state.set_parameter("wheelbase", 450); state.add_constraint("foldable arms")
state.add_decision("450mm wheelbase chosen for 10in props")
```

## Standard loop (token-minimal)
1. `state.summary()` at session start (and `recovery.summary()` if FreeCAD restarted).
2. Build a feature. 3. `verify.verdict(obj)`: `OK` only; `FAIL`/`UNKNOWN` -> fix or ask.
4. `state.record_feature(...)` + `recovery.autosave()`. 5. `checkpoint.save(...)` before the next risky step.

Runnable examples: `tests/layers_test.py`, `tests/verify_test.py` (the traps that used to pass).
