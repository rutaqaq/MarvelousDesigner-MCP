"""Scene sampling and non-interactive captures, loaded alongside fitting_native."""

import struct
import sys
import uuid
import zlib
from contextlib import nullcontext


def mesh_sample(a):
    root = Path(a["directory"])
    opt = ApiTypes.ImportExportOption()
    opt.scale, opt.axisX, opt.axisY, opt.axisZ = 1.0, 0, 1, 2
    opt.bSingleObject, opt.bThin, opt.weldType = False, True, ApiTypes.WELD_TYPE.FULLY_UNWELDED
    opt.bUnifiedUVCoordinates = False
    opt.bClothUnifiedUVCoordinates = False
    opt.bIncludeHiddenObject = True
    opt.bExportGarment, opt.bExportAvatar = True, False
    if not export.ExportOBJW(str(root / "garment.obj"), opt) or not (root / "garment.obj").is_file():
        raise RuntimeError("Garment OBJ export failed")
    if a["avatars"] and export.GetAvatarCount():
        opt.bExportGarment, opt.bExportAvatar = False, True
        if not export.ExportOBJW(str(root / "avatars.obj"), opt) or not (root / "avatars.obj").is_file():
            raise RuntimeError("Avatar OBJ export failed")
    if not hasattr(sys, "_md_agent_topology"):
        sys._md_agent_topology = dict(epoch=uuid.uuid4().hex, refs={})
    meta = dict(
        patterns=patterns(),
        positions=[pattern.GetPatternPiecePos(i) for i in range(pattern.GetPatternCount())],
        raw=pattern_json(),
        epoch=sys._md_agent_topology["epoch"],
        project=utility.GetProjectFilePath(),
        avatar_names=export.GetAvatarNameListW(),
    )
    (root / "scene.json").write_text(json.dumps(meta), encoding="utf-8")
    return dict(directory=str(root))


def window_bitmap(view, path):
    """Print the current process window, or its nested Qt 2D OpenGL viewport."""
    import ctypes as ct
    from ctypes import wintypes as wt

    gui, gdi = ct.windll.user32, ct.windll.gdi32
    callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def windows(parent=None):
        out = []

        @callback
        def collect(h, _):
            pid = wt.DWORD()
            gui.GetWindowThreadProcessId(h, ct.byref(pid))
            if pid.value == os.getpid() and gui.IsWindowVisible(h):
                out.append(h)
            return True

        if parent:
            gui.EnumChildWindows(parent, collect, 0)
        else:
            gui.EnumWindows(collect, 0)
        return out

    def rect(h):
        r = wt.RECT()
        gui.GetWindowRect(h, ct.byref(r))
        return r.left, r.top, r.right, r.bottom

    def cls(h):
        buf = ct.create_unicode_buffer(256)
        gui.GetClassNameW(h, buf, 256)
        return buf.value

    mains = [h for h in windows() if not gui.GetWindow(h, 4) and "QWindow" in cls(h)]
    if len(mains) != 1:
        raise RuntimeError("Cannot identify a unique MD main window")
    main = mains[0]
    if not gui.IsWindowEnabled(main):
        raise RuntimeError("MODAL_DIALOG_DETECTED: MD main window is disabled")
    left, top, right, bottom = rect(main)
    width, height = right - left, bottom - top
    crop = (0, 0, width, height)
    if view == "current_2d":
        panels = [h for h in windows(main) if "QWindowOwnDC" in cls(h)]
        # The 2D Qt panel contains a second GL viewport below its tool bar.
        nested = [h for h in panels if any(h != outer and gui.IsChild(outer, h) for outer in panels)]
        if len(nested) != 1:
            raise RuntimeError("Cannot identify a unique visible 2D panel; use full_window")
        x, y, r, b = rect(nested[0])
        crop = (x - left, y - top, r - left, b - top)
    if (
        width <= 0
        or height <= 0
        or gui.IsIconic(main)
        or not (0 <= crop[0] < crop[2] <= width and 0 <= crop[1] < crop[3] <= height)
    ):
        raise RuntimeError("MD window is minimized or has invalid viewport bounds")
    # GDI handles are pointer-sized on Win64.
    for fn in (gui.GetWindowDC, gdi.CreateCompatibleDC, gdi.CreateCompatibleBitmap, gdi.SelectObject):
        fn.restype = wt.HANDLE
    dc = wt.HDC(gui.GetWindowDC(main))
    mem = wt.HDC(gdi.CreateCompatibleDC(dc))
    bitmap = wt.HANDLE(gdi.CreateCompatibleBitmap(dc, width, height))
    old = wt.HANDLE(gdi.SelectObject(mem, bitmap))
    try:
        if not gui.PrintWindow(main, mem, 2):
            raise RuntimeError("PrintWindow failed")
        gdi.SelectObject(mem, old)
        header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
        buf = ct.create_string_buffer(width * height * 4)
        if gdi.GetDIBits(mem, bitmap, 0, height, buf, header, 0) != height:
            raise RuntimeError("Window bitmap readback failed")
        data = buf.raw
    finally:
        gdi.SelectObject(mem, old)
        gdi.DeleteObject(bitmap)
        gdi.DeleteDC(mem)
        gui.ReleaseDC(main, dc)
    l, t, r, b = crop
    scan = bytearray()
    for y in range(t, b):
        row = data[(y * width + l) * 4 : (y * width + r) * 4]
        rgb = bytearray(3 * (r - l))
        rgb[0::3], rgb[1::3], rgb[2::3] = row[2::4], row[1::4], row[0::4]
        scan.extend(b"\0" + rgb)

    def chunk(key, payload):
        return struct.pack(">I", len(payload)) + key + payload + struct.pack(">I", zlib.crc32(key + payload))

    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", r - l, b - t, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(scan))
        + chunk(b"IEND", b"")
    )


def capture_md_view(a):
    root = Path(a["output_dir"])
    prefix = a["filename_prefix"]
    if (
        not root.is_absolute()
        or not prefix
        or Path(prefix).name != prefix
        or any(c in prefix for c in '<>:"/\\|?*')
    ):
        raise ValueError("Absolute output directory and a filename-only prefix required")
    root.mkdir(parents=True, exist_ok=True)
    paths = {v: root / (prefix + "_" + v + ".png") for v in a["views"]}
    if any(path.exists() for path in paths.values()):
        raise FileExistsError("Choose a new filename prefix")
    standard = dict(bottom=0, front_right=1, front=2, front_left=3, right=4, top=5, left=6, back=8)
    styles = ["textured", "thick_textured", "monochrome", "translucent", "mesh"]
    captures, warnings = [], []
    current = utility.Get3DGarmentRenderingStyle()
    focus = a.get("focus_pattern_indices", [])
    display = {
        key: (utility.SetGarmentDisplayProperties, idx)
        for key, idx in [("seamlines", 2), ("internal_lines", 3), ("pins", 7), ("baselines", 4)]
    }
    display.update(
        {
            key: (utility.SetShowHideColorOptions, idx)
            for key, idx in [
                ("freeze_color", 1),
                ("strengthen_color", 2),
                ("solidify_color", 3),
                ("layer_color", 4),
            ]
        }
    )
    baseline = a.get("initial_display", {})
    applied = []
    if not baseline and (a["hide_overlays"] or a["show_sewing_lines"]):
        warnings.append(
            "This binding has no display-flag getters. Captures preserve the current overlay and seam visibility."
        )
    with selected(focus) if focus else nullcontext():
        try:
            for key, previous in baseline.items():
                if key != "seamlines" and not a["hide_overlays"]:
                    continue
                desired = a["show_sewing_lines"] if key == "seamlines" else False
                if desired != previous:
                    setter, flag = display[key]
                    applied.append((setter, flag, previous))
                    setter(flag, desired)
            if a["rendering_style"] != "keep_current":
                utility.Set3DGarmentRenderingStyle(styles.index(a["rendering_style"]))
            for view, path in paths.items():
                if view == "full_window" or view == "current_2d" and not hasattr(export, "ExportThumbnail2D"):
                    window_bitmap(view, path)
                    name = "Win32 PrintWindow"
                elif view == "current_2d":
                    name = "ExportThumbnail2D"
                    export.ExportThumbnail2D(str(path))
                elif view in standard and hasattr(export, "ExportStdViewImage"):
                    name = "ExportStdViewImage"
                    export.ExportStdViewImage(
                        standard[view], str(path), 0, a["width"], a["height"], a["fit_all_objects"]
                    )
                else:
                    name = "ExportThumbnail3DW"
                    if view in standard:
                        utility.SetCamViewPoint(standard[view])
                        if focus or a["fit_all_objects"]:
                            utility.SetCamViewPoint(7 if focus else 9)
                        warnings.append(
                            "Standard-view fallback uses the viewport size and leaves the camera at the last requested angle."
                        )
                    export.ExportThumbnail3DW(str(path))
                if not path.is_file():
                    raise RuntimeError(f"{name} did not create {path}")
                with path.open("rb") as f:
                    header = f.read(24)
                if not header.startswith(b"\x89PNG\r\n\x1a\n") or len(header) < 24:
                    raise RuntimeError(f"{name} returned an invalid PNG")
                w, h = struct.unpack(">II", header[16:24])
                captures.append(
                    dict(
                        view=view,
                        file_path=str(path),
                        width=w,
                        height=h,
                        bytes=path.stat().st_size,
                        api_used=name,
                    )
                )
        except Exception as exc:
            return dict(
                status="PARTIAL_FAILURE" if captures else "FAILED",
                error=str(exc),
                captures=captures,
                modal_dialog_detected="MODAL_DIALOG_DETECTED" in str(exc),
            )
        finally:
            for setter, flag, previous in reversed(applied):
                setter(flag, previous)
            if a["rendering_style"] != "keep_current":
                utility.Set3DGarmentRenderingStyle(current)
    return dict(
        captures=captures,
        warnings=list(dict.fromkeys(warnings)),
        modal_dialog_detected=False,
        scene_stamp=dict(
            latest_checkpoint_id=a.get("_checkpoint_id"),
            project_name=utility.GetProjectName(),
            project_path=utility.GetProjectFilePath(),
            pattern_count=pattern.GetPatternCount(),
            sewing_group_count=pattern.GetSeamlinePairGroupCount(),
            avatar_count=export.GetAvatarCount(),
        ),
    )
