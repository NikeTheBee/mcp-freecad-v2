# skill-cfd

**Load when:** flow through a duct, nozzle, manifold or channel (pressure drop, flow rate, velocity),
flow around a body or an airfoil (lift, drag, pressure), supersonic flow and shocks, a fluid heated
inside a channel. Fast airfoil polars stay in `skill-aero-sim` (NeuralFoil), and structural strength
in `skill-fem`.

## Use the tool, not hand-written scripts
Workshop `simulate(kind=..., target=..., params=...)`, adapter `server/adapters/cfd.py` (pixi env
`sim`; SU2 8.6 and Elmer from the `fluides` pack). Pass `limits` (`{"dp_Pa": {"max": 500}}`).
Without limits the verdict is UNKNOWN ("computed, nothing judged").

| kind | what | geometry |
|---|---|---|
| `cfd_su2` | SU2 on the solid. `domain="internal"`: the solid IS the fluid (duct air or water volume), needs `inlet` and `outlet` faces. `domain="external"`: the solid sits in a box (`farfield_upstream/downstream/side` in body lengths: 5/10/5) | `target` (STEP, mm) |
| `cfd_su2_shape` | SU2 on a built-in 2-D shape: `shape={"type": "channel"\|"ramp"\|"airfoil", ...}` | none |
| `flow_elmer` | Elmer, incompressible laminar flow inside the solid, plus heat if asked | `target` |
| `flow_elmer_shape` | Elmer on the built-in 2-D `channel` | none |

**Lengths are in mm** (geometry, shapes, probes, `ref_length_mm`, `ref_area_mm2`; `scale`=0.001
converts them to m). Everything else is SI: Pa, m/s, kg/m3, Pa s, K for SU2 temperatures, degC
for Elmer temperatures, W/m3, W/m2.

### Common params
- `solver` (SU2): `EULER`, `NAVIER_STOKES` (laminar), `RANS` (Spalart-Allmaras), `INC_EULER`,
  `INC_NAVIER_STOKES`, `INC_RANS`.
- Compressible: `mach`, `aoa_deg`, `sideslip_deg`, `p_inf_Pa` (101325), `T_inf_K` (288.15),
  `reynolds` (on `ref_length_mm`, needed for the viscous solvers), `gamma`, `R_J_kgK`.
  For an internal inlet, give `inlet_total_pressure_Pa`, `inlet_total_temperature_K` and
  `outlet_pressure_Pa`.
- Incompressible (SU2 `INC_*` and Elmer): `velocity_m_s` (freestream or mean inlet speed, along the
  inward normal), `fluid` = `"air"`, `"water"` or `{density_kg_m3, viscosity_Pa_s, conductivity_W_mK,
  cp_J_kgK}`. `outlet_pressure_Pa` (default 0): pressures are gauge.
- Faces (STEP): `inlet`, `outlet`, `symmetry`, `farfield`, `slip` = lists of `"FaceN"` or
  `xmin..zmax`. Every other face is a no-slip wall.
- Shapes:
  - `channel`: `length_mm`, `height_mm`, `cells_x`, `cells_y`. Markers `inlet`, `outlet`,
    `wall_bottom`, `wall_top`.
  - `ramp` (wedge): `angle_deg`, `upstream_mm`, `ramp_length_mm`, `height_mm`, `cells_y`. Markers
    `inlet`, `top`, `outlet`, `wall`, `ramp`.
  - `airfoil`: `naca` ("2412") or `coordinates` [[x, y], ...] (TE, upper, LE, lower), `chord_mm`,
    `farfield_chords` (30), `surface_cell_mm`. For RANS also `first_cell_mm`, `bl_ratio`,
    `bl_thickness_mm`. Markers `airfoil`, `farfield`.
- `roles` = `{marker: wall|slip|inlet|outlet|farfield|symmetry}` overrides a shape's defaults.
- `probes` = [[x, y(, z)], ...] in mm. Two probes also give `dp_probes_Pa` and, for incompressible
  flow, `fRe_probes`.
- Numerics: `mesh_size` (mm, STEP), `residual_orders` (4), `max_iter` (4000), `cfl`, `scheme`
  (`ROE` with a limiter for shocks, the default; `JST` for smooth subsonic flow), `threads` (8).
- Elmer heat: `heat_source_W_m3`, `temperatures` {marker: degC}, `heat_flux_W_m2` {marker: W/m2},
  `inlet_temperature_C`; `inlet_profile` = `"parabolic"` (built-in channel only); `nonlinear_tol`
  (1e-7).

### Main values
`CL`, `CD`, `CM` (SU2), `p_max_Pa`, `p_min_Pa`, `p_wall_max_Pa`, `p_wall_min_Pa`, `Cp_wall_max/min`,
`p_mean_<marker>_Pa`, `p_median_<marker>_Pa`, `p_ratio_median_<marker>` (p / p_inf, compressible),
`u_max_m_s`, `mach_max`, `mdot_kg_s` (per metre of span in 2-D), `mass_imbalance`, `dp_Pa` (mean
inlet minus mean outlet static pressure), `u_mean_<marker>_m_s`, `u_max_to_mean_<marker>`,
`Dh_<marker>_mm`, `fRe_probes` (Darcy f x Re on Dh: 96 between plates, 64 in a pipe, 56.9 in a square
duct when laminar and developed), probe `p/u/T_probeN`, `T_max_C`/`T_min_C` (Elmer),
`converged`, `residual_drop_orders`, `residual_drops`, `iterations`. Files: `flow.vtu` (or Elmer's
`result_t0001.vtu`), `surface_flow.csv`, `history.csv`, the case file and the solver log.

## Convergence (read it before any number)
- SU2: **every** rms residual must fall `residual_orders` from its peak. Otherwise the summary says
  `NOT CONVERGED` and the verdict is UNKNOWN, even if the limits pass. Fixes, in this order: raise
  `max_iter`, lower `cfl`, use `scheme="JST"` for subsonic flow, refine or smooth the mesh.
- Elmer: the nonlinear relative change must fall below `nonlinear_tol`.
- `mass_imbalance` over 5 % (inlet vs outlet) also makes the verdict UNKNOWN: the mesh is too coarse
  at those faces, or the run is not converged.
- Mesh sensitivity is not automatic. For a number that matters, run again with a finer
  `mesh_size` or more cells. If the value moves more than a few %, it is not mesh-converged; say so.

## Read the results honestly
- A vertex-based code (SU2) puts the inlet corner nodes on the no-slip wall, so the flow rate it
  carries is slightly lower than U x A (about 1/n of the cells across). Use the measured `mdot_kg_s`
  and `u_mean_*`, not the requested velocity.
- Developed-flow values (`fRe_probes`, `u_max_to_mean_outlet`) mean something only after the entrance
  length, about 0.05 Re Dh for laminar flow (thermal: x Pr). Put the probes past it.
- Pressure extremes at sharp corners (a ramp corner, a trailing edge) are numerical spikes. Use the
  medians and means for the physics. Inviscid (Euler) drag of a subsonic body should be zero; what
  you see (the coarse sphere test gives CD 0.14) measures the mesh error, not real drag.
- RANS-SA on the built-in airfoil mesh: lift is close (NACA 0012, Re 6e6, alpha 10 deg: CL 1.087 vs
  about 1.09 in the NASA TMR) but drag is too high (0.021 vs 0.0122), and the residuals stall at
  about 2 orders, so the verdict stays UNKNOWN. For drag, use a dedicated structured C-mesh, or
  NeuralFoil/XFOIL (`skill-aero-sim`).
- Elmer's inlet acts as cold inflow when `inlet_temperature_C` is not given. Temperatures develop
  along the channel over about U h^2 / (alpha pi^2).
- Steady flow only: no vortex shedding, unsteady loads, free surface, cavitation or combustion.
  Laminar unless RANS. 3-D runs are capped at 1.5 M cells (SU2) and 300 k nodes (Elmer); there is
  no boundary-layer mesh on STEP geometry, so wall shear and heat transfer on a real part are
  approximate.

## Exactness (reference cases, run before the first use)
| Case | Source | Got | Tolerance |
|---|---|---|---|
| SU2 INC laminar, plane Poiseuille (uniform inlet, Re_h 10): u_max/u_mean, f Re | White, Viscous Fluid Flow §3-3 | 1.5015, 96.09 (exact 1.5, 96) | 1 % |
| SU2 Euler, Mach 2 over a 10 deg wedge: p2/p1 on the ramp | theta-beta-M + normal shock, NACA Report 1135 | 1.7052 (exact 1.7066) | 1 % |
| Elmer flow + heat, same channel, heat source, walls 0 degC: u_max/u_mean, f Re, centre T | White; Incropera eq. 3.42 | 1.4979, 96.03, 49.92 degC (exact 50) | 1 % |

Each case must also report `converged = 1`.

## GPU: lattice Boltzmann (`cfd_lbm`, `cfd_lbm_shape`)
Adapter `server/adapters/lbm.py`, env `ai`, GPU twin `ai-gpu`. Pass `params.device="gpu"`. It is the
fast path for big 3-D runs. On the GPU one fused CUDA kernel does a whole time step (stream, bounce-back,
open boundaries, collision). `storage`:
- `auto` (default): fp16 for LES runs with a lattice speed >= 0.03, else fp32.
- `fp16`: populations stored as (f - w) x 1024 in 16 bits, every computation in 32 bits. The sphere
  Cd moves 0.1 %, but a slow laminar duct loses 3-5 % on f Re.
- `fp32`: fused kernel, full storage.
- `legacy`: the older two-kernel path.
On a 20 M-cell intake: two-kernel fp32 4.7, fused fp32 8.3, fused fp16 11.7 G cell updates/s. On the CPU it is capped at
6 M cells and is slow.
- Same geometry and face roles as `cfd_su2` (`inlet`, `outlet`, `farfield`, `symmetry`, `slip`,
  `roles`, `face_info`, `domain`). Open faces must be planar and normal to x, y or z.
- `mesh_size` (mm) IS the lattice spacing: give at least 24 cells across the smallest passage. The
  staircase wall over-predicts drag when coarse: sphere Cd 1.18 at 16 cells per D, 1.13 at 24.
- `velocity_m_s` (+ `aoa_deg`), `inlet_velocity_m_s`, `outlet_mass_flow_kg_s` (a fan face as a sink,
  density servoed), `lattice_velocity` (0.04-0.05; lower for long laminar ducts, the scheme is
  weakly compressible), `les` (default true, Smagorinsky 0.10), `flow_throughs` or `steps`,
  `average_fraction`, `window_tol`.
- Forces: `force_walls_N` (gauge momentum exchange), `force_boxes` {name: [xmin..zmax] mm},
  `internal_region` {"axis": "x", "from_mm": 467}: walls wetted by the air that reaches the outlet
  without crossing that plane (`force_internal_N`) versus the rest (`force_external_N`, for example
  the outside drag of an intake hump). A half model gives half the force.
- Outlet values: `outlet_mass_flow_kg_s`, `outlet_pt_loss_Pa` (against the far-field total pressure),
  `outlet_pt_loss_over_q`, `outlet_DC60`, `outlet_reverse_pct`; inlets report `pt_in_mass_weighted_Pa`.
- Unsteady by nature: values are time averages. `converged` = 1 when the two halves of the
  averaging window agree within `window_tol`: outlet total pressure over its q, or the x force
  without an outlet. Files: `flow.vti` (ParaView), `slices` PNGs, `summary.json` with the history.
- No wall model: at 1 mm the boundary layers are not resolved. Trust differences between variants
  and separation patterns more than absolute skin friction.
- References (GPU twin, 3/3): laminar square duct f Re 57.71 (56.91) and u_max/u_mean 2.091 (2.096);
  sphere Re 100, 24 cells per D, Cd 1.129 in fp32 and 1.128 in fp16 (1.087, within 6 %), same as the
  two-kernel path. On an edge or corner of the box (several open faces) a boundary cell extrapolates from
  the diagonal inner cell; with the plain inner cell (another boundary cell, not yet corrected in a single
  pass) a 20 M-cell intake run diverged at the far corners. On an edge of a velocity face and a pressure
  face both the velocity and the density are imposed: either one alone diverged along that edge in a
  static run (0.5 m/s against a fan's suction). A diverged run names its first bad cells (mm).

### Whole assembly, part by part (`cfd_lbm_parts`)
For a whole aircraft or vehicle made of many printed parts. Input `parts_npz` (nodes, tris, tri_part, names;
optional keep_nodes / keep_tris = an air volume to keep, such as a duct). `box_mm`
[x0, x1, y0, y1, z0, z1], `mesh_size`, `symmetry` (["ymin"] half model, + "zmin" = slip ground for a
ground roll), `sideslip_deg` (needs the full model), `velocity_m_s`, `aoa_deg`.
- Voxels per part: ray parity plus surface cells (longest-edge bisection), so thin printed walls stay closed.
- `fill`: boxes `{box_mm}` (plug slots and gaps) and cylinders `{axis, from_mm, to_mm, center, radius_mm}`;
  `engine: true` puts them in the "(filled: engine...)" bucket, kept out of the drag.
- `fill_enclosed` {axes, keep_cylinders}: fills hollow insides (wings, fuselage, wheel wells) slice by
  slice; without it a fan sink sucks through every leak (Stilet: drag -60 N).
- `discs`: `outlet` (fan face, sink) and `inlet` with `mass_flow_kg_s` (jet at the real nozzle exit;
  a jet in a cramped 2.5 mm chamber put Cp 5-14 on the nozzle walls).
- Outputs: `force_parts_N` per part, `force_parts_halves_N` (two halves of the window: the honest
  margin), `surface_cp.npy` (Cp at each vertex, NaN where no air), Cp or speed `slices`.
- Read it: total drag stable to about 1 N between halves on the Stilet at 2.5 mm, but the split
  between parts and the lift swing by several N (slow unsteady modes). The absolute drag is
  overestimated (staircase, no wall model): compare variants at the same mesh, run 6 flow-throughs
  with `average_fraction` 0.5, `lattice_velocity` 0.05 (0.07 diverged at the jet).
