--[[
k7f_log.lua —— 控制台日志等级（右键菜单「日志 (&L)」）

mpv 的 msg-level 是“按模块”的日志等级，本脚本只改这个属性，不碰解码、
滤镜或引擎的任何行为。选择写到 ~~/_cache/k7f_log.json，重启后沿用；
没有保存过时不改 mpv 的默认等级。

预设：
  quiet    all=error                        只留错误
  normal   all=status                       mpv 默认
  verbose  all=info                         常规详细信息
  debug    all=info + playkit/vapoursynth/vd/vf/vo/cplayer=debug
           只把补帧相关模块调到 debug，输出量可控
  all      all=debug                        全部模块 debug，非常吵，仅排障用

脚本消息：
  script-message-to k7f_log level debug
  script-message-to k7f_log status
]]

local mp = require 'mp'
local msg = require 'mp.msg'

-- k7f_bridge.lua 与本文件同目录，但不保证它一定存在：
-- 某些精简包里只有本脚本；那几件小事（expand / 读 JSON）就地实现。
local function load_bridge()
    local ok, mod = pcall(require, 'k7f_bridge')
    if ok and type(mod) == 'table' then
        return mod
    end
    local source = debug.getinfo(1, 'S').source or ''
    local here = source:match('^@(.*[/\\])') or ''
    local candidates = {
        here .. 'k7f_bridge.lua',
        mp.command_native({ 'expand-path', '~~/scripts/k7f_bridge.lua' }),
    }
    for _, path in ipairs(candidates) do
        local chunk = path and loadfile(path)
        if chunk then
            local loaded = chunk()
            if type(loaded) == 'table' then return loaded end
        end
    end
    return nil
end

local B = load_bridge()

local STATE_FILE = '~~/_cache/k7f_log.json'

-- save 给真正按帧输出的模块用：这些模块的 debug 会刷屏，save 时一律压到 info
local function split_locations(text)
    local out = {}
    local normalized = tostring(text or ''):gsub(',', ';')
    for part in normalized:gmatch('[^;]+') do
        local key, value = part:match('^%s*([^=]-)%s*=%s*(.-)%s*$')
        if key and key ~= '' then
            out[key:lower()] = value
        end
    end
    return out
end

local function join_locations(map)
    local keys = {}
    for key in pairs(map) do
        keys[#keys + 1] = key
    end
    table.sort(keys)

    local parts = {}
    for _, key in ipairs(keys) do
        parts[#parts + 1] = key .. '=' .. map[key]
    end
    return table.concat(parts, ',')
end

local function expand_path(path)
    if B and B.expand then
        return B.expand(path)
    end
    local ok, out = pcall(mp.command_native, { 'expand-path', path })
    if ok and type(out) == 'string' and out ~= '' then
        return out
    end
    return path
end

local function read_json(path)
    if B and B.read_json then
        return B.read_json(expand_path(path))
    end
    local fh = path and io.open(expand_path(path), 'r')
    if not fh then
        return nil, '打不开文件'
    end
    local text = fh:read('*a')
    fh:close()
    if not text or text == '' then
        return nil, '文件为空'
    end
    local ok, data = pcall(require('mp.utils').parse_json, text)
    if not ok or type(data) ~= 'table' then
        return nil, '解析失败'
    end
    return data
end

local function write_json(path, data)
    local target = expand_path(path)
    if B and B.write_json then
        return B.write_json(target, data)
    end
    local utils = require 'mp.utils'
    local ok, text = pcall(utils.format_json, data, { indent = '    ' })
    if not ok or not text then
        return false, 'format_json 失败'
    end
    local fh, err = io.open(target, 'w')
    if not fh then
        -- 首次运行可能没有 _cache 目录
        local utils = require 'mp.utils'
        local dir = utils.split_path(target)
        if dir and dir ~= '' and utils.mkdir_p then
            pcall(utils.mkdir_p, dir)
            fh, err = io.open(target, 'w')
        end
    end
    if not fh then
        return false, tostring(err)
    end
    fh:write(text)
    fh:close()
    return true
end

-- 场景：看电影时只想看到错误，画面卡了才临时开调试。
-- level 消息保存当前等级为默认（写盘）；once 消息只对本次播放生效。
local PRESETS = {
    quiet = {
        label = '安静（只报错）',
        value = 'all=error',
    },
    normal = {
        label = '普通（mpv 默认）',
        value = 'all=status',
    },
    verbose = {
        label = '详细（info）',
        value = 'all=info',
    },
    debug = {
        label = '补帧调试（playkit/vapoursynth=debug）',
        -- 只调补帧相关模块：全量 all=debug 会被 ffmpeg/libplacebo 淹掉
        value = 'all=info,playkit=debug,vapoursynth=debug,vd=debug,vf=debug,vo=debug,cplayer=debug',
    },
    all = {
        label = '全部调试（all=debug，输出很多）',
        value = 'all=debug',
    },
}

-- 保存默认等级时用的压制名单（按帧输出的模块）
local SAVE_CAP = {
    playkit = 'info',
    vapoursynth = 'info',
    vd = 'info',
    vf = 'info',
    vo = 'info',
    cplayer = 'info',
}

local function state_path()
    return expand_path(STATE_FILE)
end

local function apply(name, silent, persist)
    local preset = PRESETS[name]
    if not preset then
        msg.warn('未知的日志等级: ' .. tostring(name))
        return false
    end

    local ok, err = pcall(mp.set_property, 'msg-level', preset.value)
    if not ok then
        msg.error('设置 msg-level 失败: ' .. tostring(err))
        return false
    end

    if persist ~= false then
        -- 保存时压制按帧输出的模块：上次开了全部调试，下次启动不该继续刷
        local saved = split_locations(preset.value)
        for key, cap in pairs(SAVE_CAP) do
            local cur = saved[key]
            if cur == 'debug' or cur == 'trace' or cur == 'v' then
                saved[key] = cap
            end
        end
        write_json(state_path(), { level = name, msg_level = join_locations(saved) })
    end

    if not silent then
        mp.osd_message('日志：' .. preset.label .. (persist == false and '（本次）' or ''), 2)
    end
    return true
end

-- 启动时只恢复保存过的选择；没有记录就保留命令行/配置里的 msg-level
local saved = read_json(state_path())
if saved and PRESETS[saved.level] then
    -- 旧版存了 msg_level 字段就沿用；新版只存 level，用预设值
    local preset = PRESETS[saved.level]
    local value = preset.value
    if type(saved.msg_level) == 'string' and saved.msg_level ~= '' then
        value = saved.msg_level
    end
    pcall(mp.set_property, 'msg-level', value)
end

mp.register_script_message('level', function(name)
    apply(tostring(name or ''):gsub('%s+', ''), false, true)
end)

-- 一次性等级：只作用于本次播放，不写盘
mp.register_script_message('once', function(name)
    apply(tostring(name or ''):gsub('%s+', ''), false, false)
end)

mp.register_script_message('status', function()
    local cur = mp.get_property('msg-level') or '?'
    mp.osd_message('日志等级：' .. cur, 3)
    msg.info('当前 msg-level: ' .. cur)
end)
