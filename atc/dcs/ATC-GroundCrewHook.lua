--[[
  PitBoss crew chief — ground crew bridge (F-16C).

  Install via Setup → Controls → "Install DCS export…" or
  Install-DCS-Radio-Export.cmd. The installer copies this file to
  Saved Games\DCS*\Scripts\Hooks\. Nothing in the DCS install folder is touched.

  What it does: when you ask the PitBoss crew chief for wheel chocks, ground
  power, the Rearm & Refuel window or a repair, PitBoss sends one word to this
  script on 127.0.0.1 and the script passes the request to DCS's own ground
  crew, the same way the radio menu (\ → Ground Crew) does. The same bridge
  sends tanker radio calls (request rejoin, ready pre-contact, abort) to the
  tanker whose callsign PitBoss named. Frequency alone is not enough: several
  tankers can share a frequency.

  Safety:
    * Listens on 127.0.0.1 only and ignores anything from another address.
    * Understands a fixed list of words (GC.VERBS). Anything else is refused.
    * Each word runs Lua written in this file. Nothing received from the
      network is ever executed.
    * Ground crew requests only act while you sit in an F-16C, on the ground.
    * Tanker requests act in the air, and only for the named tanker.

  DCS keeps its radio menu in a different Lua state from Saved Games hooks, so
  the request crosses over with net.dostring_in. DCS may block that call
  unless Saved Games\DCS*\Config\autoexec.cfg allows it; the installer offers
  to add the lines. "ping" reports what DCS allowed and where the radio menu
  was found.

  Performance: one time compare per frame; the socket is read 20 times a
  second and only while a mission is running.

  Protocol (UDP, one datagram each way):
    request   PB1 <id> <verb>                       e.g.  PB1 17 chocks_on
              PB1 <id> <verb> mute                  same, and hide the DCS pilot line
              PB1 <id> tanker_rejoin cs=TEXACO1     tanker call, callsign when several are up
              PB1 <id> tanker_rejoin mute cs=TEXACO1 mhz=251.000
    reply     {"pb":1,"id":17,"verb":"chocks_on","ok":true,"reason":"",
               "detail":"","unit":"F-16C_50","state":"server"}

  "mute" points the player speech folder at a name DCS has no sounds for, the
  same trick VAICOM uses, then puts the folder back a few seconds later. While
  that mute is on, the player subtitle is cleared and the wait is cut short.
  The ground crew reply still plays. Only the request that asked for mute does this.
]]

local GC = {}

GC.VERSION = 12
GC.MUTE_HOLD = 3.0     -- seconds the DCS pilot line stays hidden after a muted request
GC.MUTE_SPEECH = 0.4   -- seconds DCS waits on a muted pilot line before the ground crew answers
GC.HOST = "127.0.0.1"
GC.PORT = 8769
GC.UNIT = "F-16C_50"
GC.POLL = 0.05         -- seconds between socket reads
GC.REBIND = 5.0        -- seconds between attempts to open the socket
GC.MAX_PER_POLL = 4    -- requests handled per read

-- Lua states that may hold the DCS radio menu, most likely first.
-- Single player keeps it in "server". A multiplayer client cannot reach
-- "server" or "mission"; the state a client hook can call is "gui".
-- "scripting" is the older name some builds still answer to.
-- "hook" means the radio menu is already in this script's own Lua state.
GC.STATES = { "server", "mission", "gui", "scripting" }

-- Every word PitBoss may send. Keep in step with VERBS in ground_crew_link.py.
GC.VERBS = {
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
}

local TANKER = {
  tanker_rejoin = true,
  tanker_precontact = true,
  tanker_abort = true,
}

-- Radio messages behind the words: { Message name, arguments }.
local MESSAGES = {
  chocks_on  = { "wMsgLeaderGroundToggleWheelChocks", "true" },
  chocks_off = { "wMsgLeaderGroundToggleWheelChocks", "false" },
  power_on   = { "wMsgLeaderGroundToggleElecPower", "true" },
  power_off  = { "wMsgLeaderGroundToggleElecPower", "false" },
  repair     = { "wMsgLeaderGroundRepair", "" },
}

-- ---------------------------------------------------------------------------
-- Lua that runs inside the DCS radio menu's state. All of it is written here.
-- Each chunk returns a short word prefixed "pb:" so a reply from DCS itself
-- (an error, or a refusal) can never be mistaken for one of ours.
-- ---------------------------------------------------------------------------

local CHUNK = [==[
local function run()
  local P = RadioCommandDialogsPanel
  if type(P) ~= "table" then return "no_panel" end
  local get = P.getDataParameter
  local has_get = type(get) == "function"
  local unit = has_get and get("pUnit") or nil
  local comm = has_get and get("pComm") or nil
  if unit ~= nil then
    local ok, flying = pcall(function() return unit:inAir() end)
    if ok and flying then return "airborne" end
  end
  __BODY__
end
local ok, res = pcall(run)
if ok then return "pb:" .. tostring(res) end
return "pb:error:" .. tostring(res)
]==]

-- Hide the DCS pilot line for this request. The folder name is one DCS ships
-- no sounds for, which is how VAICOM's "disable player voice" works. The
-- previous folder is remembered so a later restore puts back whatever was
-- there, including VAICOM's own setting.
-- The missing folder silences the audio. DCS still builds the subtitle and
-- waits for the full line, which holds up the ground crew reply. While this
-- mute is on, the player speech result is cleared and shortened.
local MUTE_ON = [==[
local function roles()
  local c = common
  if type(c) ~= "table" and package and package.loaded then
    c = package.loaded.common
  end
  if type(c) == "table" and type(c.role) == "table" then
    return c.role
  end
  return nil
end
local function speech_mod()
  if type(speech) == "table" then
    return speech
  end
  if type(base) == "table" and type(base.speech) == "table" then
    return base.speech
  end
  if package and package.loaded and type(package.loaded.speech) == "table" then
    return package.loaded.speech
  end
  return nil
end
local function player_unit()
  local api = world
  if (type(api) ~= "table" or api.getPlayer == nil) and type(base) == "table" then
    api = base.world
  end
  if type(api) ~= "table" or api.getPlayer == nil then
    return nil
  end
  local ok, unit = pcall(api.getPlayer)
  if ok then
    return unit
  end
  return nil
end
local function arm_speech()
  local S = speech_mod()
  if not S or type(S.make) ~= "function" or S.pitboss_make then
    return
  end
  S.pitboss_make = S.make
  S.make = function(message)
    local result = S.pitboss_make(message)
    local saved = PITBOSS_GC
    if type(saved) == "table" and saved.mute_speech and type(result) == "table" then
      local player = player_unit()
      if player ~= nil and message and message.sender == player then
        result.subtitle = ""
        result.files = {}
        result.duration = 0.4
      end
    end
    return result
  end
end
local role = roles()
PITBOSS_GC = PITBOSS_GC or {}
PITBOSS_GC.mute_speech = true
arm_speech()
if role and type(role.PLAYER) == "table" then
  if PITBOSS_GC.player_dir == nil then
    PITBOSS_GC.player_dir = role.PLAYER.dir
    if type(role.PLAYER_NAVY) == "table" then
      PITBOSS_GC.navy_dir = role.PLAYER_NAVY.dir
    end
  end
  role.PLAYER.dir = "DISABLED_Player"
  if type(role.PLAYER_NAVY) == "table" then
    role.PLAYER_NAVY.dir = "DISABLED_Player"
  end
end
]==]

local MUTE_OFF = [==[
local function roles()
  local c = common
  if type(c) ~= "table" and package and package.loaded then
    c = package.loaded.common
  end
  if type(c) == "table" and type(c.role) == "table" then
    return c.role
  end
  return nil
end
local role = roles()
local saved = PITBOSS_GC
if type(saved) == "table" then
  saved.mute_speech = false
end
if role and type(saved) == "table" and saved.player_dir ~= nil then
  if type(role.PLAYER) == "table" then
    role.PLAYER.dir = saved.player_dir
  end
  if type(role.PLAYER_NAVY) == "table" and saved.navy_dir ~= nil then
    role.PLAYER_NAVY.dir = saved.navy_dir
  end
  saved.player_dir = nil
  saved.navy_dir = nil
end
return "pb:ok"
]==]

local MESSAGE_BODY = [==[
  local M = Message
  local id = M and M.__NAME__
  if id == nil then return "no_message" end
  if __MUTE__ then
    __MUTE_ON__
  end
  if comm ~= nil then
    comm:sendRawMessage(id, {__ARGS__})
    return "ok"
  end
  if has_get then return "no_comm" end
  if type(P.newMessage) == "function" then
    P.newMessage(id__MORE__):perform({})
    return "ok"
  end
  return "no_api"
]==]

local REARM_BODY = [==[
  local D = MissionResourcesDialog
  if type(D) ~= "table" or D.onRadioMenuRearm == nil then return "no_api" end
  if has_get and unit == nil then return "no_comm" end
  D.onRadioMenuRearm()
  return "ok"
]==]

local PROBE = [==[
local function flag(v) if v then return "1" end return "0" end
local function run()
  local P = RadioCommandDialogsPanel
  if type(P) ~= "table" then return "probe:panel=0" end
  local get = P.getDataParameter
  local has_get = type(get) == "function"
  local M = Message
  local D = MissionResourcesDialog
  return "probe:panel=1"
    .. ";get=" .. flag(has_get)
    .. ";new=" .. flag(type(P.newMessage) == "function")
    .. ";unit=" .. flag(has_get and get("pUnit") ~= nil)
    .. ";comm=" .. flag(has_get and get("pComm") ~= nil)
    .. ";chocks=" .. flag(M and M.wMsgLeaderGroundToggleWheelChocks ~= nil)
    .. ";power=" .. flag(M and M.wMsgLeaderGroundToggleElecPower ~= nil)
    .. ";repair=" .. flag(M and M.wMsgLeaderGroundRepair ~= nil)
    .. ";rearm=" .. flag(type(D) == "table" and D.onRadioMenuRearm ~= nil)
    .. ";mute=" .. flag(common and common.role and common.role.PLAYER ~= nil)
end
local ok, res = pcall(run)
if ok then return "pb:" .. tostring(res) end
return "pb:error:" .. tostring(res)
]==]

local function fill(template, values)
  -- MUTE_ON is inserted as Lua, not as a pattern replacement, so a nested
  -- fill cannot treat anything inside it as a capture.
  return (template:gsub("__(%u[%u_]*)__", function(key)
    local value = values[key]
    if value == nil then
      return "__" .. key .. "__"
    end
    return value
  end))
end

-- verb -> the Lua it runs. Built once, from the tables above only.
-- CODE is the plain request; CODE_MUTE hides the DCS pilot line first.
local CODE = {}
local CODE_MUTE = {}
for verb, spec in pairs(MESSAGES) do
  local args = spec[2]
  local body = {
    NAME = spec[1],
    ARGS = args,
    MORE = args ~= "" and (", " .. args) or "",
    MUTE_ON = MUTE_ON,
  }
  body.MUTE = "false"
  CODE[verb] = fill(CHUNK, { BODY = fill(MESSAGE_BODY, body) })
  body.MUTE = "true"
  CODE_MUTE[verb] = fill(CHUNK, { BODY = fill(MESSAGE_BODY, body) })
end
CODE.rearm = fill(CHUNK, { BODY = REARM_BODY })
CODE_MUTE.rearm = fill(CHUNK, {
  BODY = "  " .. MUTE_ON .. "\n" .. REARM_BODY,
})
local TANKER_CHUNK

local TANKER_MSG = {
  tanker_rejoin = { "wMsgLeaderIntentToRefuel", "" },
  tanker_precontact = { "wMsgLeaderReadyPreContact", "" },
  tanker_abort = { "wMsgLeaderAbortRefueling", "wMsgLeaderStopRefueling" },
}

local function tanker_code(verb, mute, callsign, hz)
  local spec = TANKER_MSG[verb]
  if not spec then
    return nil
  end
  return fill(TANKER_CHUNK, {
    CS = callsign or "",
    HZ = hz and string.format("%.0f", hz) or "nil",
    MSG = spec[1],
    STOP = spec[2] ~= "" and spec[2] or spec[1],
    HAS_STOP = spec[2] ~= "" and "true" or "false",
    MUTE = mute and "true" or "false",
    MUTE_ON = mute and MUTE_ON or "",
  })
end

-- Read "PB1 <id> <verb>" and the optional words after it.
-- A tanker call may name the tanker. Anything else on the line is refused.
local function parse_packet(data)
  local id, verb, rest = data:match("^PB1 (%d+) ([a-z_]+)(.*)$")
  if not id or #id > 9 then
    return nil
  end
  local mute = false
  local callsign = nil
  local mhz = nil
  for token in string.gmatch(rest or "", "%S+") do
    if token == "mute" then
      mute = true
    elseif token:sub(1, 3) == "cs=" then
      local raw = token:sub(4)
      if not raw:match("^[A-Z0-9]+$") or #raw > 16 or callsign ~= nil then
        return nil
      end
      callsign = raw
    elseif token:sub(1, 4) == "mhz=" then
      local raw = token:sub(5)
      if not raw:match("^%d+%.?%d*$") or mhz ~= nil then
        return nil
      end
      mhz = tonumber(raw)
    else
      return nil
    end
  end
  return id, verb, mute, callsign, mhz
end

-- Rearm's pilot line plays after the window is confirmed, so the mute stays
-- until that window closes.
local REARM_OPEN = [==[
local D = MissionResourcesDialog
if type(D) ~= "table" or D.isVisible == nil then return "pb:unknown" end
local ok, visible = pcall(D.isVisible)
if not ok then return "pb:unknown" end
if visible then return "pb:open" end
return "pb:closed"
]==]

-- Tanker calls run in the air. The callsign is written into this chunk only
-- after PitBoss has checked it is letters and digits. The chunk compares it;
-- it never runs anything that arrived on the socket.
TANKER_CHUNK = [==[
local function run()
  local P = RadioCommandDialogsPanel
  if type(P) ~= "table" then return "no_panel" end
  local get = P.getDataParameter
  local has_get = type(get) == "function"
  local unit = has_get and get("pUnit") or nil
  if has_get and unit == nil then return "no_comm" end
  local WANT = "__CS__"
  local WANT_HZ = __HZ__
  local coal = coalition
  if type(coal) ~= "table" and type(base) == "table" then
    coal = base.coalition
  end
  if type(coal) ~= "table" or type(coal.getServiceProviders) ~= "function" then
    return "no_api"
  end
  if unit == nil or unit.getCoalition == nil then return "no_comm" end
  local ok_side, side = pcall(function() return unit:getCoalition() end)
  if not ok_side or side == nil then return "no_comm" end
  local service = coal.service and coal.service.TANKER
  if service == nil then return "no_api" end
  local ok_list, tankers = pcall(coal.getServiceProviders, side, service)
  if not ok_list or type(tankers) ~= "table" then return "no_tanker" end

  local function norm(text)
    return (string.upper(tostring(text or "")):gsub("[^A-Z0-9]", ""))
  end
  local function callsign_of(comm)
    local text = nil
    local S = speech
    if type(S) ~= "table" and type(base) == "table" then
      S = base.speech
    end
    local owner = nil
    if comm.getUnit then
      local ok, found = pcall(comm.getUnit, comm)
      if ok then owner = found end
    end
    if type(S) == "table" and type(S.protocols) == "table" then
      local proto_id = S.defaultProtocol
      if type(S.protocolByCountry) == "table" and owner and owner.getCountry then
        local ok_c, country = pcall(owner.getCountry, owner)
        if ok_c and S.protocolByCountry[country] then
          proto_id = S.protocolByCountry[country]
        end
      end
      local proto = S.protocols[proto_id]
      if type(proto) == "table" and type(proto.makeCallsignString) == "function" then
        local ok, spoken = pcall(proto.makeCallsignString, proto, comm)
        if ok then text = spoken end
      end
    end
    if (text == nil or text == "") and owner and owner.getCallsign then
      local ok, spoken = pcall(owner.getCallsign, owner)
      if ok then text = spoken end
    end
    if (text == nil or text == "") and owner and owner.getName then
      local ok, spoken = pcall(owner.getName, owner)
      if ok then text = spoken end
    end
    return norm(text)
  end
  local function fits(have)
    if have == "" then return false end
    -- No name: keep every tanker, then accept the call only if one remains.
    if WANT == "" then return true end
    if have == WANT then return true end
    -- A DCS flight callsign adds one element digit: Texaco 1 is Texaco 1-1.
    if WANT:match("%d$") and #have == #WANT + 1 and have:sub(1, #WANT) == WANT and have:sub(-1):match("%d") then
      return true
    end
    -- "Texaco" with no number matches only when that brand is unique.
    if WANT:match("^%a+$") and have:sub(1, #WANT) == WANT and have:sub(#WANT + 1):match("^%d+$") then
      return true
    end
    return false
  end

  local matches = {}
  for i = 1, #tankers do
    local tanker = tankers[i]
    local comm = nil
    if tanker and tanker.getCommunicator then
      local ok, found = pcall(tanker.getCommunicator, tanker)
      if ok then comm = found end
    end
    if comm then
      local have = callsign_of(comm)
      if fits(have) then
        matches[#matches + 1] = { comm = comm, name = have, hz = nil }
        if comm.getFrequency then
          local ok, hz = pcall(comm.getFrequency, comm)
          if ok then matches[#matches].hz = hz end
        end
      end
    end
  end
  if #matches == 0 then return "no_tanker" end
  if #matches > 1 and WANT_HZ ~= nil then
    local tuned = {}
    for i = 1, #matches do
      local hz = matches[i].hz
      if type(hz) == "number" and math.abs(hz - WANT_HZ) < 10000 then
        tuned[#tuned + 1] = matches[i]
      end
    end
    if #tuned > 0 then matches = tuned end
  end
  if #matches > 1 then
    local names = {}
    for i = 1, #matches do
      names[#names + 1] = matches[i].name
    end
    return "ambiguous:" .. table.concat(names, ",")
  end

  local target = matches[1].comm
  local M = Message
  local id = M and M.__MSG__
  if id == nil then return "no_message" end
  if __HAS_STOP__ then
    local dialogs = P
    if type(dialogs.getDialogFor) ~= "function" then
      dialogs = theRadioCommandDialogsPanel
    end
    if (dialogs == nil or type(dialogs.getDialogFor) ~= "function") and type(base) == "table" then
      dialogs = base.RadioCommandDialogsPanel
    end
    if dialogs and target.tonumber and type(dialogs.getDialogFor) == "function" then
      local ok, dialog = pcall(function() return dialogs:getDialogFor(target:tonumber()) end)
      local stage = ok and dialog and dialog.dialogFsm and dialog.dialogFsm.state or nil
      if stage == "Contact" or stage == "Fuel transfering" then
        local stop = M and M.__STOP__
        if stop == nil then return "no_message" end
        id = stop
      end
    end
  end
  if __MUTE__ then
    __MUTE_ON__
  end
  -- The radio menu tunes the jet to the tanker, then sends from the jet's
  -- communicator with that tanker as the message parameter. An empty
  -- parameter list leaves the receiver nil, and the tanker never hears it.
  if type(P.selectCommunicator) ~= "function" then return "no_api" end
  -- DCS's selectCommunicator tunes the radio and returns nothing.
  pcall(P.selectCommunicator, target)
  local player = has_get and get("pComm") or nil
  if player == nil or player.sendRawMessage == nil then return "no_comm" end
  player:sendRawMessage(id, { target })
  return "ok:" .. matches[1].name
end
local ok, res = pcall(run)
if ok then return "pb:" .. tostring(res) end
return "pb:error:" .. tostring(res)
]==]

local KNOWN = {}
for i = 1, #GC.VERBS do
  KNOWN[GC.VERBS[i]] = true
end

-- ---------------------------------------------------------------------------
-- Hook side
-- ---------------------------------------------------------------------------

GC._udp = nil
GC._socket = nil
GC._next = 0
GC._nextBind = 0
GC._state = nil      -- the state the radio menu was found in
GC._warned = false
GC._unmute_at = nil  -- when to put the player speech folder back
GC._mute_state = nil
GC._mute_rearm = false
GC._rearm_seen = false
GC._rearm_grace = 0

local api = DCS or Sim

local function say(level, text)
  pcall(function()
    log.write("PITBOSS.GROUNDCREW", log[level] or log.INFO, text)
  end)
end

local function clock()
  local ok, now = pcall(function()
    return api.getRealTime()
  end)
  if ok and type(now) == "number" then
    return now
  end
  return os.clock()
end

local function unit_type()
  local ok, name = pcall(function()
    return api.getPlayerUnitType()
  end)
  if ok and type(name) == "string" then
    return name
  end
  return ""
end

-- Run one of our chunks in this hook's own state, or in another Lua state.
-- Returns the word it answered with, or nil and why DCS would not run it.
local function cross(state, code)
  local ok, result, success
  if state == "hook" then
    local chunk, err = loadstring(code)
    if not chunk then
      return nil, tostring(err)
    end
    ok, result = pcall(chunk)
    success = ok
  elseif type(net) ~= "table" or type(net.dostring_in) ~= "function" then
    return nil, "net.dostring_in is not available to hook scripts"
  else
    ok, result, success = pcall(net.dostring_in, state, code)
  end
  if not ok then
    return nil, tostring(result)
  end
  if type(result) == "string" and result:sub(1, 3) == "pb:" then
    return result:sub(4)
  end
  local detail = tostring(result)
  if success ~= nil then
    detail = detail .. " (" .. tostring(success) .. ")"
  end
  return nil, detail
end

-- Look for the radio menu in each candidate state.
local function probe()
  local report = {}
  local found = nil
  local order = { "hook" }
  for i = 1, #GC.STATES do
    order[#order + 1] = GC.STATES[i]
  end
  for i = 1, #order do
    local state = order[i]
    local word, detail = cross(state, PROBE)
    if word and word:sub(1, 6) == "probe:" then
      report[state] = word:sub(7)
      if not found and word:find("panel=1", 1, true) then
        found = state
      end
    elseif word then
      report[state] = word
    else
      report[state] = "blocked: " .. tostring(detail)
    end
  end
  if found and found ~= GC._state then
    say("INFO", "radio menu found in the '" .. found .. "' state")
  end
  GC._state = found
  return found, report
end

-- Why no state holds the radio menu: DCS refused every one, or it is not there.
local function why_not(report)
  local parts = {}
  local refused = true
  local order = { "hook" }
  for i = 1, #GC.STATES do
    order[#order + 1] = GC.STATES[i]
  end
  for i = 1, #order do
    local state = order[i]
    local line = tostring(report[state])
    parts[#parts + 1] = state .. ": " .. line
    -- The hook state answering "no panel" is normal. It does not mean DCS
    -- let the call through to the radio menu.
    if state == "hook" then
      if line:find("panel=1", 1, true) then
        refused = false
      end
    elseif line:sub(1, 8) ~= "blocked:" then
      refused = false
    end
  end
  return refused and "blocked" or "no_panel", table.concat(parts, " | ")
end

local function unmute(state)
  if not state then
    return
  end
  cross(state, MUTE_OFF)
  GC._unmute_at = nil
  GC._mute_state = nil
  GC._mute_rearm = false
  GC._rearm_seen = false
  GC._rearm_grace = 0
end

local function watch_rearm_mute(now)
  if not GC._mute_rearm then
    return
  end
  local word = cross(GC._mute_state or GC._state, REARM_OPEN)
  if word == "open" then
    GC._rearm_seen = true
    return
  end
  if word == "unknown" or GC._rearm_seen or now >= GC._rearm_grace then
    GC._mute_rearm = false
    GC._unmute_at = now + GC.MUTE_HOLD
  end
end

local function handle(verb, mute, callsign, mhz)
  local unit = unit_type()
  local out = { verb = verb, ok = false, reason = "", detail = "", unit = unit, state = GC._state or "" }

  if verb == "ping" then
    -- Always look again: ping is how PitBoss finds out what DCS allows.
    local state, report = probe()
    out.ok = true
    out.ready = false
    out.version = GC.VERSION
    out.state = state or ""
    out.probe = report
    if unit == "" then
      out.reason = "no_jet"
    elseif unit ~= GC.UNIT then
      out.reason = "wrong_unit"
    elseif not state then
      out.reason, out.detail = why_not(report)
    elseif report[state]:find("get=1", 1, true) and report[state]:find("comm=0", 1, true) then
      out.reason = "no_comm"
    else
      out.ready = true
    end
    return out
  end

  if unit == "" then
    out.reason = "no_jet"
    return out
  end
  if unit ~= GC.UNIT then
    out.reason = "wrong_unit"
    return out
  end

  local state = GC._state
  if not state then
    local report
    state, report = probe()
    if not state then
      out.reason, out.detail = why_not(report)
      return out
    end
  end
  out.state = state

  local code
  if TANKER[verb] then
    local hz = nil
    if type(mhz) == "number" and mhz > 0 then
      hz = mhz * 1000000
    end
    code = tanker_code(verb, mute, callsign, hz)
  else
    code = (mute and CODE_MUTE[verb]) or CODE[verb]
  end
  local word, detail = cross(state, code)
  -- The chunk may have hidden the pilot line even if the request then failed.
  if mute and word then
    GC._mute_state = state
    if verb == "rearm" and word == "ok" then
      GC._mute_rearm = true
      GC._rearm_seen = false
      GC._rearm_grace = clock() + 2.0
      GC._unmute_at = nil
    else
      GC._mute_rearm = false
      GC._unmute_at = clock() + GC.MUTE_HOLD
    end
  end
  if not word then
    GC._state = nil
    out.reason = "blocked"
    out.detail = state .. ": " .. tostring(detail)
  elseif word == "ok" or word:sub(1, 3) == "ok:" then
    out.ok = true
    if word:sub(1, 3) == "ok:" then
      out.detail = word:sub(4)
    end
  elseif word:sub(1, 6) == "error:" then
    out.reason = "error"
    out.detail = word:sub(7)
  else
    -- no_panel, no_comm, no_message, no_api, airborne, no_tanker, ambiguous
    local reason, extra = word:match("^([^:]+):(.*)$")
    out.reason = reason or word
    if extra and extra ~= "" then
      out.detail = extra
    end
    if word == "no_panel" then
      GC._state = nil
    end
  end
  return out
end

local ESCAPES = { ['"'] = '\\"', ["\\"] = "\\\\", ["\n"] = "\\n", ["\r"] = "\\r", ["\t"] = "\\t" }

local function quote(value)
  local text = tostring(value or ""):sub(1, 400)
  return '"' .. text:gsub('[%c"\\]', function(ch)
    return ESCAPES[ch] or string.format("\\u%04x", ch:byte())
  end) .. '"'
end

local function encode(out, id)
  local parts = {
    '"pb":1',
    '"id":' .. id,
    '"verb":' .. quote(out.verb),
    '"ok":' .. (out.ok and "true" or "false"),
    '"reason":' .. quote(out.reason),
    '"detail":' .. quote(out.detail),
    '"unit":' .. quote(out.unit),
    '"state":' .. quote(out.state),
  }
  if out.ready ~= nil then
    parts[#parts + 1] = '"ready":' .. (out.ready and "true" or "false")
  end
  if out.version ~= nil then
    parts[#parts + 1] = '"version":' .. tostring(out.version)
  end
  if out.probe ~= nil then
    local rows = {}
    local order = { "hook" }
    for i = 1, #GC.STATES do
      order[#order + 1] = GC.STATES[i]
    end
    for i = 1, #order do
      local state = order[i]
      rows[#rows + 1] = quote(state) .. ":" .. quote(out.probe[state])
    end
    parts[#parts + 1] = '"probe":{' .. table.concat(rows, ",") .. "}"
  end
  return "{" .. table.concat(parts, ",") .. "}"
end

local function close_socket()
  if GC._udp then
    pcall(function()
      GC._udp:close()
    end)
  end
  GC._udp = nil
end

local function open_socket(now)
  if GC._udp then
    return GC._udp
  end
  if now < GC._nextBind then
    return nil
  end
  GC._nextBind = now + GC.REBIND
  local ok, sock = pcall(function()
    if not GC._socket then
      -- Keep the trailing semicolon. Without it the next search folder is
      -- glued onto LuaSocket and a later require can crash DCS.
      local function add_search_path(field, extra)
        local current = package[field] or ""
        if string.find(current, extra, 1, true) then
          if current ~= "" and string.sub(current, -1) ~= ";" then
            package[field] = current .. ";"
          end
          return
        end
        if current ~= "" and string.sub(current, -1) ~= ";" then
          current = current .. ";"
        end
        package[field] = current .. extra .. ";"
      end
      add_search_path("path", ".\\LuaSocket\\?.lua")
      add_search_path("cpath", ".\\LuaSocket\\?.dll")
      GC._socket = require("socket")
    end
    local udp = assert(GC._socket.udp())
    local bound, err = udp:setsockname(GC.HOST, GC.PORT)
    if not bound then
      udp:close()
      error(err)
    end
    udp:settimeout(0)
    return udp
  end)
  if ok and sock then
    GC._udp = sock
    GC._warned = false
    say("INFO", "listening on " .. GC.HOST .. ":" .. GC.PORT)
  elseif not GC._warned then
    GC._warned = true
    say("WARNING", "cannot listen on " .. GC.HOST .. ":" .. GC.PORT .. ": " .. tostring(sock))
  end
  return GC._udp
end

local function poll(now)
  local udp = open_socket(now)
  if not udp then
    return
  end
  for _ = 1, GC.MAX_PER_POLL do
    local data, ip, port = udp:receivefrom()
    if not data then
      return
    end
    -- Loopback only. "PB1 <number> <word>", optionally followed by mute and,
    -- for a tanker call, the callsign. DCS ships Lua 5.1, whose patterns treat
    -- an optional capture as a failed match, so the words are read one by one.
    if ip == GC.HOST and #data <= 96 then
      local id, verb, mute, callsign, mhz = parse_packet(data)
      if id then
        local out
        if KNOWN[verb] then
          local ok, result = pcall(handle, verb, mute, callsign, mhz)
          if ok then
            out = result
          else
            out = { verb = verb, ok = false, reason = "error", detail = tostring(result), unit = "", state = "" }
          end
          if verb ~= "ping" then
            say("INFO", verb .. ": " .. (out.ok and "ok" or (out.reason .. " " .. out.detail)))
          end
        else
          out = { verb = verb, ok = false, reason = "unknown_verb", detail = "", unit = "", state = "" }
        end
        pcall(function()
          udp:sendto(encode(out, id), ip, port)
        end)
      end
    end
  end
end

local callbacks = {}

function callbacks.onSimulationStart()
  -- A new mission may be a new DCS session state: look for the menu again.
  GC._state = nil
  GC._next = 0
  GC._nextBind = 0
  -- Log where the radio menu is, so a blocked client leaves a line in dcs.log
  -- even before the pilot asks for chocks.
  local state, report = probe()
  if not state then
    local _reason, detail = why_not(report)
    say("INFO", "radio menu not reached: " .. tostring(detail))
  end
end

function callbacks.onSimulationStop()
  unmute(GC._mute_state or GC._state)
  close_socket()
  GC._state = nil
  GC._next = 0
  GC._nextBind = 0
end

function callbacks.onSimulationFrame()
  -- Fast path: nearly every frame exits here (one compare).
  local now = clock()
  if now < GC._next then
    if GC._next - now > GC.REBIND + 1 then
      GC._next = 0  -- the clock went backwards; never wait on a stale deadline
    end
    return
  end
  GC._next = now + GC.POLL
  if GC._mute_rearm then
    pcall(watch_rearm_mute, now)
  elseif GC._unmute_at and now >= GC._unmute_at then
    pcall(unmute, GC._mute_state or GC._state)
  end
  local ok, err = pcall(poll, now)
  if not ok and not GC._warned then
    GC._warned = true
    say("WARNING", "poll failed: " .. tostring(err))
  end
end

if api and api.setUserCallbacks then
  api.setUserCallbacks(callbacks)
  say("INFO", "ground crew bridge v" .. GC.VERSION .. " loaded")
end
