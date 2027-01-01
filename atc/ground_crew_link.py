#!/usr/bin/env python3
"""
PitBoss -> DCS ground crew bridge (the PitBoss end).

The crew chief uses this to pass a request on to DCS's own ground crew: wheel
chocks, ground power, the Rearm & Refuel window, a repair. It sends one word
over loopback UDP to dcs/ATC-GroundCrewHook.lua, which runs inside the pilot's
own DCS client and does what the radio menu (\\ -> Ground Crew) would do.

Nothing leaves this PC: both ends are on 127.0.0.1, and the hook refuses any
word it does not know.

    request   PB1 <id> <verb>
              PB1 <id> <verb> mute     hide the DCS pilot line for this request
    reply     {"pb":1,"id":<id>,"verb":..,"ok":true|false,"reason":..,"detail":..}

Try it from a terminal while sitting in the jet:

    py -3 ground_crew_link.py ping
    py -3 ground_crew_link.py chocks_on
    py -3 ground_crew_link.py ping --json
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import socket
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

HOST = "127.0.0.1"
PORT = 8769
# The radio menu block listens here. A multiplayer client cannot reach the
# menu through the Saved Games hook, so a blocked or silent hook is retried
# on this port.
PANEL_PORT = 8770
MAGIC = "PB1"
TIMEOUT_S = 0.8

# Every word the hook understands. Keep in step with GC.VERBS in the Lua.
VERBS = (
    "ping",
    "chocks_on",
    "chocks_off",
    "power_on",
    "power_off",
    "rearm",
    "repair",
    "tanker_rejoin",
    "tanker_precontact",
    "tanker_abort",
)
# Tanker radio-menu calls. A callsign picks the tanker when several share a frequency.
# With no callsign, DCS uses the tanker only when exactly one is present.
TANKER_VERBS = ("tanker_rejoin", "tanker_precontact", "tanker_abort")
# The ones that ask DCS for something.
COMMANDS = tuple(v for v in VERBS if v != "ping")

LABELS = {
    "ping": "link check",
    "chocks_on": "place the wheel chocks",
    "chocks_off": "remove the wheel chocks",
    "power_on": "ground power on",
    "power_off": "ground power off",
    "rearm": "open the Rearm & Refuel window",
    "repair": "request repair",
    "tanker_rejoin": "request rejoin for refueling",
    "tanker_precontact": "ready pre-contact",
    "tanker_abort": "abort refueling",
}


def tanker_token(callsign: str | None) -> str:
    """'TEXACO 1' / 'Texaco1' → 'TEXACO1'. Empty when nothing usable was named."""
    return re.sub(r"[^A-Z0-9]+", "", str(callsign or "").upper())[:16]

REASON_NO_ANSWER = "no_answer"
REASON_BLOCKED = "blocked"

# What each refusal means to the pilot. {unit} and {detail} are filled in.
REASON_TEXT = {
    REASON_NO_ANSWER: (
        "DCS did not answer. Run Install DCS export… (Setup → Controls), "
        "restart DCS and be in a mission."
    ),
    REASON_BLOCKED: (
        "DCS did not let the hook reach the radio menu. On a multiplayer client, "
        "Install DCS export… and allow the radio menu block, then restart DCS."
    ),
    "no_jet": "You are not in an aircraft.",
    "wrong_unit": "You are in {unit}. The ground crew bridge works the F-16C only.",
    "no_panel": "DCS's radio menu was not found, so the request could not be passed on.",
    "no_comm": "The jet's radio menu is not ready yet. Try again in a moment.",
    "airborne": "You are airborne. The ground crew is on the ground.",
    "no_message": "This DCS version does not have that radio request.",
    "no_api": "This DCS version does not expose that radio request.",
    "no_target": "Name the tanker. Several tankers can share a frequency.",
    "no_tanker": "That tanker was not found on the radio menu.",
    "no_radio": "The radio could not be set to that tanker. Tune the tanker frequency and try again.",
    "ambiguous": "More than one tanker matches. Say the tanker callsign.",
    "error": "DCS raised an error: {detail}",
    "unknown_verb": (
        "The DCS script is older than PitBoss. Run Install DCS export… again "
        "and restart DCS."
    ),
    "bad_verb": "PitBoss has no such ground crew request.",
    "bad_reply": "DCS sent an answer PitBoss could not read.",
    "socket": "PitBoss could not open a local socket: {detail}",
}


@dataclass
class Reply:
    """What came back from the hook (or why nothing did)."""

    verb: str = ""
    ok: bool = False
    reason: str = ""
    detail: str = ""
    unit: str = ""
    state: str = ""
    ready: bool = False
    version: int = 0
    probe: dict[str, str] = field(default_factory=dict)
    elapsed: float = 0.0

    @property
    def answered(self) -> bool:
        """The hook is installed and running, whatever it said."""
        return self.reason not in (REASON_NO_ANSWER, "socket", "bad_verb")

    @property
    def text(self) -> str:
        """One line for the pilot."""
        if self.verb == "ping":
            if self.ready:
                return (
                    f"Connected — DCS is in {self.unit or 'the jet'} and the radio menu "
                    f"was found in the “{self.state}” state."
                )
            if self.ok and not self.reason:
                return "Connected."
        elif self.ok:
            who = f" ({self.detail})" if self.verb in TANKER_VERBS and self.detail else ""
            if self.verb in TANKER_VERBS:
                return f"Passed to the tanker: {LABELS.get(self.verb, self.verb)}{who}."
            return f"Passed to the DCS ground crew: {LABELS.get(self.verb, self.verb)}."
        template = REASON_TEXT.get(self.reason) or f"DCS refused: {self.reason or 'unknown reason'}."
        return template.format(unit=self.unit or "another aircraft", detail=self.detail or "no detail")

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["text"] = self.text
        out["answered"] = self.answered
        return out


class GroundCrewLink:
    """Sends a verb to the DCS hook and waits briefly for its answer."""

    def __init__(
        self,
        host: str = HOST,
        port: int = PORT,
        timeout: float = TIMEOUT_S,
        panel_port: int | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        # Tests pass their own hook port. Only the real hook port also asks
        # the radio menu block, and only after the hook cannot do the job.
        if panel_port is None and self.port == PORT:
            self.panel_port = PANEL_PORT
        else:
            self.panel_port = int(panel_port) if panel_port else 0
        self._ids = itertools.count((os.getpid() * 1000 + int(time.time())) % 900_000 + 1)
        self._lock = threading.Lock()
        self.last: Reply | None = None

    def _next_id(self) -> int:
        with self._lock:
            return next(self._ids) % 999_999_999 or 1

    def request(
        self,
        verb: str,
        *,
        timeout: float | None = None,
        mute: bool = False,
        callsign: str | None = None,
        freq_mhz: float | None = None,
    ) -> Reply:
        """Send `verb` and wait for the answer. Blocks for at most `timeout`."""
        verb = str(verb or "").strip().casefold()
        if verb not in VERBS:
            return self._keep(Reply(verb=verb, reason="bad_verb"))
        token = tanker_token(callsign)
        wait = self.timeout if timeout is None else float(timeout)
        ident = self._next_id()
        started = time.monotonic()
        packet = f"{MAGIC} {ident} {verb}"
        if mute and verb != "ping":
            packet += " mute"
        if verb in TANKER_VERBS and token:
            packet += f" cs={token}"
            try:
                mhz = float(freq_mhz) if freq_mhz is not None else 0.0
            except (TypeError, ValueError):
                mhz = 0.0
            if mhz > 0:
                packet += f" mhz={mhz:.3f}"
        reply = self._ask(self.port, packet, verb, ident, wait)
        if (
            self.panel_port
            and reply.reason in (REASON_BLOCKED, REASON_NO_ANSWER, "no_panel")
        ):
            panel = self._ask(self.panel_port, packet, verb, ident, wait)
            if panel.answered:
                reply = panel
            elif reply.reason == REASON_BLOCKED:
                extra = "radio menu block: no answer"
                reply.detail = (reply.detail + " | " + extra) if reply.detail else extra
        reply.elapsed = round(time.monotonic() - started, 3)
        return self._keep(reply)

    def _ask(self, port: int, packet: str, verb: str, ident: int, wait: float) -> Reply:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except OSError as exc:
            return Reply(verb=verb, reason="socket", detail=str(exc))
        try:
            sock.bind((self.host, 0))
            sock.sendto(packet.encode("ascii"), (self.host, port))
            return self._await(sock, verb, ident, time.monotonic() + wait, port)
        except OSError as exc:
            return Reply(verb=verb, reason="socket", detail=str(exc))
        finally:
            sock.close()

    def _await(
        self, sock: socket.socket, verb: str, ident: int, deadline: float, port: int
    ) -> Reply:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return Reply(verb=verb, reason=REASON_NO_ANSWER, detail="timed out")
            sock.settimeout(left)
            try:
                data, sender = sock.recvfrom(4096)
            except socket.timeout:
                return Reply(verb=verb, reason=REASON_NO_ANSWER, detail="timed out")
            except ConnectionError:
                # Windows reports "port unreachable" here: nothing is listening.
                return Reply(verb=verb, reason=REASON_NO_ANSWER, detail="nothing is listening")
            if sender[0] != self.host or sender[1] != port:
                continue  # not from the listener we asked
            reply = parse_reply(data, verb, ident)
            if reply is not None:
                return reply

    def _keep(self, reply: Reply) -> Reply:
        self.last = reply
        return reply

    def ping(self, *, timeout: float | None = None) -> Reply:
        return self.request("ping", timeout=timeout)

    def send(
        self,
        verb: str,
        on_reply: Callable[[Reply], None] | None = None,
        *,
        mute: bool = False,
        callsign: str | None = None,
        freq_mhz: float | None = None,
    ) -> threading.Thread:
        """
        Send `verb` without blocking the caller.

        `mute` asks DCS to hide the pilot's own radio line for this request.
        `on_reply` is called on a worker thread with the Reply, including the
        "no answer" one. It must not touch Tk.
        """

        def work() -> None:
            reply = self.request(verb, mute=mute, callsign=callsign, freq_mhz=freq_mhz)
            if on_reply is not None:
                try:
                    on_reply(reply)
                except Exception:  # noqa: BLE001
                    pass

        thread = threading.Thread(target=work, name="atc-ground-crew", daemon=True)
        thread.start()
        return thread


def parse_reply(data: bytes, verb: str, ident: int) -> Reply | None:
    """
    A hook datagram as a Reply, or None when it answers some other request.

    Anything that is not our JSON shape is a bad_reply rather than an error.
    """
    try:
        raw = json.loads(data.decode("utf-8", errors="replace"))
    except ValueError:
        return Reply(verb=verb, reason="bad_reply")
    if not isinstance(raw, dict) or raw.get("pb") != 1:
        return Reply(verb=verb, reason="bad_reply")
    if raw.get("id") != ident:
        return None
    probe = raw.get("probe")
    reply = Reply(
        verb=str(raw.get("verb") or verb),
        ok=raw.get("ok") is True,
        reason=str(raw.get("reason") or ""),
        detail=str(raw.get("detail") or ""),
        unit=str(raw.get("unit") or ""),
        state=str(raw.get("state") or ""),
        ready=raw.get("ready") is True,
        probe={str(k): str(v) for k, v in probe.items()} if isinstance(probe, dict) else {},
    )
    try:
        reply.version = int(raw.get("version") or 0)
    except (TypeError, ValueError):
        reply.version = 0
    if not reply.ok and not reply.reason:
        reply.reason = "bad_reply"
    return reply


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Send one request to the PitBoss ground crew hook in DCS."
    )
    parser.add_argument("verb", choices=VERBS, help="what to ask for ('ping' checks the link)")
    parser.add_argument("--port", type=int, default=PORT, help=f"hook port (default {PORT})")
    parser.add_argument("--timeout", type=float, default=1.5, help="seconds to wait for DCS")
    parser.add_argument("--json", action="store_true", help="print the raw answer as JSON")
    parser.add_argument(
        "--mute-pilot",
        action="store_true",
        help="hide the DCS pilot radio line for this request",
    )
    parser.add_argument("--callsign", default="", help="tanker callsign, required for a tanker request")
    parser.add_argument("--freq", type=float, default=0.0, help="tanker frequency in MHz, used only to break a tie")
    args = parser.parse_args(argv)
    try:
        # A redirected Windows console may not have every character we print.
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

    reply = GroundCrewLink(port=args.port, timeout=args.timeout).request(
        args.verb,
        mute=args.mute_pilot,
        callsign=args.callsign,
        freq_mhz=args.freq or None,
    )
    if args.json:
        print(json.dumps(reply.to_dict(), indent=2))
    else:
        print(reply.text)
        if reply.detail and reply.reason != "error":
            print(f"  detail: {reply.detail}")
        if reply.verb == "ping" and reply.answered:
            print(f"  aircraft: {reply.unit or '(none)'}   hook version: {reply.version}")
            for state, found in reply.probe.items():
                print(f"  state {state}: {found}")
    if reply.verb == "ping":
        return 0 if reply.ready else 2
    return 0 if reply.ok else 2


if __name__ == "__main__":
    sys.exit(main())
