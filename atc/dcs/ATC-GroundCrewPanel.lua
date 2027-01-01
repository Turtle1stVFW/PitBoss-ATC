-- PitBoss ground crew panel (begin)
-- Appended to DCS\Scripts\UI\RadioCommandDialogPanel\RadioCommandDialogsPanel.lua
-- by Install DCS export. That file already runs inside the radio menu, which is
-- how VAICOM reaches the ground crew on a multiplayer client. A Saved Games
-- hook cannot cross into this state on a client: net.dostring_in returns nil.
--
-- Listens on 127.0.0.1:8770 only. Accepts the same fixed words as the hook.
-- Nothing received from the network is executed. To undo: remove this block,
-- or run py -3 install_dcs_radio_export.py --remove-panel
do
  local ROOT = base or _G
  local PORT = 8770
  local HOST = "127.0.0.1"
  local UNIT = "F-16C_50"
  local MUTE_HOLD = 3.0
  local MUTE_SPEECH = 0.4
  local VERSION = 9
  local mute_speech = false

  local VERBS = {
    ping = true,
    chocks_on = true,
    chocks_off = true,
    power_on = true,
    power_off = true,
    rearm = true,
    repair = true,
    tanker_rejoin = true,
    tanker_precontact = true,
    tanker_abort = true,
  }
  local TANKER = {
    tanker_rejoin = "wMsgLeaderIntentToRefuel",
    tanker_precontact = "wMsgLeaderReadyPreContact",
    tanker_abort = "wMsgLeaderAbortRefueling",
  }
  local MESSAGES = {
    chocks_on = { "wMsgLeaderGroundToggleWheelChocks", true },
    chocks_off = { "wMsgLeaderGroundToggleWheelChocks", false },
    power_on = { "wMsgLeaderGroundToggleElecPower", true },
    power_off = { "wMsgLeaderGroundToggleElecPower", false },
    repair = { "wMsgLeaderGroundRepair", nil },
  }

  local sock = nil
  local next_bind = 0
  local bind_warned = false
  local unmute_at = nil
  local mute_rearm = false
  local rearm_seen = false
  local rearm_grace = 0
  local saved_dir = nil
  local saved_navy = nil

  local function say(text)
    ROOT.pcall(function()
      if ROOT.log and ROOT.log.write then
        ROOT.log.write("PITBOSS.GROUNDCREW", ROOT.log.INFO or 1, text)
      elseif ROOT.print then
        ROOT.print("PITBOSS.GROUNDCREW " .. text)
      end
    end)
  end

  local function clock()
    local ok, now = ROOT.pcall(function()
      return ROOT.DCS.getRealTime()
    end)
    if ok and ROOT.type(now) == "number" then
      return now
    end
    return ROOT.os.clock()
  end

  local function unit_type()
    local ok, name = ROOT.pcall(function()
      return ROOT.DCS.getPlayerUnitType()
    end)
    if ok and ROOT.type(name) == "string" then
      return name
    end
    return ""
  end

  local function panel_data()
    if ROOT.type(data) == "table" then
      return data
    end
    local panel = ROOT.RadioCommandDialogsPanel
    if ROOT.type(panel) == "table" and ROOT.type(panel.data) == "table" then
      return panel.data
    end
    return nil
  end

  local function roles()
    local c = ROOT.common
    if ROOT.type(c) ~= "table" and ROOT.package and ROOT.package.loaded then
      c = ROOT.package.loaded.common
    end
    if ROOT.type(c) == "table" and ROOT.type(c.role) == "table" then
      return c.role
    end
    return nil
  end

  local function speech_mod()
    if ROOT.type(ROOT.speech) == "table" then
      return ROOT.speech
    end
    if ROOT.type(ROOT.base) == "table" and ROOT.type(ROOT.base.speech) == "table" then
      return ROOT.base.speech
    end
    if ROOT.package and ROOT.package.loaded and ROOT.type(ROOT.package.loaded.speech) == "table" then
      return ROOT.package.loaded.speech
    end
    return nil
  end

  local function player_unit()
    local api = ROOT.world
    if (ROOT.type(api) ~= "table" or api.getPlayer == nil) and ROOT.type(ROOT.base) == "table" then
      api = ROOT.base.world
    end
    if ROOT.type(api) ~= "table" or api.getPlayer == nil then
      return nil
    end
    local ok, unit = ROOT.pcall(api.getPlayer)
    if ok then
      return unit
    end
    return nil
  end

  -- DCS builds the pilot subtitle and waits for the line even when the sound
  -- folder is missing. Clear that player line while the mute is on, so the
  -- ground crew can answer straight away.
  local function arm_speech()
    local S = speech_mod()
    if not S or ROOT.type(S.make) ~= "function" or S.pitboss_make then
      return
    end
    S.pitboss_make = S.make
    S.make = function(message)
      local result = S.pitboss_make(message)
      if mute_speech and ROOT.type(result) == "table" then
        local player = player_unit()
        if player ~= nil and message and message.sender == player then
          result.subtitle = ""
          result.files = {}
          result.duration = MUTE_SPEECH
        end
      end
      return result
    end
  end

  local function mute_on()
    mute_speech = true
    arm_speech()
    local role = roles()
    if not role or ROOT.type(role.PLAYER) ~= "table" then
      return
    end
    if saved_dir == nil then
      saved_dir = role.PLAYER.dir
      if ROOT.type(role.PLAYER_NAVY) == "table" then
        saved_navy = role.PLAYER_NAVY.dir
      end
    end
    role.PLAYER.dir = "DISABLED_Player"
    if ROOT.type(role.PLAYER_NAVY) == "table" then
      role.PLAYER_NAVY.dir = "DISABLED_Player"
    end
    unmute_at = clock() + MUTE_HOLD
  end

  local function mute_off()
    mute_speech = false
    local role = roles()
    if role and saved_dir ~= nil then
      if ROOT.type(role.PLAYER) == "table" then
        role.PLAYER.dir = saved_dir
      end
      if ROOT.type(role.PLAYER_NAVY) == "table" and saved_navy ~= nil then
        role.PLAYER_NAVY.dir = saved_navy
      end
    end
    saved_dir = nil
    saved_navy = nil
    unmute_at = nil
    mute_rearm = false
    rearm_seen = false
    rearm_grace = 0
  end

  -- Rearm opens a window. The pilot line plays only after OK, which is
  -- usually later than the short mute used for chocks and ground power.
  local function rearm_open()
    local dialog = ROOT.MissionResourcesDialog
    if ROOT.type(dialog) ~= "table" or dialog.isVisible == nil then
      return nil
    end
    local ok, visible = ROOT.pcall(dialog.isVisible)
    if not ok then
      return nil
    end
    return visible and true or false
  end

  local function hold_rearm_mute()
    local open = rearm_open()
    if open == nil then
      mute_rearm = false
      unmute_at = clock() + MUTE_HOLD
      return
    end
    if open then
      rearm_seen = true
      return
    end
    if rearm_seen or clock() >= rearm_grace then
      mute_rearm = false
      unmute_at = clock() + MUTE_HOLD
    end
  end

  local function quote(value)
    local text = ROOT.tostring(value or ""):sub(1, 400)
    text = text:gsub("\\", "\\\\"):gsub('"', '\\"'):gsub("\n", "\\n"):gsub("\r", "\\r")
    return '"' .. text .. '"'
  end

  local function encode(out, id)
    return "{"
      .. '"pb":1'
      .. ',"id":' .. id
      .. ',"verb":' .. quote(out.verb)
      .. ',"ok":' .. (out.ok and "true" or "false")
      .. ',"reason":' .. quote(out.reason)
      .. ',"detail":' .. quote(out.detail)
      .. ',"unit":' .. quote(out.unit)
      .. ',"state":' .. quote(out.state)
      .. (out.ready ~= nil and (',"ready":' .. (out.ready and "true" or "false")) or "")
      .. (out.version ~= nil and (',"version":' .. ROOT.tostring(out.version)) or "")
      .. "}"
  end

  local function ready_reason(verb)
    local unit = unit_type()
    local info = panel_data()
    if unit == "" then
      return "no_jet", unit
    end
    if unit ~= UNIT then
      return "wrong_unit", unit
    end
    if not info or info.initialized == false then
      return "no_panel", unit
    end
    -- Tanker calls are made in the air. Ground crew calls are not.
    if info.pUnit ~= nil and TANKER[verb] == nil then
      local ok, flying = ROOT.pcall(function()
        return info.pUnit:inAir()
      end)
      if ok and flying then
        return "airborne", unit
      end
    end
    if TANKER[verb] == nil and info.pComm == nil then
      return "no_comm", unit
    end
    if TANKER[verb] ~= nil and info.pUnit == nil then
      return "no_comm", unit
    end
    return "", unit
  end

  local function norm_name(text)
    return (ROOT.string.upper(ROOT.tostring(text or "")):gsub("[^A-Z0-9]", ""))
  end

  local function tanker_fits(have, want)
    if have == "" then
      return false
    end
    -- No name: keep every tanker, then accept the call only if one remains.
    if want == "" then
      return true
    end
    if have == want then
      return true
    end
    if want:match("%d$") and #have == #want + 1 and have:sub(1, #want) == want and have:sub(-1):match("%d") then
      return true
    end
    if want:match("^%a+$") and have:sub(1, #want) == want and have:sub(#want + 1):match("^%d+$") then
      return true
    end
    return false
  end

  local function tanker_callsign(comm)
    local text = nil
    local owner = nil
    if comm.getUnit then
      local ok, found = ROOT.pcall(comm.getUnit, comm)
      if ok then
        owner = found
      end
    end
    local S = speech_mod()
    if S and ROOT.type(S.protocols) == "table" then
      local proto_id = S.defaultProtocol
      if ROOT.type(S.protocolByCountry) == "table" and owner and owner.getCountry then
        local ok_c, country = ROOT.pcall(owner.getCountry, owner)
        if ok_c and S.protocolByCountry[country] then
          proto_id = S.protocolByCountry[country]
        end
      end
      local proto = S.protocols[proto_id]
      if ROOT.type(proto) == "table" and ROOT.type(proto.makeCallsignString) == "function" then
        local ok, spoken = ROOT.pcall(proto.makeCallsignString, proto, comm)
        if ok then
          text = spoken
        end
      end
    end
    if (text == nil or text == "") and owner and owner.getCallsign then
      local ok, spoken = ROOT.pcall(owner.getCallsign, owner)
      if ok then
        text = spoken
      end
    end
    if (text == nil or text == "") and owner and owner.getName then
      local ok, spoken = ROOT.pcall(owner.getName, owner)
      if ok then
        text = spoken
      end
    end
    return norm_name(text)
  end

  -- Pick the tanker by callsign. Two tankers on one frequency stay distinct.
  local function find_tanker(want, mhz)
    local info = panel_data()
    local unit = info and info.pUnit
    if unit == nil or unit.getCoalition == nil then
      return nil, "no_comm", ""
    end
    local coal = ROOT.coalition or coalition
    if ROOT.type(coal) ~= "table" or ROOT.type(coal.getServiceProviders) ~= "function" then
      return nil, "no_api", ""
    end
    local ok_side, side = ROOT.pcall(function()
      return unit:getCoalition()
    end)
    if not ok_side or side == nil then
      return nil, "no_comm", ""
    end
    local service = coal.service and coal.service.TANKER
    if service == nil then
      return nil, "no_api", ""
    end
    local ok_list, tankers = ROOT.pcall(coal.getServiceProviders, side, service)
    if not ok_list or ROOT.type(tankers) ~= "table" then
      return nil, "no_tanker", ""
    end
    local matches = {}
    for i = 1, #tankers do
      local tanker = tankers[i]
      local comm = nil
      if tanker and tanker.getCommunicator then
        local ok, found = ROOT.pcall(tanker.getCommunicator, tanker)
        if ok then
          comm = found
        end
      end
      if comm then
        local have = tanker_callsign(comm)
        if tanker_fits(have, want) then
          local hz = nil
          if comm.getFrequency then
            local ok, got = ROOT.pcall(comm.getFrequency, comm)
            if ok then
              hz = got
            end
          end
          matches[#matches + 1] = { comm = comm, name = have, hz = hz }
        end
      end
    end
    if #matches == 0 then
      return nil, "no_tanker", ""
    end
    if #matches > 1 and ROOT.type(mhz) == "number" and mhz > 0 then
      local want_hz = mhz * 1000000
      local tuned = {}
      for i = 1, #matches do
        local hz = matches[i].hz
        if ROOT.type(hz) == "number" and ROOT.math.abs(hz - want_hz) < 10000 then
          tuned[#tuned + 1] = matches[i]
        end
      end
      if #tuned > 0 then
        matches = tuned
      end
    end
    if #matches > 1 then
      local names = {}
      for i = 1, #matches do
        names[#names + 1] = matches[i].name
      end
      return nil, "ambiguous", ROOT.table.concat(names, ",")
    end
    return matches[1].comm, "", matches[1].name
  end

  local function tanker_message(verb, comm)
    local message = ROOT.Message
    local name = TANKER[verb]
    local id = message and name and message[name]
    if id == nil then
      return nil
    end
    if verb == "tanker_abort" and comm.tonumber and theRadioCommandDialogsPanel then
      local ok, dialog = ROOT.pcall(function()
        return theRadioCommandDialogsPanel:getDialogFor(comm:tonumber())
      end)
      local stage = ok and dialog and dialog.dialogFsm and dialog.dialogFsm.state or nil
      if stage == "Contact" or stage == "Fuel transfering" then
        id = message.wMsgLeaderStopRefueling
      end
    end
    return id
  end

  local function parse_packet(payload)
    local id, verb, rest = payload:match("^PB1 (%d+) ([a-z_]+)(.*)$")
    if not id or #id > 9 then
      return nil
    end
    local mute = false
    local callsign = nil
    local mhz = nil
    for token in ROOT.string.gmatch(rest or "", "%S+") do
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
        mhz = ROOT.tonumber(raw)
      else
        return nil
      end
    end
    return id, verb, mute, callsign, mhz
  end

  local function handle(verb, mute, callsign, mhz)
    local reason, unit = ready_reason(verb)
    local out = {
      verb = verb,
      ok = false,
      reason = reason,
      detail = "",
      unit = unit,
      state = "panel",
    }
    if verb == "ping" then
      out.ok = true
      out.ready = reason == ""
      out.version = VERSION
      return out
    end
    if reason ~= "" then
      return out
    end
    if mute then
      mute_on()
      if verb == "rearm" then
        mute_rearm = true
        rearm_seen = false
        rearm_grace = clock() + 2.0
        unmute_at = nil
      end
    end
    local info = panel_data()
    if TANKER[verb] then
      local comm, why, detail = find_tanker(callsign or "", mhz)
      if not comm then
        out.reason = why
        out.detail = detail or ""
        return out
      end
      local id = tanker_message(verb, comm)
      if id == nil then
        out.reason = "no_message"
        return out
      end
      -- Tune the jet to this tanker, then send from the jet's communicator
      -- with the tanker as the message parameter. That is what the radio
      -- menu puts on the path when you pick the tanker and then the command.
      local panel = ROOT.RadioCommandDialogsPanel
      if ROOT.type(panel) ~= "table" or ROOT.type(panel.selectCommunicator) ~= "function" then
        out.reason = "no_api"
        return out
      end
      -- DCS's selectCommunicator tunes the radio and returns nothing.
      local tuned_ok = ROOT.pcall(panel.selectCommunicator, comm)
      if not tuned_ok then
        out.reason = "no_radio"
        return out
      end
      if info.pComm == nil or info.pComm.sendRawMessage == nil then
        out.reason = "no_comm"
        return out
      end
      info.pComm:sendRawMessage(id, { comm })
      out.ok = true
      out.reason = ""
      out.detail = detail or ""
      return out
    end
    if verb == "rearm" then
      local dialog = ROOT.MissionResourcesDialog
      if ROOT.type(dialog) ~= "table" or dialog.onRadioMenuRearm == nil then
        out.reason = "no_api"
        return out
      end
      dialog.onRadioMenuRearm()
      out.ok = true
      out.reason = ""
      return out
    end
    local spec = MESSAGES[verb]
    local message = ROOT.Message
    local id = spec and message and message[spec[1]]
    if id == nil then
      out.reason = "no_message"
      return out
    end
    local args = {}
    if spec[2] ~= nil then
      args[1] = spec[2]
    end
    info.pComm:sendRawMessage(id, args)
    out.ok = true
    out.reason = ""
    return out
  end

  -- Lua search paths are semicolon-separated. A missing trailing semicolon
  -- glues the next folder onto LuaSocket and crashes DCS while the mission loads.
  local function add_search_path(field, extra)
    local current = ROOT.package[field] or ""
    if ROOT.string.find(current, extra, 1, true) then
      if current ~= "" and ROOT.string.sub(current, -1) ~= ";" then
        ROOT.package[field] = current .. ";"
      end
      return
    end
    if current ~= "" and ROOT.string.sub(current, -1) ~= ";" then
      current = current .. ";"
    end
    ROOT.package[field] = current .. extra .. ";"
  end

  local function bind()
    if sock then
      return sock
    end
    local now = clock()
    if now < next_bind then
      return nil
    end
    next_bind = now + 5
    local ok, result = ROOT.pcall(function()
      add_search_path("path", ".\\LuaSocket\\?.lua")
      add_search_path("cpath", ".\\LuaSocket\\?.dll")
      local socket = ROOT.require("socket")
      local udp = socket.udp()
      local bound, err = udp:setsockname(HOST, PORT)
      if not bound then
        udp:close()
        ROOT.error(err)
      end
      udp:settimeout(0)
      return udp
    end)
    if ok then
      sock = result
      bind_warned = false
      say("radio menu listener on " .. HOST .. ":" .. PORT)
    elseif not bind_warned then
      bind_warned = true
      say("radio menu listener failed: " .. ROOT.tostring(result))
    end
    return sock
  end

  local function poll()
    if mute_rearm then
      hold_rearm_mute()
    elseif unmute_at and clock() >= unmute_at then
      mute_off()
    end
    local udp = bind()
    if not udp then
      return
    end
    for _ = 1, 4 do
      local payload, ip, reply_port = udp:receivefrom()
      if not payload then
        return
      end
      if ip == HOST and #payload <= 96 then
        local id, verb, mute, callsign, mhz = parse_packet(payload)
        if id then
          local out
          if VERBS[verb] then
            local ok, result = ROOT.pcall(handle, verb, mute, callsign, mhz)
            if ok then
              out = result
            else
              out = {
                verb = verb,
                ok = false,
                reason = "error",
                detail = ROOT.tostring(result),
                unit = "",
                state = "panel",
              }
            end
            if verb ~= "ping" then
              say(verb .. ": " .. (out.ok and "ok" or (out.reason .. " " .. out.detail)))
            end
          else
            out = { verb = verb, ok = false, reason = "unknown_verb", detail = "", unit = "", state = "panel" }
          end
          ROOT.pcall(function()
            udp:sendto(encode(out, id), ip, reply_port)
          end)
        end
      end
    end
  end

  local ok_gui, Gui = ROOT.pcall(function()
    return ROOT.require("dxgui")
  end)
  if ok_gui and Gui and Gui.AddUpdateCallback then
    -- The radio menu state does not pump update callbacks on its own.
    -- VAICOM starts that pump when the jet is entered. Without this, the
    -- listener never runs on a client that does not have VAICOM.
    if Gui.SetupApplicationUpdateCallback then
      ROOT.pcall(Gui.SetupApplicationUpdateCallback)
    end
    if Gui.EnableHighSpeedUpdate then
      ROOT.pcall(Gui.EnableHighSpeedUpdate, true)
    end
    Gui.AddUpdateCallback(poll)
    say("radio menu bridge v" .. VERSION .. " loaded")
  else
    -- The offline harness has no dxgui. It calls this poll itself.
    ROOT.PITBOSS_GROUND_POLL = poll
    say("radio menu bridge v" .. VERSION .. " loaded")
  end
end
-- PitBoss ground crew panel (end)
