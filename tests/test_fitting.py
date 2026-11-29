import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import types
import unittest
from unittest.mock import Mock, patch

import trimesh

from marvelous_designer_mcp import avatar_roles, enhanced, fitting, fitting_mesh, operations, sewing_audit
from marvelous_designer_mcp.agent_runtime import restore_fabric_inventory


def embedded(extra=None):
    modules = {
        n: types.ModuleType(n)
        for n in ("ApiTypes", "pattern_api", "utility_api", "export_api", "import_api", "fabric_api")
    }
    ns = {}
    with patch.dict("sys.modules", modules):
        exec(fitting.source(extra), ns)
    return ns


class FittingTests(unittest.TestCase):
    def test_contracts_listed_alongside_existing_tools(self):
        from marvelous_designer_mcp.server import mcp

        # Register on a dedicated instance so other tests can inspect their own server.
        server = fitting.FittingServer("test")
        server.add_tool(lambda: None, name="ping")
        tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
        self.assertEqual(set(tools), {"ping", *fitting.TOOLS})
        self.assertIsInstance(mcp, fitting.FittingServer)
        self.assertEqual(len(fitting.TOOLS), 16)
        for definition in fitting.TOOLS.values():
            fitting.Draft202012Validator.check_schema(definition["schema"])

    def test_nested_and_conditional_validation_before_checkpoint(self):
        for tool, args in [
            ("manage_avatars", dict(action="delete", indices=1)),
            ("edit_pattern_structure", dict(action="rename", pattern_index=0)),
            ("batch_create_sewing", dict(sewings=[{"side_a": {}, "side_b": {}}])),
        ]:
            with patch.object(enhanced, "create_checkpoint") as save:
                self.assertEqual(fitting.dispatch(tool, args)["status"], "FAILED")
                save.assert_not_called()

    def test_partial_sewing_zero_and_reversed_internal_overload(self):
        ns = embedded()
        p = ns["pattern"]
        ns["checked_line"] = lambda i, line, child=None: [i, line] if child is None else [i, child, line]
        p.GetSeamlinePairGroupCount = Mock(side_effect=[3, 3, 4, 4])
        p.AddSeamlinePairGroupPartial = Mock(return_value=0)
        pair = dict(
            side_a=dict(pattern_index=0, child_index=1, line_index=2, direction=True, range=[0.2, 0.8]),
            side_b=dict(pattern_index=3, line_index=4, direction=False),
        )
        result = ns["batch_create_sewing"](dict(sewings=[pair], stop_on_error=True))
        p.AddSeamlinePairGroupPartial.assert_called_once_with(3, 4, 0, 1, False, 0, 1, 2, 0.2, 0.8, True)
        self.assertEqual(result["diff"]["added_group_indices"], [3])
        self.assertEqual(result["status"], "SUCCEEDED")

    def test_false_is_not_native_partial_success(self):
        ns = embedded()
        ns["checked_line"] = lambda i, line, child: [i, line]
        p = ns["pattern"]
        p.GetSeamlinePairGroupCount = Mock(side_effect=[0, 0, 0])
        p.AddSeamlinePairGroupPartial = Mock(return_value=False)
        side = dict(pattern_index=0, line_index=0, direction=True, range=[0, 0.5])
        result = ns["batch_create_sewing"](dict(sewings=[dict(side_a=side, side_b=side)], stop_on_error=True))
        self.assertEqual(result["status"], "FAILED")

    def test_replace_import_diff_at_same_count(self):
        ns = embedded()
        ns["patterns"] = Mock(
            side_effect=[
                [dict(uuid="old", name="same", pattern_index=0)],
                [dict(uuid="new", name="same", pattern_index=0)],
            ]
        )
        ns["import_obj"] = Mock(return_value=False)
        args = fitting.validate("import_obj_to_patterns", dict(path="mesh.obj", add_to_scene=False))
        out = ns["import_obj_to_patterns"](args)
        self.assertTrue(out["effective_success"])
        self.assertFalse(out["native_return"])
        self.assertEqual(out["diff"]["removed_patterns"][0]["uuid"], "old")

    def test_avatar_partial_replace_preserves_recovery_indices(self):
        ns = embedded()
        old = [dict(index=0, name="old")]
        both = old + [dict(index=1, name="new")]
        ns["avatars"] = Mock(side_effect=[old, both, both, both])
        ns["import_obj"] = Mock(return_value=False)
        u = ns["utility"]
        u.GetProjectFilePath = Mock(return_value="scene.zprj")
        u.DeleteAvatar = Mock(side_effect=ValueError("in use"))
        args = fitting.validate(
            "manage_avatars", dict(action="replace", new_obj_path="new.obj", replace_target_index=0)
        )
        out = ns["manage_avatars"](args)
        u.DeleteAvatar.assert_called_once_with([0])
        self.assertEqual(out["status"], "PARTIAL_FAILURE")
        self.assertEqual(out["avatars_after"], both)
        self.assertEqual([v["ok"] for v in out["steps"]], [True, False])

    def test_isolation_restores_baselines_after_solver_raises(self):
        ns = embedded()
        p, u, e = ns["pattern"], ns["utility"], ns["export"]
        p.GetPatternCount = lambda: 3
        e.GetAvatarNameListW = lambda: ["shoes"]
        frozen = {0: True, 1: False, 2: True}
        p.SetPatternFreeze = lambda i, b: frozen.update({i: b})
        u.SetAvatarActivation = Mock(return_value=True)
        u.Simulate = Mock(side_effect=RuntimeError("solver failure"))
        args = fitting.validate(
            "isolate_simulate",
            dict(
                target_pattern_indices=[0],
                steps=28,
                disable_avatar_indices=[0],
                initial_frozen={str(i): v for i, v in frozen.items()},
                initial_avatar_active={"0": True},
                freeze_targets_after=True,
                restore_disabled_avatars=False,
            ),
        )
        out = ns["isolate_simulate"](args)
        self.assertEqual(out["status"], "PARTIAL_FAILURE")
        self.assertEqual(frozen, {0: True, 1: False, 2: True})
        self.assertEqual(
            [v.args for v in u.SetAvatarActivation.call_args_list], [("shoes", False), ("shoes", True)]
        )

    def test_no_isolation_writes_without_complete_baseline(self):
        ns = embedded()
        ns["pattern"].GetPatternCount = lambda: 2
        ns["pattern"].SetPatternFreeze = Mock()
        ns["export"].GetAvatarNameListW = lambda: []
        with self.assertRaisesRegex(ValueError, "initial_frozen"):
            ns["isolate_simulate"](
                fitting.validate("isolate_simulate", dict(target_pattern_indices=[0], steps=1))
            )
        ns["pattern"].SetPatternFreeze.assert_not_called()

    def test_interval_intersection_and_skipped_intentional_openings(self):
        self.assertEqual(
            sewing_audit.uncovered([[0.4, 0.8], [0, 0.3], [0.2, 0.5]], [0.1, 1], 0.01), [[0.8, 1]]
        )
        self.assertEqual(sewing_audit.uncovered([[0.2, 0.4]], [0.6, 0.9], 0), [[0.6, 0.9]])
        self.assertEqual(sewing_audit.uncovered([[0, 0.99]], [0, 1], 0.02), [])
        self.assertEqual(sewing_audit.connectivity([[5], [5, 6], [6], []])[0]["pattern_indices"], [0, 1, 2])

    def test_edge_audit_attributes_perimeter_subinterval_and_role(self):
        snap = dict(
            groups=["sew"],
            patterns=[dict(name="Pocket", pattern_index=0), dict(name="Leg", pattern_index=1)],
            raw=dict(
                SeamLinePairGroupList=[
                    dict(
                        Name="sew",
                        PairList=[
                            dict(
                                First=dict(
                                    ShapeID="a", Direction=True, LengthParam=dict(fStart=0.1, fEnd=0.4)
                                ),
                                Second=dict(
                                    ShapeID="b", Direction=False, LengthParam=dict(fStart=0.4, fEnd=0.1)
                                ),
                            )
                        ],
                    )
                ]
            ),
        )
        args = fitting.validate(
            "audit_garment_sewings",
            dict(
                pattern_indices=[0],
                edge_expectations=[
                    dict(pattern_index=0, line_index=0, role="expected_seam"),
                    dict(pattern_index=0, line_index=1, role="open"),
                ],
            ),
        )
        shapes = {
            name: dict(
                pattern_index=i, child_index=None, bounds=[0, 0.5, 1], lengths=[50.0, 50.0], total=100.0
            )
            for i, name in enumerate("ab")
        }
        with patch.object(sewing_audit, "shape_table", return_value=shapes):
            r = sewing_audit.audit(snap, args)
        self.assertEqual(r["issues"][0]["uncovered_intervals"], [[0, 0.2], [0.8, 1]])
        self.assertEqual(len(r["acknowledged_openings"]), 1)
        self.assertTrue(r["seam_checks"][0]["direction_consistent"])

    def test_projection_uses_verified_uv_and_closest_triangle(self):
        with TemporaryDirectory() as tmp:
            obj = Path(tmp) / "p.obj"
            obj.write_text("g Panel\nv 0 0 0\nv 10 0 0\nv 0 10 0\nvt 0 0\nvt 10 0\nvt 0 10\nf 1/1 2/2 3/3\n")
            meshes = fitting_mesh.read_meshes(obj)
        lines = [
            dict(PointList=[dict(Position=dict(x=x, y=y))]) for x, y in [(100, 50), (110, 50), (100, 60)]
        ]
        meta = dict(
            patterns=[dict(name="Panel", uuid="id")],
            positions=[[100, 50]],
            raw=dict(PatternList=[dict(ID="id", ShapeInfo=dict(LineList=lines))]),
        )
        a = dict(pattern_index=0, points_3d=[[2, 3, 4]], max_residual_mm=3)
        projected = fitting_mesh.project(meta, meshes, a)["projected_points_2d"][0]
        self.assertAlmostEqual(projected["x_mm"], 102)
        self.assertAlmostEqual(projected["y_mm"], 53)
        self.assertFalse(projected["within_tolerance"])
        meta["positions"] = [[0, 0]]
        with self.assertRaisesRegex(ValueError, "correspondence"):
            fitting_mesh.project(meta, meshes, a)

    def test_projection_through_dispatch(self):
        meta = dict(patterns=[dict(pattern_index=0)])
        with (
            patch.object(fitting, "sample", return_value=(meta, {})),
            patch.object(fitting, "project", return_value={"projected_points_2d": []}) as project,
        ):
            out = fitting.dispatch("project_3d_to_2d_pattern", dict(pattern_index=0, points_3d=[[0, 0, 0]]))
        self.assertEqual(out["status"], "SUCCEEDED")
        project.assert_called_once()

    def test_penetration_keeps_closed_component_of_mixed_avatar_group(self):
        closed = trimesh.creation.box(extents=[10, 10, 10])
        open_face = trimesh.Trimesh(
            vertices=[[20, 0, 0], [20, 1, 0], [20, 1, 1]], faces=[[0, 1, 2]], process=False
        )
        garment = trimesh.Trimesh(
            vertices=[[0, 0, 0], [1, 0, 0], [0, 1, 0]], faces=[[0, 1, 2]], process=False
        )
        meta = dict(patterns=[dict(name="Sock")], avatar_names=["Shoe"])
        metrics, skipped = fitting_mesh.penetration(
            {"Sock": (garment, None, None)},
            meta,
            [0],
            {"Mesh": (trimesh.util.concatenate([closed, closed.copy(), open_face]), None, None)},
        )
        self.assertAlmostEqual(metrics[0]["max_penetration_mm"], 5.0)
        self.assertIsNone(metrics[0]["colliding_avatar"])
        self.assertEqual(skipped[0]["components"], 1)

    def test_journal_preserves_partial_status(self):
        with TemporaryDirectory() as tmp, patch.object(operations, "STORE", Path(tmp)):
            ident = "f" * 32
            operations.write_json(Path(tmp) / (ident + ".json"), dict(operation_id=ident))
            operations.write_json(
                Path(tmp) / (ident + ".receipt.json"),
                dict(operation_id=ident, status="PARTIAL_FAILURE", result=dict(steps=[1])),
            )
            self.assertEqual(operations.reconcile(ident)["status"], "PARTIAL_FAILURE")

    def test_role_labels_project_scoped(self):
        with TemporaryDirectory() as tmp, patch.object(avatar_roles, "DATA_DIR", Path(tmp)):
            avatar_roles.labels("A.zprj", {"mesh": dict(role="shoe")})
            self.assertEqual(avatar_roles.labels("B.zprj"), {})
            self.assertEqual(avatar_roles.labels("A.zprj")["mesh"]["role"], "shoe")

    def test_restore_only_absent_archived_materials(self):
        fabric = Mock()
        fabric.GetFabricCount.side_effect = [2, 3]
        fabric.AddFabricW.return_value = 2
        a, b = dict(name="A"), dict(name="B")
        with patch.dict("sys.modules", fabric_api=fabric):
            restored = restore_fabric_inventory([a, a, b], [b, a], [(0, "saved.zfab"), (1, "other.zfab")])
        fabric.AddFabricW.assert_called_once_with("saved.zfab")
        self.assertEqual(restored, [dict(original_index=0, current_index=2)])
