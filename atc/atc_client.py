"""
Thin pilot client: local STT / hotkeys, host owns ATC TX.

Local Stream Deck HTTP (8765) is wrapped by ClientEngineProxy so /next
reaches the host session instead of transmitting from this PC.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Any

import atc_net
import atc_phrase
import srs_radio
import version
import voice_intent

class AtcClientError(RuntimeError):
    pass


class AtcClient:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.session_id = ""
        self.callsign = ""
        self.last_status: dict[str, Any] = {}
        self.last_error = ""
        self._rehello_guard = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def base_url(self) -> str:
        host = str(self.config.get("atc_host") or "127.0.0.1").strip() or "127.0.0.1"
        port = int(self.config.get("atc_port") or atc_net.DEFAULT_ATC_PORT)
        return f"http://{host}:{port}"

    def start(self) -> str:
        """Hello + heartbeat. Returns a warning string, or empty on success."""
        self._stop.clear()
        try:
            self.hello()
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            try:
                import app_diag

                app_diag.warn(app_diag.CAT_NETWORK, f"ATC Client hello failed: {exc}")
            except Exception:
                pass
            return f"ATC host: {exc}"
        self._thread = threading.Thread(
            target=self._heartbeat_loop, name="atc-client-hb", daemon=True
        )
        self._thread.start()
        try:
            import app_diag

            app_diag.info(
                app_diag.CAT_NETWORK,
                "ATC Client hello ok",
                url=self.base_url,
                callsign=self.callsign or "",
                version=version.label(),
            )
        except Exception:
            pass
        return ""

    def stop(self) -> None:
        self._stop.set()

    def hello(self) -> dict[str, Any]:
        body = _identity_payload(self.config)
        body.update(_radio_payload(self.config))
        body["client_version"] = version.label()
        # Host drops this row when identity rekeys (clear flight → reselect seat).
        prior = str(self.session_id or "").strip()
        if prior:
            body["prior_session_id"] = prior
        data = self._request("POST", "/v1/hello", body)
        self.session_id = str(data.get("session_id") or "")
        self.callsign = str(data.get("callsign") or "")
        self.last_status = data
        self.last_error = ""
        return data

    def _ensure_session(self) -> None:
        if not self.session_id:
            self.hello()

    def post_intent(
        self,
        match: voice_intent.Match,
        *,
        from_ptt: bool = False,
        boom_text: str = "",
        boom_state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._ensure_session()
        body = {
            "session_id": self.session_id,
            "from_ptt": bool(from_ptt),
            "intent": match.intent,
            "kind": match.kind,
            "template": match.template,
            "confidence": match.confidence,
            "slots": dict(match.slots or {}),
            "transcript": match.transcript,
            "normalized": match.normalized,
            "step_id": match.step_id,
            "expected": match.expected,
            "summarised": match.summarised,
        }
        spoken = " ".join(str(boom_text or "").split()).strip()
        if spoken:
            body["boom_text"] = spoken[:480]
        if isinstance(boom_state, dict) and boom_state:
            body["boom_state"] = boom_state
        body.update(_radio_payload(self.config))
        data = self._request("POST", "/v1/intent", body, timeout=100)
        if isinstance(data, dict):
            fly = {
                key: data[key]
                for key in (
                    "flow_state",
                    "index",
                    "step_number",
                    "label",
                    "step",
                    "on_tanker",
                    "step_freq_mhz",
                    "step_mod",
                    "awaiting_readback",
                    "last_tx_text",
                    "total",
                    "at_end",
                )
                if key in data
            }
            if data.get("status_channel"):
                fly["channel"] = data["status_channel"]
            self.last_status = {**self.last_status, **data, **fly}
        return data

    def action(self, command: str, **fields: Any) -> dict[str, Any]:
        self._ensure_session()
        body = {"session_id": self.session_id}
        body.update(fields)
        body.update(_radio_payload(self.config))
        path = f"/v1/{command.strip().lower()}"
        data = self._request("POST", path, body, timeout=100)
        if isinstance(data, dict):
            self.last_status = {**self.last_status, **data}
        return data

    def me(self) -> dict[str, Any]:
        data = self._request(
            "GET",
            "/v1/me",
            headers={"X-ATC-Session": self.session_id},
        )
        self.last_status = data
        return data

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(1.0):
            try:
                self._ensure_session()
                body = {"session_id": self.session_id}
                body.update(_radio_payload(self.config))
                data = self._request("POST", "/v1/heartbeat", body)
                # Heartbeat is paint-only. A seek/action that finished while this
                # request was in flight must not be overwritten by the older cursor.
                prev = self.last_status if isinstance(self.last_status, dict) else {}
                incoming = data if isinstance(data, dict) else {}
                prev_fs = (
                    prev.get("flow_state")
                    if isinstance(prev.get("flow_state"), dict)
                    else {}
                )
                if prev_fs.get("manual_step_view"):
                    try:
                        prev_idx = int(prev.get("index") or 0)
                        new_idx = int(incoming.get("index") or 0)
                    except (TypeError, ValueError):
                        prev_idx, new_idx = 0, 0
                    if prev_idx != new_idx:
                        keep = {
                            key: prev[key]
                            for key in (
                                "index",
                                "step_number",
                                "label",
                                "step",
                                "flow_state",
                                "awaiting_readback",
                                "last_tx_text",
                                "total",
                                "at_end",
                            )
                            if key in prev
                        }
                        self.last_status = {**incoming, **keep}
                    else:
                        self.last_status = incoming
                else:
                    self.last_status = incoming
                self.last_error = ""
                try:
                    import app_diag

                    app_diag.note_transition(
                        "atc.client.heartbeat",
                        "ok",
                        "ATC Client heartbeat ok",
                    )
                except Exception:
                    pass
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                try:
                    import app_diag

                    app_diag.note_transition(
                        "atc.client.heartbeat",
                        str(exc),
                        f"ATC Client heartbeat failed: {exc}",
                        level=app_diag.LEVEL_WARN,
                    )
                except Exception:
                    pass
                if "unknown session" in str(exc).casefold():
                    self.session_id = ""
                    try:
                        self.hello()
                        self.last_error = ""
                        try:
                            import app_diag

                            app_diag.info(app_diag.CAT_NETWORK, "ATC Client re-hello ok")
                        except Exception:
                            pass
                    except Exception as hello_exc:  # noqa: BLE001
                        self.last_error = str(hello_exc)

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 8,
    ) -> dict[str, Any]:
        token = atc_net.token_of(self.config)
        hdrs = {
            "Content-Type": "application/json; charset=utf-8",
            atc_net.TOKEN_HEADER: token,
        }
        if headers:
            hdrs.update(headers)
        data = None if body is None or method == "GET" else json.dumps(body).encode("utf-8")
        url = self.base_url + path
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            try:
                parsed = json.loads(detail)
                msg = str(parsed.get("error") or detail)
            except Exception:
                msg = detail or str(exc)
            if (
                exc.code == 404
                and "unknown session" in msg.casefold()
                and "/hello" not in path
                and not getattr(self, "_rehello_guard", False)
            ):
                self.session_id = ""
                self._rehello_guard = True
                try:
                    self.hello()
                    if body is not None:
                        body["session_id"] = self.session_id
                    return self._request(
                        method, path, body, headers=headers, timeout=timeout
                    )
                finally:
                    self._rehello_guard = False
            raise AtcClientError(f"{exc.code} {msg} [{url}]") from exc
        except urllib.error.URLError as exc:
            raise AtcClientError(
                atc_net.describe_connect_failure(exc.reason, url)
            ) from exc
        except TimeoutError as exc:
            raise AtcClientError(
                atc_net.describe_connect_failure(exc, url)
            ) from exc
        payload = json.loads(raw or "{}")
        if not isinstance(payload, dict):
            raise AtcClientError("host returned non-object JSON")
        return payload

    def probe_health(self) -> str:
        """GET /v1/health (no token). Raises AtcClientError if the Host is unreachable."""
        url = self.base_url + "/v1/health"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=4) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise AtcClientError(f"{exc.code} from {url}") from exc
        except urllib.error.URLError as exc:
            raise AtcClientError(
                atc_net.describe_connect_failure(exc.reason, url)
            ) from exc
        except TimeoutError as exc:
            raise AtcClientError(
                atc_net.describe_connect_failure(exc, url)
            ) from exc
        payload = json.loads(raw or "{}")
        if not isinstance(payload, dict) or not payload.get("ok"):
            raise AtcClientError(f"unexpected health from {url}")
        return url


class ClientEngineProxy:
    """Stand-in FlowEngine for localhost :8765 so Stream Deck hits the host."""

    def __init__(self, client: AtcClient) -> None:
        self.client = client
        self.config: dict[str, Any] = client.config
        self.mission: dict[str, Any] = {}
        self.state: dict[str, Any] = {}
        self.airports: dict[str, Any] = {}

    def reload(self) -> None:
        return None

    def next(self, *, bypass_freq_gate: bool = False) -> dict[str, Any]:
        del bypass_freq_gate
        return self.client.action("next")

    def back(self, *, bypass_freq_gate: bool = False) -> dict[str, Any]:
        del bypass_freq_gate
        return self.client.action("back")

    def reset(self) -> dict[str, Any]:
        return self.client.action("reset")

    def clear_flight_cache(self) -> dict[str, Any]:
        return self.client.action("clear_flight_cache")

    def flip(self) -> dict[str, Any]:
        return {"note": "Single timeline — flip is unused"}

    def play_id(self, step_id: str, **_kwargs: Any) -> dict[str, Any]:
        return self.client.action("play", step_id=step_id)

    def seek_relative(self, delta: int) -> dict[str, Any]:
        return self.client.action("seek_relative", delta=int(delta))

    def seek_number(self, number: int) -> dict[str, Any]:
        return self.client.action("seek_number", number=int(number))

    def seek(self, index: int) -> dict[str, Any]:
        return self.client.action("seek", index=int(index))

    def status(self) -> dict[str, Any]:
        return self.client.me()

    def current_step(self) -> dict[str, Any] | None:
        st = self.client.last_status or {}
        step = st.get("step")
        return step if isinstance(step, dict) else None


def _identity_payload(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "opus_user_name": str(config.get("opus_user_name") or "").strip(),
        "opus_flight_id": config.get("opus_flight_id"),
        "opus_seat": config.get("opus_seat"),
        "opus_flight_label": str(config.get("opus_flight_label") or "").strip(),
        "callsign_override": str(config.get("callsign_override") or "").strip(),
    }


def _radio_payload(config: dict[str, Any]) -> dict[str, Any]:
    """
    Snapshot this PC's radios for the Host freq gate.

    On a failed / empty read, omit ``tuned_freqs_mhz`` so the Host keeps the
    last good bank — sending ``[]`` used to wipe UHF and block every TX while
    Fly still looked fine a moment later.
    """
    out: dict[str, Any] = {}
    try:
        radio = srs_radio.current_radio_state(config)
        freqs = list(radio.freqs_mhz or [])
        if freqs or bool(radio.fresh):
            out["tuned_freqs_mhz"] = freqs
            out["radio_fresh"] = bool(radio.fresh)
            out["selected_mhz"] = radio.selected_mhz
        else:
            out["radio_fresh"] = False
    except Exception:
        out["radio_fresh"] = False
    out["ownship_ll"] = _ownship_payload(config)
    alt = _ownship_alt_ft(config)
    if alt is not None:
        out["ownship_alt_ft"] = alt
    # Map Route Tester plan — Host needs this for Delivery / clearance (it has
    # no local ownship_inject.json for this jet).
    fp = _map_flight_plan_payload(config)
    if fp:
        out.update(fp)
    return out


def _map_flight_plan_payload(config: dict[str, Any]) -> dict[str, Any]:
    """Route / altitude from the map inject when the client is map-flying."""
    inj: dict[str, Any] | None = None
    try:
        inj = atc_phrase.read_ownship_inject(config=config)
    except Exception:
        inj = None
    if not isinstance(inj, dict):
        # drive_fly may still be writing FP while the checkbox is briefly off
        try:
            inj = atc_phrase.read_ownship_inject()
        except Exception:
            inj = None
    if not isinstance(inj, dict):
        return {}
    # Selected Opus flight: map moves the jet, the filed route and remarks stay.
    if atc_phrase.configured_opus_flight_id(config) is not None:
        return {"fp_from_opus": True}
    route = str(inj.get("fp_route_string") or "").strip()
    if not route and not atc_phrase.ownship_from_map_enabled(config):
        return {}
    out: dict[str, Any] = {}
    if route:
        out["fp_route_string"] = route
    alt = str(inj.get("fp_altitude") or "").strip()
    if alt:
        out["fp_altitude"] = alt
    if route or atc_phrase.ownship_from_map_enabled(config):
        out["ownship_from_map"] = True
    return out


def _ownship_payload(config: dict[str, Any]) -> list[float] | None:
    """
    This PC's ownship fix, for the host's distance gates.

    The host owns TX but its own map inject / CAOC feed cannot see this jet, so
    every request carries our fix. None means "we do not know", which holds the
    host's gates rather than letting them read the host's position.

    Route Tester's drive_fly writes ownship_inject.json even when the Fly
    "map is my jet" checkbox is off — still report that fix so host gates
    match the client's map.
    """
    try:
        ll = atc_phrase.ownship_latlon(config)
    except Exception:
        ll = None
    if ll is None:
        try:
            inj = atc_phrase.read_ownship_inject()
            if inj:
                ll = (float(inj["lat"]), float(inj["lon"]))
        except Exception:
            ll = None
    if ll is None:
        return None
    return [float(ll[0]), float(ll[1])]


def _ownship_alt_ft(config: dict[str, Any]) -> float | None:
    """Ownship altitude in feet, so Host Watch and alpha checks have a height."""
    try:
        inj = atc_phrase.read_ownship_inject(config=config)
    except Exception:
        inj = None
    if isinstance(inj, dict):
        for key in ("alt_ft", "alt_ft_msl"):
            raw = inj.get(key)
            if raw in (None, ""):
                continue
            try:
                alt = float(raw)
            except (TypeError, ValueError):
                continue
            if alt > 0:
                return alt
    try:
        radar = atc_phrase.fetch_caoc_radar(config, max_age_s=5.0)
        units = atc_phrase.caoc_air_units(list((radar or {}).get("units") or []))
        own = atc_phrase.match_caoc_unit_for_flight(
            units,
            callsign=atc_phrase.callsign_override(config) or None,
            config=config,
        )
        alt_m = float((own or {}).get("altMeters"))
        if alt_m > 0:
            return alt_m * 3.28084
    except (TypeError, ValueError, OSError):
        return None
    return None
