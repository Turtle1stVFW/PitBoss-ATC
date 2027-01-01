# PitBoss ATC

**Sharing / first PC:** testers start with [PILOT-SETUP.md](../PILOT-SETUP.md) and
`Setup-Pilot.cmd`. Host operators use [HOST-SETUP.md](../HOST-SETUP.md). This
file is the long reference (voice grammar, zones, Google TTS).

## Open the app
Double-click either:
- `Setup-Pilot.cmd` (first time: deps + DCS radio export + launch)
- `Open-ATC-Setup.cmd`
- `Open-Flight-Flow.cmd`
- `Start-ATC-Host.cmd` (same UI; use this on the dedicated-server Host)

They locate `python.exe` even when the `py` launcher is missing. If Python is not
installed, the window tells you to install it from python.org with tcl/tk.

Both open the same polished UI. `Open-Zone-Editor.cmd` is the separate map for
drawing the areas that fire steps automatically — the app has a button for it too.
`Open-Route-Tester.cmd` is the same server’s `/tester` page: a map Fly treats
as your jet (talk on the Fly tab; tankers still come from CAOC).

## Tabs
1. **Plan Flight** — build the full sortie timeline (TTS template, custom text, or MP3/OGG). No JSON editing.
2. **Fly** — Play / Back plus frequency, YOU ARE ON, VOICE CUES, and expected response.
3. **Traffic** — connected pilots and per-frequency TX queues (Host role).
4. **Setup** — **Basics** (squadron, identity, TTS, this-sortie runway/parking), **Airbases** (field picker + Sync freqs from Opus), **Controls** (HOTAS / hotkeys / voice / freq gate), **Advanced** (voices, Opus URL, CAOC affiliation key, boom chat, auto-clearances, Fly diagnostics).
5. **Help** — in-app how-tos (Getting started, Google JSON setup, Plan Flight tips, Airbases, troubleshooting). Also the top-right **Help** button.

### Simplified Fly (default)

Fly is cockpit-simple unless you turn diagnostics on. Hidden until **Show details…**
on Fly or Setup → Advanced → **Show full Fly diagnostics**: NET LINK, EAM testing,
map-is-jet, last-actions log, SRS radio name, the gate line, the READ BACK
preamble, and the TTS / template line. VOICE CUES stay visible.

What is left is the frequency, one **YOU ARE ON** line — green on frequency, red
off it, amber while tune is unknown — the cues to say, and what ATC will answer.
Nothing changes about what transmits or what voice recognition accepts
(config key `simple_ui`, default `true`).

### Airbases

`airports.json` is a keyed library. Setup → Airbases picks a field, Sync freqs from
Opus fills mapped UHF agencies, and **Add airbase…** stubs a new key. Taxi, zones,
and plates stay in the JSON; Opus does not list airbases.

## Multi-pilot (optional, this branch)

Default role is still **Solo** — one PC, same as today. To run ATC for several pilots:

1. Pick **one** machine as Host (the Windows DCS dedicated server is fine). It needs **Python 3.10+ with tcl/tk** — the `.cmd` files find `python.exe` without the `py` launcher. Setup → **Basics** → Host. Save. Allow Windows inbound on the ATC port (default `8766`). That box needs ExternalAudio + TTS and network to the squadron SRS server. The Host does **not** pick an Opus flight or callsign in the top bar — it only routes each Client’s flight.
2. Put the same **shared token** on every PC.
3. Each pilot: Setup → Basics → **Client**, **Address pilots type** = the same IP/hostname they already use for DCS/SRS, ATC port **8766** (not SRS 5002), same token. Click **Test connection**, then Save.
4. Off-LAN (flying PC on `10.x`, DCS server on `192.168.50.x`) is expected. Do not join the server LAN. On the **DCS server’s router**, forward/route **TCP 8766** to `192.168.50.20`, the same way SRS 5002 already is. Then point the client at that reachable address (often the SRS host, not the server’s private 192.168.50.20).
5. Host **Traffic** tab shows who is connected, which frequency is talking, and the per-channel queue.

**Zone and distance auto-fire** (EOR 2/2, beyond 18 NM, …) is scored on the Client — that PC has the CAOC picture of your jet. The Host still transmits. Only **your Opus flight** counts in the zone (not Viper if you are Fleece). Turn on **Watch live position** on the Host or the flying Client; the dedicated-server box often cannot see you the same way.

Every Client request (including the 1 Hz heartbeat) carries **that PC's own fix**, and the Host gates each seat on it. The Host never scores a Client's jet from its own map inject or CAOC feed — those watch the Host PC, so a parked contact near the field would otherwise fire the 12 NM tower handoff and the 6 NM landing clearance while the jet was still 38 NM out. A Client that cannot resolve its position reports none, which **holds** the Host's distance gates rather than opening them. Route Tester `drive_fly` still reports through that channel even when Fly's "map is my jet" checkbox is off.

**Approach check-in is voice / Play only.** After NATCF hands you to Approach, Watch waits for you to call ("with you" / "checking in") before the expect recovery and IAF clearance. The procedure clearance auto-fires ~6s after that check-in *finishes speaking* (not from when TX started) while inbound (≤40 NM of the IAF). **Contact Tower** stays gated at ≤12 NM from the field — voice "continue" uses the same gate. Filed **KRYSS** beats a later intermediate **SHEET** on the same plate.


**Tanker boom chat** is written on the flying Client (Ollama on that PC still counts), including the reply after you talk back, and transmitted only by the Host, so the two copies cannot talk over each other.

**Same Opus flight = one timeline.** Every Client that picks the same Opus flight shares the Host C2 cursor. Dash-1 checking in with Ground (or Play Next) moves dash-3’s Fly tab too. Picture / declare from number 3 work on that shared C2 step — say *Fleece 1* or *Fleece 1-3*. A different Opus flight stays on its own cursor.

**Tanker is a side trip per element.** Seats 1–2 are the lead element, 3–4 the second. Whoever requests tanker (voice or Fly) parks **their element** on Texaco; the other element stays with Blackjack / Bandsaw. Dash-3/4 peeling off does not walk the flight off the CAP. Fly **NEXT TX FREQUENCY** on the Client is the tanker Blackjack just assigned, not another published track. When they check back in or retune C2, they rejoin the flight’s current step. Both elements can tank if both request. Each talking jet still needs the Client app on their PC.

Ground talks to one jet at a time. Tower / Blackjack can talk at the same time as Ground. Pilots never transmit ATC from their own ExternalAudio.

### Google TTS key (Host only)

The Host is the only PC that should hold `atc/secrets/google-tts.json`. Clients never receive it over the LAN API. Setup copies a browsed/pasted JSON into that gitignored folder (so it is not left in Downloads or iCloud).

Share the **squadron token**, not the Google file. Usage is counted on the Host: free-tier fallback at 90%, plus a per-pilot cap (default 80,000 characters/month, then that jet uses Windows voices).

Do not copy `atc/secrets/` onto pilot PCs.

### Test on one PC

You do not need a second computer.

1. Double-click `Open-ATC-Setup.cmd`
2. Setup → **Basics** → **Host** → Save
3. Open the **Traffic** tab
4. Double-click `Test-Fake-Pilots.cmd` (or `py -3 fake_pilots.py`)

That registers **Fleece 1** and **Viper 3** and has both Advance. Traffic should list both; Delivery should queue them one after the other. If SRS is running on this PC you will hear two Delivery calls in order. The script keeps them connected for 20 seconds so you can watch the tab.

`check_multi_pilot.py` is the offline unit test (no UI, no SRS).

## Typical workflow
1. Title bar — on Solo/Client, type your CAOC name and click the green flight chip
   to pick the Opus flight (saves immediately; Setup → Save is not required for
   identity). On Host the chip reads **Host · routes client flights** — no jet
   to pick there.
2. Plan Flight → add/reorder steps → Preview → Save mission  
3. Fly → Play Next through the full timeline (seek/jump to skip)  

Stream Deck / kneeboard PDF can wait until the plan feels right.

---

## Advancing the flow in-game (Setup → Controls)

DCS and SRS run as administrator (SRS ships `RequireAdmin=true`). Windows UIPI will not
deliver a keyboard hotkey to a normal-privilege app while an elevated window has focus,
so **every hotkey goes dead the moment you click into DCS** — the same reason Stream
Deck keystrokes get swallowed. Changing the combo does not help; the block is about
privilege, not which keys you picked. Three ways around it:

| Option | Needs admin? | Notes |
|--------|--------------|-------|
| **HOTAS / mouse button** | No | Reads the stick or mouse directly, unaffected by focus. Setup → Controls → **Learn…** (same control — press either) |
| **Keyboard hotkey** | No | Also polled, so it survives DCS focus. Does not swallow the key, so pick a combo DCS ignores |
| **Local URL** | No | `http://127.0.0.1:8765/next` and `/back` transmit; `/seek_next` and `/seek_prev` only move the cursor |
| **Restart as administrator** | Yes | Belt and braces: makes the registered hotkey work as well |

Use whichever you prefer, or all of them at once — a press is only acted on once no
matter how many routes it arrives by.

**Show SRS PTT buttons…** lists the HOTAS buttons SRS already transmits on, so you can
pick something else for Next/Back. Mouse side buttons (4 / 5) are a good spare option.
The **Last trigger** line confirms a press actually reached the app.

### Keyboard hotkeys

Defaults are F13/F14 because Stream Deck can *send* those even though no keyboard has
them, and they never collide with a DCS binding. On a plain keyboard pick anything free
— **Capture…** takes whatever you press, e.g. `Ctrl+Alt+Shift+N`. **Step forward** and
**Step back** are unbound until you assign them; they cycle the timeline without
transmitting. The Controls tab shows what actually registered, and says so when another
app already owns the combo.

Keys are handled two ways at once. `RegisterHotKey` swallows the keystroke so it never
reaches the game, but Windows will not deliver it while DCS has focus. Polling the key
state does survive that — the same reason reading the stick works — at the cost of the
key also reaching DCS. Running both means the hotkey works everywhere, and the duplicate
is discarded.

Other endpoints on the same local server: `/reset`, `/flip`, `/seek?n=7`, `/status`.

### Frequency gate

External Advance / Previous (hotkey, HOTAS, mouse, voice, Stream Deck URL) only
transmit when **any** of your radios is tuned to the step’s frequency. Keying
intra-flight VHF does not block UHF ATC / C2 triggers — selected / PTT is TX
only. On-screen **Play** is never blocked. If radio state is unknown or stale,
the gate **allows** and Fly shows `Radio tune unknown — gate open`. Fly lists
every tuned radio and marks the keyed one `TX`.

**In the jet:** Setup → Controls → **Install DCS export…** (or
`Install-DCS-Radio-Export.cmd`). That copies the Lua script and patches
`Export.lua` automatically — leave the SRS line alone. Writes
`Saved Games\DCS\ATC-ExternalAudio\radios.json` for the gate to read.

**External AWACS (testing):** enable **External AWACS radio source** on Setup →
Controls. Fly shows an EAM radio strip — mirror your SRS AWACS overlay freqs, or
use **Tune to step** while walking the flow.

### Automatic clearances from live position

Setup → Controls → **Automatic clearances (live position)** watches the Opus CAOC
radar feed and issues the clearance the flight has physically earned:

* **Cleared for takeoff** once every flight member is lined up on the runway.
* **Monitor tower** once every flight member has reached the EOR — so you don't
  have to say "at EOR" at all.

Each fires once per sortie and re-arms on **Reset**. A rolling offer is never
automatic, and line-up-and-wait still comes from your ready call. If another
flight is already lined up on that runway and has not started its takeoff roll,
Tower holds the next flight short instead of offering rolling or line up and
wait. Once the previous flight is cleared for takeoff and the last ship starts
its roll, Tower automatically issues line up and wait to the flight that was
holding short. Fly shows a live line under the frequency gate:
`21R: in position 1/2 · at EOR 0/2 · need 2`.

Turn off **Require every flight member** if you fly with AI wingmen — AI tracks
often carry no flight label, so the flight can collapse to just your jet.

These two only work at fields whose runway and EOR areas have been traced. Fly
says `geometry not calibrated, nothing will fire` when they have not — the shipped
Nellis numbers are estimated from published field data, close but not tight
enough to tell the runway from the parallel taxiway, and nothing fires on a
guess. Trace them once with the zone editor below.

If a jet you know is tracking straight reports about 12° of heading error, the
feed is sending magnetic — set `position_heading_offset_deg` in `config.json`.

### Drawing the areas (zone editor)

**Setup → Automatic clearances → Draw zones on a map…** opens a satellite map in
your browser. Pick the field, trace an area, say what it fires, press Save. The
same button is on **Plan Flight** next to **Fires when** as **Draw one…**, and
`Open-Zone-Editor.cmd` next to this app opens it without the app running.

It is a separate little program — a local web server on `127.0.0.1:8777`
(`zone_editor_port` in `config.json` moves it) that serves the map and writes
`airports.json`. Nothing leaves your machine except the map tiles. Pressing the
button again just brings the tab back rather than starting a second copy, and
closing the app stops it.

Saved areas show up on their own: the app re-reads `airports.json` every few
seconds, so a new zone is in the picker without a restart. Live CAOC tracks are
drawn on the same map, which is how you check that a jet parked on the runway in
DCS also sits inside the area you traced. Details of the drawing tools, imports
from Google Earth KML and the `calibrated` flag are in `tools/README.md`.

### Map jet (Fly test mode)

**Fly tab → Test: map is my jet** (checked) reads ownship from the local map
instead of Opus. Uncheck it to go back to CAOC position. **Setup → Map is my
jet…** (or `Open-Route-Tester.cmd`) opens `http://127.0.0.1:8777/tester` and
turns that checkbox on. The red jet is what Fly treats as you — drag it or
**Play** along a plotted route. Talk and hear ATC on the **Fly** tab (PTT,
Whisper, TTS, SRS). Tankers and other traffic still come from CAOC; only your
position is taken from the map. Click **Add red** / **Add blue** on the tester to
drop hostile or friendly planes for picture and declare (Fly must be in map-jet
test mode). Check **Override Opus weather and time of day**
on the tester to set winds, altimeter, ceiling, and the mission clock Fly uses
instead of Opus METAR / CAOC time (Night 2300L calm-wind departures are 03s).
Leave **Drive Fly ownship** on and **Watch live position** on so zone steps fire.
Named NTTR points come from `NTTR.kml`.

`py -3 check_route_tester.py` exercises the evaluation with synthetic positions.

### Any step can fire off a zone

The two above are the built-in cases. On **Plan Flight**, any step — including a
custom one on the `other` channel for a custom agency — can name a drawn area
under **Fires when**, and it goes off when the flight is in it. The timeline marks
those steps `[auto: <zone>]`. The Setup master switch still applies: with
**Watch live position** off, nothing fires off position at all.

| Control | What it does |
|---------|--------------|
| Zone | A trigger tag (`eor`, `tower`) or one specific area. A tag follows the active runway, so one flow works off either end; an id pins to the area you picked. The picker shows which tags have nothing drawn yet. |
| inside / leaving | `leaving` is for arrival steps — "clear of the runway" fires once the flight has been in the area and is out of it again. |
| settled | Stopped, on the deck and lined up with the runway, not merely inside. On by default; turn it off for an airborne area like a tower zone, where heading means nothing. |
| Hold for | Seconds the condition must hold *continuously*. Blank uses `auto_clearance_dwell_s`. A jet dropping out restarts the clock rather than pausing it. |
| Radio gap | Minimum seconds after the previous transmission *ends*, so the call never treads on the one before it. |

For line-up-and-wait, where everyone should be lined up before the takeoff
clearance rather than merely on the runway: `settled` on, hold for 15 s, radio gap
8 s. In `atc/flows/*.json` that step reads:

```json
{
  "id": "twr_clear_takeoff",
  "template": "clear_takeoff",
  "trigger": {
    "zone": "in_position",
    "when": "inside",
    "flight": "all",
    "settled": true,
    "dwell_s": 15,
    "gap_s": 8
  }
}
```

`flight` is `all` or `me`; leave it out to follow the **Require every flight
member** setting. `me` means your jet specifically, not whichever wingman happens
to be parked in the right place. A step with no `trigger` waits to be asked, as
before.

Zones can carry an altitude band (`min_alt_ft` / `max_alt_ft`, feet AGL), so
traffic overhead does not count as being on your ramp. A floor of `0` means the
surface and includes a jet reading slightly below it — field elevation is one
number for a field that is not flat. Bands are set in the zone editor; the
shipped Nellis `tower` area is a 5 NM circle, surface to 5000 ft.

---

## Voice control (Setup → Controls → Voice)

Hold your normal SRS PTT, make the call, and ATC answers. Speech recognition runs
locally with `faster-whisper` on the CPU — roughly 350 ms for a typical radio call with
`base.en`. Ollama (messy-radio NLU and boom chat) is also pinned to the CPU so a
radio call cannot load a model onto the GPU DCS is using. Nothing is sent anywhere.

One-time install (everything else in the app works without it):

```
pip install faster-whisper numpy
```

The microphone defaults to whatever SRS is set to, and the PTT defaults to SRS's own
transmit buttons, both auto-detected from the SRS client config. If you transmit on a
key rather than a HOTAS button, set **or PTT key** instead — hold it exactly the same
way. Either works, and you can set both.

**It shares with SRS rather than taking over.** The stick is only ever *read* — no device
handle, no exclusive grab — so the same button still keys SRS while it starts a listen
here; only buttons you actually bind get polled, at about 0.005% of one core. The mic is
opened shared, which is the only mode `waveIn` has, so SRS records the same audio at the
same time. Verified by running two capture clients on one microphone and one stick at
once. The single way to break this is a mic with "Allow applications to take exclusive
control" enabled *and* another app holding it — that shows up as an open failure on the
Controls tab, not as silence.

### You don't have to get the words right

Nothing here is a fixed phrase. Each call is a couple of keywords in any order, with a
one-typo-per-word allowance on top, so both the way you happen to phrase it and the way
Whisper happens to mishear it still land. All of these fire the taxi step:

```
Nellis Ground, Fleece 1, ready to taxi
Nellis Ground, Fleece 1, we're ready for taxi
Nellis Ground, Fleece 1, ready to taxy        <- Whisper misheard it
Ground, Fleece 1, request taxi
```

Being loose about wording is safe because wording is not what decides whether to act —
the checks in the next section are. Getting a word wrong costs you nothing; talking to
your wingman is what stays silent.

### The call that's due can be shortened

For the one call the flow is actually waiting on, you can drop the polite half and just
name the thing. All of these work when taxi is the next step:

```
Nellis Ground, Fleece 1, taxi
Ground, Fleece 1, taxi please
Nellis Tower, Fleece 1, ready          <- when takeoff is the next step
```

This shortcut is deliberately narrow: it applies only to the step that is due, so
"Ground, Fleece 1, taxi" does nothing while the flow is waiting on your takeoff call —
say the full "ready for departure" instead. Filler on its own is never enough either
("Ground, Fleece 1, request" is ignored), and none of it gets past the addressing rules
below: a shorthand call to your wingman stays silent like any other.

### What can I say right now?

The Fly tab shows a **You can say** card with the handful of calls that make sense at
this point in the flight, written out in full — agency, callsign, request. The call ATC
is waiting for is listed first. Read a line off the card and it will always work, and so
will anything close to it. The card follows the flow cursor, and hides when voice control
is off.

### Readbacks (after ATC talks)

Clearances — IFR, taxi, takeoff, line up, landing — open a readback window. While one is
open the app is waiting on you, so it listens much more loosely: you do **not** need to
say “Delivery” again. Fly shows a **READ BACK** strip with the items that matter
(destination, via, climb, expect altitude, and the **squawk** highlighted large).

For the IFR clearance, the hinge is the Mode 3 code — say **squawk XXXX** or
**squawking XXXX** (spoken digits are fine) and it advances to “readback correct”. You
can bury that in a long readback; you do **not** need to say “in sequence”. A plain
“roger” / “copy” / “wilco” still works as a short ack. Saying “squawk” with no code, or
the wrong code, does nothing.

Taxi / takeoff / landing readbacks have no scripted reply, so your ack simply closes the
window and the strip clears. Outside a readback window a bare “roger” means nothing and
is ignored. Repeating the last instruction (for example “contact Blackjack” after a
handoff) is treated as a readback and does **not** fire the next step — including after
you retune and address the new agency. Check in with “with you” / “checking in” when you
are ready. Flight chatter on the same PTT stays silent throughout.

Calls it understands:

| Say | Result |
|-----|--------|
| "Ops, request current WORDS" / "request start" | **Step 1** on Nellis Default. Tune **Backup UHF 269.025** before start. WORDS also approves start; then Fly tips you to Delivery |
| "Ground, ready to taxi" / "request clearance" / "ready for departure" | Fires the matching flow step |
| "Request runway two one left" | Sets the runway and reads back the approval |
| "Say winds" / "say altimeter" | Live METAR answer |
| "Blackjack, request picture" | AFTTP picture from live CAOC affiliation (UNKNOWN → bogey / recommend VID; BANDIT/HOSTILE spoken as-is) |
| "Blackjack, bogey dope" / "BRAA" | BRAA to the closest pictured group relative to you |
| "Blackjack / Bandsaw, declare Elvis 056 67" | **Query only** — current affiliation (`Fleece 1, Bandsaw, bogey spades.`). Never writes CAOC |
| "Bandsaw, ID north group MiG" / "ID lead group hostile" / "ID group Elvis 020 21 MiG" | After picture: ID by **picture label** or Elvis. Type optional. No ROE word → **bandit**; say **hostile** when ROE allows |
| "Bandsaw, checking in" / picture / bogey dope / declare | Optional C2 on Bandsaw |
| "Bandsaw, checking out / switch Blackjack" | Leave Bandsaw → contact Blackjack (not check-in) |
| "Blackjack, request Bandsaw" | Push to Bandsaw (optional; you can also self-tune) |
| "Joshua, checking in" | Optional R-2508 agency (built into Nellis Default). No picture/declare unless you check **C2 services** on that step |
| "Joshua, checking out / switch Blackjack" | Leave Joshua → contact Blackjack |
| "Blackjack, request Joshua" | Push to Joshua (optional; you can also self-tune) |
| "Blackjack / Bandsaw, request tanker" | Track (e.g. *track A R two tree one Victor*) + braw with altitude to the Opus **KC-135 boom** — never KC-130 or KC-135MPRS. Ends with *Frequency change approved.* Fly **NEXT TX FREQUENCY** is that tanker's UHF (not another published track). AAR is a **side trip**: the cursor jumps to Tanker, then when you retune **Blackjack or Bandsaw** (or check back in) it returns to that agency — not the next timeline step. |
| "Say TACAN" / "say tanker frequency" / "say tanker bullseye" | On-request C2: TACAN, UHF, live bullseye |
| "Texaco, request rejoin" / "request reform" | Cleared rejoin left, sometimes left observation (tanker does not say *identified*) |
| Boom / reform small talk | After rejoin, say **how's it going** / **small talk** (or Fly **Texaco starts chat**) to start boom chat — it does not auto-fire. The **first** line is a time-of-day hello (*Good morning, sir*) — later bits are A/B polls, open questions, and riffs. Answer in a word, say anything, or just listen. With Ollama/Gemini/OpenAI on, the flying PC writes the live riff and the Host transmits it. With the LLM off, Texaco deals from a shuffled library of 100 bits, skips recent topics, and mixes polls with riffs so the same question does not come back around. Texaco keeps chatting with short breaks until you **stop talking** / **talk later** / **standing by**, or leave the tanker. LLM falls back to the library if slow. The boom operator is always a woman. |
| "Texaco 1, ready pre-contact" / "abort" / "I'm done" | PitBoss sends the DCS tanker radio call to the tanker you named. Abort, cancel, disconnect, done, and thanks for the fuel all release the tanker. Say the number when two tankers share a frequency. |
| "Blackjack / Bandsaw, back from the tanker" / "checking in" after AAR | Radar contact, continue — returns to **whichever C2 freq you tuned** (Blackjack or Bandsaw). Full Blackjack/Bandsaw check-in plays **once** per sortie; later check-ins (or mis-heard calls) stay continue / silent |
| "Blackjack, off station / range complete" | Range checkout → **Nellis Control** East (ch 7) or West (ch 8) immediately. NATCF gives proceed-direct, descent, and the recovery clearance, then hands you to Approach around **45 NM** from the field (`control_handoff_nm`) |
| "Approach, checking in" / "inbound" | Approach assigns recovery from METAR (VMC → VFR recovery + TAC overhead; IFR → instrument + IAF). Prefers RWY 21 |
| "Request ARCOE / TORYE / STRYK / MINTT / overhead / instrument" | Change the assigned recovery / approach |
| "Request hold" / "cancel hold" | Spoken hold / continue (simple state) |
| "Request vectors" | Radar vector clearance toward recovery / field |
| "Nellis Control, request elevator one four thousand" / "Blackjack, request elevator angels four" | Climb or descent to the altitude you name. ATC answers in feet or flight levels (*climb and maintain flight level two two zero*); Blackjack and Bandsaw answer in angels (*descend angels four*). Climb vs descend comes from where you actually are. Also takes "request descent to …", "request climb to …", "request higher altitude". Any radar agency will move you — Ground and Tower will not. Outside the approvable band you get *unable, maintain …* |
| "Request vectors to Stryk" / "how far to Beatty" / "bearing to Mormon Mesa" | Magnetic heading and range from where you are to that point. ATC vectors you (*fly heading two eight fife, vectors to Stryk, twenty six miles*); Blackjack and Bandsaw read out bearing and range instead, since C2 does not vector. Resolves VOR/TACAN idents, station names, recovery fixes, plate IAFs and any NTTR named point — including the way Whisper mishears them ("strike" → STRYK). A name it cannot place gets *unable, say again the point* |
| "Request vectors to the nearest divert" / "closest suitable field" | *…nearest suitable field is Creech, fly heading two fife zero, thirty one miles.* Bearing and range instead from C2. Which fields qualify is `divert_categories` |
| "Airport in sight, request tower" | Cleared approach / contact Tower |
| "Request High Key" / "request SFO" / "straight-in SFO" | Tower SFO approved (no canned altitude — say it if you want it echoed); report **High Key** then **Low Key** — cleared for the option at Low Key (or land if you asked full stop). Straight-in SFO: report *N mile simulated flameout final* |
| "High Key" / "Low Key" / "Base Key" | SFO position reports. Clearance is at Low Key; Base Key + gear/option still clears if Low Key was missed |
| "Alpha check" | Bullseye position for your aircraft |
| "We'll take the rolling" / "unable" / "negative" | Accepts or declines the rolling departure. After Tower asks, **unable**, **negative**, or **no** is enough — you do not have to say “rolling.” **Affirm**, **roger**, or **yes** accepts. **Next / Advance accepts** and **Previous declines** (HOTAS, hotkey, Stream Deck). |
| "Gear down full stop" / "request the option" / "on the go" / "clear of the runway" | Land / option / go-around / taxi-in. **On the go** is the waveoff after the option (not a request for the option) |
| "Say again" | Replays the last transmission |

Voice **Understand messy radio (LLM)** (Setup → Controls) uses the same Ollama/Gemini/OpenAI setting as boom chat. The keyword grammar still wins; the model only maps a missed, addressed call onto an allowed intent. It never writes a new clearance. Local Ollama runs with `num_gpu=0` (override `tanker_chat_ollama_num_gpu` only when DCS is not using the card).

The mission timeline uses three **mission phases** (separate from the radio agency):

| Phase | Agencies |
|-------|----------|
| **Departure** | Delivery, Ground, Tower, Departure |
| **Flight / airwork** | Blackjack, Bandsaw, Joshua, Nellis Control (East/West), Ops, Other (en-route / C2) |
| **Approach** | Approach, Tower, Ground |

After Blackjack check-in you are in Flight. **Nellis Default** reads the Opus
flight plan and reserved airspace to decide which **control areas** this hop
needs (Fly shows `hop Blackjack, Nellis Control, Approach`). A local NTTR strip
is Departure → Blackjack → Nellis Control → Approach. An R-2508 route is
Departure → Nellis Control → **LA Center** (the ~100 NM transit) → **Joshua**
only inside **15 NM of R-2508** — never a Departure-to-Joshua jump.
Enroute VORs also add Center. **Bandsaw** and **tanker** are never inferred —
tune those when tasked. **You can say** tips follow the frequency you are
actually tuned to. Mixed packages on one Host share this same default plan —
each Opus flight has its own cursor.

**Approach / recovery (NAFBI 11-250):** Blackjack range exit says **proceed direct**
to the exit / recovery fix (e.g. Arcoe / Torye / Dudbe) and hands you to Approach.
Approach **check-in** gives landing south/north and **expect** (e.g. Arcoe recovery
for the TAC Overhead, or ILS Zulu 21L). The next step is the **clearance** —
VFR: cleared … recovery; instrument: *cross Dudbe at or above 16000, cleared ILS
Zulu runway 21L* (one procedure only — ILS **or** LOC, not both). Assignment order:

1. Your spoken / Fly override  
2. A recovery or IAF named near the **end of the Opus filed route** (e.g. `… STRYK KLSV`). Filed **KRYSS** with no ARCOE is **ILS X** (KRYSS at 8800), not ILS Zulu via ARCOE at 15k. ARCOE still in the route keeps ILS Z.  
3. METAR: VMC → runway-side VFR default (ARCOE/TORYE/STRYK on 21, MINTT on 03); IFR → instrument + IAF (nothing filed → ILS Z / ARCOE on 21)  

Per NellisAFBI 11-250 §4.13.5 the VFR recoveries are **STRYK, TORYE, ARCOE,
MINTT, and ALAMO** — TORYE and ARCOE are separate initial fixes (Elgin pick-up is TORYE).
ALAMO (§4.13.5.4) is assigned only when it is filed, or when the remarks
request it. A remarks note such as **Req ILSZ** or **Request Stryk** selects
that approach or recovery ahead of the route fix.
Check-in sounds like: *“Fleece 1, Nellis Approach, Nellis landing south, expect
TAC Overhead runway two one right, cleared direct Arcoe, …”* (or Torye / Stryk /
Mintt for that recovery; landing north when the 03s are active; instrument uses
the plate name + IAF). Descend altitude comes from the VFR recovery or the
**plate IAF altitude** in `approaches/nellis.json`. A VFR recovery altitude is
capped by the cruise altitude in use (Clearance Delivery's amendment, not the
stale Opus number), but a plate crossing altitude is a published minimum and
stands on its own — filing 4,700 still crosses KRYSS at 8,800. Speed is **not** cleared
unless traffic (or similar) sets a restriction. Recoveries prefer the **21s** and use the **03s** only when the prevailing
headwind/tailwind **component** exceeds **10 kt** (NAFBI 11-250 §1.12 — RWY 21 is
the calm-wind runway; closest wind direction alone is not enough, so 090/15 stays
on 21). From **2200L–0800L** on the OPUS CAOC mission clock (§4.1.4) departures
default to the **03s** and arrivals stay on the **21s**, still overridden when
that component exceeds 10 kt (or by a spoken / Setup runway). You can request a
different recovery, hold, or vectors. “Airport in sight / request tower”
clears you to Tower.

**Tower SFO (7110.65 3-10-13):** After a go-around (Flex/Duck/closed traffic) or
anytime with Tower, “request High Key / SFO” approves a simulated flameout.
Tower does not invent a high-key altitude — if you say one (“High Key at ten
thousand”), it is stored and read back on the approval; otherwise just
“SFO approved, report High Key.” Report **High Key**, then **Low Key** — Tower
clears for **the option** at Low Key (or to land if you asked full stop).
Straight-in SFO uses a mile flameout-final report instead. Watch does not
auto-clear on field distance for SFO (same idea as overhead). **On the go**
after the option is the waveoff / go-around path.

After an **instrument missed**, Approach sends you back to the IAF (e.g. Arcoe).
Watch re-arms the approach-clearance gate there (about 8 NM) and will not
auto-hand to Tower until you are outside the missed-approach bubble and then
inside 12 NM of the field.

When a call fires a step, the Fly card moves to the next step on its own — same as if you
had pressed **Play and advance**. Answers that are not steps (winds, altimeter, picture,
alpha check) transmit without moving the cursor.

### Where ATC says you are

Radar controllers do not talk bullseye. **Departure, Nellis Control, Joshua and LA
Center** fix a radar contact off the nearest ground station, the way the real ones do:

```
Fleece one, Nellis Control, radar contact, twenty one miles northwest of Mormon Mesa, remain this frequency.
Fleece one, Joshua, radar contact, nine miles northwest of Beatty. Remain this frequency.
Fleece one, Los Angeles Center, radar contact, twenty four miles southwest of Mormon Mesa, remain this frequency.
```

It is range and a compass direction from the station, not a radial — which is how a
controller actually says it. Under a mile you just get *over Mormon Mesa*.

**Blackjack and Bandsaw keep ELVIS** — alpha checks, pictures, bogey dope and declares
are unchanged, and so is the tanker. The split is by agency kind, so a mission that adds
its own C2 agency gets bullseye and a new radar agency gets the station reference.

**Approach** opens with range from the field — with a compass direction when the
jet's position is known (*Fleece one, Nellis Approach, twenty two miles northwest
of Nellis, …*), or *from Nellis* when it is not. It still never says "radar contact".

The station catalog is `atc/navaids.json` — 24 stations (civil VOR/VORTAC plus the
military TACANs at Nellis, Indian Springs, Groom Lake, Mercury and Tonopah Test Range)
and 12 divert fields. Positions come from the same NTTR.kml extract the route tester
uses, so they line up with the sim. Edit the file to add a station, rename how one is
pronounced, or drop a field from the divert list; it is re-read whenever it changes on
disk, no restart needed. Groom Lake is a position reference only — never a divert.

| Key | Default | Meaning |
|-----|---------|---------|
| `atc_position_reference` | `"navaid"` | `"navaid"` for nearest VOR/TACAN, `"bullseye"` to make ATC talk bullseye too, `"off"` for no position at all |
| `navaid_position_max_nm` | `150` | Past this there is no useful station, so the clause is dropped rather than naming somewhere absurd |
| `divert_categories` | `["military", "civil"]` | Which fields count as a divert. Drop `"civil"` for military-only |
| `altitude_request_min_ft` | `1000` | Below this an elevator request gets *unable* |
| `altitude_request_max_ft` | `45000` | Above this an elevator request gets *unable* |
| `control_handoff_nm` | `45` | Range from the field where NATCF hands the recovery to Approach. Not the same as the **18 NM** on the `dep_handoff` step, which is where Departure lets go to Blackjack |

`check_navaids.py` covers the station math, the point lookup (including the fuzzy
hits), the divert filter and the agency split — run it after editing `navaids.json`.

### Teaching a step your own wording

The table above is the built-in grammar. To add wording of your own, open **Plan**, pick a
step, and fill in **Voice phrases** — one phrase per line. Any single line fires that step:

```
lets get this show going
spin em up
we're rolling
```

Points worth knowing:

- Phrases are stored on the step in the flow file (`voice_phrases`), so they travel with
  the mission and are per-step, not global.
- Saving Keywords also writes that step’s phrases to `user_keywords.json` on this PC.
  An update can replace the shipped flow files; your phrases for each step come back
  from that file.
- They stack on top of the built-in calls rather than replacing them; "ready to taxi"
  keeps working either way.
- **Custom** and **file** steps do not inherit leftover template cues (so Fly will not
  show “with you” unless you type it). Edit step → **Say to advance** sets the Fly
  **TO ADVANCE** line for that step.
- They also do not inherit Bandsaw/Blackjack behavior from a leftover template.
  **C2 services** (picture / bogey dope / declare) and **Stay after play** are checkboxes
  on Edit step. Leave both off for Center / Joshua / other transit agencies. Check C2
  only if that agency should answer those tactical calls. Check Stay if Play should
  transmit and wait (Bandsaw-style); the Say to advance phrases still move the cursor.
- Your phrase is offered first on the **You can say** card, so you can see what you wrote.
- Near-misses still count, so you do not need to enumerate every variation.
- A phrase you wrote outranks the casual-speech filter — "let's roll" works as a trigger
  even though "let's" normally reads as crew talk. Addressing rules still apply: it has to
  be aimed at ATC, and calls to your wingman stay silent. Tactical brevity ("fox two",
  "go button five") is always ignored, whatever you type here.
- Clear the box to go back to the built-ins only.

### Knowing when *not* to listen

The flight shares this PTT, so most of what it hears is not ATC business. Matching
keywords alone would taxi the jet every time someone said "ready". Four things have to
line up before a transmission does anything:

| Check | Effect |
|-------|--------|
| **Who you called** | Open with the agency ("Nellis Ground, …"). Your callsign alone is not enough. Readbacks after ATC speaks do not need the agency again. Turn off **Only act on calls addressed to ATC** to relax this. |
| **Who you *didn't* call** | "Two, …", "Dash three, …", "Lead, …" is flight business and never fires — even if the rest sounds like a request. |
| **Flight chatter** | "go button five", "fence in", "tally", "fox two", "bingo", "knock it off" and friends hard-stop the match. Ambiguous ones ("visual", "blind") only count against you when no agency was addressed. |
| **Where you are** | "Gear down full stop" while still at clearance delivery scores too low to fire. The call ATC is currently waiting for gets a boost, so the expected reply is the easiest thing to say. |

It also knows which jet is yours: if you are Fleece 2, then "Fleece 2" is you and
"Fleece 1" is someone you are talking to.

Thinking out loud is not a request either — "should we ask tower for the rolling?" is
recognised as crew talk and stays silent.

Every transmission is logged with the verdict, and anything ignored for a reason you can
fix says what to change:

```
MIC  Two, go button five            ->  ignored — flight chatter ("go button")
MIC  Fleece 2, ready to taxi        ->  ignored — talking to the flight
MIC  Ready to taxi                  ->  ignored — no agency addressed — open with the agency, e.g. "Tower, …"
MIC  ...how's the family            ->  ignored — no ATC call recognised — try one of the calls on the Fly tab
MIC  Nellis Ground, Fleece 1, ready to taxi  ->  ready_taxi channel=ground (100%)
```

Raise or lower **Min confidence** to taste. An out-of-context call is capped below the
default threshold, so lowering the bar is also how you loosen the phase and agency
checks.

If something fires when it shouldn't (or stays quiet when it shouldn't), add the phrase
to `check_voice_gate.py` and run `py -3 check_voice_gate.py` — it exercises the whole
grammar with no mic and no model.

Model weights (~150 MB for `base.en`) download once on first use and are cached.

---

## Crew chief (F-16C intercom)

A crew chief for the F-16C launch, on the jet's intercom rather than a radio. He
watches your own cockpit and calls what he sees: you ask for the SEC check, move
the ENG CONT switch, and he calls the nozzle closed when the nozzle closes.

It is local to your PC. Your voice goes from the mic to Whisper on this machine,
cockpit state comes from your own DCS client, and his voice plays on a sound
device you pick. Nothing goes over SRS, to the squadron Host or to the DCS
server, so it works the same in single player and on a multiplayer server, and
nobody else hears it.

### Set up

1. Setup → Controls → **Crew chief (F-16C intercom)** → tick **Enable crew chief**.
2. **Intercom PTT** — **Learn…** a spare button, **Capture…** a key, or **Use SRS
   Intercom PTT** to reuse the one SRS already has. It has to be a different
   button from your radio PTT; a button on both lists is treated as the intercom.
3. **Sound device** — **Choose…** your headset, then **Test**. **Sir** / **Ma'am**
   sets how he addresses you.
4. **Install DCS export…**, then restart DCS. See [`docs/DCS.md`](../docs/DCS.md).
5. **Save setup**.

Radio voice control does not have to be on. With only the crew chief enabled the
mic opens for the intercom PTT alone.

### The launch

Fly shows a **CREW CHIEF** strip while he is plugged in: the check you are on,
one way to say the next call, and what he is waiting for. Hold the intercom PTT
to talk. Wording is as loose as on the radio.

| Check | You say | You do, and he calls it |
|-------|---------|--------------------------|
| Comms | “Chief, how do you hear me?” | Battery on first — see below |
| Engine start | “Clear forward and aft, ready for start two.” | Start the engine; he calls a good start once it sits at idle. Skipped on a hot start |
| FLCS BIT | “Cleared for BIT.” | Run the BIT |
| Trim | “BIT passed, ready for trim check.” | Needs the BIT finished |
| | “Disconnected, check no movement.” | Needs TRIM/AP DISC at DISC |
| | “Connected.” | Switch to NORM, then trim each way: he calls nose up/down, roll left/right, yaw left/right |
| Flight controls | “Clear for big movements.” | Stick and rudder to the stops and the MPO switch; he calls each |
| DBU | “DBU, still clear.” | Needs DIGITAL BACKUP on. Same movements, then switch off |
| Refuel door | “Ready for refuel door check.” | AIR REFUEL to OPEN, then CLOSE |
| Brakes | “Left brake when you're ready.” | Press and release in CHAN 1, then CHAN 2: he calls movement, then no movement |
| | “Right brake when you're ready.” | Press and release in CHAN 2, then CHAN 1 |
| EPU | “EPU off, you are clear to remove the EPU pin.” | Once the INS alignment is finished. Needs EPU switch OFF and oxygen at 100%. Then run the EPU test |
| | “EPU checks good, cleared to check for flow.” | Needs the throttle back at idle |
| SEC | “Ready for SEC check.” | ENG CONT to SEC: nozzle closed |
| | “SEC check good, back to PRI.” | ENG CONT to PRI: nozzle open. Speed brakes open, then closed |
| Cleared off | “Everything looks good, you're cleared off.” | He unplugs |

The EPU and SEC checks come last, after the INS alignment is finished. He does not
watch the alignment itself: call for the EPU check when you are aligned, and the
strip reminds you.

If the jet is not ready for what you asked, he says standby, the strip names the
switch, and he gives the answer as soon as you set it. You do not have to ask again.

The order is yours. Say the opening call of any check to go to it, including one
you skipped or want to repeat.

Any time: “Chief.” · “How are you doing, chief?” · “Say again.” · “Disregard.” ·
“Skip that.” · “Am I clear for run-up?” · “Flight controls clear?”

### Ground crew

With **Chief works the DCS ground crew** ticked, he can pass a request to DCS's
own ground crew. DCS still decides whether the crew can do it, and DCS's own
reply still plays. The chief says yes only after DCS has taken the request. If
DCS refuses, he stays quiet and the strip says why.

**Mute the DCS pilot voice** is on by default. DCS would otherwise play its own
pilot line for the request, on top of you and the chief. With it on, that line
and its subtitle are hidden, the wait for the pilot line is cut short, and the
ground crew reply still plays. For rearm, that mute stays on until the Rearm &
Refuel window is closed, because the pilot line plays after OK. Untick it to
leave the DCS pilot line as it is.

| You say | What DCS is asked |
|---------|-------------------|
| “Place the chocks.” · “Chocks in.” | Place the wheel chocks |
| “Pull the chocks.” · “Chocks out.” | Remove the wheel chocks |
| “Ground power on.” · “Connect ground power.” | Ground power on |
| “Ground power off.” · “Disconnect ground power.” | Ground power off |
| “Open the rearm and refuel menu.” · “I need to rearm.” | Open the Rearm & Refuel window |
| “Request repair.” | Request repair |

These calls have to be heard word for word, so a near miss does not move the
chocks. On a multiplayer client the request goes through the radio menu block
from Install DCS export…, and that block works with or without VAICOM. They work at any point in the launch, including with the battery off and
after he has unplugged. With the battery off he answers from outside the jet.

**Install DCS export…** copies the hook into `Saved Games\DCS*\Scripts\Hooks\`
and asks before it allows the hook to reach DCS's radio menu. On a multiplayer
client that hook cannot reach the menu, so the same button also asks before it
adds a marked block to DCS's radio menu file, the place VAICOM uses. Restart DCS
afterwards. Setup shows whether the link answered. Details:
[`docs/DCS.md`](../docs/DCS.md).

Stream Deck can send the same requests:
`http://127.0.0.1:8765/crewchief/ground?cmd=chocks_on` (`chocks_off`,
`power_on`, `power_off`, `rearm`, `repair`).

**Skip** on the strip moves past whatever he is waiting for — use it if a check
will not trigger. **Reset** goes back to the comms check. Stream Deck:
`http://127.0.0.1:8765/crewchief/skip`, `/crewchief/reset`, `/crewchief/status`.

After “cleared off” he stays quiet on the launch until a new comms check or
**Reset**. A ground crew request still reaches him. Once the jet is airborne he
stays quiet, including on an air start. Shutting the jet down (MAIN
PWR off, engine stopped) or getting into a new jet resets him.

### Battery off

The intercom needs the jet's battery. With MAIN PWR at OFF he cannot hear a
launch call and says nothing in your headset; the strip reads **Intercom dead —
battery off**. Nothing you said is kept for later, so make the comms check again
once the switch is at BATT or MAIN PWR. Switching the battery off part-way through
cuts him off the same way. Chocks, ground power, rearm and repair still reach
him, and he answers those from the ramp.

He can shout up from the ramp instead — “battery on, sir!” — heard as a voice
outside the jet: muffled, quieter, and not on the INTERCOM knob. The pack has no
such line, so it needs recording. Save it as `crew_chief/sounds/Outside/BatteryOnSir`
and `BatteryOnMaam` (`.mp3`, `.ogg` or `.wav`, recorded plain; the outside sound is
added on playback). With no file there he stays silent.

### Volume

His level is the Setup slider times the jet's INTERCOM knob. Knob all the way down
is silence, and the strip says so.

### If he does not answer

- Strip says **Intercom dead — battery off**: MAIN PWR to BATT or MAIN PWR, then ask again. Chocks and the other ground crew calls still work.
- A ground crew call does nothing: Setup shows the link. Install DCS export…, allow the bridge if asked, allow the radio menu block for multiplayer, restart DCS, and be in the jet in a mission.
- Strip says **No cockpit data**: the export is not installed, DCS was not
  restarted after installing it, or you are not in an F-16C. A server that turns
  ownship export off blocks it too; SRS needs that same setting.
- **Values** on the strip lists every cockpit value arriving. Move a switch and
  watch it change. **Record** saves the feed for replay — see
  [`docs/DCS.md`](../docs/DCS.md).
- LAST HEARD on Fly shows `INTERCOM` lines with what Whisper heard and what he
  made of it.
- He only hears the intercom PTT. The radio PTT still goes to ATC, and what you
  say on the intercom never reaches ATC.

### Changing the checks

Everything he does is in [`crew_chief/f16c.json`](crew_chief/f16c.json): the
phrases for each call, the cockpit conditions and their thresholds, and which
clip answers. `py -3 check_crew_chief.py` runs the whole launch against a
simulated jet, with no DCS, mic or sound.

The clips are in `crew_chief/sounds/`, with the words of each in
`crew_chief/captions.json`. `tools\build_crew_chief_sounds.py` rebuilds that
folder from the VoiceAttack pack and the mission file; it leaves your own
recordings in `sounds/Outside/` alone.

### Config keys (`config.json`)

| Key | Meaning |
|-----|---------|
| `crew_chief_enabled` | Turn the crew chief on |
| `crew_chief_ptt` | Intercom PTT buttons (same shape as `voice_ptt`) |
| `crew_chief_ptt_key` | Intercom PTT key |
| `crew_chief_output_device_name` | Sound device by name; empty is the Windows default |
| `crew_chief_output_device` | Sound device index, used when the name is empty |
| `crew_chief_volume` | 0.0–1.0 |
| `crew_chief_address` | `sir` or `maam` |
| `crew_chief_ground_crew` | Let the chief pass chocks, ground power, rearm and repair to DCS. On unless set to false |
| `crew_chief_mute_dcs_voice` | Hide the DCS pilot radio line for those requests. On unless set to false |

Crew chief voice from the Virtual F-16 Crew Chief VoiceAttack pack, used with permission.

---

## Voice options (pick one in Setup)

| Choice | API key? | Sound quality |
|--------|----------|----------------|
| **Windows voices** (default) | **No** — works out of the box | Robotic SAPI (David/Zira, etc.) |
| **Google Cloud TTS** (optional) | Yes — your own JSON credentials | Neural2 / WaveNet (much more natural) |

Most users can stay on **Windows voices** forever. Google is only if someone wants better audio and is willing to create a free-tier Google Cloud key.

---

## Google Cloud TTS (BYOK) — optional

Only needed if you select Google in Setup. Each user brings their **own** credentials. Nothing is shared on the squadron server.
Server ATIS is unchanged (still server-side).

### 1. Create a Google Cloud project + enable TTS
1. Open [Google Cloud Console](https://console.cloud.google.com/)
2. Create a project (or pick an existing one)
3. Enable billing (required even for the free monthly character quota)
4. APIs & Services → Library → enable **Cloud Text-to-Speech API**

### 2. Create a service account key
1. APIs & Services → Credentials → **Create credentials** → **Service account**
2. Name it e.g. `srs-atc-tts` → Create → Skip optional roles (TTS needs no special IAM role for the API call itself)
3. Open the service account → Keys → Add key → **Create new key** → **JSON**
4. Save the downloaded file into:
   `SRS-ExternalAudio-Remote\atc\secrets\google-tts.json`  
   (or any private path you prefer)

### 3. Wire it in Setup
1. Open the Flow app → **Setup**
2. Under **Text-to-speech**, choose **Google Cloud TTS (BYOK)**
3. **Browse…** to your JSON file
4. Pick Neural2 voices per agency (or type any valid Google voice id)
5. **Save setup**

### 4. Test
- Use **Hear locally** on Plan Flight to audition a step on speakers (same Google voice, no SRS).
- On Setup → Voices, open a voice picker and click **Preview** for a short sample.
- Use **TX → SRS** / Fly when you want to hear it on the radio frequency.

### Free tier notes
- Google gives a monthly free character allowance for WaveNet / Neural2 (see current Google TTS pricing).
- Phrase-board usage is tiny; you will rarely leave the free tier.
- Host: JSON stays in `atc/secrets/` (gitignored). Clients never receive it. Per-pilot cap defaults to 80,000 chars/month (`tts_session_char_cap`; `0` disables).
- If credentials are missing/invalid, transmits fail with a clear error instead of falling back silently.

### Config keys (`config.json`)
| Key | Example | Meaning |
|-----|---------|---------|
| `tts_provider` | `"google"` or `"windows"` | Which engine ExternalAudio uses |
| `google_credentials` | `atc/secrets/google-tts.json` | Path to service-account JSON (Host/Solo only) |
| `tts_session_char_cap` | `80000` | Per-pilot Google chars/month on the Host (`0` = no per-pilot cap) |
| `tts_voices` | `"en-US-Neural2-D"` etc. | Per-agency Google voice ids |

Voice catalog: https://cloud.google.com/text-to-speech/docs/voices

---

## Automatic clearance tuning (`config.json`)

Only needed if the defaults misjudge your field. Distances are metres.

| Key | Default | Meaning |
|-----|---------|---------|
| `auto_clearance_enabled` | `false` | Master switch for position-driven clearances |
| `auto_takeoff_clearance` | `true` | Cleared for takeoff when in position |
| `auto_monitor_tower` | `true` | Monitor tower when at the EOR |
| `auto_clearance_require_full_flight` | `true` | Every member must qualify, not just you |
| `auto_clearance_dwell_s` | `3.0` | Default hold time, when a step does not set its own |
| `position_lateral_margin_m` | `20` | Slack either side of the runway edge (fallback box only) |
| `position_box_m` | `900` | How far past the threshold counts as in position (fallback box only) |
| `position_heading_tolerance_deg` | `30` | How far off runway heading is tolerated |
| `position_heading_offset_deg` | `0` | Correction if the feed reports magnetic heading |
| `position_alt_tolerance_m` | `60` | Height band around field elevation |
| `position_max_speed_mps` | `12` | Above this you are rolling, not in position |
| `position_settled_speed_mps` | `2` | Stopped, for a step that asks for **settled** — tighter than the taxi limit above |
| `eor_radius_m` | `250` | Size of the EOR circle (fallback only; a drawn area wins) |
| `own_max_distance_m` | `20000` | Ignore a matched track further out than this |
| `zone_editor_port` | `8777` | Loopback port the zone editor serves the map on |

`check_runway_position.py` exercises the geometry and the zone containment tests
against synthetic data — worth running after editing any of these.
