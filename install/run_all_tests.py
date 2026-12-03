"""Run all MCP FREECAD verification tests and report (Phase 5 reproducibility).

Usage (system Python):  py -3.13 install/run_all_tests.py

- The graft/layer tests run standalone under freecadcmd.
- The end-to-end tests (launcher, socket smoke, MCP loop) run with the bridge
  venv on an ISOLATED FreeCAD (port 23499, private home): they never touch the
  live localhost:23456 instance.
- A test that prints "<PREFIX>_SKIP" validated nothing: it is reported as
  SKIP, never counted as a pass.

Exit code 0 iff every test that ran passed.
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
TESTS = REPO / "tests"


def _script(name: str) -> Path:
    """Tests live in tests/; the install-time checks (cyber_scan, security_scan, sbom) here."""
    t = TESTS / name
    return t if t.is_file() else HERE / name


def resolve_freecadcmd() -> str:
    """env override -> PATH -> known fallback. Survives a FreeCAD path change."""
    return (os.environ.get("FREECAD_MCP_FREECAD_BIN")
            or shutil.which("freecadcmd") or shutil.which("FreeCADCmd")
            or r"A:\FreeCAD\bin\freecadcmd.exe")


FREECADCMD = resolve_freecadcmd()

# (script, success sentinel) - run under the system Python, no FreeCAD needed
PURE_TESTS = [
    ("security_scan.py", "SECURITY_SCAN_OK"),
    # structural cyber gate: the rules every adapter and the pinned supply chain must obey
    ("cyber_scan.py", "CYBER_SCAN_OK"),
    # the bill of materials is generated from the lock files: running it keeps them
    # parseable and keeps the SBOM a real capability rather than a script nobody calls
    ("sbom.py", "SBOM_OK"),
    # any MCP client: generated configs readable and merged; a bare client sees tools,
    # skills as tool / resources / prompt
    ("mcp_clients_test.py", "MCP_CLIENTS_TEST_OK"),
    ("universal_mcp_test.py", "UNIVERSAL_MCP_OK"),
    # hardware scan only with consent; downloads and the CPU/GPU profile follow it
    ("hw_scan_test.py", "HWSCAN_TEST_OK"),
    ("compute_test.py", "COMPUTE_OK"),
    # duration estimates learned from the measured runs; estimate_only launches nothing
    ("estimate_test.py", "ESTIMATE_OK"),
    # nothing downloaded twice: copies already on any drive found first
    ("dedupe_test.py", "DEDUPE_TEST_OK"),
    ("state_test.py", "STATE_OK"),
    ("projects_test.py", "PROJECTS_OK"),
    ("optimize_test.py", "OPTIMIZE_OK"),
    ("study_test.py", "STUDY_OK"),
    ("preflight_test.py", "PREFLIGHT_OK"),
    # reference cases of the fast workshop adapters; REFCASES_SKIP without the workshop
    ("refcases_test.py", "REFCASES_OK"),
]

# (script, success sentinel) - run under freecadcmd
# Graft tests need the third-party workbench clones under addons/. Set
# MCPFC_SKIP_GRAFTS=1 (e.g. in CI with only bundled FreeCAD) to skip them.
GRAFT_TESTS = [
    ("rocket_graft_test.py", "ROCKET_GRAFT_OK"),
    ("drone_graft_test.py", "DRONE_GRAFT_OK"),
    ("robotics_urdf_test.py", "ROBOTICS_URDF_OK"),
]
CORE_TESTS = [
    ("partdesign_test.py", "PARTDESIGN_OK"),
    ("stdparts_test.py", "STDPARTS_OK"),
    ("dfm_test.py", "DFM_OK"),
    ("partdesign_dressup_test.py", "DRESSUP_OK"),
    ("partdesign_ops_test.py", "PD_OPS_OK"),
    ("spreadsheet_variants_test.py", "SPREADSHEET_OK"),
    ("parametric_ops_test.py", "PARAMETRIC_OPS_OK"),
    ("tolerances_test.py", "TOLERANCES_OK"),
    ("mesh_repair_test.py", "MESH_REPAIR_OK"),
    ("urdf_package_test.py", "URDF_PACKAGE_OK"),
    ("urdf_control_test.py", "URDF_CONTROL_OK"),
    ("rocket_cp_test.py", "ROCKET_CP_OK"),
    ("drone_aero_test.py", "DRONE_AERO_OK"),
    ("layers_test.py", "LAYERS_TEST_OK"),
    ("verify_test.py", "VERIFY_OK"),
    ("analysis_test.py", "ANALYSIS_OK"),
    ("spec_test.py", "SPEC_OK"),
    ("techdraw_test.py", "TECHDRAW_OK"),
    ("render_test.py", "RENDER_OK"),
    ("viewer_test.py", "VIEWER_OK"),
    ("kinematics_test.py", "KINEMATICS_OK"),
    ("bom_test.py", "BOM_OK"),
    ("print3d_test.py", "PRINT3D_OK"),
    ("exchange_test.py", "EXCHANGE_OK"),
    ("fem_test.py", "FEM_OK"),
    ("memory_recovery_test.py", "MEMORY_RECOVERY_OK"),
    ("../examples/resume_between_sessions.py", "RESUME_DEMO_OK"),
    ("assembly_test.py", "ASSEMBLY_OK"),
    ("gear_test.py", "GEAR_OK"),
    ("base_ops_direct_test.py", "BASE_OPS_OK"),
    ("mesh_io_test.py", "MESH_IO_OK"),
    ("assembly_ops_test.py", "ASSEMBLY_OPS_OK"),
]
FREECAD_TESTS = (CORE_TESTS if os.environ.get("MCPFC_SKIP_GRAFTS")
                 else GRAFT_TESTS + CORE_TESTS)

# (script, sentinel) - run with the bridge venv Python on an isolated instance
LIVE_TESTS = [
    ("launcher_test.py", "LAUNCHER_OK"),
    ("phase1_smoke_test.py", "PHASE1_OK"),
    ("mcp_loop_test.py", "MCP_LOOP_OK"),
    ("layers_mcp_test.py", "LAYERS_MCP_OK"),
    # what ANY MCP client pays at session start (both servers), kept under its budget
    ("tool_budget.py", "TOOL_BUDGET_OK"),
    ("base_fixes_test.py", "BASE_FIXES_OK"),
    ("base_exactness_test.py", "BASE_EXACT_OK"),
    ("scenario_test.py", "SCENARIO_OK"),
    ("atelier_test.py", "ATELIER_OK"),        # workshop loop; ATELIER_SKIP if not installed
    ("handover_test.py", "HANDOVER_OK"),      # FreeCAD upgrade; HANDOVER_SKIP with one install
]
VENV_PY = (Path.home() / ".freecad-mcp" / "venv"
           / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))

_SKIP_LINE = re.compile(r"^[A-Z0-9_]+_SKIP\b.*$", re.MULTILINE)


# Every test of a run gets one temp dir, removed at the end: the tests' mkdtemp()
# folders, FreeCAD's own (a Gmsh mesh folder per FEM solve) and the isolated
# instance's home piled up in the user's temp dir at each run -- 2,000 folders,
# 3.8 GB in a week, until the C: drive was full.
_RUN_TMP = None


# the reference cases run every fast adapter through the real runner (Renode, VSPAERO, pyCycle...):
# several minutes on their own, more while the machine is busy
_SLOW = {"refcases_test.py": 900}


def _run(cmd, env=None) -> tuple[bool, str]:
    limit = max([v for k, v in _SLOW.items() if any(str(c).endswith(k) for c in cmd)] or [300])
    try:
        env = dict(os.environ if env is None else env)
        if _RUN_TMP is not None:
            env.update(TMP=str(_RUN_TMP), TEMP=str(_RUN_TMP), TMPDIR=str(_RUN_TMP))
        # freecadcmd writes in the ANSI code page whatever PYTHONUTF8 says; a strict
        # decode lost the WHOLE output on the first "Ø" (sentinels are ASCII).
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=limit, env=env)
        return p.returncode == 0, (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # noqa: BLE001
        return False, f"<runner error: {e}>"


def _record(results, name: str, ok: bool, out: str, sentinel: str) -> None:
    """PASS only on exit 0 + sentinel; an explicit *_SKIP line is a SKIP."""
    skip = _SKIP_LINE.search(out)
    if ok and sentinel in out:
        status = "PASS"
    elif ok and skip:
        status = "SKIP"
    else:
        status = "FAIL"
    results.append((name, status))
    print(f"[{status}] {name}")
    if status == "SKIP":
        print("    " + skip.group(0))
    elif status == "FAIL":
        print("    " + out.strip().replace("\n", "\n    ")[-1200:])


def _skip(results, name: str, why: str) -> None:
    results.append((name, "SKIP"))
    print(f"[SKIP] {name} ({why})")


def main() -> int:
    global _RUN_TMP
    _RUN_TMP = Path(tempfile.mkdtemp(prefix="mcpfc_run_"))
    try:
        return _main()
    finally:
        for _ in range(5):      # a FreeCAD that is still exiting holds its cache files
            _rmtree(_RUN_TMP)
            if not _RUN_TMP.exists():
                break
            time.sleep(1.0)


def _rmtree(path: Path) -> None:
    """rmtree that also removes read-only files (FreeCAD copies the TechDraw template
    into its cache read-only: a plain rmtree left the folder on Windows)."""
    def force(func, p, *_):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=force)
    else:
        shutil.rmtree(path, onerror=force)


def _main() -> int:
    results = []

    # Pure-Python tests (no FreeCAD needed) - also run in CI.
    for script, sentinel in PURE_TESTS:
        ok, out = _run([sys.executable, str(_script(script))])
        _record(results, script, ok, out, sentinel)

    if not Path(FREECADCMD).exists():
        print(f"!! freecadcmd not found at {FREECADCMD} "
              f"(set FREECAD_MCP_FREECAD_BIN)")
        return 2

    for script, sentinel in FREECAD_TESTS:
        ok, out = _run([FREECADCMD, str(_script(script))])
        _record(results, script, ok, out, sentinel)

    # End-to-end tests: launcher -> isolated FreeCAD (test port, private home)
    # -> upstream bridge. Need the bridge venv (install/bootstrap.py); they
    # never touch the live :23456 instance.
    for script, sentinel in LIVE_TESTS:
        if os.environ.get("MCPFC_SKIP_GRAFTS"):
            _skip(results, script, "CI: no Windows FreeCAD install")
        elif not VENV_PY.exists():
            _skip(results, script, f"bridge venv missing at {VENV_PY} - run install/bootstrap.py")
        else:
            env = dict(os.environ, FREECAD_MCP_FREECAD_BIN=FREECADCMD)
            ok, out = _run([str(VENV_PY), str(_script(script))], env=env)
            _record(results, script, ok, out, sentinel)

    failed = [n for n, s in results if s == "FAIL"]
    skipped = [n for n, s in results if s == "SKIP"]
    passed = len(results) - len(failed) - len(skipped)
    print(f"\n{passed} passed, {len(skipped)} skipped, {len(failed)} failed "
          f"(of {len(results)})"
          + (f"; SKIPPED: {', '.join(skipped)}" if skipped else "")
          + (f"; FAILED: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
