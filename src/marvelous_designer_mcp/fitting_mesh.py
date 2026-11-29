"""Server-side mesh estimates from unwelded millimetre OBJ and MD pattern JSON."""

from collections import defaultdict
import hashlib
import math

import numpy as np
from scipy.spatial import cKDTree
import trimesh


def read_meshes(path):
    vertices, uvs, groups = [], [], defaultdict(list)
    group = None
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            words = line.split()
            if not words:
                continue
            kind, values = words[0], words[1:]
            if kind == "v":
                vertices.append(tuple(map(float, values[:3])))
            elif kind == "vt":
                uvs.append(tuple(map(float, values[:2])))
            elif kind in ("g", "o"):
                group = " ".join(values)
            elif kind == "f":
                corners = []
                for value in values:
                    ids = value.split("/")
                    vertex = int(ids[0])
                    uv = int(ids[1]) if len(ids) > 1 and ids[1] else None
                    corners.append(
                        (
                            vertex - 1 if vertex > 0 else len(vertices) + vertex,
                            uv - 1 if uv and uv > 0 else len(uvs) + uv if uv else -1,
                        )
                    )
                for i in range(1, len(corners) - 1):
                    groups[group].append((corners[0], corners[i], corners[i + 1]))
    vertex_array = np.asarray(vertices)
    uv_array = np.asarray(uvs)
    meshes = {}
    for name, triangles in groups.items():
        ids = np.asarray(triangles)
        vi, local = np.unique(ids[:, :, 0], return_inverse=True)
        faces = local.reshape(-1, 3)
        tex = None
        if ids[:, :, 1].min() >= 0:
            tex = uv_array[ids[:, :, 1]]
        vertices_local = vertex_array[vi]
        mesh = trimesh.Trimesh(vertices=vertices_local, faces=faces, process=False)
        identity = hashlib.sha256(faces.astype("<i8").tobytes())
        if tex is not None:
            identity.update(tex.astype("<f8").tobytes())
        meshes[name] = (mesh, tex, identity.hexdigest())
    return meshes


def geometry(meta, meshes, i):
    info = meta["patterns"][i]
    name = info["name"]
    if sum(p["name"] == name for p in meta["patterns"]) != 1 or name not in meshes:
        raise ValueError(f"No unique OBJ group for pattern {i} ({name})")
    return meshes[name]


def pattern_surface(meta, meshes, i):
    mesh, tex, _ = geometry(meta, meshes, i)
    if tex is None:
        raise ValueError("OBJ contains no UV correspondence")
    pat = next(p for p in meta["raw"]["PatternList"] if p["ID"] == meta["patterns"][i]["uuid"])
    xy = tex + np.array(meta["positions"][i])
    ends = [l["PointList"][0]["Position"] for l in pat["ShapeInfo"]["LineList"]]
    distances, _ = cKDTree(xy.reshape(-1, 2)).query([[p["x"], p["y"]] for p in ends])
    if max(distances, default=math.inf) > 0.15:
        raise ValueError(f"OBJ UV to pattern-mm correspondence failed for pattern {i}")
    return mesh, xy


def project(meta, meshes, a):
    i = a["pattern_index"]
    mesh, xy = pattern_surface(meta, meshes, i)
    near, dist, tri = mesh.nearest.on_surface(a["points_3d"])
    bary = trimesh.triangles.points_to_barycentric(mesh.triangles[tri], near)
    result = np.einsum("ij,ijk->ik", bary, xy[tri])
    if not np.isfinite(result).all():
        raise ValueError("Degenerate projection triangle")
    rows = [
        dict(
            input_index=j,
            x_mm=float(x),
            y_mm=float(y),
            residual_mm=float(d),
            within_tolerance=bool(d <= a["max_residual_mm"]),
        )
        for j, ((x, y), d) in enumerate(zip(result, dist))
    ]
    return dict(
        source="mcp_server_computed",
        pattern_index=i,
        pattern_name=meta["patterns"][i]["name"],
        projected_points_2d=rows,
        ready_for_internal_shape=[[r["x_mm"], r["y_mm"], 0] for r in rows],
    )


def displacements(meta, meshes, old_meta, old_meshes, ids):
    if meta["epoch"] != old_meta["epoch"] or meta["project"] != old_meta["project"]:
        raise ValueError("Snapshot belongs to a different project or topology epoch")
    rows, samples = [], []
    for i in ids:
        info = meta["patterns"][i]
        mesh, _, key = geometry(meta, meshes, i)
        if info != old_meta["patterns"][i]:
            raise ValueError("Pattern identity changed")
        old, _, old_key = geometry(old_meta, old_meshes, i)
        if old_key != key or old.vertices.shape != mesh.vertices.shape:
            raise ValueError("Mesh topology or UV correspondence changed")
        delta = np.linalg.norm(mesh.vertices - old.vertices, axis=1)
        worst = int(np.argmax(delta))
        rows.append(
            dict(
                **info,
                mean_displacement_mm=float(delta.mean()),
                max_displacement_mm=float(delta[worst]),
                worst_vertex_index=worst,
                worst_world_pos=mesh.vertices[worst].tolist(),
            )
        )
        samples.append(delta)
    if not samples:
        raise ValueError("No matching mesh vertices")
    return rows, float(np.percentile(np.concatenate(samples), 95))


def penetration(meshes, meta, ids, avatar_meshes):
    results, unavailable = {}, []
    colliders = []
    for name, (surface, _, _) in avatar_meshes.items():
        mesh = surface.copy()
        mesh.merge_vertices()
        # MD may emit coincident faces for material layers. They otherwise turn
        # watertight edges into non-manifold edges and split each face apart.
        mesh.update_faces(mesh.unique_faces() & mesh.nondegenerate_faces())
        mesh.remove_unreferenced_vertices()
        # MD may emit every avatar as "g Mesh". One open component must not
        # discard all of the closed components in that same OBJ group.
        parts = mesh.split(only_watertight=False, repair=False)
        skipped = 0
        for index, part in enumerate(parts):
            if not part.is_watertight or not part.is_winding_consistent:
                skipped += 1
                continue
            if part.volume < 0:
                part.invert()
            colliders.append((name, index, part))
        if skipped:
            unavailable.append(
                dict(
                    group=name, components=skipped, reason="Open or inconsistently oriented collider surface"
                )
            )
    for i in ids:
        vertices = geometry(meta, meshes, i)[0].vertices
        peak = dict(max_penetration_mm=0.0 if colliders else None, colliding_avatar=None)
        for name, component, mesh in colliders:
            lo, hi = mesh.bounds
            candidates = vertices[np.all((vertices >= lo) & (vertices <= hi), axis=1)]
            for start in range(0, len(candidates), 256):
                pts = candidates[start : start + 256]
                depth = trimesh.proximity.signed_distance(mesh, pts)
                worst = int(np.argmax(depth))
                if depth[worst] > peak["max_penetration_mm"]:
                    peak = dict(
                        max_penetration_mm=float(depth[worst]),
                        collider_obj_group=name,
                        component_index=component,
                        colliding_avatar=name if name in meta["avatar_names"] else None,
                        worst_penetration_world_pos=pts[worst].tolist(),
                    )
        results[i] = peak
    return results, unavailable


def seam_gaps(meta, meshes, ids):
    shapes = {}
    warnings, skipped, cache = [], [], {}
    by_id = {p["uuid"]: p["pattern_index"] for p in meta["patterns"]}
    for pat in meta["raw"]["PatternList"]:
        i = by_id[pat["ID"]]
        for ident, shape in [(pat["ID"], pat["ShapeInfo"])] + [
            (c["ID"], c) for c in pat.get("InternalLineList", [])
        ]:
            shapes[ident] = (i, shape)

    def sample(side):
        i, shape = shapes[side["ShapeID"]]
        if i not in cache:
            mesh, xy = pattern_surface(meta, meshes, i)
            flat = np.pad(xy.reshape(-1, 2), ((0, 0), (0, 1)))
            cache[i] = (
                mesh,
                trimesh.Trimesh(vertices=flat, faces=np.arange(len(flat)).reshape(-1, 3), process=False),
            )
        mesh, plane = cache[i]
        pts = []
        for line in shape["LineList"]:
            if any(p["PointType"] not in ("Straight", "Polyline") for p in line["PointList"]):
                raise ValueError("Curve has no sampled arc-length correspondence")
            pts.extend((p["Position"]["x"], p["Position"]["y"]) for p in line["PointList"])
        poly = np.asarray(pts)
        length = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(poly, axis=0), axis=1))]
        bounds = side["LengthParam"]
        t = np.linspace(bounds["fStart"], bounds["fEnd"], 11) * length[-1]
        pts = np.column_stack(
            [np.interp(t, length, poly[:, 0]), np.interp(t, length, poly[:, 1]), np.zeros(len(t))]
        )
        near, dist, tri = plane.nearest.on_surface(pts)
        if dist.max() > 0.5:
            raise ValueError("Seam coordinates lie outside the verified pattern mesh")
        bary = trimesh.triangles.points_to_barycentric(plane.triangles[tri], near)
        return np.einsum("ij,ijk->ik", bary, mesh.triangles[tri])

    for group in meta["raw"].get("SeamLinePairGroupList", []):
        for pair in group["PairList"]:
            ends = [pair["First"], pair["Second"]]
            targets = [shapes[e["ShapeID"]][0] for e in ends]
            if not set(targets).intersection(ids):
                continue
            try:
                left, right = map(sample, ends)
                peak = np.linalg.norm(left - right, axis=1).max()
                warnings.append(
                    dict(group_name=group["Name"], pattern_indices=targets, max_gap_mm=float(peak))
                )
            except ValueError as exc:
                skipped.append(dict(group_name=group["Name"], reason=str(exc)))
    return sorted(warnings, key=lambda v: -v["max_gap_mm"]), skipped
