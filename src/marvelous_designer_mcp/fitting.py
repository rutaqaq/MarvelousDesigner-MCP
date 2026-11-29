"""Schema-driven fitting tools on the same stdio server and serialized MD bridge."""

import base64
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil
import time
import uuid

from jsonschema import Draft202012Validator
from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent, Tool

from . import enhanced, operations, recovery

# Import native mesh libraries before Windows stdio starts its blocking reader thread.
from .fitting_mesh import displacements, geometry, penetration, project, read_meshes, seam_gaps
from .paths import DATA_DIR
from .sewing_audit import audit, connectivity

HERE = Path(__file__).parent
TOOLS = json.loads((HERE / "fitting_schemas.json").read_text(encoding="utf-8"))
CACHE = DATA_DIR / "cache" / "fitting-samples"
AUTHORING = {
    "create_internal_shape",
    "edit_pattern_structure",
    "bind_arrangement_point",
    "body_data",
    "manage_fabrics",
    "set_garment_details",
    "prepare_pipeline_export",
}
SCENE = {"capture_md_view", "mesh_sample"}


class FittingServer(FastMCP):
    async def list_tools(self):
        existing = await super().list_tools()
        return existing + [
            Tool(name=n, description=d["description"], inputSchema=d["schema"]) for n, d in TOOLS.items()
        ]

    async def call_tool(self, name, arguments):
        if name in TOOLS:
            result = dispatch(name, arguments)
            if name == "capture_md_view" and arguments.get("return_images", True) and result.get("captures"):
                from PIL import Image

                content = [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
                for capture in result["captures"]:
                    with Image.open(capture["file_path"]) as img:
                        img.thumbnail((1024, 1024))
                        preview = BytesIO()
                        img.convert("RGB").save(preview, format="JPEG", quality=88)
                    content.append(
                        ImageContent(
                            type="image",
                            mimeType="image/jpeg",
                            data=base64.b64encode(preview.getvalue()).decode(),
                        )
                    )
                return content, result
            return result
        return await super().call_tool(name, arguments)


@lru_cache(maxsize=3)
def source(extra):
    files = ["fitting_native"] + ([extra] if extra else [])
    return "\n".join((HERE / (file + ".py")).read_text(encoding="utf-8") for file in files)


def native(name, args, *, write=False, checkpoint=None):
    extra = "fitting_authoring" if name in AUTHORING else "fitting_scene" if name in SCENE else None
    code = f"_fit={{}}\nexec({source(extra)!r},_fit)\n"
    if checkpoint:
        before = checkpoint["scene_metadata"]
        code += (
            f"if [v['uuid'] for v in _fit['patterns']()]!={before['patterns']!r} or "
            f"_fit['export'].GetAvatarNameListW()!={before['avatars']!r}:\n"
            "    raise ValueError('Scene changed after checkpoint creation')\n"
        )
    code += f"result=_fit['run_command']({name!r},{args!r})" if write else f"result=_fit[{name!r}]({args!r})"
    if checkpoint:
        code += f"\nresult['checkpoint_id']={checkpoint['checkpoint_id']!r}"
    if not write:
        out = enhanced._md_exec(code)
        if not out.get("ok"):
            return dict(ok=False, status="FAILED", error=out["error"])
        return {"status": "SUCCEEDED", **out["result"]}
    out = operations.execute(
        code,
        name,
        semantic_status=True,
        expected_effect=dict(checkpoint_id=checkpoint["checkpoint_id"] if checkpoint else None),
    )
    result = dict(out.get("result") or {})
    result.update(status=out["status"], ok=out["ok"], operation_id=out["operation_id"], retry_safe=False)
    if checkpoint:
        result["checkpoint_id"] = checkpoint["checkpoint_id"]
    if not out["ok"] and "error" not in result:
        result["error"] = out["error"]
    if not out["ok"]:
        receipt = out.get("metadata", {}).get("receipt") or {}
        result.update(
            {key: receipt[key] for key in ("scene_snapshot_before", "scene_snapshot_after") if key in receipt}
        )
    return result


def audit_scene(a):
    snap = native("sewings_snapshot", {})
    if snap["status"] != "SUCCEEDED":
        return snap
    result = audit(snap, a)
    if a["select_problem_patterns"]:
        ids = set()
        for issue in result["issues"]:
            ids.update(issue["pattern_indices"] if "pattern_indices" in issue else [issue["pattern_index"]])
        selection = native(
            "select_problems", dict(patterns=[snap["patterns"][i] for i in sorted(ids)]), write=True
        )
        result["selection"] = selection
        if not selection["ok"]:
            result.update(status=selection["status"], operation_id=selection["operation_id"])
    return result


def body_map(a):
    raw = native("body_data", a)
    if raw["status"] != "SUCCEEDED":
        return raw
    body = raw["body"] or {}
    groups = raw["groups"]
    return dict(
        status="SUCCEEDED",
        source="md_native_api" if groups else "seam_connectivity_computed",
        upper_body=body.get("upperBody"),
        lower_body=body.get("lowerBody"),
        arrangements=raw["arrangements"],
        patterns=raw["patterns"],
        garment_groups=groups if groups is not None else connectivity(raw["group_memberships"]),
        unused_single_patterns=raw["unused"]
        if raw["unused"] is not None
        else [i for i, g in enumerate(raw["group_memberships"]) if not g],
        limitations=[
            msg
            for missing, msg in [
                (raw["body"] is None, "Body-region labels unavailable in this MD build"),
                (
                    groups is None,
                    "Groups and orphan indices use sewing only. Button attachments and components unavailable.",
                ),
            ]
            if missing
        ],
    )


def sample(directory, avatars):
    out = native("mesh_sample", dict(directory=str(directory), avatars=avatars))
    if out["status"] != "SUCCEEDED":
        raise ValueError(str(out["error"]))
    meta = json.loads((directory / "scene.json").read_text(encoding="utf-8"))
    return meta, read_meshes(directory / "garment.obj")


def quality(a):
    CACHE.mkdir(parents=True, exist_ok=True)
    # This cache owns only UUID-named sample directories with a complete scene manifest.
    cutoff = time.time() - 7 * 86400
    for path in CACHE.iterdir():
        if (
            len(path.name) == 32
            and all(c in "0123456789abcdef" for c in path.name)
            and not path.is_symlink()
            and (path / "scene.json").is_file()
            and path.stat().st_mtime < cutoff
        ):
            shutil.rmtree(path, ignore_errors=True)
    previous = None
    if "previous_snapshot_id" in a:
        token = a["previous_snapshot_id"]
        if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
            raise ValueError("Invalid snapshot ID")
        directory = CACHE / token
        previous = (
            json.loads((directory / "scene.json").read_text(encoding="utf-8")),
            read_meshes(directory / "garment.obj"),
        )
    steps, operation_ids, stop = 0, [], "INSPECT_ONLY"
    p95 = None
    intermediate = None
    while True:
        ident = uuid.uuid4().hex
        directory = CACHE / ident
        directory.mkdir()
        try:
            current = sample(directory, a["check_avatar_penetration"])
            if intermediate is not None:
                shutil.rmtree(intermediate)
                intermediate = None
            meta, meshes = current
            ids = a.get("pattern_indices") or list(range(len(meta["patterns"])))
            if not all(0 <= i < len(meta["patterns"]) for i in ids):
                raise ValueError("Unknown target pattern")
            for i in ids:
                geometry(meta, meshes, i)
            rows = [dict(**meta["patterns"][i]) for i in ids]
            if previous:
                rows, p95 = displacements(meta, meshes, *previous, ids)
            if a["mode"] == "inspect_current":
                break
            if steps and p95 is not None and p95 < a["displacement_threshold_mm"]:
                stop = "DISPLACEMENT_BELOW_THRESHOLD"
                break
            if steps >= a["max_steps"]:
                stop = "MAX_STEPS"
                break
            chunk = min(a["step_chunk"], a["max_steps"] - steps)
            out = enhanced.simulate(chunk)
            operation_ids.append(out["operation_id"])
            if not out["ok"]:
                return dict(
                    status=out["status"],
                    operation_id=out["operation_id"],
                    error=out.get("error"),
                    completed_steps=steps,
                    snapshot_id=ident,
                    operation_ids=operation_ids,
                    retry_safe=False,
                )
            steps += chunk
            previous = current
            intermediate = directory
        except (ValueError, OSError, IndexError) as exc:
            return dict(
                status="PARTIAL_FAILURE" if steps else "FAILED",
                source="mesh_estimate",
                error=str(exc),
                steps_executed=steps,
                operation_ids=operation_ids,
                snapshot_id=ident,
            )
    result = dict(
        status="SUCCEEDED",
        source="mesh_estimate",
        units="mm",
        snapshot_id=ident,
        operation_ids=operation_ids,
        simulation_summary=dict(
            steps_executed=steps, max_steps=a["max_steps"], stop_reason=stop, p95_displacement_mm=p95
        ),
        pattern_metrics=rows,
    )
    try:
        if a["check_seam_gaps"]:
            result["seam_gaps"], result["unmeasured_seams"] = seam_gaps(meta, meshes, ids)
        if a["check_avatar_penetration"]:
            avatar_file = directory / "avatars.obj"
            colliders = read_meshes(avatar_file) if avatar_file.exists() else {}
            metrics, skipped = penetration(meshes, meta, ids, colliders)
            for row in rows:
                row.update(metrics[row["pattern_index"]])
            result.update(
                unmeasured_colliders=skipped,
                collision_scope="All exported closed collider groups; activation unavailable",
            )
    except (ValueError, OSError, IndexError) as exc:
        result.update(status="PARTIAL_FAILURE", error=str(exc))
    # Comparisons need only these two files. Textures/avatars can be much larger than the garment.
    for path in directory.iterdir():
        if path.name not in ("scene.json", "garment.obj") and path.is_file():
            path.unlink()
    return result


def validate(name, arguments):
    schema = TOOLS[name]["schema"]
    Draft202012Validator(schema).validate(arguments)
    # JSON permits no NaN or infinity, even for unconstrained coordinate fields.
    json.dumps(arguments, allow_nan=False)
    a = {key: field["default"] for key, field in schema["properties"].items() if "default" in field}
    a.update(arguments)
    required = {
        "replace": ("replace_target_index", "new_obj_path")
        if name == "manage_avatars"
        else ("fabric_index", "file_path"),
        "delete": ("indices",) if name == "manage_avatars" else ("fabric_index",),
        "set_metadata": ("indices", "metadata"),
        "from_points": ("points",),
        "offset_line": ("line_index", "distance_mm"),
        "distribute_between_lines": ("line_indices",),
        "flip_normal": ("pattern_indices",),
        "rename": ("pattern_index", "new_name")
        if name == "edit_pattern_structure"
        else ("fabric_index", "name"),
        "move_2d": ("pattern_index",),
        "set_grain_direction": ("pattern_index", "grain_degree"),
        "unfold": ("pattern_index", "line_index"),
        "symmetry": ("pattern_index",),
        "copy_move": ("pattern_index",),
        "layer_clone": ("pattern_index",),
        "bind": ("bindings",),
        "attach_measure": ("pattern_index", "line_index", "avatar_measure_name"),
        "detach_measure": ("pattern_index", "line_index", "avatar_measure_name"),
        "import": ("file_path",),
        "batch_assign": ("fabric_index", "pattern_indices"),
        "set_textures": ("fabric_index", "textures"),
        "elastic": ("pattern_index", "line_index"),
        "seam_taping": ("pattern_index", "line_index"),
        "shrinkage": ("pattern_index",),
        "distribute_buttons": ("button_config",),
        "topstitch": ("topstitch_style_index",),
        "move_to_udim": ("pattern_indices",),
        "export_usd": ("file_path",),
        "export_alembic": ("file_path",),
        "import_pose": ("file_path",),
        "bake_uv_textures": ("file_path",),
    }
    action = a.get("action", a.get("mode", a.get("detail_type")))
    missing = set(required.get(action, ())) - set(a)
    if missing:
        raise ValueError(f"{action} requires {sorted(missing)}")
    if name == "manage_avatars" and action == "set_collision" and ("indices" in a) == ("group" in a):
        raise ValueError("Supply exactly one of indices or group")
    return a


def dispatch(name, arguments):
    from jsonschema.exceptions import ValidationError

    try:
        a = validate(name, arguments)
        if name == "capture_md_view":
            from .config import MD_HOST, MD_PORT
            from .window_state import listener_modal

            if MD_HOST in ("localhost", "127.0.0.1") and listener_modal(MD_PORT):
                return dict(
                    status="FAILED",
                    modal_dialog_detected=True,
                    error="Close the active MD modal dialog before capture",
                )
            info = enhanced._md_exec("import utility_api\nresult=utility_api.GetProjectFilePath()")
            if not info.get("ok"):
                return dict(status="FAILED", error=info["error"], modal_dialog_detected=None)
            project_file = Path(info["result"])
            if project_file.parent == recovery.CHECKPOINTS and project_file.with_suffix(".json").is_file():
                a["_checkpoint_id"] = project_file.stem
        if name == "audit_garment_sewings":
            return audit_scene(a)
        if name == "get_body_pattern_map":
            return body_map(a)
        if name == "project_3d_to_2d_pattern":
            with TemporaryDirectory() as directory:
                meta, meshes = sample(Path(directory), False)
                if a["pattern_index"] >= len(meta["patterns"]):
                    raise ValueError("Unknown target pattern")
                return dict(status="SUCCEEDED", **project(meta, meshes, a))
        if name == "analyze_simulation_quality":
            return quality(a)
        if name == "manage_avatars" and (a["action"] in ("set_metadata", "list") or "group" in a):
            from . import avatar_roles

            listed = native("manage_avatars", {"action": "list"})
            if listed["status"] != "SUCCEEDED":
                return listed
            rows = listed["avatars_after"]
            path = listed["project_path"]
            names = [v["name"] for v in rows]
            meta = avatar_roles.labels(path)
            if a["action"] == "list":
                avatar_roles.annotate(rows, meta)
                return listed
            if a["action"] == "set_metadata":
                updates = {}
                for i in a["indices"]:
                    if i >= len(rows) or names.count(names[i]) != 1:
                        raise ValueError("Accessory metadata requires a valid index with a unique name")
                    updates[names[i]] = {**meta.get(names[i], {}), **a["metadata"]}
                before = {k: meta.get(k) for k in updates}
                after = avatar_roles.labels(path, updates)
                return dict(
                    status="SUCCEEDED",
                    source="mcp_server_metadata",
                    before=before,
                    after={k: after[k] for k in updates},
                )
            a["indices"] = [i for i, n in enumerate(names) if meta.get(n, {}).get("group") == a["group"]]
            if not a["indices"] or any(names.count(names[i]) != 1 for i in a["indices"]):
                raise ValueError("No uniquely identifiable avatar group")
            a["_expected_names"] = names
        read = (
            name == "manage_avatars"
            and a["action"] == "list"
            or name == "bind_arrangement_point"
            and a["action"] == "list_points"
            or name == "set_pattern_sim_state"
            and set(arguments) <= {"pattern_indices", "apply_to_all_patterns"}
        )
        checkpoint = None
        if a.get("auto_checkpoint") and not read:
            save = enhanced.create_checkpoint(a.get("checkpoint_label", "pre_" + name))
            if not save["ok"]:
                return save
            checkpoint = save["result"]
        return native(name, a, write=not read, checkpoint=checkpoint)
    except (ValueError, KeyError, OSError, ValidationError) as exc:
        return dict(status="FAILED", ok=False, error=str(exc))
