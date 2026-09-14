"""
monitor.py - Runs on your PC (Windows/Linux/macOS, NVIDIA GPU required for
GPU stats). Reads CPU/RAM/GPU/FPS stats and streams them to the Pico 2W over
USB serial, in the format the Pico's main.py expects:

    gpu_usage,gpu_temp,cpu_usage,ram_usage,fps\n

Install dependencies first:
    pip install pyserial psutil pynvml

FPS is read live from RivaTuner Statistics Server (RTSS) shared memory.
RTSS must be installed and running in the background, with Application
Detection Level set to Full/Medium, so it hooks into games like GTA5.
Download: search "RTSS guru3d download" (free, standalone - you don't need
full MSI Afterburner).

Run:
    python monitor.py
"""

import ctypes
import mmap
import sys
import time

import psutil
import serial
import serial.tools.list_ports

try:
    import pynvml
    NVML_AVAILABLE = True
except ImportError:
    NVML_AVAILABLE = False

# ============================================================
# CONFIG
# ============================================================
BAUD_RATE = 115200          # USB CDC ignores the actual baud value, but pyserial needs one
SEND_INTERVAL = 1.0         # seconds between updates (0.5-1.0 recommended)
GPU_INDEX = 0                # change if you have multiple GPUs and want a different one


# ============================================================
# PICO PORT AUTO-DETECTION
# ============================================================
# Raspberry Pi's official USB Vendor ID is 0x2E8A. Pico / Pico W / Pico 2W
# running MicroPython enumerate under this VID.
PICO_VID = 0x2E8A


def find_pico_port():
    """Return the device path of the first Pico-like serial port found, or None."""
    candidates = []
    for port in serial.tools.list_ports.comports():
        if port.vid == PICO_VID:
            candidates.append(port.device)
        elif port.description and (
            "pico" in port.description.lower() or "micropython" in port.description.lower()
        ):
            candidates.append(port.device)

    if candidates:
        return candidates[0]
    return None


def connect_to_pico():
    """Block (with retries) until a Pico is found and opened, then return the Serial object."""
    while True:
        port_name = find_pico_port()
        if port_name is None:
            print("No Pico found. Plug it in (or check it's not open in Thonny/mpremote)... retrying")
            time.sleep(2)
            continue

        try:
            ser = serial.Serial(port_name, BAUD_RATE, timeout=1)
            print(f"Connected to Pico on {port_name}")
            return ser
        except serial.SerialException as e:
            print(f"Found {port_name} but couldn't open it ({e}). Retrying...")
            time.sleep(2)


# ============================================================
# GPU STATS (NVIDIA via pynvml)
# ============================================================
def init_gpu():
    if not NVML_AVAILABLE:
        print("pynvml not installed - GPU stats will show as 0. Run: pip install pynvml")
        return None
    try:
        pynvml.nvmlInit()
        handle = pynvml.nvmlDeviceGetHandleByIndex(GPU_INDEX)
        name = pynvml.nvmlDeviceGetName(handle)
        if isinstance(name, bytes):
            name = name.decode()
        print(f"NVIDIA GPU detected: {name}")
        return handle
    except Exception as e:
        print(f"Could not initialize NVIDIA GPU monitoring ({e}). GPU stats will show as 0.")
        return None


def get_gpu_stats(handle):
    """Returns (usage_percent, temperature_c) as ints. Falls back to (0, 0)."""
    if handle is None:
        return 0, 0
    try:
        util = pynvml.nvmlDeviceGetUtilizationRates(handle)
        temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
        return int(util.gpu), int(temp)
    except Exception:
        return 0, 0


# ============================================================
# FPS (real, via RTSS shared memory)
# ============================================================
# RTSS exposes a shared memory block ("RTSSSharedMemoryV2") that any process
# can read. It contains a header followed by an array of fixed-size "app
# entry" records, one per process RTSS is currently hooked into (e.g.
# GTA5.exe). Each entry has a rolling average frame time in microseconds,
# from which FPS = 1_000_000 / frame_time_us.
#
# This layout has been stable across RTSS versions for years and is the
# same one MSI Afterburner / HWiNFO / RTSS's own OSD read from.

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
        ("dwFrameTime", ctypes.c_uint32),  # microseconds, rolling average
    ]


class RTSSReader:
    """Opens RTSS's shared memory once, then lets you poll for FPS repeatedly."""

    def __init__(self, process_name="GTA5.exe"):
        self.process_name = process_name.lower()
        self.mm = None
        self.available = False
        self._open()

    def _open(self):
        if sys.platform != "win32":
            print("RTSS shared memory is Windows-only - FPS will show as 0 on this OS.")
            return
        try:
            # mmap.mmap on Windows can open an existing named shared memory
            # section directly by tagname, with length=0 meaning "whole thing".
            self.mm = mmap.mmap(-1, ctypes.sizeof(RTSSHeader) + 4096 * 64,
                                 tagname=RTSS_MAP_NAME)
            self.available = True
        except Exception as e:
            print(f"Could not open RTSS shared memory ({e}).")
            print("Make sure RTSS is installed and running in the background.")
            self.available = False

    def get_fps(self):
        """Returns an int FPS for the tracked process, or 0 if unavailable/not running."""
        if not self.available or self.mm is None:
            return 0
        try:
            self.mm.seek(0)
            raw = self.mm.read(ctypes.sizeof(RTSSHeader))
            header = RTSSHeader.from_buffer_copy(raw)

            entry_size = header.dwAppEntrySize or ctypes.sizeof(RTSSAppEntry)
            arr_offset = header.dwAppArrOffset
            arr_size = header.dwAppArrSize

            for i in range(arr_size):
                self.mm.seek(arr_offset + i * entry_size)
                raw_entry = self.mm.read(ctypes.sizeof(RTSSAppEntry))
                if len(raw_entry) < ctypes.sizeof(RTSSAppEntry):
                    break
                entry = RTSSAppEntry.from_buffer_copy(raw_entry)

                if entry.dwProcessID == 0:
                    continue

                name = entry.szName.split(b"\x00", 1)[0].decode(errors="ignore").lower()
                if self.process_name in name and entry.dwFrameTime > 0:
                    return int(round(1_000_000 / entry.dwFrameTime))

            return 0
        except Exception:
            return 0


# ============================================================
# MAIN LOOP
# ============================================================
def main():
    gpu_handle = init_gpu()

    # Change "GTA5.exe" here if you want to track a different game/app -
    # it just needs to match (a substring of) the process name RTSS shows
    # for that app in its own window.
    rtss = RTSSReader(process_name="GTA5.exe")
    if rtss.available:
        print("RTSS shared memory connected - reading live FPS for GTA5.exe")
    else:
        print("RTSS not available - FPS will show as 0 until it's installed/running.")

    # Prime psutil's CPU counter - the first call always returns 0.0/garbage.
    psutil.cpu_percent(interval=None)
    time.sleep(0.2)

    ser = connect_to_pico()

    print("Streaming stats to Pico. Press Ctrl+C to stop.")
    try:
        while True:
            cpu_usage = int(psutil.cpu_percent(interval=None))
            ram_usage = int(psutil.virtual_memory().percent)
            gpu_usage, gpu_temp = get_gpu_stats(gpu_handle)
            fps = rtss.get_fps()

            line = f"{gpu_usage},{gpu_temp},{cpu_usage},{ram_usage},{fps}\n"

            try:
                ser.write(line.encode("utf-8"))
            except serial.SerialException:
                print("Lost connection to Pico. Reconnecting...")
                try:
                    ser.close()
                except Exception:
                    pass
                ser = connect_to_pico()
                continue

            time.sleep(SEND_INTERVAL)

    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        try:
            ser.close()
        except Exception:
            pass
        if gpu_handle is not None:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
