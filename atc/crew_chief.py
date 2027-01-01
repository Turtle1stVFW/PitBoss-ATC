"""
The F-16C crew chief: a launch sequence driven by the pilot's own cockpit.

The chief is on the jet's intercom, not on a radio. Nothing here goes to SRS,
to the PitBoss host or to the DCS server: the pilot's local game reports its
cockpit over loopback UDP (cockpit_link.py), the pilot talks to the chief on a
dedicated intercom push-to-talk (voice_engine.py), and the chief's recorded
lines play on an output device the pilot picks (audio_out.py).

The sequence itself is data: crew_chief/f16c.json lists the checks, what the
pilot says to open each one, what the chief must see in the cockpit before he
answers, and which clip he answers with. This module only interprets it.

    pilot speaks  ->  hear(text)       -> match a phrase, answer or say standby
    cockpit moves ->  on_cockpit(...)  -> callouts, and answers held on standby
    10 Hz         ->  tick()           -> "hold for N seconds" conditions

The intercom needs the jet's battery. Until it is on the chief hears nothing
and says nothing in the headset; at most he shouts up from the ramp.

The chief can also pass a request on to DCS's own ground crew (wheel chocks,
ground power, the Rearm & Refuel window, a repair). Those are the beats with
"action": "ground"; they go out through ground_crew_link.py to a hook in the
pilot's own DCS client, still on this PC only, and the chief acknowledges once
DCS has taken the request. He is standing at the jet, so he hears these with
the battery off and after he has unplugged, and then answers from outside.

Everything is testable without DCS or a sound card: pass a fake player and
feed CockpitLink.ingest() by hand (see check_crew_chief.py).
"""

from __future__ import annotations

import json
import queue
import random
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

import ground_crew_link
import voice_intent

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "crew_chief"
SCRIPT_PATH = DATA_DIR / "f16c.json"
CAPTIONS_PATH = DATA_DIR / "captions.json"
SOUNDS_DIR = DATA_DIR / "sounds"

CLIP_SUFFIXES = (".mp3", ".ogg", ".wav")
TICK_S = 0.1
# Other words allowed between two key words of a phrase ("ready for THE sec check").
MAX_GAP = 2
# Do not say "standby" again for the same request sooner than this.
STANDBY_REPEAT_S = 8.0
# Below this INTERCOM knob position the chief is effectively inaudible.
KNOB_QUIET = 0.05
# Do not shout up at the cockpit again sooner than this.
OUTSIDE_REPEAT_S = 6.0

ADDRESS_SIR = "sir"
ADDRESS_MAAM = "maam"

STATE_OFF = "off"
STATE_NO_FEED = "no_feed"
STATE_OTHER_AIRCRAFT = "other_aircraft"
STATE_NO_POWER = "no_power"
STATE_READY = "ready"
STATE_DONE = "done"

# Beat action: pass a request on to DCS's ground crew.
ACTION_GROUND = "ground"


class ScriptError(ValueError):
    """The script file is malformed."""


# ---------------------------------------------------------------------------
# Conditions
# ---------------------------------------------------------------------------

Getter = Callable[[int], "float | None"]


class Condition:
    """A test on cockpit arguments, compiled from the script."""

    def __init__(
        self,
        *,
        arg: int | None = None,
        low: float | None = None,
        high: float | None = None,
        label: str = "",
        all_of: "list[Condition] | None" = None,
        any_of: "list[Condition] | None" = None,
    ) -> None:
        self.arg = arg
        self.low = low
        self.high = high
        self.label = label
        self.all_of = all_of
        self.any_of = any_of

    def test(self, get: Getter) -> bool:
        if self.all_of is not None:
            return all(c.test(get) for c in self.all_of)
        if self.any_of is not None:
            return any(c.test(get) for c in self.any_of)
        value = get(self.arg) if self.arg is not None else None
        if value is None:
            return False  # not reported yet: never assume
        if self.low is not None and value < self.low:
            return False
        if self.high is not None and value > self.high:
            return False
        return True

    def missing(self, get: Getter) -> list[str]:
        """What the pilot still has to do, in cockpit words."""
        if self.test(get):
            return []
        if self.all_of is not None:
            out: list[str] = []
            for cond in self.all_of:
                out.extend(cond.missing(get))
            return out
        if self.any_of is not None:
            labels = [c.label for c in self.any_of if c.label]
            return [" or ".join(labels)] if labels else []
        return [self.label] if self.label else []

    def args(self) -> set[int]:
        if self.all_of is not None or self.any_of is not None:
            out: set[int] = set()
            for cond in (self.all_of or []) + (self.any_of or []):
                out |= cond.args()
            return out
        return {self.arg} if self.arg is not None else set()


ALWAYS = Condition(all_of=[])


# ---------------------------------------------------------------------------
# Script
# ---------------------------------------------------------------------------


class Call:
    def __init__(self, raw: dict[str, Any], script: "Script", where: str) -> None:
        self.id = str(raw.get("id") or "")
        self.label = str(raw.get("label") or self.id)
        self.when = script.condition(raw.get("when"), f"{where}.{self.id}.when")
        self.play = script.play_list(raw.get("play"), f"{where}.{self.id}.play")
        then = raw.get("then_when")
        self.then_when = script.condition(then, f"{where}.{self.id}.then_when") if then else None
        self.then_play = script.play_list(raw.get("then_play"), f"{where}.{self.id}.then_play")


class Beat:
    def __init__(self, raw: dict[str, Any], script: "Script", where: str) -> None:
        self.id = str(raw.get("id") or "")
        where = f"{where}.{self.id}"
        self.say = script.phrases(raw.get("say"))
        self.exact = script.phrases(raw.get("exact"))
        self.example = str(raw.get("example") or "")
        needs = raw.get("needs")
        self.needs = script.condition({"all": list(needs)}, f"{where}.needs") if needs else None
        when = raw.get("when")
        self.when = script.condition(when, f"{where}.when") if when else None
        self.hold = float(raw.get("hold") or 0.0)
        self.hint = str(raw.get("hint") or "")
        self.play = script.play_list(raw.get("play"), f"{where}.play")
        self.calls = [Call(c, script, where) for c in raw.get("calls") or []]
        self.finish = bool(raw.get("finish"))
        self.action = str(raw.get("action") or "")
        self.title = str(raw.get("title") or "")
        # A request passed on to DCS's ground crew (action "ground").
        self.command = str(raw.get("command") or "")
        # He hears this one standing at the jet, so it works with the intercom dead.
        self.outside_ok = bool(raw.get("outside_ok"))
        if self.action == ACTION_GROUND and self.command not in ground_crew_link.COMMANDS:
            raise ScriptError(
                f"{where}: 'command' must be one of {', '.join(ground_crew_link.COMMANDS)}"
            )
        if self.command and self.action != ACTION_GROUND:
            raise ScriptError(f"{where}: 'command' needs \"action\": \"ground\"")
        if self.outside_ok and self.action != ACTION_GROUND:
            raise ScriptError(f"{where}: 'outside_ok' needs \"action\": \"ground\"")
        if not (self.say or self.exact or self.when or self.calls):
            raise ScriptError(f"{where}: a beat needs 'say', 'when' or 'calls'")
        if self.calls and (self.say or self.when):
            raise ScriptError(f"{where}: 'calls' cannot be combined with 'say' or 'when'")

    @property
    def spoken(self) -> bool:
        return bool(self.say or self.exact)

    @property
    def strict(self) -> bool:
        """
        Must every word be heard exactly?

        A ground request does something in the sim, so a near miss must not
        set it off ("checks out" is one letter from "chocks out"). Words
        Whisper tends to write instead belong in the script's hear_as.
        """
        return self.action == ACTION_GROUND

    @property
    def gate(self) -> Condition | None:
        """What must be true before this beat may fire."""
        return self.when or self.needs


class Step:
    def __init__(self, raw: dict[str, Any], script: "Script") -> None:
        self.id = str(raw.get("id") or "")
        self.title = str(raw.get("title") or self.id)
        skip = raw.get("skip_when")
        self.skip_when = script.condition(skip, f"{self.id}.skip_when") if skip else None
        self.beats = [Beat(b, script, self.id) for b in raw.get("beats") or []]
        if not self.beats:
            raise ScriptError(f"step {self.id!r} has no beats")


class Script:
    """crew_chief/f16c.json, parsed and cross-checked."""

    def __init__(self, raw: dict[str, Any]) -> None:
        self.raw = raw
        self.unit = str(raw.get("unit") or "")
        self.title = str(raw.get("title") or "")
        self.credit = str(raw.get("credit") or "")
        self.whisper_prompt = str(raw.get("whisper_prompt") or "")
        self.args: dict[str, int] = {str(k): int(v) for k, v in (raw.get("args") or {}).items()}
        self.hear_as: dict[str, list[str]] = {
            str(k).casefold(): str(v).casefold().split()
            for k, v in (raw.get("hear_as") or {}).items()
        }
        self.pools: dict[str, Any] = dict(raw.get("pools") or {})
        self._named: dict[str, Any] = dict(raw.get("conditions") or {})
        self._compiled: dict[str, Condition] = {}
        self._compiling: set[str] = set()
        for name in self._named:
            self.condition(name, f"conditions.{name}")
        self.anytime = [Beat(b, self, "anytime") for b in raw.get("anytime") or []]
        self.steps = [Step(s, self) for s in raw.get("steps") or []]
        if not self.steps:
            raise ScriptError("the script has no steps")
        self.engine_running = self._optional_condition("engine_running")
        self.reset_when = self._optional_condition("reset_when")
        # The intercom is dead until this holds (battery on).
        self.intercom_needs = self._optional_condition("intercom_needs")
        # What he shouts from outside the jet when the pilot talks on a dead
        # intercom. These clips are optional: without one he stays silent.
        self.outside = (
            self.play_list([raw.get("outside_pool")], "outside_pool")
            if raw.get("outside_pool")
            else []
        )
        intercom = raw.get("intercom_arg")
        self.intercom_arg = self._arg(intercom, "intercom_arg") if intercom else None
        self.standby = self.play_list([raw.get("standby_pool")], "standby_pool") if raw.get("standby_pool") else []
        self.say_again = self.play_list([raw.get("say_again_pool")], "say_again_pool") if raw.get("say_again_pool") else []
        self.skip_ack = self.play_list([raw.get("skip_ack")], "skip_ack") if raw.get("skip_ack") else []
        self.test_clip = self.play_list([raw.get("test_clip")], "test_clip") if raw.get("test_clip") else []

    # -- compile helpers ----------------------------------------------------

    def _optional_condition(self, key: str) -> Condition | None:
        spec = self.raw.get(key)
        return self.condition(spec, key) if spec else None

    def _arg(self, ref: Any, where: str) -> int:
        if isinstance(ref, bool):
            raise ScriptError(f"{where}: bad argument {ref!r}")
        if isinstance(ref, int):
            return ref
        name = str(ref)
        if name in self.args:
            return self.args[name]
        if name.isdigit():
            return int(name)
        raise ScriptError(f"{where}: unknown cockpit argument {ref!r}")

    def condition(self, spec: Any, where: str) -> Condition:
        if isinstance(spec, str):
            if spec in self._compiled:
                return self._compiled[spec]
            if spec not in self._named:
                raise ScriptError(f"{where}: unknown condition {spec!r}")
            if spec in self._compiling:
                raise ScriptError(f"{where}: condition {spec!r} refers to itself")
            self._compiling.add(spec)
            try:
                cond = self.condition(self._named[spec], f"conditions.{spec}")
            finally:
                self._compiling.discard(spec)
            self._compiled[spec] = cond
            return cond
        if not isinstance(spec, dict):
            raise ScriptError(f"{where}: a condition must be a name or an object")
        label = str(spec.get("label") or "")
        if "all" in spec:
            parts = [self.condition(s, where) for s in spec["all"]]
            return Condition(all_of=parts, label=label)
        if "any" in spec:
            parts = [self.condition(s, where) for s in spec["any"]]
            return Condition(any_of=parts, label=label)
        if "arg" not in spec:
            raise ScriptError(f"{where}: a condition needs 'arg', 'all' or 'any'")
        low = spec.get("min")
        high = spec.get("max")
        if low is None and high is None:
            raise ScriptError(f"{where}: a condition needs 'min' or 'max'")
        return Condition(
            arg=self._arg(spec["arg"], where),
            low=None if low is None else float(low),
            high=None if high is None else float(high),
            label=label,
        )

    def play_list(self, items: Any, where: str) -> list[Any]:
        out: list[Any] = []
        for item in items or []:
            if isinstance(item, bool):
                raise ScriptError(f"{where}: bad play item {item!r}")
            if isinstance(item, (int, float)):
                out.append(float(item))
                continue
            text = str(item)
            if text.startswith("@") and text[1:] not in self.pools:
                raise ScriptError(f"{where}: unknown pool {text!r}")
            out.append(text)
        return out

    # -- words --------------------------------------------------------------

    def tokens(self, text: str) -> list[str]:
        """
        Words of an utterance or a script phrase, as they are compared.

        Goes through the same clean-up the ATC recogniser uses, then joins
        spelled-out letters ("e p u" -> "epu") and swaps in the words Whisper
        was most likely aiming at ("seck" -> "sec").
        """
        words = voice_intent.normalize(str(text or "")).split()
        joined: list[str] = []
        run: list[str] = []
        for word in words + [""]:
            if len(word) == 1 and word.isalpha():
                run.append(word)
                continue
            if len(run) >= 2:
                joined.append("".join(run))
            else:
                joined.extend(run)
            run = []
            if word:
                joined.append(word)
        out: list[str] = []
        for word in joined:
            out.extend(self.hear_as.get(word, [word]))
        return out

    def phrases(self, items: Any) -> list[list[str]]:
        out: list[list[str]] = []
        for item in items or []:
            toks = self.tokens(str(item))
            if toks and toks not in out:
                out.append(toks)
        return out

    # -- inspection ---------------------------------------------------------

    def clip_refs(self) -> set[str]:
        """Every clip the script can play, pools expanded."""
        refs: set[str] = set()

        def walk_pool(node: Any) -> None:
            if isinstance(node, dict):
                for value in node.values():
                    walk_pool(value)
            else:
                for clip in node or []:
                    refs.add(str(clip))

        def walk_play(items: list[Any]) -> None:
            for item in items:
                if isinstance(item, str) and not item.startswith("@"):
                    refs.add(item)

        for pool in self.pools.values():
            walk_pool(pool)
        for beat in self.all_beats():
            walk_play(beat.play)
            for call in beat.calls:
                walk_play(call.play)
                walk_play(call.then_play)
        for extra in (self.standby, self.say_again, self.skip_ack, self.test_clip):
            walk_play(extra)
        return refs

    def optional_clip_refs(self) -> set[str]:
        """Clips the script can use but does not need (the shout from outside)."""
        refs: set[str] = set()

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                for value in node.values():
                    walk(value)
            else:
                refs.update(str(clip) for clip in node or [])

        for item in self.outside:
            if isinstance(item, str) and item.startswith("@"):
                walk(self.pools.get(item[1:]))
            elif isinstance(item, str):
                refs.add(item)
        return refs

    def all_beats(self) -> list[Beat]:
        beats = list(self.anytime)
        for step in self.steps:
            beats.extend(step.beats)
        return beats

    def used_args(self) -> set[int]:
        used: set[int] = set()
        for cond in self._compiled.values():
            used |= cond.args()
        if self.intercom_arg is not None:
            used.add(self.intercom_arg)
        return used


def load_script(path: Path | str = SCRIPT_PATH) -> Script:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScriptError(f"Cannot read {Path(path).name}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ScriptError(f"{Path(path).name} must hold a JSON object")
    return Script(raw)


def load_captions(path: Path | str = CAPTIONS_PATH) -> dict[str, str]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def find_clip(ref: str, sounds_dir: Path = SOUNDS_DIR) -> Path | None:
    """Sound file for a script clip name ('Mvmts/NoseUp'), whatever its format."""
    base = sounds_dir / ref
    for suffix in CLIP_SUFFIXES:
        candidate = base.with_name(base.name + suffix)
        if candidate.is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Phrase matching
# ---------------------------------------------------------------------------


def _word_match(heard: str, wanted: str, *, strict: bool = False) -> bool:
    if heard == wanted:
        return True
    if strict or wanted.isdigit() or heard.isdigit():
        return False  # "channel 1" must never pass for "channel 2"
    budget = voice_intent._max_edits(wanted)
    return bool(budget) and voice_intent._within_edits(heard, wanted, budget)


def phrase_hit(
    tokens: list[str], phrase: list[str], *, exact: bool = False, strict: bool = False
) -> bool:
    """
    Are the phrase's key words in the utterance, in order and close together?

    `exact` demands the utterance be the phrase and nothing else, for calls as
    short as "chief" that would otherwise match inside anything. `strict`
    turns off the allowance for a misheard letter.
    """
    if not phrase or len(tokens) < len(phrase):
        return False
    if exact:
        return len(tokens) == len(phrase) and all(
            _word_match(t, p, strict=strict) for t, p in zip(tokens, phrase)
        )

    def extend(position: int, index: int) -> bool:
        if index == len(phrase):
            return True
        last = min(len(tokens), position + 1 + MAX_GAP)
        for i in range(position, last):
            if _word_match(tokens[i], phrase[index], strict=strict) and extend(i + 1, index + 1):
                return True
        return False

    for start in range(len(tokens) - len(phrase) + 1):
        if _word_match(tokens[start], phrase[0], strict=strict) and extend(start + 1, 1):
            return True
    return False


def beat_score(tokens: list[str], beat: Beat, *, exact_only: bool = False) -> int:
    """Length of the longest phrase of `beat` found in the utterance (0 = none)."""
    best = 0
    strict = beat.strict
    for phrase in beat.exact:
        if phrase_hit(tokens, phrase, exact=True, strict=strict):
            best = max(best, len(phrase) + 100)
    if exact_only:
        return best
    for phrase in beat.say:
        if len(phrase) > best and phrase_hit(tokens, phrase, strict=strict):
            best = len(phrase)
    return best


# ---------------------------------------------------------------------------
# The chief
# ---------------------------------------------------------------------------


class _CallState:
    __slots__ = ("stage", "armed", "count")

    def __init__(self, armed: bool) -> None:
        self.stage = 0  # 0 waiting for the movement, 1 waiting for 'then_when'
        self.armed = armed
        self.count = 0

    @property
    def done(self) -> bool:
        return self.count > 0 and self.stage == 0


class CrewChief:
    """
    Runs the launch sequence.

    `link` is a cockpit_link.CockpitLink (or anything with arg(), in_jet,
    fresh, unit, session, subscribe(), describe()). `player` is an
    audio_out.AudioPlayer (or anything with play(), pause(), stop(), busy and
    a settable gain). `ground` is a ground_crew_link.GroundCrewLink (or
    anything with send(verb, on_reply)). All may be swapped for fakes in tests.
    """

    def __init__(
        self,
        link: Any = None,
        player: Any = None,
        *,
        ground: Any = None,
        script: Script | None = None,
        sounds_dir: Path | str = SOUNDS_DIR,
        captions: dict[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self.link = link
        self.player = player
        self.script = script or load_script()
        self.sounds_dir = Path(sounds_dir)
        self.captions = load_captions() if captions is None else captions
        self._clock = clock
        self._rng = rng or random.Random()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._subscribed = False

        self.enabled = False
        self.address = ADDRESS_SIR
        self.device_note = ""

        # Requests passed on to DCS's ground crew. Answers arrive on a worker
        # thread and wait here for the next tick.
        self.ground = ground
        self.ground_enabled = False
        self.mute_dcs_voice = True
        # Returns (callsign, freq_mhz) for the tanker PitBoss has assigned.
        self.tanker_lookup: Callable[[], tuple[str, float | None]] | None = None
        self._heard_raw = ""
        self._ground_replies: queue.SimpleQueue[tuple[Beat, Any]] = queue.SimpleQueue()
        self._ground_pending = 0
        self._ground_ok: bool | None = None
        self._ground_note = ""
        self._ground_at = 0.0

        self._last_pick: dict[str, str] = {}
        self._history: deque[str] = deque(maxlen=40)
        self._heard = ""
        self._heard_result = ""
        self._said = ""
        self._reset_state()

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        """Follow the cockpit feed and run the 10 Hz timer."""
        with self._lock:
            if self.link is not None and not self._subscribed:
                self.link.subscribe(self.on_cockpit)
                self._subscribed = True
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="atc-crew-chief", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._thread = None
        with self._lock:
            if self.link is not None and self._subscribed:
                try:
                    self.link.unsubscribe(self.on_cockpit)
                except Exception:  # noqa: BLE001
                    pass
                self._subscribed = False
        if self.player is not None:
            try:
                self.player.stop()
            except Exception:  # noqa: BLE001
                pass

    def _run(self) -> None:
        while not self._stop.wait(TICK_S):
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001
                _diag("warn", "crew chief tick failed", error=f"{type(exc).__name__}: {exc}")

    def apply_config(self, config: dict[str, Any]) -> None:
        """Take the pilot's settings (config.json keys crew_chief_*)."""
        with self._lock:
            was = self.enabled
            self.enabled = bool(config.get("crew_chief_enabled"))
            address = str(config.get("crew_chief_address") or ADDRESS_SIR).casefold()
            self.address = ADDRESS_MAAM if address.replace("'", "").startswith("ma") else ADDRESS_SIR
            # On unless the pilot turns it off: asking for chocks is the point.
            flag = config.get("crew_chief_ground_crew", True)
            self.ground_enabled = True if flag is None else bool(flag)
            # On unless turned off: otherwise DCS plays its own pilot line over the request.
            mute = config.get("crew_chief_mute_dcs_voice", True)
            self.mute_dcs_voice = True if mute is None else bool(mute)
            if was and not self.enabled and self.player is not None:
                self.player.stop()
        player = self.player
        if player is None:
            return
        try:
            volume = float(config.get("crew_chief_volume", 0.8))
        except (TypeError, ValueError):
            volume = 0.8
        if hasattr(player, "set_volume"):
            player.set_volume(volume)
        if hasattr(player, "set_device"):
            try:
                import audio_out

                index, name, found = audio_out.resolve_device(
                    str(config.get("crew_chief_output_device_name") or ""),
                    config.get("crew_chief_output_device", -1),
                )
                player.set_device(index)
                wanted = str(config.get("crew_chief_output_device_name") or "").strip()
                self.device_note = (
                    "" if found else f"Sound device “{wanted or 'saved device'}” is not connected — using the Windows default."
                )
            except Exception as exc:  # noqa: BLE001
                self.device_note = f"Sound output unavailable: {exc}"

    # -- state --------------------------------------------------------------

    def _reset_state(self) -> None:
        self._step_i = 0
        self._beat_i = 0
        self._finished = False
        self._requested = False
        self._true_since: float | None = None
        self._calls: list[_CallState] = []
        self._last_said: list[Any] = []
        self._last_standby_at = -1e9
        self._last_standby_for: Beat | None = None
        self._last_outside_at = -1e9
        self._intercom_was_live = False
        self._progressed = False
        self._session = self._link_session()
        self._enter_beat()

    def reset(self, reason: str = "reset") -> None:
        """Back to the comms check."""
        with self._lock:
            if self.player is not None:
                try:
                    self.player.stop()
                except Exception:  # noqa: BLE001
                    pass
            self._reset_state()
            self._heard = ""
            self._heard_result = ""
            self._said = ""
            self._note(f"— {reason} —")

    def _link_session(self) -> int:
        try:
            return int(getattr(self.link, "session", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _get(self, arg: int) -> float | None:
        link = self.link
        if link is None:
            return None
        return link.arg(arg)

    def _in_jet(self) -> bool:
        return bool(self.link is not None and getattr(self.link, "in_jet", False))

    def _airborne(self) -> bool:
        return bool(self.link is not None and getattr(self.link, "airborne", False))

    def _engine_running(self) -> bool:
        cond = self.script.engine_running
        return bool(cond and cond.test(self._get))

    def _intercom_live(self) -> bool:
        """The jet has power for the intercom, so pilot and chief can talk."""
        cond = self.script.intercom_needs
        return cond is None or cond.test(self._get)

    def _intercom_missing(self) -> list[str]:
        cond = self.script.intercom_needs
        return cond.missing(self._get) if cond is not None else []

    @property
    def _step(self) -> Step:
        return self.script.steps[self._step_i]

    @property
    def _beat(self) -> Beat:
        return self._step.beats[self._beat_i]

    def _enter_beat(self) -> None:
        self._requested = False
        self._true_since = None
        beat = self._beat
        # A movement already held when the check opens is not a new movement.
        self._calls = [_CallState(armed=not c.when.test(self._get)) for c in beat.calls]

    def _goto(self, step_i: int, beat_i: int) -> None:
        self._step_i = step_i
        self._beat_i = beat_i
        self._finished = False
        self._enter_beat()

    def _advance(self) -> None:
        """Move to the next beat, stepping over checks that do not apply."""
        steps = self.script.steps
        step_i, beat_i = self._step_i, self._beat_i + 1
        while True:
            if beat_i < len(steps[step_i].beats):
                break
            step_i, beat_i = step_i + 1, 0
            if step_i >= len(steps):
                self._finished = True
                self._requested = False
                self._calls = []
                return
            skip = steps[step_i].skip_when
            if skip is not None and skip.test(self._get):
                self._note(f"{steps[step_i].title}: not needed")
                beat_i = len(steps[step_i].beats)
        self._step_i, self._beat_i = step_i, beat_i
        self._enter_beat()

    # -- speaking -----------------------------------------------------------

    def _pick(self, pool_name: str) -> str | None:
        node: Any = self.script.pools.get(pool_name)
        while isinstance(node, dict):
            if "off" in node or "running" in node:
                key = "running" if self._engine_running() else "off"
                node = node.get(key) or node.get("off") or node.get("running")
            elif ADDRESS_SIR in node or ADDRESS_MAAM in node:
                node = node.get(self.address) or node.get(ADDRESS_SIR) or node.get(ADDRESS_MAAM)
            else:
                return None
        clips = [str(c) for c in node or []]
        if not clips:
            return None
        last = self._last_pick.get(pool_name)
        choices = [c for c in clips if c != last] or clips
        pick = self._rng.choice(choices)
        self._last_pick[pool_name] = pick
        return pick

    def _resolve(self, items: list[Any]) -> list[Any]:
        """Script play list -> clip names and pauses, pools picked."""
        out: list[Any] = []
        for item in items:
            if isinstance(item, float):
                out.append(item)
            elif item.startswith("@"):
                pick = self._pick(item[1:])
                if pick:
                    out.append(pick)
            else:
                out.append(item)
        return out

    def _speak(
        self, items: list[Any], *, remember: bool = True, outside: bool = False
    ) -> list[str]:
        """
        Queue clips on the player. Returns the clip names spoken.

        `outside` plays them as a voice from the ramp instead of the headset.
        """
        resolved = self._resolve(items)
        spoken: list[str] = []
        player = self.player
        for item in resolved:
            if isinstance(item, float):
                if player is not None:
                    player.pause(item)
                continue
            path = find_clip(item, self.sounds_dir)
            if path is None:
                _diag("warn", "crew chief clip missing", clip=item)
                continue
            spoken.append(item)
            if player is not None:
                if outside:
                    player.play(path, outside=True)
                else:
                    player.play(path)
        if spoken:
            self._said = " ".join(self.captions.get(c, c) for c in spoken)
            who = "Chief, from outside the jet" if outside else "Chief"
            self._note(f"{who}: {self._said}")
            if remember:
                self._last_said = resolved
        return spoken

    def _shout(self, now: float) -> list[str]:
        """
        Call up to the cockpit from the ramp, because the intercom is dead.

        Plays only if a clip for it has been recorded; otherwise the chief
        just stands there. Never repeated back to back.
        """
        if now - self._last_outside_at < OUTSIDE_REPEAT_S:
            return []
        shouted: list[str] = []
        for item in self._resolve(self.script.outside):
            if isinstance(item, float):
                continue
            path = find_clip(item, self.sounds_dir)
            if path is None:
                continue
            shouted.append(item)
            if self.player is not None:
                self.player.play(path, outside=True)
        if shouted:
            self._last_outside_at = now
            self._said = " ".join(self.captions.get(c, c) for c in shouted)
            self._note(f"Chief, from outside the jet: {self._said}")
        return shouted

    def _note(self, line: str, *, log: str | None = None) -> None:
        """Add a line to the Fly history. `log` is what the app log gets instead."""
        self._history.append(line)
        _diag("info", "crew chief", line=line if log is None else log)

    # -- the pilot speaks ---------------------------------------------------

    def hear(self, text: str) -> dict[str, Any]:
        """
        Handle something the pilot said on the intercom.

        Returns {"text", "result", "detail"} where result is one of
        off, no_jet, airborne, no_power, empty, unplugged, answered, standby,
        noted, say_again, ground_sent, ground_failed.
        """
        with self._lock:
            heard = str(text or "").strip()
            self._heard_raw = heard
            result, detail = self._hear(heard)
            self._heard = heard
            self._heard_result = detail
            if heard:
                # The app log never holds what the pilot said, only what came of it.
                self._note(f"Pilot: {heard}  [{detail}]", log=f"Pilot call  [{detail}]")
            return {"text": heard, "result": result, "detail": detail}

    def _hear(self, heard: str) -> tuple[str, str]:
        if not self.enabled:
            return "off", "crew chief is off"
        tokens = self.script.tokens(heard)
        if not tokens:
            return "empty", "nothing heard"
        self._sync_session()
        if not self._in_jet():
            return "no_jet", "the chief only answers when you are in the F-16C"
        if self._airborne():
            return "airborne", "the chief stays quiet once the jet is airborne"
        now = self._clock()
        if not self._intercom_live():
            # He is standing at the jet, so a call for chocks or ground power
            # reaches him without the headset.
            shouted = self._match_ground(tokens, outside_only=True)
            if shouted is not None:
                return self._ground(shouted)
            # He cannot hear anything else, so nothing is answered and nothing
            # is held for later. The most he does is shout up from the ramp.
            self._requested = False
            self._shout(now)
            missing = ", ".join(self._intercom_missing()) or "battery on"
            return "no_power", f"the intercom is dead until the battery is on: {missing}"
        target = self._match(tokens)
        if target is None:
            if self._finished:
                return "unplugged", "the chief has unplugged"
            self._speak(self.script.say_again, remember=False)
            return "say_again", "not understood"
        kind, step_i, beat_i, beat = target
        if kind == "anytime":
            return self._anytime(beat, now)
        return self._request(step_i, beat_i, now)

    def _match(self, tokens: list[str]) -> tuple[str, int, int, Beat] | None:
        """
        Which beat did the pilot mean?

        The check in progress is preferred, then the rest of the launch (the
        pilot may run the checks in his own order or go back to one), then
        the things that can be said at any time. Within a group the longest
        matching phrase wins.

        A ground request comes before all of that. It names its own thing
        word for word (chocks, ground power), so it is never part of a check:
        "disconnect ground power" must not open the trim check on the
        strength of "disconnect".
        """
        ground = self._match_ground(tokens)
        if ground is not None:
            return "anytime", -1, -1, ground
        steps = self.script.steps
        cur_s, cur_b = self._step_i, self._beat_i
        best: tuple[int, int, str, int, int, Beat] | None = None

        def consider(
            tier: int, kind: str, s: int, b: int, beat: Beat, *, exact_only: bool = False
        ) -> None:
            nonlocal best
            score = beat_score(tokens, beat, exact_only=exact_only)
            if not score:
                return
            key = (tier, -score)
            if best is None or key < (best[0], best[1]):
                best = (tier, -score, kind, s, b, beat)

        if self._finished:
            # He has unplugged. Only a fresh comms check brings him back on
            # the headset (he is still at the jet for the ground crew, above).
            for b, beat in enumerate(steps[0].beats):
                if beat.spoken:
                    consider(1, "step", 0, b, beat)
            return None if best is None else (best[2], best[3], best[4], best[5])

        # Ground requests were dealt with above: one that was ambiguous must
        # not slip through here as an ordinary phrase.
        anytime = [b for b in self.script.anytime if b.action != ACTION_GROUND]
        # "Chief." and nothing else is a call for attention wherever we are.
        for beat in anytime:
            consider(0, "anytime", -1, -1, beat, exact_only=True)
        for s, step in enumerate(steps):
            for b, beat in enumerate(step.beats):
                if not beat.spoken:
                    continue
                if s == cur_s and b >= cur_b:
                    tier = 1  # what is left of the check in progress
                elif s > cur_s:
                    tier = 10 + (s - cur_s)  # the nearest later check first
                elif s == cur_s:
                    tier = 500  # said again: repeat that part of this check
                else:
                    tier = 500 + (cur_s - s)  # going back to an earlier check
                consider(tier, "step", s, b, beat)
        for beat in anytime:
            consider(1000, "anytime", -1, -1, beat)
        if best is None:
            return None
        return best[2], best[3], best[4], best[5]

    def _match_ground(self, tokens: list[str], *, outside_only: bool = False) -> Beat | None:
        """
        The ground crew request in these words, if there is exactly one.

        Words that fit two different requests equally well ("pull the chocks,
        no, place the chocks") are not acted on; the pilot is asked to say
        again rather than have the wrong thing done.
        `outside_only` keeps to the requests he can hear without the intercom.
        """
        best: Beat | None = None
        best_score = 0
        tied = False
        for beat in self.script.anytime:
            if beat.action != ACTION_GROUND or (outside_only and not beat.outside_ok):
                continue
            score = beat_score(tokens, beat)
            if not score:
                continue
            if score > best_score:
                best, best_score, tied = beat, score, False
            elif score == best_score and best is not None and beat.command != best.command:
                tied = True
        return None if tied else best

    # -- DCS ground crew ----------------------------------------------------

    def _tanker_target(self) -> tuple[str, float | None]:
        """Callsign and frequency for a tanker radio call.

        A number the pilot said wins ("Texaco 2"). Otherwise the tanker
        PitBoss already assigned. A brand with no number is not enough when
        more than one tanker could answer.
        """
        assigned = ""
        freq: float | None = None
        if self.tanker_lookup is not None:
            try:
                assigned, freq = self.tanker_lookup()
            except Exception:  # noqa: BLE001
                assigned, freq = "", None
        named = ""
        try:
            import tanker as tanker_mod

            named = tanker_mod.extract_tanker_name(self._heard_raw) or ""
        except Exception:  # noqa: BLE001
            named = ""
        if named and any(ch.isdigit() for ch in named):
            return named, freq
        if assigned:
            return str(assigned), freq
        return named, freq

    def _ground(self, beat: Beat) -> tuple[str, str]:
        """
        Pass a request on to DCS's ground crew.

        Returns at once; the answer from DCS is handled on the next tick
        (_drain_ground), where the chief acknowledges or the Fly tab says why not.
        """
        label = beat.title or beat.id
        if not self.ground_enabled or self.ground is None:
            why = "the DCS ground crew link is off (Setup → Controls)"
            self._ground_result(False, f"{label}: {why}")
            return "ground_failed", self._ground_note
        replies = self._ground_replies
        callsign = ""
        freq_mhz = None
        if beat.command in ground_crew_link.TANKER_VERBS:
            callsign, freq_mhz = self._tanker_target()
            if not ground_crew_link.tanker_token(callsign):
                why = "name the tanker, or get a tanker assigned first"
                self._ground_result(False, f"{label}: {why}")
                return "ground_failed", self._ground_note
        try:
            self.ground.send(
                beat.command,
                lambda reply, beat=beat: replies.put((beat, reply)),
                mute=self.mute_dcs_voice,
                callsign=callsign or None,
                freq_mhz=freq_mhz,
            )
        except Exception as exc:  # noqa: BLE001
            self._ground_result(False, f"{label}: could not reach DCS ({type(exc).__name__}: {exc})")
            return "ground_failed", self._ground_note
        self._ground_pending += 1
        return "ground_sent", f"{label}: asked the DCS ground crew"

    def _ground_result(self, ok: bool, note: str) -> None:
        self._ground_ok = ok
        self._ground_note = note
        self._ground_at = self._clock()

    def _drain_ground(self) -> None:
        """Act on the answers DCS has sent back since the last tick."""
        while True:
            try:
                beat, reply = self._ground_replies.get_nowait()
            except queue.Empty:
                return
            self._ground_pending = max(0, self._ground_pending - 1)
            label = beat.title or beat.id
            if getattr(reply, "ok", False):
                who = "the tanker" if beat.command in ground_crew_link.TANKER_VERBS else "the DCS ground crew"
                self._ground_result(True, f"{label}: passed to {who}")
                self._note(f"Ground crew: {label}", log=f"Ground crew {beat.command}: ok")
                # Unplugged or no battery: he answers from the ramp, not the headset.
                outside = self._finished or not self._intercom_live()
                self._speak(beat.play, remember=False, outside=outside)
                continue
            reason = str(getattr(reply, "reason", "") or "failed")
            text = str(getattr(reply, "text", "") or reason)
            detail = str(getattr(reply, "detail", "") or "")
            if detail and reason == "blocked":
                text = f"{text} ({detail})"
            self._ground_result(False, f"{label}: {text}")
            self._note(
                f"Ground crew: {label} — not done. {text}",
                log=f"Ground crew {beat.command}: {reason}",
            )

    def ground_command(self, verb: str) -> dict[str, Any]:
        """
        A ground crew request from a button (Fly tab, /crewchief/ground).

        Same path as asking for it on the intercom, without the speech.
        Returns {"ok", "result", "detail"}.
        """
        with self._lock:
            wanted = str(verb or "").strip().casefold()
            if not self.enabled:
                return {"ok": False, "result": "off", "detail": "crew chief is off"}
            beat = next(
                (
                    b
                    for b in self.script.anytime
                    if b.action == ACTION_GROUND and b.command == wanted
                ),
                None,
            )
            if beat is None:
                known = ", ".join(self.ground_commands())
                return {
                    "ok": False,
                    "result": "ground_failed",
                    "detail": f"unknown request {wanted!r} (known: {known})",
                }
            result, detail = self._ground(beat)
            self._note(f"Button: {beat.title or beat.id}  [{detail}]")
            return {"ok": result == "ground_sent", "result": result, "detail": detail}

    def ground_commands(self) -> list[str]:
        """Requests the script can pass to the DCS ground crew."""
        out: list[str] = []
        for beat in self.script.anytime:
            if beat.action == ACTION_GROUND and beat.command not in out:
                out.append(beat.command)
        return out

    def _anytime(self, beat: Beat, now: float) -> tuple[str, str]:
        label = beat.title or beat.id
        if beat.action == ACTION_GROUND:
            return self._ground(beat)
        if beat.action == "repeat":
            if self._last_said:
                self._speak(list(self._last_said), remember=False)
                return "answered", "say again"
            self._speak(self.script.say_again, remember=False)
            return "say_again", "nothing to repeat"
        if beat.action == "skip":
            done = self._skip()
            return "answered", f"skipped {done}" if done else "nothing to skip"
        if beat.action == "disregard":
            self._requested = False
            self._speak(beat.play, remember=False)
            return "answered", label
        if beat.needs is not None and not beat.needs.test(self._get):
            missing = beat.needs.missing(self._get)
            self._standby(now, beat)
            return "standby", "waiting for " + ", ".join(missing) if missing else "standby"
        if beat.play:
            self._speak(beat.play, remember=False)
            return "answered", label
        return "noted", label

    def _standby(self, now: float, beat: Beat) -> None:
        """Say standby — once per request, not every time the pilot asks again."""
        same = self._last_standby_for is beat
        if same and now - self._last_standby_at < STANDBY_REPEAT_S:
            return
        self._last_standby_at = now
        self._last_standby_for = beat
        self._speak(self.script.standby, remember=False)

    def _request(self, step_i: int, beat_i: int, now: float) -> tuple[str, str]:
        if (step_i, beat_i) != (self._step_i, self._beat_i) or self._finished:
            self._goto(step_i, beat_i)
        step, beat = self._step, self._beat
        gate = beat.gate
        if gate is None or gate.test(self._get):
            self._fire(beat)
            return "answered", step.title
        self._requested = True
        missing = gate.missing(self._get)
        self._standby(now, beat)
        detail = f"{step.title}: waiting for " + ", ".join(missing) if missing else f"{step.title}: standby"
        return "standby", detail

    def _fire(self, beat: Beat) -> None:
        """The beat happened: answer and move on."""
        play = list(beat.play)
        if self._requested and play and self.script.standby and play[0] == self.script.standby[0]:
            # He already said standby while he was waiting; do not say it twice.
            play = play[1:]
            while play and isinstance(play[0], float):
                play = play[1:]
        self._progressed = True
        self._speak(play)
        if beat.finish:
            self._finished = True
            self._requested = False
            self._calls = []
            self._note("— cleared off —")
            return
        self._advance()

    def _skip(self) -> str:
        if self._finished:
            return ""
        skipped = self._beat.hint or self._beat.example or self._beat.id
        title = self._step.title
        self._progressed = True
        self._advance()
        self._speak(self.script.skip_ack, remember=False)
        self._note(f"skipped: {title} — {skipped}")
        return title

    def skip(self) -> str:
        """Move past whatever the chief is waiting for. Returns the check's title."""
        with self._lock:
            if not self.enabled:
                return ""
            if self._in_jet() and not self._intercom_live():
                return ""
            return self._skip()

    # -- the cockpit moves --------------------------------------------------

    def on_cockpit(self, changes: dict[int, float] | None = None) -> None:
        """Cockpit arguments changed (called on the feed thread)."""
        self.tick()

    def tick(self, now: float | None = None) -> None:
        """Evaluate the current beat against the cockpit."""
        with self._lock:
            if not self.enabled:
                return
            when = self._clock() if now is None else now
            self._sync_session()
            self._set_gain()
            self._drain_ground()
            if not self._in_jet():
                return
            if self._airborne():
                return
            reset = self.script.reset_when
            if reset is not None and self._progressed and reset.test(self._get):
                self._reset_state()
                self._note("— jet shut down: ready for the next launch —")
                return
            if not self._intercom_live():
                if self._intercom_was_live:
                    # Battery switched off mid-sentence: the headset goes quiet.
                    self._intercom_was_live = False
                    self._requested = False
                    if self.player is not None:
                        try:
                            self.player.stop()
                        except Exception:  # noqa: BLE001
                            pass
                    self._note("— intercom power lost —")
                return
            self._intercom_was_live = True
            if self._finished:
                return
            # A beat that fires may leave the next one ready too (its 'when'
            # holds with no hold time). Bounded so a script cannot spin.
            for _ in range(8):
                if self._finished or not self._evaluate(when):
                    break

    def _sync_session(self) -> None:
        session = self._link_session()
        if session != self._session:
            # New mission or a different airframe: start over.
            self._reset_state()
            self._note("— new flight —")

    def _set_gain(self) -> None:
        player = self.player
        if player is None:
            return
        gain = 1.0
        arg = self.script.intercom_arg
        if arg is not None and self._in_jet():
            knob = self._get(arg)
            if knob is not None:
                gain = max(0.0, min(1.0, float(knob)))
        try:
            player.gain = gain
        except Exception:  # noqa: BLE001
            pass

    def _evaluate(self, now: float) -> bool:
        """One pass over the current beat. True if it fired."""
        beat = self._beat
        if beat.calls:
            return self._evaluate_calls(beat)
        if beat.when is not None:
            if not beat.when.test(self._get):
                self._true_since = None
                return False
            if self._true_since is None:
                self._true_since = now
            if now - self._true_since < beat.hold:
                return False
            self._fire(beat)
            return True
        if self._requested and (beat.needs is None or beat.needs.test(self._get)):
            self._fire(beat)
            return True
        return False

    def _evaluate_calls(self, beat: Beat) -> bool:
        for call, state in zip(beat.calls, self._calls):
            if state.stage == 1:
                if call.then_when is not None and call.then_when.test(self._get):
                    self._speak(call.then_play, remember=False)
                    state.stage = 0
                    state.armed = False
                continue
            seen = call.when.test(self._get)
            if not state.armed:
                state.armed = not seen
                continue
            if not seen:
                continue
            self._progressed = True
            self._speak(call.play, remember=False)
            state.count += 1
            state.armed = False
            if call.then_when is not None:
                state.stage = 1
        if self._calls and all(s.done for s in self._calls):
            self._fire(beat)
            return True
        return False

    # -- reporting ----------------------------------------------------------

    def prompt(self) -> str:
        """Whisper prompt that biases transcription towards intercom calls."""
        return self.script.whisper_prompt

    def test_sound(self) -> bool:
        """Play one of the chief's lines on the chosen device (Setup test button)."""
        with self._lock:
            player = self.player
            if player is not None:
                player.gain = 1.0
            return bool(self._speak(self.script.test_clip, remember=False))

    def _next_spoken(self) -> Beat | None:
        steps = self.script.steps
        for s in range(self._step_i, len(steps)):
            start = self._beat_i + 1 if s == self._step_i else 0
            for beat in steps[s].beats[start:]:
                if beat.spoken:
                    return beat
        return None

    def status(self) -> dict[str, Any]:
        """Everything the Fly tab and /crewchief/status show."""
        with self._lock:
            link = self.link
            feed = link.describe() if link is not None and hasattr(link, "describe") else ""
            out: dict[str, Any] = {
                "enabled": self.enabled,
                "feed": feed,
                "address": self.address,
                "heard": self._heard,
                "heard_result": self._heard_result,
                "said": self._said,
                "history": list(self._history)[-12:],
                "device_note": self.device_note,
                "audio_error": str(getattr(self.player, "last_error", "") or ""),
                "step_count": len(self.script.steps),
                "step_index": self._step_i,
                "step_id": "",
                "step_title": "",
                "beat_id": "",
                "prompt": "",
                "waiting": [],
                "calls": [],
                "next_say": "",
                "knob": None,
                "muted": False,
                # The link to DCS's ground crew: last outcome, and requests in flight.
                "ground": {
                    "enabled": self.ground_enabled,
                    "ok": self._ground_ok,
                    "note": self._ground_note,
                    # Seconds since that outcome (None before the first request).
                    "age": round(self._clock() - self._ground_at, 1) if self._ground_note else None,
                    "pending": self._ground_pending,
                    "commands": self.ground_commands(),
                },
            }
            if not self.enabled:
                out["state"] = STATE_OFF
                out["state_text"] = "Crew chief is off."
                return out
            if not self._in_jet():
                fresh = bool(link is not None and getattr(link, "fresh", False))
                unit = str(getattr(link, "unit", "") or "")
                if fresh and unit:
                    out["state"] = STATE_OTHER_AIRCRAFT
                    out["state_text"] = f"You are in {unit}. The crew chief works the F-16C only."
                elif fresh:
                    out["state"] = STATE_NO_FEED
                    out["state_text"] = "DCS is running. Waiting for you to take an F-16C."
                else:
                    out["state"] = STATE_NO_FEED
                    out["state_text"] = (
                        "No cockpit data from DCS. Install the DCS export "
                        "(Setup → Controls), then restart DCS."
                    )
                return out
            arg = self.script.intercom_arg
            if arg is not None:
                knob = self._get(arg)
                out["knob"] = knob
                out["muted"] = knob is not None and knob < KNOB_QUIET
            if not self._intercom_live():
                out["state"] = STATE_NO_POWER
                out["state_text"] = "Intercom dead — battery off"
                out["prompt"] = "Turn the battery on. The chief cannot hear you on the intercom until then."
                if self.ground_enabled:
                    out["prompt"] += (
                        " Chocks, ground power, rearm and repair still reach him from the ramp."
                    )
                out["waiting"] = self._intercom_missing()
                out["muted"] = False
                if not self._finished:
                    # Where the launch will pick up once the power is back.
                    out["step_id"] = self._step.id
                    out["step_title"] = self._step.title
                    out["beat_id"] = self._beat.id
                return out
            if self._finished:
                out["state"] = STATE_DONE
                out["state_text"] = "The chief is clear of the jet."
                out["prompt"] = "Launch complete. A comms check or Reset starts again."
                first = self.script.steps[0].beats[0]
                out["next_say"] = first.example
                return out
            step, beat = self._step, self._beat
            out["state"] = STATE_READY
            out["state_text"] = f"{step.title} ({self._step_i + 1} of {len(self.script.steps)})"
            out["step_id"] = step.id
            out["step_title"] = step.title
            out["beat_id"] = beat.id
            gate = beat.gate
            if beat.calls:
                out["prompt"] = beat.hint
                out["calls"] = [
                    {"label": c.label, "done": s.done, "count": s.count}
                    for c, s in zip(beat.calls, self._calls)
                ]
            elif beat.spoken and beat.when is None:
                if beat.example:
                    say = f"Say: “{beat.example}”"
                    out["prompt"] = f"{beat.hint}  {say}" if beat.hint else say
                else:
                    out["prompt"] = beat.hint
                if self._requested and gate is not None:
                    out["waiting"] = gate.missing(self._get)
            else:
                out["prompt"] = beat.hint
                if gate is not None:
                    out["waiting"] = gate.missing(self._get)
            if beat.spoken:
                out["next_say"] = beat.example
            else:
                nxt = self._next_spoken()
                if nxt is not None:
                    out["next_say"] = nxt.example
            return out


def _diag(level: str, message: str, **fields: Any) -> None:
    try:
        import app_diag

        getattr(app_diag, level)(app_diag.CAT_VOICE, message, **fields)
    except Exception:  # noqa: BLE001
        pass
