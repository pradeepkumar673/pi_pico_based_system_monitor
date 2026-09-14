"""
test_rtss.py - Diagnostic tool. Run this ON YOUR PC while GTA5 is running
and RTSS is hooked into it, to see EXACTLY what RTSS's shared memory
reports - every process name it knows about and their frame times.

This helps us find:
  1. The exact process name string RTSS uses (it might not be "GTA5.exe"
     verbatim - e.g. some launchers show "GTA5_Enhanced.exe" or similar).
  2. Whether the frame time numbers look sane (a healthy 30-240 FPS game
     should show dwFrameTime somewhere around 4000-33000 microseconds).
     If the numbers look like garbage/huge/zero for everything, the
     struct offsets themselves may need adjusting for your RTSS version.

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


def main():
    if sys.platform != "win32":
        print("This only works on Windows.")
        return

    try:
        mm = mmap.mmap(-1, ctypes.sizeof(RTSSHeader) + 4096 * 64, tagname=RTSS_MAP_NAME)
    except Exception as e:
        print(f"FAILED to open RTSS shared memory: {e}")
        print("-> RTSS is probably not running, or no permission to access it.")
        return

    print("Opened RTSS shared memory OK. Reading header...")

    mm.seek(0)
    raw = mm.read(ctypes.sizeof(RTSSHeader))
    header = RTSSHeader.from_buffer_copy(raw)

    print(f"  dwSignature   = 0x{header.dwSignature:08X}  (should read as 'RTSS' in ASCII)")
    print(f"  dwVersion     = 0x{header.dwVersion:08X}")
    print(f"  dwAppEntrySize= {header.dwAppEntrySize}  (sizeof our struct = {ctypes.sizeof(RTSSAppEntry)})")
    print(f"  dwAppArrOffset= {header.dwAppArrOffset}")
    print(f"  dwAppArrSize  = {header.dwAppArrSize}")
    print()

    sig_bytes = header.dwSignature.to_bytes(4, "little")
    print(f"  Signature as text: {sig_bytes!r}")
    print()

    entry_size = header.dwAppEntrySize or ctypes.sizeof(RTSSAppEntry)
    arr_offset = header.dwAppArrOffset
    arr_size = header.dwAppArrSize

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
        print(f"  [{i}] PID={entry.dwProcessID:<8} name={name!r:<30} "
              f"dwFrameTime={entry.dwFrameTime:<8} -> approx FPS={fps:.1f}")

    if not found_any:
        print("  (no active app entries found - is a game actually running and hooked by RTSS?)")

    mm.close()


if __name__ == "__main__":
    main()
