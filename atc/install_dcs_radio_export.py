#!/usr/bin/env python3
"""
Install the PitBoss DCS export scripts into Saved Games profiles and patch Export.lua.

Two scripts ship together and load from one marked block in Export.lua:

  ATC-RadioExport.lua    tuned radios for the frequency gate
  ATC-CockpitExport.lua  F-16C cockpit mirror for the local crew chief

A third goes to Scripts\\Hooks, where DCS loads it by itself:

  ATC-GroundCrewHook.lua  passes the crew chief's requests (chocks, ground
                          power, rearm, repair) to DCS's own ground crew

The hook reaches the DCS radio menu with net.dostring_in, which DCS may block
unless Config\\autoexec.cfg allows it. That permission is never written as part
of a plain install: it is a separate, explicit step (--allow-bridge, or the
question the Setup button asks), it goes in a marked block, the file is backed
up first, and --remove-bridge takes it out again.

On a multiplayer client that call returns nil, even with the permission. VAICOM
reaches the ground crew there by appending a listener to the radio menu file
itself. --allow-panel does the same with a marked PitBoss block. It is a
separate step, the file is backed up first, VAICOM's own block is left alone,
and --remove-panel takes only our block out.

Idempotent — safe to run from Setup UI, CLI, or a future Windows installer.
An older install that only loads the radio script is upgraded in place.
A plain install touches Saved Games only. The radio menu file is changed only
by --allow-panel.

  py -3 install_dcs_radio_export.py
  py -3 install_dcs_radio_export.py --status
  py -3 install_dcs_radio_export.py --allow-bridge
  py -3 install_dcs_radio_export.py --remove-bridge
  py -3 install_dcs_radio_export.py --allow-panel
  py -3 install_dcs_radio_export.py --remove-panel
  py -3 install_dcs_radio_export.py --uninstall
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LUA_NAME = "ATC-RadioExport.lua"
COCKPIT_LUA_NAME = "ATC-CockpitExport.lua"
# Every script the Export.lua block loads, in load order.
LUA_NAMES = (LUA_NAME, COCKPIT_LUA_NAME)
SOURCE_LUA = HERE / "dcs" / LUA_NAME

# Unique markers so we never duplicate or clobber the SRS Export.lua line.
MARKER_BEGIN = "-- ATC ExternalAudio radio gate (begin)"
MARKER_END = "-- ATC ExternalAudio radio gate (end)"


def _dofile_line(name: str) -> str:
    return (
        "pcall(function() local lfs=require('lfs'); "
        f"dofile(lfs.writedir()..[[Scripts\\{name}]]) end)\n"
    )


EXPORT_BLOCK = (
    f"{MARKER_BEGIN}\n"
    + "".join(_dofile_line(name) for name in LUA_NAMES)
    + f"{MARKER_END}\n"
)

# Also detect older one-liner installs without markers.
LEGACY_SNIPPET = "ATC-RadioExport.lua"

PROFILE_NAMES = ("DCS", "DCS.openbeta", "DCS.openalpha")

# The ground crew hook: DCS loads every file in Scripts\Hooks by itself.
HOOK_LUA_NAME = "ATC-GroundCrewHook.lua"
HOOKS_SUBDIR = ("Scripts", "Hooks")
PANEL_LUA_NAME = "ATC-GroundCrewPanel.lua"
PANEL_SUBPATH = ("Scripts", "UI", "RadioCommandDialogPanel", "RadioCommandDialogsPanel.lua")
PANEL_BEGIN = "-- PitBoss ground crew panel (begin)"
PANEL_END = "-- PitBoss ground crew panel (end)"
PANEL_BACKUP_SUFFIX = ".pitboss-backup"

# The permission the hook may need, in Config\autoexec.cfg.
AUTOEXEC_SUBPATH = ("Config", "autoexec.cfg")
BRIDGE_BEGIN = "-- PitBoss ground crew bridge (begin)"
BRIDGE_END = "-- PitBoss ground crew bridge (end)"
# Saved Games hooks are documented as "userhooks". DCS also loads those
# files into the GUI state, and a multiplayer client may treat the caller
# as "gui". Both have to be allowed or the call returns nil.
BRIDGE_CALLERS = ("userhooks", "gui")
# Single player keeps the radio menu in "server". A multiplayer client can
# only be reached in "gui". "mission" is kept for a client that still has it.
BRIDGE_STATES = ("server", "mission", "gui")
KNOWN_STATES = ("server", "scripting", "mission", "gui", "export", "config")
BACKUP_SUFFIX = ".pitboss-backup"

# Shown before the permission is written (Setup button and --allow-bridge).
BRIDGE_NOTICE = (
    "DCS keeps its radio menu in a separate Lua state. Recent DCS versions stop "
    "Saved Games scripts from reaching it unless Config\\autoexec.cfg allows it.\n\n"
    "PitBoss can add a marked block to autoexec.cfg in each DCS profile that:\n"
        "  •  lets Saved Games hook scripts (Scripts\\Hooks) call net.dostring_in, "
    "including when DCS treats that call as coming from the GUI state. "
    "Eagle Dynamics labels this call “OBSOLETE and UNSAFE”, and the setting "
    "applies to every hook script you have installed, not only PitBoss.\n"
    "  •  lets them reach the “{states}” states only.\n\n"
    "The PitBoss hook itself only runs a fixed list of ground crew requests and "
    "listens on this PC only. autoexec.cfg is backed up first, and\n"
    "py -3 install_dcs_radio_export.py --remove-bridge takes the block out again."
)


PANEL_NOTICE = (
    "Single player can place the chocks through the Saved Games hook. On a "
    "multiplayer client DCS does not let that hook reach the radio menu.\n\n"
    "VAICOM works in multiplayer by adding its listener inside DCS's own radio "
    "menu file, Scripts\\UI\\RadioCommandDialogPanel\\RadioCommandDialogsPanel.lua. "
    "PitBoss can add a marked block to that same file. The block listens on this "
    "PC only and runs the same fixed ground crew requests.\n\n"
    "  •  The file is backed up first.\n"
    "  •  VAICOM's own block is left as it is.\n"
    "  •  A server that requires pure client scripts can refuse a modified DCS file.\n"
    "  •  If VAICOM later resets the radio menu file, run Install DCS export… again.\n\n"
    "py -3 install_dcs_radio_export.py --remove-panel takes the block out."
)


def _registry_dcs_paths() -> list[Path]:
    """Install folders recorded by the Eagle Dynamics installer or DCS itself."""
    found: list[Path] = []
    if sys.platform != "win32":
        return found
    try:
        import winreg
    except ImportError:
        return found
    names = ("DCS World OpenBeta", "DCS World", "DCS World OpenAlpha")
    hives = (
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Eagle Dynamics\{name}"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Eagle Dynamics\{name}"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Eagle Dynamics\{name}"),
    )
    for name in names:
        for hive, template in hives:
            try:
                key = winreg.OpenKey(hive, template.format(name=name))
                path, _kind = winreg.QueryValueEx(key, "Path")
            except OSError:
                continue
            found.append(Path(str(path)))
    return found


def _steam_dcs_paths() -> list[Path]:
    """Steam library folders that contain DCS World."""
    found: list[Path] = []
    if sys.platform != "win32":
        return found
    try:
        import winreg
    except ImportError:
        return found
    steam = ""
    for hive, sub in (
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Valve\Steam"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
    ):
        try:
            key = winreg.OpenKey(hive, sub)
            steam, _kind = winreg.QueryValueEx(key, "SteamPath" if hive == winreg.HKEY_CURRENT_USER else "InstallPath")
            if steam:
                break
        except OSError:
            continue
    if not steam:
        return found
    libraries = [Path(str(steam))]
    vdf = Path(str(steam)) / "steamapps" / "libraryfolders.vdf"
    try:
        text = vdf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith('"path"'):
            parts = stripped.split('"')
            if len(parts) >= 4 and parts[3]:
                libraries.append(Path(parts[3].replace("\\\\", "\\")))
    for library in libraries:
        found.append(library / "steamapps" / "common" / "DCSWorld")
    return found


def _default_dcs_paths() -> list[Path]:
    """Common standalone install folders."""
    found: list[Path] = []
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(key)
        if not base:
            continue
        root = Path(base) / "Eagle Dynamics"
        found.append(root / "DCS World")
        found.append(root / "DCS World OpenBeta")
    return found


def dcs_roots() -> list[Path]:
    """DCS install folders that contain the radio menu file."""
    roots: list[Path] = []
    for key in ("DCS_ROOT", "DCS_INSTALL"):
        raw = os.environ.get(key)
        if raw:
            roots.append(Path(raw))
    roots.extend(_registry_dcs_paths())
    roots.extend(_steam_dcs_paths())
    roots.extend(_default_dcs_paths())
    out: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        try:
            resolved = str(root.resolve())
        except OSError:
            resolved = str(root)
        if resolved in seen or not panel_path(root).is_file():
            continue
        seen.add(resolved)
        out.append(root)
    return out


def panel_path(root: Path) -> Path:
    return root.joinpath(*PANEL_SUBPATH)


def panel_source() -> Path:
    return HERE / "dcs" / PANEL_LUA_NAME


def panel_block(newline: str = "\r\n") -> str:
    """The marked radio-menu block, with the target file's line endings."""
    text = panel_source().read_text(encoding="utf-8")
    body = text.replace("\r\n", "\n").replace("\n", newline)
    if not body.endswith(newline):
        body += newline
    return body


def _split_panel(text: str) -> tuple[str, str | None, str]:
    lines = text.splitlines(keepends=True)
    begin = end = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == PANEL_BEGIN and begin is None:
            begin = i
        elif stripped == PANEL_END and begin is not None:
            end = i
            break
    if begin is None or end is None:
        return text, None, ""
    return "".join(lines[:begin]), "".join(lines[begin : end + 1]), "".join(lines[end + 1 :])


def panel_status(root: Path) -> dict[str, Any]:
    path = panel_path(root)
    present = False
    current = False
    if path.is_file():
        try:
            raw = _read_exact(path)
            _before, block, _after = _split_panel(raw)
            present = block is not None
            current = present and _same_lines(block or "", panel_block(_newline_of(raw)))
        except OSError:
            present = False
    return {
        "root": str(root),
        "panel_present": present,
        "panel_current": current,
        "panel_ready": present and current,
    }


def panel_status_all() -> list[dict[str, Any]]:
    return [panel_status(root) for root in dcs_roots()]


def allow_panel_root(root: Path) -> dict[str, Any]:
    """Append or refresh the marked block in this DCS install's radio menu file."""
    result: dict[str, Any] = {
        "profile": str(root),
        "ok": False,
        "panel_allowed": False,
        "panel_already": False,
        "backup": "",
        "error": "",
    }
    path = panel_path(root)
    if not path.is_file():
        result["error"] = f"Radio menu file not found: {path}"
        return result
    try:
        raw = _read_exact(path)
    except OSError as exc:
        result["error"] = f"Cannot read the radio menu file: {exc}"
        return result
    newline = _newline_of(raw)
    block = panel_block(newline)
    before, current, after = _split_panel(raw)
    if current is not None and _same_lines(current, block):
        result["panel_already"] = True
        result["panel_allowed"] = True
        result["ok"] = True
        return result
    if current is not None:
        new_text = before + block + after
    else:
        body = raw
        if body and not body.endswith(("\n", "\r")):
            body += newline
        if body and not body.endswith(newline + newline) and not body.endswith("\n\n"):
            body += newline
        new_text = body + block
    try:
        backup = path.with_name(path.name + PANEL_BACKUP_SUFFIX)
        if current is None or not backup.exists():
            shutil.copy2(path, backup)
        result["backup"] = str(backup)
        _write_exact(path, new_text)
    except OSError as exc:
        result["error"] = f"Cannot write the radio menu file: {exc}"
        return result
    result["panel_allowed"] = True
    result["ok"] = True
    return result


def remove_panel_root(root: Path) -> dict[str, Any]:
    """Take only the PitBoss block out of the radio menu file."""
    result: dict[str, Any] = {
        "profile": str(root),
        "ok": False,
        "panel_removed": False,
        "error": "",
    }
    path = panel_path(root)
    if not path.is_file():
        result["ok"] = True
        return result
    try:
        raw = _read_exact(path)
    except OSError as exc:
        result["error"] = f"Cannot read the radio menu file: {exc}"
        return result
    before, current, after = _split_panel(raw)
    if current is None:
        result["ok"] = True
        return result
    new_text = before + after
    if new_text.endswith("\r\n\r\n"):
        new_text = new_text[:-2]
    elif new_text.endswith("\n\n") and not new_text.endswith("\r\n\r\n"):
        new_text = new_text[:-1]
    try:
        _write_exact(path, new_text)
    except OSError as exc:
        result["error"] = f"Cannot write the radio menu file: {exc}"
        return result
    result["panel_removed"] = True
    result["ok"] = True
    return result


def allow_panel_all() -> list[dict[str, Any]]:
    roots = dcs_roots()
    if not roots:
        return [{"profile": "", "ok": False, "error": "No DCS install with the radio menu file was found."}]
    return [allow_panel_root(root) for root in roots]


def remove_panel_all() -> list[dict[str, Any]]:
    roots = dcs_roots()
    if not roots:
        return [{"profile": "", "ok": True, "panel_removed": False, "error": ""}]
    return [remove_panel_root(root) for root in roots]


def saved_games_root() -> Path:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return home / "Saved Games"


def dcs_profiles(*, only_existing: bool = True) -> list[Path]:
    root = saved_games_root()
    out: list[Path] = []
    for name in PROFILE_NAMES:
        path = root / name
        if only_existing and not path.is_dir():
            continue
        out.append(path)
    return out


def source_files(source_lua: Path | None = None) -> list[Path]:
    """
    Source path of every shipped script.

    `source_lua` is the radio script (or the folder holding it); the other
    scripts are taken from the same folder.
    """
    src = Path(source_lua) if source_lua else SOURCE_LUA
    folder = src if src.is_dir() else src.parent
    return [folder / name for name in LUA_NAMES]


def hook_source(source_lua: Path | None = None) -> Path:
    """Source path of the ground crew hook (same folder as the export scripts)."""
    src = Path(source_lua) if source_lua else SOURCE_LUA
    folder = src if src.is_dir() else src.parent
    return folder / HOOK_LUA_NAME


def hook_path(profile: Path) -> Path:
    return Path(profile).joinpath(*HOOKS_SUBDIR, HOOK_LUA_NAME)


def autoexec_path(profile: Path) -> Path:
    return Path(profile).joinpath(*AUTOEXEC_SUBPATH)


# ---------------------------------------------------------------------------
# autoexec.cfg: the permission the ground crew hook may need
# ---------------------------------------------------------------------------


def _clean_states(states: Any) -> tuple[str, ...]:
    out: list[str] = []
    for state in states or BRIDGE_STATES:
        name = str(state).strip().casefold()
        if name not in KNOWN_STATES:
            raise ValueError(f"Unknown DCS Lua state {state!r} (known: {', '.join(KNOWN_STATES)})")
        if name not in out:
            out.append(name)
    return tuple(out)


def bridge_block(states: Any = None, newline: str = "\r\n") -> str:
    """
    The marked autoexec.cfg block.

    It only adds to the two lists, so anything the pilot (or another tool)
    already allowed further up the file stays allowed. No function calls: the
    file is read by DCS's config state and must not be able to fail.
    """
    names = _clean_states(states)
    lines = [
        BRIDGE_BEGIN,
        "-- Lets Saved Games hook scripts (Scripts\\Hooks) run Lua in the DCS "
        + ", ".join(f'"{n}"' for n in names)
        + " state.",
        "-- The PitBoss crew chief uses it to ask DCS's ground crew for wheel chocks,",
        "-- ground power, rearm and repair. It applies to every hook script you have",
        "-- installed. To undo: py -3 install_dcs_radio_export.py --remove-bridge",
        "if not net then net = {} end",
        "if not net.allow_unsafe_api then net.allow_unsafe_api = {} end",
        "if not net.allow_dostring_in then net.allow_dostring_in = {} end",
    ]
    lines += [f'net.allow_unsafe_api[#net.allow_unsafe_api + 1] = "{n}"' for n in BRIDGE_CALLERS]
    lines += [f'net.allow_dostring_in[#net.allow_dostring_in + 1] = "{n}"' for n in names]
    lines.append(BRIDGE_END)
    return "".join(line + newline for line in lines)


def _read_exact(path: Path) -> str:
    """File text with its bytes and line endings kept exactly (for a round trip)."""
    return path.read_bytes().decode("utf-8", errors="surrogateescape")


def _write_exact(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8", errors="surrogateescape"))


def _newline_of(text: str) -> str:
    if "\r\n" in text:
        return "\r\n"
    if "\n" in text:
        return "\n"
    return "\r\n"  # a new file on a Windows game


def _split_bridge(text: str) -> tuple[str, str | None, str]:
    """(text before our block, the block or None, text after it)."""
    lines = text.splitlines(keepends=True)
    begin = end = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == BRIDGE_BEGIN and begin is None:
            begin = i
        elif stripped == BRIDGE_END and begin is not None:
            end = i
            break
    if begin is None or end is None:
        return text, None, ""
    return "".join(lines[:begin]), "".join(lines[begin : end + 1]), "".join(lines[end + 1 :])


def _same_lines(a: str, b: str) -> bool:
    norm = lambda s: [ln.strip() for ln in s.splitlines() if ln.strip()]  # noqa: E731
    return norm(a) == norm(b)


def _bridge_names(text: str, prefix: str) -> list[str]:
    _before, block, _after = _split_bridge(text)
    if block is None:
        return []
    out: list[str] = []
    for line in block.splitlines():
        line = line.strip()
        if line.startswith(prefix) and '"' in line:
            out.append(line.split('"')[1])
    return out


def bridge_states_in(text: str) -> list[str]:
    """States our block in `text` lets hook scripts reach ([] when there is no block)."""
    return _bridge_names(text, "net.allow_dostring_in[")


def bridge_callers_in(text: str) -> list[str]:
    """Lua states our block lets call net.dostring_in ([] when there is no block)."""
    return _bridge_names(text, "net.allow_unsafe_api[")


def allow_bridge_profile(profile: Path, *, states: Any = None) -> dict[str, Any]:
    """Add (or update) the marked permission block in this profile's autoexec.cfg."""
    result: dict[str, Any] = {
        "profile": str(profile),
        "ok": False,
        "bridge_allowed": False,
        "bridge_already": False,
        "autoexec_created": False,
        "backup": "",
        "error": "",
    }
    try:
        names = _clean_states(states)
    except ValueError as exc:
        result["error"] = str(exc)
        return result
    path = autoexec_path(profile)
    existed = path.is_file()
    try:
        raw = _read_exact(path) if existed else ""
    except OSError as exc:
        result["error"] = f"Cannot read autoexec.cfg: {exc}"
        return result

    newline = _newline_of(raw)
    block = bridge_block(names, newline)
    before, current, after = _split_bridge(raw)
    if current is not None and _same_lines(current, block):
        result["bridge_already"] = True
        result["ok"] = True
        return result
    if current is not None:
        new_text = before + block + after  # update in place
    else:
        body = raw
        if body and not body.endswith("\n"):
            body += newline
        if body.strip():
            body += newline  # a blank line before our block
        new_text = body + block

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if existed:
            backup = path.with_name(path.name + BACKUP_SUFFIX)
            # A file without our block is the pilot's own: that is the one to
            # keep. With our block in it, an earlier backup already holds it.
            if current is None or not backup.exists():
                shutil.copy2(path, backup)
            result["backup"] = str(backup)
        else:
            result["autoexec_created"] = True
        _write_exact(path, new_text)
    except OSError as exc:
        result["error"] = f"Cannot write autoexec.cfg: {exc}"
        return result
    result["bridge_allowed"] = True
    result["ok"] = True
    return result


def remove_bridge_profile(profile: Path) -> dict[str, Any]:
    """Take our permission block out of autoexec.cfg, leaving everything else."""
    result: dict[str, Any] = {
        "profile": str(profile),
        "ok": False,
        "bridge_removed": False,
        "autoexec_deleted": False,
        "error": "",
    }
    path = autoexec_path(profile)
    if not path.is_file():
        result["ok"] = True
        return result
    try:
        raw = _read_exact(path)
        before, current, after = _split_bridge(raw)
        if current is None:
            result["ok"] = True
            return result
        newline = _newline_of(raw)
        if not after.strip() and before.endswith(newline * 2):
            before = before[: -len(newline)]  # the blank line we put in front
        new_text = before + after
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        original = _read_exact(backup) if backup.is_file() else None
        if original is not None and new_text.rstrip("\r\n") == original.rstrip("\r\n"):
            # Nothing else changed since we backed it up: put the original
            # back byte for byte and drop the backup.
            _write_exact(path, original)
            backup.unlink()
        elif new_text.strip():
            _write_exact(path, new_text)
        else:
            # The file held nothing but our block: an empty one is no use to anyone.
            path.unlink()
            result["autoexec_deleted"] = True
    except OSError as exc:
        result["error"] = f"Cannot clean autoexec.cfg: {exc}"
        return result
    result["bridge_removed"] = True
    result["ok"] = True
    return result


def _is_our_loose_line(line: str) -> bool:
    """An unmarked line that loads one of our scripts (pre-marker installs)."""
    if "dofile" not in line or "ATC ExternalAudio" in line:
        return False
    return any(name in line for name in LUA_NAMES)


def _strip_our_block(text: str) -> str:
    """Remove marked block and any legacy one-liner that loads our script."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skipping = False
    for line in lines:
        stripped = line.strip()
        if stripped == MARKER_BEGIN:
            skipping = True
            continue
        if stripped == MARKER_END:
            skipping = False
            continue
        if skipping:
            continue
        if _is_our_loose_line(line):
            continue
        out.append(line)
    return "".join(out)


def _current_block(text: str) -> str | None:
    """The marked block as it stands in Export.lua, or None when absent."""
    lines = text.splitlines(keepends=True)
    begin = end = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == MARKER_BEGIN and begin is None:
            begin = i
        elif stripped == MARKER_END and begin is not None:
            end = i
            break
    if begin is None or end is None:
        return None
    return "".join(lines[begin : end + 1])


def _block_is_current(text: str) -> bool:
    block = _current_block(text)
    if block is None:
        return False
    norm = lambda s: [ln.strip() for ln in s.splitlines() if ln.strip()]  # noqa: E731
    return norm(block) == norm(EXPORT_BLOCK)


def _replace_block_in_place(text: str) -> str | None:
    """
    Swap an existing marked block for the current one without moving it.

    Export.lua is a chain of other tools' hooks; keeping our block where it
    already sits leaves their load order untouched. None when there is no
    complete marked block to replace.
    """
    lines = text.splitlines(keepends=True)
    begin = end = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == MARKER_BEGIN and begin is None:
            begin = i
        elif stripped == MARKER_END and begin is not None:
            end = i
            break
    if begin is None or end is None:
        return None
    head = "".join(lines[:begin])
    tail = "".join(lines[end + 1 :])
    # Drop any stray copies of our block / loose lines elsewhere in the file.
    return _strip_our_block(head) + EXPORT_BLOCK + _strip_our_block(tail)


def _export_has_our_hook(text: str) -> bool:
    return MARKER_BEGIN in text or (
        LEGACY_SNIPPET in text and "dofile" in text and "ATC-RadioExport" in text
    )


def install_profile(profile: Path, *, source_lua: Path = SOURCE_LUA) -> dict[str, Any]:
    """
    Copy the Lua scripts + ensure the Export.lua hook. Returns a result dict.

    Also copies the ground crew hook to Scripts\\Hooks. autoexec.cfg is never
    touched here; see allow_bridge_profile().
    """
    result: dict[str, Any] = {
        "profile": str(profile),
        "ok": False,
        "copied": False,
        "hook_copied": False,
        "export_created": False,
        "export_patched": False,
        "export_upgraded": False,
        "already": False,
        "error": "",
    }
    sources = source_files(source_lua)
    hook_src = hook_source(source_lua)
    for src in [*sources, hook_src]:
        if not src.is_file():
            result["error"] = f"Missing source script: {src}"
            return result

    scripts = profile / "Scripts"
    hook_dest = hook_path(profile)
    try:
        scripts.mkdir(parents=True, exist_ok=True)
        hook_dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result["error"] = f"Cannot create Scripts: {exc}"
        return result

    for src in sources:
        try:
            shutil.copy2(src, scripts / src.name)
        except OSError as exc:
            result["error"] = f"Cannot copy {src.name}: {exc}"
            return result
    result["copied"] = True
    try:
        shutil.copy2(hook_src, hook_dest)
    except OSError as exc:
        result["error"] = f"Cannot copy {hook_src.name}: {exc}"
        return result
    result["hook_copied"] = True

    export_path = scripts / "Export.lua"
    try:
        if export_path.is_file():
            raw = export_path.read_text(encoding="utf-8", errors="replace")
        else:
            raw = ""
            result["export_created"] = True
    except OSError as exc:
        result["error"] = f"Cannot read Export.lua: {exc}"
        return result

    if _block_is_current(raw):
        # Refreshing the Lua files is enough; the hook already loads them all.
        result["already"] = True
        result["ok"] = True
        return result

    new_text = _replace_block_in_place(raw)
    if new_text is not None:
        result["export_upgraded"] = True
    else:
        cleaned = _strip_our_block(raw)
        if cleaned and not cleaned.endswith("\n"):
            cleaned += "\n"
        if cleaned and not cleaned.endswith("\n\n"):
            # Keep a blank line before our block when appending to existing content
            cleaned += "\n"
        new_text = cleaned + EXPORT_BLOCK
    try:
        export_path.write_text(new_text, encoding="utf-8", newline="\n")
    except OSError as exc:
        result["error"] = f"Cannot write Export.lua: {exc}"
        return result

    result["export_patched"] = True
    result["ok"] = True
    return result


def uninstall_profile(profile: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "profile": str(profile),
        "ok": False,
        "removed_lua": False,
        "removed_hook": False,
        "export_cleaned": False,
        "bridge_removed": False,
        "error": "",
    }
    scripts = profile / "Scripts"
    for name in LUA_NAMES:
        dest_lua = scripts / name
        if not dest_lua.is_file():
            continue
        try:
            dest_lua.unlink()
            result["removed_lua"] = True
        except OSError as exc:
            result["error"] = f"Cannot remove {name}: {exc}"
            return result

    hook_dest = hook_path(profile)
    if hook_dest.is_file():
        try:
            hook_dest.unlink()
            result["removed_hook"] = True
        except OSError as exc:
            result["error"] = f"Cannot remove {HOOK_LUA_NAME}: {exc}"
            return result

    bridge = remove_bridge_profile(profile)
    if bridge.get("error"):
        result["error"] = bridge["error"]
        return result
    result["bridge_removed"] = bool(bridge.get("bridge_removed"))

    export_path = scripts / "Export.lua"
    if export_path.is_file():
        try:
            raw = export_path.read_text(encoding="utf-8", errors="replace")
            cleaned = _strip_our_block(raw)
            if cleaned != raw:
                export_path.write_text(cleaned, encoding="utf-8", newline="\n")
                result["export_cleaned"] = True
        except OSError as exc:
            result["error"] = f"Cannot clean Export.lua: {exc}"
            return result

    result["ok"] = True
    return result


def status_profile(profile: Path) -> dict[str, Any]:
    scripts = profile / "Scripts"
    export_path = scripts / "Export.lua"
    present = {name: (scripts / name).is_file() for name in LUA_NAMES}
    hooked = False
    current = False
    if export_path.is_file():
        try:
            text = export_path.read_text(encoding="utf-8", errors="replace")
            hooked = _export_has_our_hook(text)
            current = _block_is_current(text)
        except OSError:
            hooked = False
    lua_present = all(present.values())

    # The ground crew hook and the permission it may need.
    hook_dest = hook_path(profile)
    hook_present = hook_dest.is_file()
    hook_current = False
    if hook_present:
        try:
            hook_current = hook_dest.read_bytes() == hook_source().read_bytes()
        except OSError:
            hook_current = False
    bridge_states: list[str] = []
    bridge_callers: list[str] = []
    try:
        cfg = autoexec_path(profile)
        if cfg.is_file():
            raw_cfg = _read_exact(cfg)
            bridge_states = bridge_states_in(raw_cfg)
            bridge_callers = bridge_callers_in(raw_cfg)
    except OSError:
        bridge_states = []
        bridge_callers = []

    return {
        "profile": str(profile),
        "hook_present": hook_present,
        # Present but not the file this build ships (PitBoss was updated since).
        "hook_outdated": hook_present and not hook_current,
        "ground_ready": hook_present and hook_current,
        "bridge_allowed": (
            all(name in bridge_states for name in BRIDGE_STATES)
            and all(name in bridge_callers for name in BRIDGE_CALLERS)
        ),
        "bridge_states": bridge_states,
        "bridge_callers": bridge_callers,
        "lua_present": lua_present,
        "radio_lua_present": present[LUA_NAME],
        "cockpit_lua_present": present[COCKPIT_LUA_NAME],
        "export_hooked": hooked,
        # Hook exists but does not load every script (installed by an older build).
        "outdated": hooked and not current,
        "ready": lua_present and hooked and current,
        # The frequency gate alone only needs the radio script and any hook.
        "radio_ready": present[LUA_NAME] and hooked,
        "cockpit_ready": present[COCKPIT_LUA_NAME] and current,
    }


def install_all(*, source_lua: Path | None = None) -> list[dict[str, Any]]:
    src = source_lua or SOURCE_LUA
    profiles = dcs_profiles(only_existing=True)
    if not profiles:
        # Create under default DCS profile so first launch has somewhere to land
        default = saved_games_root() / "DCS"
        default.mkdir(parents=True, exist_ok=True)
        profiles = [default]
    return [install_profile(p, source_lua=src) for p in profiles]


def uninstall_all() -> list[dict[str, Any]]:
    results = [uninstall_profile(p) for p in dcs_profiles(only_existing=True)]
    results.extend(remove_panel_all())
    return results


def status_all() -> list[dict[str, Any]]:
    return [status_profile(p) for p in dcs_profiles(only_existing=True)]


def allow_bridge_all(*, states: Any = None) -> list[dict[str, Any]]:
    return [allow_bridge_profile(p, states=states) for p in dcs_profiles(only_existing=True)]


def remove_bridge_all() -> list[dict[str, Any]]:
    return [remove_bridge_profile(p) for p in dcs_profiles(only_existing=True)]


def bridge_notice(states: Any = None) -> str:
    """What the pilot is told before the permission is written."""
    return BRIDGE_NOTICE.format(states="”, “".join(_clean_states(states)))


def format_install_report(results: list[dict[str, Any]]) -> str:
    if not results:
        return "No DCS Saved Games profiles found."
    lines: list[str] = []
    for r in results:
        name = Path(r["profile"]).name
        if r.get("error"):
            lines.append(f"{name}: FAILED — {r['error']}")
            continue
        bits = []
        if r.get("already"):
            bits.append("already installed")
        if r.get("copied"):
            bits.append("scripts copied")
        if r.get("hook_copied"):
            bits.append("ground crew hook copied")
        if r.get("bridge_already"):
            bits.append("autoexec.cfg already allows the ground crew bridge")
        if r.get("bridge_allowed"):
            bits.append(
                "autoexec.cfg created with the ground crew permission"
                if r.get("autoexec_created")
                else "ground crew permission added to autoexec.cfg"
            )
        if r.get("removed_hook"):
            bits.append("ground crew hook removed")
        if r.get("bridge_removed"):
            bits.append(
                "autoexec.cfg removed (it held only the PitBoss block)"
                if r.get("autoexec_deleted")
                else "ground crew permission removed from autoexec.cfg"
            )
        if r.get("panel_already"):
            bits.append("radio menu already has the multiplayer ground crew block")
        if r.get("panel_allowed") and not r.get("panel_already"):
            bits.append("multiplayer ground crew block added to the radio menu")
        if r.get("panel_removed"):
            bits.append("multiplayer ground crew block removed from the radio menu")
        if r.get("export_created"):
            bits.append("Export.lua created")
        if r.get("export_upgraded"):
            bits.append("Export.lua hook updated")
        elif r.get("export_patched"):
            bits.append("Export.lua patched")
        if r.get("removed_lua"):
            bits.append("scripts removed")
        if r.get("export_cleaned"):
            bits.append("Export.lua cleaned")
        lines.append(f"{name}: " + (", ".join(bits) if bits else "ok"))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install the PitBoss DCS export scripts (frequency gate + crew chief)."
    )
    parser.add_argument("--status", action="store_true", help="Show install status only")
    parser.add_argument("--uninstall", action="store_true", help="Remove scripts + Export.lua hook")
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help=(
            "Override path to ATC-RadioExport.lua or its folder (installer staging dir); "
            "the other scripts are taken from the same folder"
        ),
    )
    parser.add_argument(
        "--allow-bridge",
        action="store_true",
        help=(
            "Let Saved Games hook scripts reach the DCS radio menu "
            "(adds a marked block to Config\\autoexec.cfg; asks first)"
        ),
    )
    parser.add_argument(
        "--remove-bridge",
        action="store_true",
        help="Take the PitBoss block out of Config\\autoexec.cfg again",
    )
    parser.add_argument(
        "--allow-panel",
        action="store_true",
        help=(
            "Let a multiplayer client reach the ground crew "
            "(adds a marked block to the DCS radio menu file; asks first)"
        ),
    )
    parser.add_argument(
        "--remove-panel",
        action="store_true",
        help="Take the PitBoss block out of the DCS radio menu file again",
    )
    parser.add_argument(
        "--bridge-state",
        action="append",
        choices=KNOWN_STATES,
        default=None,
        help=(
            "DCS Lua state to allow with --allow-bridge (default: server). "
            "Use the one 'ground_crew_link.py ping' says holds the radio menu"
        ),
    )
    parser.add_argument("--yes", action="store_true", help="Do not ask before --allow-bridge")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

    if args.remove_bridge:
        results = remove_bridge_all()
        print(format_install_report(results))
        return 0 if all(r.get("ok") for r in results) else 1

    if args.remove_panel:
        results = remove_panel_all()
        print(format_install_report(results))
        return 0 if all(r.get("ok") for r in results) else 1

    if args.allow_panel:
        print(PANEL_NOTICE)
        if not args.yes:
            try:
                answer = input("\nAdd it now? [y/N] ").strip().casefold()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes"):
                print("Nothing changed.")
                return 1
        results = allow_panel_all()
        print(format_install_report(results))
        if results and all(r.get("ok") for r in results):
            print("Restart DCS for it to take effect.")
            return 0
        return 1

    if args.allow_bridge:
        print(bridge_notice(args.bridge_state))
        if not args.yes:
            try:
                answer = input("\nAdd it now? [y/N] ").strip().casefold()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes"):
                print("Nothing changed.")
                return 1
        results = allow_bridge_all(states=args.bridge_state)
        print(format_install_report(results))
        if results and all(r.get("ok") for r in results):
            print("Restart DCS for it to take effect.")
            return 0
        return 1

    if args.status:
        rows = status_all()
        if not rows:
            print("No DCS Saved Games profiles found.")
            return 1
        for row in rows:
            if row["ready"]:
                flag = "READY"
            elif row["outdated"]:
                flag = "OUTDATED"
            else:
                flag = "MISSING"
            print(
                f"{Path(row['profile']).name}: {flag}  "
                f"(radio={row['radio_lua_present']} cockpit={row['cockpit_lua_present']} "
                f"hook={row['export_hooked']})"
            )
            if row["hook_outdated"]:
                ground = "OUTDATED"
            else:
                ground = "present" if row["hook_present"] else "missing"
            allowed = ", ".join(row["bridge_states"]) or "not added"
            print(f"    ground crew hook: {ground}   autoexec.cfg permission: {allowed}")
        for row in panel_status_all():
            state = "ready" if row["panel_ready"] else ("out of date" if row["panel_present"] else "not added")
            print(f"    {row['root']}: multiplayer radio menu block: {state}")
        return 0 if all(r["ready"] for r in rows) else 2

    if args.uninstall:
        results = uninstall_all()
        print(format_install_report(results))
        return 0 if all(r.get("ok") for r in results) else 1

    results = install_all(source_lua=args.source)
    print(format_install_report(results))
    ok = all(r.get("ok") for r in results)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
