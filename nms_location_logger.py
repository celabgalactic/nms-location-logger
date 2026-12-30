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
import math
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

APP_NAME = "NMS Location Logger"
APP_VERSION = "3.03"

# Allowed fleetType values (case-insensitive on input; this is the canonical
# casing used when the value is sent on).
FLEET_TYPES = [
    "Explorer", "Shuttle", "Fighter", "Hauler", "Exotic",
    "Living Ship", "Solar", "Sentinel", "Freighter", "Corvette",
]

DEFAULT_FLEET_TYPE = "Shuttle"             # used when no fleetType is given
DEFAULT_STATUS = "Surveying system"        # used when no status is given

FLEET_UPDATE_URL_BASE = "https://fleet.nms-agt.com/"

# Limits shared by the config loader and the configuration window.
MIN_INTERVAL_MINUTES = 1     # shortest allowed check interval, whole minutes
TEXT_FIELD_MAX = 42          # fleetname
STATUS_MAX = 25
PC_APP_KEY_LENGTH = 16       # pcappkey: exactly this many letters/digits
_PC_APP_KEY_RE = re.compile(r"[A-Za-z0-9]{%d}" % PC_APP_KEY_LENGTH)


def is_valid_pc_app_key(text):
    """True only for exactly 16 ASCII letters/digits, nothing else."""
    return _PC_APP_KEY_RE.fullmatch(text or "") is not None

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


def _find_universe_addresses(node, parent=None, through_list=False, depth=0):
    """
    Walk the whole tree (dicts and lists, any depth) and yield every
    UniverseAddress-shaped dict found, tagged with:
      - depth: how many dict/list steps down from the save root
      - through_list: True if any ancestor was a list element rather than a
               plain dict field. Save-history / base-building / teleport-log
               entries are almost always stored as lists, so these are
               deprioritised - the player's *current* UniverseAddress is a
               direct struct field.
      - node: the UniverseAddress-shaped dict itself.
      - parent: the dict that directly holds it (None if reached through a
               list). For the player's own UniverseAddress this parent is
               PlayerStateData, which lets other fields (e.g. SaveSummary)
               be recovered from the same container.
    """
    if isinstance(node, dict):
        if _is_universe_address(node):
            yield (depth, through_list, node, parent)
            return  # a UniverseAddress dict has no further nested addresses
        for _key, value in node.items():
            yield from _find_universe_addresses(
                value, node, through_list, depth + 1)
    elif isinstance(node, list):
        for item in node:
            yield from _find_universe_addresses(item, None, True, depth + 1)


def _find_player_candidates(save):
    """
    Shared search used by both find_player_address() and
    find_player_state_dict(): ranks every UniverseAddress-shaped dict in the
    save by (1) reached only through dict fields, never a list, then
    (2) shallowest depth - the player's live UniverseAddress is a direct
    struct field, unlike base-building/teleport history which is list-based.
    Returns the sorted candidate list: (depth, through_list, node, parent).
    """
    if not isinstance(save, dict):
        raise ValueError("unexpected save structure")
    candidates = list(_find_universe_addresses(save))
    if not candidates:
        raise ValueError(
            "could not locate the player's UniverseAddress in the save")
    candidates.sort(key=lambda c: (c[1], c[0]))  # through_list, then depth
    return candidates


def find_player_address(save):
    """
    Find PlayerStateData.UniverseAddress without relying on obfuscated key
    names (they change between game versions) and without assuming a fixed
    nesting depth (some save formats wrap PlayerStateData inside an extra
    container). See _find_universe_addresses() for the ranking rules.
    """
    # Fast path for unobfuscated / manually-edited saves.
    if isinstance(save, dict):
        psd = save.get("PlayerStateData")
        if isinstance(psd, dict) and _is_universe_address(
                psd.get("UniverseAddress")):
            return _read_universe_address(psd["UniverseAddress"])

    candidates = _find_player_candidates(save)
    _depth, through_list, node, _parent = candidates[0]
    if through_list:
        say("Only found UniverseAddress entries inside list containers; "
            "using the first one, but this save format may need a closer "
            "look.", "WARN")
    return _read_universe_address(node)


def find_player_state_dict(save):
    """
    Return the PlayerStateData dict itself (the parent of the player's live
    UniverseAddress), or None if it can't be identified reliably - e.g. the
    only matches found were inside list containers, in which case there is
    no trustworthy "PlayerStateData" parent to point to.
    """
    if isinstance(save, dict):
        psd = save.get("PlayerStateData")
        if isinstance(psd, dict) and _is_universe_address(
                psd.get("UniverseAddress")):
            return psd

    try:
        candidates = _find_player_candidates(save)
    except ValueError:
        return None
    _depth, through_list, _node, parent = candidates[0]
    if through_list or parent is None:
        return None
    return parent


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
# Save summary ("notes") extraction
# --------------------------------------------------------------------------

# The game's own save-select-screen summary text lives directly on
# PlayerStateData under an obfuscated key that is stable for a given game
# build but changes between updates (Hello Games re-obfuscates on release).
# 'vxi' is correct as of the game version this was written against.
# If a future update changes it, override save_summary_key in config.ini
# under [advanced] rather than needing a code change.
DEFAULT_SAVE_SUMMARY_KEY = "vxi"


def extract_notes(save, cfg, max_len=50):
    """
    Best-effort read of the save's SaveSummary text (what the game shows on
    the file-select/loading screen) for use as the 'notes' value. Returns
    None if it can't be found, so the caller can fall back to "Null".
    """
    psd = find_player_state_dict(save)
    if not psd:
        return None
    value = psd.get(cfg.save_summary_key)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > max_len:
        text = text[:max_len]
    return text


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
    "fleet": {
        "pcappkey": "",
        "fleetname": "",
        "fleettype": "",
        "status": "",
        "updateurl": "N",
    },
    "advanced": {
        "save_summary_key": DEFAULT_SAVE_SUMMARY_KEY,
        "url_timeout_seconds": "10",
    },
}


# --------------------------------------------------------------------------
# Fleet-tracker config field validation
# --------------------------------------------------------------------------

def _clip(value, max_len, field_name):
    """Truncate value to max_len characters, warning if it had to."""
    if value is not None and len(value) > max_len:
        say("{} is longer than {} characters; truncating."
            .format(field_name, max_len), "WARN")
        return value[:max_len]
    return value


def _validate_pc_app_key(raw):
    """Exactly 16 letters/digits. Returns None if missing or invalid."""
    if not raw:
        return None
    if is_valid_pc_app_key(raw):
        return raw
    say("pcappkey in config.ini must be exactly {} letters and numbers; "
        "ignoring the value provided.".format(PC_APP_KEY_LENGTH), "WARN")
    return None


def _validate_fleet_type(raw):
    """Case-insensitive match against FLEET_TYPES. Returns None if no match."""
    if not raw:
        return None
    for canonical in FLEET_TYPES:
        if raw.strip().lower() == canonical.lower():
            return canonical
    say("fleetType '{}' is not one of: {}; ignoring it."
        .format(raw, ", ".join(FLEET_TYPES)), "WARN")
    return None


def _validate_yn(raw):
    """Must be Y or N (any case). Anything else, including missing, is N."""
    if raw:
        upper = raw.strip().upper()
        if upper in ("Y", "N"):
            return upper
        say("updateURL must be Y or N; got '{}' - defaulting to N."
            .format(raw), "WARN")
    return "N"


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

        requested_interval = s.getfloat("interval_minutes")
        if requested_interval < MIN_INTERVAL_MINUTES:
            say("interval_minutes = {} is below the {}-minute minimum; "
                "using {} minute(s) instead."
                .format(requested_interval, MIN_INTERVAL_MINUTES,
                        MIN_INTERVAL_MINUTES), "WARN")
            self.interval_minutes = float(MIN_INTERVAL_MINUTES)
        else:
            self.interval_minutes = requested_interval
        self.lock_retry_seconds = max(1.0, s.getfloat("lock_retry_seconds"))
        self.initial_backoff = max(0.05, s.getfloat("initial_backoff_seconds"))
        self.max_backoff = max(self.initial_backoff,
                               s.getfloat("max_backoff_seconds"))

        self.timestamp_format = o.get("timestamp_format")
        self.log_only_on_change = o.getboolean("log_only_on_change")
        self.write_header = o.getboolean("write_header")

        fl = parser["fleet"]
        adv = parser["advanced"]

        # travellername / password are no longer used; if an old config.ini
        # still has them they are simply ignored.
        self.pcappkey = _validate_pc_app_key(fl.get("pcappkey", "").strip())

        fleetname = fl.get("fleetname", "").strip() or None
        self.fleetname = _clip(fleetname, 42, "fleetName") or "Null"

        self.fleettype = _validate_fleet_type(
            fl.get("fleettype", "").strip()) or DEFAULT_FLEET_TYPE

        status = fl.get("status", "").strip() or None
        self.status = _clip(status, STATUS_MAX, "status") or DEFAULT_STATUS

        requested_update = _validate_yn(fl.get("updateurl", "").strip())
        if requested_update == "Y" and self.pcappkey is None:
            say("updateURL was Y but pcappkey is missing or invalid; "
                "forcing updateURL to N.", "WARN")
            self.update_url = "N"
        else:
            self.update_url = requested_update

        self.save_summary_key = (
            adv.get("save_summary_key", "").strip() or DEFAULT_SAVE_SUMMARY_KEY)
        self.url_timeout_seconds = max(1.0, adv.getfloat("url_timeout_seconds"))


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
# Fleet-tracker URL update
# --------------------------------------------------------------------------

FLEET_REQUEST_LOG_FILENAME = "FleetTrackerSendRequest.log"


def append_fleet_request_log(cfg, timestamp_str, url, status_text):
    """
    Record every fleet-tracker send attempt: timestamp, the exact URL sent,
    and either the HTTP response status or a clear "no response" note.
    Lives next to the main output_file, filename is fixed.
    """
    log_path = cfg.output_file.parent / FLEET_REQUEST_LOG_FILENAME
    log_path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not log_path.exists() or log_path.stat().st_size == 0
    with open(log_path, "a", encoding="utf-8", newline="\r\n") as fh:
        if new_file:
            fh.write("# {} v{} - fleet tracker request log started {}\n"
                      .format(APP_NAME, APP_VERSION, timestamp_str))
            fh.write("# Timestamp | URL Sent | Response\n")
        fh.write("{} | {} | {}\n".format(timestamp_str, url, status_text))


def build_update_url(cfg, addr, notes):
    """
    Build the fleet-tracker URL. Parameter order: pcAppKey, coordinate,
    galaxyNumber, fleetName, fleetType, status, notes.
    """
    params = [
        ("pcAppKey", cfg.pcappkey or ""),
        ("coordinate", galactic_coordinates(addr)),
        ("galaxyNumber", str((addr["RealityIndex"] or 0) + 1)),
        ("fleetName", cfg.fleetname),
        ("fleetType", cfg.fleettype),
        ("status", cfg.status),
        ("notes", notes),
    ]
    # safe="" percent-encodes every reserved character (& = # ? / + % space
    # and so on) so no value can alter the URL's structure; text is UTF-8.
    query = urllib.parse.urlencode(
        params, safe="", encoding="utf-8", quote_via=urllib.parse.quote)
    return FLEET_UPDATE_URL_BASE + "?" + query


def send_fleet_update(cfg, addr, notes):
    """
    Fire the fleet-tracker URL. Never raises - failures are logged only.
    Every attempt (success or failure) is also recorded, with the exact URL
    sent and the outcome, in FleetTrackerSendRequest.log.

    Returns True if the server answered at all (any HTTP status, including an
    error status) and False if no response was received.
    """
    url = build_update_url(cfg, addr, notes)
    timestamp_str = datetime.now().strftime(cfg.timestamp_format)
    responded = True

    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "{}/{}".format(APP_NAME, APP_VERSION)})
        with urllib.request.urlopen(
                request, timeout=cfg.url_timeout_seconds) as response:
            status_text = "HTTP {}".format(response.status)
            say("Fleet update sent (HTTP {}).".format(response.status))
    except urllib.error.HTTPError as exc:
        status_text = "HTTP {} (error response)".format(exc.code)
        say("Fleet update server returned HTTP {}: {}"
            .format(exc.code, exc.reason), "WARN")
    except Exception as exc:
        responded = False
        status_text = "No response received ({})".format(exc)
        say("Could not send fleet update: {}".format(exc), "WARN")

    try:
        append_fleet_request_log(cfg, timestamp_str, url, status_text)
    except Exception as exc:
        say("Could not write to {}: {}".format(
            FLEET_REQUEST_LOG_FILENAME, exc), "ERROR")
    return responded


# --------------------------------------------------------------------------
# Configuration window
# --------------------------------------------------------------------------

GUI_ICON_FILENAME = "AGTicon.png"   # looked up in the application directory
GUI_ICON_MAX_PX = 300               # largest the icon is drawn; bigger files are scaled down

STATUS_CHOICES = [
    "Surveying system", "Leading", "In Transit", "ADF Patrol Mission",
    "Transit", "Exploring Region", "Special Mission", "Foundation Activity",
    "Company Activity", "Event Attendance",
]

COLOR_BLACK = "#000000"
COLOR_WHITE = "#FFFFFF"
COLOR_CRIMSON = "#DC143C"
COLOR_CRIMSON_DIM = "#5C0B1B"       # outline of fields while they are locked
COLOR_LABEL = "#FFB451"
COLOR_BUTTON = "#E25530"
COLOR_BUTTON_HOVER = "#F06A44"
COLOR_BUTTON_OFF_TEXT = "#8F3A20"
COLOR_ERROR = "#FF6B6B"

# Settings the window doesn't ask about. A new config file gets these values;
# when an existing file is edited, whatever it already holds is kept instead.
GUI_FIXED_SETTINGS = {
    ("paths", "save_file_pattern"): "save*.hg",
    ("schedule", "lock_retry_seconds"): "15",
    ("schedule", "initial_backoff_seconds"): "0.5",
    ("schedule", "max_backoff_seconds"): "4.0",
    ("output", "timestamp_format"): "%Y-%m-%d %H:%M:%S",
    ("output", "log_only_on_change"): "true",
    ("output", "write_header"): "true",
    ("advanced", "save_summary_key"): "vxi",
    ("advanced", "url_timeout_seconds"): "20",
}

GUI_EMPTY_VALUES = {
    "save_directory": "", "output_file": "", "interval": "5",
    "pcappkey": "", "fleetname": "",
    "fleettype": DEFAULT_FLEET_TYPE, "status": DEFAULT_STATUS,
}


def _strip_quotes(text):
    """Drop whitespace and one pair of surrounding quotes ("Copy as path")."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def read_existing_config_values(path):
    """
    Field values for the window from an existing config file, or None when
    there is no usable file (missing, unreadable, or empty).
    """
    path = Path(path)
    if not path.is_file():
        return None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
    except (configparser.Error, UnicodeDecodeError) as exc:
        say("Could not read {}: {} - showing an empty form.".format(path, exc),
            "WARN")
        return None
    if not parser.sections():
        return None

    def get(section, key, default=""):
        return parser.get(section, key, fallback=default).strip()

    interval = get("schedule", "interval_minutes", "5")
    try:
        number = float(interval)
        if number == int(number):
            interval = str(int(number))
    except (ValueError, OverflowError):
        pass

    fleettype = get("fleet", "fleettype")
    for canonical in FLEET_TYPES:
        if fleettype.lower() == canonical.lower():
            fleettype = canonical
            break
    else:
        fleettype = DEFAULT_FLEET_TYPE

    return {
        "save_directory": get("paths", "save_directory"),
        "output_file": get("paths", "output_file"),
        "interval": interval,
        "pcappkey": get("fleet", "pcappkey"),
        "fleetname": get("fleet", "fleetname"),
        "fleettype": fleettype,
        "status": get("fleet", "status") or DEFAULT_STATUS,
    }


def validate_gui_values(raw):
    """
    Check the window's field values. Returns (clean_values, None) on success
    or (None, message) describing what to fix.
    """
    save_dir = _strip_quotes(raw.get("save_directory", ""))
    if not save_dir:
        return None, ("NMS Save Directory is required. Enter the folder that "
                      "holds your save files.")

    output_file = _strip_quotes(raw.get("output_file", ""))
    if not output_file:
        return None, ("Log File is required. Enter the full path of the file "
                      "to append to.")
    if output_file[-1] in ("\\", "/"):
        return None, ("Log File must end with a file name, for example "
                      "NMSLocationLog.txt, not a folder.")

    interval_text = raw.get("interval", "").strip()
    if not re.fullmatch(r"[0-9]+", interval_text):
        return None, ("Interval must be a whole number of minutes, "
                      "{} or more.".format(MIN_INTERVAL_MINUTES))
    interval = int(interval_text)
    if interval < MIN_INTERVAL_MINUTES:
        return None, ("Interval must be at least {} minute(s)."
                      .format(MIN_INTERVAL_MINUTES))

    pc_app_key = raw.get("pcappkey", "").strip()
    if not is_valid_pc_app_key(pc_app_key):
        return None, ("PC App Key is required and must be exactly {} letters "
                      "and numbers.".format(PC_APP_KEY_LENGTH))

    fleetname = raw.get("fleetname", "").strip()
    if len(fleetname) > TEXT_FIELD_MAX:
        return None, "Fleet Name can be at most {} characters.".format(
            TEXT_FIELD_MAX)

    fleettype = raw.get("fleettype", "").strip() or DEFAULT_FLEET_TYPE
    if fleettype not in FLEET_TYPES:
        return None, "Choose a Fleet Type from the list."

    status = raw.get("status", "").strip() or DEFAULT_STATUS
    if len(status) > STATUS_MAX:
        return None, "Status can be at most {} characters.".format(STATUS_MAX)

    return {
        "save_directory": save_dir,
        "output_file": output_file,
        "interval": interval,
        "pcappkey": pc_app_key,
        "fleetname": fleetname,
        "fleettype": fleettype,
        "status": status,
        "updateurl": "Y",       # the key is mandatory, so updates are on
    }, None


def write_config_file(path, v):
    """
    Write the config file from validated window values (see
    validate_gui_values). Settings the window doesn't manage keep the value
    already in the file, or the built-in default for a new file. The write is
    atomic, so an interrupted save can't leave a half-written config.
    """
    path = Path(path)
    existing = configparser.ConfigParser(interpolation=None)
    if path.is_file():
        try:
            existing.read(path, encoding="utf-8")
        except (configparser.Error, UnicodeDecodeError):
            pass

    def fixed(section, key):
        default = GUI_FIXED_SETTINGS[(section, key)]
        return existing.get(section, key, fallback=default).strip() or default

    lines = [
        "; NMS Location Logger configuration.",
        "; Written by the AGT Location Logger window; safe to edit by hand too.",
        "",
        "[paths]",
        "save_directory = {}".format(v["save_directory"]),
        "save_file_pattern = {}".format(fixed("paths", "save_file_pattern")),
        "output_file = {}".format(v["output_file"]),
    ]
    if existing.has_option("paths", "search_subfolders"):
        lines.append("search_subfolders = {}".format(
            existing.get("paths", "search_subfolders").strip()))
    lines += [
        "",
        "[schedule]",
        "interval_minutes = {}".format(v["interval"]),
        "lock_retry_seconds = {}".format(fixed("schedule", "lock_retry_seconds")),
        "initial_backoff_seconds = {}".format(
            fixed("schedule", "initial_backoff_seconds")),
        "max_backoff_seconds = {}".format(
            fixed("schedule", "max_backoff_seconds")),
        "",
        "[output]",
        "timestamp_format = {}".format(fixed("output", "timestamp_format")),
        "log_only_on_change = {}".format(fixed("output", "log_only_on_change")),
        "write_header = {}".format(fixed("output", "write_header")),
        "",
        "[fleet]",
        "pcappkey = {}".format(v["pcappkey"]),
        "fleetname = {}".format(v["fleetname"]),
        "fleettype = {}".format(v["fleettype"]),
        "status = {}".format(v["status"]),
        "updateurl = {}".format(v["updateurl"]),
        "",
        "[advanced]",
        "save_summary_key = {}".format(fixed("advanced", "save_summary_key")),
        "url_timeout_seconds = {}".format(
            fixed("advanced", "url_timeout_seconds")),
    ]

    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    with open(temp_path, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(temp_path, path)


def _enable_dpi_awareness():
    """Keep the window sharp on scaled Windows displays."""
    if os.name != "nt":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _load_icon(tk, path, max_px):
    """
    Load the icon scaled to fit max_px. Uses Pillow for smooth scaling when it
    is installed; otherwise falls back to Tk's whole-number subsampling.
    Returns None if the file is missing or unreadable.
    """
    if not Path(path).is_file():
        return None
    try:
        try:
            from PIL import Image, ImageTk
            image = Image.open(path).convert("RGBA")
            scale = min(1.0, max_px / float(max(image.size)))
            if scale < 1.0:
                resample = getattr(Image, "Resampling", Image).LANCZOS
                image = image.resize(
                    (max(1, round(image.width * scale)),
                     max(1, round(image.height * scale))), resample)
            return ImageTk.PhotoImage(image)
        except ImportError:
            pass
        photo = tk.PhotoImage(file=str(path))
        factor = max(1, math.ceil(max(photo.width(), photo.height()) / max_px))
        return photo.subsample(factor) if factor > 1 else photo
    except Exception as exc:
        say("Could not load {}: {}".format(path, exc), "WARN")
        return None


def run_config_gui(config_path):
    """
    Show the configuration window. Returns "run" (continue and start logging)
    or "abort" (exit without touching the config file).

    With no existing config file every field is editable. With one, the fields
    are pre-filled and locked until EDIT is pressed. SAVE writes the file only
    if EDIT was used; either way it closes the window and starts logging.
    """
    import tkinter as tk
    from tkinter import messagebox, ttk

    config_path = Path(config_path)
    existing = read_existing_config_values(config_path)
    locked_at_start = existing is not None
    values = dict(GUI_EMPTY_VALUES)
    if existing:
        values.update(existing)

    _enable_dpi_awareness()
    root = tk.Tk()
    root.title("AGT Location Logger")
    root.configure(bg=COLOR_BLACK)
    root.resizable(False, False)

    body_font = ("Segoe UI", 10)
    hint_font = ("Segoe UI", 8, "italic")
    title_font = ("Segoe UI", 22, "bold")
    button_font = ("Segoe UI", 10, "bold")

    # Colours for the dropdown popup (a plain Tk listbox) and the combobox.
    root.option_add("*TCombobox*Listbox.background", COLOR_BLACK)
    root.option_add("*TCombobox*Listbox.foreground", COLOR_WHITE)
    root.option_add("*TCombobox*Listbox.selectBackground", COLOR_BUTTON)
    root.option_add("*TCombobox*Listbox.selectForeground", COLOR_WHITE)
    root.option_add("*TCombobox*Listbox.font", body_font)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(
        "AGT.TCombobox", fieldbackground=COLOR_BLACK, background=COLOR_BLACK,
        foreground=COLOR_WHITE, arrowcolor=COLOR_WHITE,
        bordercolor=COLOR_CRIMSON, lightcolor=COLOR_BLACK,
        darkcolor=COLOR_BLACK, selectbackground=COLOR_BLACK,
        selectforeground=COLOR_WHITE, insertcolor=COLOR_WHITE, padding=3)
    style.map(
        "AGT.TCombobox",
        fieldbackground=[("readonly", COLOR_BLACK), ("disabled", COLOR_BLACK)],
        background=[("active", COLOR_BLACK), ("disabled", COLOR_BLACK)],
        foreground=[("readonly", COLOR_WHITE), ("disabled", COLOR_WHITE)],
        selectbackground=[("readonly", COLOR_BLACK)],
        selectforeground=[("readonly", COLOR_WHITE)],
        arrowcolor=[("disabled", COLOR_CRIMSON_DIM)],
        bordercolor=[("disabled", COLOR_CRIMSON_DIM)],
        lightcolor=[("disabled", COLOR_BLACK)],
        darkcolor=[("disabled", COLOR_BLACK)])

    outer = tk.Frame(root, bg=COLOR_BLACK, highlightthickness=3,
                     highlightbackground=COLOR_CRIMSON,
                     highlightcolor=COLOR_CRIMSON)
    outer.pack(fill="both", expand=True)
    content = tk.Frame(outer, bg=COLOR_BLACK)
    content.pack(padx=30, pady=(14, 16))
    tk.Label(outer, text="Version {}".format(APP_VERSION), bg=COLOR_BLACK,
             fg=COLOR_LABEL, font=body_font).place(
        relx=1.0, x=-14, y=10, anchor="ne")

    icon_label = tk.Label(content, bg=COLOR_BLACK, bd=0)
    icon_label.pack()
    tk.Label(content, text="AGT Location Logger", fg=COLOR_CRIMSON,
             bg=COLOR_BLACK, font=title_font).pack(pady=(4, 8))

    form = tk.Frame(content, bg=COLOR_BLACK)
    form.pack()
    form.columnconfigure(1, weight=1)

    variables = {}
    entries = []
    combos = []
    next_row = [0]

    def limit(var, max_len=None, digits_only=False, alnum_only=False,
              on_change=None):
        """
        Cap length / strip disallowed characters as the user types or pastes,
        then call on_change() (if given) with the cleaned value in place.
        """
        def clean(*_):
            text = var.get()
            fixed_text = text
            if digits_only:
                fixed_text = re.sub(r"[^0-9]", "", fixed_text)
            if alnum_only:
                fixed_text = re.sub(r"[^A-Za-z0-9]", "", fixed_text)
            if max_len is not None:
                fixed_text = fixed_text[:max_len]
            if fixed_text != text:
                var.set(fixed_text)
            if on_change is not None:
                on_change()
        var.trace_add("write", clean)

    def label(text):
        tk.Label(form, text=text, bg=COLOR_BLACK, fg=COLOR_LABEL,
                 font=body_font, anchor="w").grid(
            row=next_row[0], column=0, sticky="w", padx=(0, 16), pady=(7, 0))

    def hint(text):
        tk.Label(form, text=text, bg=COLOR_BLACK, fg=COLOR_LABEL,
                 font=hint_font, anchor="w").grid(
            row=next_row[0], column=1, sticky="w")
        next_row[0] += 1

    def entry(parent, key, show=""):
        var = tk.StringVar(value=values[key])
        variables[key] = var
        widget = tk.Entry(
            parent, textvariable=var, width=64, show=show, font=body_font,
            bg=COLOR_BLACK, fg=COLOR_WHITE, insertbackground=COLOR_WHITE,
            disabledbackground=COLOR_BLACK, disabledforeground=COLOR_WHITE,
            relief="flat", bd=0, highlightthickness=1,
            highlightbackground=COLOR_CRIMSON, highlightcolor=COLOR_CRIMSON)
        entries.append(widget)
        return var, widget

    def text_row(text, key, max_len=None, digits_only=False, alnum_only=False,
                 on_change=None):
        label(text)
        var, widget = entry(form, key)
        widget.grid(row=next_row[0], column=1, sticky="ew", pady=(7, 0),
                    ipady=3)
        limit(var, max_len, digits_only, alnum_only, on_change)
        next_row[0] += 1
        return widget

    def combo_row(text, key, choices):
        label(text)
        var = tk.StringVar(value=values[key])
        variables[key] = var
        widget = ttk.Combobox(form, textvariable=var, values=choices,
                              state="readonly", style="AGT.TCombobox",
                              font=body_font, height=len(choices))
        widget.grid(row=next_row[0], column=1, sticky="ew", pady=(7, 0))
        combos.append(widget)
        next_row[0] += 1

    first_entry = text_row("NMS Save Directory *", "save_directory")
    hint("Example: C:\\Users\\USER\\AppData\\Roaming\\HelloGames\\NMS\\"
         "st_76561198081061341")
    text_row("Log File *", "output_file")
    hint("Example: C:\\Users\\USER\\Downloads\\NMSTracker2.0\\Output\\"
         "NMSLocationLog.txt")
    text_row("Interval (minutes) *", "interval", max_len=4, digits_only=True)
    hint("Whole minutes, {} or more.".format(MIN_INTERVAL_MINUTES))
    text_row("PC App Key *", "pcappkey", PC_APP_KEY_LENGTH, alnum_only=True,
             on_change=lambda: refresh_save_button())
    hint("Exactly {} letters and numbers. SAVE AND RUN stays disabled until "
         "it is valid.".format(PC_APP_KEY_LENGTH))
    text_row("Fleet Name", "fleetname", TEXT_FIELD_MAX)
    hint("Optional. Sent as Null if left blank.")
    combo_row("Fleet Type", "fleettype", FLEET_TYPES)
    combo_row("Status", "status", STATUS_CHOICES)

    tk.Label(content, text="* required", bg=COLOR_BLACK, fg=COLOR_LABEL,
             font=hint_font).pack(anchor="w", pady=(6, 0))

    message = tk.StringVar(value="")
    tk.Label(content, textvariable=message, bg=COLOR_BLACK, fg=COLOR_ERROR,
             font=body_font, height=1, wraplength=760,
             justify="center").pack(pady=(2, 0))

    state = {"editing": not locked_at_start, "action": "abort"}

    def set_editable(editing):
        outline = COLOR_CRIMSON if editing else COLOR_CRIMSON_DIM
        for widget in entries:
            widget.configure(state="normal" if editing else "disabled",
                             highlightbackground=outline,
                             highlightcolor=outline)
        for widget in combos:
            widget.configure(state="readonly" if editing else "disabled")
        edit_button.configure(state="disabled" if editing else "normal")
        state["editing"] = editing

    def on_edit():
        message.set("")
        set_editable(True)
        first_entry.focus_set()

    def on_abort():
        state["action"] = "abort"
        root.destroy()

    def on_save():
        if not is_valid_pc_app_key(variables["pcappkey"].get().strip()):
            return                         # the button is disabled; belt and braces
        if not state["editing"]:
            state["action"] = "run"        # nothing changed: keep the file as is
            root.destroy()
            return
        clean, problem = validate_gui_values(
            {key: var.get() for key, var in variables.items()})
        if problem:
            message.set(problem)
            return
        folder = os.path.expandvars(clean["save_directory"])
        if not os.path.isdir(folder):
            keep_going = messagebox.askyesno(
                "Folder not found",
                "The NMS save directory was not found:\n\n{}\n\n"
                "Save anyway?".format(clean["save_directory"]),
                icon="warning", parent=root)
            if not keep_going:
                return
        try:
            write_config_file(config_path, clean)
        except OSError as exc:
            message.set("Could not save {}: {}".format(config_path.name, exc))
            return
        state["action"] = "run"
        root.destroy()

    def make_button(text, command):
        button = tk.Button(
            button_row, text=text, command=command, width=15, bd=0,
            relief="flat", bg=COLOR_BUTTON, fg=COLOR_WHITE,
            activebackground=COLOR_BUTTON_HOVER, activeforeground=COLOR_WHITE,
            disabledforeground=COLOR_BUTTON_OFF_TEXT, font=button_font,
            pady=6, cursor="hand2")
        button.pack(side="left", padx=8)
        return button

    button_row = tk.Frame(content, bg=COLOR_BLACK)
    button_row.pack(pady=(6, 0))
    edit_button = make_button("EDIT", on_edit)
    save_button = make_button("SAVE AND RUN", on_save)
    make_button("ABORT", on_abort)
    if not locked_at_start:
        edit_button.pack_forget()      # nothing is locked, so no EDIT needed

    def refresh_save_button(*_):
        """SAVE AND RUN is only available while the PC App Key is valid."""
        valid = is_valid_pc_app_key(variables["pcappkey"].get().strip())
        save_button.configure(state="normal" if valid else "disabled")

    refresh_save_button()
    if locked_at_start and str(save_button.cget("state")) == "disabled":
        message.set("No valid PC App Key is saved. Press EDIT and enter your "
                    "{}-character key.".format(PC_APP_KEY_LENGTH))

    root.protocol("WM_DELETE_WINDOW", on_abort)
    set_editable(state["editing"])
    if state["editing"]:
        first_entry.focus_set()

    # Size the icon to whatever vertical room the form leaves on this screen.
    root.update_idletasks()
    room = root.winfo_screenheight() - root.winfo_reqheight() - 110
    photo = _load_icon(tk, base_dir() / GUI_ICON_FILENAME,
                       max(80, min(GUI_ICON_MAX_PX, room)))
    if photo is not None:
        icon_label.configure(image=photo)
        icon_label.image = photo        # keep a reference or Tk drops it
    else:
        icon_label.pack_forget()

    # Centre the window on the screen.
    root.update_idletasks()
    width, height = root.winfo_reqwidth(), root.winfo_reqheight()
    left = max(0, (root.winfo_screenwidth() - width) // 2)
    top = max(0, (root.winfo_screenheight() - height) // 2)
    root.geometry("+{}+{}".format(left, top))   # position only: size follows content

    root.mainloop()
    return state["action"]


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

def maybe_send_fleet_update(cfg, state, save, addr):
    """
    Send the fleet-tracker URL only when the galaxy or the galactic coordinate
    differs from the last location the server received. Changes to anything
    else (planet, notes text) do not trigger a send, and neither does the log
    setting log_only_on_change.

    If the server never answers (PC offline, timeout), the location is not
    marked as sent, so it is tried again at the next check. Any HTTP answer,
    even an error status, counts as delivered and is not repeated.
    """
    if cfg.update_url != "Y":
        return

    location = (addr["RealityIndex"], galactic_coordinates(addr))
    if location == state.get("last_sent"):
        say("Galaxy and coordinates unchanged - fleet update not sent.")
        return

    notes = extract_notes(save, cfg) or "Null"
    if send_fleet_update(cfg, addr, notes):
        state["last_sent"] = location
    else:
        say("No response from the fleet server; will try this location again "
            "at the next check.", "WARN")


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
    else:
        state["last"] = signature
        line = build_line(cfg, save_path, addr)
        try:
            append_log(cfg, line)
            say("Logged: " + line)
        except Exception as exc:
            say("Could not write to log file: {}".format(exc), "ERROR")

    maybe_send_fleet_update(cfg, state, save, addr)


def base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


def main(argv):
    args = argv[1:]
    use_gui = "--nogui" not in args
    args = [a for a in args if a != "--nogui"]
    config_path = Path(args[0]) if args else base_dir() / "config.ini"

    say("{} v{} starting.".format(APP_NAME, APP_VERSION))

    if use_gui:
        try:
            action = run_config_gui(config_path)
        except Exception as exc:       # tkinter missing, or no display
            say("Configuration window unavailable ({}); continuing without "
                "it.".format(exc), "WARN")
            action = "run"
        if action != "run":
            say("Aborted from the configuration window. Nothing was saved; "
                "exiting.")
            return 0

    cfg = Config(config_path)
    cfg.galaxies = load_galaxy_list(base_dir())

    say("Save directory : {}".format(cfg.save_directory))
    say("Output log     : {}".format(cfg.output_file))
    say("Interval       : {} minute(s)".format(cfg.interval_minutes))
    say("Lock retry     : up to {:.0f}s with back-off"
        .format(cfg.lock_retry_seconds))
    if cfg.update_url == "Y":
        say("Fleet updates  : ON -> {}".format(FLEET_UPDATE_URL_BASE))
    else:
        say("Fleet updates  : OFF (set updateURL = Y in [fleet] to enable)")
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
