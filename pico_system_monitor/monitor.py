"""
monitor.py - Runs on your PC (Windows/Linux/macOS, NVIDIA GPU required for
GPU stats). Reads CPU/RAM/GPU/FPS stats and streams them to the Pico 2W over
USB serial, in the format the Pico's main.py expects:

    gpu_usage,gpu_temp,cpu_usage,ram_usage,fps,down_bytes_s,up_bytes_s,local_dt,uptime_s\n

Install dependencies first:
    pip install pyserial psutil pynvml

FPS is read live from RivaTuner Statistics Server (RTSS) shared memory.
RTSS must be installed and running in the background, with Application
Detection Level set to Full/High, so it hooks into whatever game you launch.
Download: search "RTSS guru3d download" (free, standalone - you don't need
full MSI Afterburner).

Works with ANY game, not just one hardcoded title: instead of matching a
process name, this reads RTSS's shared memory for every process it has
hooked, then picks whichever one matches the current foreground window
(i.e. whatever game/app you actually have focused). If exactly one
process is active in RTSS and it doesn't match the foreground window
(e.g. exclusive fullscreen quirks), that lone active entry is used as a
fallback.

Run:
    python monitor.py
"""

import ctypes
from datetime import datetime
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
NET_INTERFACE = None         # None = sum all adapters (except loopback). To track ONE adapter
                             # (recommended if you use a VPN / virtual adapters, which can
                             # double-count traffic), set its exact name, e.g. "Wi-Fi" or
                             # "Ethernet". Run `python -c "import psutil;print(list(psutil.net_io_counters(pernic=True)))"`
                             # to see the names.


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
    """Returns (usage_percent, temperature_c) as ints, or (None, None) if unavailable."""
    if handle is None:
        return None, None
    try:
        util = pynvml.nvmlDeviceGetUtilizationRates(handle)
        temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
        usage = max(0, min(100, int(round(util.gpu))))
        return usage, int(round(temp))
    except Exception:
        return None, None


# ============================================================
# FOREGROUND WINDOW DETECTION (so FPS tracks whatever game is focused)
# ============================================================
def get_foreground_pid():
    """Return the PID of the process owning the current foreground window.

    Windows-only, pure ctypes (no pywin32 dependency). Returns None on
    non-Windows platforms or if the lookup fails for any reason.
    """
    if sys.platform != "win32":
        return None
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
    """Opens RTSS's shared memory once, then lets you poll for FPS repeatedly.

    Works with any game RTSS is hooked into - no process name to configure.
    Each poll, it collects every "active" entry (nonzero frame time) and
    picks the one matching the current foreground window's PID. That way
    the number on the display always tracks whatever you're actually
    playing, and switching games (or alt-tabbing) just works.
    """

    def __init__(self):
        self.mm = None
        self.available = False
        self._last_open_attempt = 0.0
        self._open()

    def _open(self):
        self._last_open_attempt = time.monotonic()
        if sys.platform != "win32":
            print("RTSS shared memory is Windows-only - FPS unavailable on this OS.")
            return
        try:
            # access=mmap.ACCESS_READ is required: Python's mmap defaults to
            # requesting read+write access, but RTSS only grants read access
            # to other processes for this section - requesting write access
            # to a read-only section is denied outright (WinError 5).
            #
            # First open a small "probe" view just to read the header - we
            # don't yet know the real per-entry size (this varies between
            # RTSS versions - some use 12KB+ entries with extra frame-time
            # history baked in, far bigger than our ctypes struct), so we
            # can't guess the required mapping size up front.
            probe = mmap.mmap(-1, 4096, tagname=RTSS_MAP_NAME, access=mmap.ACCESS_READ)
            probe.seek(0)
            raw = probe.read(ctypes.sizeof(RTSSHeader))
            header = RTSSHeader.from_buffer_copy(raw)
            probe.close()

            entry_size = header.dwAppEntrySize or ctypes.sizeof(RTSSAppEntry)
            required_size = header.dwAppArrOffset + header.dwAppArrSize * entry_size
            required_size = ((required_size + 4095) // 4096) * 4096 + 4096

            self.mm = mmap.mmap(-1, required_size, tagname=RTSS_MAP_NAME, access=mmap.ACCESS_READ)
            self.available = True
        except Exception as e:
            print(f"Could not open RTSS shared memory ({e}).")
            print("Make sure RTSS is installed and running in the background.")
            self.available = False

    def _read_active_entries(self):
        """Returns a dict of {pid: fps} for every entry RTSS reports as active."""
        active = {}
        if not self.available or self.mm is None:
            return active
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

                if entry.dwProcessID == 0 or entry.dwFrameTime == 0:
                    continue

                fps = int(round(1_000_000 / entry.dwFrameTime))
                active[entry.dwProcessID] = fps
        except Exception:
            pass
        return active

    def get_fps(self):
        """Returns int FPS for focused game, 0 if none active, or None if RTSS unavailable."""
        if not self.available:
            if time.monotonic() - self._last_open_attempt >= 10.0:
                self._open()
            if not self.available:
                return None

        active = self._read_active_entries()
        if not active:
            return 0

        # Prefer whichever active entry matches the foreground window - this
        # is what makes it "just work" for any game, not one hardcoded title.
        fg_pid = get_foreground_pid()
        if fg_pid is not None and fg_pid in active:
            return active[fg_pid]

        # Fallback: if RTSS is only tracking one active process right now,
        # use it even if the foreground-window match failed (this covers
        # some exclusive-fullscreen setups where the reported foreground
        # window belongs to a launcher/overlay process instead of the game).
        if len(active) == 1:
            return next(iter(active.values()))

        return 0


# ============================================================
# NETWORK SPEED (download / upload in bytes per second)
# ============================================================
class NetMeter:
    """Turns psutil's cumulative byte counters into bytes/second."""

    def __init__(self, interface=None):
        self.interface = interface
        if interface is not None and interface not in psutil.net_io_counters(pernic=True):
            print(f"Network adapter {interface!r} not found - summing all adapters instead.")
            print("Available:", ", ".join(psutil.net_io_counters(pernic=True).keys()))
            self.interface = None
        self.last_rx, self.last_tx = self._counters()
        self.last_t = time.monotonic()

    def _counters(self):
        try:
            per_nic = psutil.net_io_counters(pernic=True)
        except Exception:
            return None, None
        if self.interface is not None:
            c = per_nic.get(self.interface)
            return (c.bytes_recv, c.bytes_sent) if c else (None, None)
        if not per_nic:
            return None, None
        rx = tx = 0
        found = False
        for name, c in per_nic.items():
            if "loopback" in name.lower() or name.lower() == "lo":
                continue
            rx += c.bytes_recv
            tx += c.bytes_sent
            found = True
        return (rx, tx) if found else (None, None)

    def read(self):
        """Returns (down_bytes_per_s, up_bytes_per_s) as ints, or (None, None) if unavailable."""
        rx, tx = self._counters()
        now = time.monotonic()
        if rx is None or tx is None:
            self.last_rx, self.last_tx, self.last_t = None, None, now
            return None, None
        if self.last_rx is None or self.last_tx is None:
            self.last_rx, self.last_tx, self.last_t = rx, tx, now
            return 0, 0
        dt = now - self.last_t
        if dt <= 0:
            return None, None
        down = max(0, int(round((rx - self.last_rx) / dt)))   # max(0, ...) handles counter resets
        up = max(0, int(round((tx - self.last_tx) / dt)))
        self.last_rx, self.last_tx, self.last_t = rx, tx, now
        return down, up


# ============================================================
# SINGLE-INSTANCE LOCK & WINDOWS UPTIME / LOCAL TIME
# ============================================================
ERROR_ALREADY_EXISTS = 183
MUTEX_NAME = "Local\\PicoSystemMonitorMutex"


def acquire_single_instance():
    """Return a mutex handle on Windows, or None if another instance is running."""
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return True
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        return handle
    except Exception:
        return True


def release_single_instance(handle):
    """Release the Windows single-instance mutex if held."""
    if sys.platform != "win32" or not handle or handle is True:
        return
    try:
        ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        pass


def get_uptime_seconds():
    """Return Windows/OS uptime in whole seconds, or -1 if unavailable."""
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.GetTickCount64.restype = ctypes.c_uint64
            return int(kernel32.GetTickCount64() // 1000)
        except Exception:
            pass
    try:
        return max(0, int(time.time() - psutil.boot_time()))
    except Exception:
        return -1


def get_local_datetime_str():
    """Return PC local date/time string as 'YYYY-MM-DD HH:MM:SS Day'."""
    try:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S %a")
    except Exception:
        return time.strftime("%Y-%m-%d %H:%M:%S %a")


def get_cpu_usage():
    """Return overall CPU usage percentage as int, or None if unavailable."""
    try:
        return max(0, min(100, int(round(psutil.cpu_percent(interval=None)))))
    except Exception:
        return None


def get_ram_usage():
    """Return physical RAM usage percentage as int, or None if unavailable."""
    try:
        return max(0, min(100, int(round(psutil.virtual_memory().percent))))
    except Exception:
        return None


def wire_int(val):
    """Encode a real integer reading, or -1 when unavailable."""
    return -1 if val is None else int(val)


def sleep_for_next_tick(interval):
    """Sleep until the next update tick, aligning 1s loops to whole seconds."""
    if interval == 1.0:
        frac = time.time() % 1.0
        delay = (1.02 - frac) if frac < 0.90 else (2.02 - frac)
        time.sleep(max(0.1, delay))
    else:
        time.sleep(interval)


# ============================================================
# MAIN LOOP
# ============================================================
def main():
    instance_mutex = acquire_single_instance()
    if instance_mutex is None:
        print("Pico System Monitor is already running.")
        return 0

    gpu_handle = init_gpu()

    rtss = RTSSReader()
    if rtss.available:
        print("RTSS shared memory connected - FPS will follow whatever game is in focus.")
    else:
        print("RTSS not available - FPS will show as 0 until it's installed/running.")

    net = NetMeter(NET_INTERFACE)

    # Prime psutil's CPU counter - the first call always returns 0.0/garbage.
    psutil.cpu_percent(interval=None)
    time.sleep(0.2)

    ser = connect_to_pico()

    print("Streaming stats to Pico. Press Ctrl+C to stop.")
    try:
        while True:
            cpu_usage = get_cpu_usage()
            ram_usage = get_ram_usage()
            gpu_usage, gpu_temp = get_gpu_stats(gpu_handle)
            fps = rtss.get_fps()
            net_down, net_up = net.read()
            local_dt = get_local_datetime_str()
            uptime_s = get_uptime_seconds()

            line = (
                f"{wire_int(gpu_usage)},{wire_int(gpu_temp)},"
                f"{wire_int(cpu_usage)},{wire_int(ram_usage)},"
                f"{wire_int(fps)},{wire_int(net_down)},{wire_int(net_up)},"
                f"{local_dt},{uptime_s}\n"
            )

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

            sleep_for_next_tick(SEND_INTERVAL)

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
        release_single_instance(instance_mutex)


if __name__ == "__main__":
    sys.exit(main())
