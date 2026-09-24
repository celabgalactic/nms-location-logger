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
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

APP_NAME = "NMS Location Logger"
APP_VERSION = "2.01"

# Allowed fleetType values (case-insensitive on input; this is the canonical
# casing used when the value is sent on).
FLEET_TYPES = [
    "Explorer", "Shuttle", "Fighter", "Hauler", "Exotic",
    "Living Ship", "Solar", "Sentinel", "Freighter", "Corvette",
]

FLEET_UPDATE_URL_BASE = "https://fleet.nms-agt.com/"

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
        "travellername": "",
        "password": "",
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


def _validate_password(raw):
    """Must be exactly 5 alphanumeric characters. Returns None if not."""
    if raw is None or raw == "":
        return None
    if len(raw) == 5 and raw.isalnum():
        return raw
    say("password in config.ini must be exactly 5 alphanumeric characters; "
        "ignoring the value provided.", "WARN")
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

        MIN_INTERVAL_MINUTES = 5.0
        requested_interval = s.getfloat("interval_minutes")
        if requested_interval < MIN_INTERVAL_MINUTES:
            say("interval_minutes = {} is below the {:.0f}-minute minimum; "
                "using {:.0f} minutes instead."
                .format(requested_interval, MIN_INTERVAL_MINUTES,
                        MIN_INTERVAL_MINUTES), "WARN")
            self.interval_minutes = MIN_INTERVAL_MINUTES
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

        travellername = fl.get("travellername", "").strip() or None
        self.travellername = _clip(travellername, 42, "travellername")

        self.password = _validate_password(fl.get("password", "").strip())

        fleetname = fl.get("fleetname", "").strip() or None
        self.fleetname = _clip(fleetname, 42, "fleetName") or "Null"

        self.fleettype = _validate_fleet_type(
            fl.get("fleettype", "").strip()) or "Null"

        status = fl.get("status", "").strip() or None
        self.status = _clip(status, 25, "status") or "Null"

        credentials_ok = self.travellername is not None and self.password is not None
        requested_update = _validate_yn(fl.get("updateurl", "").strip())
        if requested_update == "Y" and not credentials_ok:
            say("updateURL was Y but travellername and/or password is "
                "missing/invalid; forcing updateURL to N.", "WARN")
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
    Build the fleet-tracker URL. Field order matches the spec exactly:
    travellerName, password, coordinate, galaxyNumber, fleetName, fleetType,
    status, notes.
    """
    params = [
        ("travellerName", cfg.travellername or ""),
        ("password", cfg.password or ""),
        ("coordinate", galactic_coordinates(addr)),
        ("galaxyNumber", str((addr["RealityIndex"] or 0) + 1)),
        ("fleetName", cfg.fleetname),
        ("fleetType", cfg.fleettype),
        ("status", cfg.status),
        ("notes", notes),
    ]
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return FLEET_UPDATE_URL_BASE + "?" + query


def send_fleet_update(cfg, addr, notes):
    """
    Fire the fleet-tracker URL. Never raises - failures are logged only.
    Every attempt (success or failure) is also recorded, with the exact URL
    sent and the outcome, in FleetTrackerSendRequest.log.
    """
    url = build_update_url(cfg, addr, notes)
    timestamp_str = datetime.now().strftime(cfg.timestamp_format)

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
        status_text = "No response received ({})".format(exc)
        say("Could not send fleet update: {}".format(exc), "WARN")

    try:
        append_fleet_request_log(cfg, timestamp_str, url, status_text)
    except Exception as exc:
        say("Could not write to {}: {}".format(
            FLEET_REQUEST_LOG_FILENAME, exc), "ERROR")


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

    if cfg.update_url == "Y":
        notes = extract_notes(save, cfg) or "Null"
        send_fleet_update(cfg, addr, notes)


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
