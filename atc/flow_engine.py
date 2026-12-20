#!/usr/bin/env python3
"""
Mission flight flow engine: next/back/reset/flip/play + localhost HTTP control.
"""

from __future__ import annotations

import argparse
import copy
import json
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import atc_phrase  # noqa: E402
import srs_radio  # noqa: E402
import user_keywords  # noqa: E402
import voice_intent  # noqa: E402

CONFIG_PATH = HERE / "config.json"
AIRPORTS_PATH = HERE / "airports.json"
STATE_PATH = HERE / "flow_state.json"


def load_json(path: Path) -> Any:
    with path.open(encoding="utf-8-sig") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def load_app_config(path: Path | None = None) -> dict[str, Any]:
    """
    Load config.json, creating it from config.example.json on first run.

    Dedicated-server copies often have no config.json yet; the example is enough
    to open Setup and switch the role to Host.
    """
    cfg_path = path or CONFIG_PATH
    if cfg_path.is_file():
        data = load_json(cfg_path)
        if isinstance(data, dict):
            return data
        raise ValueError(f"{cfg_path.name} is not a JSON object")
    example = cfg_path.parent / "config.example.json"
    if example.is_file():
        data = load_json(example)
        if not isinstance(data, dict):
            raise ValueError("config.example.json is not a JSON object")
        try:
            save_json(cfg_path, data)
            print(f"Created {cfg_path.name} from config.example.json", file=sys.stderr)
            try:
                import app_diag

                app_diag.info(app_diag.CAT_CONFIG, f"created {cfg_path.name} from example")
            except Exception:
                pass
        except OSError as exc:
            print(f"WARNING: could not write {cfg_path.name}: {exc}", file=sys.stderr)
            try:
                import app_diag

                app_diag.warn(app_diag.CAT_CONFIG, f"could not write {cfg_path.name}: {exc}")
            except Exception:
                pass
        return data
    raise FileNotFoundError(
        f"Missing {cfg_path.name}. Copy config.example.json to config.json."
    )


_DEFAULT_FLOW_REL = "flows/nellis_default.json"


def resolve_flow_path(config: dict[str, Any], *, repair: bool = True) -> Path:
    """
    Active mission path from config.

    If the saved flow_file is missing (renamed / deleted) and repair=True, fall
    back to the Nellis base template and rewrite config['flow_file'] so the app
    still opens instead of crashing on launch.
    """
    rel = str(config.get("flow_file") or "").strip() or _DEFAULT_FLOW_REL
    path = Path(rel)
    if not path.is_absolute():
        path = HERE / path
    if path.is_file():
        return path
    fallback = HERE / _DEFAULT_FLOW_REL
    if (
        repair
        and fallback.is_file()
        and fallback.resolve() != path.resolve()
    ):
        print(
            f"WARNING: flow file missing ({path}); using {_DEFAULT_FLOW_REL}",
            file=sys.stderr,
        )
        if isinstance(config, dict):
            config["flow_file"] = _DEFAULT_FLOW_REL
            config["_flow_file_repaired"] = True
        return fallback
    return path


def is_base_flow_path(path: Path | str) -> bool:
    """Base templates are flows named *_default.json — not user-saved plans."""
    return Path(path).name.endswith("_default.json")


def mission_steps(mission: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Full timeline steps.
    Prefers mission['steps']; legacy outbound+inbound are concatenated.
    """
    if isinstance(mission.get("steps"), list):
        return mission["steps"]
    outbound = list(mission.get("outbound") or [])
    inbound = list(mission.get("inbound") or [])
    return outbound + inbound


def enabled_steps(mission: dict[str, Any], direction: str | None = None) -> list[dict[str, Any]]:
    """Enabled steps from the full timeline. `direction` ignored (legacy compat)."""
    del direction  # unused — single timeline
    return [s for s in mission_steps(mission) if s.get("enabled", True)]


def normalize_mission_to_steps(mission: dict[str, Any]) -> dict[str, Any]:
    """Canonicalize mission to a single steps list (drops outbound/inbound keys)."""
    steps = mission_steps(mission)
    mission["steps"] = steps
    mission.pop("outbound", None)
    mission.pop("inbound", None)
    return mission


class FlowEngine:
    def __init__(
        self,
        config: dict[str, Any] | None = None,
        dry_run: bool = False,
        *,
        persist_state: bool = True,
        initial_state: dict[str, Any] | None = None,
        mission: dict[str, Any] | None = None,
        airports: dict[str, Any] | None = None,
    ) -> None:
        self.config = dict(config or load_app_config())
        if dry_run:
            self.config["dry_run"] = True
        srs_radio.apply_config(self.config)
        self.mutex = threading.RLock()
        self.persist_state = bool(persist_state)
        self.airports = dict(airports) if airports is not None else load_json(AIRPORTS_PATH)
        if mission is not None:
            self.mission = copy.deepcopy(mission)
        else:
            flow_path = resolve_flow_path(self.config)
            self.mission = load_json(flow_path)
            user_keywords.apply_to_mission(self.mission, flow_path)
        # In-memory unify; disk migrates on next UI save
        if "steps" not in self.mission and ("outbound" in self.mission or "inbound" in self.mission):
            self.mission["steps"] = mission_steps(self.mission)
        if initial_state is not None:
            self.state = dict(initial_state)
        elif self.persist_state:
            self.state = self._load_state()
        else:
            self.state = self._blank_state()
        # Client-injected radios for a host with no local DCS/SRS.
        self.remote_radios: srs_radio.RadioState | None = None
        # Multi-pilot: other flights Tower must sequence against.
        self.flow_key = ""
        self.list_departure_peers = None
        # Host queues TX per channel; mutation still runs immediately.
        self.defer_tx = False
        self.pending_tx: dict[str, Any] | None = None
        # When defer_tx: cursor / readback / agency handoff wait until ExternalAudio
        # exits 0. Otherwise Fly advances (and paints LAST HEARD) on a queued job.
        self._pending_advance_kind: str | None = None
        self._pending_bandsaw_advance: bool = False
        self._deferred_readback: tuple[Any, ...] | None = None
        self._deferred_agency: tuple[str, str] | None = None
        self._deferred_voice_tx: dict[str, Any] | None = None
        self.sync_requested_runway_from_mission()
        try:
            import tanker as tanker_mod

            tanker_mod.reconcile_aar_overlay(self)
        except Exception:
            pass
        # Persist cleared/restored runway so a stale flow_state.json does not linger.
        try:
            self.save_state()
        except Exception:
            pass

    @staticmethod
    def _blank_state() -> dict[str, Any]:
        return {
            "index": 0,
            "last_step_id": None,
            "active_takeoff_mode": None,
            "pending_takeoff_offer": None,
            "takeoff_offer_rolled": False,
            "contact_phase": "field",
            "last_agency": "delivery",
        }

    def _load_state(self) -> dict[str, Any]:
        if STATE_PATH.is_file():
            try:
                return load_json(STATE_PATH)
            except json.JSONDecodeError:
                pass
        return self._blank_state()

    def set_remote_radios(
        self,
        freqs_mhz: list[float] | None,
        *,
        fresh: bool = True,
        selected_mhz: float | None = None,
    ) -> None:
        """Use a client's tuned radios instead of the host's local SRS/DCS."""
        if freqs_mhz is None:
            self.remote_radios = None
            return
        self.remote_radios = srs_radio.RadioState(
            source="client",
            freqs_mhz=[float(f) for f in freqs_mhz],
            selected_mhz=selected_mhz,
            unit="client",
            age_s=0.0,
            fresh=bool(fresh),
        )

    def emit_radio(
        self,
        *,
        text: str = "",
        file_path: str = "",
        tx_name: str,
        freq: float,
        mod: str,
        channel: str | None = None,
        voice_override: str | None = None,
        step: dict[str, Any] | None = None,
    ) -> int:
        """TX on SRS, or stash the payload when the host is queueing the channel."""
        payload: dict[str, Any] = {
            "text": text,
            "file_path": file_path,
            "tx_name": tx_name,
            "freq": freq,
            "mod": mod,
            "channel": str(channel or "other"),
            "voice": voice_override,
            "step": step,
            "config": self.config,
            "airport": self.airport(),
            "radio": self.remote_radios,
        }
        if self.defer_tx:
            self.pending_tx = payload
            return 0
        if file_path:
            return atc_phrase.transmit_file(
                self.config,
                self.airport(),
                file_path,
                tx_name,
                freq,
                mod,
                radio=self.remote_radios,
            )
        return atc_phrase.transmit(
            self.config,
            self.airport(),
            text,
            tx_name,
            freq,
            mod,
            channel=channel,
            voice_override=voice_override,
            step=step,
            radio=self.remote_radios,
        )

    def take_pending_tx(self) -> dict[str, Any] | None:
        job = self.pending_tx
        self.pending_tx = None
        return job

    def _schedule_advance_after_tx(
        self,
        step: dict[str, Any] | None,
        *,
        force_advance: bool = False,
        kind: str = "skip",
    ) -> None:
        """Advance now, or remember to advance only after Host hub TX succeeds."""
        should = bool(force_advance or not self._hold_cursor_after_tx(step))
        if getattr(self, "defer_tx", False):
            self._pending_advance_kind = kind if should else None
            return
        if not should:
            return
        if kind == "one":
            steps = self.steps
            self.state["index"] = min(int(self.state.get("index") or 0) + 1, len(steps))
            return
        self.state["index"] = int(self.state.get("index") or 0) + 1
        self._advance_past_skippable()

    def commit_deferred_tx_success(self, *, apply_advance: bool = True) -> None:
        """ExternalAudio exited 0 — apply readback / agency / cursor that waited."""
        rb = getattr(self, "_deferred_readback", None)
        self._deferred_readback = None
        voice_tx = getattr(self, "_deferred_voice_tx", None)
        self._deferred_voice_tx = None
        if voice_tx and isinstance(self.state, dict):
            self.state["last_tx_text"] = str(voice_tx.get("text") or "")
            self.state["last_tx_channel"] = str(voice_tx.get("channel") or "")
            tmpl = str(voice_tx.get("template") or "")
            if tmpl or not self.state.get("awaiting_readback"):
                self.state["last_tx_template"] = tmpl
            try:
                atc_phrase.stamp_last_tx(
                    self.state,
                    text=str(voice_tx.get("text") or ""),
                    deferred=False,
                )
            except Exception:
                pass
        if rb is not None:
            self._record_readback_expectation(*rb)
        agency = getattr(self, "_deferred_agency", None)
        self._deferred_agency = None
        if agency is not None:
            try:
                import agencies as agencies_mod

                agencies_mod.note_tx(self.state, agency[0], agency[1])
            except Exception:
                pass
        kind = getattr(self, "_pending_advance_kind", None)
        self._pending_advance_kind = None
        if apply_advance:
            if kind == "one":
                steps = self.steps
                self.state["index"] = min(
                    int(self.state.get("index") or 0) + 1, len(steps)
                )
            elif kind == "skip":
                self.state["index"] = int(self.state.get("index") or 0) + 1
                self._advance_past_skippable()
            if getattr(self, "_pending_bandsaw_advance", False):
                self._pending_bandsaw_advance = False
                try:
                    import voice_engine as voice_engine_mod

                    voice_engine_mod._advance_past_bandsaw(self)
                except Exception:
                    pass
        else:
            self._pending_bandsaw_advance = False
        try:
            atc_phrase.note_tx_finished(self.state)
        except Exception:
            pass
        self.save_state()

    def abandon_deferred_tx(self) -> None:
        """Hub TX failed — drop queued success side-effects; keep cursor on the step."""
        rb = getattr(self, "_deferred_readback", None)
        self._deferred_readback = None
        self._deferred_agency = None
        self._deferred_voice_tx = None
        self._pending_advance_kind = None
        self._pending_bandsaw_advance = False
        # play_step stamped last_step_id before EA spoke — clear so Watch can retry.
        if rb is not None:
            step = rb[0] if rb else None
            sid = str((step or {}).get("id") or "")
            if sid and str(self.state.get("last_step_id") or "") == sid:
                self.state.pop("last_step_id", None)
        atc_phrase.revert_failed_radio_tx(self.state)
        self.save_state()

    def sync_requested_runway_from_mission(self) -> None:
        """
        Pilot runway stickiness:
        - Base / default flow → always clear (wind / ops default).
        - Saved mission → restore whatever that file has (or clear if none).
        Prevents flow_state.json from remembering a test request across new flights.
        """
        path = resolve_flow_path(self.config)
        if is_base_flow_path(path):
            atc_phrase.set_requested_runway(None, mission=self.mission, state=self.state)
            return
        mission = self.mission or {}
        req = atc_phrase.normalize_runway(mission.get("requested_runway"))
        scope = str(mission.get("requested_runway_scope") or "").strip().lower()
        atc_phrase.set_requested_runway(
            req, mission=self.mission, state=self.state, scope=scope or None
        )

    def save_state(self) -> None:
        # Drop legacy direction from state if present
        self.state.pop("direction", None)
        if not self.persist_state:
            return
        save_json(STATE_PATH, self.state)

    def _advance_past_skippable(self) -> None:
        """Skip lineup when rolling; honor any approach skip hooks."""
        steps = self.steps
        if not steps:
            return
        if self.state.get("manual_step_view"):
            # Parked there by an arrow — do not walk off it on the next poll.
            return
        idx = int(self.state.get("index") or 0)
        if idx < 0:
            idx = 0
        while idx < len(steps) and self._step_is_skippable(steps[idx]):
            idx += 1
        self.state["index"] = idx
        self._park_pending_departure_handoff()

    def _step_is_skippable(self, step: dict[str, Any] | None) -> bool:
        if not step:
            return False
        tanker_skip = False
        try:
            import tanker as tanker_mod

            tanker_skip = tanker_mod.should_skip_tanker_step(step, self.state)
        except Exception:
            tanker_skip = False
        return bool(
            tanker_skip
            or atc_phrase.should_skip_takeoff_step(step, self.mission, self.state)
            or atc_phrase.should_skip_approach_step(step, self.mission, self.state)
            or atc_phrase.should_skip_control_step(step, self.state)
            or atc_phrase.should_skip_joshua_step(
                step,
                airport=self.airport(),
                state=self.state,
                config=self.config,
            )
            or atc_phrase.should_skip_cruise_climb_step(step, self.mission, self.state)
        )

    def _retreat_past_skippable(self, idx: int) -> int:
        """
        Walk backward to a step that is actually playable.

        Forward-only skipping (e.g. rolling skips LUAW) used to trap Back/seek
        when retreating onto a skipped step immediately jumped forward again.
        """
        steps = self.steps
        if not steps:
            return 0
        idx = min(max(0, int(idx)), len(steps) - 1)
        while idx > 0 and self._step_is_skippable(steps[idx]):
            idx -= 1
        return idx

    def _clear_landing_progress_if_before_clear_land(self, idx: int) -> None:
        """Reset per-ship landing tracking when cursor moves to/before clear_land."""
        steps = self.steps
        if not steps or not isinstance(self.state, dict):
            return
        clear_i = next(
            (
                i
                for i, s in enumerate(steps)
                if str(s.get("template") or "") == "clear_land"
            ),
            None,
        )
        if clear_i is None or int(idx) > clear_i:
            return
        for key in (
            "landing_cleared_seats",
            "landing_ships_total",
            "_landing_clear_built_seat",
        ):
            self.state.pop(key, None)

    def _maybe_roll_takeoff_offer(self, step: dict[str, Any] | None) -> None:
        """
        Once per sortie, when arriving at a tower takeoff step, maybe offer rolling.
        Sets pending_takeoff_offer=rolling so Fly can Accept/Deny (and Play asks).
        """
        if not step or self.state.get("takeoff_offer_rolled"):
            return
        if not atc_phrase.is_takeoff_related_template(step.get("template")):
            return
        # Already chose rolling (pilot request) — don't re-offer
        if str(self.state.get("active_takeoff_mode") or "").strip().casefold() == "rolling":
            self.state["takeoff_offer_rolled"] = True
            self.save_state()
            return
        if atc_phrase.pending_takeoff_offer(self.state):
            self.state["takeoff_offer_rolled"] = True
            self.save_state()
            return
        chance = atc_phrase.takeoff_offer_chance(self.config, self.mission)
        self.state["takeoff_offer_rolled"] = True
        if random.random() < chance:
            self.state["pending_takeoff_offer"] = "rolling"
        self.save_state()

    def _departure_handoff_index(self) -> int | None:
        return next(
            (
                i
                for i, step in enumerate(self.steps)
                if str(step.get("template") or "") == "departure_handoff"
            ),
            None,
        )

    def _remember_manual_cursor(self, idx: int) -> None:
        """Arrows / seek past Blackjack handoff must not be yanked back."""
        handoff_i = self._departure_handoff_index()
        if handoff_i is None:
            return
        if idx > handoff_i:
            self.state["manual_cursor"] = True
        else:
            self.state.pop("manual_cursor", None)

    def _park_pending_departure_handoff(self) -> None:
        """
        After Departure radar / climb, stay on the Blackjack handoff.

        Skipping the unused climb-to-cruise step must not walk the cursor onto
        Control → Approach. A leftover recovery cursor plus a filed TORYE
        (outbound local hop) made Watch hand to Approach instead of Blackjack.
        An explicit seek past the handoff (Fly arrows) is left alone.
        """
        if self.state.get("manual_cursor"):
            return
        last_id = str(self.state.get("last_step_id") or "").strip()
        last_tmpl = str(self.state.get("last_tx_template") or "").strip().lower()
        played_tmpl = last_tmpl
        for step in self.steps:
            if str(step.get("id") or "").strip() == last_id:
                played_tmpl = str(step.get("template") or last_tmpl).strip().lower()
                break
        if played_tmpl not in ("radar_contact", "climb_cruise"):
            return
        handoff_i = self._departure_handoff_index()
        if handoff_i is None:
            return
        idx = int(self.state.get("index") or 0)
        if idx > handoff_i:
            self.state["index"] = handoff_i

    def prepare_takeoff_cursor(self) -> None:
        """Skip LUAW if needed + maybe arm a rolling offer for the current step."""
        self._advance_past_skippable()
        steps = self.steps
        idx = int(self.state.get("index") or 0)
        step = steps[idx] if steps and 0 <= idx < len(steps) else None
        self._maybe_roll_takeoff_offer(step)

    def reload(self) -> None:
        if not self.persist_state:
            # Multi-pilot sessions own their config/mission; do not clobber from disk.
            return
        self.config = load_app_config()
        if self.config.get("dry_run"):
            pass
        self.airports = load_json(AIRPORTS_PATH)
        flow_path = resolve_flow_path(self.config)
        self.mission = load_json(flow_path)
        user_keywords.apply_to_mission(self.mission, flow_path)
        if "steps" not in self.mission and ("outbound" in self.mission or "inbound" in self.mission):
            self.mission["steps"] = mission_steps(self.mission)
        self.sync_requested_runway_from_mission()
        try:
            self.save_state()
        except Exception:
            pass

    @property
    def steps(self) -> list[dict[str, Any]]:
        return enabled_steps(self.mission)

    def current_step(self) -> dict[str, Any] | None:
        steps = self.steps
        if not steps:
            return None
        self.prepare_takeoff_cursor()
        idx = int(self.state.get("index") or 0)
        if idx < 0:
            idx = 0
        if idx >= len(steps):
            idx = len(steps) - 1
        self.state["index"] = idx
        return steps[idx]

    def status(self) -> dict[str, Any]:
        steps = self.steps
        self.prepare_takeoff_cursor()
        idx = int(self.state.get("index") or 0)
        if idx < 0:
            idx = 0
        at_end = bool(steps) and idx >= len(steps)
        step = None if at_end or not steps else steps[min(idx, len(steps) - 1)]
        takeoff_mode = atc_phrase.resolve_active_takeoff_mode(self.mission, self.state)
        pending = atc_phrase.pending_takeoff_offer(self.state)
        return {
            "mission": self.mission.get("name"),
            "index": idx,
            "step_number": None if at_end or not steps else idx + 1,  # 1-based for UI
            "total": len(steps),
            "at_end": at_end,
            "step": step,
            "label": None if not step else f"{step.get('phase', '').upper()} · {step.get('label')}",
            "active_takeoff_mode": takeoff_mode,
            "pending_takeoff_offer": pending,
            "takeoff_mode_label": atc_phrase.takeoff_mode_label(takeoff_mode),
            "steps": [
                {
                    "index": i,
                    "number": i + 1,
                    "id": s.get("id"),
                    "label": f"{s.get('phase', '').upper()} · {s.get('label')}",
                    "channel": s.get("channel"),
                }
                for i, s in enumerate(steps)
            ],
        }

    def seek(self, index: int) -> dict[str, Any]:
        """
        Move cursor to step index (0-based) without transmitting.

        An arrow press wins over the skip rules: it may park on a step the
        flow would auto-skip (the Control check-in after checking in, say),
        and Fly shows that step instead of the agency it is nudging you to.
        Both hold only until the next transmission clears manual_step_view.
        """
        steps = self.steps
        if not steps:
            raise RuntimeError("No enabled steps")
        idx = max(0, min(int(index), len(steps)))  # len(steps) == past end
        self.state["index"] = idx
        self.state["manual_step_view"] = True
        # Mark before prepare_takeoff_cursor so Watch-park cannot snap a
        # forward skip back onto departure_handoff.
        self._remember_manual_cursor(idx)
        if idx < len(steps):
            self.prepare_takeoff_cursor()
        self._clear_landing_progress_if_before_clear_land(
            int(self.state.get("index") or 0)
        )
        # Arrows move the cursor without TX — keep the READ BACK card in sync
        # with the step ATC would have just said (the one before the cursor).
        self.sync_readback_for_cursor()
        self.save_state()
        st = self.status()
        st["seeked"] = True
        return st

    def seek_relative(self, delta: int) -> dict[str, Any]:
        return self.seek(int(self.state.get("index") or 0) + int(delta))

    def seek_number(self, number: int) -> dict[str, Any]:
        """Jump to 1-based step number without transmitting."""
        return self.seek(int(number) - 1)

    def airport(self) -> dict[str, Any]:
        key = self.mission.get("airport") or self.config.get("default_airport") or "nellis"
        if key not in self.airports:
            raise KeyError(f"Airport '{key}' not in airports.json")
        return self.airports[key]

    def play_step(self, step: dict[str, Any]) -> dict[str, Any]:
        airport = self.airport()
        opus, weather = atc_phrase.resolve_opus_and_metar(self.config, airport["icao"])
        if not opus:
            # Opus configured but lookup failed — allow TX with manual/fallback callsign.
            override = atc_phrase.callsign_override(self.config)
            label = override or "CALLSIGN"
            print(
                f"WARNING: Opus lookup failed; using {label} "
                f"(set Manual callsign or fix Opus signup)",
                file=sys.stderr,
            )
            opus = atc_phrase.synthetic_flight_context(label)
        callsign = opus.radio_callsign
        filed = atc_phrase.filed_altitude_feet(opus.fp_altitude)
        if filed is not None:
            self.state["filed_altitude_ft"] = filed
        channel = step.get("channel") or step.get("phase") or "other"
        tmpl = str(step.get("template") or "")
        if tmpl in ("control_check_in", "control_handoff"):
            live = str(self.state.get("control_channel") or "").strip().lower()
            if live in ("control_east", "control_west"):
                channel = live
        runway = atc_phrase.pick_departure_runway(
            airport,
            weather,
            opus,
            self.config,
            step=step,
            mission=self.mission,
            state=self.state,
            template=step.get("template"),
        )
        held_short = self._hold_short_if_pad_blocked(step, runway)
        if held_short is not None:
            return held_short
        freq, mod, tx_name = atc_phrase.step_radio(
            airport, channel, step, state=self.state, config=self.config
        )
        mode = (step.get("mode") or "tts").lower()
        voice_name, _ = atc_phrase.voice_for_step(self.config, channel, step)

        detail = {
            "step_id": step.get("id"),
            "label": step.get("label"),
            "channel": channel,
            "freq": freq,
            "callsign": callsign,
            "runway": runway,
            "mode": mode,
            "voice": voice_name,
            "route": opus.fp_route_string,
            "altitude": opus.fp_altitude,
            "squawk": opus.mode3,
        }

        if mode == "file":
            file_path = step.get("file")
            if not file_path:
                raise RuntimeError(f"Step {step.get('id')} is mode=file but no file set")
            # Stamp before emit so Watch cannot TX the same step during Play.
            self.state["last_step_id"] = step.get("id")
            code = self.emit_radio(
                file_path=str(file_path),
                tx_name=tx_name,
                freq=freq,
                mod=mod,
                channel=channel,
            )
            detail["file"] = file_path
            # File audio has no TTS string — keep the label so a spoken
            # readback of the instruction can be recognized as an echo.
            detail["text"] = str(step.get("text") or step.get("label") or "")
        else:
            template = step.get("template") or "radio_check"
            spoken = atc_phrase.effective_clearance_template(
                template, airport=airport, opus=opus, state=self.state
            )
            if spoken == "clearance_amendment":
                needed, assigned, _rules = atc_phrase.clearance_msa_amendment(
                    airport, opus
                )
                if needed and assigned:
                    self.state["amended_altitude_ft"] = int(assigned)
                    self.state["filed_altitude_ft"] = int(assigned)
                template = spoken
                step = dict(step)
                step["template"] = spoken
            # Kneeboard Play on the Ops step: issue WORDS + start, then leave
            # for Delivery (ops_words does not hold the cursor).
            if str(template or "").strip().lower() == "ops_check_in":
                template = "ops_words"
                step = dict(step)
                step["template"] = "ops_words"
            custom_text = step.get("text")
            text, tx_name, _freq_ignored, _mod_ignored = atc_phrase.build_flow_step_phrase(
                airport,
                channel,
                template,
                callsign,
                weather,
                runway,
                custom_text=str(custom_text) if custom_text else None,
                opus=opus,
                step=step,
                mission=self.mission,
                state=self.state,
                config=self.config,
            )
            # Stamp before emit so Watch cannot TX the same step during Play.
            self.state["last_step_id"] = step.get("id")
            # Prefer per-step freq/mod (e.g. unique "other" freqs) over airport defaults
            code = self.emit_radio(
                text=text,
                tx_name=tx_name,
                freq=freq,
                mod=mod,
                channel=channel,
                voice_override=voice_name,
                step=step,
            )
            detail["text"] = text
            detail["tts_speed"] = atc_phrase.tts_speed_for_step(self.config, step=step)
            if str(step.get("template") or "") == "clear_land":
                seat = atc_phrase.commit_landing_clearance(self.state)
                if seat is not None:
                    detail["landing_cleared_seat"] = seat
                    detail["landing_cleared_seats"] = list(
                        atc_phrase.landing_cleared_seats(self.state)
                    )
            if str(step.get("template") or "") == "bj_range_exit":
                self.state["range_exit_approved"] = True
            if str(step.get("template") or "") in ("approach_procedure", "approach_iaf"):
                self.state.pop("approach_clearance_need_fix", None)
                self.state["vectors_active"] = False
                self.state["approach_procedure_done"] = True

        detail["exit_code"] = code
        self.state["last_step_id"] = step.get("id")
        if getattr(self, "defer_tx", False):
            # Host hub has not spoken yet — do not stamp LAST HEARD, open a
            # readback window, or hand off agencies until exit_code == 0.
            self._deferred_readback = (step, detail, airport, opus, weather, runway)
        else:
            self._record_readback_expectation(
                step, detail, airport, opus, weather, runway
            )
        self.save_state()
        return detail

    def _record_readback_expectation(
        self,
        step: dict[str, Any],
        detail: dict[str, Any],
        airport: dict[str, Any],
        opus: Any,
        weather: Any,
        runway: str,
    ) -> None:
        """
        After ATC transmits, remember what the pilot should read back.

        Clearance (and similar) open a short window where the acknowledge intent
        does not need an agency opener — the exchange is already live.
        """
        template = atc_phrase.readback_template_for_step(
            step, mission=self.mission, state=self.state
        )
        climb_ft = atc_phrase.climb_ft_for_readback(
            template,
            opus=opus,
            mission=self.mission,
            state=self.state,
            step=step,
        )
        items = atc_phrase.build_readback_checklist(
            template,
            airport,
            opus,
            weather,
            runway,
            climb_ft=climb_ft,
            state=self.state,
        )
        self.state["last_tx_text"] = str(detail.get("text") or "")
        self.state["last_tx_template"] = template
        self.state["last_tx_channel"] = str(detail.get("channel") or "")
        speed = detail.get("tts_speed")
        if speed is None:
            try:
                speed = atc_phrase.tts_speed_for_step(self.config, step=step)
            except Exception:
                speed = None
        atc_phrase.stamp_last_tx(
            self.state,
            text=str(detail.get("text") or ""),
            speed=speed,
            deferred=bool(getattr(self, "defer_tx", False)),
        )
        try:
            import agencies as agencies_mod

            agencies_mod.note_tx(
                self.state,
                str(detail.get("channel") or ""),
                template,
            )
        except Exception:
            pass
        detail["climb_ft"] = climb_ft
        detail["readback_items"] = items

        if template in atc_phrase.READBACK_CONFIRM_TEMPLATES:
            self.state["awaiting_readback"] = False
            self.state["readback_items"] = []
            self.state["awaiting_confirm_template"] = ""
            return

        if template in atc_phrase.AWAITING_READBACK_TEMPLATES and items:
            self.state["readback_items"] = items
            self.state["awaiting_readback"] = True
            # Clearance → expect the readback-correct step; others just prompt.
            confirm = "clearance_readback" if template == "clearance" else ""
            if template == "clearance_amendment":
                confirm = "clearance"
            self.state["awaiting_confirm_template"] = confirm
        elif not items:
            # Non-readback call — don't wipe a pending checklist until confirmed.
            pass

    def clear_readback(self) -> None:
        """Pilot has read it back: stop Fly asking and close the window."""
        self._clear_readback_state()
        self.save_state()

    def _clear_readback_state(self) -> None:
        self.state["awaiting_readback"] = False
        self.state["readback_items"] = []
        self.state["awaiting_confirm_template"] = ""

    def sync_readback_for_cursor(self) -> None:
        """
        Align the READ BACK card with the flow cursor (seek / arrows).

        Play advances past the step it just transmitted, so the step *before*
        the cursor is what ATC would have said. Rebuild that checklist — or
        clear the card when that step does not open a readback window — so
        browsing with the arrows never leaves a stale strip on screen.

        Go-around is not a flow step (cursor seeks land / Approach). Keep that
        card until the pilot reads back the instruction.
        """
        if atc_phrase.go_around_readback_open(self.state):
            return
        if str(self.state.get("last_tx_template") or "") == "clearance_amendment":
            return
        steps = self.steps
        idx = int(self.state.get("index") or 0)
        prev_i = idx - 1
        while prev_i > 0 and self._step_is_skippable(steps[prev_i]):
            prev_i -= 1
        prev = steps[prev_i] if steps and 0 <= prev_i < len(steps) else None
        if not prev:
            self._clear_readback_state()
            return

        template = atc_phrase.readback_template_for_step(
            prev, mission=self.mission, state=self.state
        )
        if template in atc_phrase.READBACK_CONFIRM_TEMPLATES:
            self._clear_readback_state()
            return
        if template not in atc_phrase.AWAITING_READBACK_TEMPLATES:
            self._clear_readback_state()
            return

        try:
            airport = self.airport()
        except Exception:  # noqa: BLE001
            self._clear_readback_state()
            return
        opus, weather = atc_phrase.resolve_opus_and_metar(self.config, airport["icao"])
        if not opus:
            opus = atc_phrase.synthetic_flight_context(
                atc_phrase.callsign_override(self.config) or "CALLSIGN"
            )
        runway = atc_phrase.pick_departure_runway(
            airport,
            weather,
            opus,
            self.config,
            step=prev,
            mission=self.mission,
            state=self.state,
            template=template,
        )
        climb_ft = atc_phrase.climb_ft_for_readback(
            template,
            opus=opus,
            mission=self.mission,
            state=self.state,
            step=prev,
        )
        items = atc_phrase.build_readback_checklist(
            template,
            airport,
            opus,
            weather,
            runway,
            climb_ft=climb_ft,
            state=self.state,
        )
        if not items:
            self._clear_readback_state()
            return
        self.state["readback_items"] = items
        self.state["awaiting_readback"] = True
        self.state["awaiting_confirm_template"] = (
            "clearance_readback" if template == "clearance" else ""
        )
        self.state["last_tx_template"] = template
        self.state["last_tx_channel"] = str(
            prev.get("channel") or prev.get("phase") or ""
        )

    def _skip_control_handoff_if_on_approach(
        self, step: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """
        NATCF already handed them to Approach and they are on that UHF.

        Re-playing the handoff still demanded Control's frequency, so the
        approach clearance never became the current step.
        """
        if str((step or {}).get("template") or "") != "control_handoff":
            return None
        airport = self.airport()
        radio = getattr(self, "remote_radios", None)
        if not isinstance(radio, srs_radio.RadioState) or not radio.freqs_mhz:
            radio = None
        on_approach = srs_radio.bank_has_agency(
            airport, "approach", self.config, state=radio
        )
        if not on_approach:
            return None
        # Still monitoring Control — let the handoff transmit there.
        control = str(self.state.get("control_channel") or step.get("channel") or "")
        control = control.strip().lower()
        if control in ("control_east", "control_west") and srs_radio.bank_has_agency(
            airport, control, self.config, state=radio
        ):
            return None
        if self.state.get("approach_checked_in"):
            self._seek_template("approach_procedure")
        else:
            self._seek_template("approach_check_in")
        self._advance_past_skippable()
        self.save_state()
        return {
            "action": "advanced",
            "label": "Already on Approach",
            "text": "",
            "channel": "approach",
            "detail": "tuned Approach — Control handoff already complete",
            "advanced_to_index": self.state.get("index"),
        }

    def _fatness_card_step(self) -> dict[str, Any] | None:
        """The Fatness check-in or checkout Fly is showing for the live tune."""
        try:
            import agencies as agencies_mod
        except Exception:
            return None
        radio = getattr(self, "remote_radios", None)
        try:
            tuned = srs_radio.channel_for_tuned_freq(
                self.airport(),
                self.config,
                state=radio if isinstance(radio, srs_radio.RadioState) else None,
            )
        except Exception:
            tuned = ""
        tuned = str(tuned or "").strip().lower()
        if tuned not in ("fatness_63", "fatness_64"):
            return None
        return agencies_mod.display_step_for_agency(
            list(self.steps or []),
            tuned,
            cursor_index=int(self.state.get("index") or 0),
            last_tx_template=str(self.state.get("last_tx_template") or ""),
        )

    def _freq_gate_or_raise(self, step: dict[str, Any] | None, *, bypass: bool = False) -> None:
        """Block external Advance/TX when the pilot is known to be off frequency."""
        if bypass:
            return
        srs_radio.apply_config(self.config)
        allowed, msg, _result = srs_radio.check_freq_gate(
            self.config,
            self.airport(),
            step,
            state=self.state,
            radio=self.remote_radios,
            keyed_only=srs_radio.voice_keyed_gate_active(),
        )
        if not allowed:
            raise RuntimeError(msg)

    @staticmethod
    def _hold_cursor_after_play(step: dict[str, Any] | None) -> bool:
        """Stay on this step after Play when the step asks to hold (Bandsaw, or hold=true)."""
        return voice_intent.step_holds_after_play(step)

    _PAD_GATE_TEMPLATES = frozenset(
        {
            "lineup",
            "line_up_and_wait",
            "rolling_accept",
            "clear_takeoff",
            "clear_takeoff_rolling",
            "clear_takeoff_intersection",
        }
    )

    def _hold_short_if_pad_blocked(
        self, step: dict[str, Any], runway: str
    ) -> dict[str, Any] | None:
        """If another flight owns the pad, TX hold short and keep this step."""
        tmpl = str(step.get("template") or "")
        spoken = atc_phrase.effective_takeoff_template(
            tmpl, self.mission, self.state
        )
        if tmpl not in self._PAD_GATE_TEMPLATES and spoken not in self._PAD_GATE_TEMPLATES:
            return None
        import runway_position as rp

        reason = rp.lineup_pad_block_reason(self, runway)
        if not reason:
            if tmpl in ("lineup", "line_up_and_wait") or spoken == "lineup":
                self.state.pop("departure_hold_short", None)
            return None
        return self.issue_departure_hold_short(runway, blocked_step=step)

    def issue_departure_hold_short(
        self,
        runway: str,
        *,
        blocked_step: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Tower hold short — do not line up while another flight owns the pad."""
        airport = self.airport()
        opus, weather = atc_phrase.resolve_opus_and_metar(self.config, airport["icao"])
        if not opus:
            override = atc_phrase.callsign_override(self.config)
            opus = atc_phrase.synthetic_flight_context(override or "CALLSIGN")
        callsign = opus.radio_callsign
        self.state.pop("pending_takeoff_offer", None)
        self.state["takeoff_offer_rolled"] = True
        self.state["departure_hold_short"] = True
        atc_phrase.set_takeoff_mode(
            "lineup", mission=self.mission, state=self.state, clear_offer=True
        )
        hold_step = {
            "id": "twr_departure_hold_short",
            "label": "Hold short",
            "channel": "tower",
            "phase": "departure",
            "template": "hold_short",
            "mode": "tts",
        }
        text, tx_name, freq, mod = atc_phrase.build_flow_step_phrase(
            airport,
            "tower",
            "hold_short",
            callsign,
            weather,
            runway,
            opus=opus,
            step=hold_step,
            mission=self.mission,
            state=self.state,
            config=self.config,
        )
        voice_name, _ = atc_phrase.voice_for_step(self.config, "tower", hold_step)
        self.state["last_step_id"] = hold_step["id"]
        code = self.emit_radio(
            text=text,
            tx_name=tx_name,
            freq=freq,
            mod=mod,
            channel="tower",
            voice_override=voice_name,
            step=hold_step,
        )
        detail = {
            "step_id": (blocked_step or {}).get("id") or hold_step["id"],
            "label": "Hold short",
            "channel": "tower",
            "freq": freq,
            "callsign": callsign,
            "runway": runway,
            "mode": "tts",
            "voice": voice_name,
            "text": text,
            "exit_code": code,
            "departure_hold_short": True,
        }
        if getattr(self, "defer_tx", False):
            self._deferred_readback = (
                hold_step,
                detail,
                airport,
                opus,
                weather,
                runway,
            )
        else:
            self._record_readback_expectation(
                hold_step, detail, airport, opus, weather, runway
            )
        self.save_state()
        return detail

    def maybe_release_departure_hold(self) -> dict[str, Any] | None:
        """When the pad is free, issue the LUAW this flight already asked for."""
        if not self.state.get("departure_hold_short"):
            return None
        import runway_position as rp

        if rp.lineup_pad_blocked(self):
            return None
        if self.state.get("awaiting_readback"):
            return None
        try:
            last_at = float(self.state.get("last_tx_at") or 0.0)
        except (TypeError, ValueError):
            last_at = 0.0
        if last_at and (time.time() - last_at) < 5.0:
            return None
        self.state.pop("departure_hold_short", None)
        self.save_state()
        for step in self.steps:
            if str(step.get("template") or "") == "lineup":
                return self.play_id(str(step.get("id")))
        return None

    def _hold_cursor_after_tx(self, step: dict[str, Any] | None) -> bool:
        """Hold after TX when more per-ship landing clearances remain."""
        if str(self.state.get("last_tx_template") or "") == "clearance_amendment":
            return True
        if self.state.get("departure_hold_short"):
            return True
        if self._hold_cursor_after_play(step):
            return True
        tmpl = str((step or {}).get("template") or "")
        if tmpl != "clear_land":
            return False
        # Low approach still advances to Exit. The runway-end gate only
        # speaks once they are on the pavement and slow, so a low pass
        # does not get "exit right", and a real rollout does.
        return atc_phrase.should_hold_for_landing_clearances(
            self.state, step=step, mission=self.mission
        )

    def _seek_template(self, template: str) -> bool:
        """Move cursor to the first enabled step with this template (no TX)."""
        want = str(template or "").strip()
        if not want:
            return False
        for i, step in enumerate(self.steps):
            if str(step.get("template") or "") == want:
                self.state["index"] = i
                return True
        return False

    def accept_option_full_stop(
        self,
        *,
        play: bool = True,
        bypass_freq_gate: bool = False,
        prefer_templates: tuple[str, ...] = ("exit_runway", "taxi_in"),
    ) -> dict[str, Any]:
        """
        After cleared-for-the-option, pilot lands full stop.

        Drops the on-the-go wait (no second landing clearance) and continues
        to Exit runway / Taxi in.
        """
        atc_phrase.commit_option_full_stop(
            state=self.state, mission=self.mission
        )
        sought = ""
        for tmpl in prefer_templates:
            if self._seek_template(tmpl):
                sought = tmpl
                break
        if not sought:
            # Past clear_land if present; otherwise leave cursor alone.
            for i, step in enumerate(self.steps):
                if str(step.get("template") or "") == "clear_land":
                    self.state["index"] = min(i + 1, len(self.steps))
                    self._advance_past_skippable()
                    break
        self.save_state()
        if not play or not sought:
            st = self.status()
            st["option_full_stop"] = True
            st["sought_template"] = sought or None
            return st
        step = self.current_step()
        if step is None:
            st = self.status()
            st["option_full_stop"] = True
            return st
        self._freq_gate_or_raise(step, bypass=bypass_freq_gate)
        result = self.play_step(step)
        self._schedule_advance_after_tx(step, kind="skip")
        self.save_state()
        result["option_full_stop"] = True
        result["sought_template"] = sought
        result["advanced_to_index"] = self.state.get("index")
        return result

    def execute_go_around(
        self,
        *,
        prefer: str | None = None,
        runway: str | None = None,
        bypass_freq_gate: bool = False,
    ) -> dict[str, Any]:
        """
        Transmit go-around / missed approach and rewind the timeline.

        VFR closed / Flex / Duck → stay on Tower; seek land (already
        checked in). Watch fires on base / short final, not on the go-around.
        Instrument → published missed, seek Approach check-in, arm
        rearm_tower_outside_nm so contact-tower / land cannot auto-fire while
        still near the field.

        SFO: prefer \"sfo_continue\" / \"high_key\" → report High Key again;
        prefer \"closed_traffic\" → leave SFO for closed traffic.

        Repeating “going around” while the instruction readback is open
        acknowledges (closed traffic / Flex / missed) — it does not re-issue.
        """
        if atc_phrase.go_around_readback_open(self.state):
            ga = dict(self.state.get("go_around_plan") or {})
            self._clear_readback_state()
            self.save_state()
            return {
                "label": "Go around readback",
                "text": "",
                "channel": "tower",
                "exit_code": 0,
                "acknowledged": True,
                "go_around_plan": ga,
            }
        airport = self.airport()
        opus, weather = atc_phrase.resolve_opus_and_metar(self.config, airport["icao"])
        if not opus:
            opus = atc_phrase.synthetic_flight_context(
                atc_phrase.callsign_override(self.config) or "CALLSIGN"
            )
        callsign = opus.radio_callsign
        rwy = atc_phrase.normalize_runway(runway) if runway else ""
        if not rwy:
            rwy = atc_phrase.pick_departure_runway(
                airport,
                weather,
                opus,
                self.config,
                mission=self.mission,
                state=self.state,
                template="go_around",
            )
        text = atc_phrase.build_go_around(
            airport,
            callsign,
            rwy,
            mission=self.mission,
            state=self.state,
            prefer=prefer,
        )
        ga = dict(self.state.get("go_around_plan") or {})
        channel = "tower"
        freq, mod, tx_name = atc_phrase.step_radio(airport, channel, None)
        step = {
            "id": "twr_go_around",
            "label": "Go around / missed",
            "channel": channel,
            "phase": "approach",
            "template": "go_around",
            "mode": "tts",
        }
        self._freq_gate_or_raise(step, bypass=bypass_freq_gate)
        voice_name, _ = atc_phrase.voice_for_step(self.config, channel, step)
        code = self.emit_radio(
            text=text,
            tx_name=tx_name,
            freq=freq,
            mod=mod,
            channel=channel,
            voice_override=voice_name,
            step=step,
        )
        kind = str(ga.get("kind") or "")
        seek = str(ga.get("seek_template") or "")
        # Re-arm only what the next cycle may auto-fire. Closed traffic is
        # still at the field — do not re-arm 12/6 NM straight-in / land.
        if kind == "instrument_missed":
            self.state["clear_position_fire_substrings"] = [
                "clear_land",
                "right_break",
                "cleared_approach",
                "approach_clearance",
                "app_procedure",
                "approach_iaf",
                "app_tower",
                "twr_clear",
                "twr_right",
                "exit_runway",
                "twr_exit",
            ]
        else:
            # VFR closed / Flex / Duck: already with Tower — new land on final.
            self.state["clear_position_fire_substrings"] = [
                "clear_land",
                "twr_clear",
                "exit_runway",
                "twr_exit",
            ]
        if kind == "instrument_missed":
            self.state.pop("approach_checked_in", None)
            if not self._seek_template("approach_check_in"):
                self._seek_template("approach_procedure")
        else:
            # Already with Tower — skip check-in / initial; wait for land
            # (or High Key again on SFO continue).
            if seek and hasattr(self, "_seek_template"):
                if not self._seek_template(seek):
                    if kind != "sfo_continue":
                        self._seek_template("clear_land")
            elif kind != "sfo_continue":
                self._seek_template("clear_land")
        # Replace the land readback with the go-around instruction card.
        self._record_readback_expectation(
            step,
            {"text": text, "channel": channel},
            airport,
            opus,
            weather,
            runway,
        )
        self.state["last_step_id"] = "twr_go_around"
        self.save_state()
        return {
            "label": step["label"],
            "text": text,
            "channel": channel,
            "freq": freq,
            "exit_code": code,
            "go_around_plan": ga,
            "advanced_to_index": self.state.get("index"),
        }

    def range_exit_ready(self) -> tuple[bool, str]:
        """
        True when Blackjack may hand to Nellis Control.

        Range exit is an early NATCF push — voice / Play always hand off.
        Watch still uses the leaving-blackjack trigger separately.
        """
        return True, ""

    def acknowledge_blackjack_continue(
        self, *, bypass_freq_gate: bool = False, seek_range_exit: bool = True
    ) -> dict[str, Any]:
        """Radar contact / remain this freq — not range exit yet."""
        airport = self.airport()
        opus, _wx = atc_phrase.resolve_opus_and_metar(self.config, airport["icao"])
        if not opus:
            opus = atc_phrase.synthetic_flight_context(
                atc_phrase.callsign_override(self.config) or "CALLSIGN"
            )
        callsign = opus.radio_callsign
        alpha_spoken = None
        try:
            fix = atc_phrase.resolve_alpha_bullseye(
                self.config,
                callsign=callsign,
                opus=opus,
                state=self.state,
            )
            if fix and fix.get("spoken"):
                alpha_spoken = str(fix["spoken"])
        except Exception:
            alpha_spoken = None
        text = atc_phrase.build_blackjack_continue(
            callsign, alpha_bullseye=alpha_spoken
        )
        channel = "blackjack"
        step = {
            "id": "bj_continue",
            "label": "Blackjack continue",
            "channel": channel,
            "phase": "flight",
            "template": "bj_continue",
            "mode": "tts",
        }
        self._freq_gate_or_raise(step, bypass=bypass_freq_gate)
        freq, mod, tx_name = atc_phrase.step_radio(airport, channel, None)
        voice_name, _ = atc_phrase.voice_for_step(self.config, channel, step)
        code = self.emit_radio(
            text=text,
            tx_name=tx_name,
            freq=freq,
            mod=mod,
            channel=channel,
            voice_override=voice_name,
            step=step,
        )
        # Stay on bj_range_exit until inside the Approach gate — unless this
        # continue is a tanker return, which parks back on Blackjack C2.
        if seek_range_exit and not self._seek_template("bj_range_exit"):
            pass
        self.state["last_step_id"] = "bj_continue"
        self.state["blackjack_checked_in"] = True
        self.state.pop("await_blackjack_checkin", None)
        self.state["last_tx_text"] = text
        self.state["last_tx_template"] = "bj_continue"
        self.state["last_tx_channel"] = channel
        atc_phrase.stamp_last_tx(
            self.state,
            text=text,
            deferred=bool(getattr(self, "defer_tx", False)),
        )
        self.save_state()
        return {
            "label": "Blackjack continue",
            "text": text,
            "channel": channel,
            "freq": freq,
            "exit_code": code,
            "blackjack_continue": True,
            "advanced_to_index": self.state.get("index"),
        }

    def release_range_exit(self, *, bypass_freq_gate: bool = False) -> dict[str, Any]:
        """Range complete: hand to Nellis Control immediately."""
        airport = self.airport()
        opus, weather = atc_phrase.resolve_opus_and_metar(self.config, airport["icao"])
        if not opus:
            opus = atc_phrase.synthetic_flight_context(
                atc_phrase.callsign_override(self.config) or "CALLSIGN"
            )
        callsign = opus.radio_callsign
        plan = atc_phrase.assign_approach_plan(
            airport,
            weather,
            mission=self.mission,
            state=self.state,
            opus=opus,
            force=False,
        )
        text = atc_phrase.build_blackjack_range_exit(
            airport, callsign, plan=plan, include_handoff=True
        )
        channel = "blackjack"
        cur = self.current_step() or {}
        step = {
            "id": str(cur.get("id") or "bj_range_exit"),
            "label": str(cur.get("label") or "Blackjack range exit"),
            "channel": channel,
            "phase": "flight",
            "template": "bj_range_exit",
            "mode": "tts",
        }
        self._freq_gate_or_raise(step, bypass=bypass_freq_gate)
        freq, mod, tx_name = atc_phrase.step_radio(airport, channel, None)
        voice_name, _ = atc_phrase.voice_for_step(self.config, channel, step)
        code = self.emit_radio(
            text=text,
            tx_name=tx_name,
            freq=freq,
            mod=mod,
            channel=channel,
            voice_override=voice_name,
            step=step,
        )
        if not self._seek_template("bj_range_exit"):
            pass
        self.state["range_exit_approved"] = True
        self.state["last_step_id"] = step["id"]
        self.state["last_tx_text"] = text
        self.state["last_tx_template"] = "bj_range_exit"
        self.state["last_tx_channel"] = channel
        atc_phrase.stamp_last_tx(
            self.state,
            text=text,
            deferred=bool(getattr(self, "defer_tx", False)),
        )
        self.save_state()
        return {
            "label": step["label"],
            "text": text,
            "channel": channel,
            "freq": freq,
            "exit_code": code,
            "range_exit_released": True,
            "advanced_to_index": self.state.get("index"),
        }

    def _range_exit_if_not_ready(
        self,
        step: dict[str, Any] | None,
        *,
        bypass_freq_gate: bool = False,
    ) -> dict[str, Any] | None:
        """Play/voice always hands to NATCF — Watch uses the leaving-range trigger."""
        del step, bypass_freq_gate
        return None

    def replay_last_tx(self, *, bypass_freq_gate: bool = False) -> dict[str, Any]:
        """
        Say again — retransmit the last ATC call.

        Do not re-run the step. play_id on bj_range_exit after a far-out
        release would become 'radar contact, remain this frequency'.
        """
        text = str(self.state.get("last_tx_text") or "").strip()
        if not text:
            last = str(self.state.get("last_step_id") or "").strip()
            if last:
                return self.play_id(last, bypass_freq_gate=bypass_freq_gate)
            raise RuntimeError("Nothing to repeat")
        airport = self.airport()
        channel = str(self.state.get("last_tx_channel") or "").strip().lower()
        if not channel:
            channel = str((self.current_step() or {}).get("channel") or "other")
            channel = channel.strip().lower() or "other"
        tmpl = str(self.state.get("last_tx_template") or "replay")
        step = {
            "id": str(self.state.get("last_step_id") or "replay"),
            "label": "Say again",
            "channel": channel,
            "phase": str((self.current_step() or {}).get("phase") or channel),
            "template": tmpl,
            "mode": "tts",
        }
        self._freq_gate_or_raise(step, bypass=bypass_freq_gate)
        freq, mod, tx_name = atc_phrase.step_radio(airport, channel, None)
        voice_name, _ = atc_phrase.voice_for_step(self.config, channel, step)
        code = self.emit_radio(
            text=text,
            tx_name=tx_name,
            freq=freq,
            mod=mod,
            channel=channel,
            voice_override=voice_name,
            step=step,
        )
        atc_phrase.stamp_last_tx(
            self.state,
            text=text,
            deferred=bool(getattr(self, "defer_tx", False)),
        )
        self.save_state()
        return {
            "label": "Say again",
            "text": text,
            "channel": channel,
            "freq": freq,
            "exit_code": code,
            "replayed": True,
        }

    def answer_rolling_offer(
        self, *, accept: bool, bypass_freq_gate: bool = False
    ) -> dict[str, Any]:
        """
        HOTAS / Next / Back answer to 'will you accept rolling?'.

        Accept → cleared takeoff. Decline → line up and wait.
        """
        import voice_engine  # local — avoid import cycle at module load

        step = self.current_step()
        self._freq_gate_or_raise(step, bypass=bypass_freq_gate)
        intent = "accept_rolling" if accept else "deny_rolling"
        atc_phrase.apply_pilot_request(
            intent, mission=self.mission, state=self.state
        )
        self.save_state()
        if self.state.get("awaiting_readback"):
            self._clear_readback_state()
        self.prepare_takeoff_cursor()
        self.save_state()
        played = voice_engine.play_rolling_offer_reply(self, intent)
        if not isinstance(played, dict) or played.get("action") == "none":
            detail = (
                played.get("detail") if isinstance(played, dict) else None
            ) or "no takeoff step"
            raise RuntimeError(str(detail))
        result = played.get("detail")
        if not isinstance(result, dict):
            result = dict(played)
        result["rolling_offer_reply"] = "accept" if accept else "deny"
        result["pending_takeoff_offer"] = atc_phrase.pending_takeoff_offer(
            self.state
        )
        return result

    def next(self, *, bypass_freq_gate: bool = False) -> dict[str, Any]:
        # After Tower asked 'will you accept rolling?', Next accepts — do not
        # treat the ANSWER card as a normal readback dismiss.
        if atc_phrase.rolling_offer_awaiting_reply(self.state):
            return self.answer_rolling_offer(
                accept=True, bypass_freq_gate=bypass_freq_gate
            )
        # READ BACK card is the active step — close it, do not TX the next call.
        if self.state.get("awaiting_readback") and self.state.get("readback_items"):
            if str(self.state.get("last_tx_template") or "") == "clearance_amendment":
                self.state["clearance_amendment_copied"] = True
                self._clear_readback_state()
                # Fall through — issue the amended clearance on this Play.
            else:
                self.clear_readback()
                return {
                    "acknowledged": True,
                    "label": "Readback noted",
                    "readback_cleared": True,
                }
        steps = self.steps
        if not steps:
            raise RuntimeError("No enabled steps")
        self.prepare_takeoff_cursor()
        idx = int(self.state.get("index") or 0)
        if idx < 0:
            idx = 0
        if idx >= len(steps):
            raise RuntimeError("End of flow — seek or reset")
        step = steps[idx]
        # Cleared for the option + Next → take the full stop (exit/taxi), not
        # a second "cleared for the option" transmission.
        if (
            atc_phrase.awaiting_option_on_the_go(self.state)
            and str(step.get("template") or "") == "clear_land"
        ):
            return self.accept_option_full_stop(bypass_freq_gate=bypass_freq_gate)
        # Still outside 40 NM — ARCOE release only; Approach waits.
        held = self._range_exit_if_not_ready(step, bypass_freq_gate=bypass_freq_gate)
        if held is not None:
            return held
        # Tuned to Fatness: Play the range card, leave the Blackjack cursor put.
        trip = self._fatness_card_step()
        if isinstance(trip, dict):
            self._freq_gate_or_raise(trip, bypass=bypass_freq_gate)
            result = self.play_step(trip)
            self.state["index"] = idx
            if str(trip.get("template") or "") == "fatness_check_out":
                if getattr(self, "defer_tx", False):
                    self._pending_bandsaw_advance = True
                else:
                    import voice_engine as voice_engine_mod

                    voice_engine_mod._advance_past_bandsaw(self)
            self.save_state()
            result["advanced_to_index"] = self.state["index"]
            result["active_takeoff_mode"] = atc_phrase.resolve_active_takeoff_mode(
                self.mission, self.state
            )
            result["pending_takeoff_offer"] = atc_phrase.pending_takeoff_offer(
                self.state
            )
            return result
        self._freq_gate_or_raise(step, bypass=bypass_freq_gate)
        result = self.play_step(step)
        # Capture play index: Host must not walk off this step until EA exits 0.
        self.state["index"] = idx
        self._schedule_advance_after_tx(step, kind="skip")
        self.save_state()
        result["advanced_to_index"] = self.state["index"]
        result["active_takeoff_mode"] = atc_phrase.resolve_active_takeoff_mode(
            self.mission, self.state
        )
        result["pending_takeoff_offer"] = atc_phrase.pending_takeoff_offer(self.state)
        return result

    def back(self, *, bypass_freq_gate: bool = False) -> dict[str, Any]:
        """
        Move to the previous playable step, transmit it, leave cursor after it.

        Does not call forward-only prepare_takeoff_cursor before TX (that was
        bouncing the cursor when retreating onto a skippable step). After TX,
        advances one step without skipping — Next will skip forward as usual.
        """
        if atc_phrase.rolling_offer_awaiting_reply(self.state):
            return self.answer_rolling_offer(
                accept=False, bypass_freq_gate=bypass_freq_gate
            )
        steps = self.steps
        if not steps:
            raise RuntimeError("No enabled steps")
        target = self._retreat_past_skippable(int(self.state.get("index") or 0) - 1)
        step = steps[target]
        # Gate before moving the cursor. Doing it after left Back parked on the
        # previous step (often still the EOR) when the radio was on Approach.
        self._freq_gate_or_raise(step, bypass=bypass_freq_gate)
        self.state["index"] = target
        self._clear_landing_progress_if_before_clear_land(target)
        self.save_state()
        # Offer rolling only when backing onto a takeoff step
        self._maybe_roll_takeoff_offer(step)
        result = self.play_step(step)
        self.state["index"] = target
        self._schedule_advance_after_tx(step, kind="one")
        self.save_state()
        result["advanced_to_index"] = self.state["index"]
        return result

    def reset(self) -> dict[str, Any]:
        """Seek to the start of the flow and clear sticky sortie cache."""
        atc_phrase.invalidate_flight_lookups()
        atc_phrase.clear_flight_session_cache(
            mission=self.mission,
            state=self.state,
            config=self.config,
            reset_runway=False,
            invalidate_lookups=False,
        )
        # Fresh METAR/winds so runway returns to wind default.
        try:
            airport = self.airport()
            opus, weather = atc_phrase.resolve_opus_and_metar(
                self.config, airport["icao"]
            )
            atc_phrase.reset_runway_to_winds(
                airport,
                weather,
                mission=self.mission,
                state=self.state,
                opus=opus,
                config=self.config,
            )
        except Exception:
            atc_phrase.set_requested_runway(
                None, mission=self.mission, state=self.state
            )
        self.state["index"] = 0
        self.state["last_step_id"] = None
        self.state.pop("manual_cursor", None)
        try:
            import agencies as agencies_mod

            agencies_mod.reset_contact(self.state)
        except Exception:
            self.state["contact_phase"] = "field"
            self.state["last_agency"] = "ops"
        self._clear_readback_state()
        try:
            import tanker as tanker_mod

            tanker_mod.clear_aar_state(self.state)
        except Exception:
            pass
        if "active_takeoff_mode" in self.mission:
            self.mission["active_takeoff_mode"] = atc_phrase.DEFAULT_TAKEOFF_MODE
        self.save_state()
        return self.status()

    def clear_flight_cache(self) -> dict[str, Any]:
        """
        Plan/Fly helper: drop unrestricted climb, approach, runway, and lookup
        caches, then seek to the start of the timeline.
        """
        atc_phrase.invalidate_flight_lookups()
        airport = self.airport()
        try:
            opus, weather = atc_phrase.resolve_opus_and_metar(
                self.config, airport["icao"]
            )
        except Exception:
            opus, weather = None, atc_phrase.Weather(None, None, None, "")
        detail = atc_phrase.clear_flight_session_cache(
            mission=self.mission,
            state=self.state,
            config=self.config,
            airport=airport,
            weather=weather,
            opus=opus,
            reset_runway=True,
            invalidate_lookups=False,
        )
        self.state["index"] = 0
        self.state["last_step_id"] = None
        self.state.pop("manual_cursor", None)
        try:
            import agencies as agencies_mod

            agencies_mod.reset_contact(self.state)
        except Exception:
            self.state["contact_phase"] = "field"
            self.state["last_agency"] = "ops"
        self._clear_readback_state()
        try:
            import tanker as tanker_mod

            tanker_mod.clear_aar_state(self.state)
        except Exception:
            pass
        if "active_takeoff_mode" in self.mission:
            self.mission["active_takeoff_mode"] = atc_phrase.DEFAULT_TAKEOFF_MODE
        self.save_state()
        status = self.status()
        status["cache_cleared"] = True
        status["runway"] = detail.get("runway") or status.get("runway")
        return status

    def flip(self) -> dict[str, Any]:
        """Legacy no-op — timeline is a single list now."""
        st = self.status()
        st["note"] = "Single timeline — flip is unused"
        return st

    def play_id(
        self,
        step_id: str,
        *,
        bypass_freq_gate: bool = False,
        force_advance: bool = False,
    ) -> dict[str, Any]:
        steps = enabled_steps(self.mission)
        for i, step in enumerate(steps):
            if step.get("id") == step_id:
                self.state["index"] = i
                self.prepare_takeoff_cursor()
                self.save_state()
                # Cursor may have skipped past this id (rolling → skip lineup)
                cur = self.current_step()
                play = cur if cur is not None else step
                held = self._range_exit_if_not_ready(
                    play, bypass_freq_gate=bypass_freq_gate
                )
                if held is not None:
                    return held
                skipped = self._skip_control_handoff_if_on_approach(play)
                if skipped is not None:
                    return skipped
                self._freq_gate_or_raise(play, bypass=bypass_freq_gate)
                result = self.play_step(play)
                self._schedule_advance_after_tx(
                    play, force_advance=force_advance, kind="skip"
                )
                self.save_state()
                return result
        raise KeyError(f"Unknown step id: {step_id}")

    def play_template(
        self, template: str, *, bypass_freq_gate: bool = False
    ) -> dict[str, Any]:
        """Play the nearest enabled step with this phrase template."""
        steps = enabled_steps(self.mission)
        start = int(self.state.get("index") or 0)
        pool = list(steps[start:]) + list(steps)
        for step in pool:
            if str(step.get("template") or "") == str(template):
                return self.play_id(
                    str(step.get("id")), bypass_freq_gate=bypass_freq_gate
                )
        raise KeyError(f"No enabled step for template: {template}")


def _html_ok(title: str, body: str) -> bytes:
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>{title}</title>
<style>body{{font-family:sans-serif;background:#111;color:#eee;padding:2rem}} a{{color:#8cf}}</style>
</head><body><h1>{title}</h1><p>{body}</p>
<p><a href="/status">status</a> · <a href="/next">next</a> · <a href="/back">back</a></p>
<script>setTimeout(function(){{window.close&&window.close()}},800)</script>
</body></html>"""
    return page.encode("utf-8")


def make_handler(engine: FlowEngine) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            print("[http]", fmt % args)

        def _send(self, code: int, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = parse_qs(parsed.query)
            try:
                if path.startswith("/crewchief"):
                    # The crew chief is local to this PC and has nothing to do
                    # with the flow, so it is answered before the flow reloads.
                    chief = getattr(engine, "crew_chief", None)
                    if chief is None or not getattr(chief, "enabled", False):
                        self._send(
                            200,
                            _html_ok("Crew chief", "Off — turn it on in Setup → Controls."),
                        )
                        return
                    if path == "/crewchief/status":
                        data = json.dumps(chief.status(), indent=2).encode("utf-8")
                        self._send(200, data, "application/json")
                        return
                    if path == "/crewchief/reset":
                        chief.reset("reset from a button")
                        self._send(200, _html_ok("Crew chief", "Back to the comms check"))
                        return
                    if path == "/crewchief/skip":
                        skipped = chief.skip()
                        self._send(
                            200,
                            _html_ok("Crew chief", f"Skipped: {skipped}" if skipped else "Nothing to skip"),
                        )
                        return
                    if path == "/crewchief/ground":
                        # A ground crew request from a button: ?cmd=chocks_on …
                        cmd = (qs.get("cmd") or [""])[0].strip().lower()
                        known = list(chief.ground_commands())
                        if cmd not in known:
                            self._send(
                                400,
                                _html_ok(
                                    "Crew chief",
                                    "Use /crewchief/ground?cmd= with one of: " + ", ".join(known),
                                ),
                            )
                            return
                        outcome = chief.ground_command(cmd)
                        self._send(200, _html_ok("Crew chief", str(outcome.get("detail") or "")))
                        return
                    self._send(
                        404,
                        _html_ok(
                            "Crew chief",
                            "Endpoints: /crewchief/status /crewchief/reset /crewchief/skip "
                            "/crewchief/ground?cmd=chocks_on",
                        ),
                    )
                    return
                engine.reload()
                if path == "/status":
                    data = json.dumps(engine.status(), indent=2).encode("utf-8")
                    self._send(200, data, "application/json")
                    return
                if path == "/next":
                    r = engine.next()
                    self._send(200, _html_ok("Next", r.get("label") or r.get("text") or "OK"))
                    return
                if path == "/back":
                    r = engine.back()
                    self._send(200, _html_ok("Back", r.get("label") or "OK"))
                    return
                if path == "/reset":
                    r = engine.reset()
                    self._send(200, _html_ok("Reset", "Index 0"))
                    return
                if path == "/flip":
                    r = engine.flip()
                    self._send(200, _html_ok("Flip", r.get("note") or "Single timeline"))
                    return
                if path == "/play":
                    sid = (qs.get("id") or [None])[0]
                    if not sid:
                        self._send(400, _html_ok("Error", "Missing id"))
                        return
                    r = engine.play_id(sid)
                    self._send(200, _html_ok("Play", r.get("label") or sid))
                    return
                if path == "/seek_next":
                    r = engine.seek_relative(1)
                    label = r.get("label") or ("(end)" if r.get("at_end") else "OK")
                    self._send(
                        200,
                        _html_ok("Step forward", f"Now step {r.get('step_number')}/{r.get('total')}: {label}"),
                    )
                    return
                if path == "/seek_prev":
                    r = engine.seek_relative(-1)
                    label = r.get("label") or ("(end)" if r.get("at_end") else "OK")
                    self._send(
                        200,
                        _html_ok("Step back", f"Now step {r.get('step_number')}/{r.get('total')}: {label}"),
                    )
                    return
                if path == "/seek":
                    if qs.get("n"):
                        r = engine.seek_number(int(qs["n"][0]))
                    elif qs.get("index"):
                        r = engine.seek(int(qs["index"][0]))
                    elif qs.get("delta"):
                        r = engine.seek_relative(int(qs["delta"][0]))
                    else:
                        self._send(400, _html_ok("Error", "Use ?n=7 (1-based) or ?index=6 or ?delta=1"))
                        return
                    label = r.get("label") or ("(end)" if r.get("at_end") else "OK")
                    self._send(
                        200,
                        _html_ok("Seek", f"Now step {r.get('step_number')}/{r.get('total')}: {label}"),
                    )
                    return
                self._send(
                    200,
                    _html_ok(
                        "PitBoss ATC",
                        "Endpoints: /next /back /reset /flip /play?id=... /seek?n=7 /seek_next /seek_prev /status "
                        "/crewchief/status /crewchief/reset /crewchief/skip "
                        "/crewchief/ground?cmd=chocks_on",
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                self._send(500, _html_ok("Error", str(exc)))

    return Handler


def start_http_server(engine: FlowEngine, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(engine))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"Flow HTTP listening on http://127.0.0.1:{port}")
    try:
        import app_diag

        app_diag.info(app_diag.CAT_HTTP, "Flow HTTP listening", port=port)
    except Exception:
        pass
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="Flight flow control")
    parser.add_argument(
        "action",
        choices=["next", "back", "reset", "flip", "status", "play", "serve"],
    )
    parser.add_argument("--id", default=None, help="Step id for play")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    engine = FlowEngine(dry_run=args.dry_run)
    if args.action == "serve":
        port = args.port or int(engine.config.get("flow_http_port") or 8765)
        start_http_server(engine, port)
        print("Serving forever — Ctrl+C to stop")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            return 0
        return 0

    try:
        if args.action == "next":
            print(json.dumps(engine.next(), indent=2))
        elif args.action == "back":
            print(json.dumps(engine.back(), indent=2))
        elif args.action == "reset":
            print(json.dumps(engine.reset(), indent=2))
        elif args.action == "flip":
            print(json.dumps(engine.flip(), indent=2))
        elif args.action == "status":
            print(json.dumps(engine.status(), indent=2))
        elif args.action == "play":
            if not args.id:
                print("--id required for play", file=sys.stderr)
                return 2
            print(json.dumps(engine.play_id(args.id), indent=2))
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
