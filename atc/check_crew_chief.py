"""
Regression check: the F-16C crew chief.

Runs without DCS, a microphone or a sound card. A fake player records what the
chief would have said, and the cockpit is driven by feeding export packets to
CockpitLink.ingest() — the same path a real DCS session takes after the UDP
socket.

Covers
  * the script: it loads, every clip it names is bundled, and every cockpit
    argument it reads is one the DCS export actually sends;
  * phrases: what the pilot says, including the ways Whisper mishears the
    jargon, lands on the right check;
  * a whole launch, start to cleared-off, asserting the order of the chief's
    lines and that each callout waits for the real movement;
  * requests made before the jet is ready do not advance the launch;
  * battery off: nothing is heard or said on the intercom, and the line he
    shouts from outside the jet plays only as an outside voice;
  * ground crew requests (chocks, ground power, rearm, repair): the words that
    ask for one and the words that must not, the answer from DCS deciding
    whether the chief acknowledges, battery off and after cleared-off;
  * the link to the DCS hook over real loopback UDP against a fake hook;
  * the hook itself, when a DCS install is on this PC: it is run in the Lua
    interpreter DCS ships, with DCS replaced by fakes (dcs/check_ground_crew_hook.lua);
  * the radio menu block a multiplayer client needs, in the same Lua
    (dcs/check_ground_crew_panel.lua);
  * the DCS export installer on a throwaway profile: fresh install, upgrade of
    the older single-script hook in place, the autoexec.cfg permission block
    added, merged and removed, the radio menu block added and removed on a
    throwaway DCS tree, uninstall.

Nothing here reads or writes the real Saved Games profile or the real app log.

Run: py -3 check_crew_chief.py
"""

from __future__ import annotations

import json
import os
import random
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any

import cockpit_link
import crew_chief
import ground_crew_link
import install_dcs_radio_export as installer

HERE = Path(__file__).resolve().parent
COCKPIT_LUA = HERE / "dcs" / "ATC-CockpitExport.lua"
HOOK_LUA = HERE / "dcs" / installer.HOOK_LUA_NAME
PANEL_LUA = HERE / "dcs" / installer.PANEL_LUA_NAME
PANEL_HARNESS = HERE / "dcs" / "check_ground_crew_panel.lua"
HOOK_HARNESS = HERE / "dcs" / "check_ground_crew_hook.lua"

# What would have gone to the app log. Caught here so a test run leaves the
# pilot's real log alone, and so the checks can read it.
DIAG: list[tuple[str, str, dict[str, Any]]] = []
crew_chief._diag = lambda level, message, **fields: DIAG.append((level, message, fields))
cockpit_link._diag = lambda level, message, **fields: None


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakePlayer:
    """Stands in for audio_out.AudioPlayer: remembers the clips, plays nothing."""

    def __init__(self, root: Path = crew_chief.SOUNDS_DIR) -> None:
        self.root = root
        self.clips: list[str] = []  # in the headset
        self.outside: list[str] = []  # shouted from outside the jet
        self.gain = 1.0
        self.last_error = ""
        self.busy = False
        self.stopped = 0

    def play(self, path: Any, *, outside: bool = False, **_kwargs: Any) -> bool:
        rel = Path(path).relative_to(self.root).with_suffix("").as_posix()
        (self.outside if outside else self.clips).append(rel)
        return True

    def pause(self, _seconds: float) -> None:
        pass

    def stop(self) -> None:
        self.stopped += 1

    def take(self) -> list[str]:
        out, self.clips = self.clips, []
        return out


class FakeGround:
    """
    Stands in for ground_crew_link.GroundCrewLink: remembers what was asked.

    DCS says yes unless `answers` holds another Reply for the verb. With
    `hold` set the answer is kept back until release(), as a slow DCS would.
    """

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.muted: list[bool] = []
        self.answers: dict[str, ground_crew_link.Reply] = {}
        self.hold = False
        self._held: list[tuple[Any, ground_crew_link.Reply]] = []

    def send(
        self,
        verb: str,
        on_reply: Any = None,
        *,
        mute: bool = False,
        callsign: str | None = None,
        freq_mhz: float | None = None,
    ) -> None:
        self.sent.append(verb)
        self.muted.append(bool(mute))
        self.callsigns = getattr(self, "callsigns", [])
        self.callsigns.append(callsign)
        reply = self.answers.get(verb) or ground_crew_link.Reply(verb=verb, ok=True, state="server")
        if self.hold:
            self._held.append((on_reply, reply))
        elif on_reply is not None:
            on_reply(reply)

    def release(self) -> None:
        held, self._held = self._held, []
        for on_reply, reply in held:
            if on_reply is not None:
                on_reply(reply)


class Jet:
    """A pilot, a cockpit and a chief, on a clock the test controls."""

    def __init__(
        self,
        *,
        address: str = "sir",
        sounds_dir: Path = crew_chief.SOUNDS_DIR,
        ground_crew: bool = True,
        mute_dcs_voice: bool = True,
    ) -> None:
        self.clock = Clock()
        self.link = cockpit_link.CockpitLink(clock=self.clock)
        self.player = FakePlayer(sounds_dir)
        self.ground = FakeGround()
        self.chief = crew_chief.CrewChief(
            self.link,
            self.player,
            ground=self.ground,
            sounds_dir=sounds_dir,
            clock=self.clock,
            rng=random.Random(7),
        )
        self.chief.apply_config(
            {
                "crew_chief_enabled": True,
                "crew_chief_address": address,
                "crew_chief_ground_crew": ground_crew,
                "crew_chief_mute_dcs_voice": mute_dcs_voice,
            }
        )
        self.script = self.chief.script
        self.model_t = 0.0
        self.seq = 0
        self.cockpit: dict[int, float] = {}
        # Cold and dark on the ramp.
        self.set(
            main_pwr=-1, intercom=0.8, rpm=0, nozzle=0.85, epu=0, epu_test=0, epu_run=0,
            oxygen=0, eng_cont=0, speedbrake=-1, bit_run=0, trim_disc=1, pitch_trim=0,
            roll_trim=0, yaw_trim=0, stick_pitch=0, stick_roll=0, rudder=0, mpo=0, dbu=0,
            air_refuel=0, brake_chan=1, brake_left=0, brake_right=0,
        )

    def _send(self, values: dict[int, float], *, full: bool) -> None:
        self.seq += 1
        self.link.ingest(
            {
                "t": round(self.model_t, 2),
                "unit": cockpit_link.UNIT,
                "seq": self.seq,
                "full": 1 if full else 0,
                "a": {str(k): v for k, v in values.items()},
            }
        )

    def set(self, **named: float) -> None:
        """Move switches and controls, as one export packet."""
        values = {self.script.args[name]: float(value) for name, value in named.items()}
        self.cockpit.update(values)
        self._send(values, full=False)
        self.chief.tick()

    def wait(self, seconds: float) -> None:
        """Let time pass: 10 Hz ticks and a keyframe every second, like DCS."""
        steps = int(round(seconds / 0.1))
        for i in range(steps):
            self.clock.t += 0.1
            self.model_t += 0.1
            if i % 10 == 9:
                self._send(dict(self.cockpit), full=True)
            self.chief.tick()

    def say(self, text: str) -> dict[str, Any]:
        return self.chief.hear(text)

    def spoken(self) -> list[str]:
        return self.player.take()

    def at(self) -> str:
        status = self.chief.status()
        return f"{status.get('step_id')}/{status.get('beat_id')}"


def _pool_clips(script: crew_chief.Script, name: str) -> set[str]:
    out: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        else:
            out.update(str(c) for c in node or [])

    walk(script.pools[name])
    return out


class Checker:
    def __init__(self) -> None:
        self.bad = 0

    def ok(self, condition: bool, label: str, detail: Any = "") -> bool:
        if condition:
            print(f"{label} — ok")
        else:
            self.bad += 1
            print(f"  FAIL {label}: {detail}")
        return condition

    def said(self, jet: Jet, expected: list[Any], label: str) -> bool:
        """
        The chief's lines since the last check, in order.

        An expected entry is a clip name or '@pool' (any clip of that pool).
        """
        got = jet.spoken()
        fine = len(got) == len(expected)
        if fine:
            for clip, want in zip(got, expected):
                if isinstance(want, str) and want.startswith("@"):
                    fine = clip in _pool_clips(jet.script, want[1:])
                else:
                    fine = clip == want
                if not fine:
                    break
        return self.ok(fine, label, f"expected {expected}, chief said {got}")


# ---------------------------------------------------------------------------
# Script
# ---------------------------------------------------------------------------


def check_script(c: Checker) -> None:
    script = crew_chief.load_script()
    refs = script.clip_refs()
    optional = script.optional_clip_refs()
    missing = sorted(r for r in refs - optional if crew_chief.find_clip(r) is None)
    c.ok(not missing, f"all {len(refs - optional)} clips the script needs are bundled", missing)
    c.ok(
        optional == {"Outside/BatteryOnSir", "Outside/BatteryOnMaam"},
        "the shout from outside the jet is the only optional recording",
        sorted(optional),
    )

    captions = crew_chief.load_captions()
    uncaptioned = sorted(r for r in refs if r not in captions)
    c.ok(not uncaptioned, "every clip has a caption for the Fly tab", uncaptioned)

    lua = COCKPIT_LUA.read_text(encoding="utf-8")
    c.ok(
        "LoGetAltitudeAboveGroundLevel" in lua and '"agl"' in lua,
        "the cockpit export sends height above the ground",
        lua[lua.find("agl") : lua.find("agl") + 40] if "agl" in lua else "missing",
    )
    block = lua.split("CC.ARGS", 1)[1].split("}", 1)[0]
    exported = {int(n) for n in re.findall(r"^\s*(\d+)\s*,", block, flags=re.M)}
    unsent = sorted(script.used_args() - exported)
    c.ok(
        bool(exported) and not unsent,
        f"all {len(script.used_args())} cockpit arguments the script reads are exported",
        f"not in {COCKPIT_LUA.name}: {unsent}",
    )
    labelled = set(cockpit_link.ARG_LABELS)
    c.ok(
        labelled == exported,
        f"all {len(exported)} exported arguments have a name for the Fly readout",
        f"no name: {sorted(exported - labelled)}  not exported: {sorted(labelled - exported)}",
    )

    ids = [s.id for s in script.steps]
    c.ok(
        ids
        == [
            "comms", "start", "bit", "trim", "big_movements", "dbu", "refuel_door",
            "brakes", "epu", "sec", "cleared_off",
        ],
        "launch order: EPU and SEC come last, after the INS alignment",
        ids,
    )


# ---------------------------------------------------------------------------
# Phrases
# ---------------------------------------------------------------------------

# (where the launch stands, what Whisper heard, the beat it must select)
PHRASE_CASES: list[tuple[str, str, str | None]] = [
    ("comms", "Hey Chief, how do you hear me?", "comms_check"),
    ("comms", "Alright chief how you hear me", "comms_check"),
    ("comms", "Chief, how do you read?", "comms_check"),
    ("comms", "Chief.", "attention"),
    ("comms", "Hey, chef.", "attention"),
    ("comms", "How are you doing today, Chief?", "small_talk"),
    ("start", "Clear forward and aft, chocks in place, fire guard, ready for start two.", "ready_for_start"),
    ("start", "Ready for start 2", "ready_for_start"),
    ("start", "clear for start too", "ready_for_start"),
    ("start", "Ready for start to.", "ready_for_start"),
    ("epu", "EPU off. You are clear to remove the EPU pin.", "epu_pin"),
    ("epu", "E.P.U. off, you're cleared to pull the E.P.U. pin", "epu_pin"),
    ("epu", "ee pee you off you are cleared to remove the ee pee you pin", "epu_pin"),
    ("epu", "EPU checks good. Cleared to check for flow.", "check_flow"),
    ("epu", "you're cleared to check flow", "check_flow"),
    ("sec", "Ready for SEC check.", "ready_for_sec"),
    ("sec", "ready for seck check", "ready_for_sec"),
    ("sec", "Ready for sex check.", "ready_for_sec"),
    ("sec", "Clear for set check", "ready_for_sec"),
    ("sec", "Seck check good. Back to pry.", "nozzle_open"),
    ("sec", "SEC check good, back to PRI", "nozzle_open"),
    ("sec", "alright, back to primary", "nozzle_open"),
    ("bit", "Cleared for BIT.", "clear_for_bit"),
    ("bit", "cleared for B.I.T. check", "clear_for_bit"),
    ("bit", "ready for bid check", "clear_for_bit"),
    ("bit", "Alright chief, BIT passed, ready for trim check.", "ready_for_trim"),
    ("trim", "bit passed ready for trim check", "ready_for_trim"),
    ("trim", "OK, disconnected. Check no movement.", "trim_disconnected"),
    ("trim", "Connected.", "trim_connected"),
    ("trim", "ok connected", "trim_connected"),
    ("trim", "Clear for big movements.", "clear_big_movements"),
    ("big_movements", "cleared for big movement", "clear_big_movements"),
    ("big_movements", "D.B.U. still clear", "dbu_still_clear"),
    ("dbu", "dee bee you still clear", "dbu_still_clear"),
    ("dbu", "DBU, still clear?", "dbu_still_clear"),
    ("dbu", "Ready for refuel door check.", "ready_for_door"),
    ("refuel_door", "ready to check the A.A.R. door", "ready_for_door"),
    ("refuel_door", "Ready to check the aerial refueling door", "ready_for_door"),
    ("brakes", "Ready on the left brake when you're ready.", "ready_left_brake"),
    ("brakes", "ok breaks on the left when you're ready", "ready_left_brake"),
    ("brakes", "Alright, right brake when you're ready.", "ready_right_brake"),
    ("brakes", "write break when ready", "ready_right_brake"),
    ("brakes", "Channel one.", "channel"),
    ("brakes", "channel too", "channel"),
    ("cleared_off", "Alright chief, everything looks good up here, you're cleared off.", "cleared_off"),
    ("cleared_off", "you are cleared off", "cleared_off"),
    # Said at any time.
    ("sec", "Disregard, chief.", "disregard"),
    ("sec", "never mind", "disregard"),
    ("trim", "Say again?", "say_again"),
    ("trim", "skip that", "skip"),
    ("sec", "Am I clear for run-up?", "run_up"),
    ("comms", "Got you loud and clear as well.", "loud_and_clear"),
    ("comms", "I got you five by five", "loud_and_clear"),
    # Must not be taken for something else.
    ("trim", "Nellis tower, Viper one one, ready for departure", None),
    ("comms", "thank you", None),
    # Requests for the DCS ground crew, wherever the launch stands.
    ("start", "Chief, place the wheel chocks.", "chocks_in"),
    ("trim", "place the chalks", "chocks_in"),
    ("sec", "can you put the chocks in", "chocks_in"),
    ("sec", "Chocks in.", "chocks_in"),
    ("brakes", "Chief, pull the chocks.", "chocks_out"),
    ("cleared_off", "remove the wheel shocks", "chocks_out"),
    ("epu", "go ahead and remove the chocks", "chocks_out"),
    ("comms", "Chief, chocks out.", "chocks_out"),
    ("comms", "Chief, ground power on.", "ground_power_on"),
    ("trim", "can you connect the ground power", "ground_power_on"),
    ("comms", "external power off", "ground_power_off"),
    # …even where one word of it belongs to a check ("disconnect", "unplug").
    ("trim", "Disconnect ground power.", "ground_power_off"),
    ("cleared_off", "unplug the ground power", "ground_power_off"),
    ("comms", "Chief, I need to rearm and refuel.", "rearm"),
    ("dbu", "open the refueling menu", "rearm"),
    ("comms", "re-arm", "rearm"),
    ("comms", "Chief, request repair.", "repair"),
    ("sec", "I need repairs", "repair"),
    # Talk about chocks that is not a request.
    ("start", "Chocks are in place.", None),
    ("comms", "that checks out", None),
    ("sec", "SEC checks out, back to PRI", "nozzle_open"),
    ("refuel_door", "Ready for refuel check.", "ready_for_door"),
    # Two different requests in one breath: neither is acted on.
    ("comms", "pull the chocks, no wait, place the chocks", None),
]

# Pairs that differ by one sound: hearing one must never select the other.
CONFUSABLE: list[tuple[str, str, str]] = [
    ("trim", "disconnected", "trim_disconnected"),
    ("trim", "connected", "trim_connected"),
    ("brakes", "left brake when you're ready", "ready_left_brake"),
    ("brakes", "right brake when you're ready", "ready_right_brake"),
]


def _at_step(jet: Jet, step_id: str) -> None:
    index = [s.id for s in jet.script.steps].index(step_id)
    jet.chief._goto(index, 0)


def check_phrases(c: Checker) -> None:
    jet = Jet()
    wrong: list[str] = []
    for step_id, text, expected in PHRASE_CASES + CONFUSABLE:
        _at_step(jet, step_id)
        match = jet.chief._match(jet.script.tokens(text))
        got = match[3].id if match else None
        if got != expected:
            wrong.append(f"at {step_id}: {text!r} -> {got} (wanted {expected})")
    c.ok(not wrong, f"{len(PHRASE_CASES) + len(CONFUSABLE)} intercom phrases land on the right call", wrong)

    c.ok(
        not crew_chief.phrase_hit(jet.script.tokens("channel 2"), jet.script.tokens("channel 1")),
        "a number is never fuzzy-matched (channel 1 is not channel 2)",
    )


# ---------------------------------------------------------------------------
# A whole launch
# ---------------------------------------------------------------------------


def check_full_launch(c: Checker) -> None:
    jet = Jet()
    chief = jet.chief

    # -- before the battery --------------------------------------------------
    jet.wait(1.0)
    r = jet.say("Chief, how do you hear me?")
    c.ok(r["result"] == "no_power" and "MAIN PWR" in r["detail"], "battery off: the intercom is dead", r)
    c.said(jet, [], "…and the chief says nothing in the headset")
    status = chief.status()
    c.ok(
        status["state"] == crew_chief.STATE_NO_POWER and status["waiting"] == ["MAIN PWR switch to BATT or MAIN PWR"],
        "Fly tab says to turn the battery on",
        (status["state"], status["waiting"]),
    )
    jet.set(main_pwr=0)
    jet.wait(1.0)
    c.said(jet, [], "battery on: he does not answer a call he never heard")
    jet.say("Chief, how do you hear me?")
    c.said(jet, ["1LoudAndClearSir"], "asked again on battery power: loud and clear")
    c.ok(jet.at() == "start/ready_for_start", "launch moved on to engine start", jet.at())
    jet.set(main_pwr=1)

    # -- start ---------------------------------------------------------------
    jet.say("Clear forward and aft, ready for start two.")
    c.said(jet, ["2ClearForStart2"], "cleared for start two")
    jet.set(rpm=0.2)
    jet.wait(3.0)
    c.said(jet, [], "engine still spooling: no good-start call yet")
    jet.set(rpm=0.36)
    jet.wait(2.0)
    c.said(jet, [], "idle reached: he waits for it to settle")
    jet.wait(2.5)
    c.said(jet, ["3GoodStart"], "good start called once the engine holds idle")
    c.ok(jet.at() == "bit/clear_for_bit", "after the start the BIT is next, not the EPU check", jet.at())

    # -- BIT -----------------------------------------------------------------
    jet.say("Cleared for BIT.")
    c.said(jet, ["12ClearedForBit"], "clear BIT")
    jet.set(bit_run=1)
    jet.wait(1.0)
    r = jet.say("BIT passed, ready for trim check.")
    c.ok(r["result"] == "standby" and "BIT" in r["detail"], "trim check: held while the BIT is still running", r)
    jet.spoken()
    jet.set(bit_run=0)
    c.said(jet, ["13ReadyTrim"], "BIT finished: ready for trim")

    # -- trim ----------------------------------------------------------------
    jet.set(trim_disc=0)
    jet.say("OK, disconnected. Check no movement.")
    c.said(jet, ["14TrimNoMovement"], "trim disconnected: no movement")
    jet.set(pitch_trim=0.4)
    jet.wait(0.5)
    c.said(jet, [], "no callouts until the trim is reconnected")
    jet.set(pitch_trim=0)
    jet.set(trim_disc=1)
    jet.wait(0.5)
    c.ok(jet.at() == "trim/trim_movements", "reconnected: watching the trim", jet.at())
    jet.set(pitch_trim=0.2)
    c.said(jet, ["Mvmts/NoseUp"], "nose-up trim called as it moves")
    jet.set(pitch_trim=0.3)
    c.said(jet, [], "…and only once while it keeps moving")
    jet.set(pitch_trim=-0.2)
    jet.set(pitch_trim=0)
    jet.set(roll_trim=0.2)
    jet.set(roll_trim=-0.2)
    jet.set(roll_trim=0)
    jet.set(yaw_trim=-0.4)
    c.said(jet, ["Mvmts/NoseDown", "Mvmts/RollLeft", "Mvmts/RollRight", "Mvmts/YawLeft"], "trim callouts follow the pilot's order")
    calls = {x["label"]: x["done"] for x in chief.status()["calls"]}
    c.ok(calls.get("Yaw left") is True and calls.get("Yaw right") is False, "Fly tab ticks off the movements seen", calls)
    jet.set(yaw_trim=0.4)
    c.said(jet, ["Mvmts/YawRight"], "last trim movement")
    jet.set(yaw_trim=0)
    c.ok(jet.at() == "big_movements/clear_big_movements", "all six seen: on to flight controls", jet.at())

    # -- big movements -------------------------------------------------------
    jet.say("Clear for big movements.")
    c.said(jet, ["16FlightControlsStillClear"], "flight controls still clear")
    for name, value in (
        ("stick_pitch", 1), ("stick_pitch", -1), ("stick_pitch", 0), ("mpo", 1), ("mpo", 0),
        ("stick_roll", -1), ("stick_roll", 1), ("stick_roll", 0), ("rudder", -0.23),
        ("rudder", 0.23), ("rudder", 0),
    ):
        jet.set(**{name: value})
    c.said(
        jet,
        ["Mvmts/NoseUp", "Mvmts/NoseDown", "Mvmts/Kick", "Mvmts/RollLeft", "Mvmts/RollRight", "Mvmts/YawLeft", "Mvmts/YawRight"],
        "stick, MPO and rudder called as each reaches the stop",
    )

    # -- DBU -----------------------------------------------------------------
    r = jet.say("DBU, still clear?")
    c.ok(r["result"] == "standby" and "DIGITAL BACKUP" in r["detail"], "DBU: held until the switch is in BACKUP", r)
    jet.spoken()
    jet.set(dbu=1)
    c.said(jet, ["16FlightControlsStillClear"], "DBU selected: still clear")
    jet.set(stick_pitch=1)
    jet.set(stick_pitch=0)
    c.said(jet, ["Mvmts/NoseUp"], "DBU movements called")
    # The pilot moves on without finishing every movement: his call.
    jet.set(dbu=0)
    jet.say("Ready for refuel door check.")
    c.said(jet, ["AARDoor"], "pilot moves on mid-check: refuel door")

    # -- refuel door ---------------------------------------------------------
    jet.set(air_refuel=1)
    jet.wait(2.0)
    c.said(jet, ["DoorOpen"], "door open")
    jet.set(air_refuel=0)
    jet.wait(2.0)
    c.said(jet, ["DoorClosed"], "door closed")

    # -- brakes --------------------------------------------------------------
    jet.wait(8.0)
    jet.say("Left brake when you're ready.")
    c.said(jet, ["@standby", "18aReadyLeftBrake"], "ready on left brake")
    jet.set(brake_left=0.9)
    c.said(jet, ["Mvmts/Movement"], "left brake pressed: movement")
    jet.set(brake_left=0)
    c.said(jet, ["Mvmts/NoMvmt"], "left brake released: no movement")
    jet.say("Channel two.")
    jet.set(brake_chan=0)
    jet.set(brake_left=0.9)
    jet.set(brake_left=0)
    c.said(jet, ["Mvmts/Movement", "Mvmts/NoMvmt"], "same again in channel 2")
    c.ok(jet.at() == "brakes/ready_right_brake", "left brake done in both channels", jet.at())
    jet.wait(8.0)
    jet.say("Right brake when you're ready.")
    c.said(jet, ["@standby", "19ReadyRightBrake"], "ready on right brake")
    jet.set(brake_right=0.9)
    jet.set(brake_right=0)
    jet.set(brake_chan=1)
    jet.set(brake_right=0.9)
    jet.set(brake_right=0)
    c.said(
        jet,
        ["Mvmts/Movement", "Mvmts/NoMvmt", "Mvmts/Movement", "Mvmts/NoMvmt"],
        "right brake in channel 2 then channel 1",
    )
    c.ok(jet.at() == "epu/epu_pin", "brakes done: the EPU check is next", jet.at())
    prompt = chief.status()["prompt"]
    c.ok(
        "INS alignment" in prompt and "EPU pin" in prompt,
        "Fly tab says the EPU check waits for the INS alignment",
        prompt,
    )

    # -- EPU -----------------------------------------------------------------
    jet.set(epu=-1)
    r = jet.say("EPU off, you are clear to remove the EPU pin.")
    c.ok(r["result"] == "standby" and "OXYGEN" in r["detail"], "EPU pin: held until oxygen is at 100%", r)
    c.said(jet, ["@standby"], "…standby")
    c.ok(chief.status()["waiting"] == ["OXYGEN diluter lever to 100%"], "Fly tab names what he is waiting for", chief.status()["waiting"])
    jet.set(oxygen=1)
    c.said(jet, ["@run_up_epu"], "oxygen 100%: clear for run-up, without a second standby")
    jet.set(epu=0, rpm=0.6, epu_test=1, epu_run=1)
    jet.wait(1.5)
    c.ok(jet.at() == "epu/check_flow", "EPU test seen in the cockpit", jet.at())
    r = jet.say("EPU checks good, cleared to check for flow.")
    c.ok(r["result"] == "standby" and "IDLE" in r["detail"], "flow check: held until the throttle is back at idle", r)
    jet.spoken()
    jet.set(rpm=0.36, epu_test=0, epu_run=0)
    c.said(jet, ["6NoFlow"], "back at idle: no flow")
    jet.set(oxygen=0)

    # -- SEC -----------------------------------------------------------------
    jet.wait(10.0)  # long enough that a new standby would be spoken
    jet.say("Ready for SEC check.")
    c.said(jet, ["@sec_ready"], "ready for SEC")
    jet.set(eng_cont=1)
    jet.wait(1.0)
    c.said(jet, [], "SEC selected but the nozzle has not closed: nothing yet")
    jet.set(nozzle=0.02)
    jet.wait(2.0)
    c.said(jet, ["8NozzleClosed"], "nozzle closed called when the nozzle really closes")
    jet.set(eng_cont=0)
    jet.wait(0.5)
    jet.set(nozzle=0.8)
    jet.wait(1.5)
    c.said(jet, ["9NozzleOpen", "SpeedBrakesClear"], "back to PRI: nozzle open, speed brakes clear")
    jet.set(speedbrake=1)
    jet.wait(1.0)
    c.said(jet, ["10SpeedBreaksOpen"], "speed brakes open")
    jet.set(speedbrake=-1)
    jet.wait(1.0)
    c.said(jet, ["11SpeedBreaksClosed"], "…and closed")
    c.ok(jet.at() == "cleared_off/cleared_off", "SEC done: only the cleared-off call is left", jet.at())

    # -- cleared off ---------------------------------------------------------
    jet.say("Everything looks good up here, you're cleared off.")
    c.said(jet, ["@cleared_off"], "cleared off: farewell")
    c.ok(chief.status()["state"] == crew_chief.STATE_DONE, "launch complete", chief.status()["state"])
    r = jet.say("Ready for SEC check")
    c.ok(r["result"] == "unplugged", "after cleared-off the chief no longer answers", r)
    c.said(jet, [], "…silently")
    jet.say("Chief, how do you hear me?")
    c.said(jet, ["1LoudAndClearSir"], "a new comms check plugs him back in")

    # -- shut down -----------------------------------------------------------
    jet.set(rpm=0, main_pwr=-1)
    jet.wait(0.5)
    c.ok(jet.at() == "comms/comms_check", "jet shut down: ready for the next launch", jet.at())


# ---------------------------------------------------------------------------
# Behaviour around the edges
# ---------------------------------------------------------------------------


def check_edges(c: Checker) -> None:
    # Not in the jet: the intercom is dead.
    jet = Jet()
    jet.clock.t += 60.0  # feed goes stale
    r = jet.say("Chief, how do you hear me?")
    c.ok(r["result"] == "no_jet", "no cockpit feed: the chief stays silent", r)
    c.said(jet, [], "…nothing played")
    c.ok(jet.chief.status()["state"] == crew_chief.STATE_NO_FEED, "Fly tab reports the missing feed", jet.chief.status()["state"])

    # Battery off: whatever is asked, nothing comes back on the intercom.
    jet = Jet()
    results = [jet.say(text)["result"] for text in ("Chief.", "How are you doing, chief?", "Ready for SEC check", "Say again")]
    c.ok(
        set(results) == {"no_power"} and not jet.spoken() and not jet.player.outside,
        "battery off: no answer to anything, and no clip for the shout means silence",
        (results, jet.player.clips, jet.player.outside),
    )
    c.ok(jet.at() == "comms/comms_check" and jet.chief.skip() == "", "…and the launch does not move, by voice or by Skip", jet.at())

    # With the line recorded, he shouts it up from the ramp instead.
    with tempfile.TemporaryDirectory() as tmp:
        sounds = Path(tmp)
        (sounds / "Outside").mkdir()
        with wave.open(str(sounds / "Outside" / "BatteryOnSir.wav"), "wb") as clip:
            clip.setnchannels(1)
            clip.setsampwidth(2)
            clip.setframerate(44100)
            clip.writeframes(b"\0\0" * 4410)
        jet = Jet(sounds_dir=sounds)
        r = jet.say("Chief, how do you hear me?")
        c.ok(
            r["result"] == "no_power" and jet.player.outside == ["Outside/BatteryOnSir"] and not jet.player.clips,
            "battery off with the line recorded: he shouts it from outside the jet, not on the intercom",
            (r, jet.player.outside, jet.player.clips),
        )
        c.ok("Battery on, sir!" in jet.chief.status()["said"], "Fly tab shows what he shouted", jet.chief.status()["said"])
        jet.say("Chief?")
        c.ok(len(jet.player.outside) == 1, "asked again straight away: he does not shout twice", jet.player.outside)
        jet.wait(7.0)
        jet.say("Chief?")
        c.ok(len(jet.player.outside) == 2, "…but does if the pilot keeps trying", jet.player.outside)
        jet.set(main_pwr=1)
        jet.wait(7.0)
        r = jet.say("Chief, how do you hear me?")
        c.ok(
            r["result"] == "answered" and len(jet.player.outside) == 2,
            "battery on: the comms check is answered and the shouting stops",
            (r, jet.player.outside),
        )

    # Battery switched off part-way through: the headset goes quiet.
    jet = Jet()
    jet.set(main_pwr=1, rpm=0.36)
    jet.say("DBU still clear")
    jet.spoken()
    stopped = jet.player.stopped
    jet.set(main_pwr=-1)
    c.ok(jet.player.stopped == stopped + 1, "battery off mid-launch cuts him off", jet.player.stopped)
    jet.set(dbu=1)
    jet.wait(0.5)
    c.said(jet, [], "no power: the answer he was holding is not given")
    jet.set(main_pwr=1)
    jet.wait(0.5)
    c.said(jet, [], "power back: he waits to be asked again")
    jet.say("DBU still clear")
    c.said(jet, ["16FlightControlsStillClear"], "…and answers when he is")
    jet.set(dbu=0)
    jet.say("Ready for SEC check")
    jet.spoken()
    jet.set(main_pwr=-1)
    jet.set(eng_cont=1, nozzle=0.02)
    jet.wait(3.0)
    c.said(jet, [], "no power: cockpit movements are not called either")
    jet.set(main_pwr=1)
    jet.wait(2.0)
    c.said(jet, ["8NozzleClosed"], "power back: he calls what he sees")

    # Disabled.
    jet = Jet()
    jet.set(main_pwr=1)
    jet.chief.apply_config({"crew_chief_enabled": False})
    r = jet.say("Chief, how do you hear me?")
    c.ok(r["result"] == "off" and not jet.spoken(), "switched off: nothing heard, nothing said", r)

    # Airborne: the chief stays quiet, even on an air start that never finished the launch.
    jet = Jet()
    jet.set(main_pwr=1)
    jet.link.ingest(
        {
            "t": round(jet.model_t, 2),
            "unit": cockpit_link.UNIT,
            "seq": jet.seq + 1,
            "full": 0,
            "agl": 2400.0,
            "a": {},
        }
    )
    jet.seq += 1
    r = jet.say("Nellis ground, Viper one one, taxi")
    c.ok(
        r["result"] == "airborne" and not jet.spoken(),
        "airborne: the chief stays quiet and does not ask to say again",
        (r, jet.player.clips),
    )
    jet.link.ingest(
        {
            "t": round(jet.model_t, 2),
            "unit": cockpit_link.UNIT,
            "seq": jet.seq + 1,
            "full": 0,
            "agl": 2.0,
            "a": {},
        }
    )
    jet.seq += 1
    r = jet.say("Nellis ground, Viper one one, taxi")
    c.ok(r["result"] == "say_again" and jet.spoken(), "back on the ground: an unknown call is answered again", (r, jet.player.clips))

    # Not understood -> say again, and no progress.
    jet = Jet()
    jet.set(main_pwr=1)
    before = jet.at()
    r = jet.say("Nellis ground, Viper one one, taxi")
    c.ok(r["result"] == "say_again" and jet.at() == before, "unknown call: say again, launch does not move", (r, jet.at()))
    c.said(jet, ["@say_again"], "…with a say-again line")
    logged = [str(fields) for _level, _message, fields in DIAG]
    c.ok(
        any("not understood" in line for line in logged) and not any("Viper" in line for line in logged),
        "the app log gets what came of a call, never the pilot's words",
        [line for line in logged if "Viper" in line],
    )

    # Ma'am, and shouted takes once the engine is running.
    jet = Jet(address="maam")
    jet.set(main_pwr=1)
    jet.say("Chief, how do you hear me?")
    c.said(jet, ["1LoudAndClearMaam"], "ma'am address picks the ma'am take")
    jet.say("Chief.")
    got = jet.spoken()
    c.ok(len(got) == 1 and got[0].startswith("YesMaam/"), "engine off: quiet 'yes ma'am'", got)
    jet.set(rpm=0.36)
    jet.say("Chief.")
    got = jet.spoken()
    c.ok(len(got) == 1 and got[0].startswith("YesMaamStart2/"), "engine running: shouted 'yes ma'am'", got)

    # Hot start: the start step is skipped.
    jet = Jet()
    jet.set(main_pwr=1, rpm=0.36)
    jet.say("Chief, how do you hear me?")
    jet.spoken()
    c.ok(jet.at() == "bit/clear_for_bit", "engine already running: start check skipped", jet.at())

    # Out of condition: repeated asking never advances, and standby is not spammed.
    jet = Jet()
    jet.set(main_pwr=1, rpm=0.36)
    jet.say("Chief, how do you hear me?")
    jet.spoken()
    for _ in range(3):
        jet.say("Ready for refuel door check")
        jet.spoken()
        jet.say("DBU still clear")
    c.ok(jet.at() == "dbu/dbu_still_clear", "DBU asked without the switch: launch waits there", jet.at())
    jet.spoken()
    jet.wait(1.0)
    jet.say("DBU still clear")
    c.said(jet, [], "asking again straight away does not repeat standby")
    jet.say("Disregard, chief.")
    c.said(jet, ["@acknowledged"], "disregard is acknowledged")
    jet.set(dbu=1)
    jet.wait(0.5)
    c.said(jet, [], "…and the held request is dropped")

    # Skip, by voice and from the Fly tab.
    jet = Jet()
    jet.set(main_pwr=1, rpm=0.36)
    jet.say("Ready for SEC check")
    jet.spoken()
    c.ok(jet.at() == "sec/nozzle_closed", "waiting on the nozzle", jet.at())
    jet.say("Skip that.")
    c.said(jet, ["4Copy"], "skip by voice is acknowledged")
    c.ok(jet.at() == "sec/nozzle_open", "…and moves past the wait", jet.at())
    jet.chief.skip()
    c.ok(jet.at() == "sec/speedbrake_open", "Skip button does the same", jet.at())

    # Say again repeats the chief's last line.
    jet = Jet()
    jet.set(main_pwr=1)
    jet.say("Ready for start two")
    jet.spoken()
    jet.say("Say again?")
    c.said(jet, ["2ClearForStart2"], "say again repeats his last call")

    # A movement already held when the check opens is not called.
    jet = Jet()
    jet.set(main_pwr=1, rpm=0.36, stick_pitch=1)
    jet.say("Clear for big movements")
    jet.spoken()
    jet.wait(0.5)
    c.said(jet, [], "stick already aft when the check opens: not called")
    jet.set(stick_pitch=0)
    jet.set(stick_pitch=1)
    c.said(jet, ["Mvmts/NoseUp"], "…called on the next real movement")

    # Intercom knob drives the volume.
    jet = Jet()
    jet.set(main_pwr=1, intercom=0.5)
    c.ok(abs(jet.player.gain - 0.5) < 1e-6, "INTERCOM knob sets the chief's volume", jet.player.gain)
    jet.set(intercom=0)
    c.ok(jet.chief.status()["muted"] is True, "knob all the way down is reported on the Fly tab", jet.chief.status()["muted"])

    # A new mission starts the launch over.
    jet = Jet()
    jet.set(main_pwr=1, rpm=0.36)
    jet.say("Ready for SEC check")
    jet.wait(5.0)
    jet.model_t = 0.0  # mission restarted
    jet.set(main_pwr=1, rpm=0.36)
    c.ok(jet.at() == "comms/comms_check", "new mission: back to the comms check", jet.at())

    # Reset.
    jet.say("Ready for SEC check")
    jet.chief.reset()
    c.ok(jet.at() == "comms/comms_check" and jet.player.stopped >= 1, "Reset returns to the comms check and cuts the audio", jet.at())


# ---------------------------------------------------------------------------
# Sound
# ---------------------------------------------------------------------------


def check_sound(c: Checker) -> None:
    try:
        import numpy as np

        import audio_out
    except Exception as exc:  # noqa: BLE001
        print(f"skipped: sound output not available here ({exc})")
        return
    rate = audio_out.SAMPLE_RATE
    t = np.arange(rate) / rate

    def heard(hz: float) -> tuple[float, Any]:
        pcm = (np.sin(2 * np.pi * hz * t) * 12000).astype(np.int16)
        out = audio_out.outside_voice(pcm)
        return float(np.sqrt(np.mean(out[:rate].astype(np.float64) ** 2))), out

    headset = 12000 / 2**0.5
    low, out = heard(500)
    high, _ = heard(5000)
    c.ok(high < low * 0.2, "a voice from outside the jet loses its highs", (low, high))
    c.ok(low < headset * 0.8, "…and is quieter than the headset", (low, headset))
    c.ok(out.dtype == np.int16 and out.size > rate, "…with a short slap-back after it", (out.dtype, out.size))


# ---------------------------------------------------------------------------
# Cockpit feed
# ---------------------------------------------------------------------------


def check_feed(c: Checker) -> None:
    clock = Clock()
    link = cockpit_link.CockpitLink(clock=clock)
    seen: list[dict[int, float]] = []
    link.subscribe(seen.append)
    link.ingest(b'{"t":1.0,"unit":"F-16C_50","seq":1,"full":1,"agl":3.2,"a":{"510":1,"95":0.36}}')
    link.ingest('{"t":1.1,"unit":"F-16C_50","seq":2,"full":0,"agl":3.2,"a":{"95":0.40}}')
    link.ingest(b"not json")
    c.ok(
        link.in_jet and link.arg(95) == 0.40 and link.arg(510) == 1 and seen[-1] == {95: 0.40},
        "feed packets update the snapshot and report only what changed",
        (link.snapshot(), seen),
    )
    c.ok(link.agl_m == 3.2 and not link.airborne, "on the ground the feed is not airborne", (link.agl_m, link.airborne))
    link.ingest('{"t":1.2,"unit":"F-16C_50","seq":3,"full":0,"agl":80.0,"a":{}}')
    c.ok(link.airborne and link.agl_m == 80.0, "height above the ground marks the jet airborne", (link.agl_m, link.airborne))
    clock.t += cockpit_link.STALE_S + 1
    c.ok(not link.in_jet and not link.fresh, "feed goes stale when DCS stops sending", link.status())
    session = link.session
    link.ingest('{"t":5.0,"unit":"FA-18C_hornet","seq":3,"full":0,"a":{}}')
    c.ok(
        link.session == session + 1 and link.fresh and not link.in_jet and link.arg(95) is None,
        "another airframe: new session, F-16 values dropped",
        link.status(),
    )

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "feed.jsonl"
        rec = cockpit_link.CockpitLink(clock=clock)
        rec.start_recording(path)
        rec.ingest('{"t":1.0,"unit":"F-16C_50","seq":1,"full":1,"a":{"510":1}}')
        rec.ingest('{"t":1.1,"unit":"F-16C_50","seq":2,"full":0,"a":{"510":0}}')
        rec.stop_recording()
        packets = [p for _at, p in cockpit_link.read_recording(path)]
        play = cockpit_link.CockpitLink(clock=clock)
        cockpit_link.replay(path, play, speed=0)
        c.ok(len(packets) == 2 and play.arg(510) == 0, "a recorded flight replays into the link", (packets, play.snapshot()))

    import voice_engine
    import voice_intent

    sent: list[tuple[str, str, float | None]] = []

    class _Link:
        def request(self, verb: str, *, mute: bool = True, callsign: str = "", freq_mhz: float | None = None):
            sent.append((verb, callsign, freq_mhz))
            return ground_crew_link.Reply(verb=verb, ok=True, reason="ok", detail=callsign)

    real_link = ground_crew_link.GroundCrewLink
    ground_crew_link.GroundCrewLink = _Link  # type: ignore[misc, assignment]
    try:
        match = voice_intent.Match(
            intent="tanker_check_in",
            kind="request",
            template="",
            confidence=1.0,
            slots={},
            transcript="Texaco 1, request rejoin",
            normalized="texaco 1 request rejoin",
        )
        voice_engine.send_local_tanker_radio(
            match,
            {
                "ok": True,
                "action": "transmit",
                "flow_state": {"tanker_callsign": "Texaco 1", "tanker_freq_mhz": 251.0},
            },
            {"crew_chief_mute_dcs_voice": True},
        )
        blocked = voice_engine.send_local_tanker_radio(
            match,
            {"ok": False, "action": "blocked"},
            {},
        )
        depart = voice_intent.Match(
            intent="tanker_depart",
            kind="request",
            template="",
            confidence=1.0,
            slots={},
            transcript="thanks for the fuel",
            normalized="thanks for the fuel",
        )
        voice_engine.send_local_tanker_radio(
            depart,
            {
                "ok": True,
                "action": "transmit",
                "flow_state": {"tanker_callsign": "Texaco 1", "tanker_freq_mhz": 251.0},
            },
            {"crew_chief_mute_dcs_voice": True},
        )
        done = voice_intent.Match(
            intent="tanker_disconnect",
            kind="request",
            template="",
            confidence=1.0,
            slots={},
            transcript="cancel my refuel",
            normalized="cancel my refuel",
        )
        voice_engine.send_local_tanker_radio(
            done,
            {
                "ok": True,
                "action": "transmit",
                "flow_state": {"tanker_callsign": "Texaco 1", "tanker_freq_mhz": 251.0},
            },
            {"crew_chief_mute_dcs_voice": True},
        )
    finally:
        ground_crew_link.GroundCrewLink = real_link  # type: ignore[misc]
    c.ok(
        len(sent) == 3
        and sent[0][0] == "tanker_rejoin"
        and "1" in str(sent[0][1])
        and sent[0][2] == 251.0
        and sent[1][0] == "tanker_abort"
        and sent[2][0] == "tanker_abort"
        and blocked is None,
        "a client radio call sends the DCS tanker command from this PC",
        (sent, blocked),
    )

    sent.clear()
    ground_crew_link.GroundCrewLink = _Link  # type: ignore[misc, assignment]
    try:
        class _Engine:
            state = {"tanker_callsign": "Texaco 1", "tanker_freq_mhz": 251.0}
            config = {"crew_chief_mute_dcs_voice": True}

            def airport(self):
                return {}

            def save_state(self):
                return None

        voice_engine.execute_tanker_action(
            _Engine(),
            "tanker_astern",
            match=match,
            callsign="VIPER 1",
            local_dcs=False,
        )
    finally:
        ground_crew_link.GroundCrewLink = real_link  # type: ignore[misc]
    c.ok(
        sent == [],
        "the Host answering another pilot does not send a DCS tanker command",
        sent,
    )


# ---------------------------------------------------------------------------
# DCS export installer
# ---------------------------------------------------------------------------

OLD_HOOK = (
    "-- other tool\n"
    "dofile(lfs.writedir()..[[Scripts\\SomeOtherExport.lua]])\n"
    "\n"
    f"{installer.MARKER_BEGIN}\n"
    "pcall(function() local lfs=require('lfs'); "
    "dofile(lfs.writedir()..[[Scripts\\ATC-RadioExport.lua]]) end)\n"
    f"{installer.MARKER_END}\n"
    "\n"
    "-- a tool added after ours\n"
    "dofile(lfs.writedir()..[[Scripts\\LaterExport.lua]])\n"
)


def check_installer(c: Checker) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        # Fresh profile.
        fresh = Path(tmp) / "DCS.fresh"
        fresh.mkdir()
        result = installer.install_profile(fresh)
        scripts = fresh / "Scripts"
        export = (scripts / "Export.lua").read_text(encoding="utf-8")
        status = installer.status_profile(fresh)
        c.ok(
            result["ok"]
            and all((scripts / name).is_file() for name in installer.LUA_NAMES)
            and all(name in export for name in installer.LUA_NAMES)
            and installer.hook_path(fresh).is_file()
            and status["ready"] and status["cockpit_ready"] and status["radio_ready"]
            and status["ground_ready"] and not status["bridge_allowed"],
            "fresh profile: both scripts copied and hooked, ground crew hook copied, autoexec left alone",
            (result, status),
        )
        again = installer.install_profile(fresh)
        c.ok(
            again["ok"] and again["already"]
            and (scripts / "Export.lua").read_text(encoding="utf-8") == export,
            "installing twice changes nothing",
            again,
        )

        # Profile with the older hook (radio script only), between other tools.
        old = Path(tmp) / "DCS.old"
        (old / "Scripts").mkdir(parents=True)
        (old / "Scripts" / "Export.lua").write_text(OLD_HOOK, encoding="utf-8")
        (old / "Scripts" / installer.LUA_NAME).write_text("-- old radio script\n", encoding="utf-8")
        before = installer.status_profile(old)
        c.ok(
            before["export_hooked"] and before["outdated"] and not before["cockpit_ready"] and not before["ready"],
            "older install is reported as out of date",
            before,
        )
        result = installer.install_profile(old)
        text = (old / "Scripts" / "Export.lua").read_text(encoding="utf-8")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        order = [
            next(i for i, ln in enumerate(lines) if needle in ln)
            for needle in ("SomeOtherExport", installer.MARKER_BEGIN, installer.COCKPIT_LUA_NAME, installer.MARKER_END, "LaterExport")
        ]
        c.ok(
            result["ok"] and result["export_upgraded"]
            and order == sorted(order)
            and text.count(installer.MARKER_BEGIN) == 1
            and text.count(installer.LUA_NAME) == 1
            and installer.status_profile(old)["ready"],
            "older hook upgraded where it sits, other tools' order untouched",
            (result, text),
        )

        # Uninstall leaves the other tools alone.
        result = installer.uninstall_profile(old)
        text = (old / "Scripts" / "Export.lua").read_text(encoding="utf-8")
        c.ok(
            result["ok"]
            and not any((old / "Scripts" / name).exists() for name in installer.LUA_NAMES)
            and "ATC-" not in text and installer.MARKER_BEGIN not in text
            and "SomeOtherExport" in text and "LaterExport" in text
            and not installer.hook_path(old).exists(),
            "uninstall removes both scripts, the ground crew hook and only our hook",
            (result, text),
        )

        # autoexec.cfg: CRLF kept, an existing allow-list left in place, remove restores.
        cfg_profile = Path(tmp) / "DCS.cfg"
        (cfg_profile / "Config").mkdir(parents=True)
        original = (
            b"DLSS_Preset = 'M'\r\n"
            b'net.allow_dostring_in = {"mission"}\r\n'
        )
        cfg = cfg_profile / "Config" / "autoexec.cfg"
        cfg.write_bytes(original)
        allowed = installer.allow_bridge_profile(cfg_profile)
        raw = cfg.read_bytes()
        backup = cfg.with_name(cfg.name + installer.BACKUP_SUFFIX)
        c.ok(
            allowed["ok"] and allowed["bridge_allowed"]
            and b"mission" in raw
            and installer.BRIDGE_BEGIN.encode() in raw
            and b"\n" not in raw.replace(b"\r\n", b"")
            and backup.is_file() and backup.read_bytes() == original
            and installer.status_profile(cfg_profile)["bridge_states"] == ["server", "mission", "gui"]
            and installer.status_profile(cfg_profile)["bridge_callers"] == ["userhooks", "gui"]
            and installer.status_profile(cfg_profile)["bridge_allowed"],
            "permission block appended, CRLF kept, existing allow-list untouched, file backed up",
            (allowed, raw),
        )
        again = installer.allow_bridge_profile(cfg_profile)
        c.ok(
            again["ok"] and again["bridge_already"] and cfg.read_bytes() == raw,
            "allowing the bridge twice changes nothing",
            again,
        )
        removed = installer.remove_bridge_profile(cfg_profile)
        c.ok(
            removed["ok"] and removed["bridge_removed"]
            and cfg.read_bytes() == original
            and not backup.exists(),
            "removing the block puts the pilot's autoexec.cfg back byte for byte",
            (removed, cfg.read_bytes()),
        )

        created = Path(tmp) / "DCS.nocfg"
        created.mkdir()
        made = installer.allow_bridge_profile(created)
        gone = installer.remove_bridge_profile(created)
        c.ok(
            made["ok"] and made["autoexec_created"]
            and gone["ok"] and gone["autoexec_deleted"]
            and not installer.autoexec_path(created).exists(),
            "a permission file PitBoss created is removed again when it held only our block",
            (made, gone),
        )

        # Radio menu block: temp DCS tree only. VAICOM's own tail stays put.
        dcs = Path(tmp) / "DCS World"
        panel = dcs.joinpath(*installer.PANEL_SUBPATH)
        panel.parent.mkdir(parents=True)
        original_panel = (
            b"local base = _G\r\n"
            b"-- VAICOM_MANAGED_BLOCK_START:RadioCommandDialogsPanel\r\n"
            b"-- VAICOM stays\r\n"
            b"-- VAICOM_MANAGED_BLOCK_END:RadioCommandDialogsPanel\r\n"
        )
        panel.write_bytes(original_panel)
        added = installer.allow_panel_root(dcs)
        raw_panel = panel.read_bytes()
        backup_panel = panel.with_name(panel.name + installer.PANEL_BACKUP_SUFFIX)
        c.ok(
            added["ok"] and added["panel_allowed"]
            and installer.PANEL_BEGIN.encode() in raw_panel
            and b"VAICOM stays" in raw_panel
            and b"\n" not in raw_panel.replace(b"\r\n", b"")
            and backup_panel.is_file() and backup_panel.read_bytes() == original_panel
            and installer.panel_status(dcs)["panel_ready"],
            "radio menu block appended, CRLF kept, VAICOM block untouched, file backed up",
            (added, raw_panel),
        )
        again_panel = installer.allow_panel_root(dcs)
        c.ok(
            again_panel["ok"] and again_panel["panel_already"] and panel.read_bytes() == raw_panel,
            "adding the radio menu block twice changes nothing",
            again_panel,
        )
        removed_panel = installer.remove_panel_root(dcs)
        c.ok(
            removed_panel["ok"] and removed_panel["panel_removed"]
            and panel.read_bytes() == original_panel,
            "removing the radio menu block puts the file back and leaves VAICOM in place",
            (removed_panel, panel.read_bytes()),
        )
        stock = Path(tmp) / "DCS Stock"
        stock_panel = stock.joinpath(*installer.PANEL_SUBPATH)
        stock_panel.parent.mkdir(parents=True)
        stock_panel.write_bytes(
            b"local base = _G\r\n"
            b"module('RadioCommandDialogsPanel')\r\n"
        )
        previous_root = os.environ.get("DCS_ROOT")
        os.environ["DCS_ROOT"] = str(stock)
        try:
            found = installer.dcs_roots()
        finally:
            if previous_root is None:
                os.environ.pop("DCS_ROOT", None)
            else:
                os.environ["DCS_ROOT"] = previous_root
        c.ok(
            any(path.resolve() == stock.resolve() for path in found),
            "a DCS install named by DCS_ROOT is found even without the registry",
            found,
        )


# ---------------------------------------------------------------------------
# Ground crew
# ---------------------------------------------------------------------------

GROUND_SAYS: list[tuple[str, str]] = [
    ("Chief, place the wheel chocks.", "chocks_on"),
    ("Chief, pull the chocks.", "chocks_off"),
    ("Ground power on.", "power_on"),
    ("Ground power off.", "power_off"),
    ("Open the rearm and refuel menu.", "rearm"),
    ("Request repair.", "repair"),
]


def _lua_verbs() -> list[str]:
    text = HOOK_LUA.read_text(encoding="utf-8")
    match = re.search(r"GC\.VERBS\s*=\s*\{(.*?)\}", text, flags=re.S)
    if match is None:
        return []
    return re.findall(r'"([a-z_]+)"', match.group(1))


def _dcs_lua() -> tuple[Path, Path, Path] | None:
    """(DCS root, luae.exe, LuaSocket dir) when this PC has a DCS install."""
    roots: list[Path] = []
    for key in ("DCS_ROOT", "DCS_INSTALL"):
        raw = os.environ.get(key)
        if raw:
            roots.append(Path(raw))
    if sys.platform == "win32":
        try:
            import winreg
        except ImportError:
            winreg = None  # type: ignore[assignment]
        if winreg is not None:
            for name in ("DCS World OpenBeta", "DCS World", "DCS World OpenAlpha"):
                try:
                    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"SOFTWARE\Eagle Dynamics\{name}")
                    path, _kind = winreg.QueryValueEx(key, "Path")
                except OSError:
                    continue
                roots.append(Path(str(path)))
    for root in roots:
        for bin_name in ("bin-mt", "bin"):
            exe = root / bin_name / "luae.exe"
            sock = root / "LuaSocket"
            dll = root / bin_name / "lua-socket.dll"
            if exe.is_file() and sock.is_dir() and dll.is_file():
                return root, exe, sock
    return None


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


class _FakeHook:
    """A loopback stand-in for the DCS hook, speaking the same one-line protocol."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.2)
        self.port = int(self.sock.getsockname()[1])
        self.seen: list[str] = []
        self.reason = ""
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="fake-ground-hook", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                return
            parts = data.decode("ascii", errors="replace").split()
            mute = len(parts) == 4 and parts[3] == "mute"
            if parts[0] != ground_crew_link.MAGIC or not (len(parts) == 3 or mute):
                continue
            verb = parts[2]
            self.seen.append(verb + (" mute" if mute else ""))
            ok = verb in ground_crew_link.VERBS and not self.reason
            body = {
                "pb": 1,
                "id": int(parts[1]),
                "verb": verb,
                "ok": ok,
                "reason": self.reason or ("" if ok else "unknown_verb"),
                "detail": "",
                "unit": "F-16C_50",
                "state": "server",
                "ready": verb == "ping" and ok,
                "version": 1,
            }
            self.sock.sendto(json.dumps(body).encode("utf-8"), addr)

    def close(self) -> None:
        self._stop.set()
        self.sock.close()
        self._thread.join(timeout=1.0)


class _HookRun:
    """Runs the real hook in DCS's Lua, with DCS replaced by the harness fakes."""

    def __init__(self, lua: tuple[Path, Path, Path], scenario: str, seconds: float = 8.0) -> None:
        root, exe, sock_dir = lua
        self.port = _free_port()
        self.proc = subprocess.Popen(
            [
                str(exe),
                str(HOOK_HARNESS),
                str(exe.parent),
                str(sock_dir),
                str(HOOK_LUA),
                str(self.port),
                scenario,
                str(seconds),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.lines: list[str] = []
        self._ready = threading.Event()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        if not self._ready.wait(8.0):
            self.close()
            raise RuntimeError(f"hook harness did not start ({scenario}): {self.lines}")

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            text = line.rstrip("\r\n")
            self.lines.append(text)
            if text == "READY":
                self._ready.set()

    def calls(self) -> list[str]:
        return [line for line in self.lines if line.startswith("CALL ")]

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.wait(timeout=12.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2.0)
        self._reader.join(timeout=1.0)


def check_ground(c: Checker) -> None:
    c.ok(
        _lua_verbs() == list(ground_crew_link.VERBS),
        "the Python verb list matches the Lua hook",
        (_lua_verbs(), list(ground_crew_link.VERBS)),
    )

    jet = Jet()
    jet.set(main_pwr=1)
    for text, verb in GROUND_SAYS:
        before = jet.at()
        r = jet.say(text)
        jet.chief.tick()
        c.ok(
            r["result"] == "ground_sent"
            and jet.ground.sent[-1:] == [verb]
            and jet.ground.muted[-1:] == [True]
            and jet.at() == before,
            f"{text!r} asks DCS for {verb} and does not move the launch",
            (r, jet.ground.sent, jet.ground.muted, jet.at()),
        )
        said = jet.spoken()
        c.ok(len(said) == 1 and said[0].startswith("YesSir/"), f"…and the chief acknowledges {verb}", said)

    # DCS says no: the chief stays quiet and the Fly tab says why.
    jet = Jet()
    jet.set(main_pwr=1)
    jet.ground.answers["chocks_on"] = ground_crew_link.Reply(
        verb="chocks_on", ok=False, reason="blocked", detail="server: not allowed"
    )
    r = jet.say("Place the wheel chocks.")
    jet.chief.tick()
    status = jet.chief.status()["ground"]
    c.ok(
        r["result"] == "ground_sent" and not jet.spoken() and status["ok"] is False
        and "radio menu" in str(status["note"]).casefold(),
        "DCS refuses: no acknowledgement, and the strip names the reason",
        (r, status, jet.player.clips),
    )

    # The pilot can leave the DCS pilot line audible.
    jet = Jet(mute_dcs_voice=False)
    jet.set(main_pwr=1)
    jet.say("Place the wheel chocks.")
    c.ok(
        jet.ground.sent == ["chocks_on"] and jet.ground.muted == [False],
        "mute off: the request still goes out, and the DCS pilot line is left alone",
        (jet.ground.sent, jet.ground.muted),
    )

    # The link switched off.
    jet = Jet(ground_crew=False)
    jet.set(main_pwr=1)
    r = jet.say("Place the wheel chocks.")
    c.ok(
        r["result"] == "ground_failed" and not jet.ground.sent and not jet.spoken(),
        "ground crew link off: nothing is sent and the chief stays quiet",
        (r, jet.ground.sent),
    )

    # Battery off: he still hears a ground request, and answers from the ramp.
    jet = Jet()
    r = jet.say("Place the chalks.")
    jet.chief.tick()
    c.ok(
        r["result"] == "ground_sent" and jet.ground.sent == ["chocks_on"]
        and not jet.player.clips and jet.player.outside,
        "battery off: chocks still reach him, and he answers from outside the jet",
        (r, jet.ground.sent, jet.player.clips, jet.player.outside),
    )
    r = jet.say("Ready for SEC check")
    c.ok(r["result"] == "no_power" and not jet.ground.sent[1:], "…while a launch call is still not heard", r)

    # The other ground crew requests are the same: they are not intercom calls.
    jet = Jet()
    for text, verb in (
        ("Pull the chocks.", "chocks_off"),
        ("Ground power on.", "power_on"),
        ("Ground power off.", "power_off"),
        ("Open the rearm and refuel menu.", "rearm"),
        ("Request repair.", "repair"),
    ):
        r = jet.say(text)
        jet.chief.tick()
        c.ok(
            r["result"] == "ground_sent" and jet.ground.sent[-1:] == [verb] and jet.player.outside,
            f"battery off: {text!r} still reaches the ground crew",
            (r, jet.ground.sent, jet.player.outside),
        )
        jet.spoken()

    # After he has unplugged he is still at the jet for the ground crew.
    jet = Jet()
    jet.set(main_pwr=1)
    jet.chief._finished = True
    r = jet.say("Pull the chocks.")
    jet.chief.tick()
    c.ok(
        r["result"] == "ground_sent" and jet.ground.sent == ["chocks_off"] and jet.player.outside,
        "cleared off: a chocks call still goes to the ground crew, answered from outside",
        (r, jet.ground.sent, jet.player.outside, jet.player.clips),
    )

    # A slow DCS: the acknowledgement waits for the answer.
    jet = Jet()
    jet.set(main_pwr=1)
    jet.ground.hold = True
    jet.say("Ground power on.")
    jet.chief.tick()
    c.ok(not jet.spoken() and jet.chief.status()["ground"]["pending"] == 1, "no yes until DCS answers", jet.ground.sent)
    jet.ground.release()
    jet.chief.tick()
    said = jet.spoken()
    c.ok(len(said) == 1 and said[0].startswith("YesSir/"), "DCS answers: then he acknowledges", said)

    # The app log gets the verb and the outcome, never the pilot's words.
    DIAG.clear()
    jet = Jet()
    jet.set(main_pwr=1)
    jet.say("please place the wheel chalks right now")
    jet.chief.tick()
    logged = " ".join(str(fields) for _level, _message, fields in DIAG)
    c.ok(
        "chocks_on" in logged and "chalks" not in logged and "please" not in logged,
        "the app log records the ground crew verb, not what the pilot said",
        logged,
    )

    # Real loopback UDP against a fake hook.
    hook = _FakeHook()
    try:
        link = ground_crew_link.GroundCrewLink(port=hook.port, timeout=1.0)
        ping = link.ping()
        sent = link.request("chocks_on")
        quiet = link.request("chocks_off", mute=True)
        missing = ground_crew_link.GroundCrewLink(port=_free_port(), timeout=0.3).ping()
        c.ok(
            ping.ok and ping.ready and sent.ok and quiet.ok
            and hook.seen == ["ping", "chocks_on", "chocks_off mute"],
            "the link talks to a hook over loopback UDP",
            (ping, sent, quiet, hook.seen),
        )
        c.ok(
            not missing.ok and missing.reason == ground_crew_link.REASON_NO_ANSWER,
            "nothing listening: the link reports no answer",
            missing,
        )
        bad = link.request("explode")
        c.ok(
            bad.reason == "bad_verb" and hook.seen == ["ping", "chocks_on", "chocks_off mute"],
            "an unknown word never leaves PitBoss",
            (bad, hook.seen),
        )
    finally:
        hook.close()

    # A multiplayer client: the hook answers blocked, the radio menu block answers.
    blocked = _FakeHook()
    panel = _FakeHook()
    try:
        blocked.reason = "blocked"
        link = ground_crew_link.GroundCrewLink(
            port=blocked.port, panel_port=panel.port, timeout=1.0
        )
        placed = link.request("chocks_on")
        c.ok(
            placed.ok and blocked.seen == ["chocks_on"] and panel.seen == ["chocks_on"],
            "hook blocked: the link asks the radio menu block instead",
            (placed, blocked.seen, panel.seen),
        )
    finally:
        blocked.close()
        panel.close()

    lua = _dcs_lua()
    if lua is None:
        print("skipped: no DCS Lua interpreter on this PC, hook not run")
        return
    _check_hook(c, lua)


def _check_hook(c: Checker, lua: tuple[Path, Path, Path]) -> None:
    def ask(run: _HookRun, verb: str) -> ground_crew_link.Reply:
        return ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5).request(verb)

    run = _HookRun(lua, "server")
    try:
        ping = ask(run, "ping")
        placed = ask(run, "chocks_on")
        pulled = ask(run, "chocks_off")
        power = ask(run, "power_on")
        repair = ask(run, "repair")
        rearm = ask(run, "rearm")
        # A word the hook does not know, sent the way a bad client might.
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(1.0)
        sock.sendto(b"PB1 4242 explode", ("127.0.0.1", run.port))
        raw, _addr = sock.recvfrom(2048)
        sock.close()
        refused = json.loads(raw.decode("utf-8"))
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        ping.ready and ping.state == "server" and ping.unit == "F-16C_50",
        "hook: ping finds the radio menu in the server state",
        ping,
    )
    c.ok(
        placed.ok and pulled.ok and power.ok and repair.ok and rearm.ok
        and calls == [
            "CALL raw 101 1 true PLAYER",
            "CALL raw 101 1 false PLAYER",
            "CALL raw 102 1 true PLAYER",
            "CALL raw 103 0 nil PLAYER",
            "CALL rearm PLAYER",
        ]
        and run.lines.count("SPEECH Player: Place the wheel chocks 4.5 1") == 4,
        "hook: each request becomes the same radio-menu call DCS itself makes",
        (placed, pulled, power, repair, rearm, calls),
    )
    c.ok(
        refused.get("reason") == "unknown_verb" and refused.get("ok") is False,
        "hook: a word it does not know is refused and nothing is run",
        refused,
    )

    run = _HookRun(lua, "scripting")
    try:
        ping = ask(run, "ping")
        placed = ask(run, "chocks_on")
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        ping.ready and ping.state == "scripting" and placed.ok and calls == ["CALL raw 101 1 true PLAYER"],
        "hook: the radio menu is found when it lives in the scripting state",
        (ping, placed, calls),
    )

    run = _HookRun(lua, "client")
    try:
        ping = ask(run, "ping")
        placed = ask(run, "chocks_on")
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        ping.ready and ping.state == "gui" and placed.ok and calls == ["CALL raw 101 1 true PLAYER"],
        "hook: a multiplayer client finds the radio menu in the gui state",
        (ping, placed, calls),
    )

    run = _HookRun(lua, "blocked")
    try:
        ping = ask(run, "ping")
        placed = ask(run, "chocks_on")
    finally:
        run.close()
    c.ok(
        ping.reason == "blocked" and not ping.ready and placed.reason == "blocked",
        "hook: DCS blocking net.dostring_in is reported as blocked",
        (ping, placed),
    )

    run = _HookRun(lua, "airborne")
    try:
        placed = ask(run, "chocks_on")
        time.sleep(0.1)
        calls = run.calls()
    finally:
        run.close()
    c.ok(placed.reason == "airborne" and not calls, "hook: nothing is asked of the ground crew in the air", (placed, calls))

    run = _HookRun(lua, "two_tankers")
    try:
        link = ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5)
        bare = link.request("tanker_rejoin")
        brand = link.request("tanker_precontact", callsign="Texaco", freq_mhz=251.0)
        named = link.request("tanker_rejoin", callsign="Texaco 1", freq_mhz=251.0)
        abort = link.request("tanker_abort", callsign="Texaco 2", freq_mhz=251.0)
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        bare.reason == "ambiguous"
        and brand.reason == "ambiguous"
        and named.ok
        and named.detail == "TEXACO1"
        and abort.ok
        and calls == [
            "CALL radio Texaco 1 201",
            "CALL radio Texaco 2 204",
        ],
        "hook: a tanker call goes to the named tanker, even when two share a frequency",
        (bare, brand, named, abort, calls),
    )

    run = _HookRun(lua, "one_tanker")
    try:
        link = ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5)
        bare = link.request("tanker_precontact")
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        bare.ok and calls == ["CALL radio Texaco 1 202"],
        "hook: with one tanker up, ready pre-contact needs no callsign",
        (bare, calls),
    )

    run = _HookRun(lua, "a10")
    try:
        placed = ask(run, "chocks_on")
    finally:
        run.close()
    c.ok(placed.reason == "wrong_unit", "hook: another aircraft is refused", placed)

    run = _HookRun(lua, "server", seconds=8.0)
    try:
        quiet = ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5).request("chocks_on", mute=True)
        time.sleep(0.15)
        during = run.calls()
        time.sleep(3.4)
        after = ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5).request("chocks_off")
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        quiet.ok and after.ok
        and during == ["CALL raw 101 1 true DISABLED_Player"]
        and calls == [
            "CALL raw 101 1 true DISABLED_Player",
            "CALL raw 101 1 false PLAYER",
        ]
        and "SPEECH  0.4 0" in run.lines
        and "SPEECH Player: Place the wheel chocks 4.5 1" in run.lines,
        "hook: mute hides the DCS pilot line, then puts the speech folder back",
        (quiet, after, during, calls, run.lines),
    )

    run = _HookRun(lua, "vaicom", seconds=8.0)
    try:
        quiet = ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5).request("power_on", mute=True)
        time.sleep(3.4)
        again = ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5).request("power_off")
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        quiet.ok and again.ok
        and calls == [
            "CALL raw 102 1 true DISABLED_Player",
            "CALL raw 102 1 false DISABLED_Player",
        ],
        "hook: mute puts back a speech folder VAICOM had already changed",
        (quiet, again, calls),
    )

    run = _HookRun(lua, "rearm_ok", seconds=12.0)
    try:
        opened = ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5).request("rearm", mute=True)
        time.sleep(9.0)
    finally:
        run.close()
    c.ok(
        opened.ok
        and "SPEECH  0.4 0" in run.lines
        and "CALL rearm ok DISABLED_Player" in run.lines
        and "SPEECH Player: Place the wheel chocks 4.5 1" in run.lines,
        "hook: rearm mute stays on until OK, then the pilot line comes back",
        (opened, run.lines),
    )

    _check_panel(c, lua)


def _check_panel(c: Checker, lua: tuple[Path, Path, Path]) -> None:
    def ask(run: _PanelRun, verb: str, mute: bool = False) -> ground_crew_link.Reply:
        return ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5).request(verb, mute=mute)

    run = _PanelRun(lua, "ready")
    try:
        ping = ask(run, "ping")
        placed = ask(run, "chocks_on")
        rearm = ask(run, "rearm")
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        ping.ready and ping.state == "panel" and placed.ok and rearm.ok
        and calls == ["CALL raw 101 1 true PLAYER", "CALL rearm PLAYER"]
        and "SPEECH Player: Place the wheel chocks 4.5 1" in run.lines,
        "panel: the radio menu block places chocks and opens rearm",
        (ping, placed, rearm, calls),
    )

    run = _PanelRun(lua, "airborne")
    try:
        placed = ask(run, "chocks_on")
        time.sleep(0.1)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        placed.reason == "airborne" and not calls,
        "panel: nothing is asked of the ground crew in the air",
        (placed, calls),
    )

    run = _PanelRun(lua, "two_tankers")
    try:
        link = ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5)
        named = link.request("tanker_precontact", callsign="Texaco 1", freq_mhz=251.0)
        abort = link.request("tanker_abort", callsign="Texaco 2", freq_mhz=251.0)
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        named.ok
        and abort.ok
        and calls == [
            "CALL radio Texaco 1 202",
            "CALL radio Texaco 2 204",
        ],
        "panel: a tanker call goes to the named tanker, even when two share a frequency",
        (named, abort, calls),
    )

    run = _PanelRun(lua, "one_tanker")
    try:
        link = ground_crew_link.GroundCrewLink(port=run.port, timeout=1.5)
        bare = link.request("tanker_precontact")
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        bare.ok and calls == ["CALL radio Texaco 1 202"],
        "panel: with one tanker up, ready pre-contact needs no callsign",
        (bare, calls),
    )

    run = _PanelRun(lua, "ready", seconds=8.0)
    try:
        quiet = ask(run, "chocks_on", mute=True)
        time.sleep(0.15)
        during = run.calls()
        time.sleep(3.4)
        run.proc  # keep the harness alive until mute restores
        after = ask(run, "chocks_off")
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        quiet.ok and after.ok
        and during == ["CALL raw 101 1 true DISABLED_Player"]
        and calls[-1:] == ["CALL raw 101 1 false PLAYER"]
        and "SPEECH  0.4 0" in run.lines
        and "SPEECH Player: Place the wheel chocks 4.5 1" in run.lines,
        "panel: mute hides the DCS pilot line, then puts the speech folder back",
        (quiet, after, during, calls, run.lines),
    )

    run = _PanelRun(lua, "dxgui")
    try:
        ping = ask(run, "ping")
        placed = ask(run, "chocks_on")
        time.sleep(0.15)
        calls = run.calls()
    finally:
        run.close()
    c.ok(
        ping.ready and placed.ok
        and "GUI setup" in run.lines
        and "GUI highspeed true" in run.lines
        and "GUI callback" in run.lines
        and calls == ["CALL raw 101 1 true PLAYER"]
        and any(line.startswith("PATH ") and line.endswith(";") and ".\\LuaSocket\\?.lua;" in line for line in run.lines),
        "panel: without VAICOM the block starts the radio menu update loop",
        (ping, placed, calls, run.lines),
    )

    run = _PanelRun(lua, "rearm_ok", seconds=12.0)
    try:
        opened = ask(run, "rearm", mute=True)
        time.sleep(9.0)
    finally:
        run.close()
    c.ok(
        opened.ok
        and "SPEECH  0.4 0" in run.lines
        and "CALL rearm ok DISABLED_Player" in run.lines
        and "SPEECH Player: Place the wheel chocks 4.5 1" in run.lines,
        "panel: rearm mute stays on until OK, then the pilot line comes back",
        (opened, run.lines),
    )


class _PanelRun(_HookRun):
    """Runs the radio menu block in DCS's Lua, with the menu replaced by fakes."""

    def __init__(self, lua: tuple[Path, Path, Path], scenario: str, seconds: float = 8.0) -> None:
        root, exe, sock_dir = lua
        self.port = _free_port()
        self.proc = subprocess.Popen(
            [
                str(exe),
                str(PANEL_HARNESS),
                str(exe.parent),
                str(sock_dir),
                str(PANEL_LUA),
                str(self.port),
                scenario,
                str(seconds),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.lines = []
        self._ready = threading.Event()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        if not self._ready.wait(8.0):
            self.close()
            raise RuntimeError(f"panel harness did not start ({scenario}): {self.lines}")


def main() -> int:
    c = Checker()
    for title, fn in (
        ("script", check_script),
        ("phrases", check_phrases),
        ("full launch", check_full_launch),
        ("edges", check_edges),
        ("sound", check_sound),
        ("cockpit feed", check_feed),
        ("export installer", check_installer),
        ("ground crew", check_ground),
    ):
        print(f"\n== {title} ==")
        fn(c)
    if c.bad:
        print(f"\n{c.bad} FAIL")
        return 1
    print("\ncrew chief — ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
