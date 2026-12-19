#!/usr/bin/env python3
"""
Per-user custom step keywords that survive PitBoss updates.

Mission phrases live on flow steps as ``voice_phrases``. Shipped flow files are
replaced on update, so each install also keeps ``user_keywords.json`` next to
config.json. That file is not packed into the installer. Saving Keywords writes
the overlay immediately; loading a mission lays the overlay back onto the steps.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OVERLAY_NAME = "user_keywords.json"


def overlay_path(atc_dir: Path | None = None) -> Path:
    return (atc_dir or HERE) / OVERLAY_NAME


def flow_key(path: Path | str, *, atc_dir: Path | None = None) -> str:
    """Stable overlay key: posix path relative to atc/ when possible."""
    root = (atc_dir or HERE).resolve()
    raw = Path(path)
    resolved = raw if raw.is_absolute() else (root / raw)
    try:
        return resolved.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return resolved.as_posix().replace("\\", "/")


def parse_phrases(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        text = str(raw or "")
        parts = []
        buf = ""
        for ch in text:
            if ch in "\n,;":
                parts.append(buf)
                buf = ""
            else:
                buf += ch
        parts.append(buf)
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        phrase = part.strip()
        if phrase and phrase not in seen:
            seen.add(phrase)
            out.append(phrase)
    return out


def _mission_steps(mission: dict[str, Any]) -> list[dict[str, Any]]:
    steps = mission.get("steps")
    if isinstance(steps, list):
        return [s for s in steps if isinstance(s, dict)]
    outbound = mission.get("outbound") if isinstance(mission.get("outbound"), list) else []
    inbound = mission.get("inbound") if isinstance(mission.get("inbound"), list) else []
    return [s for s in list(outbound) + list(inbound) if isinstance(s, dict)]


def load_overlay(atc_dir: Path | None = None) -> dict[str, Any]:
    path = overlay_path(atc_dir)
    if not path.is_file():
        return {"flows": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {"flows": {}}
    if not isinstance(data, dict):
        return {"flows": {}}
    flows = data.get("flows")
    if not isinstance(flows, dict):
        data["flows"] = {}
    return data


def save_overlay(data: dict[str, Any], atc_dir: Path | None = None) -> None:
    path = overlay_path(atc_dir)
    payload = {"flows": data.get("flows") if isinstance(data.get("flows"), dict) else {}}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _flow_bucket(data: dict[str, Any], key: str) -> dict[str, Any]:
    flows = data.setdefault("flows", {})
    if not isinstance(flows, dict):
        flows = {}
        data["flows"] = flows
    bucket = flows.get(key)
    if not isinstance(bucket, dict):
        bucket = {}
        flows[key] = bucket
    return bucket


def apply_to_mission(
    mission: dict[str, Any],
    flow_path: Path | str,
    *,
    atc_dir: Path | None = None,
) -> dict[str, Any]:
    """Lay saved phrases for this flow onto matching step ids."""
    if not isinstance(mission, dict):
        return mission
    key = flow_key(flow_path, atc_dir=atc_dir)
    bucket = load_overlay(atc_dir).get("flows", {}).get(key)
    if not isinstance(bucket, dict) or not bucket:
        return mission
    for step in _mission_steps(mission):
        sid = str(step.get("id") or "").strip()
        if not sid or sid not in bucket:
            continue
        phrases = parse_phrases(bucket.get(sid))
        if phrases:
            step["voice_phrases"] = phrases
        else:
            step.pop("voice_phrases", None)
    return mission


def record_step(
    flow_path: Path | str,
    step_id: str,
    phrases: Any,
    *,
    atc_dir: Path | None = None,
) -> None:
    sid = str(step_id or "").strip()
    if not sid:
        return
    data = load_overlay(atc_dir)
    bucket = _flow_bucket(data, flow_key(flow_path, atc_dir=atc_dir))
    bucket[sid] = parse_phrases(phrases)
    save_overlay(data, atc_dir)


def record_mission(
    mission: dict[str, Any],
    flow_path: Path | str,
    *,
    atc_dir: Path | None = None,
) -> None:
    """Write current step phrases for this flow. Empty overlay entries stay empty."""
    if not isinstance(mission, dict):
        return
    data = load_overlay(atc_dir)
    key = flow_key(flow_path, atc_dir=atc_dir)
    bucket = _flow_bucket(data, key)
    changed = False
    for step in _mission_steps(mission):
        sid = str(step.get("id") or "").strip()
        if not sid:
            continue
        phrases = parse_phrases(step.get("voice_phrases"))
        if phrases or sid in bucket:
            bucket[sid] = phrases
            changed = True
    if changed:
        save_overlay(data, atc_dir)


def harvest_flow_file(
    path: Path,
    data: dict[str, Any],
    *,
    atc_dir: Path | None = None,
    overwrite: bool = False,
) -> bool:
    """Copy voice_phrases from one flow file into the overlay. Returns True if changed."""
    try:
        mission = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(mission, dict):
        return False
    key = flow_key(path, atc_dir=atc_dir)
    bucket = _flow_bucket(data, key)
    changed = False
    for step in _mission_steps(mission):
        sid = str(step.get("id") or "").strip()
        if not sid:
            continue
        phrases = parse_phrases(step.get("voice_phrases"))
        if not phrases:
            continue
        if sid in bucket and not overwrite:
            continue
        if bucket.get(sid) != phrases:
            bucket[sid] = phrases
            changed = True
    if not bucket:
        flows = data.get("flows")
        if isinstance(flows, dict):
            flows.pop(key, None)
    return changed


def harvest_flows(
    atc_dir: Path | None = None,
    *,
    overwrite: bool = False,
) -> bool:
    """
    Snapshot keywords currently stored in flow files.

    Used before an installer replaces shipped flows, and on startup so phrases
    already on disk are kept even if the user never re-saves Keywords.
    Existing overlay entries win unless overwrite=True.
    """
    root = atc_dir or HERE
    flows_dir = root / "flows"
    data = load_overlay(root)
    changed = False
    if flows_dir.is_dir():
        for path in sorted(flows_dir.glob("*.json")):
            if harvest_flow_file(path, data, atc_dir=root, overwrite=overwrite):
                changed = True
    if changed or (overlay_path(root).is_file() is False and data.get("flows")):
        save_overlay(data, root)
        return True
    return changed


def _self_check() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        flows = root / "flows"
        flows.mkdir()
        flow = flows / "nellis_default.json"
        flow.write_text(
            json.dumps(
                {
                    "name": "Nellis Default",
                    "steps": [
                        {"id": "del_clearance", "voice_phrases": ["hit me with the clearance"]},
                        {"id": "gnd_taxi"},
                    ],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        harvest_flows(root)
        overlay = load_overlay(root)
        assert overlay["flows"]["flows/nellis_default.json"]["del_clearance"] == [
            "hit me with the clearance"
        ]

        # Simulate an update that restores the shipped flow with no phrases.
        flow.write_text(
            json.dumps(
                {
                    "name": "Nellis Default",
                    "steps": [{"id": "del_clearance"}, {"id": "gnd_taxi"}],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        mission = json.loads(flow.read_text(encoding="utf-8"))
        apply_to_mission(mission, flow, atc_dir=root)
        assert mission["steps"][0]["voice_phrases"] == ["hit me with the clearance"]
        assert "voice_phrases" not in mission["steps"][1]

        record_step(flow, "gnd_taxi", ["lets roll"], atc_dir=root)
        record_step(flow, "del_clearance", [], atc_dir=root)
        mission = json.loads(flow.read_text(encoding="utf-8"))
        apply_to_mission(mission, flow, atc_dir=root)
        assert "voice_phrases" not in mission["steps"][0]
        assert mission["steps"][1]["voice_phrases"] == ["lets roll"]

        # Harvest must not clobber a later overlay edit with stale flow phrases.
        flow.write_text(
            json.dumps(
                {
                    "steps": [
                        {
                            "id": "del_clearance",
                            "voice_phrases": ["stale shipped phrase"],
                        }
                    ]
                }
            )
            + "\n",
            encoding="utf-8",
        )
        harvest_flows(root)
        overlay = load_overlay(root)
        assert overlay["flows"]["flows/nellis_default.json"]["del_clearance"] == []
        print("user_keywords ok")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--harvest",
        action="store_true",
        help="Copy voice_phrases from atc/flows into user_keywords.json",
    )
    parser.add_argument(
        "--atc-dir",
        type=Path,
        default=HERE,
        help="Installed atc folder (needed when this script runs from setup temp)",
    )
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args(argv)
    if args.self_check:
        _self_check()
        return 0
    if args.harvest:
        harvest_flows(args.atc_dir)
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
