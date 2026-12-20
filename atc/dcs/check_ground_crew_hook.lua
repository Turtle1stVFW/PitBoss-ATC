--[[
  Offline harness for ATC-GroundCrewHook.lua. Not installed into DCS.

  check_crew_chief.py runs this with the Lua interpreter that ships with DCS
  (bin-mt\luae.exe) and the real LuaSocket, then talks to the hook over UDP
  exactly as PitBoss does. DCS itself is replaced by the fakes below: a
  net.dostring_in that runs the hook's Lua in a table standing in for another
  Lua state, and a radio menu that prints what it was asked to do.

    luae check_ground_crew_hook.lua <dcs bin dir> <LuaSocket dir> <hook.lua> <port> <scenario> <seconds>

  Prints "READY" once the hook is listening, then one line per thing DCS
  would have done:  CALL raw <message id> <arg count> <first arg> <player dir>
                    CALL rearm <player dir>
]]

local bin_dir, socket_dir, hook_path, port, scenario, seconds =
  arg[1], arg[2], arg[3], tonumber(arg[4]), arg[5] or "server", tonumber(arg[6]) or 5

package.preload["socket.core"] =
  assert(package.loadlib(bin_dir .. "\\lua-socket.dll", "luaopen_socket_core"))
package.path = socket_dir .. "\\?.lua;" .. package.path
local socket = require("socket")

local function out(line)
  io.stdout:write(line, "\n")
  io.stdout:flush()
end

-- ---------------------------------------------------------------------------
-- A stand-in for the Lua state that holds the DCS radio menu
-- ---------------------------------------------------------------------------

local function radio_state()
  local player = {}
  -- Same table the radio state exposes as speech, so a mute wrap of speech.make
  -- is what sendRawMessage sees.
  local speech_mod = {
    make = function(message)
      return {
        subtitle = "Player: Place the wheel chocks",
        duration = 4.5,
        files = { "chocks.ogg" },
      }
    end,
  }
  local world_mod = {
    getPlayer = function()
      return player
    end,
  }
  local comm = {
    sendRawMessage = function(self, id, params)
      local dir = common and common.role and common.role.PLAYER and common.role.PLAYER.dir or ""
      if speech_mod and speech_mod.make then
        local built = speech_mod.make({ sender = player })
        out(string.format(
          "SPEECH %s %s %d",
          tostring(built.subtitle),
          tostring(built.duration),
          built.files and #built.files or 0
        ))
      end
      out(string.format(
        "CALL raw %s %d %s %s",
        tostring(id),
        #params,
        tostring(params[1]),
        tostring(dir)
      ))
    end,
  }
  local unit = {
    inAir = function()
      return scenario == "airborne"
    end,
  }
  local data = { pUnit = unit, pComm = comm }
  if scenario == "nocomm" then
    data = {}
  end

  local panel = {
    getDataParameter = function(key)
      return data[key]
    end,
    newMessage = function(command, ...)
      local params = { ... }
      return {
        perform = function()
          comm:sendRawMessage(command, params)
        end,
      }
    end,
  }
  if scenario == "oldpanel" then
    panel.getDataParameter = nil
  end

  local message = {
    wMsgLeaderGroundToggleWheelChocks = 101,
    wMsgLeaderGroundToggleElecPower = 102,
    wMsgLeaderGroundRepair = 103,
  }
  if scenario == "nomessage" then
    message.wMsgLeaderGroundToggleWheelChocks = nil
  end

  local player_dir = "PLAYER"
  if scenario == "vaicom" then
    player_dir = "DISABLED_Player"
  end
  common = {
    role = {
      PLAYER = { dir = player_dir },
      PLAYER_NAVY = { dir = "NAVY_Player" },
    },
  }

  return {
    pcall = pcall,
    type = type,
    tostring = tostring,
    error = error,
    common = common,
    package = package,
    RadioCommandDialogsPanel = panel,
    Message = message,
    MissionResourcesDialog = {
      onRadioMenuRearm = function()
        local dir = common.role.PLAYER.dir
        out("CALL rearm " .. tostring(dir))
      end,
    },
    world = world_mod,
    speech = speech_mod,
  }
end

local function empty_state()
  return { pcall = pcall, type = type, tostring = tostring, error = error }
end

local states = {}
if scenario == "scripting" then
  states.server = empty_state()
  states.mission = empty_state()
  states.gui = empty_state()
  states.scripting = radio_state()
elseif scenario == "nopanel" then
  states.server = empty_state()
  states.mission = empty_state()
  states.gui = empty_state()
  states.scripting = empty_state()
elseif scenario == "client" then
  -- Multiplayer client: server and mission are not reachable. The radio
  -- menu is in "gui", and a missing state answers with nil.
  states.gui = radio_state()
  states.scripting = empty_state()
else
  states.server = radio_state()
  states.mission = empty_state()
  states.gui = empty_state()
  states.scripting = empty_state()
end

-- ---------------------------------------------------------------------------
-- A stand-in for the DCS hook environment
-- ---------------------------------------------------------------------------

local started = socket.gettime()
local callbacks = nil
local unit_name = "F-16C_50"
if scenario == "a10" then
  unit_name = "A-10C_2"
elseif scenario == "nojet" then
  unit_name = nil
end

DCS = {
  setUserCallbacks = function(t)
    callbacks = t
  end,
  getPlayerUnitType = function()
    return unit_name
  end,
  getRealTime = function()
    return socket.gettime() - started
  end,
}

log = {
  INFO = 1,
  WARNING = 2,
  ERROR = 3,
  write = function(subsystem, level, text)
    out("LOG " .. tostring(text))
  end,
}

net = {}
if scenario == "blocked" then
  net.dostring_in = function(state)
    error("net.dostring_in: target state '" .. tostring(state) .. "' is not allowed")
  end
elseif scenario == "refused" then
  -- DCS answers instead of raising: an error text and a false flag.
  net.dostring_in = function(state)
    return "state '" .. tostring(state) .. "' not in net.allow_dostring_in", false
  end
elseif scenario ~= "hidden" then
  net.dostring_in = function(state, code)
    local env = states[state]
    if not env then
      -- Recent DCS returns nil for a state that is not there.
      return nil
    end
    local chunk = assert(loadstring(code))
    setfenv(chunk, env)
    local result = chunk()
    if scenario == "scripting" then
      return result  -- older DCS: one return value
    end
    return result, true
  end
end

-- ---------------------------------------------------------------------------
-- Load the hook on a test port and pump frames
-- ---------------------------------------------------------------------------

local handle = assert(io.open(hook_path, "rb"))
local source = handle:read("*a")
handle:close()
local patched, count = source:gsub("GC%.PORT = 8769", "GC.PORT = " .. tostring(port))
assert(count == 1, "expected exactly one GC.PORT line in the hook")
assert(loadstring(patched, "=ATC-GroundCrewHook.lua"))()
assert(callbacks and callbacks.onSimulationFrame, "the hook did not register its callbacks")

callbacks.onSimulationStart()
callbacks.onSimulationFrame()
out("READY")
local deadline = socket.gettime() + seconds
while socket.gettime() < deadline do
  callbacks.onSimulationFrame()
  socket.sleep(0.005)
end
callbacks.onSimulationStop()
out("STOPPED")
