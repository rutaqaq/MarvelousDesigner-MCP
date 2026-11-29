"""Detect an existing MD modal even when its GUI thread cannot answer the bridge."""

import sys


def listener_modal(port):
    if sys.platform != "win32":
        return False
    import ctypes as ct
    from ctypes import wintypes as wt
    import socket

    # Match the PID owning the listener. Other MD versions may run at the same time.
    size = wt.DWORD()
    table = ct.windll.iphlpapi.GetExtendedTcpTable
    table(None, ct.byref(size), False, socket.AF_INET, 3, 0)  # TCP_TABLE_OWNER_PID_LISTENER
    buf = ct.create_string_buffer(size.value)
    if table(buf, ct.byref(size), False, socket.AF_INET, 3, 0):
        return False
    import struct

    rows = struct.iter_unpack("<6I", buf.raw[4 : 4 + 24 * struct.unpack_from("<I", buf.raw)[0]])
    owners = {pid for state, addr, local, remote, rport, pid in rows if socket.ntohs(local & 65535) == port}
    gui = ct.windll.user32
    blocked = []

    @ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def inspect(hwnd, _):
        pid = wt.DWORD()
        gui.GetWindowThreadProcessId(hwnd, ct.byref(pid))
        if pid.value in owners and gui.IsWindowVisible(hwnd) and not gui.IsWindowEnabled(hwnd):
            popup = gui.GetLastActivePopup(hwnd)
            if popup and popup != hwnd and gui.IsWindowVisible(popup):
                blocked.append(hwnd)
        return True

    gui.EnumWindows(inspect, 0)
    return bool(blocked)
