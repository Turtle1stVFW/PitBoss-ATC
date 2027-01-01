# Architecture

Maintainer overview of how PitBoss is structured and how a mission step becomes an SRS transmission. Operator how-tos stay in [`ATC.md`](ATC.md) and [`TOOLS.md`](TOOLS.md).

## What this repo is

A **Python mission-flow planner** (Tk UI) that builds ATC / C2 radio phrases from Opus flight data and METAR, then transmits them through a patched **DCS-SR-ExternalAudio** binary to a **remote** SRS host (`--ip`). Optional pieces: multi-pilot Host/Client LAN, local Whisper voice control, position-driven auto clearances via drawn airport zones, Stream Deck / HOTAS triggers, and a local F-16C crew chief on the intercom that follows the pilot's own cockpit.

## Layout

| Path | Role |
|------|------|
| `DCS-SR-ExternalAudio.exe` + DLLs | Slim Windows build with remote `--ip` / hostname support |
| `runtimes\win-x64\` | Native Speech / gRPC libs for ExternalAudio |
| `atc\` | Flow planner UI, engine, phrases, voice, Host/Client |
| `tools\` | Zone editor / route-tester map server and geo import helpers |
| `patches\` | Source patches + rebuild notes for ExternalAudio |
| `docs\` | Maintainer docs (this file) |

## Entry points

Launchers live under `atc\`. Setup / Flight Flow / Host all start the same app.

| Launcher | Starts | Notes |
|----------|--------|--------|
| `Open-ATC-Setup.cmd` | `flow_ui.py` | Same `MissionPlanner` UI (title “ATC Host”) |
| `Open-Flight-Flow.cmd` | `flow_ui.py` | Same UI (title “ATC Flow”) |
| `Start-ATC-Host.cmd` | `flow_ui.py` | Alias for the dedicated-server Host box |
| `Open-Zone-Editor.cmd` | `tools\zone_server.py` | Map editor on `zone_editor_port` (default 8777) |
| `Open-Route-Tester.cmd` | `tools\zone_server.py --page tester` | Map-jet / route tester (`/tester`) |
| `Install-DCS-Radio-Export.cmd` | `install_dcs_radio_export.py` | DCS Export hook for the frequency gate and the crew chief cockpit feed |
| `Test-Fake-Pilots.cmd` | `fake_pilots.py` | Simulated clients against a local Host |

Stream Deck (and any other button box) is not a folder in this repo. A Website action hits the local control server the running app already opens on `flow_http_port` (default 8765): `http://127.0.0.1:8765/next`, `/back`, `/seek_next`, `/seek_prev`, `/reset`, `/flip`, `/status`, plus `/crewchief/status`, `/crewchief/skip` and `/crewchief/reset` for the crew chief.

`_find_python.cmd` locates `python.exe` with tcl/tk for the other launchers.

## UI modes

Tabs inside one process (`flow_ui.MissionPlanner`), not separate executables:

1. **Plan Flight** — author the sortie timeline (template / custom text / audio file)
2. **Fly** — Play / Back, freq, YOU ARE ON, voice cues, crew chief strip; diagnostics behind Show details
3. **Traffic** — Host-only connected pilots and per-channel TX queues
4. **Setup** — Basics (squadron/identity/TTS), Airbases, Controls, Advanced
5. **Help** — in-app operator docs

**Squadron role** (Setup → Basics): `solo` | `host` | `client` (`atc_role` in config). Solo is the default single-PC path.

Legacy: `atc_ui.py` is an older phrase-board UI; day-to-day use is `flow_ui.py`.

## End-to-end flow (solo)

```mermaid
flowchart TD
  inputs["Fly / HOTAS / hotkeys / :8765 / Stream Deck / voice / zones"] --> engine["FlowEngine"]
  ui["MissionPlanner"] --> engine
  engine -->|"play_step"| phrase["atc_phrase"]
  phrase -->|"transmit / transmit_file"| ea["DCS-SR-ExternalAudio.exe --ip"]
  ea --> srs["SRS host"]
  radios["srs_radio + DCS Export"] -->|"check_freq_gate"| engine
```

Narrative:

1. A trigger calls `FlowEngine.next` / `play_step` (or voice/`play_id`, or a zone auto-fire).
2. External Advance (hotkey, HOTAS, Stream Deck URL, voice step-fire) runs `_freq_gate_or_raise` unless bypassed. On-screen **Play** is not blocked by the gate.
3. `play_step` resolves Opus/METAR and radio params, then `atc_phrase.build_flow_step_phrase` (templates via `build_template_text`, or custom text / file).
4. `FlowEngine.emit_radio` calls `atc_phrase.transmit` or `transmit_file`, which launches ExternalAudio with `--ip={airport srs_host}` on the step frequency.
5. Local HTTP `start_http_server` on `flow_http_port` (8765) exposes `/next`, `/back`, `/seek`, `/reset`, `/flip`, `/status` for Stream Deck and scripts.

## Host / Client

```mermaid
flowchart LR
  subgraph solo [Solo]
    sUi["flow_ui + FlowEngine"] --> sTx["local ExternalAudio"]
  end
  subgraph hostSide [Host]
    hUi["flow_ui + AtcServer :8766"] --> hub["ChannelTxHub"]
    hub --> hTx["Host ExternalAudio"]
    hUi --> shared["FlowEngine per flow_key"]
  end
  subgraph clientSide [Client]
    cUi["flow_ui + AtcClient"] -->|"intent / next / radios"| hUi
    cProxy["ClientEngineProxy :8765"] --> cUi
  end
```

- **`session_key`** (`atc_net.session_key`) — per seat: radios, TTS cap, Traffic row.
- **`flow_key`** (`atc_net.flow_key`) — shared timeline cursor for the same Opus flight.
- Host runs `AtcServer` + `PilotSession`s; TX is queued through `ChannelTxHub` (Ground serializes; other agencies can overlap Ground).
- Clients run STT / hotkeys locally and POST to the Host. They do **not** transmit ATC via ExternalAudio.
- Auth: shared `atc_token` (`X-ATC-Token`). Operator setup: [`ATC.md`](ATC.md) (Multi-pilot).

## Voice pipeline

```mermaid
flowchart LR
  ptt["PTT"] --> mic["mic_capture"]
  mic --> stt["Transcriber faster-whisper"]
  stt --> eval["voice_intent.evaluate"]
  eval --> nlu["optional voice_nlu.classify"]
  eval --> exec["voice_engine.execute_intent"]
  nlu --> exec
  exec --> eng["FlowEngine / replies / tanker"]
```

`VoiceController` owns listen/transcribe. Grammar and addressing live in `voice_intent`; optional LLM remap (`voice_nlu`) only maps onto allowed intents and never invents clearances. On a Client, matched intents are forwarded to the Host for TX. Phrase tables and gates: [`ATC.md`](ATC.md) (Voice control).

## Crew chief (F-16C intercom)

```mermaid
flowchart LR
  lua["ATC-CockpitExport.lua in the DCS client"] -->|"UDP 127.0.0.1:8768"| link["cockpit_link.CockpitLink"]
  iptt["Intercom PTT"] --> vc["VoiceController intercom route"]
  vc -->|"on_intercom(text)"| chief["crew_chief.CrewChief"]
  link -->|"argument changes"| chief
  script["crew_chief/f16c.json"] --> chief
  chief -->|"clips"| out["audio_out.AudioPlayer"]
  out --> dev["chosen sound device"]
  chief -->|"status()"| fly["Fly strip + /crewchief/*"]
  chief -->|"ground verb, UDP 127.0.0.1:8769"| hook["ATC-GroundCrewHook.lua"]
  hook -->|"fixed Lua"| menu["DCS radio menu"]
```

Everything in this diagram stays on the pilot's PC. There is no path from it to `FlowEngine.emit_radio`, ExternalAudio, the Host (`AtcClient`) or the DCS server, in either direction, and it behaves the same in solo, Host and Client roles.

- **Cockpit feed.** The Lua script runs in the DCS client's export environment, reads `GetDevice(0):get_argument_value(n)` for the 45 arguments in `CC.ARGS`, and sends changes at about 10 Hz with a full set every second. It also sends height above the ground. It sends values only while the aircraft is `F-16C_50`. `CockpitLink` keeps the latest snapshot, knows whether the feed is fresh, notices a new session (a different aircraft, or mission time going backwards), and can record to and replay from JSONL. Once the jet is more than 15 m above the ground the crew chief stays quiet.
- **Intercom route.** `VoiceController` has two PTT routes, and the first PTT pressed owns the utterance. An intercom utterance is transcribed with the crew chief's Whisper prompt and handed to `on_intercom`. It returns before the frequency gate and never reaches `voice_intent.evaluate`, the readback state or the Host. A button bound to both routes is treated as the intercom. The mic and model start when either voice control or the crew chief is enabled.
- **Script.** `f16c.json` is data: named arguments, named conditions (thresholds on arguments, with `all` / `any`), clip pools with sir / ma'am variants, and steps made of beats. A beat is something the pilot says (`say`, optionally gated by `needs`), something the jet does (`when`, optionally held for `hold` seconds), or a set of movements to call (`calls`). `crew_chief.py` loads and validates it; nothing about the F-16 is in the Python.
- **Matching.** Phrases are keyword sequences matched with small gaps and per-word fuzziness (shared with `voice_intent`), after a `hear_as` map for what Whisper makes of the jargon. A ground crew request is matched first, and only when every word is heard exactly. After that the current step is preferred, then later steps, then earlier ones, then the other anytime calls, so the pilot can go to any check by saying its opener.
- **Gating.** A pilot call whose `needs` are not met gets “standby”, the unmet conditions show on Fly as *Waiting for*, and the answer plays by itself when they become true. `when` beats and `calls` fire from cockpit changes and a 10 Hz tick. Movement already held when a beat starts is not called.
- **Battery.** `intercom_needs` in the script is the condition for the intercom to work (MAIN PWR not OFF). Until it holds, `hear` returns `no_power`, launch calls are not matched or held, and `tick` fires nothing. The only thing he can do on a launch call is play the optional `outside_pool` clip through `AudioPlayer.play(outside=True)`, which runs it through `audio_out.outside_voice` (low-pass, level drop, slap-back) and ignores the INTERCOM knob. A ground crew beat marked `outside_ok` is still heard, and he answers it from outside the jet.
- **Ground crew.** A beat with `"action": "ground"` is matched before the launch checks and only on an exact phrase. `CrewChief` sends the beat's `command` through `ground_crew_link.GroundCrewLink` and acknowledges only when the hook replies `ok`. The hook (`Scripts\Hooks\ATC-GroundCrewHook.lua`) accepts a fixed verb list on loopback UDP, runs Lua written in the hook through `net.dostring_in`, and never executes anything received from the network. When `crew_chief_mute_dcs_voice` is on, the request ends with `mute` and the hook hides the DCS pilot speech folder for a few seconds, clears the player subtitle, cuts the wait for that line short, then restores whatever folder was there. Recent DCS builds need a marked `autoexec.cfg` block before that call is allowed; the installer asks before writing it. The hook looks for the radio menu in its own state, then in `server` (single player), `mission`, and `gui`. On a multiplayer client those `net.dostring_in` calls return nil. The same request is then sent to a marked block in `RadioCommandDialogsPanel.lua`, which listens on `127.0.0.1:8770` inside the radio menu, the same place VAICOM's listener runs. The installer asks before it writes that block. The tanker request is not in this path.
- **App log.** The chief's lines and the outcome of each pilot call go to `app_diag`; the pilot's words do not, in line with the rest of the log.
- **Audio.** `audio_out` decodes MP3/OGG/WAV with PyAV to 44.1 kHz mono and plays through `waveOut` on the selected device from one worker thread. Gain is the Setup volume times the cockpit INTERCOM knob.

## Position / zones

- Drawn areas live in `atc/airports.json`, edited by `tools/zone_server.py` (port `zone_editor_port`, default 8777).
- `runway_position` converts CAOC (or map-jet) tracks to zone containment, dwell, and settled checks.
- Built-in auto clearances (takeoff when in position, monitor tower at EOR) plus any step `trigger` on Plan Flight.
- Field must be `calibrated` (centreline + in-position) for the built-in runway triggers; authored zone triggers do not wait on that flag.
- Details: [`TOOLS.md`](TOOLS.md).

## Data files

| File / dir | Role |
|------------|------|
| `atc/config.json` | From `config.example.json`: Opus, TTS, `flow_file`, ports, Squadron, controls, gates |
| `atc/user_keywords.json` | Per-PC custom step phrases; kept across updates (gitignored, not packed) |
| `atc/airports.json` | Per-field SRS host/freqs, runways, taxi, **zones**, calibrated flag |
| `atc/flows/*.json` | Mission timelines (`steps`, templates, triggers, voice phrases) |
| `atc/approaches/` | VFR recoveries / instrument plates (e.g. Nellis NAFBI rules) |
| `atc/departures/` | SID / Flex visual departure catalogs |
| `atc/fixes.json` | Extra lat/lon for route tokens |
| `atc/nttr_navpoints.json` | Bundled NTTR named points for tester / labels |
| `atc/crew_chief/f16c.json` | Crew chief launch script: phrases, cockpit conditions, clip pools, steps |
| `atc/crew_chief/sounds/`, `captions.json` | Crew chief clips and their words (built by `tools/build_crew_chief_sounds.py`) |
| `atc/secrets/` | Host-only Google TTS JSON (gitignored) |
| `atc/flow_state.json` / related state | Runtime cursor / sticky UI state |
| Repo `global.cfg` / `default.cfg` | Stubs; live SRS mic/UDP settings come from the **installed** SRS Client config |

## Spine APIs

| Layer | Symbols |
|-------|---------|
| UI | `flow_ui.MissionPlanner` |
| Diagnostics | `app_diag` — application troubleshooting log (launch / libraries / network / TX metadata; no radio phrase text) |
| Engine | `FlowEngine.play_step`, `next`, `back`, `reset`, `flip`, `seek*`, `emit_radio`, `_freq_gate_or_raise`; `start_http_server` |
| Phrases / TX | `atc_phrase.build_flow_step_phrase`, `build_template_text`, `synthesize_tts_wav`, `transmit`, `transmit_file` |
| Freq gate | `srs_radio.current_radio_state`, `check_freq_gate`, `read_dcs_radios` |
| SRS / NET link (Fly) | `srs_radio.srs_tcp_probe`, `srs_link_record_sample`, `srs_link_snapshot`; `atc_net.atc_host_probe` (Client) |
| Multi-pilot | `atc_server.AtcServer`, `PilotSession`; `atc_client.AtcClient`, `ClientEngineProxy`; `atc_net.session_key`, `flow_key`; `channel_tx.ChannelTxHub` |
| Voice | `voice_engine.VoiceController`, `Transcriber`, `execute_intent`; `voice_intent.evaluate`, `Intent`, `Match` |
| Position | `runway_position.PositionTracker`, `FlightStatus`, `step_trigger`, `resolve_step_trigger` |
| Crew chief | `crew_chief.CrewChief.hear`, `on_cockpit`, `tick`, `skip`, `reset`, `status`, `ground_command`; `cockpit_link.CockpitLink`; `audio_out.AudioPlayer`; `ground_crew_link.GroundCrewLink`; `VoiceController(on_intercom=…)` |

## Module catalog (`atc/`)

### UI

- **`flow_ui.py`** — Main Tk app (`MissionPlanner`). Owns `FlowEngine`, local `:8765`, optional Host/Client, voice, zone-editor subprocess, and all tabs. Fly **NET LINK** strip: opt-in 1 Hz sparkline (SRS TCP RTT, UDP age, Client ATC Host health). Help → **App log…** opens the live troubleshooting viewer.
- **`app_diag.py`** — Central application troubleshooting log (ring buffer + `%LOCALAPPDATA%\PitBossATC\app.log`). Records launch checkpoints, library loads, connectivity transitions, ExternalAudio exit codes, and meaningful failures. **Omits** ATC↔pilot radio call text and MIC transcripts; TX lines keep channel/freq/mod/cmd with `--text=` redacted.
- **`atc_ui.py`** — Legacy Ground/Tower phrase board over `atc_phrase`; not the primary entry point.
- **`kneeboard_pdf.py`** — Kneeboard PDF export from the planned flow.
- **`hotkeys.py`** — Polled / registered keyboard Next/Back (survives DCS focus when polled).
- **`joystick.py`** — HOTAS / mouse-button learn and poll for the same actions.

### Flow

- **`flow_engine.py`** — Mission JSON cursor, play/advance/seek, freq gate, readback state, localhost HTTP control, `emit_radio`.
- **`agencies.py`** — IFG agency catalog, hop inference from Opus route/airspace, field redirects, control-area helpers.
- **`runway_position.py`** — Geometry, zone containment, auto-clearance and step-trigger evaluation from live (or map) position.

### Net / TX

- **`atc_net.py`** — Role/token helpers, `session_key` / `flow_key`, LAN URL helpers, inbound firewall helper, `atc_host_probe` (`GET /v1/health` RTT for Fly NET LINK).
- **`atc_server.py`** — Host HTTP API (`AtcServer`, `PilotSession`); shared engines per flight; queues TX.
- **`atc_client.py`** — Client HTTP + `ClientEngineProxy` so local `:8765` / Stream Deck talk to the Host.
- **`channel_tx.py`** — `ChannelTxHub` per-agency TX queues and workers.
- **`srs_radio.py`** — Merges DCS Export, SRS UDP CombinedRadioState, optional EAM strip; implements `check_freq_gate`. Opt-in Fly **NET LINK** monitor: `srs_tcp_probe` (SRS host RTT) + UDP age + optional Client **ATC Host** health RTT in one sparkline ring buffer.
- **`fake_pilots.py`** — Registers fake clients for Host Traffic testing.

### Phrases

- **`atc_phrase.py`** — Opus/METAR, runway/taxi/recovery domain logic, template builders, TTS synth, ExternalAudio spawn. Largest domain module.

### Voice

- **`voice_engine.py`** — `VoiceController` (radio PTT route and intercom PTT route), Whisper `Transcriber`, `execute_intent` (steps, replies, tanker/approach handlers).
- **`voice_intent.py`** — Fuzzy grammar, addressing, phase checks, readbacks, Fly “You can say” suggestions.
- **`voice_nlu.py`** — Optional LLM classify onto the allowed intent set when keywords miss.
- **`voice_actions.py`** — Picture / bogey dope / declare / winds / altimeter from CAOC.
- **`mic_capture.py`** — Shared Windows `waveIn` capture (coexists with SRS).
- **`picture_labels.py`** — AFTTP picture geometry labels and declaration helpers.

### Tanker

- **`tanker.py`** — Opus tanker pick, AAR overlay (per-element), C2 vectors/TACAN/freq replies, boom-chat gates.
- **`tanker_chat.py`** — Boom small-talk state machine + optional Ollama/Gemini/OpenAI.
- **`tanker_chat_library.py`** — Scripted boom dialogue library (LLM fallback).

### Crew chief

- **`crew_chief.py`** — Script loader and validator, phrase matcher, and the `CrewChief` state machine (steps, beats, standby and auto-answer, movement calls, ground crew requests, reset on a new jet).
- **`cockpit_link.py`** — UDP listener for the cockpit export: snapshot, freshness, change callbacks, JSONL record / replay, `ARG_LABELS` for the Fly readout. Also a small CLI.
- **`audio_out.py`** — Output device list, PyAV / `wave` decode with a cache, `waveOut` playback queue with live gain.
- **`ground_crew_link.py`** — Sends one ground crew or tanker verb to the DCS hook and waits for the reply. A tanker verb carries the tanker callsign. Also a small CLI (`ping`, `chocks_on`, …).
- **`crew_chief/`** — `f16c.json`, `captions.json`, `sounds/`.

### DCS

- **`dcs/ATC-RadioExport.lua`** — Writes tuned radios to `Saved Games\…\ATC-ExternalAudio\radios.json`.
- **`dcs/ATC-CockpitExport.lua`** — F-16C cockpit arguments and height above the ground over UDP to `127.0.0.1:8768` for the crew chief.
- **`dcs/ATC-GroundCrewHook.lua`** — Saved Games hook. Receives a ground crew verb on `127.0.0.1:8769` and asks DCS's radio menu to place or remove chocks, switch ground power, open Rearm & Refuel, or request repair. A tanker verb names the tanker; the hook selects that tanker, then sends the call from the jet's radio with that tanker as the receiver. A trailing `mute` hides the DCS pilot speech folder for a few seconds, clears the player subtitle, cuts the wait for that line short, then restores the folder. On a multiplayer client the flying PC sends that tanker verb; the Host only answers the radio call.
- **`install_dcs_radio_export.py`** — Idempotent install of the export scripts, the ground crew hook, and one hook block in DCS `Export.lua`; upgrades an older block in place. The `autoexec.cfg` permission is a separate step. See [`DCS.md`](DCS.md).

### Checks

Offline tests (no mic / no SRS required for most): `check_voice_gate.py`, `check_freq_gate.py`, `check_multi_pilot.py`, `check_runway_position.py`, `check_route_tester.py`, `check_picture_labels.py`, `check_crew_chief.py`. Run with `py -3 atc/check_….py`.

## Related: `tools/` and `patches/`

**`tools/`**

- **`zone_server.py`** — Localhost map UI; writes `atc/airports.json`; `/tester` drives Fly ownship in map-jet mode.
- **`zone_geo.py`**, **`zone_overlay.py`**, **`import_zones.py`**, **`import_nttr_agencies.py`**, **`export_agency_airspace.py`** — geometry, overlays, KML/FAA import.
- **`build_crew_chief_sounds.py`** — Rebuilds `atc/crew_chief/sounds/` from the VoiceAttack pack zip and the mission `.miz`.
- Checks: `check_zone_geo.py`, `check_zone_server.py`.

**`patches/`**

Stock SRS ExternalAudio only talks to loopback. Patched sources add `--ip` / hostname, Opus-before-connect, WAV `--file`, and STA TTS threading. Prebuilt exe sits at repo root; rebuild notes in [`PATCHES.md`](PATCHES.md).

## Where to start reading

1. [`flow_ui.py`](../atc/flow_ui.py) — how the shell wires engine, HTTP, Host/Client, voice
2. [`flow_engine.py`](../atc/flow_engine.py) — `play_step` / `next` / `emit_radio`
3. [`atc_phrase.py`](../atc/atc_phrase.py) — `build_flow_step_phrase` → `transmit`
4. [`srs_radio.py`](../atc/srs_radio.py) — frequency gate inputs
5. [`atc_server.py`](../atc/atc_server.py) / [`atc_client.py`](../atc/atc_client.py) — if multi-pilot
6. [`voice_engine.py`](../atc/voice_engine.py) / [`voice_intent.py`](../atc/voice_intent.py) — if voice
7. [`runway_position.py`](../atc/runway_position.py) + [`tools/zone_server.py`](../tools/zone_server.py) — if auto clearances / zones
8. [`crew_chief.py`](../atc/crew_chief.py) + [`crew_chief/f16c.json`](../atc/crew_chief/f16c.json) — if the crew chief
