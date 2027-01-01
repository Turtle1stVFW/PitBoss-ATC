--[[
  PitBoss crew chief — F-16C cockpit mirror for the local virtual crew chief.

  Install via Setup → Controls → "Install DCS radio export…" or
  Install-DCS-Radio-Export.cmd (idempotent). Do not hand-edit Export.lua.

  Everything here is local to this PC. The script runs in the pilot's own DCS
  client, reads that pilot's own cockpit, and sends it to PitBoss on
  127.0.0.1. Nothing is sent to or read from the server or its mission.

  Performance (intentional):
    * Almost every frame: one time compare, then return.
    * Not in an F-16C: a unit-name keepalive every 5 s, nothing else.
    * In an F-16C: ~10 Hz, read a fixed list of cockpit arguments and send
      only the ones that changed, plus a full keyframe once a second.

  Sends UDP JSON to 127.0.0.1:8768
    {"t":123.4,"unit":"F-16C_50","seq":17,"full":0,"agl":12.4,"a":{"510":1,"95":0.36}}
]]

local CC = ATC_ExternalAudio_Cockpit or {}
ATC_ExternalAudio_Cockpit = CC

-- Capture the previous hooks once. Loading this file a second time in the
-- same Lua state must not chain the hooks to themselves.
if not CC._installed then
  CC._prevAfter = LuaExportAfterNextFrame
  CC._prevStart = LuaExportStart
  CC._prevStop = LuaExportStop
  CC._installed = true
end

CC.HOST = "127.0.0.1"
CC.PORT = 8768
CC.UNIT = "F-16C_50"
CC.INTERVAL = 0.1          -- cockpit sample period while in the jet
CC.KEYFRAME = 1.0          -- full snapshot period
CC.IDLE_INTERVAL = 5.0     -- keepalive period when not in an F-16C

-- Cockpit arguments the crew chief reacts to (F-16C_50 mainpanel / clickables).
CC.ARGS = {
  -- Power and pre-start
  510, -- MAIN PWR switch (OFF -1 / BATT 0 / MAIN PWR 1)
  585, -- FLCS PWR TEST switch (MAINT -1 / NORM 0 / TEST 1)
  518, -- FLCS RLY lamp
  512, -- MAIN GEN lamp
  515, -- STBY GEN lamp
  556, -- ENGINE FEED knob (OFF 0 / NORM 0.1 / AFT 0.2 / FWD 0.3)
  693, -- AIR SOURCE knob (OFF 0 / NORM 0.1 / DUMP 0.2 / RAM 0.3)
  600, -- Canopy handle (1 = down)
  607, -- Canopy lock
  357, -- ANTI-SKID switch (PARKING BRAKE 1 / ANTI-SKID 0 / OFF -1)
  440, -- INTERCOM volume knob (0..1)
  443, -- HOT MIC CIPHER switch
  -- Engine and EPU
  95,  -- Engine tachometer (60% = 0.346, 80% = 0.57, 90% = 0.705)
  94,  -- Nozzle position (0% = 0, 100% = 0.894)
  446, -- JFS RUN lamp
  447, -- JFS switch (START 1 / OFF / START 2)
  528, -- EPU switch (OFF -1 / NORM 0 / ON 1)
  579, -- EPU/GEN TEST switch (held = 1)
  523, -- EPU AIR lamp
  524, -- EPU HYDRAZN lamp
  526, -- EPU run lamp
  727, -- Oxygen diluter lever (100% = 1)
  449, -- ENG CONT switch (PRI 0 / SEC 1)
  635, -- SEC caution lamp
  117, -- MASTER CAUTION lamp
  -- Flight controls
  363, -- Speedbrake indicator (open 1 / closed -1)
  574, -- FLCS BIT switch
  570, -- FLCS BIT RUN lamp
  571, -- FLCS BIT FAIL lamp
  564, -- TRIM/AP DISC switch (DISC 0 / NORM 1)
  563, -- Pitch trim indicator
  561, -- Roll trim indicator
  565, -- Yaw trim knob
  736, -- Stick pitch
  737, -- Stick roll
  780, -- Rudder (about +/-0.23 at full travel)
  425, -- MANUAL PITCH override switch (held = 1)
  566, -- DIGITAL BACKUP switch (BACKUP = 1)
  131, -- DBU ON lamp
  -- Air refuel door and brakes
  555, -- AIR REFUEL switch (OPEN 1 / CLOSE 0)
  113, -- AR RDY lamp
  115, -- AR DISC lamp
  356, -- BRAKES channel switch (CHAN 1 = 1 / CHAN 2 = 0)
  781, -- Left toe brake
  782, -- Right toe brake
}

CC._next = 0
CC._nextKey = 0
CC._seq = 0
CC._last = {}
CC._inJet = false
CC._udp = nil
CC._socketTried = false

local function open_socket()
  if CC._udp or CC._socketTried then
    return CC._udp
  end
  CC._socketTried = true
  local ok, sock = pcall(function()
    package.path = package.path .. ";.\\LuaSocket\\?.lua"
    package.cpath = package.cpath .. ";.\\LuaSocket\\?.dll"
    local socket = require("socket")
    local udp = socket.udp()
    udp:settimeout(0)
    return udp
  end)
  if ok and sock then
    CC._udp = sock
  end
  return CC._udp
end

local function send(text)
  local udp = open_socket()
  if not udp then
    return
  end
  pcall(function()
    udp:sendto(text, CC.HOST, CC.PORT)
  end)
end

local function json_escape(s)
  s = tostring(s or "")
  return s:gsub("\\", "\\\\"):gsub('"', '\\"'):gsub("\n", "\\n"):gsub("\r", "\\r")
end

local function round2(v)
  if v >= 0 then
    return math.floor(v * 100 + 0.5) / 100
  end
  return -math.floor(-v * 100 + 0.5) / 100
end

local function send_keepalive(now, unit)
  CC._seq = CC._seq + 1
  send(string.format('{"t":%.2f,"unit":"%s","seq":%d,"full":1,"a":{}}', now, json_escape(unit), CC._seq))
end

local function sample(now, unit)
  local ok_dev, panel = pcall(GetDevice, 0)
  if not ok_dev or panel == nil or type(panel) == "number" then
    return
  end
  pcall(function()
    if panel.update_arguments then
      panel:update_arguments()
    end
  end)

  local full = now >= CC._nextKey
  if full then
    CC._nextKey = now + CC.KEYFRAME
  end

  local parts = {}
  for i = 1, #CC.ARGS do
    local n = CC.ARGS[i]
    local ok_val, v = pcall(function()
      return panel:get_argument_value(n)
    end)
    if ok_val and type(v) == "number" then
      v = round2(v)
      if full or CC._last[n] ~= v then
        CC._last[n] = v
        parts[#parts + 1] = string.format('"%d":%.2f', n, v)
      end
    end
  end
  local agl = nil
  if LoGetAltitudeAboveGroundLevel then
    local ok_agl, height = pcall(LoGetAltitudeAboveGroundLevel)
    if ok_agl and type(height) == "number" then
      agl = height
    end
  end
  -- Height above the ground can change while every switch stays still.
  -- Send it on the keyframe, and whenever the jet leaves or returns to the ground.
  local airborne = agl ~= nil and agl > 15
  if airborne ~= CC._airborne then
    CC._airborne = airborne
    full = true
  end
  if #parts == 0 and not full then
    return
  end
  if full and #parts == 0 then
    for i = 1, #CC.ARGS do
      local n = CC.ARGS[i]
      local v = CC._last[n]
      if type(v) == "number" then
        parts[#parts + 1] = string.format('"%d":%.2f', n, v)
      end
    end
  end
  if #parts == 0 then
    return
  end
  CC._seq = CC._seq + 1
  local agl_json = agl ~= nil and string.format(',"agl":%.1f', agl) or ""
  send(string.format(
    '{"t":%.2f,"unit":"%s","seq":%d,"full":%d%s,"a":{%s}}',
    now,
    json_escape(unit),
    CC._seq,
    full and 1 or 0,
    agl_json,
    table.concat(parts, ",")
  ))
end

function LuaExportStart()
  if CC._prevStart then
    pcall(CC._prevStart)
  end
  CC._next = 0
  CC._nextKey = 0
  CC._last = {}
  CC._inJet = false
  CC._airborne = false
end

function LuaExportStop()
  if CC._prevStop then
    pcall(CC._prevStop)
  end
  -- Tell PitBoss the mission ended so the chief does not wait on a dead feed.
  pcall(send_keepalive, 0, "")
  if CC._udp then
    pcall(function()
      CC._udp:close()
    end)
  end
  CC._udp = nil
  CC._socketTried = false
end

function LuaExportAfterNextFrame()
  if CC._prevAfter then
    pcall(CC._prevAfter)
  end

  -- Fast path: nearly every frame exits here (one compare).
  local now = LoGetModelTime and LoGetModelTime() or os.clock()
  if now < CC._next then
    -- Model time restarts with the mission; never wait on a stale deadline.
    if CC._next - now > CC.IDLE_INTERVAL + 1 then
      CC._next = 0
      CC._nextKey = 0
    end
    return
  end

  local unit = ""
  local ok, data = pcall(LoGetSelfData)
  if ok and data and data.Name then
    unit = tostring(data.Name)
  end

  if unit ~= CC.UNIT then
    CC._next = now + CC.IDLE_INTERVAL
    CC._inJet = false
    CC._last = {}
    pcall(send_keepalive, now, unit)
    return
  end

  if not CC._inJet then
    CC._inJet = true
    CC._nextKey = 0
    CC._last = {}
  end
  CC._next = now + CC.INTERVAL
  pcall(sample, now, unit)
end
