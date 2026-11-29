"""Semantic fitting operations executed exclusively on MD's GUI thread."""

from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import tempfile

import ApiTypes
import export_api as export
import fabric_api as fabric
import import_api as importer
import pattern_api as pattern
import utility_api as utility


def require(module, name):
    fn = getattr(module, name, None)
    if not callable(fn):
        raise NotImplementedError(f"{module.__name__}.{name} is unavailable in the running MD build")
    return fn


def indices(values, count):
    if len(set(values)) != len(values) or any(type(i) is not int or not 0 <= i < count for i in values):
        raise ValueError(f"Expected unique indices in [0, {count})")
    return values


def patterns():
    rows = []
    for i in range(pattern.GetPatternCount()):
        info = json.loads(pattern.GetPatternInformation(i))
        rows.append(dict(pattern_index=i, name=info["name"], uuid=info["uuid"]))
    return rows


def diff(before, after):
    old = {v["uuid"] for v in before}
    new = {v["uuid"] for v in after}
    return dict(
        pattern_count_before=len(before),
        pattern_count_after=len(after),
        added_patterns=[v for v in after if v["uuid"] not in old],
        removed_patterns=[v for v in before if v["uuid"] not in new],
    )


def checked_file(value, extensions=()):
    path = Path(value)
    if not path.is_absolute() or not path.is_file() or extensions and path.suffix.lower() not in extensions:
        raise ValueError(f"Expected an existing absolute file {extensions}: {value}")
    return str(path)


def native_lines(i):
    indices([i], pattern.GetPatternCount())
    return json.loads(pattern.GetPatternInputInformation(i))["Pattern InputInformation"][0]


def checked_line(i, line, child=None):
    data = native_lines(i)
    if child is not None:
        data = next(
            (
                row
                for row in data.get("Children Information", [])
                if str(row.get("Shape index")) == str(child) and row.get("Shape type") == "InnerShape"
            ),
            {},
        )
    if line not in [int(v["Line index"]) for v in data.get("LineList", []) if "Line index" in v]:
        raise ValueError(f"Unknown line {line} on pattern {i}, child {child}")
    return [i, line] if child is None else [i, child, line]


def pattern_json():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "patterns.json"
        if not pattern.ExportPatternJSON(str(path)):
            raise RuntimeError("ExportPatternJSON failed")
        return json.loads(path.read_text(encoding="utf-8-sig"))


def sewings_snapshot(args):
    raw = pattern_json()
    return dict(
        raw=raw,
        patterns=patterns(),
        native=[native_lines(i) for i in range(pattern.GetPatternCount())],
        groups=[pattern.GetSeamlinePairGroupName(i) for i in range(pattern.GetSeamlinePairGroupCount())],
    )


def select_problems(args):
    current = patterns()
    for item in args["patterns"]:
        if current[item["pattern_index"]] != item:
            raise ValueError("Scene changed after audit")
    for item in args["patterns"]:
        pattern.SelectPatternViaIndex(item["pattern_index"], True)
    return dict(selected_patterns=args["patterns"])


def batch_create_sewing(a):
    before = pattern.GetSeamlinePairGroupCount()
    results = []
    for index, pair in enumerate(a["sewings"]):
        row = dict(index=index, label=pair.get("label"))
        start = pattern.GetSeamlinePairGroupCount()
        try:
            sides = [pair["side_a"], pair["side_b"]]
            if "child_index" in sides[0] and "child_index" not in sides[1]:
                sides.reverse()
            ab = [checked_line(s["pattern_index"], s["line_index"], s.get("child_index")) for s in sides]
            ranges = [s.get("range", [0, 1]) for s in sides]
            if any(lo >= hi for lo, hi in ranges):
                raise ValueError("Sewing ranges require start < end")
            if ranges == [[0, 1], [0, 1]]:
                row["api_used"] = "AddSeamlinePairGroup"
                code = pattern.AddSeamlinePairGroup(*ab[0], *ab[1], *(s["direction"] for s in sides))
                success = code is True
            else:
                row["api_used"] = "AddSeamlinePairGroupPartial"
                params = [
                    v
                    for side, ids, bounds in zip(sides, ab, ranges)
                    for v in [*ids, *bounds, side["direction"]]
                ]
                code = require(pattern, row["api_used"])(*params)
                success = type(code) is int and code == 0
            row["native_code"] = code
            if not success or pattern.GetSeamlinePairGroupCount() != start + 1:
                raise RuntimeError("Native result or sewing count postcondition failed")
            row.update(ok=True, created_group_index=start)
        except Exception as exc:
            row.update(ok=False, error=str(exc))
        results.append(row)
        if not row["ok"] and a["stop_on_error"]:
            break
    after = pattern.GetSeamlinePairGroupCount()
    failed = any(not r["ok"] for r in results)
    status = ("PARTIAL_FAILURE" if after != before else "FAILED") if failed else "SUCCEEDED"
    return dict(
        status=status,
        results=results,
        unattempted=len(a["sewings"]) - len(results),
        diff=dict(
            sewing_group_count_before=before,
            sewing_group_count_after=after,
            added_count=after - before,
            added_group_indices=list(range(before, after)),
        ),
    )


def import_obj(path, garment, append, scale, axes=(0, 1, 2), invert=(False, False, False)):
    path = checked_file(path, [".obj"])
    if sorted(axes) != [0, 1, 2]:
        raise ValueError("Axes must form a permutation of 0, 1, 2")
    opt = ApiTypes.ImportExportOption()
    opt.bAdd, opt.scale = append, scale
    opt.axisX, opt.axisY, opt.axisZ = axes
    opt.bInvertX, opt.bInvertY, opt.bInvertZ = invert
    opt.ImportObjectType = 2 if garment else 0
    opt.bTrace2DPatternsUVMap = garment
    return importer.ImportOBJW(path, opt)


def import_obj_to_patterns(a):
    before = patterns()
    returned = import_obj(
        a["path"],
        True,
        a["add_to_scene"],
        a["scale"],
        [a["axis_" + c] for c in "xyz"],
        [a["invert_" + c] for c in "xyz"],
    )
    delta = diff(before, patterns())
    ok = bool(delta["added_patterns"])
    return dict(
        status="SUCCEEDED" if ok else "FAILED",
        effective_success=ok,
        native_return=returned,
        warning="Native false with confirmed new UUIDs" if ok and not returned else None,
        diff=delta,
    )


def avatars():
    return [
        dict(index=i, name=name, properties=utility.GetAvatarProperties(i), visible=utility.IsShowAvatar(i))
        for i, name in enumerate(export.GetAvatarNameListW())
    ]


def manage_avatars(a):
    before = avatars()
    action = a["action"]
    if "_expected_names" in a and [v["name"] for v in before] != a["_expected_names"]:
        raise ValueError("Avatar indices changed after metadata lookup")
    steps = []
    phase = action
    try:
        if action == "replace":
            ids = indices([a["replace_target_index"]], len(before))
            phase = "import_new_avatar"
            returned = import_obj(a["new_obj_path"], False, True, a["import_scale"])
            added = avatars()
            if len(added) != len(before) + 1 or [v["name"] for v in added[:-1]] != [
                v["name"] for v in before
            ]:
                raise RuntimeError("Replacement append could not be verified")
            steps.append(dict(step=phase, ok=True, native_return=returned, added_index=added[-1]["index"]))
        elif action != "list":
            ids = indices(a["indices"], len(before))
        if action in ("replace", "delete"):
            phase = "delete_old_avatar" if action == "replace" else "delete"
            expected = [v["name"] for v in avatars() if v["index"] not in ids]
            returned = utility.DeleteAvatar(ids)
            if export.GetAvatarNameListW() != expected:
                raise RuntimeError("DeleteAvatar scene postcondition failed")
            steps.append(dict(step=phase, ok=True, native_return=returned, indices=ids))
        elif action == "set_collision":
            if not {"active", "skin_offset_mm", "visible"}.intersection(a):
                raise ValueError("Specify active, skin_offset_mm or visible")
            names = [v["name"] for v in before]
            for i in ids:
                if "active" in a:
                    phase = f"activation[{i}]"
                    if names.count(names[i]) != 1:
                        raise ValueError("Activation by ambiguous avatar name")
                    if not utility.SetAvatarActivation(names[i], a["active"]):
                        raise RuntimeError("SetAvatarActivation returned false")
                    steps.append(dict(step=phase, ok=True, native_return=True))
                if "skin_offset_mm" in a:
                    phase = f"skin_offset[{i}]"
                    props = dict(utility.GetAvatarProperties(i), SkinOffsetMM=str(a["skin_offset_mm"]))
                    utility.SetAvatarProperties(i, props)
                    if not math.isclose(
                        float(utility.GetAvatarProperties(i)["SkinOffsetMM"]),
                        a["skin_offset_mm"],
                        abs_tol=1e-4,
                    ):
                        raise RuntimeError("Offset readback differs")
                    steps.append(dict(step=phase, ok=True))
                if "visible" in a:
                    phase = f"visibility[{i}]"
                    utility.SetShowHideAvatar(a["visible"], i)
                    if utility.IsShowAvatar(i) != a["visible"]:
                        raise RuntimeError("Visibility readback differs")
                    steps.append(dict(step=phase, ok=True))
    except Exception as exc:
        steps.append(dict(step=phase, ok=False, error=str(exc)))
    after = avatars()
    failed = steps and not steps[-1]["ok"]
    status = ("PARTIAL_FAILURE" if len(steps) > 1 or before != after else "FAILED") if failed else "SUCCEEDED"
    return dict(
        status=status,
        steps=steps,
        project_path=utility.GetProjectFilePath(),
        avatars_before=before,
        avatars_after=after,
        recovery_hint="Inspect avatars_after before deleting the original index or restoring the checkpoint."
        if failed
        else None,
    )


# None indicates a write-only property in the inspected binding.
PROPERTIES = {
    "layer": ("SetPatternLayer", "GetPatternLayer"),
    "freeze": ("SetPatternFreeze", "GetPatternFreeze"),
    "strengthen": ("SetPatternStrengthen", "GetPatternStrengthen"),
    "lock": ("SetPatternLock", "GetPatternLock"),
    "hide_3d": ("SetPatternHide3D", "GetPatternHide3D"),
    "solidify": ("SetPatternPieceSolidify", "IsPatternPieceSolidify"),
    "solidify_strengthen": ("SetPatternPieceSolidifyStrengthen", "GetPatternPieceSolidifyStrengthen"),
    "particle_distance_mm": ("SetParticleDistanceOfPattern", "GetParticleDistanceOfPattern"),
    "mesh_type": ("SetMeshType", "GetMeshType"),
    "collision_thickness_mm": ("SetAddlThicknessCollision", "GetAddlThicknessCollisionValue"),
}
QUALITIES = dict(normal_cpu=(0, 0), animation_cpu=(1, 0), fitting_cpu=(2, 0), fast_gpu=(3, 1))


def states(ids):
    return [
        dict(
            pattern_index=i,
            **{
                key: getattr(pattern, getter)(i)
                for key, (_, getter) in PROPERTIES.items()
                if callable(getattr(pattern, getter, None))
            },
        )
        for i in ids
    ]


def set_pattern_sim_state(a):
    count = pattern.GetPatternCount()
    ids = list(range(count)) if a["apply_to_all_patterns"] else indices(a.get("pattern_indices", []), count)
    fields = [k for k in PROPERTIES if k in a]
    if fields and not ids:
        raise ValueError("Specify target pattern indices or apply_to_all_patterns")
    before = states(ids)
    changes = []
    for key in fields:
        setter, getter = PROPERTIES[key]
        for i in ids:
            require(pattern, setter)(i, a[key])
            read = getattr(pattern, getter, None)
            value = read(i) if read else None
            if read and not (
                math.isclose(value, a[key], abs_tol=1e-4) if isinstance(value, float) else value == a[key]
            ):
                raise RuntimeError(f"{key} readback differs on pattern {i}")
            changes.append(dict(pattern_index=i, field=key, readback=value))
    if "layer_based_collision" in a:
        utility.SetSimulationLayerBasedCollisionDetection(a["layer_based_collision"])
    if "simulation_quality" in a:
        utility.SetSimulationQuality(*QUALITIES[a["simulation_quality"]])
        if tuple(utility.GetSimulationQuality()) != QUALITIES[a["simulation_quality"]]:
            raise RuntimeError("Solver preset readback differs")
    return dict(
        before=before,
        sample_verified_states=states(ids),
        updates=changes,
        updated_pattern_count=len(ids) if fields else 0,
        global_settings_applied={k: a[k] for k in ("layer_based_collision", "simulation_quality") if k in a},
        write_only_fields=[k for k, (_, g) in PROPERTIES.items() if not hasattr(pattern, g)],
    )


def isolate_simulate(a):
    all_ids = list(range(pattern.GetPatternCount()))
    target = indices(a["target_pattern_indices"], len(all_ids))
    names = export.GetAvatarNameListW()
    colliders = indices(a["disable_avatar_indices"], len(names))
    if any(names.count(names[i]) != 1 for i in colliders):
        raise ValueError("Avatar activation requires a unique name")

    def baseline(module, getter, ids, key):
        if hasattr(module, getter):
            return {i: getattr(module, getter)(i) for i in ids}
        values = a.get(key, {})
        if any(str(i) not in values for i in ids):
            raise ValueError(
                f"Missing {getter} in this build. Supply {key} for the affected indices to enable restoration."
            )
        return {i: values[str(i)] for i in ids}

    frozen = baseline(pattern, "GetPatternFreeze", all_ids, "initial_frozen")
    active = baseline(utility, "GetAvatarActivation", colliders, "initial_avatar_active")
    changed, disabled, errors = [], [], []
    success = False

    def activation(i, value):
        if not utility.SetAvatarActivation(names[i], value):
            raise RuntimeError(f"Avatar {i} activation failed")

    try:
        for i in all_ids:
            if frozen[i] != (i not in target):
                changed.append(i)
                pattern.SetPatternFreeze(i, i not in target)
        for i in colliders:
            if active[i]:
                disabled.append(i)
                activation(i, False)
        success = bool(utility.Simulate(a["steps"]))
        if not success:
            errors.append("Simulate returned false")
    except Exception as exc:
        errors.append(str(exc))
    finally:
        for i in set(changed) | (set(target) if success and a["freeze_targets_after"] else set()):
            try:
                pattern.SetPatternFreeze(
                    i, True if success and a["freeze_targets_after"] and i in target else frozen[i]
                )
            except Exception as exc:
                errors.append(f"Restoring pattern {i}: {exc}")
        if a["restore_disabled_avatars"] or not success:
            for i in disabled:
                try:
                    activation(i, active[i])
                except Exception as exc:
                    errors.append(f"Restoring avatar {i}: {exc}")
    return dict(
        status="PARTIAL_FAILURE" if errors else "SUCCEEDED",
        errors=errors,
        simulated_pattern_indices=target,
        steps_executed=a["steps"] if success else None,
        initial_frozen=frozen,
        initial_avatar_active=active,
        temporarily_disabled_avatars=disabled,
        targets_left_frozen=success and a["freeze_targets_after"],
    )


@contextmanager
def selected(ids):
    count = pattern.GetPatternCount()
    indices(ids, count)
    old = [pattern.GetSelectedPatternViaIndex(i) for i in range(count)]
    try:
        for i, previous in enumerate(old):
            if previous != (i in ids):
                pattern.SelectPatternViaIndex(i, i in ids)
        yield
    finally:
        for i, previous in enumerate(old):
            if pattern.GetSelectedPatternViaIndex(i) != previous:
                pattern.SelectPatternViaIndex(i, previous)


class CommandTrace:
    """Record individual MD writes for recovery if a later command raises."""

    def __init__(self, module, steps):
        self.module = module
        self.steps = steps

    def __getattr__(self, name):
        fn = getattr(self.module, name)
        if not callable(fn) or name.startswith(("Get", "Is")) or name == "ExportPatternJSON":
            return fn

        def invoke(*args):
            entry = dict(
                api=self.module.__name__ + "." + name,
                arguments=[
                    v if isinstance(v, (str, bool, float, int, list, dict)) else type(v).__name__
                    for v in args
                ],
            )
            self.steps.append(entry)
            try:
                value = fn(*args)
            except Exception as exc:
                entry.update(returned=False, error=str(exc))
                raise
            entry.update(returned=True, native_return=value)
            return value

        return invoke


def run_command(tool, args):
    # The host creates a fresh globals dictionary for each call.
    steps = []
    for module in ("pattern", "utility", "fabric", "importer", "export"):
        globals()[module] = CommandTrace(globals()[module], steps)
    try:
        result = globals()[tool](args)
    except Exception as exc:
        result = dict(
            status="PARTIAL_FAILURE" if steps else "FAILED",
            error=str(exc),
            error_code="unsupported_api" if isinstance(exc, NotImplementedError) else type(exc).__name__,
        )
        if tool == "manage_fabrics":
            result["current_fabrics"] = fabric_inventory()
        elif tool == "set_pattern_sim_state":
            ids = (
                list(range(pattern.GetPatternCount()))
                if args["apply_to_all_patterns"]
                else args.get("pattern_indices", [])
            )
            result["current_states"] = states([i for i in ids if 0 <= i < pattern.GetPatternCount()])
    if tool in ("import_obj_to_patterns", "edit_pattern_structure", "create_internal_shape") and steps:
        import sys, uuid

        sys._md_agent_topology = dict(epoch=uuid.uuid4().hex, refs={})
        result["topology_refs_invalidated"] = True
    if result.get("status") in ("FAILED", "PARTIAL_FAILURE"):
        result["native_steps"] = steps
    return result
