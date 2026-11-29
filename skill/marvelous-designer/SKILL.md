---
name: marvelous-designer
description: Use the local Marvelous Designer MCP server to draft, arrange, sew, fit and export garments and layered outfits. Covers avatar and fabric setup, topology inspection, simulation diagnostics and recovery on Windows.
---

# Marvelous Designer garment workflow

Enter at the stage the task needs. For an existing garment, inspect its current pieces, seams and drape before changing them.

## Establish the scene and recovery point

Use `environment_info`, `scene_info` and `avatar_info` to identify the listener, project and avatars. Start the registered `md_start_listener` plug-in if the listener is unavailable. Work on a copy for regression tests. MD executes calls serially on the GUI thread. Allow each mutation to finish and resolve any modal dialog before continuing.

Use `create_checkpoint` before changes that would be costly to reconstruct, particularly sewing. Batch sewing, OBJ-to-pattern import and isolated simulation already checkpoint by default. Checkpoint creation can change the active project path. On MD 2026.0.315, reopening a plain ZPRJ can drop unassigned fabrics. Preserve the checkpoint manifest, ZPRJ and companion ZFAB files together if those materials matter. Use `restore_checkpoint` to recover, reread indices and verify fabrics and assignments. Keep durable copies outside the checkpoint cleanup cache.

Record the mutation's `operation_id`. On `UNKNOWN`, call `reconcile_operation` and inspect scene or file evidence before considering another write. Even a reported failure can leave new pieces behind. After an import, compare pattern UUIDs before retrying. For unfamiliar operations, use `search_md_docs`, `get_md_doc` and `inspect_md_api`. If raw Python is enabled and necessary, preflight the code and use verified nonmodal calls with explicit paths.

## Set up avatars and draft the pieces

For a new outfit that needs standard arrangement points, open a prepared ZPRJ template in an empty scene. To start a new project deliberately, use `prepare_pipeline_export` with `action=new_project`. For a custom OBJ avatar, set `ImportObjectType=0`, `bAdd`, scale and axes explicitly in `import_avatar` options. Inspect available arrangement points after import. Use `manage_avatars` to record roles and collision groups when the scene includes shoes or other accessories.

Draft named groups such as the shirt, trousers and jacket. Size each from the avatar measurements and intended ease, allowing room for inner layers. In `create_pattern`, supply at least three distinct vertices as `[x_mm, y_mm, type]`, with 0 for straight, 2 for spline and 3 for Bézier. Place vertices where seams start, stop or switch partners, for example where the sleeve cap changes from front to back armhole. Use `edit_pattern_structure` for symmetry or unfolding. For an existing UV-mapped garment OBJ, use `import_obj_to_patterns` and inspect the resulting outlines and scale.

Use `bind_arrangement_point` with `list_points`, then `bind` each panel to an observed point with the appropriate Flat or Curved shape. `pattern_arrangement` adjusts arrangement offsets. Check panel facing and separation in 3D before sewing. MD 2026.0.315 lacks the native normal-flip binding. Correct the panel in MD or revise its construction if it faces inward.

## Sew and audit

Read `get_pattern_topology` by UUID or unique name. Use returned point refs with `move_pattern_point` and edge refs with `create_sewing`. Match anatomical endpoints, such as underarm to underarm, then compare lengths against the intended ease. Curve control points in exported JSON do not identify runtime endpoints. Refresh refs after geometry edits, imports, raw Python or restore. On `STALE_REFERENCE` or ambiguous mapping, reread topology.

For `batch_create_sewing`, supply the current numeric pattern and line indices, direction on each side and child index for an internal edge. MD 2026.0.315 supports whole edges and lacks the native partial-sewing binding. Use the drafted seam breaks. Inspect the resulting groups with `list_sewings` and `inspect_sewing`. Supply `edge_expectations` to `audit_garment_sewings`. A pocket mouth can be `open`, its attached sides `expected_seam`, and a finished lower edge `hem`. Review gaps, overlap and length discrepancies in that context. Use `get_body_pattern_map` for connected components. Where body-region labels are unavailable, identify the pieces from their names, outlines and placement. Recover an incorrect seam from the checkpoint when deletion is unavailable.

## Fit, detail and verify

Drape the inner garment first, then introduce the outer pieces. Use `set_pattern_sim_state` on the intended pieces for layer, freeze, strengthen, particle distance and collision thickness. Record temporary changes. For `isolate_simulate` on 2026.0.315, supply known initial freeze values for all patterns in `initial_frozen` and activation values for affected avatars in `initial_avatar_active`. Both maps use string indices and boolean values. If the baseline is unknown, inspect the controls in MD before isolation. Restore temporary settings before evaluating the assembled outfit.

Use `analyze_simulation_quality` in `inspect_current` mode to sample the current drape. For example, these arguments limit the run to four chunks of ten steps.

```json
{"mode":"simulate_until_settled","step_chunk":10,"max_steps":40,"displacement_threshold_mm":1.0}
```

This advances the whole scene. A pattern filter scopes the measurements. Inspect the stop reason, displacement and warnings. Penetration and seam gaps are mesh estimates. Use `capture_md_view` to check the same pass from front, back and side for clipping, twisted sleeves or a lifted hem. Request `current_2d` for outline checks. Use a fresh filename prefix and inspect the returned images. Camera or display state can change during capture. If quality regresses, correct the implicated seam, placement or layer and verify again. After repeated unsuccessful corrections, report the observed defect and the design choice needed to proceed.

Add pockets or guides with `create_internal_shape`. When tracing an ordered set of 3D points, use `project_3d_to_2d_pattern` and check correspondence and residuals before using the returned millimetre coordinates. Use `layer_clone` in `edit_pattern_structure` for lining, and `set_garment_details` for elastic, shrinkage, seam taping or topstitch. Button distribution and measurement attachment depend on native bindings absent on 2026.0.315.

Inspect `list_fabrics`, import physical presets with `manage_fabrics` and verify assignments. In `fabric_material`, editing BACK or SIDE unlinks inheritance from FRONT. The `assign_option` field of `assign_fabric` selects a colorway. If a final pose is requested, import it through `prepare_pipeline_export`, settle the garment, then reduce particle distance as needed for the smallest details and repeat the visual check.

## Save and export

Use `prepare_pipeline_export` for the requested UV packing, UDIM placement or texture bake. Save the finished project to a new absolute path with `save_project`. For `export_obj` or `export_fbx`, choose scale, axes, geometry and weld options for the destination. USD and Alembic use `prepare_pipeline_export`. Verify the new files, expected pieces, scale and requested textures before reporting paths.
