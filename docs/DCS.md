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
ground crew also needs a marked block in the radio menu file, described below.

Install is automated — you should not edit `Export.lua` by hand.

## From the app

Setup → Controls → **Install DCS export…**, then restart DCS.

That copies the two export scripts into each `Saved Games\DCS*\Scripts\` profile,
copies the ground crew hook into `Scripts\Hooks\`, and appends one marked block
to `Export.lua` without touching the SRS line. An `Export.lua` that only has the
older radio hook is upgraded in place. **Check status** on the same tab reports
each profile and says when a script is missing or out of date.

The ground crew hook may also need a permission in `Config\autoexec.cfg` (see
below). Install asks before it writes that, and writes nothing if you say no.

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
scripts). See [`atc/installer/README.md`](../atc/installer/README.md).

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
crew chief script [`atc/crew_chief/f16c.json`](../atc/crew_chief/f16c.json) names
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

Wheel chocks, ground power, the Rearm & Refuel window and a repair are radio-menu
commands. DCS issues them from its radio menu, not from the export scripts, and
there is no keybind for chocks or ground power. The hook is how the crew chief
asks for them. The same bridge sends the tanker radio-menu calls: request rejoin
for refueling, ready pre-contact, and abort or finish refueling. A tanker call may name the
tanker. With no name, DCS takes the call only when exactly one tanker is up.
Frequency is only a tie-break, because two tankers can be in the same
area on the same frequency. The named tanker is selected first, then the call
is sent from the jet's radio with that tanker as the receiver, the same way
the radio menu sends it. Abort uses
Abort refuel before contact and Stop refueling once the boom is in contact.
Say the tanker call on the radio push-to-talk. The crew chief does not answer it.
On a multiplayer client the Host answers the radio call, and this PC sends the
DCS menu command to the local DCS. Each PC hears only its own microphone, so
another pilot's ready pre-contact does not send a command on your jet, and your
call does not send one on theirs. Once the jet is airborne the crew chief stays
quiet, including on an air start.

With the crew chief on and **Chief works the DCS ground crew** ticked, a request
goes to the hook on `127.0.0.1:8769` as one word (`chocks_on`, `chocks_off`,
`power_on`, `power_off`, `rearm`, `repair`, `tanker_rejoin`, `tanker_precontact`,
`tanker_abort`). A tanker call also carries `cs=` and the tanker callsign. The
hook accepts only that list, runs Lua written in the hook itself, and sends a
ground crew request only while you are in an F-16C on the ground. A tanker call
is sent in the air, and only to the tanker whose callsign matches. Anything received from the network is never executed. The chief says yes
only after DCS has taken the request.

**Mute the DCS pilot voice** adds ` mute` to that word. For a few seconds the
hook points the player speech folder at a name DCS has no sounds for, which is
the same method VAICOM uses, then puts the previous folder back. The missing
folder silences the audio. DCS would still show the pilot subtitle and wait for
that line, which holds up the ground crew reply. While the mute is on, the
player subtitle is cleared and the wait is cut short, the same way VAICOM
shortens a disabled player line. The ground crew reply still plays. Rearm is different: the window stays open,
and the pilot line plays after OK. The mute stays on until that window closes,
then a few seconds longer. Untick the option to leave the DCS pilot line alone.

DCS keeps its radio menu in a separate Lua state from Saved Games hooks. Recent
DCS versions stop a hook from reaching that state unless `Config\autoexec.cfg`
allows `net.dostring_in`. Eagle Dynamics labels that call obsolete and unsafe,
and the setting applies to every hook script in Saved Games, not only PitBoss.
The marked block PitBoss adds lets hook scripts call it. The caller has to be
allowed as both `userhooks` and `gui`, because DCS loads Saved Games hooks into
the GUI state. The same block lets them reach the `server` state used in single
player, the `mission` state, and the `gui` state a multiplayer client can reach.
`ping` reports which state actually held the radio menu. The file is backed up first as
`autoexec.cfg.pitboss-backup`. `--remove-bridge` takes the block out and puts
the original file back when nothing else has changed. An older block that
does not allow the `gui` caller is out of date: Install DCS export… asks to add it.

Restart DCS after the permission is added. Then, sitting in the jet:

```bat
py -3 atc\ground_crew_link.py ping
py -3 atc\ground_crew_link.py chocks_on
```

`ping` says whether the hook answered, which aircraft you are in, and which Lua
state held the radio menu. If it reports the bridge blocked, the permission is
missing or DCS was not restarted. Single player finds the radio menu in
`server`.

A multiplayer client is different. On the client, `net.dostring_in` returns nil
for every state, so the Saved Games hook cannot reach the radio menu. VAICOM
works there because its listener is appended to
`Scripts\UI\RadioCommandDialogPanel\RadioCommandDialogsPanel.lua`, which already
runs inside that menu. **Use with Multiplayer** in VAICOM only decides whether
VAICOM sends the command. The path that carries it is that radio menu file.

Install DCS export… asks before it adds a marked PitBoss block to the same file.
The block listens on `127.0.0.1:8770`, accepts the same fixed words as the hook,
starts the radio menu update loop so the listener runs without VAICOM, and
leaves VAICOM's own block alone. The LuaSocket search path it adds keeps the
trailing semicolon, so later mission scripts can still load. The file is backed up first as
`RadioCommandDialogsPanel.lua.pitboss-backup`. `--remove-panel` takes only the
PitBoss block out. If VAICOM later resets the radio menu file, run Install DCS
export… again. A server that requires pure client scripts can refuse a modified
DCS file.

If `ping` finds the menu in some other state, allow that state as well:

```bat
py -3 atc\install_dcs_radio_export.py --allow-bridge --bridge-state scripting
```

## After an update

Re-run **Install DCS export…** after updating PitBoss so Saved Games gets the new
scripts, and restart DCS. **Check status** tells you when that is needed. A DCS
update does not remove the Saved Games files. If a later DCS build drops
`net.dostring_in`, the ground crew status reads blocked and the rest of the crew
chief keeps working.
