"""Surface triangulation of a BREP/STEP solid for the lattice Boltzmann adapter (run by the `sim`
environment's Python, which has Gmsh; lbm.py runs in `ai`/`ai-gpu`, which have PyTorch).

    python -I _lbm_tess.py <geometry.brep|step> <out.npz> <max edge mm>

Writes nodes (n, 3) mm, triangles (m, 3), the Gmsh surface tag of each triangle, and for each
surface its tag, centre of mass, area and bounding box (to resolve "FaceN" and box sides).
"""
import sys

import numpy as np


def main(geom: str, out: str, size: float) -> None:
    import gmsh
    gmsh.initialize(["-noenv"])
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.option.setNumber("General.NumThreads", 4)
        occ = gmsh.model.occ
        occ.importShapes(geom)
        occ.synchronize()
        vols = gmsh.model.getEntities(3)
        if not vols:
            raise SystemExit("the geometry holds no solid")
        if len(vols) > 1:
            occ.fuse(vols[:1], vols[1:])
            occ.synchronize()
        gmsh.option.setNumber("Mesh.MeshSizeMax", size)
        gmsh.option.setNumber("Mesh.MeshSizeMin", size / 20)
        gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", 16)
        gmsh.option.setNumber("Mesh.Algorithm", 6)
        gmsh.model.mesh.generate(2)
        tags, xyz, _ = gmsh.model.mesh.getNodes()
        pos = {int(t): i for i, t in enumerate(tags)}
        X = np.asarray(xyz, float).reshape(-1, 3)
        tris, stag, info = [], [], []
        for _, s in gmsh.model.getEntities(2):
            et, _, en = gmsh.model.mesh.getElements(2, s)
            for t, nodes in zip(et, en):
                if t != 2:
                    continue
                tri = np.array([pos[int(n)] for n in nodes], dtype=np.int64).reshape(-1, 3)
                tris.append(tri)
                stag.append(np.full(len(tri), s, dtype=np.int64))
            info.append([s, *occ.getCenterOfMass(2, s), occ.getMass(2, s), *gmsh.model.getBoundingBox(2, s)])
        np.savez_compressed(out, nodes=X, tris=np.concatenate(tris), tri_surf=np.concatenate(stag),
                            surf=np.asarray(info, float), bbox=np.asarray(gmsh.model.getBoundingBox(-1, -1), float))
    finally:
        gmsh.finalize()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], float(sys.argv[3]))
