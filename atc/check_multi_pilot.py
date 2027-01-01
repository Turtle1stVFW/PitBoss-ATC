"""
Multi-pilot host: per-channel queues, session isolation, client freq gate.

Run: py -3 check_multi_pilot.py
"""

from __future__ import annotations

import copy
import dataclasses
import json
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import atc_net
import atc_phrase
import atc_server
import agencies
import channel_tx
import flow_engine
import runway_position
import srs_radio
import tanker
import voice_engine
import voice_intent

AIRPORTS = atc_phrase.load_json(atc_phrase.AIRPORTS_PATH)
MISSION = atc_phrase.load_json(HERE / "flows" / "nellis_default.json")
EXAMPLE = atc_phrase.load_json(HERE / "config.example.json")


def _host_config(**over: object) -> dict:
    cfg = copy.deepcopy(EXAMPLE)
    cfg["dry_run"] = True
    cfg["freq_gate_enabled"] = False
    cfg["atc_role"] = "host"
    cfg["atc_token"] = "test-token"
    cfg["opus_user_name"] = ""
    cfg["opus_flight_id"] = None
    cfg["opus_seat"] = None
    cfg["opus_backend_url"] = ""
    cfg["opus_metar_url"] = "http://127.0.0.1:1/metar?icao={icao}"
    cfg.update(over)
    return cfg


def test_host_hub_pins_local_srs() -> list[str]:
    """Host hub must never launch ExternalAudio at showtime (silent TX)."""
    fails: list[str] = []
    seen: list[tuple[str, str]] = []

    def tx(job: dict) -> int:
        cfg = job.get("config") if isinstance(job.get("config"), dict) else {}
        ap = job.get("airport") if isinstance(job.get("airport"), dict) else {}
        seen.append(
            (
                atc_net.effective_srs_host(ap, cfg),
                str(ap.get("srs_host") or ""),
            )
        )
        if atc_net.role_of(cfg) != "host":
            fails.append(f"hub job role must be host, got {cfg.get('atc_role')!r}")
        if not cfg.get("_force_local_srs"):
            fails.append("hub job must set _force_local_srs")
        return 0

    hub = channel_tx.ChannelTxHub(["ops", "other"], transmit_fn=tx)
    done = threading.Event()
    job = {
        "config": {"dry_run": True, "atc_role": "solo"},
        "airport": {"srs_host": atc_net.SQUADRON_SRS_HOST, "srs_port": 5002},
        "channel": "ops",
        "tx_name": "NellisOps",
        "freq": 269.025,
        "mod": "AM",
        "text": "Start approved.",
        "done": done,
    }
    hub.submit(job)
    if not done.wait(2.0):
        fails.append("hub job did not finish")
    hub.stop()
    if not seen:
        fails.append("transmit fn never ran")
    else:
        srs, ap_host = seen[0]
        if srs != atc_net.HOST_LOCAL_SRS_HOST:
            fails.append(
                f"effective SRS must be {atc_net.HOST_LOCAL_SRS_HOST}, got {srs}"
            )
        if ap_host != atc_net.HOST_LOCAL_SRS_HOST:
            fails.append(
                f"airport srs_host must be pinned to "
                f"{atc_net.HOST_LOCAL_SRS_HOST}, got {ap_host}"
            )
    # Role alone must win even without hub pin.
    solo_showtime = atc_net.effective_srs_host(
        {"srs_host": atc_net.SQUADRON_SRS_HOST},
        {"atc_role": "solo"},
    )
    if solo_showtime != atc_net.SQUADRON_SRS_HOST:
        fails.append(f"solo should keep squadron SRS, got {solo_showtime}")
    host_force = atc_net.effective_srs_host(
        {"srs_host": atc_net.SQUADRON_SRS_HOST},
        {"atc_role": "solo", "_force_local_srs": True},
    )
    if host_force != atc_net.HOST_LOCAL_SRS_HOST:
        fails.append(f"_force_local_srs must win, got {host_force}")
    return fails


def test_channel_parallel_and_fifo() -> list[str]:
    fails: list[str] = []
    order: list[str] = []
    hold = threading.Event()
    tower_started = threading.Event()

    def tx(job: dict) -> int:
        ch = str(job.get("channel") or "")
        if ch == "ground":
            hold.wait(timeout=2)
            order.append(f"ground:{job.get('callsign')}")
        else:
            tower_started.set()
            order.append(f"{ch}:{job.get('callsign')}")
        return 0

    hub = channel_tx.ChannelTxHub(["ground", "tower", "other"], transmit_fn=tx)
    done_g = threading.Event()
    done_t = threading.Event()
    base = {
        "config": {"dry_run": True},
        "airport": {},
        "tx_name": "X",
        "freq": 251.0,
        "mod": "AM",
        "text": "x",
    }
    hub.submit({**base, "channel": "ground", "callsign": "A", "done": done_g})
    hub.submit({**base, "channel": "tower", "callsign": "B", "done": done_t})
    if not tower_started.wait(1.5):
        fails.append("Tower TX should start while Ground is still speaking")
    hold.set()
    if not done_t.wait(1.5):
        fails.append("Tower job did not finish")
    if not done_g.wait(1.5):
        fails.append("Ground job did not finish")
    if "tower:B" not in order:
        fails.append(f"Tower missing from order {order}")
    hub.stop()

    fifo: list[str] = []

    def tx_fifo(job: dict) -> int:
        fifo.append(str(job.get("callsign")))
        time.sleep(0.05)
        return 0

    hub2 = channel_tx.ChannelTxHub(["ground", "other"], transmit_fn=tx_fifo)
    d1, d2 = threading.Event(), threading.Event()
    hub2.submit({**base, "channel": "ground", "callsign": "Fleece1", "done": d1})
    hub2.submit({**base, "channel": "ground", "callsign": "Viper3", "done": d2})
    if not (d1.wait(2) and d2.wait(2)):
        fails.append("Ground FIFO jobs did not finish")
    elif fifo != ["Fleece1", "Viper3"]:
        fails.append(f"Ground FIFO expected Fleece1 then Viper3, got {fifo}")
    hub2.stop()

    # Host run_action waits on the same job dict — submit must not copy it away.
    seen: list[int] = []

    def tx_shared(job: dict) -> int:
        time.sleep(0.05)
        return 99

    hub3 = channel_tx.ChannelTxHub(["tower", "other"], transmit_fn=tx_shared)
    job = {
        **base,
        "channel": "tower",
        "callsign": "Razor1",
        "text": "report",
    }
    hub3.submit(job)
    done = job.get("done")
    if not isinstance(done, threading.Event) or not done.wait(2.0):
        fails.append("submit must put done Event on the caller's job dict")
    elif job.get("exit_code") != 99:
        fails.append(
            f"submit must share exit_code with caller (got {job.get('exit_code')!r})"
        )
    else:
        seen.append(99)
    hub3.stop()
    return fails


def test_host_tx_failure_keeps_cursor_and_last_tx() -> list[str]:
    """Failed ExternalAudio must not advance Fly or confirm LAST HEARD."""
    fails: list[str] = []
    cfg = _host_config()
    seen: list[int] = []

    def tx_fail(job: dict) -> int:
        seen.append(1)
        time.sleep(0.05)
        return 99

    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=tx_fail
    )
    hello = server.hello(
        {
            "callsign_override": "Razor 1",
            "opus_flight_id": 401,
            "opus_seat": 1,
            "radio_fresh": False,
        }
    )
    sess = server.get_session(hello["session_id"])
    if sess is None:
        return ["no session"]
    steps = flow_engine.enabled_steps(sess.engine.mission)
    delivery = next(
        (
            s
            for s in steps
            if str(s.get("template") or "") in ("clearance", "clearance_readback")
            or str(s.get("channel") or "").lower() == "delivery"
        ),
        None,
    )
    if delivery is None:
        return ["no delivery step in mission"]
    sid = str(delivery.get("id") or "")
    # Park on the step; play_id will also seek here.
    for i, s in enumerate(steps):
        if str(s.get("id") or "") == sid:
            sess.engine.state["index"] = i
            break
    before = int(sess.engine.state.get("index") or 0)
    sess.engine.state["last_tx_text"] = ""
    sess.engine.state["last_tx_confirmed"] = False
    result = server.run_action(
        sess, lambda e: e.play_id(sid, bypass_freq_gate=True), {"radio_fresh": False}
    )
    if not seen:
        fails.append("transmit_fn was never called")
    if str(result.get("action") or "") != "blocked":
        fails.append(f"expected blocked after exit 99, got {result!r}")
    after = int(sess.engine.state.get("index") or 0)
    if after != before:
        fails.append(f"cursor advanced on failed TX ({before} -> {after})")
    if sess.engine.state.get("last_tx_confirmed"):
        fails.append("last_tx_confirmed must stay False after failed TX")
    if str(sess.engine.state.get("last_tx_text") or "").strip():
        fails.append("last_tx_text must be cleared after failed TX")
    if getattr(sess.engine, "_pending_advance_kind", None):
        fails.append("pending advance must be cleared after failed TX")
    if getattr(sess.engine, "_deferred_readback", None) is not None:
        fails.append("deferred readback must be cleared after failed TX")

    # Shared job dict: success path confirms and advances.
    def tx_ok(job: dict) -> int:
        time.sleep(0.05)
        return 0

    server2 = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=tx_ok
    )
    hello2 = server2.hello(
        {
            "callsign_override": "Razor 2",
            "opus_flight_id": 402,
            "opus_seat": 1,
            "radio_fresh": False,
        }
    )
    sess2 = server2.get_session(hello2["session_id"])
    if sess2 is None:
        fails.append("no session for success path")
        return fails
    steps2 = flow_engine.enabled_steps(sess2.engine.mission)
    play = next(
        (s for s in steps2 if str(s.get("template") or "") == "clearance_readback"),
        next(
            (s for s in steps2 if str(s.get("channel") or "").lower() == "delivery"),
            None,
        ),
    )
    if play is None:
        fails.append("no clearance_readback/delivery step for success path")
        return fails
    sid2 = str(play.get("id") or "")
    for i, s in enumerate(steps2):
        if str(s.get("id") or "") == sid2:
            sess2.engine.state["index"] = i
            break
    before2 = int(sess2.engine.state.get("index") or 0)
    ok = server2.run_action(
        sess2, lambda e: e.play_id(sid2, bypass_freq_gate=True), {"radio_fresh": False}
    )
    if str(ok.get("action") or "") == "blocked":
        fails.append(f"success TX should not block: {ok!r}")
    if str(ok.get("action") or "") not in ("transmit", "queued", "play"):
        fails.append(f"success TX should report transmit, got {ok.get('action')!r}")
    if "exit_code" not in ok or int(ok.get("exit_code")) != 0:
        fails.append(f"success path must share exit_code 0, got {ok.get('exit_code')!r}")
    after2 = int(sess2.engine.state.get("index") or 0)
    hold = sess2.engine._hold_cursor_after_tx(play)
    if not hold and after2 <= before2:
        fails.append(f"cursor should advance after successful TX ({before2} -> {after2})")
    if not sess2.engine.state.get("last_tx_confirmed"):
        fails.append("last_tx_confirmed must be True after successful TX")
    if not str(sess2.engine.state.get("last_tx_text") or "").strip():
        fails.append("last_tx_text must be stamped after successful TX")
    server.hub.stop()
    server2.hub.stop()
    return fails


def test_bandsaw_checkout_display_and_tx_failure() -> list[str]:
    """Bandsaw checkout → bj_range_exit cues; failed TX must not confirm last_tx."""
    fails: list[str] = []
    timeline = [
        {
            "id": "bj",
            "channel": "blackjack",
            "template": "bj_check_in",
            "phase": "flight",
            "enabled": True,
        },
        {
            "id": "bs",
            "channel": "bandsaw",
            "template": "bandsaw_check_in",
            "phase": "flight",
            "enabled": True,
        },
        {
            "id": "bso",
            "channel": "bandsaw",
            "template": "bandsaw_check_out",
            "phase": "flight",
            "enabled": True,
        },
        {
            "id": "exit",
            "channel": "blackjack",
            "template": "bj_range_exit",
            "phase": "flight",
            "enabled": True,
        },
    ]
    # Stale bj_check_in last_tx with cursor already on range exit.
    shown = agencies.display_step_for_agency(
        timeline, "blackjack", cursor_index=3, last_tx_template="bj_check_in"
    )
    if not shown or str(shown.get("template") or "") != "bj_range_exit":
        fails.append(
            f"cursor on bj_range_exit must show range exit, not check-in: {shown!r}"
        )
    shown2 = agencies.display_step_for_agency(
        timeline, "blackjack", cursor_index=0, last_tx_template="bandsaw_check_out"
    )
    if not shown2 or str(shown2.get("template") or "") != "bj_range_exit":
        fails.append(
            f"bandsaw_check_out last_tx must show bj_range_exit: {shown2!r}"
        )

    cfg = _host_config()
    seen: list[int] = []

    def tx_fail(job: dict) -> int:
        seen.append(1)
        time.sleep(0.05)
        return 99

    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=tx_fail
    )
    hello = server.hello(
        {
            "callsign_override": "Razor 9",
            "opus_flight_id": 909,
            "opus_seat": 1,
            "radio_fresh": False,
        }
    )
    sess = server.get_session(hello["session_id"])
    if sess is None:
        return fails + ["no session for bandsaw TX failure"]
    steps = flow_engine.enabled_steps(sess.engine.mission)
    bj_i = next(
        (
            i
            for i, s in enumerate(steps)
            if str(s.get("template") or "") == "bj_check_in"
        ),
        None,
    )
    if bj_i is None:
        server.hub.stop()
        return fails + ["no bj_check_in in mission"]
    sess.engine.state["index"] = bj_i
    before = int(sess.engine.state.get("index") or 0)
    sess.engine.state["last_tx_text"] = "Blackjack Fleece 1 continue"
    sess.engine.state["last_tx_template"] = "bj_check_in"
    sess.engine.state["last_tx_confirmed"] = True
    sess.engine.defer_tx = True
    sess.engine._pending_bandsaw_advance = True
    # Simulate Host wait failing after checkout was staged.
    if hasattr(sess.engine, "abandon_deferred_tx"):
        sess.engine.abandon_deferred_tx()
    if getattr(sess.engine, "_pending_bandsaw_advance", False):
        fails.append("abandon must clear pending bandsaw advance")
    if int(sess.engine.state.get("index") or 0) != before:
        fails.append("failed TX must keep cursor (bandsaw advance not applied)")
    if sess.engine.state.get("last_tx_confirmed"):
        fails.append("last_tx_confirmed must be False after abandon")
    if str(sess.engine.state.get("last_tx_text") or "").strip():
        fails.append("last_tx_text must clear after abandon")
    # Hub path: real failed transmit on play.
    bso = next(
        (s for s in steps if str(s.get("template") or "") == "bandsaw_check_out"),
        None,
    )
    if bso is not None:
        sid = str(bso.get("id") or "")
        for i, s in enumerate(steps):
            if str(s.get("id") or "") == sid:
                sess.engine.state["index"] = i
                break
        park = int(sess.engine.state.get("index") or 0)
        out = server.run_action(
            sess,
            lambda e: e.play_id(sid, bypass_freq_gate=True),
            {"radio_fresh": False},
        )
        if str(out.get("action") or "") != "blocked":
            fails.append(f"bandsaw checkout TX fail must block, got {out!r}")
        if int(sess.engine.state.get("index") or 0) != park:
            fails.append(
                f"bandsaw checkout fail advanced cursor "
                f"{park} -> {sess.engine.state.get('index')}"
            )
        if sess.engine.state.get("last_tx_confirmed"):
            fails.append("bandsaw fail must not confirm last_tx")
        if not seen:
            fails.append("bandsaw checkout transmit_fn never called")
    server.hub.stop()
    return fails


def test_session_isolation() -> list[str]:
    fails: list[str] = []
    cfg = _host_config()
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    a = server.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 101,
            "opus_seat": 1,
            "radio_fresh": False,
        }
    )
    b = server.hello(
        {
            "callsign_override": "Viper 3",
            "opus_flight_id": 202,
            "opus_seat": 1,
            "radio_fresh": False,
        }
    )
    sa = server.get_session(a["session_id"])
    sb = server.get_session(b["session_id"])
    if sa is None or sb is None:
        return ["hello did not create sessions"]
    idx_b = int(sb.engine.state.get("index") or 0)
    server.handle_command(sa, "next", {"radio_fresh": False})
    if int(sb.engine.state.get("index") or 0) != idx_b:
        fails.append("Viper 3 cursor moved when Fleece 1 advanced")
    if int(sa.engine.state.get("index") or 0) == idx_b and not sa.engine.state.get(
        "last_step_id"
    ):
        fails.append("Fleece 1 next() did not mutate its own session")
    if a["session_id"] == b["session_id"]:
        fails.append("two flights should not share a session key")
    return fails


def test_clear_flight_cache_scoped() -> list[str]:
    fails: list[str] = []
    import ops as ops_mod

    cfg = _host_config()
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    a = server.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 101,
            "opus_seat": 1,
            "radio_fresh": False,
        }
    )
    b = server.hello(
        {
            "callsign_override": "Viper 3",
            "opus_flight_id": 202,
            "opus_seat": 1,
            "radio_fresh": False,
        }
    )
    sa = server.get_session(a["session_id"])
    sb = server.get_session(b["session_id"])
    if sa is None or sb is None:
        return ["cache scope: no sessions"]
    ops_mod.approve_start(sa.engine.state, callsign="Fleece 1")
    ops_mod.approve_start(sb.engine.state, callsign="Viper 3")
    sa.engine.state["pending_contact"] = "delivery"
    sa.engine.state["last_tx_template"] = "ops_words"
    sb.engine.state["pending_contact"] = "delivery"
    sb.engine.state["last_tx_template"] = "ops_words"
    idx_b = int(sb.engine.state.get("index") or 0)
    result = server.handle_command(sa, "clear_flight_cache", {"radio_fresh": False})
    if ops_mod.sortie_from_state(sa.engine.state) is not None:
        fails.append("Fleece cache reset must clear OPS start")
    if sa.engine.state.get("pending_contact"):
        fails.append("Fleece cache reset must clear pending Delivery")
    if sa.engine.state.get("last_tx_template"):
        fails.append("Fleece cache reset must clear last TX")
    if ops_mod.sortie_from_state(sb.engine.state) is None:
        fails.append("Viper OPS start must survive Fleece cache reset")
    if str(sb.engine.state.get("pending_contact") or "") != "delivery":
        fails.append("Viper pending Delivery must survive Fleece cache reset")
    if int(sb.engine.state.get("index") or 0) != idx_b:
        fails.append("Viper cursor moved when Fleece reset cache")
    fs = result.get("flow_state") if isinstance(result, dict) else None
    if isinstance(fs, dict) and fs.get("ops_sortie"):
        fails.append("host status still has ops_sortie after cache reset")
    return fails


def test_client_freq_gate() -> list[str]:
    fails: list[str] = []
    cfg = _host_config(freq_gate_enabled=True)
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    hello = server.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 303,
            "opus_seat": 1,
        }
    )
    sess = server.get_session(hello["session_id"])
    if sess is None:
        return ["gate test: no session"]
    try:
        server.handle_command(
            sess,
            "next",
            {"tuned_freqs_mhz": [132.65], "radio_fresh": True},
        )
        fails.append("next() should block when client is off Delivery")
    except RuntimeError as exc:
        if "Blocked" not in str(exc):
            fails.append(f"expected Blocked, got {exc}")
    # Ops is step 1 at Nellis, so the gate wants 269.025 before Delivery's 289.4.
    try:
        server.handle_command(
            sess,
            "next",
            {"tuned_freqs_mhz": [269.025], "radio_fresh": True},
        )
    except RuntimeError as exc:
        fails.append(f"on-freq Ops should allow: {exc}")
    # Ops holds the cursor until WORDS/start, so step to Delivery by hand.
    delivery_idx = next(
        (
            i
            for i, s in enumerate(MISSION.get("steps") or [])
            if str(s.get("channel") or "") == "delivery"
        ),
        -1,
    )
    if delivery_idx < 0:
        return fails + ["mission has no Delivery step"]
    server.handle_command(sess, "seek", {"index": delivery_idx})
    try:
        server.handle_command(
            sess,
            "next",
            {"tuned_freqs_mhz": [289.4], "radio_fresh": True},
        )
    except RuntimeError as exc:
        fails.append(f"on-freq Delivery should allow: {exc}")
    return fails


def test_empty_radio_snapshot_keeps_bank() -> list[str]:
    """Failed client radio reads must not wipe the Host's last good UHF bank."""
    fails: list[str] = []
    cfg = _host_config(freq_gate_enabled=True)
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    hello = server.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 404,
            "opus_seat": 1,
            "tuned_freqs_mhz": [273.55, 251.0],
            "radio_fresh": True,
        }
    )
    sess = server.get_session(hello["session_id"])
    if sess is None:
        return ["radio keep: no session"]
    if 273.55 not in sess.tuned_freqs_mhz:
        fails.append(f"hello should seed UHF, got {sess.tuned_freqs_mhz}")
    # Heartbeat with a failed empty read — bank must stay.
    server.heartbeat(sess, {"tuned_freqs_mhz": [], "radio_fresh": False})
    if 273.55 not in sess.tuned_freqs_mhz:
        fails.append(
            f"empty unfresh snapshot wiped bank: {sess.tuned_freqs_mhz}"
        )
    # Explicit fresh empty (pilot really has no radios) may clear.
    server.heartbeat(sess, {"tuned_freqs_mhz": [], "radio_fresh": True})
    if sess.tuned_freqs_mhz:
        fails.append(
            f"fresh empty should clear bank, got {sess.tuned_freqs_mhz}"
        )
    return fails


def test_session_key() -> list[str]:
    fails: list[str] = []
    k1 = atc_net.session_key(opus_flight_id=1, opus_seat=1)
    k2 = atc_net.session_key(opus_flight_id=1, opus_seat=2)
    k3 = atc_net.session_key(opus_flight_id=1, opus_seat=1)
    if k1 == k2:
        fails.append("dash-1 and dash-2 must be different connection keys")
    if k1 != k3:
        fails.append("same flight/seat should resume the same session key")
    if atc_net.session_key(opus_flight_id=55.0, opus_seat=1.0) != atc_net.session_key(
        opus_flight_id=55, opus_seat=1
    ):
        fails.append("flight/seat ids must normalize int vs float")
    if not agencies.is_default_sandbox({"flow_file": "flows/nellis_standard.json"}):
        fails.append("Nellis Standard must use the agency sandbox")
    if agencies.is_default_sandbox({"flow_file": "flows/untitled.json"}):
        fails.append("custom Untitled plans must not use the agency sandbox")
    f1 = atc_net.flow_key(opus_flight_id=1, callsign="Fleece 1")
    f2 = atc_net.flow_key(opus_flight_id=1, callsign="Fleece 1")
    f3 = atc_net.flow_key(opus_flight_id=2, callsign="Viper 3")
    if f1 != f2:
        fails.append("same Opus flight must share a flow key")
    if f1 == f3:
        fails.append("different Opus flights must not share a flow key")
    if f1 == k1:
        fails.append("flow key must not include the seat")
    if tanker.element_seats(1) != (1, 2) or tanker.element_seats(2) != (1, 2):
        fails.append("seats 1-2 should be the lead element")
    if tanker.element_seats(3) != (3, 4) or tanker.element_seats(4) != (3, 4):
        fails.append("seats 3-4 should be the second element")
    return fails


def test_client_map_fp_used_on_host() -> list[str]:
    """Host Delivery must use the client's Route Tester plan, not Opus-only."""
    fails: list[str] = []
    cfg = _host_config()
    for key in ("opus_flight_id", "opus_seat", "opus_flight_label", "callsign_override"):
        cfg.pop(key, None)
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    route = "KLSV.FLEX21R.DREAM.ST LOUIS.ARCOE.NELLIS AFB"
    hello = server.hello(
        {
            "opus_flight_id": 55,
            "opus_seat": 1,
            "opus_flight_label": "RAZOR 1 · KLSV",
            "opus_user_name": "Turtle",
            "ownship_from_map": True,
            "fp_route_string": route,
            "fp_altitude": "220",
            "tuned_freqs_mhz": [275.8],
            "radio_fresh": True,
            "ownship_ll": [36.24, -115.03],
        }
    )
    sess = server.sessions.get(str(hello.get("session_id") or ""))
    if sess is None:
        return ["missing session after map-fp hello"]
    if not sess.identity.get("from_map"):
        fails.append("session identity should flag from_map")
    if str(sess.identity.get("fp_route_string") or "") != route:
        fails.append(
            f"session should keep map route, got {sess.identity.get('fp_route_string')!r}"
        )
    with atc_server._session_engine_binding(sess):
        ctx = atc_phrase.resolve_active_opus_flight(sess.engine.config)
        got = str(getattr(ctx, "fp_route_string", "") or "")
        if got != route:
            fails.append(f"bound resolve must use map route, got {got!r}")
        if str(getattr(ctx, "fp_altitude", "") or "") != "220":
            fails.append(
                f"bound resolve must use map altitude, got {getattr(ctx, 'fp_altitude', None)!r}"
            )
        if "razor" not in str(getattr(ctx, "radio_callsign", "") or "").casefold():
            fails.append(
                f"bound resolve should keep Razor callsign, got "
                f"{getattr(ctx, 'radio_callsign', None)!r}"
            )
    return fails


def test_bound_seat_tx_callsign_not_host() -> list[str]:
    """During Client bind, Ops/ATC phrases must use Razor 1 — not HOST."""
    fails: list[str] = []
    cfg = _host_config()
    for key in ("opus_flight_id", "opus_seat", "opus_flight_label", "callsign_override"):
        cfg.pop(key, None)
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    hello = server.hello(
        {
            "opus_flight_id": 55,
            "opus_seat": 1,
            "opus_flight_label": "RAZOR 1 · KLSV · FLEX21R",
            "opus_user_name": "Turtle",
            "tuned_freqs_mhz": [269.025],
            "radio_fresh": True,
        }
    )
    sess = server.sessions.get(str(hello.get("session_id") or ""))
    if sess is None:
        return ["missing session after hello"]
    with atc_server._session_engine_binding(sess):
        if atc_net.role_of(sess.engine.config) != "host":
            fails.append(
                f"bind must keep Host role for local SRS, got "
                f"{sess.engine.config.get('atc_role')!r}"
            )
        ov = str(sess.engine.config.get("callsign_override") or "")
        if "razor" not in ov.casefold():
            fails.append(f"bind must seed callsign_override from identity, got {ov!r}")
        ctx = atc_phrase.resolve_active_opus_flight(sess.engine.config)
        cs = str(getattr(ctx, "radio_callsign", "") or "")
        if cs.casefold() == "host":
            fails.append(f"bound resolve must not be HOST, got {cs!r}")
        if "razor" not in cs.casefold():
            fails.append(f"bound resolve should be Razor 1, got {cs!r}")
        ap = sess.engine.airport()
        result = voice_engine.execute_ops_action(
            sess.engine, "ops_check_in", airport=ap
        )
        text = str((result or {}).get("text") or "")
        # Deferred TX stashes on pending_tx
        pending = getattr(sess.engine, "pending_tx", None)
        if isinstance(pending, dict) and pending.get("text"):
            text = str(pending.get("text") or "")
        if not text and isinstance(sess.engine.state, dict):
            text = str(sess.engine.state.get("last_tx_text") or "")
        # execute_ops may return blocked/queued — pull spoken line from defer
        if not text:
            job = sess.engine.take_pending_tx() if hasattr(sess.engine, "take_pending_tx") else None
            if isinstance(job, dict):
                text = str(job.get("text") or "")
        # Force-build if transmit was deferred without putting text on result
        if not text:
            import ops as ops_mod

            text = ops_mod.build_ops_check_in(cs, ap, opus=ctx, config=sess.engine.config)
        if "host" in text.casefold().split(",")[0]:
            fails.append(f"Ops TX must not address HOST, got {text!r}")
        if "razor" not in text.casefold():
            fails.append(f"Ops TX should address Razor, got {text!r}")
    # Outside bind, Host config must not keep the client's override.
    if str(cfg.get("callsign_override") or "").strip():
        fails.append(
            f"Host config leaked callsign_override after bind: "
            f"{cfg.get('callsign_override')!r}"
        )
    return fails


def test_hello_callsign_not_host_synthetic() -> list[str]:
    """Client hello must not become Traffic callsign HOST (Host-box placeholder)."""
    fails: list[str] = []
    cfg = _host_config()
    # Dedicated Host has no own jet — same as production after strip.
    for key in ("opus_flight_id", "opus_seat", "opus_flight_label", "callsign_override"):
        cfg.pop(key, None)
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    labeled = server.hello(
        {
            "opus_flight_id": 55,
            "opus_seat": 1,
            "opus_flight_label": "RAZOR 1 · KLSV · FLEX21R",
            "opus_user_name": "Turtle",
        }
    )
    cs = str(labeled.get("callsign") or "")
    if cs.casefold() == "host":
        fails.append(f"labeled hello must not be HOST, got {cs!r}")
    if "razor" not in cs.casefold():
        fails.append(f"labeled hello should be Razor 1, got {cs!r}")
    live = server.traffic().get("sessions") or []
    if not any("razor" in str(s.get("callsign") or "").casefold() for s in live):
        fails.append(f"Traffic should list Razor 1, got {live}")

    # Empty jet fields must fall back to username — never Host placeholder.
    bare = server.hello(
        {
            "opus_user_name": "Turtle",
            "prior_session_id": str(labeled.get("session_id") or ""),
        }
    )
    bare_cs = str(bare.get("callsign") or "")
    if bare_cs.casefold() == "host":
        fails.append(f"bare hello must not be HOST, got {bare_cs!r}")
    if bare_cs != "Turtle":
        fails.append(f"bare hello should use username, got {bare_cs!r}")

    # Override wins.
    ov = server.hello(
        {
            "callsign_override": "RAZOR 1",
            "opus_flight_id": 55,
            "opus_seat": 1,
            "prior_session_id": str(bare.get("session_id") or ""),
        }
    )
    if str(ov.get("callsign") or "").casefold() == "host":
        fails.append("override hello must not be HOST")
    return fails


def test_hello_reclaims_identity_upgrade() -> list[str]:
    """Clear flight then reselect seat must not leave two Traffic rows."""
    fails: list[str] = []
    cfg = _host_config()
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    first = server.hello(
        {
            "callsign_override": "RAZOR 1",
            "opus_flight_id": 55,
            # No seat yet — Traffic shows "?" but key still flight:55:1
            "radio_fresh": False,
            "tuned_freqs_mhz": [273.55],
        }
    )
    sid_flight = str(first.get("session_id") or "")
    cleared = server.hello(
        {
            "callsign_override": "RAZOR 1",
            "prior_session_id": sid_flight,
            "radio_fresh": False,
            "tuned_freqs_mhz": [273.55],
        }
    )
    sid_callsign = str(cleared.get("session_id") or "")
    if sid_callsign == sid_flight:
        fails.append("clearing Opus flight should rekey off flight:…")
    if sid_flight in server.sessions:
        fails.append("prior flight session should be dropped on clear-flight hello")
    seated = server.hello(
        {
            "callsign_override": "RAZOR 1",
            "opus_flight_id": 55,
            "opus_seat": 1,
            "prior_session_id": sid_callsign,
            "radio_fresh": True,
            "tuned_freqs_mhz": [269.025, 251.0],
        }
    )
    sid_seated = str(seated.get("session_id") or "")
    live = [
        s
        for s in server.sessions.values()
        if time.time() - s.last_seen <= atc_net.SESSION_TTL_S
    ]
    if len(live) != 1:
        fails.append(
            f"expected one live Traffic row after seat select, got {len(live)} "
            f"keys={[s.session_id for s in live]}"
        )
    if sid_callsign in server.sessions:
        fails.append("callsign-only orphan should be reclaimed when seat binds")
    if sid_seated != atc_net.session_key(opus_flight_id=55, opus_seat=1):
        fails.append(f"seated key unexpected: {sid_seated}")
    # Second seat on same flight must survive a lead re-hello
    server.hello(
        {
            "callsign_override": "RAZOR 1",
            "opus_flight_id": 55,
            "opus_seat": 2,
            "radio_fresh": True,
            "tuned_freqs_mhz": [269.025],
        }
    )
    server.hello(
        {
            "callsign_override": "RAZOR 1",
            "opus_flight_id": 55,
            "opus_seat": 1,
            "prior_session_id": sid_seated,
            "radio_fresh": True,
            "tuned_freqs_mhz": [269.025],
        }
    )
    seats = {
        s.identity.get("opus_seat")
        for s in server.sessions.values()
        if time.time() - s.last_seen <= atc_net.SESSION_TTL_S
    }
    if seats != {1, 2}:
        fails.append(f"dash-2 must stay when lead re-hellos, got seats={seats}")
    return fails


def test_flight_shared_cursor() -> list[str]:
    fails: list[str] = []
    cfg = _host_config()
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    lead = server.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 101,
            "opus_seat": 1,
            "radio_fresh": False,
        }
    )
    three = server.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 101,
            "opus_seat": 3,
            "radio_fresh": False,
        }
    )
    other = server.hello(
        {
            "callsign_override": "Viper 3",
            "opus_flight_id": 202,
            "opus_seat": 1,
            "radio_fresh": False,
        }
    )
    sl = server.get_session(lead["session_id"])
    s3 = server.get_session(three["session_id"])
    so = server.get_session(other["session_id"])
    if sl is None or s3 is None or so is None:
        return ["hello did not create all sessions"]
    if lead["session_id"] == three["session_id"]:
        fails.append("dash-1 and dash-3 should keep separate connection ids")
    if sl.engine is not s3.engine:
        fails.append("same Opus flight should share one FlowEngine")
    if sl.engine is so.engine:
        fails.append("Viper 3 must not share Fleece 1's engine")
    idx_other = int(so.engine.state.get("index") or 0)
    server.handle_command(sl, "next", {"radio_fresh": False})
    if int(s3.engine.state.get("index") or 0) != int(sl.engine.state.get("index") or 0):
        fails.append("dash-3 cursor did not follow dash-1 next()")
    if int(so.engine.state.get("index") or 0) != idx_other:
        fails.append("Viper 3 cursor moved when Fleece 1 advanced")
    reps = server.unique_flow_sessions()
    if len(reps) != 2:
        fails.append(f"expected 2 unique flows, got {len(reps)}")
    return fails


def test_element_tanker_peel() -> list[str]:
    fails: list[str] = []
    cfg = _host_config()
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    lead = server.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 77,
            "opus_seat": 1,
            "radio_fresh": False,
        }
    )
    two = server.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 77,
            "opus_seat": 2,
            "radio_fresh": False,
        }
    )
    three = server.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 77,
            "opus_seat": 3,
            "radio_fresh": False,
        }
    )
    four = server.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 77,
            "opus_seat": 4,
            "radio_fresh": False,
        }
    )
    sl = server.get_session(lead["session_id"])
    s2 = server.get_session(two["session_id"])
    s3 = server.get_session(three["session_id"])
    s4 = server.get_session(four["session_id"])
    if sl is None or s2 is None or s3 is None or s4 is None:
        return ["hello did not create element sessions"]
    idx0 = int(sl.engine.state.get("index") or 0)

    def peel(engine: flow_engine.FlowEngine) -> dict:
        tanker.enter_tanker_overlay(engine)
        return {"action": "ok"}

    server.run_action(s3, peel, {"radio_fresh": False})
    if not tanker.tanker_overlay_active(s3.local_state):
        fails.append("dash-3 should be on tanker overlay")
    if not tanker.tanker_overlay_active(s4.local_state):
        fails.append("dash-4 should peel with dash-3")
    if tanker.tanker_overlay_active(sl.local_state) or tanker.tanker_overlay_active(
        s2.local_state
    ):
        fails.append("lead element should stay on C2")
    if int(sl.engine.state.get("index") or 0) != idx0:
        fails.append("shared C2 cursor moved when the element went tanker")
    st3 = s3.public_status()
    st1 = sl.public_status()
    if str(st3.get("channel") or "").lower() != "tanker":
        fails.append(f"dash-3 status should show tanker, got {st3.get('channel')}")
    if str(st1.get("channel") or "").lower() == "tanker":
        fails.append("lead status should stay on C2")
    if not st3.get("on_tanker") or st1.get("on_tanker"):
        fails.append("on_tanker flag should be per element")

    server.handle_command(sl, "seek", {"index": idx0 + 1, "radio_fresh": False})
    idx1 = int(sl.engine.state.get("index") or 0)
    if idx1 == idx0:
        fails.append("lead should still be able to move the shared C2 cursor")
    if str(s3.public_status().get("channel") or "").lower() != "tanker":
        fails.append("dash-3 should stay on tanker while lead advances C2")

    def back(engine: flow_engine.FlowEngine) -> dict:
        tanker.leave_tanker_overlay(engine, "bandsaw", checkin=True)
        return {"action": "ok"}

    server.run_action(s3, back, {"radio_fresh": False})
    if tanker.tanker_overlay_active(s3.local_state) or tanker.tanker_overlay_active(
        s4.local_state
    ):
        fails.append("element return should clear overlay on 3 and 4")
    if int(sl.engine.state.get("index") or 0) != idx1:
        fails.append("element return must not rewind the flight's C2 cursor")
    if str(s3.public_status().get("channel") or "").lower() == "tanker":
        fails.append("dash-3 should rejoin the shared C2 step after tanker")
    return fails


def _four_ship(
    server: atc_server.AtcServer, fid: int = 77
) -> list[atc_server.PilotSession]:
    out: list[atc_server.PilotSession] = []
    for seat in (1, 2, 3, 4):
        hello = server.hello(
            {
                "callsign_override": "Fleece 1",
                "opus_flight_id": fid,
                "opus_seat": seat,
                "radio_fresh": False,
            }
        )
        sess = server.get_session(hello["session_id"])
        assert sess is not None
        out.append(sess)
    return out


def _split_body(intent: str, party: str = "single", channel: str = "approach") -> dict:
    slots = {"channel": channel}
    if intent == "request_split":
        slots["party"] = party
    return {
        "intent": intent,
        "kind": "request",
        "confidence": 1.0,
        "slots": slots,
        "radio_fresh": False,
    }


def _bound_opus(sess: atc_server.PilotSession):
    with atc_server._session_engine_binding(sess):
        return atc_phrase.resolve_active_opus_flight(sess.engine.config)


def test_split_single_ship_and_rejoin() -> list[str]:
    """Dash-3 splits for an SFO as Fleece 1-3, then rejoins once approved."""
    fails: list[str] = []
    spoken: list[tuple[str, str]] = []

    def tx(job: dict) -> int:
        spoken.append((str(job.get("callsign") or ""), str(job.get("text") or "")))
        return 0

    server = atc_server.AtcServer(
        _host_config(), AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=tx
    )
    s1, s2, s3, s4 = _four_ship(server)
    server.handle_command(s1, "next", {"radio_fresh": False})
    idx_before = int(s1.engine.state.get("index") or 0)

    out = server.handle_intent(s3, _split_body("request_split"))
    if out.get("action") == "blocked":
        return [f"split should be approved, got {out}"]
    if s3.engine is s1.engine:
        fails.append("dash-3 should have its own timeline after split")
    if s4.engine is not s1.engine or s2.engine is not s1.engine:
        fails.append("single-ship split must leave 2 and 4 with lead")
    if s3.callsign != "Fleece 1-3":
        fails.append(f"split callsign should be Fleece 1-3, got {s3.callsign!r}")
    said = spoken[-1][1].casefold() if spoken else ""
    if "fleece one tree" not in said or "split approved" not in said:
        fails.append(f"ATC should say 'Fleece one tree … split approved', got {said!r}")
    if int(s3.engine.state.get("index") or 0) != idx_before:
        fails.append("split timeline should start where the flight was")
    fs = (out.get("flow_state") or {}).get("flight_split") or {}
    if fs.get("seats") != [3] or fs.get("callsign") != "Fleece 1-3":
        fails.append(f"Fly status should carry the split party, got {fs}")

    server.handle_command(s3, "next", {"radio_fresh": False})
    if int(s1.engine.state.get("index") or 0) != idx_before:
        fails.append("Fleece 1-3 stepping must not move the flight")
    idx3 = int(s3.engine.state.get("index") or 0)
    server.handle_command(s1, "next", {"radio_fresh": False})
    if int(s3.engine.state.get("index") or 0) != idx3:
        fails.append("lead stepping must not move Fleece 1-3")

    opus3 = _bound_opus(s3)
    if opus3 is None or opus3.radio_callsign != "Fleece 1-3":
        fails.append(f"bound resolve for dash-3 should be Fleece 1-3, got {opus3}")
    elif opus3.party_seats != (3,) or atc_phrase.flight_ship_count(opus3) != 1:
        fails.append(f"dash-3 party should be one ship, got {opus3.party_seats}")
    opus1 = _bound_opus(s1)
    if opus1 is None or 3 in (opus1.party_seats or ()):
        fails.append(f"flight must drop seat 3 while split, got {opus1}")
    if opus1 is not None and opus1.radio_callsign != "Fleece 1":
        fails.append(f"flight keeps Fleece 1, got {opus1.radio_callsign!r}")

    again = server.handle_intent(s3, _split_body("request_split"))
    if again.get("action") != "acknowledged":
        fails.append(f"repeat split should be a quiet ack, got {again.get('action')}")

    back = server.handle_intent(s3, _split_body("request_rejoin"))
    said = spoken[-1][1].casefold() if spoken else ""
    if back.get("action") == "blocked":
        fails.append(f"rejoin should be approved, got {back}")
    if "rejoin approved" not in said or "fleece one tree" not in said:
        fails.append(f"rejoin TX should address Fleece one tree, got {said!r}")
    if "continue as fleece one" not in said:
        fails.append(f"rejoin TX should hand back to Fleece one, got {said!r}")
    if s3.engine is not s1.engine:
        fails.append("dash-3 should share the flight timeline after rejoin")
    if s3.callsign != "Fleece 1" or s3.party is not None:
        fails.append(f"rejoined callsign should be Fleece 1, got {s3.callsign!r}")
    if (back.get("flow_state") or {}).get("flight_split"):
        fails.append("rejoined Fly status must drop flight_split")
    if server.splits:
        fails.append(f"split registry should be empty, got {server.splits}")
    server.hub.stop()
    return fails


def test_split_element_nested() -> list[str]:
    """3-4 split as an element; 4 then splits alone; both rejoin in any order."""
    fails: list[str] = []
    server = atc_server.AtcServer(
        _host_config(), AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    s1, s2, s3, s4 = _four_ship(server)
    out = server.handle_intent(s3, _split_body("request_split", party="element"))
    if out.get("action") == "blocked":
        return [f"element split should be approved, got {out}"]
    if s3.engine is not s4.engine or s3.engine is s1.engine:
        fails.append("3 and 4 should share one element timeline")
    if s4.callsign != "Fleece 1-3":
        fails.append(f"element callsign is Fleece 1-3 for both, got {s4.callsign!r}")
    opus3 = _bound_opus(s3)
    if opus3 is None or opus3.party_seats != (3, 4):
        fails.append(f"element party seats should be (3, 4), got {opus3}")
    opus1 = _bound_opus(s1)
    if opus1 is None or opus1.party_seats != (1, 2):
        fails.append(f"lead element should be (1, 2), got {opus1}")

    out4 = server.handle_intent(s4, _split_body("request_split"))
    if out4.get("action") == "blocked":
        fails.append(f"dash-4 split off the element should be approved, got {out4}")
    if s4.engine is s3.engine:
        fails.append("dash-4 should leave the element timeline")
    if s4.callsign != "Fleece 1-4" or s3.callsign != "Fleece 1-3":
        fails.append(f"callsigns should be 1-3 / 1-4, got {s3.callsign} / {s4.callsign}")
    opus3 = _bound_opus(s3)
    if opus3 is None or opus3.party_seats != (3,):
        fails.append(f"element left with dash-3 only, got {opus3}")

    server.handle_intent(s3, _split_body("request_rejoin"))
    if s3.engine is not s1.engine:
        fails.append("dash-3 should rejoin the flight")
    if s4.engine is s1.engine:
        fails.append("dash-4 is still split until it asks")
    row = next(iter(server.splits.values()), {})
    if row.get("parent") != row.get("root"):
        fails.append(f"orphaned dash-4 split should re-parent to the flight: {row}")
    server.handle_intent(s4, _split_body("request_rejoin"))
    if s4.engine is not s1.engine or server.splits:
        fails.append("dash-4 should be back with the flight")
    if {s.callsign for s in (s1, s2, s3, s4)} != {"Fleece 1"}:
        fails.append("everyone should be Fleece 1 again")
    server.hub.stop()
    return fails


def test_split_tx_failure_and_rehello() -> list[str]:
    """No 'split approved' heard → no split. A reconnect keeps a real split."""
    fails: list[str] = []
    server = atc_server.AtcServer(
        _host_config(), AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 99
    )
    s1, _s2, s3, _s4 = _four_ship(server)
    out = server.handle_intent(s3, _split_body("request_split"))
    if out.get("action") != "blocked":
        fails.append(f"failed TX should block the split, got {out.get('action')}")
    if s3.engine is not s1.engine or server.splits or s3.party:
        fails.append("failed split TX must leave dash-3 with the flight")
    server.hub.stop()

    server2 = atc_server.AtcServer(
        _host_config(), AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    t1, _t2, t3, _t4 = _four_ship(server2, fid=78)
    server2.handle_intent(t3, _split_body("request_split"))
    split_engine = t3.engine
    hello = server2.hello(
        {
            "callsign_override": "Fleece 1",
            "opus_flight_id": 78,
            "opus_seat": 3,
            "radio_fresh": False,
            "prior_session_id": t3.session_id,
        }
    )
    again = server2.get_session(hello["session_id"])
    if again is None or again.engine is not split_engine:
        fails.append("re-hello must stay on the split timeline")
    if str(hello.get("callsign") or "") != "Fleece 1-3":
        fails.append(f"re-hello status should say Fleece 1-3, got {hello.get('callsign')}")
    alone = server2.hello(
        {"callsign_override": "Wild 6", "opus_flight_id": 79, "opus_seat": 1}
    )
    solo = server2.get_session(alone["session_id"])
    if solo is not None:
        blocked = server2.handle_intent(solo, _split_body("request_split"))
        if blocked.get("action") != "blocked":
            fails.append("a lone jet has nobody to split from")
    if t1.engine is split_engine:
        fails.append("lead must not be on the split timeline")
    server2.hub.stop()
    return fails


def test_split_landing_sequence() -> list[str]:
    """Per-ship ILS clearances walk only the ships in the party."""
    fails: list[str] = []
    base = atc_phrase.synthetic_flight_context("Fleece 1")
    base = dataclasses.replace(base, signup_count=4)
    element = atc_phrase.apply_flight_party(
        {
            "_party_seats": [3, 4],
            "_party_callsign": "Fleece 1-3",
            "_party_flight_callsign": "Fleece 1",
        },
        base,
    )
    if element is None or element.radio_callsign != "Fleece 1-3":
        return [f"element context should be Fleece 1-3, got {element}"]
    first = atc_phrase.peek_next_landing_clear_seat(
        element, element.radio_callsign, recovery="instrument", state={}
    )
    nxt = atc_phrase.peek_next_landing_clear_seat(
        element,
        element.radio_callsign,
        recovery="instrument",
        state={"landing_cleared_seats": [3]},
    )
    if (first, nxt) != (3, 4):
        fails.append(f"element ILS should clear 1-3 then 1-4, got {first}, {nxt}")
    rest = atc_phrase.apply_flight_party({"_party_excluded_seats": [3, 4]}, base)
    seq = []
    state: dict = {}
    for _ in range(2):
        seat = atc_phrase.peek_next_landing_clear_seat(
            rest, "Fleece 1", recovery="instrument", state=state
        )
        seq.append(seat)
        state.setdefault("landing_cleared_seats", []).append(seat)
    if seq != [1, 2]:
        fails.append(f"remaining flight should clear 1-1, 1-2, got {seq}")
    single = atc_phrase.apply_flight_party(
        {"_party_seats": [3], "_party_flight_callsign": "Fleece 1"}, base
    )
    if single is None or atc_phrase.peek_next_landing_clear_seat(
        single, single.radio_callsign, recovery="instrument", state={}
    ) is not None:
        fails.append("single-ship split clears with its own callsign, no per-ship walk")
    return fails


def test_split_voice_seat_address() -> list[str]:
    """Dash-3's PC hears its own 1-3 split call; 'element' widens the party."""
    fails: list[str] = []
    ev = voice_intent.evaluate(
        "Nellis Approach, Fleece 1-3, request split, element",
        channel="approach",
        phase="approach",
        callsign="Fleece 1",
        seat=3,
    )
    if not ev.fired or ev.match is None or ev.match.intent != "request_split":
        fails.append(f"dash-3 split call should fire, got {ev.match} / {ev.reason}")
    elif ev.match.slots.get("party") != "element":
        fails.append(f"'element' should set party=element, got {ev.match.slots}")
    ev1 = voice_intent.evaluate(
        "Tower, Fleece 1-3, request split",
        channel="tower",
        phase="approach",
        callsign="Fleece 1",
        seat=3,
    )
    if ev1.match is None or ev1.match.slots.get("party") != "single":
        fails.append(f"plain split should be single ship, got {ev1.match}")
    return fails


def test_tanker_fly_freq_matches_pick() -> list[str]:
    """Blackjack can send Texaco 2; Fly must not show Texaco 1's 322.3."""
    fails: list[str] = []
    rows = [
        {
            "id": 1,
            "callsign": "TEXACO 1",
            "track": "ARLNS",
            "aircraft": "KC-135",
            "freq_mhz": 322.3,
            "boom": True,
        },
        {
            "id": 2,
            "callsign": "TEXACO 2",
            "track": "AR-625H/L",
            "aircraft": "KC-135",
            "freq_mhz": 319.8,
            "boom": True,
        },
    ]
    orig = tanker.fetch_opus_tankers
    tanker.fetch_opus_tankers = lambda *a, **k: list(rows)
    tanker._TANKER_CACHE["exp"] = 0.0
    try:
        cfg = _host_config()
        first = tanker.tanker_freqs_mhz(cfg)
        if not first or abs(float(first[0]) - 322.3) > 0.01:
            fails.append(f"catalog should list Texaco 1 first, got {first}")
        remembered = {
            "tanker_id": 2,
            "tanker_callsign": "TEXACO 2",
            "tanker_track": "AR-625H/L",
        }
        live = tanker.effective_tanker_mhz(remembered, cfg)
        if live is None or abs(float(live) - 319.8) > 0.01:
            fails.append(f"remembered Texaco 2 should be 319.8, got {live}")
        state: dict = {}
        tanker.remember_tanker(state, dict(rows[1]), config=cfg)
        if state.get("tanker_freq_mhz") is None or abs(
            float(state["tanker_freq_mhz"]) - 319.8
        ) > 0.01:
            fails.append(f"remember_tanker stored {state.get('tanker_freq_mhz')}")
        missing = {
            "id": 2,
            "callsign": "TEXACO 2",
            "track": "AR-625H/L",
            "aircraft": "KC-135",
        }
        tanker.remember_tanker(state, missing, config=cfg)
        if state.get("tanker_freq_mhz") is None or abs(
            float(state["tanker_freq_mhz"]) - 319.8
        ) > 0.01:
            fails.append(
                f"remember_tanker should look up 319.8, got {state.get('tanker_freq_mhz')}"
            )

        server = atc_server.AtcServer(
            cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
        )
        hello = server.hello(
            {
                "callsign_override": "Fleece 1",
                "opus_flight_id": 88,
                "opus_seat": 1,
                "radio_fresh": False,
            }
        )
        sess = server.get_session(hello["session_id"])
        if sess is None:
            return fails + ["hello did not create a tanker-freq session"]

        def peel(engine: flow_engine.FlowEngine) -> dict:
            tanker.remember_tanker(engine.state, dict(rows[1]), config=engine.config)
            tanker.enter_tanker_overlay(engine)
            return {"action": "ok", "channel": "blackjack", "freq": 251.0, "text": "texaco two"}

        result = server.run_action(sess, peel, {"radio_fresh": False})
        st = sess.public_status()
        attached = atc_server._attach_fly_status(result, st)
        mhz = attached.get("step_freq_mhz")
        if mhz is None or abs(float(mhz) - 319.8) > 0.01:
            fails.append(f"host Fly freq should be Texaco 2 319.8, got {mhz}")
        if str(attached.get("status_channel") or "").lower() != "tanker":
            fails.append(
                f"status_channel should be tanker, got {attached.get('status_channel')}"
            )
        if abs(float(attached.get("freq") or 0) - 251.0) > 0.01:
            fails.append("TX freq must stay Blackjack, not overwrite Fly tanker UHF")
        fs = st.get("flow_state") or {}
        if fs.get("tanker_freq_mhz") is None or abs(
            float(fs["tanker_freq_mhz"]) - 319.8
        ) > 0.01:
            fails.append(f"flow_state tanker_freq_mhz {fs.get('tanker_freq_mhz')}")
        # Client Fly used to skip host UHF when the shared cursor was still
        # Blackjack / Bandsaw — then catalog[0] (Texaco 1 / 322.3) won.
        local_ch = "blackjack"
        host_ch = str(attached.get("status_channel") or "").strip().lower()
        host_mhz = attached.get("step_freq_mhz")
        on_tanker = bool(attached.get("on_tanker"))
        use_host = host_mhz is not None and (
            on_tanker or not host_ch or host_ch == local_ch
        )
        if not on_tanker:
            fails.append("request tanker should mark on_tanker for the Client Fly page")
        elif not use_host or abs(float(host_mhz) - 319.8) > 0.01:
            fails.append(
                "client Fly must keep Texaco 2 319.8 when local cursor is still C2"
            )
    finally:
        tanker.fetch_opus_tankers = orig
        tanker._TANKER_CACHE["exp"] = 0.0
    return fails


def test_cross_flight_status_isolation() -> list[str]:
    """One flight's tanker / radios / identity must not stick on the Host engine."""
    fails: list[str] = []
    rows = [
        {
            "id": 2,
            "callsign": "TEXACO 2",
            "track": "AR-625H/L",
            "aircraft": "KC-135",
            "freq_mhz": 319.8,
            "boom": True,
        }
    ]
    orig = tanker.fetch_opus_tankers
    tanker.fetch_opus_tankers = lambda *a, **k: list(rows)
    tanker._TANKER_CACHE["exp"] = 0.0
    try:
        cfg = _host_config()
        cfg["opus_flight_id"] = 101
        host_eng = flow_engine.FlowEngine(
            config=cfg,
            persist_state=False,
            mission=copy.deepcopy(MISSION),
            airports=AIRPORTS,
        )
        host_eng.config["callsign_override"] = "HOST BOX"
        server = atc_server.AtcServer(
            cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
        )
        server.host_engine = host_eng
        fleece = server.hello(
            {
                "callsign_override": "Fleece 1",
                "opus_flight_id": 101,
                "opus_seat": 1,
                "radio_fresh": False,
            }
        )
        viper = server.hello(
            {
                "callsign_override": "Viper 3",
                "opus_flight_id": 202,
                "opus_seat": 1,
                "radio_fresh": False,
            }
        )
        sf = server.get_session(fleece["session_id"])
        sv = server.get_session(viper["session_id"])
        if sf is None or sv is None:
            return fails + ["hello did not create both flights"]
        if sf.engine is not host_eng:
            fails.append("Fleece should share the Host Fly engine")
        if sv.engine is host_eng:
            fails.append("Viper must not share Fleece/Host engine")
        idx_v = int(sv.engine.state.get("index") or 0)
        idx_f = int(sf.engine.state.get("index") or 0)

        def peel(engine: flow_engine.FlowEngine) -> dict:
            tanker.remember_tanker(engine.state, dict(rows[0]), config=engine.config)
            tanker.enter_tanker_overlay(engine)
            return {"action": "ok", "channel": "blackjack", "freq": 251.0}

        server.run_action(
            sf,
            peel,
            {
                "tuned_freqs_mhz": [251.25],
                "radio_fresh": True,
                "selected_mhz": 251.25,
            },
        )
        if tanker.tanker_overlay_active(sv.local_state):
            fails.append("Viper local_state inherited Fleece tanker overlay")
        pv = sv.public_status()
        if pv.get("on_tanker"):
            fails.append("Viper Fly status marked on_tanker after Fleece peel")
        if int(sv.engine.state.get("index") or 0) != idx_v:
            fails.append("Viper cursor moved when Fleece went tanker")
        if int(sf.engine.state.get("index") or 0) != idx_f:
            fails.append("Fleece shared C2 cursor stayed parked on tanker")
        if getattr(host_eng, "remote_radios", None) is not None:
            fails.append("Fleece radios stuck on the Host engine after the action")
        if str(host_eng.config.get("callsign_override") or "") != "HOST BOX":
            fails.append(
                f"Host identity became {host_eng.config.get('callsign_override')!r}"
            )
        if str(sv.engine.config.get("callsign_override") or "") == "Fleece 1":
            fails.append("Viper engine stamped with Fleece identity")

        pf = sf.public_status()
        attached = atc_server._attach_fly_status({"action": "ok"}, pf)
        if attached.get("session_id") != sf.session_id:
            fails.append("attached Fly status missing Fleece session_id")
        if attached.get("opus_flight_id") in (202, "202"):
            fails.append("Fleece status carried Viper's flight id")
        if pv.get("session_id") == pf.get("session_id"):
            fails.append("two flights shared a status session_id")

        match = voice_intent.Match(
            intent="bandsaw_check_in",
            kind="step",
            template="bandsaw_check_in",
            confidence=1.0,
            slots={"channel": "bandsaw"},
            transcript="Bandsaw, Fleece 1, checking in",
            normalized="bandsaw fleece 1 checking in",
        )

        def checkin(engine: flow_engine.FlowEngine) -> dict:
            return voice_engine.execute_intent(match, engine)

        server.run_action(sf, checkin, {"radio_fresh": False})
        if int(sf.engine.state.get("index") or 0) != idx_f:
            fails.append("Bandsaw check-in must not move the shared flight cursor")
        if int(sv.engine.state.get("index") or 0) != idx_v:
            fails.append("Viper cursor moved on Fleece Bandsaw check-in")
    finally:
        tanker.fetch_opus_tankers = orig
        tanker._TANKER_CACHE["exp"] = 0.0
    return fails


def test_connect_error_hints() -> list[str]:
    fails: list[str] = []
    timed = atc_net.describe_connect_failure(
        TimeoutError("timed out"),
        "http://192.168.1.9:8766/v1/intent",
        local_ips=["192.168.1.50"],
    )
    if "timed out" not in timed or "Firewall" not in timed:
        fails.append(f"timeout hint: {timed}")
    loop = atc_net.describe_connect_failure(
        TimeoutError("timed out"),
        "http://127.0.0.1:8766/v1/health",
        local_ips=["10.1.10.131"],
    )
    if "this pc" not in loop.casefold():
        fails.append(f"loopback hint: {loop}")
    refused = atc_net.describe_connect_failure(
        OSError("[WinError 10061] connection refused"),
        "http://10.0.0.5:8766/v1/hello",
        local_ips=["10.0.0.8"],
    )
    if "refused" not in refused.casefold():
        fails.append(f"refused hint: {refused}")
    mismatch = atc_net.describe_connect_failure(
        TimeoutError("timed out"),
        "http://192.168.50.20:8766/v1/health",
        local_ips=["10.1.10.131"],
    )
    if "10.1.10.131" not in mismatch or "8766" not in mismatch:
        fails.append(f"subnet hint: {mismatch}")
    sample = (
        "Wireless LAN adapter Wi-Fi:\n"
        "   IPv4 Address. . . . . . . . . . . : 10.1.10.131\n"
        "Ethernet adapter vEthernet (Default Switch):\n"
        "   IPv4 Address. . . . . . . . . . . : 192.168.50.20\n"
    )
    parsed = atc_net._parse_ipconfig(sample)
    ips = [r["ip"] for r in parsed]
    if ips != ["10.1.10.131", "192.168.50.20"]:
        fails.append(f"ipconfig parse: {parsed}")
    return fails


def test_persist_state_off() -> list[str]:
    fails: list[str] = []
    cfg = _host_config()
    eng = flow_engine.FlowEngine(
        config=cfg,
        persist_state=False,
        mission=copy.deepcopy(MISSION),
        airports=AIRPORTS,
    )
    eng.state["index"] = 4
    eng.save_state()
    disk = HERE / "flow_state.json"
    if disk.is_file():
        try:
            data = json.loads(disk.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
        if int(data.get("index") or 0) == 4:
            fails.append("session engine wrote index=4 into shared flow_state.json")
    return fails


def test_injected_radio_gate() -> list[str]:
    fails: list[str] = []
    radio = srs_radio.RadioState(
        source="client", freqs_mhz=[275.8], fresh=True, age_s=0.0
    )
    cfg = _host_config(freq_gate_enabled=True)
    airport = AIRPORTS["nellis"]
    step = {"channel": "ground", "phase": "departure"}
    allowed, msg, result = srs_radio.check_freq_gate(
        cfg, airport, step, radio=radio
    )
    if not allowed or result != "match":
        fails.append(f"client 275.8 should match Ground, got {result} {msg}")
    radio2 = srs_radio.RadioState(
        source="client", freqs_mhz=[132.65], fresh=True, age_s=0.0
    )
    allowed2, _msg2, result2 = srs_radio.check_freq_gate(
        cfg, airport, step, radio=radio2
    )
    if allowed2 or result2 != "mismatch":
        fails.append(f"client VHF should miss Ground, got {result2}")
    eam_cfg = _host_config(freq_gate_eam_enabled=True)
    srs_radio.apply_config(eam_cfg)
    client_sel = srs_radio.RadioState(
        source="client",
        freqs_mhz=[123.625],
        selected_mhz=123.625,
        fresh=True,
        age_s=0.0,
    )
    forced, _mod = srs_radio.maybe_force_eam_tx_freq(
        eam_cfg, 289.4, "AM", radio=client_sel
    )
    if abs(forced - 289.4) > 0.01:
        fails.append(f"VHF selected must not steal UHF TX, got {forced}")
    banked = srs_radio.RadioState(
        source="client",
        freqs_mhz=[327.0, 132.65],
        selected_mhz=132.65,
        fresh=True,
        age_s=0.0,
    )
    kept, _mod_kept = srs_radio.maybe_force_eam_tx_freq(
        eam_cfg, 327.0, "AM", radio=banked
    )
    if abs(kept - 327.0) > 0.01:
        fails.append(
            f"Tower TX must stay on UHF 327.0 while VHF is keyed, got {kept}"
        )
    stale = srs_radio.RadioState(
        source="client",
        freqs_mhz=[132.65],
        selected_mhz=132.65,
        fresh=False,
        age_s=2.0,
    )
    stale_tx, _mod_stale = srs_radio.maybe_force_eam_tx_freq(
        eam_cfg, 327.0, "AM", radio=stale
    )
    if abs(stale_tx - 327.0) > 0.01:
        fails.append(
            f"UHF agency freq must win over a stale VHF selection, got {stale_tx}"
        )
    srs_radio.apply_config(_host_config(freq_gate_eam_enabled=False))
    return fails


def test_secret_redaction_and_session_tts_cap() -> list[str]:
    import tempfile

    fails: list[str] = []
    leaked = atc_phrase.redact_secrets(
        {
            "ok": True,
            "google_credentials": "C:/secret.json",
            "nested": {"atc_token": "abc", "callsign": "Fleece 1"},
        }
    )
    if "google_credentials" in leaked:
        fails.append("google_credentials leaked")
    nested = leaked.get("nested") if isinstance(leaked.get("nested"), dict) else {}
    if "atc_token" in nested:
        fails.append("atc_token leaked")
    if leaked.get("ok") is not True or nested.get("callsign") != "Fleece 1":
        fails.append("redact stripped public fields")

    tmp = Path(tempfile.mkdtemp()) / "tts_usage.json"
    old = atc_phrase._tts_usage_path_override
    atc_phrase._tts_usage_path_override = tmp
    try:
        atc_phrase.record_google_tts_usage(
            "en-US-Neural2-D", "x" * 100, session_id="flight:1:1"
        )
        cfg = {"tts_session_char_cap": 50}
        if not atc_phrase.session_over_google_cap("flight:1:1", cfg):
            fails.append("expected session over cap at 100/50")
        if atc_phrase.session_over_google_cap("flight:2:1", cfg):
            fails.append("other session should still be under cap")
        if atc_phrase.session_over_google_cap("flight:1:1", {"tts_session_char_cap": 0}):
            fails.append("cap 0 should disable per-pilot limit")
    finally:
        atc_phrase._tts_usage_path_override = old
    return fails


def test_client_auto_play_from_watch() -> list[str]:
    """Flying-PC Watch asks the host to play; a second auto of the same step is refused."""
    fails: list[str] = []
    cfg = _host_config(auto_clearance_enabled=True)
    spoken: list[str] = []

    def tx(job: dict) -> int:
        spoken.append(str(job.get("text") or job.get("callsign") or "tx"))
        return 0

    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=tx
    )
    hello = server.hello(
        {
            "opus_flight_id": 9,
            "opus_seat": 1,
            "opus_flight_label": "WILD 6",
            "radio_fresh": False,
        }
    )
    if hello.get("auto_clearance_enabled") is not True:
        fails.append("hello should advertise host Watch on")
    sess = server.get_session(hello["session_id"])
    if sess is None:
        return fails + ["hello did not create a session"]
    sid = str((sess.engine.current_step() or {}).get("id") or "")
    if not sid:
        return fails + ["mission has no current step id"]
    played = server.handle_command(
        sess, "play", {"step_id": sid, "auto": True, "radio_fresh": False}
    )
    if played.get("action") == "blocked":
        fails.append(f"first auto play should TX, got {played.get('detail')}")
    if str(sess.engine.state.get("last_step_id") or "") != sid:
        fails.append("auto play should stamp last_step_id")
    again = server.handle_command(
        sess, "play", {"step_id": sid, "auto": True, "radio_fresh": False}
    )
    if again.get("action") != "blocked" or "already played" not in str(
        again.get("detail") or ""
    ).lower():
        fails.append(f"second auto play of {sid} should be already-played, got {again}")
    hb = server.heartbeat(sess, {"radio_fresh": False})
    if hb.get("auto_clearance_enabled") is not True:
        fails.append("heartbeat should keep advertising host Watch")
    return fails


def test_client_tanker_chat_gap() -> list[str]:
    """Client continue is refused until the break timer; a provided line TXes once."""
    fails: list[str] = []
    cfg = _host_config()
    spoken: list[str] = []

    def tx(job: dict) -> int:
        spoken.append(str(job.get("text") or ""))
        return 0

    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=tx
    )
    hello = server.hello(
        {
            "opus_flight_id": 11,
            "opus_seat": 1,
            "callsign_override": "WILD 6",
            "radio_fresh": False,
        }
    )
    sess = server.get_session(hello["session_id"])
    if sess is None:
        return ["hello did not create a session"]
    sess.local_state = {
        "tanker_overlay": True,
        "tanker_chat": {
            "session": True,
            "choices": [],
            "next_at": time.time() + 40,
        },
    }
    early = server.handle_command(
        sess,
        "tanker_chat",
        {"continue": True, "auto": True, "radio_fresh": False},
    )
    if early.get("action") != "none":
        fails.append(f"continue while waiting should be none, got {early}")
    if spoken:
        fails.append("host must not TX boom chat during the gap")
    sess.local_state["tanker_chat"] = {
        "session": True,
        "choices": [],
        "next_at": time.time() - 1,
    }
    # A boom line that asks a question holds the bit open for the pilot
    # instead of arming another opener on top of him.
    question = "Coffee holding up okay up there?"
    played = server.handle_command(
        sess,
        "tanker_chat",
        {
            "continue": True,
            "auto": True,
            "text": question,
            "radio_fresh": False,
        },
    )
    got = str(played.get("text") or "")
    if question not in got:
        fails.append(f"client-generated boom line should TX, got {played}")
    row = (sess.local_state or {}).get("tanker_chat") or {}
    if row.get("next_at") is not None or row.get("awaiting") != "react":
        fails.append(f"a boom question should wait for the pilot, got {row}")

    # A line that closes itself out arms the next gap.
    sess.local_state["tanker_chat"] = {
        "session": True,
        "choices": [],
        "next_at": time.time() - 1,
    }
    line = "Boom's showing a green light back here."
    played = server.handle_command(
        sess,
        "tanker_chat",
        {
            "continue": True,
            "auto": True,
            "text": line,
            "radio_fresh": False,
        },
    )
    if line not in str(played.get("text") or ""):
        fails.append(f"client-generated boom line should TX, got {played}")
    row = (sess.local_state or {}).get("tanker_chat") or {}
    try:
        nxt = float(row.get("next_at") or 0)
    except (TypeError, ValueError):
        nxt = 0.0
    if nxt <= time.time():
        fails.append("host should arm the next boom-chat gap after TX")
    return fails


def test_client_boom_reply_tx() -> list[str]:
    """A Client-written boom reply TXes on the Host, even with Host LLM off."""
    fails: list[str] = []
    spoken: list[str] = []

    def tx(job: dict) -> int:
        spoken.append(str(job.get("text") or ""))
        return 0

    server = atc_server.AtcServer(
        _host_config(), AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=tx
    )
    hello = server.hello(
        {
            "opus_flight_id": 11,
            "opus_seat": 1,
            "callsign_override": "WILD 6",
            "radio_fresh": False,
        }
    )
    sess = server.get_session(hello["session_id"])
    if sess is None:
        return ["hello did not create a session"]
    reply = "Ha — sandwiches and a bad movie. What's your go-to snack, sir?"
    sess.local_state = {
        "tanker_overlay": True,
        "tanker_callsign": "TEXACO 1",
        "tanker_freq_mhz": 317.5,
        "tanker_chat": {
            "session": True,
            "awaiting": "react",
            "choices": [],
            "opener": "What do you usually eat on a long tanker hop?",
        },
    }
    played = server.handle_intent(
        sess,
        {
            "intent": "tanker_chat_reply",
            "kind": "request",
            "transcript": "What do you usually eat on a long tanker hop?",
            "normalized": "what do you usually eat on a long tanker hop",
            "radio_fresh": False,
            "boom_text": reply,
            "boom_state": {
                "tanker_chat": {
                    "session": True,
                    "awaiting": "react",
                    "choices": [],
                    "opener": reply,
                    "source": "ollama",
                    "turns": 1,
                },
                "tanker_chat_history": [
                    {"role": "pilot", "text": "lunch?"},
                    {"role": "boom", "text": reply},
                ],
            },
        },
    )
    got = str(played.get("text") or "")
    if reply not in got:
        fails.append(f"client boom reply should TX, got {played}")
    if any("I'll take the regular" in line or "Depends on the day" in line for line in spoken):
        fails.append(f"host must not replace a client boom reply, spoken={spoken}")
    row = (sess.local_state or {}).get("tanker_chat") or {}
    if row.get("source") != "ollama" or row.get("awaiting") != "react":
        fails.append(f"host should keep the client boom-chat state, got {row}")
    return fails


def test_voice_tanker_chat_updates_flow_state() -> list[str]:
    """Voice start/stop must land on the seat flow_state Fly paints from."""
    fails: list[str] = []
    spoken: list[str] = []

    def tx(job: dict) -> int:
        spoken.append(str(job.get("text") or ""))
        return 0

    server = atc_server.AtcServer(
        _host_config(), AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=tx
    )
    hello = server.hello(
        {
            "opus_flight_id": 11,
            "opus_seat": 1,
            "callsign_override": "WILD 6",
            "radio_fresh": False,
        }
    )
    sess = server.get_session(hello["session_id"])
    if sess is None:
        return ["hello did not create a session"]
    sess.local_state = {
        "tanker_overlay": True,
        "tanker_callsign": "TEXACO 1",
        "tanker_freq_mhz": 317.5,
    }
    started = server.handle_intent(
        sess,
        {
            "intent": "tanker_chat_start",
            "kind": "request",
            "transcript": "how's it going",
            "normalized": "how's it going",
            "radio_fresh": False,
        },
    )
    fs = started.get("flow_state") if isinstance(started.get("flow_state"), dict) else {}
    row = fs.get("tanker_chat") if isinstance(fs.get("tanker_chat"), dict) else {}
    if not row.get("session"):
        fails.append(f"voice start should set tanker_chat.session on flow_state, got {fs}")
    stopped = server.handle_intent(
        sess,
        {
            "intent": "tanker_chat_stop",
            "kind": "request",
            "transcript": "talk later",
            "normalized": "talk later",
            "radio_fresh": False,
        },
    )
    fs2 = stopped.get("flow_state") if isinstance(stopped.get("flow_state"), dict) else {}
    if fs2.get("tanker_chat"):
        fails.append(f"voice stop should clear tanker_chat on flow_state, got {fs2}")
    return fails


def _ship(uid: str, callsign: str, **extra: object) -> dict:
    unit = {
        "type": "air",
        "id": uid,
        "name": callsign,
        "unitCallsign": callsign,
        "groupName": "VIPER 1",
        "objectName": "F-16C_50",
        "lat": 37.2,
        "lon": -115.7,
    }
    unit.update(extra)
    return unit


def test_flight_match_prefers_caller_then_lead() -> list[str]:
    """
    Alpha check was reading the last jet in the flight.

    A 4-ship all matches 'VIPER 1'. Dash-4 sits first in the snapshot, which
    is the order LoGetWorldObjects often yields, and used to win the tie.
    """
    fails: list[str] = []
    # Trail first, lead last — the old stable sort returned dash-4.
    units = [
        _ship("40", "Viper 1-4", lat=37.40),
        _ship("30", "Viper 1-3", lat=37.30),
        _ship("20", "Viper 1-2", lat=37.20),
        _ship("10", "Viper 1-1", lat=37.10),
    ]
    lead = atc_phrase.match_caoc_unit_for_flight(units, callsign="VIPER 1", config={})
    if not lead or str(lead.get("id")) != "10":
        fails.append(f"untagged flight should be the lead, got {lead}")
    seat2 = atc_phrase.match_caoc_unit_for_flight(
        units, callsign="VIPER 1", config={"opus_seat": 2}
    )
    if not seat2 or str(seat2.get("id")) != "20":
        fails.append(f"seat 2 should be dash-2, got {seat2}")
    packed = [
        _ship("44", "VIPER 14"),
        _ship("43", "VIPER 13"),
        _ship("42", "VIPER 12"),
        _ship("41", "VIPER 11"),
    ]
    packed_lead = atc_phrase.match_caoc_unit_for_flight(
        packed, callsign="VIPER 1", config={}
    )
    if not packed_lead or str(packed_lead.get("id")) != "41":
        fails.append(f"packed callsign should be VIPER 11, got {packed_lead}")
    # No per-ship label: DCS lead still has the lowest unit id.
    unlabeled = [
        _ship("400", "trail", unitCallsign="", name="trail", lat=37.4),
        _ship("300", "three", unitCallsign="", name="three", lat=37.3),
        _ship("200", "two", unitCallsign="", name="two", lat=37.2),
        _ship("100", "lead", unitCallsign="", name="lead", lat=37.1),
    ]
    by_id = atc_phrase.match_caoc_unit_for_flight(
        unlabeled, callsign="VIPER 1", config={}
    )
    if not by_id or str(by_id.get("id")) != "100":
        fails.append(f"unlabeled flight should follow lowest id, got {by_id}")
    named = atc_phrase.match_caoc_unit_for_flight(
        units,
        callsign="VIPER 1",
        config={"opus_user_name": "Sterling"},
    )
    # No seat and no unique pilot — still the lead, not dash-4.
    if not named or str(named.get("id")) != "10":
        fails.append(f"unknown caller should stay the lead, got {named}")
    units[0]["pilotName"] = "Sterling"
    caller = atc_phrase.match_caoc_unit_for_flight(
        units, callsign="VIPER 1", config={"opus_user_name": "Sterling"}
    )
    if not caller or str(caller.get("id")) != "40":
        fails.append(f"unique pilot name should be that jet, got {caller}")
    # Seat still beats a wingman's name when the caller is dash-2.
    seated = atc_phrase.match_caoc_unit_for_flight(
        units,
        callsign="VIPER 1",
        config={"opus_user_name": "Sterling", "opus_seat": 2},
    )
    if not seated or str(seated.get("id")) != "20":
        fails.append(f"seat should beat another ship's pilot name, got {seated}")
    strict = atc_phrase.match_caoc_unit_for_flight(
        units, callsign="VIPER 1", config={}, allow_lead=False
    )
    if strict is not None:
        fails.append(f"requestor match without a seat should not guess lead, got {strict}")
    return fails


def test_dope_and_rangeback_use_requestor() -> list[str]:
    """
    Dash-4 asks. Dash-2 is closer to the group, and the client fix is the lead.
    Bogey dope and rangeback still answer from dash-4.
    """
    import voice_actions

    fails: list[str] = []
    bandit = (37.0, -115.0)
    lead = (37.50, -115.0)
    dash2 = (37.10, -115.0)
    dash4 = (37.80, -115.0)
    radar = {
        "units": [
            _ship("40", "Viper 1-4", lat=dash4[0], lon=dash4[1], coalition="blue", affiliation="FRIENDLY"),
            _ship("20", "Viper 1-2", lat=dash2[0], lon=dash2[1], coalition="blue", affiliation="FRIENDLY"),
            _ship("10", "Viper 1-1", lat=lead[0], lon=lead[1], coalition="blue", affiliation="FRIENDLY"),
            {
                "id": "bandit",
                "type": "air",
                "name": "Ivan 11",
                "objectName": "MiG-29S",
                "coalition": "red",
                "affiliation": "UNKNOWN",
                "lat": bandit[0],
                "lon": bandit[1],
                "altMeters": 8000,
                "headingDeg": 180,
            },
        ]
    }
    cfg = {
        "opus_seat": 4,
        "picture_max_range_nm": 200,
        atc_phrase.OWNSHIP_SEAT_BOUND_KEY: True,
        atc_phrase.OWNSHIP_SEAT_LL_KEY: [lead[0], lead[1]],
    }
    orig_fetch = atc_phrase.fetch_caoc_radar
    orig_qnh = atc_phrase.metar_altimeter_inhg
    atc_phrase.fetch_caoc_radar = lambda *_a, **_k: radar  # type: ignore[method-assign]
    atc_phrase.metar_altimeter_inhg = lambda *_a, **_k: None  # type: ignore[method-assign]
    try:
        dope, _g = voice_actions.build_bogey_dope_reply(
            cfg, AIRPORTS["nellis"], "VIPER 1", agency="Bandsaw"
        )
        back, _g2 = voice_actions.build_rangeback_reply(
            cfg, AIRPORTS["nellis"], "VIPER 1", agency="Bandsaw"
        )
    finally:
        atc_phrase.fetch_caoc_radar = orig_fetch  # type: ignore[method-assign]
        atc_phrase.metar_altimeter_inhg = orig_qnh  # type: ignore[method-assign]
    far = atc_phrase.speak_natural_number(
        max(0, int(round(atc_phrase._haversine_nm(dash4[0], dash4[1], bandit[0], bandit[1]))))
    )
    near = atc_phrase.speak_natural_number(
        max(0, int(round(atc_phrase._haversine_nm(dash2[0], dash2[1], bandit[0], bandit[1]))))
    )
    lead_say = atc_phrase.speak_natural_number(
        max(0, int(round(atc_phrase._haversine_nm(lead[0], lead[1], bandit[0], bandit[1]))))
    )
    # Bearing "one six eight" contains the close ship's range word, so match
    # the range clause itself.
    if f", {far}," not in dope.casefold():
        fails.append(f"bogey dope should be dash-4 ({far}), got {dope}")
    if f"range {far}" not in back.casefold() or f"range {near}" in back.casefold():
        fails.append(f"rangeback should be dash-4 ({far}), not dash-2 ({near}), got {back}")
    if lead_say == far:
        fails.append("test geometry collapsed lead and dash-4")
    return fails


def test_wild6_ownship_and_shared_cursor() -> list[str]:
    fails: list[str] = []
    if not atc_phrase.same_flight_callsign("WILD 6", "WILD 61"):
        fails.append("WILD 6 should match CAOC WILD 61")
    if not atc_phrase.same_flight_callsign("WILD 6 · KLSV DCT", "WILD 6-1"):
        fails.append("picker label should match WILD 6-1")
    if atc_phrase.same_flight_callsign("WILD 6", "VIPER 1"):
        fails.append("WILD 6 must not match VIPER 1")
    if atc_phrase.clean_flight_callsign("WILD 6 · seat 1") != "WILD 6":
        fails.append("clean_flight_callsign should take the first bit")

    units = [
        {
            "type": "air",
            "id": "viper",
            "name": "Viper",
            "flightLabel": "VIPER 11",
            "xMeters": 0,
            "zMeters": 0,
        },
        {
            "type": "air",
            "id": "wild",
            "name": "Wild",
            "flightLabel": "WILD 61",
            "xMeters": 10,
            "zMeters": 10,
        },
    ]
    own = atc_phrase.match_caoc_unit_for_flight(
        units,
        callsign="WILD 6",
        config={"opus_flight_label": "WILD 6 · KLSV"},
    )
    if not own or str(own.get("id")) != "wild":
        fails.append(f"ownship should be WILD 61, got {own}")

    by_pilot = atc_phrase.match_caoc_unit_for_flight(
        [
            {
                "type": "air",
                "id": "wrong-cs",
                "name": "F-16C_50",
                "flightLabel": "HOBO 11",
                "pilotName": "Sterling",
                "xMeters": 0,
                "zMeters": 0,
            },
            {
                "type": "air",
                "id": "other",
                "name": "Viper",
                "flightLabel": "VIPER 11",
                "xMeters": 1,
                "zMeters": 1,
            },
        ],
        callsign="WILD 6",
        config={"opus_user_name": "Sterling"},
    )
    if not by_pilot or str(by_pilot.get("id")) != "wrong-cs":
        fails.append(f"pilot-name fallback should find Sterling, got {by_pilot}")

    tagged = atc_phrase.match_caoc_unit_for_flight(
        [
            {
                "type": "air",
                "id": "viper",
                "name": "Sterling",
                "flightLabel": "VIPER 11",
                "opusFlightId": 99,
                "xMeters": 0,
                "zMeters": 0,
            },
            {
                "type": "air",
                "id": "wild",
                "name": "Wild",
                "flightLabel": "WILD 61",
                "opusFlightId": 42,
                "xMeters": 10,
                "zMeters": 10,
            },
        ],
        callsign="WILD 6",
        config={"opus_flight_id": 42, "opus_user_name": "Sterling"},
    )
    if not tagged or str(tagged.get("id")) != "wild":
        fails.append(f"opusFlightId must beat another flight's pilot name, got {tagged}")

    host_eng = flow_engine.FlowEngine(
        config=_host_config(),
        persist_state=False,
        mission=copy.deepcopy(MISSION),
        airports=AIRPORTS,
    )
    idx0 = int(host_eng.state.get("index") or 0)
    server = atc_server.AtcServer(
        _host_config(), AIRPORTS, lambda: copy.deepcopy(MISSION)
    )
    server.host_engine = host_eng
    hello = server.hello(
        {
            "opus_flight_id": 42,
            "opus_seat": 1,
            "opus_flight_label": "WILD 6 · KLSV DCT · seat 1",
            "opus_user_name": "tester",
            "radio_fresh": False,
        }
    )
    if str(hello.get("callsign") or "") != "WILD 6":
        fails.append(f"hello callsign should be WILD 6, got {hello.get('callsign')}")
    sess = server.get_session(hello["session_id"])
    if sess is None:
        return fails + ["hello did not create a Wild 6 session"]
    if sess.engine is not host_eng:
        fails.append("dedicated host should share the Fly engine with the only client")
    server.handle_command(sess, "seek_relative", {"delta": 1, "radio_fresh": False})
    if int(host_eng.state.get("index") or 0) == idx0:
        fails.append("client Step should move the host Fly cursor")
    return fails


def test_seat_position_beats_host_feed() -> list[str]:
    """
    The host must gate on the client's fix, never on its own map / CAOC feed.

    Host Fly seeing a parked contact 0.8 NM out is what fired the 12 NM tower
    handoff and the 6 NM landing clearance on a jet still 38 NM from Nellis.
    """
    fails: list[str] = []
    cfg = _host_config(ownship_from_map=True)
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    hello = server.hello({"callsign_override": "Fleece 1", "opus_flight_id": 707})
    sess = server.get_session(hello["session_id"])
    if sess is None:
        return ["no session"]
    nellis = AIRPORTS["nellis"]
    field = runway_position.airport_field_latlon(nellis)

    # Host-side feed says the jet is on the field, and a stale cached fix agrees.
    parked = [field[0] + 0.012, field[1]]
    atc_phrase.write_ownship_inject(
        lat=parked[0], lon=parked[1], alt_ft_agl=0, heading_deg=210,
        speed_kt=0, callsign="Fleece 1", airport=nellis,
    )
    sess.engine.state["ownship_ll"] = list(parked)
    sess.engine.state["ownship_ll_t"] = time.time()
    try:
        # Client reports 38 NM out on the KRYSS side.
        inbound = (36.79, -114.72)
        sess.apply_ownship({"ownship_ll": [inbound[0], inbound[1]]})
        with atc_server._session_engine_binding(sess):
            dist = runway_position.ownship_distance_nm(
                nellis, config=sess.engine.config, state=sess.engine.state
            )
        if dist is None or abs(dist - 36.5) > 2.0:
            fails.append(f"host should gate on the client's 38 NM fix, got {dist}")

        # No client fix at all must hold the gates, not fall back to the host.
        sess.apply_ownship({"ownship_ll": None})
        with atc_server._session_engine_binding(sess):
            blind = runway_position.ownship_distance_nm(
                nellis, config=sess.engine.config, state=sess.engine.state
            )
        if blind is not None:
            fails.append(f"no client fix should read as unknown, got {blind}")
        trig = runway_position.resolve_step_trigger(
            {"template": "clear_land", "trigger": {"when": "inside"}},
            mission=MISSION,
            state={"approach_plan": {"pattern": "instrument"}},
        )
        held, _why = runway_position.within_nm_held(trig, blind)
        if held:
            fails.append("landing clearance must not fire without a position")

        # Outside the binding the host's own feed is fine again (solo Fly).
        solo = runway_position.ownship_distance_nm(
            nellis, config=sess.engine.config, state={}
        )
        if solo is None or solo > 3.0:
            fails.append(f"host solo Fly should still use its own feed, got {solo}")
    finally:
        atc_phrase.clear_ownship_inject()
    return fails


def test_client_sends_its_own_fix() -> list[str]:
    """Every client request carries this PC's fix so the host can gate on it."""
    fails: list[str] = []
    import atc_client

    cfg = _host_config(atc_role="client", ownship_from_map=True)
    nellis = AIRPORTS["nellis"]
    atc_phrase.write_ownship_inject(
        lat=36.79, lon=-114.72, alt_ft_agl=17000, heading_deg=210,
        speed_kt=400, callsign="Fleece 1", airport=nellis,
    )
    try:
        payload = atc_client._radio_payload(cfg)
        if "ownship_ll" not in payload:
            fails.append("radio payload should always carry ownship_ll")
        ll = payload.get("ownship_ll")
        if not isinstance(ll, list) or len(ll) != 2:
            fails.append(f"client should send its fix, got {ll}")
        elif abs(ll[0] - 36.79) > 0.01 or abs(ll[1] + 114.72) > 0.01:
            fails.append(f"client sent the wrong fix: {ll}")
    finally:
        atc_phrase.clear_ownship_inject()

    # Route Tester drive_fly still reports when "map is my jet" is off.
    cfg_off = _host_config(atc_role="client", ownship_from_map=False)
    atc_phrase.write_ownship_inject(
        lat=36.79, lon=-114.72, alt_ft_agl=17000, heading_deg=210,
        speed_kt=400, callsign="Fleece 1", airport=nellis,
    )
    try:
        via_inject = atc_client._radio_payload(cfg_off).get("ownship_ll")
        if not isinstance(via_inject, list) or abs(via_inject[0] - 36.79) > 0.01:
            fails.append(f"drive_fly inject should still report to host: {via_inject}")
    finally:
        atc_phrase.clear_ownship_inject()

    # Unknown position sends an explicit null, not a missing key.
    blind = atc_client._radio_payload(cfg_off)
    if "ownship_ll" not in blind:
        fails.append("unknown position should still send the key")
    elif blind.get("ownship_ll") is not None:
        fails.append(f"unknown position should send null, got {blind.get('ownship_ll')}")
    return fails


def _solo_engine(callsign: str, flight_id: int) -> flow_engine.FlowEngine:
    cfg = _host_config()
    cfg["callsign_override"] = callsign
    cfg["opus_flight_id"] = flight_id
    cfg["dry_run"] = True
    cfg["takeoff_offer_chance"] = 0
    eng = flow_engine.FlowEngine(
        config=cfg,
        persist_state=False,
        mission=copy.deepcopy(MISSION),
        airports=AIRPORTS,
    )
    eng.flow_key = f"flight:{flight_id}"
    return eng


def _seek_template(engine: flow_engine.FlowEngine, template: str) -> None:
    for i, step in enumerate(engine.steps):
        if str(step.get("template") or "") == template:
            engine.seek(i)
            return
    raise AssertionError(f"no step {template}")


def test_departure_runway_sequencing() -> list[str]:
    """Second flight holds short until the first is cleared and rolling."""
    fails: list[str] = []
    lead = _solo_engine("Fleece 1", 101)
    trail = _solo_engine("Viper 3", 202)
    lead.state["departure_runway"] = "21R"
    trail.state["departure_runway"] = "21R"
    lead.list_departure_peers = lambda: [trail]
    trail.list_departure_peers = lambda: [lead]
    _seek_template(lead, "lineup")
    _seek_template(trail, "lineup")
    first = lead.play_id("twr_lineup")
    if "line up" not in str(first.get("text") or "").lower():
        fails.append(f"lead should get LUAW: {first}")
        return fails
    second = trail.play_id("twr_lineup")
    text = str(second.get("text") or "")
    if "hold short" not in text.lower() or "Tower" not in text:
        fails.append(f"trail should hold short on Tower: {second}")
    if "line up" in text.lower() or "rolling" in text.lower():
        fails.append(f"trail must not LUAW or rolling while pad occupied: {text}")
    if not trail.state.get("departure_hold_short"):
        fails.append("trail should remember departure_hold_short")
    if str((trail.current_step() or {}).get("template") or "") != "lineup":
        fails.append(f"trail cursor should stay on lineup: {trail.current_step()}")
    lead.state["last_tx_template"] = "clear_takeoff"
    trail.state.pop("awaiting_readback", None)
    trail.state["last_tx_at"] = 0.0
    released = trail.maybe_release_departure_hold()
    rel_text = str((released or {}).get("text") or "")
    if "line up" not in rel_text.lower():
        fails.append(f"after takeoff clearance trail should auto LUAW: {released}")
    other = _solo_engine("Bones 2", 303)
    other.state["departure_runway"] = "03L"
    other.list_departure_peers = lambda: [lead]
    lead.state["last_tx_template"] = "lineup"
    lead.state["departure_runway"] = "21R"
    _seek_template(other, "lineup")
    other_tx = other.play_id("twr_lineup")
    if "line up" not in str(other_tx.get("text") or "").lower():
        fails.append(f"different runway must not hold short: {other_tx}")
    same = _solo_engine("Fleece 1", 101)
    same.flow_key = lead.flow_key
    same.state["departure_runway"] = "21R"
    same.list_departure_peers = lambda: [lead]
    lead.state["last_tx_template"] = "lineup"
    _seek_template(same, "lineup")
    wing = same.play_id("twr_lineup")
    if "hold short" in str(wing.get("text") or "").lower():
        fails.append(f"same-flight wingman must not hold short: {wing}")
    return fails


def test_sfo_does_not_cross_flights() -> list[str]:
    """One flight on SFO must not send another flight's on-the-go to High Key."""
    fails: list[str] = []
    sfo = _solo_engine("Dagger 1", 404)
    other = _solo_engine("Fleece 1", 101)
    atc_phrase.assign_sfo_plan(
        AIRPORTS["nellis"],
        recovery="sfo_overhead",
        runway="21R",
        mission=sfo.mission,
        state=sfo.state,
    )
    other.state["active_recovery"] = "tactical_overhead"
    other.state["approach_plan"] = {"pattern": "tactical_overhead", "runway": "21R"}
    other.state["awaiting_on_the_go"] = True
    other.state["landing_intent"] = "low_approach"
    other.state["last_tx_template"] = "clear_land"
    text = atc_phrase.build_go_around(
        AIRPORTS["nellis"],
        "Fleece 1",
        "21R",
        mission=other.mission,
        state=other.state,
    )
    if "high key" in text.lower():
        fails.append(f"non-SFO flight got High Key: {text}")
    if str(sfo.mission.get("active_recovery") or "") == "sfo_overhead":
        fails.append("SFO must not stamp the session mission recovery")
    sfo_text = atc_phrase.build_go_around(
        AIRPORTS["nellis"],
        "Dagger 1",
        "21R",
        mission=sfo.mission,
        state=sfo.state,
    )
    if "high key" not in sfo_text.lower():
        fails.append(f"real SFO on-the-go should report High Key: {sfo_text}")
    return fails


def test_host_config_not_polluted_by_client_flight() -> list[str]:
    """
    Host Fly shares its config dict with host_engine. unique_flow_sessions must
    not stamp a Client Opus flight onto that dict (top bar / 404 probe source).
    """
    fails: list[str] = []
    cfg = _host_config(opus_backend_url="https://opus.example/backend")
    cfg["opus_user_name"] = "Turtle"
    host_eng = flow_engine.FlowEngine(
        config=cfg,
        persist_state=False,
        mission=copy.deepcopy(MISSION),
        airports=AIRPORTS,
    )
    server = atc_server.AtcServer(
        cfg, AIRPORTS, lambda: copy.deepcopy(MISSION), transmit_fn=lambda _j: 0
    )
    server.host_engine = host_eng
    server.hello(
        {
            "callsign_override": "RAZOR 1",
            "opus_flight_id": 909,
            "opus_seat": 1,
            "opus_flight_label": "RAZOR 1",
            "radio_fresh": False,
        }
    )
    reps = server.unique_flow_sessions()
    if len(reps) != 1:
        fails.append(f"expected 1 unique flow, got {len(reps)}")
    if cfg.get("opus_flight_id") not in (None, ""):
        fails.append(
            f"Host config should stay flight-less, got opus_flight_id={cfg.get('opus_flight_id')}"
        )
    if cfg.get("opus_seat") not in (None, ""):
        fails.append(f"Host config should not inherit seat, got {cfg.get('opus_seat')}")
    if str(cfg.get("callsign_override") or "").strip():
        fails.append(
            f"Host config should not inherit callsign, got {cfg.get('callsign_override')}"
        )
    if atc_net.role_of(cfg) != "host":
        fails.append(f"Host role should stay host after unique_flow, got {cfg.get('atc_role')}")
    sess = reps[0] if reps else None
    if sess is not None:
        with atc_server._session_engine_binding(sess):
            if atc_phrase.configured_opus_flight_id(sess.engine.config) != 909:
                fails.append("bound seat should see client flight_id 909")
            if atc_net.role_of(sess.engine.config) != "host":
                fails.append(
                    f"bound seat must keep Host role for local SRS TX, got "
                    f"{sess.engine.config.get('atc_role')}"
                )
            srs = atc_net.effective_srs_host(
                {"srs_host": atc_net.SQUADRON_SRS_HOST},
                sess.engine.config,
            )
            if srs != atc_net.HOST_LOCAL_SRS_HOST:
                fails.append(
                    f"Host bound TX must target {atc_net.HOST_LOCAL_SRS_HOST}, got {srs}"
                )
        if cfg.get("opus_flight_id") not in (None, ""):
            fails.append("Host config flight_id leaked after session bind")
        if atc_net.role_of(cfg) != "host":
            fails.append(
                f"Host role should restore after bind, got {cfg.get('atc_role')}"
            )
    # Host without a selected flight must not scan Opus by username.
    ctx = atc_phrase.resolve_active_opus_flight(cfg)
    if ctx is None or str(getattr(ctx, "radio_callsign", "") or "") != "HOST":
        fails.append(
            f"Host with no flight_id should use synthetic HOST, got "
            f"{None if ctx is None else ctx.radio_callsign}"
        )
    return fails


def main() -> int:
    tests = (
        test_session_key,
        test_hello_callsign_not_host_synthetic,
        test_client_map_fp_used_on_host,
        test_bound_seat_tx_callsign_not_host,
        test_hello_reclaims_identity_upgrade,
        test_connect_error_hints,
        test_persist_state_off,
        test_injected_radio_gate,
        test_channel_parallel_and_fifo,
        test_host_hub_pins_local_srs,
        test_host_tx_failure_keeps_cursor_and_last_tx,
        test_bandsaw_checkout_display_and_tx_failure,
        test_session_isolation,
        test_clear_flight_cache_scoped,
        test_flight_shared_cursor,
        test_element_tanker_peel,
        test_split_single_ship_and_rejoin,
        test_split_element_nested,
        test_split_tx_failure_and_rehello,
        test_split_landing_sequence,
        test_split_voice_seat_address,
        test_tanker_fly_freq_matches_pick,
        test_cross_flight_status_isolation,
        test_client_freq_gate,
        test_empty_radio_snapshot_keeps_bank,
        test_secret_redaction_and_session_tts_cap,
        test_client_auto_play_from_watch,
        test_client_tanker_chat_gap,
        test_client_boom_reply_tx,
        test_voice_tanker_chat_updates_flow_state,
        test_flight_match_prefers_caller_then_lead,
        test_dope_and_rangeback_use_requestor,
        test_wild6_ownship_and_shared_cursor,
        test_seat_position_beats_host_feed,
        test_client_sends_its_own_fix,
        test_host_config_not_polluted_by_client_flight,
        test_departure_runway_sequencing,
        test_sfo_does_not_cross_flights,
    )
    bad = 0
    for fn in tests:
        fails = fn()
        if fails:
            bad += len(fails)
            for line in fails:
                print(f"  FAIL {fn.__name__}: {line}")
        else:
            print(f"  ok   {fn.__name__}")
    if bad:
        print(f"{bad} failure(s)")
        return 1
    print("check_multi_pilot: all ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
