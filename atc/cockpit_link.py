"""
Local cockpit feed for the virtual crew chief.

`dcs/ATC-CockpitExport.lua` runs inside the pilot's own DCS client and sends the
F-16C cockpit arguments the chief cares about (switches, lamps, gauges, stick,
rudder, brakes) and the height above the ground to 127.0.0.1 as small UDP JSON
packets: changed values at ~10 Hz plus a full keyframe once a second. This
module listens for them and keeps the latest value of every argument.

Nothing here talks to the DCS server, SRS, or the PitBoss Host. It is a
loopback socket on this PC only.

The feed can be recorded to a JSONL file and replayed later, so checklist
thresholds can be tuned and tested without DCS running.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

HOST = "127.0.0.1"
PORT = 8768  # must match CC.PORT in dcs/ATC-CockpitExport.lua
UNIT = "F-16C_50"

# The export sends a keyframe every second in the jet and a keepalive every
# 5 s otherwise, so a feed older than this has stopped.
STALE_S = 3.0
IDLE_STALE_S = 12.0

# What each exported argument is, for the live readout on the Fly tab. Kept in
# step with CC.ARGS in dcs/ATC-CockpitExport.lua (check_crew_chief.py compares
# the two lists).
ARG_LABELS: dict[int, str] = {
    510: "MAIN PWR switch",
    585: "FLCS PWR TEST switch",
    518: "FLCS RLY lamp",
    512: "MAIN GEN lamp",
    515: "STBY GEN lamp",
    556: "ENGINE FEED knob",
    693: "AIR SOURCE knob",
    600: "Canopy handle",
    607: "Canopy lock",
    357: "ANTI-SKID / PARK BRAKE",
    440: "INTERCOM knob",
    443: "HOT MIC CIPHER switch",
    95: "Engine RPM",
    94: "Nozzle position",
    446: "JFS RUN lamp",
    447: "JFS switch",
    528: "EPU switch",
    579: "EPU/GEN TEST switch",
    523: "EPU AIR lamp",
    524: "EPU HYDRAZN lamp",
    526: "EPU run lamp",
    727: "Oxygen diluter lever",
    449: "ENG CONT switch",
    635: "SEC caution lamp",
    117: "MASTER CAUTION lamp",
    363: "Speedbrake indicator",
    574: "FLCS BIT switch",
    570: "FLCS BIT RUN lamp",
    571: "FLCS BIT FAIL lamp",
    564: "TRIM/AP DISC switch",
    563: "Pitch trim",
    561: "Roll trim",
    565: "Yaw trim",
    736: "Stick pitch",
    737: "Stick roll",
    780: "Rudder",
    425: "MANUAL PITCH override",
    566: "DIGITAL BACKUP switch",
    131: "DBU ON lamp",
    555: "AIR REFUEL switch",
    113: "AR RDY lamp",
    115: "AR DISC lamp",
    356: "BRAKES channel switch",
    781: "Left toe brake",
    782: "Right toe brake",
}

ChangeCallback = Callable[[dict[int, float]], None]


class CockpitLink:
    """
    Latest cockpit argument values from the local DCS export.

    `start()` binds the loopback UDP port and reads on a daemon thread.
    Subscribers are called on that thread with the arguments that changed;
    they must not block.
    """

    def __init__(
        self,
        port: int = PORT,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.port = int(port)
        self._clock = clock
        self._lock = threading.Lock()
        self._args: dict[int, float] = {}
        self._agl: float | None = None
        self._unit = ""
        self._model_t = 0.0
        self._received_at: float | None = None
        self._packets = 0
        self._session = 0
        self._error = ""
        self._bound = False
        self._subscribers: list[ChangeCallback] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._record_file: Any = None
        self._record_path: Path | None = None

    # ---- lifecycle -------------------------------------------------------

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> bool:
        """Bind and listen. False (with `error` set) when the port is taken."""
        if self.running:
            return True
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # Deliberately no SO_REUSEADDR: on Windows that lets a second
            # listener share the port and silently take half the packets. A
            # second PitBoss should get a clear "port in use" instead.
            sock.bind((HOST, self.port))
            sock.settimeout(0.35)
        except OSError as exc:
            try:
                sock.close()
            except OSError:
                pass
            with self._lock:
                self._error = f"bind {self.port}: {exc}"
                self._bound = False
            _diag("error", "cockpit feed bind failed", port=self.port, error=str(exc))
            return False
        with self._lock:
            self._error = ""
            self._bound = True
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, args=(sock,), name="atc-cockpit-udp", daemon=True
        )
        self._thread.start()
        _diag("info", "cockpit feed listening", port=self.port)
        return True

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        self._thread = None
        self.stop_recording()
        with self._lock:
            self._bound = False

    def _run(self, sock: socket.socket) -> None:
        try:
            while not self._stop.is_set():
                try:
                    data, _addr = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError as exc:
                    with self._lock:
                        self._error = str(exc)
                    # Windows reports ICMP port-unreachable here; keep going.
                    time.sleep(0.05)
                    continue
                self.ingest(data)
        finally:
            try:
                sock.close()
            except OSError:
                pass

    # ---- ingest ----------------------------------------------------------

    def ingest(self, payload: bytes | str | dict[str, Any]) -> dict[int, float]:
        """
        Apply one export packet. Returns the arguments whose value changed.

        Public so a recording (or a test) can drive the link without a socket.
        """
        data = _decode(payload)
        if data is None:
            return {}
        unit = str(data.get("unit") or "")
        try:
            model_t = float(data.get("t") or 0.0)
        except (TypeError, ValueError):
            model_t = 0.0
        raw_args = data.get("a")
        incoming: dict[int, float] = {}
        if isinstance(raw_args, dict):
            for key, value in raw_args.items():
                try:
                    incoming[int(key)] = float(value)
                except (TypeError, ValueError):
                    continue

        changed: dict[int, float] = {}
        now = self._clock()
        with self._lock:
            # A new mission (model time restarts) or a different airframe is a
            # new session: the previous cockpit state no longer applies.
            restarted = unit == UNIT and model_t + 2.0 < self._model_t
            if unit != self._unit or restarted:
                self._session += 1
                self._args = {}
                self._agl = None
            self._unit = unit
            if "agl" in data:
                try:
                    self._agl = float(data.get("agl"))
                except (TypeError, ValueError):
                    pass
            self._model_t = model_t
            self._received_at = now
            self._packets += 1
            self._error = ""
            if unit == UNIT:
                for number, value in incoming.items():
                    if self._args.get(number) != value:
                        self._args[number] = value
                        changed[number] = value
            subscribers = list(self._subscribers)
            record = self._record_file
        if record is not None:
            self._write_record(now, data)
        if changed:
            for callback in subscribers:
                try:
                    callback(dict(changed))
                except Exception as exc:  # noqa: BLE001 — never kill the feed thread
                    _diag("warn", "cockpit subscriber failed", error=f"{type(exc).__name__}: {exc}")
        return changed

    # ---- state -----------------------------------------------------------

    def subscribe(self, callback: ChangeCallback) -> None:
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

    def unsubscribe(self, callback: ChangeCallback) -> None:
        with self._lock:
            try:
                self._subscribers.remove(callback)
            except ValueError:
                pass

    def arg(self, number: int, default: float | None = None) -> float | None:
        with self._lock:
            return self._args.get(int(number), default)

    def snapshot(self) -> dict[int, float]:
        with self._lock:
            return dict(self._args)

    @property
    def unit(self) -> str:
        with self._lock:
            return self._unit

    @property
    def session(self) -> int:
        """Increments whenever the airframe changes or a mission restarts."""
        with self._lock:
            return self._session

    @property
    def age_s(self) -> float | None:
        with self._lock:
            received = self._received_at
        if received is None:
            return None
        return max(0.0, self._clock() - received)

    @property
    def fresh(self) -> bool:
        """The export is alive (in any aircraft or in the menus)."""
        age = self.age_s
        if age is None:
            return False
        limit = STALE_S if self.unit == UNIT else IDLE_STALE_S
        return age <= limit

    @property
    def agl_m(self) -> float | None:
        """Height above the ground in metres, or None until the export sends it."""
        with self._lock:
            return self._agl

    @property
    def airborne(self) -> bool:
        """True once the jet is clearly off the ground."""
        height = self.agl_m
        return height is not None and height > 15.0

    @property
    def in_jet(self) -> bool:
        """Live feed from an F-16C with at least one keyframe received."""
        with self._lock:
            unit = self._unit
            have_args = bool(self._args)
        return unit == UNIT and have_args and self.fresh

    def status(self) -> dict[str, Any]:
        age = self.age_s
        with self._lock:
            out = {
                "port": self.port,
                "listening": self._bound,
                "error": self._error,
                "unit": self._unit,
                "packets": self._packets,
                "args": len(self._args),
                "session": self._session,
                "recording": str(self._record_path) if self._record_path else "",
            }
        out["age_s"] = age
        out["fresh"] = self.fresh
        out["in_jet"] = self.in_jet
        return out

    def describe(self) -> str:
        """One line for the Fly strip."""
        status = self.status()
        if status["error"] and not status["listening"]:
            return f"Cockpit feed unavailable ({status['error']})"
        if status["age_s"] is None:
            return "No cockpit feed — install the DCS export and start a mission"
        if not status["fresh"]:
            return f"Cockpit feed stopped {status['age_s']:.0f}s ago"
        if status["unit"] == UNIT:
            return f"Cockpit feed live · {status['args']} values"
        if status["unit"]:
            return f"In {status['unit']} — the crew chief only works the F-16C"
        return "DCS running — not in a jet yet"

    # ---- record / replay -------------------------------------------------

    @property
    def recording(self) -> bool:
        with self._lock:
            return self._record_file is not None

    def start_recording(self, path: Path | str | None = None) -> Path | None:
        """Append every packet to a JSONL file. Returns the path, or None on failure."""
        self.stop_recording()
        target = Path(path) if path else default_recording_path()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            handle = target.open("a", encoding="utf-8")
        except OSError as exc:
            with self._lock:
                self._error = f"record: {exc}"
            return None
        with self._lock:
            self._record_file = handle
            self._record_path = target
        _diag("info", "cockpit feed recording", path=str(target))
        return target

    def stop_recording(self) -> Path | None:
        with self._lock:
            handle = self._record_file
            path = self._record_path
            self._record_file = None
            self._record_path = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        return path

    def _write_record(self, now: float, data: dict[str, Any]) -> None:
        line = json.dumps({"at": round(now, 3), "p": data}, separators=(",", ":"))
        with self._lock:
            handle = self._record_file
            if handle is None:
                return
            try:
                handle.write(line + "\n")
                handle.flush()
            except OSError as exc:
                self._error = f"record: {exc}"


def _decode(payload: bytes | str | dict[str, Any]) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        return payload
    try:
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload)
        data = json.loads(text.strip())
    except (UnicodeError, json.JSONDecodeError, TypeError, AttributeError):
        return None
    return data if isinstance(data, dict) else None


def recordings_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if base:
        return Path(base) / "PitBossATC" / "cockpit"
    return Path(__file__).resolve().parent / "logs" / "cockpit"


def default_recording_path() -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return recordings_dir() / f"cockpit-{stamp}.jsonl"


def read_recording(path: Path | str) -> Iterator[tuple[float, dict[str, Any]]]:
    """Yield (wall time, packet) for each line of a recording; bad lines are skipped."""
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict) or not isinstance(row.get("p"), dict):
                continue
            try:
                at = float(row.get("at") or 0.0)
            except (TypeError, ValueError):
                at = 0.0
            yield at, row["p"]


def replay(
    path: Path | str,
    link: CockpitLink,
    *,
    speed: float = 1.0,
    stop: threading.Event | None = None,
    on_packet: Callable[[float], None] | None = None,
) -> int:
    """
    Feed a recording into `link` with its original timing (`speed` 0 = no waits).

    `on_packet(at)` runs after each packet, with the packet's recorded time —
    a test uses it to advance a fake clock and tick the crew chief.
    Returns the number of packets replayed.
    """
    count = 0
    previous: float | None = None
    for at, packet in read_recording(path):
        if stop is not None and stop.is_set():
            break
        if speed > 0 and previous is not None and at > previous:
            wait = min(5.0, (at - previous) / speed)
            if stop is not None:
                if stop.wait(wait):
                    break
            else:
                time.sleep(wait)
        previous = at
        link.ingest(packet)
        count += 1
        if on_packet is not None:
            on_packet(at)
    return count


def send_packet(packet: dict[str, Any], port: int = PORT) -> None:
    """Send one packet to a listening link (used by replay tools and checks)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(json.dumps(packet, separators=(",", ":")).encode("utf-8"), (HOST, int(port)))


def _diag(level: str, message: str, **fields: Any) -> None:
    try:
        import app_diag

        getattr(app_diag, level)(app_diag.CAT_NETWORK, message, **fields)
    except Exception:  # noqa: BLE001 — diagnostics must never break the feed
        pass


def main(argv: list[str] | None = None) -> int:
    """`py -3 cockpit_link.py` — print the live feed; `--replay FILE` sends a recording."""
    import argparse

    parser = argparse.ArgumentParser(description="Watch or replay the crew chief cockpit feed.")
    parser.add_argument("--replay", type=Path, help="Send a recorded JSONL feed to the running app")
    parser.add_argument("--speed", type=float, default=1.0, help="Replay speed (0 = as fast as possible)")
    parser.add_argument("--record", action="store_true", help="Record the live feed while watching")
    args = parser.parse_args(argv)

    if args.replay:
        previous: float | None = None
        count = 0
        for at, packet in read_recording(args.replay):
            if args.speed > 0 and previous is not None and at > previous:
                time.sleep(min(5.0, (at - previous) / args.speed))
            previous = at
            send_packet(packet)
            count += 1
        print(f"Sent {count} packets to {HOST}:{PORT}")
        return 0

    link = CockpitLink()
    if not link.start():
        print(link.status()["error"])
        print("Close PitBoss first — only one listener gets the packets.")
        return 1
    if args.record:
        print(f"Recording to {link.start_recording()}")
    link.subscribe(
        lambda changed: print("  ".join(f"{n}={v:+.2f}" for n, v in sorted(changed.items())))
    )
    print(f"Listening on {HOST}:{PORT} — Ctrl+C to stop")
    try:
        while True:
            time.sleep(2.0)
            print(f"[{link.describe()}]")
    except KeyboardInterrupt:
        pass
    finally:
        link.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
