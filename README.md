# NMS Location Logger

A small Windows console app that watches your No Man's Sky save folder, decodes
the most recently modified save, and appends your galaxy and galactic
coordinates to a log file every X minutes.

## Files

| File | Purpose |
|---|---|
| `nms_location_logger.py` | The application (pure standard library, no dependencies) |
| `config.ini` | All user-configurable settings |
| `build_exe.bat` | Builds `dist\NMSLocationLogger.exe` with PyInstaller |
| `galaxies.txt` *(optional)* | Your own galaxy-name list, one per line, in order |

## Quick start

Run straight from Python:

```
python nms_location_logger.py
```

Or build a standalone exe (Python only needed on the build machine):

```
build_exe.bat
```

Then edit `dist\config.ini` and run `dist\NMSLocationLogger.exe`.
A different config path can be passed as the first argument:

```
NMSLocationLogger.exe "D:\configs\my_nms.ini"
```

Press `Ctrl+C` to stop. To run it automatically, create a Task Scheduler task
("At log on", action = the exe, "Start in" = the exe's folder).

## Configuration

Everything lives in `config.ini`. `%APPDATA%` and `%USERPROFILE%` are expanded.

- `save_directory` – defaults to `%APPDATA%\HelloGames\NMS`. The real saves sit
  in a `st_<steamid>` subfolder, which is why `search_subfolders = true`.
- `save_file_pattern` – `save*.hg`. Files beginning with `mf_` are always
  skipped; they are metadata companions, not saves.
- `output_file` – log file to append to (created if missing).
- `interval_minutes` – how often to check.
- `lock_retry_seconds` – how long to keep retrying while the file is locked.

## Sample output

```
2026-09-17 16:30:26 | save2.hg | Eissentam (10) | 0796:0083:0D09:0155 | 315585D0B798 | SSI 341 | Planet 3 | Voxel -105,4,1290
```

Columns: timestamp, save file, galaxy, signal-booster coordinates, portal glyph
address, solar system index, planet index, and the raw voxel values.

## How the locking is handled

The game keeps the save open while writing it, so each read does three things:

1. **Lock probe** – `CreateFileW` with `dwShareMode = 0` and `GENERIC_READ`.
   If Windows returns `ERROR_SHARING_VIOLATION`, another process has it open.
   Nothing is ever opened for writing.
2. **Stat sandwich** – size and modification time are compared before and after
   the read, so a file that changed mid-read is rejected.
3. **Structural validation** – the chunk headers must be intact and the
   decompressed payload must parse as complete JSON.

Any failure triggers an exponential back-off (0.5s, 1s, 2s, 4s...) for up to
`lock_retry_seconds` (default 15). If it still can't be read, that cycle is
skipped and the next one runs at the normal interval.

## How the save is decoded

Modern `.hg` saves are a sequence of chunks, each with a 16-byte header
(`magic 0xFEEDA1E5`, compressed size, decompressed size, padding) followed by an
LZ4 **block-format** payload. The app concatenates the decompressed chunks to
get the JSON. An LZ4 decoder is included in pure Python; if the `lz4` package
happens to be installed it will be used instead for speed. Older uncompressed
saves are also handled.

### About the obfuscated keys

Hello Games obfuscates the JSON key names (`PlayerStateData` becomes `6f=`, and
so on) and these mappings change between game versions. Rather than hard-coding
a mapping that breaks on every update, the app finds the player's address
**structurally**: it looks for the dictionary shaped like
`{RealityIndex: int, GalacticAddress: {5 ints}}` sitting one level inside the
largest top-level section — which is `PlayerStateData`. If the save is not
obfuscated, the real key names are used directly. Values are range-checked and a
warning is printed if they look wrong.

## Coordinate conventions

From the voxel values in the save:

```
Galactic (signal booster)      Portal glyph address
X = (VoxelX + 2047) & 0xFFF    X = (VoxelX + 2049) & 0xFFF
Y = (VoxelY +  127) & 0xFF     Y = (VoxelY +  129) & 0xFF
Z = (VoxelZ + 2047) & 0xFFF    Z = (VoxelZ + 2049) & 0xFFF
S = SolarSystemIndex           format: P SSS YY ZZZ XXX
```

A voxel of `0,0,0` therefore gives the portal address `...81 801 801`, which is
the familiar pattern for the galactic centre. Worth confirming once against an
in-game signal booster reading; if your build ever disagrees, the four offset
constants are at the top of `nms_location_logger.py`.

## Galaxy names

The first 32 galaxy names are built in; anything beyond that logs as
`Galaxy #N`. To get full names, drop a `galaxies.txt` next to the exe with one
name per line in galaxy order (Euclid first) and it will be used instead.
