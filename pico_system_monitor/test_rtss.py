"""
test_rtss.py - Diagnostic tool. Run this ON YOUR PC while any game is
running and RTSS is hooked into it, to see EXACTLY what RTSS's shared
memory reports - every process it knows about and their frame times.

This helps us find:
  1. Whether RTSS has an active (nonzero frame time) entry for your game
     at all.
  2. Whether the frame time numbers look sane (a healthy 30-240 FPS game
     should show dwFrameTime somewhere around 4000-33000 microseconds).
     If the numbers look like garbage/huge/zero for everything, the
     struct offsets themselves may need adjusting for your RTSS version.
  3. Whether the foreground window's PID (what monitor.py uses to pick
     which game to report) actually matches one of RTSS's active entries.
     A "<-- FOREGROUND" marker will appear next to that row if so.

Run:
    python test_rtss.py
"""

import ctypes
import mmap
import sys
import time

RTSS_MAP_NAME = "RTSSSharedMemoryV2"


class RTSSHeader(ctypes.Structure):
    _fields_ = [
        ("dwSignature", ctypes.c_uint32),
        ("dwVersion", ctypes.c_uint32),
        ("dwAppEntrySize", ctypes.c_uint32),
        ("dwAppArrOffset", ctypes.c_uint32),
        ("dwAppArrSize", ctypes.c_uint32),
    ]


class RTSSAppEntry(ctypes.Structure):
    _fields_ = [
        ("dwProcessID", ctypes.c_uint32),
        ("szName", ctypes.c_char * 260),
        ("dwFlags", ctypes.c_uint32),
        ("dwTime0", ctypes.c_uint32),
        ("dwTime1", ctypes.c_uint32),
        ("dwFrames", ctypes.c_uint32),
        ("dwFrameTime", ctypes.c_uint32),
    ]


def get_foreground_pid():
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value or None
    except Exception:
        return None


def main():
    if sys.platform != "win32":
        print("This only works on Windows.")
        return

    try:
        # First open a small "probe" view just to read the header - we
        # don't yet know how large the real mapping needs to be.
        #
        # access=mmap.ACCESS_READ is required here: Python's mmap defaults
        # to requesting read+write access, but RTSS only grants read access
        # to other processes for this section. Requesting write access to
        # a read-only section is denied outright (WinError 5), regardless
        # of admin privileges.
        probe = mmap.mmap(-1, 4096, tagname=RTSS_MAP_NAME, access=mmap.ACCESS_READ)
        probe.seek(0)
        raw = probe.read(ctypes.sizeof(RTSSHeader))
        header = RTSSHeader.from_buffer_copy(raw)
        probe.close()

        entry_size = header.dwAppEntrySize or ctypes.sizeof(RTSSAppEntry)
        required_size = header.dwAppArrOffset + header.dwAppArrSize * entry_size
        # Round up to the next page and add a little headroom - some RTSS
        # versions use much larger per-entry records (e.g. 12KB+) than the
        # historical struct, so the mapping needs to be sized to match,
        # not assumed to be a small fixed constant.
        required_size = ((required_size + 4095) // 4096) * 4096 + 4096

        mm = mmap.mmap(-1, required_size, tagname=RTSS_MAP_NAME, access=mmap.ACCESS_READ)
    except Exception as e:
        print(f"FAILED to open RTSS shared memory: {e}")
        print("-> RTSS is probably not running, or no permission to access it.")
        return

    print(f"Opened RTSS shared memory OK ({required_size} bytes mapped). Reading header...")

    mm.seek(0)
    raw = mm.read(ctypes.sizeof(RTSSHeader))
    header = RTSSHeader.from_buffer_copy(raw)

    print(f"  dwSignature   = 0x{header.dwSignature:08X}  (should read as 'RTSS' in ASCII)")
    print(f"  dwVersion     = 0x{header.dwVersion:08X}")
    print(f"  dwAppEntrySize= {header.dwAppEntrySize}  (sizeof our struct = {ctypes.sizeof(RTSSAppEntry)})")
    print(f"  dwAppArrOffset= {header.dwAppArrOffset}")
    print(f"  dwAppArrSize  = {header.dwAppArrSize}")
    print()

    sig_bytes = header.dwSignature.to_bytes(4, "big")
    print(f"  Signature as text: {sig_bytes!r}")
    print()

    entry_size = header.dwAppEntrySize or ctypes.sizeof(RTSSAppEntry)
    arr_offset = header.dwAppArrOffset
    arr_size = header.dwAppArrSize

    fg_pid = get_foreground_pid()
    print(f"Foreground window PID = {fg_pid}\n")

    print(f"Scanning {arr_size} app slots...\n")
    found_any = False

    for i in range(arr_size):
        mm.seek(arr_offset + i * entry_size)
        raw_entry = mm.read(ctypes.sizeof(RTSSAppEntry))
        if len(raw_entry) < ctypes.sizeof(RTSSAppEntry):
            break
        entry = RTSSAppEntry.from_buffer_copy(raw_entry)

        if entry.dwProcessID == 0:
            continue

        name = entry.szName.split(b"\x00", 1)[0].decode(errors="ignore")
        if not name:
            continue

        found_any = True
        fps = (1_000_000 / entry.dwFrameTime) if entry.dwFrameTime > 0 else 0
        marker = "  <-- FOREGROUND (this is what monitor.py will report)" if entry.dwProcessID == fg_pid else ""
        print(f"  [{i}] PID={entry.dwProcessID:<8} name={name!r:<30} "
              f"dwFrameTime={entry.dwFrameTime:<8} -> approx FPS={fps:.1f}{marker}")

    if not found_any:
        print("  (no active app entries found - is a game actually running and hooked by RTSS?)")

    mm.close()


if __name__ == "__main__":
    main()
