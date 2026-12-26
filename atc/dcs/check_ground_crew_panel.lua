--[[
  Offline harness for ATC-GroundCrewPanel.lua. Not installed into DCS.

  The block expects the radio menu's own Lua state: data.pComm, Message, and
  DCS.getPlayerUnitType. This file stands those in, loads the block, and pumps
  its poll the way the menu's update callback would.
]]

local bin_dir, socket_dir, panel_path, port, scenario, seconds =
  arg[1], arg[2], arg[3], tonumber(arg[4]), arg[5] or "ready", tonumber(arg[6]) or 5

package.preload["socket.core"] =
  assert(package.loadlib(bin_dir .. "\\lua-socket.dll", "luaopen_socket_core"))
package.path = socket_dir .. "\\?.lua;" .. package.path
local socket = require("socket")

local function out(line)
  io.stdout:write(line, "\n")
  io.stdout:flush()
end

common = {
  role = {
    PLAYER = { dir = scenario == "vaicom" and "DISABLED_Player" or "PLAYER" },
    PLAYER_NAVY = { dir = "NAVY_Player" },
  },
}

local player = {}
world = {
  getPlayer = function()
    return player
  end,
}
speech = {
  make = function(message)
    return {
      subtitle = "Player: Place the wheel chocks",
      duration = 4.5,
      files = { "chocks.ogg" },
    }
  end,
}

local comm = {
  sendRawMessage = function(self, id, params)
    local dir = common.role.PLAYER.dir
    local built = speech.make({ sender = player })
    out(string.format(
      "SPEECH %s %s %d",
      tostring(built.subtitle),
      tostring(built.duration),
      built.files and #built.files or 0
    ))
    out(string.format(
      "CALL raw %s %d %s %s",
      tostring(id),
      #params,
      tostring(params[1]),
      tostring(dir)
    ))
  end,
}

data = {
  initialized = true,
  pUnit = {
    inAir = function()
      return scenario == "airborne"
    end,
  },
  pComm = scenario == "nocomm" and nil or comm,
}

Message = {
  wMsgLeaderGroundToggleWheelChocks = 101,
  wMsgLeaderGroundToggleElecPower = 102,
  wMsgLeaderGroundRepair = 103,
}

MissionResourcesDialog = {
  onRadioMenuRearm = function()
    out("CALL rearm " .. tostring(common.role.PLAYER.dir))
  end,
}

DCS = {
  getPlayerUnitType = function()
    if scenario == "a10" then
      return "A-10C_2"
    end
    if scenario == "nojet" then
      return nil
    end
    return "F-16C_50"
  end,
  getRealTime = function()
    return socket.gettime()
  end,
}

log = {
  INFO = 1,
  write = function(subsystem, level, text)
    out("LOG " .. tostring(text))
  end,
}

local callbacks = {}
if scenario == "dxgui" then
  -- Stock DCS does not pump radio-menu callbacks until something starts
  -- the GUI update loop. The block has to start that loop itself.
  package.preload["dxgui"] = function()
    return {
      SetupApplicationUpdateCallback = function()
        out("GUI setup")
      end,
      EnableHighSpeedUpdate = function(on)
        out("GUI highspeed " .. tostring(on))
      end,
      AddUpdateCallback = function(fn)
        callbacks[#callbacks + 1] = fn
        out("GUI callback")
      end,
    }
  end
end

local handle = assert(io.open(panel_path, "rb"))
local source = handle:read("*a")
handle:close()
local patched, count = source:gsub("local PORT = 8770", "local PORT = " .. tostring(port))
assert(count == 1, "expected exactly one PORT line in the panel block")
assert(loadstring(patched, "=ATC-GroundCrewPanel.lua"))()

local function pump()
  if scenario == "dxgui" then
    for i = 1, #callbacks do
      callbacks[i]()
    end
    return
  end
  PITBOSS_GROUND_POLL()
end

if scenario == "dxgui" then
  assert(#callbacks == 1, "the panel block did not register its GUI callback")
else
  assert(type(PITBOSS_GROUND_POLL) == "function", "the panel block did not expose its poll")
end

pump()
out("PATH " .. tostring(package.path))
out("READY")
local deadline = socket.gettime() + seconds
while socket.gettime() < deadline do
  pump()
  socket.sleep(0.005)
end
out("STOPPED")
