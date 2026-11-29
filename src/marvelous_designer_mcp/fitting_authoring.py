"""Authoring operations loaded alongside fitting_native in the embedded interpreter."""


def child_inventory(i):
    return [
        dict(child_index=int(v["Shape index"]), line_count=sum("Line index" in e for e in v["LineList"]))
        for v in native_lines(i).get("Children Information", [])
        if v.get("Shape type") == "InnerShape"
    ]


def create_internal_shape(a):
    i, mode = a["pattern_index"], a["mode"]
    before = child_inventory(i)
    if mode == "from_points":
        pts = a["points"]
        if any(t not in (0, 2, 3) for x, y, t in pts) or len(pts) < (3 if a["is_closed"] else 2):
            raise ValueError("Invalid vertex types or insufficient points")
        name = "CreateInternalShapeWithPoints"
        args = [i, [(x, y, int(t)) for x, y, t in pts], a["is_closed"]]
    elif mode == "offset_line":
        name = "OffsetAsInternalLine"
        args = checked_line(i, a["line_index"]) + [
            a["count"],
            a["distance_mm"],
            a["reverse_direction"],
            a["extend_to_outline"],
        ]
    else:
        for line in a["line_indices"]:
            checked_line(i, line)
        name = "DistribueInternalLinesbetweenSegments"
        args = [i, a["line_indices"], a["count"], True, a["reverse_direction"], a["extend_to_outline"]]
    returned = require(pattern, name)(*args)
    after = child_inventory(i)
    added = [v for v in after if v["child_index"] not in {j["child_index"] for j in before}]
    return dict(
        status="SUCCEEDED" if added else "FAILED",
        api_used=name,
        native_return=returned,
        pattern_index=i,
        diff=dict(
            internal_shape_count_before=len(before),
            internal_shape_count_after=len(after),
            created_children=added,
        ),
    )


def edit_pattern_structure(a):
    action = a["action"]
    before = patterns()
    if action == "flip_normal":
        ids = indices(a["pattern_indices"], len(before))
        require(pattern, "FlipPatternNormal")(ids)
    else:
        i = indices([a["pattern_index"]], len(before))[0]
        offsets = [a["offset_x_mm"], a["offset_y_mm"]]
        if action == "symmetry":
            pattern.SymmetryPatternPiece(i, a["with_sewing"])
        elif action == "unfold":
            if not pattern.UnfoldPatternPiece(*checked_line(i, a["line_index"]), a["half_symmetry"]):
                raise RuntimeError("UnfoldPatternPiece failed")
        elif action == "layer_clone":
            pattern.LayerClonePatternPieceMove(i, *offsets, a["under"])
        elif action == "rename":
            pattern.SetPatternPieceName(i, a["new_name"])
            if pattern.GetPatternPieceName(i) != a["new_name"]:
                raise RuntimeError("Name readback differs")
        elif action == "move_2d":
            pos = pattern.GetPatternPiecePos(i)
            pattern.SetPatternPieceMove(i, *offsets)
            if any(
                abs(new - old - d) > 0.01 for new, old, d in zip(pattern.GetPatternPiecePos(i), pos, offsets)
            ):
                raise RuntimeError("Position readback differs")
        elif action == "set_grain_direction":
            pattern.SetPatternPieceGrainDirection(i, a["grain_degree"])
        elif action == "copy_move":
            pattern.CopyPatternPieceMove(i, *offsets)
    after = patterns()
    delta = diff(before, after)
    if action in ("symmetry", "layer_clone", "copy_move") and not delta["added_patterns"]:
        raise RuntimeError("No new pattern UUID found")
    return dict(action=action, diff=delta, before=before, after=after, topology_refs_invalidated=True)


def bind_arrangement_point(a):
    action = a["action"]
    if action in ("bind", "list_points"):
        points = pattern.GetArrangementList()
        if action == "list_points":
            return dict(arrangement_points=points)
        rows = []
        for b in a["bindings"]:
            i, point = b["pattern_index"], b["arrangement_index"]
            indices([i], pattern.GetPatternCount())
            indices([point], len(points))
            before = pattern.GetArrangementOfPattern(i)
            pattern.SetArrangement(i, point)
            pattern.SetArrangementShapeStyle(i, b.get("shape_style", "Curved"))
            if "orientation" in b:
                pattern.SetArrangementOrientation(i, b["orientation"])
            after = pattern.GetArrangementOfPattern(i)
            expected_name = points[point].get("ArrangementName")
            if (
                expected_name
                and after.get("ArrangementName") != expected_name
                or after.get("ArrangementType") != b.get("shape_style", "Curved")
                or "orientation" in b
                and int(after["ArrangementOrientation"]) != b["orientation"]
            ):
                raise RuntimeError(f"Arrangement readback differs for pattern {i}")
            rows.append(dict(pattern_index=i, arrangement_index=point, before=before, after=after))
        return dict(results=rows)
    if action in ("attach_measure", "detach_measure"):
        name = (
            "AttachPatternToAvatarMeasure" if action == "attach_measure" else "SetPatternEdgeToAvatarMeasure"
        )
        args = checked_line(a["pattern_index"], a["line_index"])
        args.append(a["avatar_measure_name"])
        if action == "detach_measure":
            args.append(False)
        return native_report(require(pattern, name)(*args))
    if action == "remove_all_pins":
        before = pattern.GetPinListSize()
        returned = pattern.RemoveAllPins()
        after = pattern.GetPinListSize()
        return dict(
            status="FAILED" if after else "SUCCEEDED", before=before, after=after, native_return=returned
        )
    utility.ResetClothArrangement()
    return dict(action=action, verification_scope="Native command returned")


def native_report(raw):
    data = json.loads(raw) if isinstance(raw, str) else raw
    status = str(data.get("status", "")).lower() if isinstance(data, dict) else ""
    if data is False or status in ("failed", "error", "failure"):
        outcome = "FAILED"
    elif (
        status in ("partial", "partial_failure", "partial_success")
        or isinstance(data, dict)
        and data.get("failedPatternIndices")
    ):
        outcome = "PARTIAL_FAILURE"
    else:
        outcome = "SUCCEEDED"
    return dict(status=outcome, native_return=data)


def body_data(a):
    body = getattr(pattern, "GetPatternOnBodyDetails", None)
    grouped = getattr(pattern, "GetPatternGroupsBySeamlineConnectivity", None)
    return dict(
        body=json.loads(body()) if body else None,
        unused=json.loads(pattern.GetUnusedSinglePatterns())
        if hasattr(pattern, "GetUnusedSinglePatterns")
        else None,
        patterns=patterns(),
        arrangements=pattern.GetArrangementOfPattern() if not body else [],
        groups=json.loads(grouped(a["include_button_attachments"], a["include_components"]))
        if grouped
        else None,
        group_memberships=[
            pattern.GetSeamlinePairGroupListInPattern(i) for i in range(pattern.GetPatternCount())
        ],
    )


def fabric_inventory():
    return [dict(index=i, name=fabric.GetFabricName(i)) for i in range(fabric.GetFabricCount(False))]


def manage_fabrics(a):
    before = fabric_inventory()
    action = a["action"]
    assignments = indices(a.get("pattern_indices", []), pattern.GetPatternCount())
    if action == "batch_assign" and not assignments:
        raise ValueError("pattern_indices required")
    face = ["FRONT", "BACK", "SIDE"].index(a["material_face"])
    if action in ("import", "replace"):
        path = checked_file(a["file_path"], [".zfab", ".jfab", ".sbsar"])
    if action == "import":
        if path.lower().endswith(".sbsar"):
            # Substance describes the surface, while MD still needs a physical fabric.
            template = indices([a.get("fabric_index", 0)], len(before))[0]
            with tempfile.TemporaryDirectory() as directory:
                preset = str(Path(directory) / "physical.zfab")
                if not fabric.ExportZFabW(preset, template):
                    raise RuntimeError("Physical template export failed")
                i = fabric.AddFabricW(preset)
        else:
            i = fabric.AddFabricW(path)
        if len(fabric_inventory()) != len(before) + 1 or i != len(before):
            raise RuntimeError("Fabric append could not be verified")
    else:
        i = indices([a["fabric_index"]], len(before))[0]
    if action in ("replace", "import") and path.lower().endswith(".sbsar"):
        if not fabric.ImportSubstanceFileAsFaceTypeW(i, path, a["material_face"].title()):
            raise RuntimeError("Substance import failed")
    elif action == "replace" and not fabric.ReplaceFabric(i, path):
        raise RuntimeError("ReplaceFabric failed")
    if action == "rename" or action == "import" and "name" in a:
        fabric.SetFabricName(i, a["name"])
        if fabric.GetFabricName(i) != a["name"]:
            raise RuntimeError("Fabric name readback differs")
    if action == "delete":
        if not fabric.DeleteFabric(i) or len(fabric_inventory()) != len(before) - 1:
            raise RuntimeError("Fabric deletion failed")
    if action == "set_textures":
        maps = dict(
            base_color="BaseTexture",
            normal="Normal",
            roughness="Roughness",
            metalness="Metalness",
            displacement="Displacement",
            opacity="Opacity",
        )
        textures = a["textures"]
        if not textures:
            raise ValueError("Specify texture channels")
        for path in textures.values():
            if path:
                checked_file(path)
        if face:
            fabric.SetUseSameMaterialAsFront(i, face, False)
        for key, path in textures.items():
            require(fabric, "Set" + maps[key] + "MapImageGivenFilePath")(path, 0, i, 0, face)
            actual = require(fabric, "Get" + maps[key] + "MapImageFilePath")(0, i, 0, face)
            if os.path.normcase(actual) != os.path.normcase(path):
                raise RuntimeError(f"{key} texture readback differs: {actual}")
    if action in ("batch_assign", "import"):
        for target in assignments:
            fabric.AssignFabricToPattern(i, target, 2)
            if pattern.GetPatternPieceFabricIndex(target) != i:
                raise RuntimeError(f"Assignment to pattern {target} failed")
    return dict(
        action=action,
        before=before,
        after=fabric_inventory(),
        fabric_index=i,
        assigned_pattern_indices=assignments if action in ("batch_assign", "import") else [],
    )


def set_garment_details(a):
    detail = a["detail_type"]
    if detail == "distribute_buttons":
        b = a["button_config"]
        fn = require(pattern, "DistributeButtonPairsOnEdge")
        return native_report(
            fn(
                *checked_line(b["button_pattern_index"], b["button_line_index"]),
                *checked_line(b["buttonhole_pattern_index"], b["buttonhole_line_index"]),
                b["edge_offset_mm"],
                b["button_count"],
                b["start_margin_mm"],
                b["end_margin_mm"],
                ApiTypes.ButtonPairPlacementOption(),
            )
        )
    if detail == "topstitch" and "seamline_group_index" in a:
        g = indices([a["seamline_group_index"]], pattern.GetSeamlinePairGroupCount())[0]
        ok = pattern.AddSeamlineTopstitch(g, 0.0, 1.0, a["topstitch_style_index"])
        return dict(status="SUCCEEDED" if ok else "FAILED", native_return=ok)
    i = indices([a["pattern_index"]], pattern.GetPatternCount())[0]
    if detail == "shrinkage":
        if not {"width_shrinkage_pct", "height_shrinkage_pct"}.intersection(a):
            raise ValueError("Specify a shrinkage percentage")
        before = pattern.GetShrinkagePercentage(i)
        if "width_shrinkage_pct" in a:
            pattern.SetWidthShrinkagePercentage(i, a["width_shrinkage_pct"])
        if "height_shrinkage_pct" in a:
            pattern.SetHeightShrinkagePercentage(i, a["height_shrinkage_pct"])
        return dict(before=before, after=pattern.GetShrinkagePercentage(i))
    line = a["line_index"]
    if line != -1 or detail == "topstitch":
        checked_line(i, line)
    if detail == "elastic":
        pattern.SetPatternPieceElastic(i, line, a["enabled"])
        if "elastic_strength" in a:
            pattern.SetPatternPieceElasticStrength(i, line, a["elastic_strength"])
        if "elastic_ratio_pct" in a:
            pattern.SetPatternPieceElasticStrengthRatio(i, line, a["elastic_ratio_pct"])
    elif detail == "seam_taping":
        pattern.SetPatternPieceSeamtaping(i, line, a["enabled"])
        if "seam_taping_width_mm" in a:
            pattern.SetPatternPieceSametapingWidth(i, line, a["seam_taping_width_mm"])
    elif not pattern.AddSegmentTopstitch(i, line, a["topstitch_style_index"]):
        raise RuntimeError("AddSegmentTopstitch failed")
    return dict(applied=a, verification_scope="Command returned; no edge-detail readback")


def prepare_pipeline_export(a):
    action = a["action"]
    ids = indices(a.get("pattern_indices", []), pattern.GetPatternCount())
    if action == "uv_pack":
        with selected(ids):
            ok = utility.UVPacking(
                not ids,
                a["fix_scale_ratio"],
                False,
                a["padding"],
                3,
                [0, 90, 180, 270] if a["allow_rotation"] else [0],
            )
        return dict(status="SUCCEEDED" if ok else "FAILED", native_return=ok)
    if action == "move_to_udim":
        if not ids:
            raise ValueError("Specify patterns for UDIM packing")
        if not hasattr(pattern, "MovePatternsToUVSpace") and len(ids) == 1:
            if a["uv_tile_x"] > 9:
                raise ValueError("UDIM columns on this build range from 0 to 9")
            tile = 1001 + a["uv_tile_x"] + 10 * a["uv_tile_y"]
            ok = require(pattern, "FitPatternUVToUDIM")(ids[0], tile, 1 - 2 * a["padding"])
            return dict(
                status="SUCCEEDED" if ok else "FAILED",
                target_udim=tile,
                api_used="FitPatternUVToUDIM",
                verification_scope="Single pattern scaled to fit the target tile",
            )
        return native_report(
            require(pattern, "MovePatternsToUVSpace")(
                ids, a["uv_tile_x"], a["uv_tile_y"], 0.0, 0.0, a["allow_rotation"], 1.0, a["padding"]
            )
        )
    if action == "import_pose":
        ok = importer.ImportPoseW(
            checked_file(a["file_path"], [".pos"]), a["pose_and_translation"], a["bottom_to_ground"]
        )
        return dict(status="SUCCEEDED" if ok else "FAILED", native_return=ok)
    if action == "new_project":
        utility.NewProject()
        return dict(
            status="SUCCEEDED" if pattern.GetPatternCount() == export.GetAvatarCount() == 0 else "FAILED"
        )
    path = Path(a["file_path"])
    if not path.is_absolute() or not path.parent.is_dir() or path.exists():
        raise ValueError("A new absolute output path with an existing parent is required")
    opt, usd = ApiTypes.ImportExportOption(), ApiTypes.ExportUSDOption()
    for key, v in a.get("export_options", {}).items():
        obj = usd if action == "export_usd" and hasattr(usd, key) and not hasattr(opt, key) else opt
        if key.startswith("_") or not hasattr(obj, key) or callable(getattr(obj, key)):
            raise ValueError(f"Unknown export option {key}")
        setattr(obj, key, v)
    if action == "export_usd":
        if path.suffix.lower() not in (".usd", ".usda", ".usdc", ".usdz"):
            raise ValueError("USD extension required")
        paths = export.ExportUSDW(str(path), opt, usd)
    elif action == "export_alembic":
        if path.suffix.lower() != ".abc":
            raise ValueError("Alembic .abc extension required")
        paths = export.ExportAlembicW(str(path), opt)
    else:
        paths = utility.BakeUVTextureW(str(path), opt, True)
    if not paths or not all(Path(p).is_file() and Path(p).stat().st_size for p in paths):
        raise RuntimeError("Output file verification failed")
    return dict(files=[dict(path=p, bytes=Path(p).stat().st_size) for p in paths])
