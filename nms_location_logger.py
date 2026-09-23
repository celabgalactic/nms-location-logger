#!/usr/bin/env python3
"""
NMS Location Logger
-------------------
Watches a No Man's Sky save directory, finds the most recently modified save
file, decodes the player's galaxy and galactic coordinates, and appends them to
a log file. Repeats on a configurable interval.

No third-party dependencies required (pure standard library).
"""

import configparser
import json
import os
import struct
import sys
import time
from datetime import datetime
from pathlib import Path

APP_NAME = "NMS Location Logger"
APP_VERSION = "1.0.0"

# NMS save container: repeating 16-byte chunk header then LZ4-block payload.
NMS_MAGIC = 0xFEEDA1E5

# Voxel -> display offsets.
# Signal-booster ("galactic") coordinates:
COORD_OFFSET_XZ = 2047
COORD_OFFSET_Y = 127
# Portal glyph address:
PORTAL_OFFSET_XZ = 2049
PORTAL_OFFSET_Y = 129

DEFAULT_GALAXIES = [
    "Euclid", "Hilbert Dimension", "Calypso", "Hesperius Dimension",
    "Hyades", "Ickjamatew", "Budullangr", "Kikolgallr",
    "Eltiensleen", "Eissentam", "Elkupalos", "Aptarkaba",
    "Ontiniangp", "Odiwagiri", "Ogtialabi", "Muhacksonto",
    "Hitonskyer", "Rerasmutul", "Isdoraijung", "Doctinawyra",
    "Loychazinq", "Zukasizawa", "Ekwathore", "Yeberhahne",
    "Twerbetek", "Sivarates", "Eajerandal", "Aldukesci",
    "Wotyarogii", "Sudzerbal", "Maupenzhay", "Sugceahi",
]


# --------------------------------------------------------------------------
# Small console logger
# --------------------------------------------------------------------------

def say(msg, level="INFO"):
    print("{} [{}] {}".format(
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"), level, msg), flush=True)


# --------------------------------------------------------------------------
# Windows file-lock detection
# --------------------------------------------------------------------------

def is_file_locked(path):
    """
    Return True if another process holds the file in a way that prevents an
    exclusive open. On Windows this uses CreateFileW with dwShareMode = 0,
    requesting GENERIC_READ only (nothing is ever written).

    On non-Windows platforms advisory locking isn't equivalent, so this always
    returns False and we rely on the read-validate-restat checks instead.
    """
    if os.name != "nt":
        return False

    import ctypes
    from ctypes import wintypes

    GENERIC_READ = 0x80000000
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    ERROR_SHARING_VIOLATION = 32
    ERROR_LOCK_VIOLATION = 33
    ERROR_ACCESS_DENIED = 5

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE

    handle = k32.CreateFileW(
        str(path), GENERIC_READ, 0, None, OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL, None,
    )

    if not handle or handle == INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        return err in (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION,
                       ERROR_ACCESS_DENIED)

    k32.CloseHandle(handle)
    return False


# --------------------------------------------------------------------------
# LZ4 block decompression (pure Python fallback; uses lz4 module if present)
# --------------------------------------------------------------------------

try:
    import lz4.block as _lz4_block  # type: ignore
except Exception:
    _lz4_block = None


def _lz4_decompress_py(src, expected_size):
    """Minimal LZ4 block-format decompressor."""
    dst = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1

        literal_len = token >> 4
        if literal_len == 15:
            while True:
                b = src[i]
                i += 1
                literal_len += b
                if b != 255:
                    break

        dst += src[i:i + literal_len]
        i += literal_len

        if i >= n:
            break

        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0:
            raise ValueError("invalid LZ4 stream (zero match offset)")

        match_len = token & 0x0F
        if match_len == 15:
            while True:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        match_len += 4

        start = len(dst) - offset
        if start < 0:
            raise ValueError("invalid LZ4 stream (match before start)")
        for j in range(match_len):
            dst.append(dst[start + j])

    if expected_size and len(dst) != expected_size:
        raise ValueError("LZ4 size mismatch: got {}, expected {}".format(
            len(dst), expected_size))
    return bytes(dst)


def lz4_decompress(src, expected_size):
    if _lz4_block is not None:
        try:
            return _lz4_block.decompress(src, uncompressed_size=expected_size)
        except Exception:
            pass
    return _lz4_decompress_py(src, expected_size)


# --------------------------------------------------------------------------
# Save file decoding
# --------------------------------------------------------------------------

def decode_save_bytes(raw):
    """Turn raw .hg bytes into a parsed JSON object."""
    if len(raw) < 4:
        raise ValueError("file too small")

    first_magic = struct.unpack_from("<I", raw, 0)[0]

    if first_magic == NMS_MAGIC:
        out = bytearray()
        pos = 0
        total = len(raw)
        while pos + 16 <= total:
            magic, comp_size, decomp_size, _pad = struct.unpack_from(
                "<IIII", raw, pos)
            if magic != NMS_MAGIC:
                raise ValueError(
                    "bad chunk magic at offset {} (file still being written?)"
                    .format(pos))
            pos += 16
            if pos + comp_size > total:
                raise ValueError("truncated chunk (file still being written?)")
            chunk = raw[pos:pos + comp_size]
            pos += comp_size
            if comp_size == decomp_size:
                out += chunk          # stored uncompressed
            else:
                out += lz4_decompress(chunk, decomp_size)
        payload = bytes(out)
    else:
        # Older / uncompressed save
        payload = raw

    payload = payload.rstrip(b"\x00").strip()
    if not payload.startswith(b"{"):
        raise ValueError("decoded payload is not JSON")

    text = payload.decode("utf-8", errors="replace")
    return json.loads(text)


# --------------------------------------------------------------------------
# Locating the player's UniverseAddress inside the (obfuscated) JSON
# --------------------------------------------------------------------------

GALACTIC_FIELDS = ("VoxelX", "VoxelY", "VoxelZ", "SolarSystemIndex",
                   "PlanetIndex")


def _is_galactic_address(node):
    """A GalacticAddress is a dict of exactly 5 integer members."""
    if not isinstance(node, dict) or len(node) != 5:
        return False
    return all(isinstance(v, int) and not isinstance(v, bool)
               for v in node.values())


def _is_universe_address(node):
    """A UniverseAddress is {RealityIndex: int, GalacticAddress: {...}}."""
    if not isinstance(node, dict) or len(node) != 2:
        return False
    ints = [v for v in node.values()
            if isinstance(v, int) and not isinstance(v, bool)]
    dicts = [v for v in node.values() if _is_galactic_address(v)]
    return len(ints) == 1 and len(dicts) == 1


def _read_universe_address(node):
    """Extract the numbers from a UniverseAddress-shaped dict."""
    reality_index = None
    galactic = None
    for key, value in node.items():
        if _is_galactic_address(value):
            galactic = (key, value)
        elif isinstance(value, int) and not isinstance(value, bool):
            reality_index = value

    # Prefer real field names when the save isn't obfuscated.
    if all(name in galactic[1] for name in GALACTIC_FIELDS):
        values = [galactic[1][name] for name in GALACTIC_FIELDS]
        named = True
    else:
        # Obfuscated: NMS always serialises the members in this order.
        values = list(galactic[1].values())
        named = False

    vx, vy, vz, ssi, pi = values
    return {
        "RealityIndex": reality_index,
        "VoxelX": vx, "VoxelY": vy, "VoxelZ": vz,
        "SolarSystemIndex": ssi, "PlanetIndex": pi,
        "_named_keys": named,
    }


def _find_universe_addresses(node, through_list=False, depth=0):
    """
    Walk the whole tree (dicts and lists, any depth) and yield every
    UniverseAddress-shaped dict found, tagged with:
      - depth: how many dict/list steps down from the save root
      - order: a tuple capturing the key-order path, so entries that appear
               earlier in the JSON (i.e. declared earlier in the game's
               struct) sort first
      - through_list: True if any ancestor was a list element rather than a
               plain dict field. Save-history / base-building / teleport-log
               entries are almost always stored as lists, so these are
               deprioritised - the player's *current* UniverseAddress is a
               direct struct field.
    """
    if isinstance(node, dict):
        if _is_universe_address(node):
            yield (depth, through_list, node)
            return  # a UniverseAddress dict has no further nested addresses
        for index, (_key, value) in enumerate(node.items()):
            yield from _find_universe_addresses(
                value, through_list, depth + 1)
    elif isinstance(node, list):
        for item in node:
            yield from _find_universe_addresses(item, True, depth + 1)


def find_player_address(save):
    """
    Find PlayerStateData.UniverseAddress without relying on obfuscated key
    names (they change between game versions) and without assuming a fixed
    nesting depth (some save formats wrap PlayerStateData inside an extra
    container).

    A save typically contains many UniverseAddress-shaped dicts - base
    building history, teleport endpoints, freighter position, etc. - so a
    plain "find any match" is not enough. Preference order:
      1. Reached only through dict fields (never through a list) - history/
         base entries are stored as lists, the live player state is not.
      2. Shallowest match.
      3. Earliest in JSON key order (the game serialises UniverseAddress as
         one of the first fields of PlayerStateData).
    """
    if not isinstance(save, dict):
        raise ValueError("unexpected save structure")

    # Fast path for unobfuscated / manually-edited saves.
    psd = save.get("PlayerStateData")
    if isinstance(psd, dict) and _is_universe_address(psd.get("UniverseAddress")):
        return _read_universe_address(psd["UniverseAddress"])

    candidates = list(_find_universe_addresses(save))
    if not candidates:
        raise ValueError(
            "could not locate the player's UniverseAddress in the save")

    candidates.sort(key=lambda c: (c[1], c[0]))  # through_list, then depth
    _depth, through_list, node = candidates[0]
    if through_list:
        say("Only found UniverseAddress entries inside list containers; "
            "using the first one, but this save format may need a closer "
            "look.", "WARN")
    return _read_universe_address(node)


def sanity_check(addr):
    """Basic range validation; returns a warning string or None."""
    problems = []
    if not (-2048 <= addr["VoxelX"] <= 2047):
        problems.append("VoxelX out of range")
    if not (-128 <= addr["VoxelY"] <= 127):
        problems.append("VoxelY out of range")
    if not (-2048 <= addr["VoxelZ"] <= 2047):
        problems.append("VoxelZ out of range")
    if not (0 <= addr["SolarSystemIndex"] <= 0xFFF):
        problems.append("SolarSystemIndex out of range")
    if not (0 <= addr["PlanetIndex"] <= 15):
        problems.append("PlanetIndex out of range")
    return "; ".join(problems) if problems else None


# --------------------------------------------------------------------------
# Coordinate formatting
# --------------------------------------------------------------------------

def galactic_coordinates(addr):
    """Signal-booster style string, e.g. 042F:0079:0D55:0038."""
    x = (addr["VoxelX"] + COORD_OFFSET_XZ) & 0xFFF
    y = (addr["VoxelY"] + COORD_OFFSET_Y) & 0xFF
    z = (addr["VoxelZ"] + COORD_OFFSET_XZ) & 0xFFF
    s = addr["SolarSystemIndex"] & 0xFFF
    return "{:04X}:{:04X}:{:04X}:{:04X}".format(x, y, z, s)


def portal_address(addr):
    """12-digit portal glyph address: P SSS YY ZZZ XXX."""
    x = (addr["VoxelX"] + PORTAL_OFFSET_XZ) & 0xFFF
    y = (addr["VoxelY"] + PORTAL_OFFSET_Y) & 0xFF
    z = (addr["VoxelZ"] + PORTAL_OFFSET_XZ) & 0xFFF
    s = addr["SolarSystemIndex"] & 0xFFF
    p = addr["PlanetIndex"] & 0xF
    return "{:01X}{:03X}{:02X}{:03X}{:03X}".format(p, s, y, z, x)


def galaxy_name(index, galaxy_list):
    if index is None:
        return "Unknown"
    if 0 <= index < len(galaxy_list):
        return galaxy_list[index]
    return "Galaxy #{}".format(index + 1)


def load_galaxy_list(base_dir):
    """Optional galaxies.txt override: one galaxy name per line, in order."""
    path = Path(base_dir) / "galaxies.txt"
    if path.is_file():
        try:
            names = [ln.strip() for ln in
                     path.read_text(encoding="utf-8").splitlines()
                     if ln.strip() and not ln.strip().startswith("#")]
            if names:
                say("Loaded {} galaxy names from {}".format(len(names), path))
                return names
        except Exception as exc:
            say("Could not read {}: {}".format(path, exc), "WARN")
    return list(DEFAULT_GALAXIES)


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "paths": {
        "save_directory": r"%APPDATA%\HelloGames\NMS",
        "save_file_pattern": "save*.hg",
        "search_subfolders": "true",
        "output_file": r"%USERPROFILE%\Documents\NMSLocationLog.txt",
    },
    "schedule": {
        "interval_minutes": "5",
        "lock_retry_seconds": "15",
        "initial_backoff_seconds": "0.5",
        "max_backoff_seconds": "4.0",
    },
    "output": {
        "timestamp_format": "%Y-%m-%d %H:%M:%S",
        "log_only_on_change": "false",
        "write_header": "true",
    },
}


class Config(object):
    def __init__(self, path):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_dict(DEFAULT_CONFIG)
        if Path(path).is_file():
            parser.read(path, encoding="utf-8")
            say("Using configuration file: {}".format(path))
        else:
            say("No config file at {} - using built-in defaults."
                .format(path), "WARN")

        p, s, o = parser["paths"], parser["schedule"], parser["output"]

        self.save_directory = Path(os.path.expandvars(
            p.get("save_directory").strip()))
        self.save_file_pattern = p.get("save_file_pattern").strip()
        self.search_subfolders = p.getboolean("search_subfolders")
        self.output_file = Path(os.path.expandvars(
            p.get("output_file").strip()))

        self.interval_minutes = max(0.1, s.getfloat("interval_minutes"))
        self.lock_retry_seconds = max(1.0, s.getfloat("lock_retry_seconds"))
        self.initial_backoff = max(0.05, s.getfloat("initial_backoff_seconds"))
        self.max_backoff = max(self.initial_backoff,
                               s.getfloat("max_backoff_seconds"))

        self.timestamp_format = o.get("timestamp_format")
        self.log_only_on_change = o.getboolean("log_only_on_change")
        self.write_header = o.getboolean("write_header")


# --------------------------------------------------------------------------
# Save discovery and safe reading
# --------------------------------------------------------------------------

def find_latest_save(cfg):
    if not cfg.save_directory.is_dir():
        raise FileNotFoundError(
            "Save directory does not exist: {}".format(cfg.save_directory))

    it = (cfg.save_directory.rglob(cfg.save_file_pattern)
          if cfg.search_subfolders
          else cfg.save_directory.glob(cfg.save_file_pattern))

    candidates = []
    for f in it:
        if not f.is_file():
            continue
        if f.name.lower().startswith("mf_"):   # metadata companion files
            continue
        try:
            candidates.append((f.stat().st_mtime, f))
        except OSError:
            continue

    if not candidates:
        raise FileNotFoundError(
            "No files matching '{}' under {}".format(
                cfg.save_file_pattern, cfg.save_directory))

    candidates.sort(key=lambda t: t[0], reverse=True)
    return candidates[0][1]


def read_save_with_backoff(path, cfg):
    """
    Read and decode the save, retrying with exponential back-off while the game
    holds the file open or while the contents are mid-write.

    Gives up after cfg.lock_retry_seconds and returns None.
    """
    deadline = time.monotonic() + cfg.lock_retry_seconds
    delay = cfg.initial_backoff
    attempt = 0
    last_error = None

    while True:
        attempt += 1
        try:
            if is_file_locked(path):
                raise IOError("file is locked by another process")

            stat_before = path.stat()
            with open(path, "rb") as fh:
                raw = fh.read()
            stat_after = path.stat()

            if (stat_before.st_mtime_ns != stat_after.st_mtime_ns
                    or stat_before.st_size != stat_after.st_size):
                raise IOError("file changed while being read")

            save = decode_save_bytes(raw)      # also validates completeness
            if attempt > 1:
                say("Read succeeded on attempt {}.".format(attempt))
            return save

        except Exception as exc:
            last_error = exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                say("Giving up after {:.0f}s: {}".format(
                    cfg.lock_retry_seconds, last_error), "WARN")
                return None
            wait = min(delay, remaining)
            say("Attempt {} failed ({}). Retrying in {:.1f}s..."
                .format(attempt, exc, wait), "WARN")
            time.sleep(wait)
            delay = min(delay * 2.0, cfg.max_backoff)


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def append_log(cfg, line):
    cfg.output_file.parent.mkdir(parents=True, exist_ok=True)
    new_file = not cfg.output_file.exists() or cfg.output_file.stat().st_size == 0
    with open(cfg.output_file, "a", encoding="utf-8", newline="\r\n") as fh:
        if new_file and cfg.write_header:
            fh.write("# {} v{} - location log started {}\n".format(
                APP_NAME, APP_VERSION,
                datetime.now().strftime(cfg.timestamp_format)))
            fh.write("# Timestamp | Save | Galaxy | Galactic Coordinates | "
                     "Portal Address | System | Planet | Voxel(X,Y,Z)\n")
        fh.write(line + "\n")


def build_line(cfg, save_path, addr):
    return " | ".join([
        datetime.now().strftime(cfg.timestamp_format),
        save_path.name,
        "{} ({})".format(galaxy_name(addr["RealityIndex"], cfg.galaxies),
                         (addr["RealityIndex"] or 0) + 1),
        galactic_coordinates(addr),
        portal_address(addr),
        "SSI {}".format(addr["SolarSystemIndex"]),
        "Planet {}".format(addr["PlanetIndex"]),
        "Voxel {},{},{}".format(addr["VoxelX"], addr["VoxelY"], addr["VoxelZ"]),
    ])


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

def do_one_cycle(cfg, state):
    try:
        save_path = find_latest_save(cfg)
    except Exception as exc:
        say(str(exc), "ERROR")
        return

    say("Most recent save: {}".format(save_path))

    save = read_save_with_backoff(save_path, cfg)
    if save is None:
        return

    try:
        addr = find_player_address(save)
    except Exception as exc:
        say("Could not read location: {}".format(exc), "ERROR")
        return

    warning = sanity_check(addr)
    if warning:
        say("Values look unusual ({}). The save format may have changed."
            .format(warning), "WARN")

    signature = (addr["RealityIndex"], addr["VoxelX"], addr["VoxelY"],
                 addr["VoxelZ"], addr["SolarSystemIndex"], addr["PlanetIndex"])
    if cfg.log_only_on_change and signature == state.get("last"):
        say("Location unchanged - not logged.")
        return
    state["last"] = signature

    line = build_line(cfg, save_path, addr)
    try:
        append_log(cfg, line)
    except Exception as exc:
        say("Could not write to log file: {}".format(exc), "ERROR")
        return
    say("Logged: " + line)


def base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


def main(argv):
    config_path = Path(argv[1]) if len(argv) > 1 else base_dir() / "config.ini"

    say("{} v{} starting.".format(APP_NAME, APP_VERSION))
    cfg = Config(config_path)
    cfg.galaxies = load_galaxy_list(base_dir())

    say("Save directory : {}".format(cfg.save_directory))
    say("Output log     : {}".format(cfg.output_file))
    say("Interval       : {} minute(s)".format(cfg.interval_minutes))
    say("Lock retry     : up to {:.0f}s with back-off"
        .format(cfg.lock_retry_seconds))
    say("Press Ctrl+C to stop.")

    interval = cfg.interval_minutes * 60.0
    state = {}

    try:
        while True:
            started = time.monotonic()
            do_one_cycle(cfg, state)
            elapsed = time.monotonic() - started
            sleep_for = max(1.0, interval - elapsed)
            say("Next check in {:.0f}s.".format(sleep_for))
            time.sleep(sleep_for)
    except KeyboardInterrupt:
        say("Stopped by user.")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
