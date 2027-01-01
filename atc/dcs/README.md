# DCS export (frequency gate, crew chief and ground crew)

PitBoss talks to your own DCS client with three small Lua scripts:

| Script | Where it lives | What it does |
|--------|----------------|--------------|
| `ATC-RadioExport.lua` | `Scripts\`, loaded from `Export.lua` | Which frequencies your radios are tuned to |
| `ATC-CockpitExport.lua` | `Scripts\`, loaded from `Export.lua` | Switch, lamp, gauge and control positions in the F-16C cockpit |
| `ATC-GroundCrewHook.lua` | `Scripts\Hooks\`, loaded by DCS on its own | Passes a crew chief request (chocks, ground power, rearm, repair) to DCS's own ground crew |

All three run inside your DCS client and talk only to PitBoss on the same PC.
None of them sends anything to the DCS server, the mission, SRS or the squadron
Host. The Saved Games scripts leave the DCS install folder alone. Multiplayer
ground crew also needs the marked radio menu block.

Install is automated — you should not edit `Export.lua` by hand.

## From the app

Setup → Controls → **Install DCS export…**, then restart DCS.

That copies the two export scripts into each `Saved Games\DCS*\Scripts\` profile,
copies the ground crew hook into `Scripts\Hooks\`, and appends one marked block
to `Export.lua` without touching the SRS line. An `Export.lua` that only has the
older radio hook is upgraded in place. **Check status** on the same tab reports
each profile and says when a script is missing or out of date.

The ground crew hook may also need a permission in `Config\autoexec.cfg`. Install
asks before it writes that. The full note is in [`docs/DCS.md`](../../docs/DCS.md).

## From CLI / Windows installer

```bat
atc\Install-DCS-Radio-Export.cmd
atc\Install-DCS-Radio-Export.cmd --status
atc\Install-DCS-Radio-Export.cmd --uninstall
atc\Install-DCS-Radio-Export.cmd --allow-bridge
atc\Install-DCS-Radio-Export.cmd --remove-bridge
```

Or:

```bat
py -3 atc\install_dcs_radio_export.py
```

For a packaged installer, run the same command as a post-install custom action
(optionally pass `--source "C:\Path\To\staged\dcs"`, the folder holding the Lua
files). See [`installer/README.md`](../installer/README.md).

## Radio export

While you are in a unit, DCS writes:

`Saved Games\DCS*\ATC-ExternalAudio\radios.json`

This is **not** a heavy export like Tacview / full SRS:

- Almost every frame: one timer check, then return
- About **1 Hz** in the cockpit: read a small cached list of radio device ids
- Disk write only when frequency/unit **changes**
- Menus / no unit: keepalive write at most every 5 s

## Cockpit export (crew chief)

While you are in an **F-16C** (`F-16C_50`), DCS sends small UDP packets to
`127.0.0.1:8768`, where PitBoss listens. Nothing is written to disk and the
packets never leave the PC.

- About **10 Hz**: read 45 cockpit arguments, send only the ones that changed
- Every second: one full set, so PitBoss catches up after it starts late
- Height above the ground, so the crew chief can stay quiet once the jet is airborne
- Any other aircraft, or no aircraft: one keepalive every 5 s and nothing else

A packet looks like this — argument number to value, as DCS draws the cockpit:

```json
{"t": 412.6, "unit": "F-16C_50", "seq": 881, "full": 0, "agl": 3.2, "a": {"510": 1, "95": 0.36}}
```

The list of arguments is `CC.ARGS` at the top of `ATC-CockpitExport.lua`; the
crew chief script [`crew_chief/f16c.json`](../crew_chief/f16c.json) names
the ones it uses and the values that count as “on”, “idle”, “full aft” and so on.

The script finds out which aircraft you are in with `LoGetSelfData`, so a server
that turns ownship export off blocks it. SRS needs the same setting, so any
server you can use SRS radios on will work.

### Checking it in the jet

Fly → CREW CHIEF strip → **Values** lists every value arriving, with the name of
the control. Move a switch and watch its number change. **Record** saves the feed
to `%LOCALAPPDATA%\PitBossATC\cockpit\` as a `.jsonl` file, which replays without
DCS:

```bat
py -3 atc\cockpit_link.py --replay "%LOCALAPPDATA%\PitBossATC\cockpit\<file>.jsonl"
```

With PitBoss closed, `py -3 atc\cockpit_link.py` prints the live feed in a console
instead (add `--record` to save it).

If a check never triggers, the recording shows what the jet actually sent, and
the threshold to change is in `f16c.json` under `conditions`.

## Ground crew hook

The hook listens on `127.0.0.1:8769` and accepts only `ping`, `chocks_on`,
`chocks_off`, `power_on`, `power_off`, `rearm`, `repair`, `tanker_rejoin`,
`tanker_precontact` and `tanker_abort`. A tanker call may name the tanker
(`cs=TEXACO1`), because two tankers can share a frequency. With no name, the
call goes through only when exactly one tanker is up. A request may end
with ` mute` to hide the DCS pilot line and its subtitle for that request, and to cut the wait before the ground crew answers. It runs Lua written
in the hook, and only in an F-16C on the ground. The radio menu is in the
`server` state in single player. Recent DCS builds need the `autoexec.cfg`
permission for `server`, `mission` and `gui` before the hook can reach the
radio menu. On a multiplayer client that call returns nil, so Install DCS
export… can add a marked block to the radio menu file. That block listens on
`127.0.0.1:8770`. After installing and restarting DCS, sitting in the jet:

```bat
py -3 atc\ground_crew_link.py ping
py -3 atc\ground_crew_link.py chocks_on
```

## After an update

Re-run **Install DCS export…** after updating PitBoss so Saved Games gets the new
scripts, and restart DCS. **Check status** tells you when that is needed.
