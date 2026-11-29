"""Reference cases of the fast workshop adapters, through the real runner.

A kind only runs once its reference cases pass (FEUILLE_DE_ROUTE_ATELIER.md §3.7). Those checks
normally happen at install time or on first use; this test keeps the fast ones in the suite, so a
change to the solvers, to the lock or to the runner is caught here rather than in a design run.

Covered: `aeroelastic` (flutter, divergence, gust, fin flutter, AIC), `pogo` (feedline, closed
loop, accumulator), `draw` (image and SVG tracing), `structure`
(composite laminates and crack growth), `mdo` (coupled disciplines, optimisation,
experiments), `traj` (dymos), `cycle` (pyCycle), `vsp` (OpenVSP and VSPAERO), `pcb` (traces,
vias, impedance, ERC, harness), `mecha` (sensors, Kalman, DC motor) `ai` (networks, RL, ONNX) and `sil` (STM32 firmware in Renode on the MuJoCo robot). All of them answer in seconds. The heavy
adapters (space, gazebo, sitl, cfd, foam...) stay out of the suite on purpose: the installer runs
their reference cases, and `tools_status()` reruns any that went stale.

Goes through `atelier.runner.validate` (server/atelier), so the subprocess launch, the environment, the
network guard and the validation store are all exercised.

Needs the workshop installed (MCPFC_HOME or ~/.freecad-mcp/atelier_home), otherwise prints
REFCASES_SKIP. Sentinel: REFCASES_OK
"""
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# `server/` is not a package: import `atelier` from it, like every other test. A top-level
# `server` name could resolve to an unrelated server.py in site-packages.
sys.path.insert(0, str(REPO / "server"))

# (adapter, environment); an adapter whose environment or tool is missing is skipped, not failed
ADAPTERS = (("aeroelastic", "sim"), ("pogo", "sim"), ("draw", "sim"), ("structure", "sim"),
            ("mdo", "opt"), ("traj", "opt"), ("cycle", "opt"), ("vsp", "aero"),
            ("pcb", "elec"), ("mecha", "sim"), ("ai", "ai"), ("sil", "robot"))


def _home() -> str | None:
    h = os.environ.get("MCPFC_HOME")
    if h:
        return h
    try:
        return (Path.home() / ".freecad-mcp" / "atelier_home").read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _no_top_level_server_imports() -> list:
    """`server/` has no __init__.py: `import server...` resolves to whatever `server` comes first on
    sys.path (an unrelated site-packages/server.py did, on one machine). Our code imports from inside
    it (`atelier`, `freecad_layers`...). The vendored base (server/freecad-mcp) has its own layout."""
    import re
    pat = re.compile(r"^\s*(from\s+server(\.|\s)|import\s+server(\.|\s|$))", re.M)
    bad = []
    for d in ("server", "tests", "install"):
        for f in (REPO / d).rglob("*.py"):
            if "freecad-mcp" in f.parts:
                continue
            if pat.search(f.read_text(encoding="utf-8", errors="replace")):
                bad.append(str(f.relative_to(REPO)))
    return bad


def main() -> int:
    bad = _no_top_level_server_imports()
    if bad:
        print("REFCASES_FAIL top-level `server` imports (use the package inside server/):", bad)
        return 1
    home = _home()
    if not home or not Path(home).is_dir():
        print("REFCASES_SIM_SKIP workshop not installed (no MCPFC_HOME): "
              "run install\\install.ps1 -Packs socle")
        return 0
    os.environ.setdefault("MCPFC_HOME", home)
    from atelier import env_python
    from atelier.runner import validate

    todo = [(a, e) for a, e in ADAPTERS if env_python(e) is not None]
    if not todo:
        print("REFCASES_SKIP no workshop environment is installed")
        return 0
    for a, e in ADAPTERS:
        if (a, e) not in todo:
            print(f"[SKIP] {a}: the `{e}` environment is not installed")

    bad = []
    for adapter, env in todo:
        res = validate(adapter, env)
        cases = res.get("cases") or []
        failing = [c.get("name") for c in cases if not c.get("ok")]
        print(f"[{res.get('verdict')}] {adapter}: {res.get('summary', '')}")
        for c in cases:
            if not c.get("ok"):
                print(f"    FAIL {c.get('name')}: {c.get('error', '')}")
                for ch in c.get("checks") or []:
                    if not ch.get("ok"):
                        print(f"        {ch['key']}: got {ch['got']!r}, expected "
                              f"{ch['expected']!r} +/- {ch['rel_tol']}")
        if res.get("verdict") == "UNKNOWN" and "not installed" in str(res.get("summary", "")):
            print(f"    (its tool is not installed, so nothing was checked)")
            continue
        if res.get("verdict") != "OK" or failing or not cases:
            bad.append(adapter)
    if bad:
        print(f"!! reference cases failed: {', '.join(bad)}")
        return 1
    print("REFCASES_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
