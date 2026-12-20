#!/usr/bin/env python3
"""
Build atc/crew_chief/sounds/ from the two sources the crew chief was made from.

Run once by a maintainer; the output is committed and ships with the app.

  py -3 tools/build_crew_chief_sounds.py ^
      --pack "C:\\path\\VirtualF16CrewChief_V9.zip" ^
      --miz  "C:\\path\\Mission1.miz"

Sources
  --pack  The "Virtual F-16 Crew Chief" VoiceAttack pack. Its nested Sounds.zip
          holds the chief's lines (vCrewChief/...), including the ma'am
          variants, small talk, Say Again and acknowledgement pools.
  --miz   A DCS mission that carries the per-event callouts the pack lacks
          (Sounds/CC/...): the individual flight-control movement calls and
          the refuel-door calls.

What is left out
  * The pack's long timed clips. They read a whole check aloud on a fixed
    schedule; PitBoss calls each movement as the pilot actually makes it.
  * The mission's recorded pilot lines (Sounds/CC/Pilot). The pilot speaks.

Only the standard library is used.
"""

from __future__ import annotations

import argparse
import io
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "atc" / "crew_chief" / "sounds"

PACK_INNER_ZIP = "Sounds.zip"
PACK_PREFIX = "vCrewChief/"
# Timed read-throughs replaced by per-event callouts.
PACK_SKIP = {
    "15aTrimMovements.mp3",
    "17BigMovements.mp3",
    "18Channel1Movement.mp3",
    "18Channel2Movement.mp3",
    "RefuelingDoorCheck.mp3",
}

MIZ_PREFIX = "Sounds/CC/"
# Mission clip (relative to Sounds/CC/) -> path under the output folder.
MIZ_TAKE_DIRS = ("Mvmts/",)
MIZ_TAKE_FILES = ("DoorOpen.ogg", "DoorClosed.ogg", "AARDoor.ogg")

AUDIO_SUFFIXES = {".mp3", ".ogg", ".wav"}
# Lines recorded for PitBoss itself (the shout from outside the jet) live here
# and are never deleted by --clean.
KEEP_DIR = "Outside"


def _pack_members(pack: Path) -> list[tuple[str, bytes]]:
    with zipfile.ZipFile(pack) as outer:
        try:
            inner_bytes = outer.read(PACK_INNER_ZIP)
        except KeyError as exc:
            raise SystemExit(f"{pack.name} has no {PACK_INNER_ZIP}") from exc
    out: list[tuple[str, bytes]] = []
    with zipfile.ZipFile(io.BytesIO(inner_bytes)) as inner:
        for info in inner.infolist():
            name = info.filename
            if info.is_dir() or not name.startswith(PACK_PREFIX):
                continue
            rel = name[len(PACK_PREFIX) :]
            if Path(rel).suffix.lower() not in AUDIO_SUFFIXES:
                continue
            if rel in PACK_SKIP:
                continue
            out.append((rel, inner.read(info)))
    return out


def _miz_members(miz: Path) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    with zipfile.ZipFile(miz) as archive:
        for info in archive.infolist():
            name = info.filename
            if info.is_dir() or not name.startswith(MIZ_PREFIX):
                continue
            rel = name[len(MIZ_PREFIX) :]
            if Path(rel).suffix.lower() not in AUDIO_SUFFIXES:
                continue
            if rel in MIZ_TAKE_FILES or any(rel.startswith(d) for d in MIZ_TAKE_DIRS):
                out.append((rel, archive.read(info)))
    return out


def _safe_target(out_dir: Path, rel: str) -> Path:
    """Refuse archive names that would land outside the output folder."""
    target = (out_dir / rel).resolve()
    if out_dir.resolve() not in target.parents:
        raise SystemExit(f"Refusing unsafe archive path: {rel}")
    return target


def build(pack: Path, miz: Path, out_dir: Path, *, clean: bool = False) -> dict[str, int]:
    pack_files = _pack_members(pack)
    miz_files = _miz_members(miz)
    if not pack_files:
        raise SystemExit(f"No {PACK_PREFIX} audio found in {pack.name}")
    missing = [f for f in MIZ_TAKE_FILES if f not in {rel for rel, _ in miz_files}]
    if missing or not any(rel.startswith("Mvmts/") for rel, _ in miz_files):
        raise SystemExit(f"{miz.name} is missing crew chief clips: {missing or 'Mvmts/*'}")

    if clean and out_dir.is_dir():
        for path in sorted(out_dir.rglob("*"), reverse=True):
            if KEEP_DIR in path.relative_to(out_dir).parts:
                continue  # the pilot's own recordings, not from the pack or the mission
            if path.is_file() and path.suffix.lower() in AUDIO_SUFFIXES:
                path.unlink()
            elif path.is_dir() and not any(path.iterdir()):
                path.rmdir()

    written = 0
    total = 0
    # Pack first; a mission clip of the same stem never overrides a pack clip.
    seen_stems: set[str] = set()
    for source, files in (("pack", pack_files), ("miz", miz_files)):
        for rel, data in sorted(files):
            stem = str(Path(rel).with_suffix("")).replace("\\", "/").casefold()
            if stem in seen_stems:
                continue
            seen_stems.add(stem)
            target = _safe_target(out_dir, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.is_file() or target.read_bytes() != data:
                target.write_bytes(data)
                written += 1
            total += len(data)
            print(f"  {source:4s} {rel}")
    return {
        "pack": len(pack_files),
        "miz": len(miz_files),
        "clips": len(seen_stems),
        "written": written,
        "bytes": total,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import the crew chief sound clips.")
    parser.add_argument("--pack", type=Path, required=True, help="VirtualF16CrewChief zip")
    parser.add_argument("--miz", type=Path, required=True, help="Mission with Sounds/CC clips")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output folder")
    parser.add_argument(
        "--clean", action="store_true", help="Delete existing clips in the output folder first"
    )
    args = parser.parse_args(argv)
    for path in (args.pack, args.miz):
        if not path.is_file():
            print(f"Not found: {path}")
            return 1
    stats = build(args.pack, args.miz, args.out, clean=args.clean)
    print(
        f"{stats['clips']} clips in {args.out} "
        f"({stats['bytes'] / 1_048_576:.1f} MB; {stats['written']} written; "
        f"{stats['pack']} from the pack, {stats['miz']} from the mission)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
