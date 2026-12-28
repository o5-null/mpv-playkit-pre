"""按档位包生成 portable_config 的差异部分。

基准 `portable_config/` 是 mpv-lazy 最后发版的配置（本地维护，只有 `shaders/`
跟随上游同步），本模块只做"每个包不一样"的那一点点：

1. 用 `manifests/config.yml` 的预设表重写 `input_uosc.conf` 与 `menu.conf` 里的
   VS 预设区（标记 `# >>> playkit-config:vf` 与 `# <<< playkit-config:vf` 之间）；
2. 用清单的 `native` 段生成 `menu.conf` 的原生滤镜区（标记
   `# >>> playkit-config:native` 与 `# <<< playkit-config:native` 之间，位置在
   VS 预设之后、着色器之前），只有列出的档位包才会出现；
3. 按该包启用的预设裁剪 `portable_config/vs/*.vpy`：没启用的预设，vpy 不进包。
4. 自动发现 `vs/` 里可用的 k7sfunc 模板（正文调用 `k7f.FRAMEGEN_VPY` / `k7f.AJI_VPY`
   且 `### 依赖：` 里的插件 DLL 已装进 stage）：清单 presets 没登记的模板自动追加到
   预设表末尾，标签取自 `AUTO_LABELS`，按键从空闲单键池分配。

标记区外的一切保持基准原样，所以改动都集中在清单里，构建出来的包也能一眼看出
"哪些预设可用、哪些为什么不可用"。
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

import yaml

from . import common

CONFIG_PATH = common.ROOT / "manifests" / "config.yml"
BASE_DIR = common.ROOT / "portable_config"
DEFAULT_PACK = "base"

BEGIN = "# >>> playkit-config:vf（由 manifests/config.yml 生成，勿手改）"
END = "# <<< playkit-config:vf"

# VS 预设区的标记行在模板里是缩进一层的（见 portable_config/menu.conf）：select.lua
# 按缩进建树，标记行在根层则预设行成了"隐藏标记的子菜单"，而 Windows 原生菜单
# 遇到 hidden 项会整棵子树丢掉（mpv-src/video/out/win32/menu.c:160 之前就已递归
# 建好了子菜单，随后 continue 跳过父项，子项随之消失）。缩进到 VS 滤镜之下后，
# 预设行与标记行同层，落进 VS 滤镜的子菜单，正常显示。
MENU_VF_INDENT = "\t"

# 原生滤镜区（menu.conf 里紧跟 VS 预设区，在着色器之前）
NATIVE_BEGIN = "# >>> playkit-config:native（由 manifests/config.yml 生成，勿手改）"
NATIVE_END = "# <<< playkit-config:native"

# 通用倍数区（menu.conf 里在着色器之后，对所有会读 user-data 的插帧生效）
MULTI_BEGIN = "# >>> playkit-config:multi（由 manifests/config.yml 生成，勿手改）"
MULTI_END = "# <<< playkit-config:multi"

# DLSS 超分区（menu.conf 里紧跟原生滤镜区；只对有 dlssg 预设的包出现）
SR_BEGIN = "# >>> playkit-config:sr（由 manifests/config.yml 生成，勿手改）"
SR_END = "# <<< playkit-config:sr"

# 设置区（menu.conf 里在「工具」与「关于」之间；input_uosc.conf 里紧跟 VS 预设之后）
VPY_BEGIN = "# >>> playkit-config:vpypar（由 manifests/config.yml 生成，勿手改）"
VPY_END = "# <<< playkit-config:vpypar"

# menu.conf 的标记行与禁用项要带状态：select.lua 不认 # 注释，任何一行都会变成
# 菜单项；hidden=true 让它不画，disabled=true 让它画成灰色且点不动。
MENU_HIDDEN = "\thidden=true"

INPUT_NAME = "input_uosc.conf"
MENU_NAME = "menu.conf"
VS_REL = "vs"

# ---------------------------------------------------------------- 自动发现
# k7sfunc 的 mpv 模板（MEMC_*/MIX_*）正文会调用这两个入口；旧 mpv-lazy vpy 不会，
# 以此区分"可自动上菜单的模板"与需要清单显式登记的旧预设。
TEMPLATE_CALL = re.compile(r"\bk7f\.(FRAMEGEN_VPY|AJI_VPY)\s*\(")
# 模板头部的依赖行：`### 依赖：vs-plugins\vflyhigh.dll + …`；只取 vs-plugins 下的
# 插件 DLL 名（引擎包是否随包不在发现时判断，缺引擎由 vpy 自己报错/降级，不算插件缺失）。
DEP_LINE = re.compile(r"^###\s*依赖[：:]\s*(.*)$")
PLUGIN_DLL = re.compile(r"vs-plugins[\\/][^\s+（()]+?\.dll", re.IGNORECASE)
# 需要 user-data 才能跑的叠加面板脚本：不自动上菜单（由清单里的 panel_set 预设承载）
AUTO_EXCLUDE = {"MIX_AJI.vpy"}
# 自动发现预设的标签（键为 vpy 去后缀）；未登记的兜底 "预设 <文件名>"
AUTO_LABELS = {
    "MEMC_FLYHIGH": "预设 补帧 FlyHigh 2-8× (DLC-vsFG)",
    "MEMC_LSFG_3.1": "预设 补帧 LSFG 3.1 2-8× (DLC-vsFG)",
    "MEMC_LSFG_4.0": "预设 补帧 LSFG 4.0 2-8× (DLC-vsFG)",
    "MEMC_RIFE_AJI": "预设 补帧 RIFE-AJI 2-6×",
    "MIX_UPSCALE_AJI": "预设 超分 AJI 2×",
    "MIX_TFIX_AJI": "预设 时序 AJI",
}
# 自动发现预设可用的按键池：基准 input_uosc.conf 里未占用的单字符键（mpv.conf 关了
# input-builtin-bindings，也没有 input.conf），按 vpy 文件名排序依次分配；用满即报错。
AUTO_KEYS = "abdefhijkmnopqrstuwy"

# input_uosc.conf 里命令列的起始宽度（沿用基准文件的排版）
INPUT_CMD_COL = 54
# menu.conf 里命令列的目标列（1 个 tab = 8 列）
MENU_CMD_COL = 48


# ---------------------------------------------------------------- 清单


def load(path: Path = CONFIG_PATH) -> dict:
    """读取配置清单并做结构校验（与 components.yml 的 schema 约定一致）。"""
    if not path.exists():
        common.fail(f"配置清单不存在: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != 1:
        common.fail(f"配置清单 schema 必须为 1: {path}")

    presets = data.get("presets") or []
    if not presets:
        common.fail(f"配置清单缺少 presets: {path}")
    ids: set[str] = set()
    keys: set[str] = set()
    stacks: set[tuple[str, ...]] = set()
    for preset in presets:
        for field in ("id", "key", "label"):
            if not preset.get(field):
                common.fail(f"配置清单的预设缺少 {field}: {preset}")
        # 一个预设可以是"叠加"：vpys 列出 2~3 个 vpy（插帧 → 超分 → 时序），
        # 旧的单脚本写法（vpy）继续支持，内部统一成列表。
        vpys = preset.get("vpys") or ([preset["vpy"]] if preset.get("vpy") else [])
        if not vpys:
            common.fail(f"配置清单的预设缺少 vpy/vpys: {preset}")
        preset["vpys"] = list(vpys)
        preset.setdefault("vpy", vpys[0])
        pid = preset["id"]
        if pid in ids:
            common.fail(f"配置清单预设 id 重复: {pid}")
        ids.add(pid)
        if preset["key"] in keys:
            common.fail(f"配置清单按键重复: {preset['key']}（{pid}）")
        keys.add(preset["key"])
        # 同一组叠加只允许出现一次（单个 vpy 可以出现在多个预设里，比如
        # "只补帧"和"补帧+超分+时序"共用 MEMC_RIFE_AJI.vpy）。
        # 面板预设（panel_set）共用 MIX_AJI.vpy，靠层/引擎区分，所以签名带上它。
        sig = tuple(preset["vpys"]) + tuple(preset.get("panel_set") or ())
        if sig in stacks:
            common.fail(f"配置清单 preset 的 vpy 组合重复: {pid}")
        stacks.add(sig)

    packs = data.get("packs") or {}
    if DEFAULT_PACK not in packs:
        common.fail(f"配置清单缺少 {DEFAULT_PACK} 包（不带档位的基础 stage）")
    for name, cfg in packs.items():
        unknown = sorted(set(cfg.get("enable") or []) - ids)
        if unknown:
            common.fail(f"配置清单 {name} 包引用了不存在的预设: {', '.join(unknown)}")

    # 预设可以声明自己吃 user-data 的 multi（通用倍数菜单只对这些预设生效）
    for preset in presets:
        if preset.get("multi") not in (None, True):
            common.fail(f"预设 {preset['id']} 的 multi 只能是 true 或省略")

    # 原生滤镜（menu.conf 里的独立段）：条目只能在限定包里出现。倍率不再写进命令，
    # 跟随「倍数」菜单，由 k7f_multi 在创建滤镜时注入，所以这里不收 multi 列表。
    native = data.get("native") or {}
    entries = native.get("entries") or []
    seen: set[str] = set()
    for entry in entries:
        for field in ("id", "label", "vf"):
            if not entry.get(field):
                common.fail(f"配置清单的原生滤镜条目缺少 {field}: {entry}")
        eid = entry["id"]
        if eid in seen:
            common.fail(f"配置清单原生滤镜 id 重复: {eid}")
        seen.add(eid)
        if entry.get("multi"):
            common.fail(f"原生滤镜 {eid} 不再支持 multi 列表：倍率跟随「倍数」菜单，删掉该字段")
        if not entry.get("packs"):
            common.fail(f"原生滤镜 {eid} 必须写明 packs（没有档位就永远不会生成）")
        unknown = sorted(set(entry["packs"]) - set(packs))
        if unknown:
            common.fail(f"原生滤镜 {eid} 引用了不存在的包: {', '.join(unknown)}")
        for option in entry.get("options") or []:
            for field in ("label", "message"):
                if not option.get(field):
                    common.fail(f"原生滤镜 {eid} 的参数子菜单缺少 {field}: {option}")
            items = option.get("entries") or []
            if not items:
                common.fail(f"原生滤镜 {eid} 的参数子菜单没有条目: {option}")
            for item in items:
                if "value" not in item or not item.get("label"):
                    common.fail(f"原生滤镜 {eid} 的参数条目缺少 value/label: {item}")

    # 通用倍数菜单（可选段）：条目只是倍数，命令全部交给 k7f_multi 落盘并套用
    multi = data.get("multi") or {}
    if multi:
        for field in ("section", "follow_label", "target"):
            if not multi.get(field):
                common.fail(f"配置清单的 multi 段缺少 {field}: {multi}")
        steps = multi.get("entries") or []
        if not steps or any(not isinstance(step, int) or step < 2 for step in steps):
            common.fail("配置清单的 multi.entries 必须是不小于 2 的整数列表")
        if len(set(steps)) != len(steps):
            common.fail("配置清单的 multi.entries 有重复值")

    # 补帧参数面板（可选段）：菜单只是入口，参数状态与套用都在 k7f_vpypar.lua 里
    vpypar = data.get("vpypar") or {}
    if vpypar:
        for field in ("section", "target", "key"):
            if not vpypar.get(field):
                common.fail(f"配置清单的 vpypar 段缺少 {field}: {vpypar}")

    # DLSS 超分（可选段）：直接菜单只有关闭与简单倍率，状态由 k7f_multi 落盘；
    # sr_order / 仅超分在「设置」参数面板里改。
    sr = data.get("sr") or {}
    if sr:
        for field in ("section", "follow_label", "target"):
            if not sr.get(field):
                common.fail(f"配置清单的 sr 段缺少 {field}: {sr}")
        preset_id = sr.get("preset") or "dlssg"
        if preset_id not in ids:
            common.fail(f"配置清单的 sr.preset 指向不存在的预设: {preset_id}")
        items = sr.get("entries") or []
        if not items:
            common.fail("配置清单的 sr.entries 不能为空")
        for item in items:
            if not item.get("label") or not item.get("value"):
                common.fail(f"配置清单的 sr 条目缺少 label/value: {item}")
    return data


def pack_config(name: str | None) -> dict:
    return _pack_config(load(), name)


def _pack_config(data: dict, name: str | None) -> dict:
    key = name or DEFAULT_PACK
    packs = data["packs"]
    if key not in packs:
        available = ", ".join(sorted(packs))
        common.fail(f"配置清单里没有包 {key}（可用: {available}）")
    native = data.get("native") or {}
    entries = [e for e in native.get("entries") or [] if key in e["packs"]]
    multi = data.get("multi") or {}
    vpypar = data.get("vpypar") or {}
    sr = data.get("sr") or {}
    # 通用倍数与补帧参数都只在"本包启用了会读 user-data 的预设"时才有意义
    # （base 包是 MVTools，不解析 user-data，生成了也只会是点不动的死选项）
    framegen_on = any(
        p.get("multi") for p in data["presets"] if p["id"] in packs[key].get("enable") or []
    )
    enable = set(packs[key].get("enable") or [])
    return {
        "name": key,
        "presets": data["presets"],
        "enable": enable,
        "native": native,
        "native_entries": entries,
        "multi": multi,
        "multi_on": bool(multi) and framegen_on,
        "vpypar": vpypar,
        "vpypar_on": bool(vpypar) and framegen_on,
        "sr": sr,
        # 超分只能用 DLSS：只有本包启用了 sr.preset（默认 dlssg）才生成这一段
        "sr_on": bool(sr) and (sr.get("preset") or "dlssg") in enable,
    }


# ---------------------------------------------------------------- 自动发现


def _template_text(vpy: Path) -> str:
    try:
        return vpy.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _plugin_deps(text: str) -> list[str]:
    """模板 `### 依赖：` 行里声明的 vs-plugins 插件 DLL（小写 basename 列表）。"""
    for line in text.splitlines():
        match = DEP_LINE.match(line.strip())
        if match:
            names = [Path(tok.replace("\\", "/")).name.lower()
                     for tok in PLUGIN_DLL.findall(match.group(1))]
            return sorted(set(names))
    return []


def template_files(vs_dir: Path) -> set[str]:
    """vs/ 下所有 k7sfunc 模板的文件名（自动发现的候选集）。"""
    if not vs_dir.is_dir():
        return set()
    return {vpy.name for vpy in vs_dir.glob("*.vpy")
            if TEMPLATE_CALL.search(_template_text(vpy))}


def discover_presets(stage: Path, data: dict, cfg: dict) -> list[dict]:
    """扫描 stage 的 vs/，把"插件已装齐、清单又没登记"的 k7sfunc 模板变成预设。

    判定顺序：
    1. 只认正文调用 k7f.FRAMEGEN_VPY / k7f.AJI_VPY 的模板（旧 mpv-lazy vpy 不算），
       并跳过 AUTO_EXCLUDE（叠加面板脚本 MIX_AJI.vpy，需要 user-data）；
    2. 清单 presets 里任何预设（启用与否）引用过的 vpy 不再自动追加，避免重复入口；
    3. `### 依赖：` 里列出的 vs-plugins 插件 DLL 必须在 stage 的插件目录里存在
       （按文件名在 vs-plugins/ 与 vapoursynth/plugins/ 下递归找：vsaji.dll 实际装在
       vs-plugins/aji/，不能按声明路径硬拼）；
    4. 标签与包内已启用预设同名时跳过（如 vs-aji 的面板预设已提供 补帧 RIFE-AJI /
       超分 AJI / 时序 AJI，直接模板再生成一份就是重复菜单项）。
    """
    vs_dir = _config_root(stage) / VS_REL
    if not vs_dir.is_dir():
        return []
    manual_vpys = {Path(p).name for preset in data["presets"] for p in _preset_vpys(preset)}
    enabled_labels = {p["label"] for p in data["presets"] if p["id"] in cfg["enable"]}
    used_keys = {p["key"] for p in data["presets"]}
    ids = {p["id"] for p in data["presets"]}
    plugin_dirs = (stage / "vs-plugins",
                   stage / "Lib" / "site-packages" / "vapoursynth" / "plugins")
    dll_names = {p.name.lower() for d in plugin_dirs if d.is_dir()
                 for p in d.rglob("*.dll")}
    keys = (k for k in AUTO_KEYS if k not in used_keys)
    found: list[dict] = []
    for vpy in sorted(vs_dir.glob("*.vpy")):
        if vpy.name in manual_vpys or vpy.name in AUTO_EXCLUDE:
            continue
        text = _template_text(vpy)
        call = TEMPLATE_CALL.search(text)
        if not call:
            continue
        deps = _plugin_deps(text)
        if not deps or any(dep not in dll_names for dep in deps):
            continue
        label = AUTO_LABELS.get(vpy.stem, f"预设 {vpy.stem}")
        if label in enabled_labels:
            continue
        key = next(keys, None)
        if key is None:
            common.fail(f"自动发现的预设超过按键池上限（{AUTO_KEYS}）: {vpy.name}")
        pid = f"auto_{vpy.stem.lower()}"
        while pid in ids:
            pid += "_"
        ids.add(pid)
        rel = f"{VS_REL}/{vpy.name}"
        entry = {
            "id": pid,
            "key": key,
            "vpy": rel,
            "vpys": [rel],
            "label": label,
            "gpu": True,
            "auto": True,
        }
        if call.group(1) == "FRAMEGEN_VPY":
            entry["multi"] = True
        found.append(entry)
    return found


# 预设按标签里的层（`预设 <层> ...`）排组：自动发现的预设插进同层，而不是追加到菜单末尾
LAYER_ORDER = {"补帧": 0, "超分": 1, "时序": 2, "叠加": 3}


def _label_layer(label: str) -> str:
    parts = label.split()
    return parts[1] if len(parts) >= 2 and parts[0] == "预设" else ""


def _merge_auto(presets: list[dict], enable: set[str], auto: list[dict]) -> list[dict]:
    """把自动发现的预设插到同层预设组里，保持菜单按层分组。

    插入位置是第一个「层序更靠后」或「同层但属于面板预设（panel_set）」的已启用预设之前；
    所以未登记的新补帧模板会排在已登记的补帧引擎之后、RIFE-AJI 面板预设之前。
    层名认不出来的（兜底标签）仍追加到末尾。
    """
    merged = list(presets)
    enabled = set(enable)
    for entry in auto:
        rank = LAYER_ORDER.get(_label_layer(entry["label"]))
        pos = len(merged)
        if rank is not None:
            for i, preset in enumerate(merged):
                if preset["id"] not in enabled:
                    continue
                other = LAYER_ORDER.get(_label_layer(preset.get("label", "")))
                if other is None:
                    continue
                if other > rank or (other == rank and preset.get("panel_set")):
                    pos = i
                    break
        merged.insert(pos, entry)
        enabled.add(entry["id"])
    return merged


def effective_config(stage: Path, pack: str | None = None) -> dict:
    """清单配置 + stage 里自动发现的预设（apply/check/regress 共用同一份结果）。"""
    data = load()
    cfg = _pack_config(data, pack)
    auto = discover_presets(stage, data, cfg)
    cfg["auto"] = auto
    if auto:
        cfg["enable"] = set(cfg["enable"]) | {p["id"] for p in auto}
        cfg["presets"] = _merge_auto(cfg["presets"], cfg["enable"], auto)
        framegen_on = any(p.get("multi") for p in cfg["presets"]
                          if p["id"] in cfg["enable"])
        cfg["multi_on"] = bool(cfg["multi"]) and framegen_on
        cfg["vpypar_on"] = bool(cfg["vpypar"]) and framegen_on
    return cfg


# ---------------------------------------------------------------- 生成文本


def _display_width(text: str) -> int:
    """按终端列宽估算（CJK 全角按 2 列），用于 menu.conf 的 tab 对齐。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


PANEL_TARGET = "k7f_vpypar"


def _panel_command(preset: dict) -> str:
    """交给参数面板（k7f_vpypar）的预设：先清链，再把层/引擎写进面板状态并重建。

    面板自己会用 `set_property_native('vf', …)` 写回一条 vapoursynth 条目，所以这里
    不能内联 user-data（vf 的字符串形式解析不了带 = 的值，mpv 会直接报参数错误）。
    """
    target = preset.get("panel") or PANEL_TARGET
    parts = ["set hwdec auto-copy", 'vf set ""']
    for kv in preset.get("panel_set") or []:
        parts.append(f"script-message-to {target} set {kv}")
    parts.append(f"script-message-to {target} apply")
    return "; ".join(parts)


def _vf_command(preset: dict) -> str:
    if preset.get("panel_set") or preset.get("panel"):
        return _panel_command(preset)
    # 先确保解码器交的是 CPU 帧：用过原生滤镜（hwdec=d3d11va）之后，VS 滤镜
    # 直接吃 D3D11 帧会失败。值没变时 mpv 不会真的重设（m_option_equal 判等），
    # 所以平时这条前缀没有额外代价。
    # vpys 有多个条目时就是一条叠加链（插帧 → 超分 → 时序），后面的用 vf append。
    vpys = preset.get("vpys") or [preset["vpy"]]
    chain = [f'vf set vapoursynth="~~/{vpys[0]}"']
    chain += [f'vf append vapoursynth="~~/{p}"' for p in vpys[1:]]
    return "set hwdec auto-copy; " + "; ".join(chain)


def _preset_vpys(preset: dict) -> list[str]:
    return preset.get("vpys") or [preset["vpy"]]


def _keep_vpys(presets: list[dict], enable: set[str]) -> set[str]:
    """本包要保留的 vpy 文件名（叠加预设会带多个）。"""
    keep: set[str] = set()
    for preset in presets:
        if preset["id"] not in enable:
            continue
        keep.update(Path(p).name for p in _preset_vpys(preset))
    return keep


def render_input(presets: list[dict], enable: set[str]) -> list[str]:
    """input_uosc.conf 的预设行：只生成本包启用的预设。

    未启用的 vpy 在装配时就被 prune 掉了，留着键位只会按下去没反应（菜单里
    点不动的灰条目同样只是噪音），所以整行不生成。
    """
    body = []
    for preset in presets:
        if preset["id"] not in enable:
            continue
        command = _vf_command(preset)
        hint = f"VS 滤镜 > {preset['label']}"
        pad = " " * max(2, INPUT_CMD_COL - len(command))
        body.append(f" {preset['key']:<18}{command}{pad}#! {hint}")
    return body


def render_menu(presets: list[dict], enable: set[str]) -> list[str]:
    """menu.conf 的预设行：只生成本包启用的预设（未启用的整行不出现）。"""
    body = []
    for preset in presets:
        if preset["id"] not in enable:
            continue
        label = preset["label"]
        # 命令列对齐到第 MENU_CMD_COL 列（label 从第 8 列开始）
        gap = MENU_CMD_COL - 8 - _display_width(label)
        tabs = "\t" * max(1, (gap + 7) // 8)
        body.append(f"\t{label}{tabs}{_vf_command(preset)}")
    return body


def _native_command(entry: dict) -> str:
    """原生滤镜条目的命令：先切解码器，再把 vf 规格交给 k7f_multi 套用。

    倍率不写死在命令里：它跟随「倍数」菜单，由 k7f_multi 在创建滤镜时一并注入。
    这样菜单里只有一个条目，也不会出现"先建滤镜、再改 multi"的二次初始化。
    """
    params = [f"{key}={value}" for key, value in (entry.get("params") or {}).items()]
    spec = ":".join([entry["vf"], *params])
    target = entry.get("target") or "k7f_multi"
    return f"set hwdec d3d11va; script-message-to {target} native {spec}"


def _native_options(entry: dict) -> list[str]:
    """原生滤镜条目的参数子菜单（切镜/去重阈值、VFG 档位）。

    值不拼进 vf 规格，而是发给 k7f_multi：它负责落盘、注入当前滤镜链并重建，
    这样菜单、状态文件和链路只有一套参数来源；最后一条「跟随默认」走 clear。
    """
    body = []
    target = entry.get("target") or "k7f_multi"
    for option in entry.get("options") or []:
        body.append(f"\t\t{option['label']}")
        for item in option.get("entries") or []:
            body.append(f"\t\t\t{item['label']}\t"
                        f"script-message-to {target} {option['message']} {item['value']}")
        body.append(f"\t\t\t跟随默认 (&F)\t"
                    f"script-message-to {target} {option['message']} clear")
    return body


def render_native(native: dict, entries: list[dict]) -> list[str]:
    """menu.conf 的原生滤镜区：段标题 + 清空 + 每个条目一个子菜单。

    带命令的行不能当父菜单（select.lua 会报 `has leading whitespace but no
    parent menu was defined`），所以条目本身只作分组标题，真正的套用命令放在
    子菜单里，参数子菜单再挂到同一级。条目为空时整段不生成。
    """
    if not entries:
        return []
    body = [native.get("section") or "原生滤镜 (&P)"]
    if native.get("clear_label"):
        body.append(f"\t{native['clear_label']}\t"
                    f"{native.get('clear_command') or 'vf clr playkit'}")
    for entry in entries:
        body.append(f"\t{entry['label']}")
        body.append(f"\t\t{entry.get('apply_label') or '套用 (&A)'}\t"
                    f"{_native_command(entry)}")
        body.extend(_native_options(entry))
    log = native.get("log")
    if log:
        body.append(f"\t{log.get('section') or '日志 (&L)'}")
        body.append(f"\t\t{log.get('follow_label') or '跟随默认 (&F)'}\t"
                    f"script-message-to k7f_multi log clear")
        for item in log.get("entries") or []:
            body.append(f"\t\t{item['label']}\t"
                        f"script-message-to k7f_multi log {item['value']}")
    return body


def _multi_command(multi: dict, step: int) -> str:
    """通用倍数菜单的命令：状态与套用都在 k7f_multi 里，菜单只发消息。"""
    return f"script-message-to {multi['target']} set {step}"


def render_multi(multi: dict, enabled: bool) -> list[str]:
    """menu.conf 的通用倍数区：段标题 + 跟随预设 + 每档倍数。

    该包没有会读 user-data 的预设时整段不生成（标记区之间留空）。
    """
    if not enabled:
        return []
    body = [multi["section"]]
    body.append(f"\t{multi['follow_label']}\t"
                f"script-message-to {multi['target']} clear")
    for step in multi["entries"]:
        body.append(f"\t{step}× (&{step})\t{_multi_command(multi, step)}")
    return body


def render_sr(sr: dict, enabled: bool) -> list[str]:
    """menu.conf 的 DLSS 超分区：关闭 + 目标分辨率档（720/1080/1440/2160）。

    只发消息给 k7f_multi：value 写分辨率上限（纯数字 = h:<n>），由 vpy 侧按源尺寸
    折算成绝对尺寸、不拉伸；目标不大于源时 vpy 退回 DLAA（只锐化）。菜单只给分辨率，
    仅超分 / 两轴上限 / DLAA / sr_order 这些参数走「设置」参数面板，不在菜单铺条目。
    """
    if not enabled:
        return []
    target = sr["target"]
    body = [sr["section"],
            f"\t{sr['follow_label']}\tscript-message-to {target} sr clear"]
    for item in sr["entries"]:
        body.append(f"\t{item['label']}\t"
                    f"script-message-to {target} sr {item['value']}")
    return body


def render_vpypar_input(vpypar: dict, enabled: bool) -> list[str]:
    """input_uosc.conf 的补帧参数快捷键：只发消息，具体参数在 OSD 面板里改。"""
    if not enabled:
        return []
    command = f"script-binding {vpypar['target']}/menu"
    pad = " " * max(2, INPUT_CMD_COL - len(command))
    return [f" {vpypar['key']:<18}{command}{pad}#! 设置 > 补帧参数"]


def render_vpypar_menu(vpypar: dict, enabled: bool) -> list[str]:
    """menu.conf 的补帧参数区：段标题 + 打开面板 + 查看当前参数。

    面板本身由 k7f_vpypar.lua 用 input.select 画，菜单只负责给出入口。
    """
    if not enabled:
        return []
    target = vpypar["target"]
    return [
        vpypar["section"],
        f"\t打开参数面板 (&A)\tscript-binding {target}/menu",
        f"\t当前参数 (&S)\tscript-message-to {target} status",
    ]


def _read_lines(path: Path) -> tuple[list[str], str]:
    """读文本并按原文件的行尾风格拆分（这两份基准文件是 CRLF）。"""
    raw = path.read_bytes().decode("utf-8")
    eol = "\r\n" if "\r\n" in raw else "\n"
    return raw.replace("\r\n", "\n").split("\n"), eol


def _write_lines(path: Path, lines: list[str], eol: str) -> None:
    path.write_bytes(eol.join(lines).encode("utf-8"))


def splice_block(path: Path, body: list[str], begin_text: str = BEGIN,
                 end_text: str = END) -> None:
    """把标记区之间的内容换成 body；标记缺失即报错（不做猜测式修补）。"""
    if not path.exists():
        common.fail(f"缺少配置文件: {path}")
    lines, eol = _read_lines(path)
    stripped = [ln.strip() for ln in lines]
    try:
        begin = stripped.index(begin_text)
        end = stripped.index(end_text)
    except ValueError:
        common.fail(f"{path.name} 缺少标记区（期望 {begin_text} / {end_text}）")
    if begin > end:
        common.fail(f"{path.name} 的标记区顺序颠倒（{begin_text}）")
    _write_lines(path, lines[:begin + 1] + body + lines[end:], eol)


# ---------------------------------------------------------------- 应用与校验


def _config_root(stage: Path) -> Path:
    return stage / "portable_config"


def prune_vpy(cfg_root: Path, keep: set[str]) -> int:
    """删掉本包不启用的 .vpy（k7f_bridge.py 之类的非 vpy 文件保留）。"""
    vs_dir = cfg_root / VS_REL
    if not vs_dir.is_dir():
        common.fail(f"portable_config 缺少 {VS_REL}/ 目录")
    removed = 0
    for vpy in sorted(vs_dir.glob("*.vpy")):
        if vpy.name not in keep:
            vpy.unlink()
            removed += 1
    return removed


def apply(stage: Path, pack: str | None = None, *, final: bool = True) -> None:
    """铺基准配置，并按 pack 生成预设区、裁剪 vpy。

    final=False 用于全量包"基础组件刚装完、档位组件还没装"的中间轮次（以及 dev
    本地 DLL 覆盖之前）：只渲染当前可用的预设、保留所有 k7sfunc 模板文件不裁，
    等组件/DLL 装齐后再以 final=True 重跑一次，自动发现才能看到新插件并决定去留。
    """
    if not BASE_DIR.exists():
        common.fail("仓库缺少 portable_config/（打包基准配置）")
    cfg = effective_config(stage, pack)
    presets, enable = cfg["presets"], cfg["enable"]

    # 本地跑过 mpv 之后基准目录里会多出 saved-props.json（save_global_props.lua
    # 写下的运行时状态），它不属于配置，不能跟着进包；_cache/ 的 .keep 占位
    # 目录要保留，缓存内容由 .gitignore 挡在仓库外。
    common.copy_tree(BASE_DIR, _config_root(stage), ignore=["saved-props.json"])
    splice_block(_config_root(stage) / INPUT_NAME, render_input(presets, enable))
    splice_block(_config_root(stage) / INPUT_NAME,
                 render_vpypar_input(cfg["vpypar"], cfg["vpypar_on"]),
                 VPY_BEGIN, VPY_END)

    menu = _config_root(stage) / MENU_NAME
    # 标记行本身也要藏起来，否则会变成两个打不开的空菜单
    splice_block(menu, render_menu(presets, enable),
                 BEGIN + MENU_HIDDEN, END + MENU_HIDDEN)
    splice_block(menu, render_native(cfg["native"], cfg["native_entries"]),
                 NATIVE_BEGIN + MENU_HIDDEN, NATIVE_END + MENU_HIDDEN)
    splice_block(menu, render_sr(cfg["sr"], cfg["sr_on"]),
                 SR_BEGIN + MENU_HIDDEN, SR_END + MENU_HIDDEN)
    splice_block(menu, render_multi(cfg["multi"], cfg["multi_on"]),
                 MULTI_BEGIN + MENU_HIDDEN, MULTI_END + MENU_HIDDEN)
    splice_block(menu, render_vpypar_menu(cfg["vpypar"], cfg["vpypar_on"]),
                 VPY_BEGIN + MENU_HIDDEN, VPY_END + MENU_HIDDEN)

    keep = _keep_vpys(presets, enable)
    if not final:
        keep |= template_files(_config_root(stage) / VS_REL)
    removed = prune_vpy(_config_root(stage), keep)
    auto_note = f"（自动发现 {len(cfg['auto'])} 个）" if cfg["auto"] else ""
    common.log(f"配置清单: pack={cfg['name']}，启用 {len(enable)} 个预设{auto_note}，"
               f"原生滤镜 {len(cfg['native_entries'])} 项，移除 {removed} 个未启用的 vpy")
    check(stage, pack, final=final)


def check(stage: Path, pack: str | None = None, *, final: bool = True) -> None:
    """校验 stage 里的配置确实符合清单（标记、vpy 集合、启用项都存在）。"""
    cfg = effective_config(stage, pack)
    cfg_root = _config_root(stage)
    # input_uosc.conf 是按键表，# 注释安全；menu.conf 由 select.lua 每行都当菜单项
    for name, begin_text, end_text in (
        (INPUT_NAME, BEGIN, END),
        (INPUT_NAME, VPY_BEGIN, VPY_END),
        (MENU_NAME, BEGIN + MENU_HIDDEN, END + MENU_HIDDEN),
        (MENU_NAME, NATIVE_BEGIN + MENU_HIDDEN, NATIVE_END + MENU_HIDDEN),
        (MENU_NAME, SR_BEGIN + MENU_HIDDEN, SR_END + MENU_HIDDEN),
        (MENU_NAME, MULTI_BEGIN + MENU_HIDDEN, MULTI_END + MENU_HIDDEN),
        (MENU_NAME, VPY_BEGIN + MENU_HIDDEN, VPY_END + MENU_HIDDEN),
    ):
        path = cfg_root / name
        if not path.exists():
            common.fail(f"stage 缺少 portable_config/{name}")
        lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()]
        if begin_text not in lines or end_text not in lines:
            common.fail(f"portable_config/{name} 缺少标记区: {begin_text}")

    # 原生滤镜段只在装了引擎的包里出现
    menu_text = (cfg_root / MENU_NAME).read_text(encoding="utf-8")

    # VS 预设区的标记必须缩进一层：标记在根层时，预设行会挂到隐藏标记底下，
    # Windows 原生菜单把隐藏项的整棵子树丢掉，用户只看到 VS 滤镜 > 清空。
    if render_menu(cfg["presets"], cfg["enable"]):
        indented = MENU_VF_INDENT + BEGIN + MENU_HIDDEN
        if indented not in menu_text.splitlines():
            common.fail(f"portable_config/{MENU_NAME} 的 VS 标记行没有缩进一层"
                        f"（应为 {indented!r}），预设会挂到隐藏项下而显示不出来")
    section = cfg["native"].get("section") or "原生滤镜 (&P)"
    if cfg["native_entries"] and section not in menu_text:
        common.fail(f"pack={cfg['name']} 缺少原生滤镜段: {section}")
    if not cfg["native_entries"] and section in menu_text:
        common.fail(f"pack={cfg['name']} 不该出现原生滤镜段（没有可用的引擎）")
    # 每个条目都要有那条"把规格发给 k7f_multi、倍率由它注入"的命令
    for entry in cfg["native_entries"]:
        if _native_command(entry) not in menu_text:
            common.fail(f"pack={cfg['name']} 的原生滤镜 {entry['id']} 命令没有生成")

    # 通用倍数段同理：只有本包启用了会读 user-data 的预设才出现
    multi = cfg["multi"]
    if multi:
        if cfg["multi_on"] and multi["section"] not in menu_text:
            common.fail(f"pack={cfg['name']} 缺少通用倍数段: {multi['section']}")
        if not cfg["multi_on"] and multi["section"] in menu_text:
            common.fail(f"pack={cfg['name']} 不该出现通用倍数段（没有会读 user-data 的预设）")

    # DLSS 超分段：只有启用了 dlssg 预设的包才出现
    sr = cfg["sr"]
    if sr:
        if cfg["sr_on"] and sr["section"] not in menu_text:
            common.fail(f"pack={cfg['name']} 缺少 DLSS 超分段: {sr['section']}")
        if not cfg["sr_on"] and sr["section"] in menu_text:
            common.fail(f"pack={cfg['name']} 不该出现 DLSS 超分段（没有 DLSS 预设）")
        if cfg["sr_on"]:
            for item in sr["entries"]:
                command = f"script-message-to {sr['target']} sr {item['value']}"
                if command not in menu_text:
                    common.fail(f"pack={cfg['name']} 的 DLSS 超分条目没有生成: {item['label']}")

    # 补帧参数面板同理；快捷键与菜单入口要一起出现，否则菜单里点开也没法按键打开
    vpypar = cfg["vpypar"]
    if vpypar:
        if cfg["vpypar_on"] and vpypar["section"] not in menu_text:
            common.fail(f"pack={cfg['name']} 缺少设置段: {vpypar['section']}")
        if not cfg["vpypar_on"] and vpypar["section"] in menu_text:
            common.fail(f"pack={cfg['name']} 不该出现补帧参数段（没有会读 user-data 的预设）")
        input_text = (cfg_root / INPUT_NAME).read_text(encoding="utf-8")
        binding = f"script-binding {vpypar['target']}/menu"
        if cfg["vpypar_on"] and binding not in input_text:
            common.fail(f"pack={cfg['name']} 缺少补帧参数快捷键: {binding}")
        if not cfg["vpypar_on"] and binding in input_text:
            common.fail(f"pack={cfg['name']} 不该出现补帧参数快捷键（没有会读 user-data 的预设）")
    for entry in cfg["native_entries"]:
        rel = entry.get("file")
        if not rel:
            continue
        # 中间 stage 可能还没装组件；装了目录却缺文件才算错
        if not (stage / Path(rel).parts[0]).exists():
            continue
        if not (stage / rel).exists():
            common.fail(f"pack={cfg['name']} 的原生滤镜 {entry['id']} 缺少 {rel}")

    vs_dir = cfg_root / VS_REL
    keep = _keep_vpys(cfg["presets"], cfg["enable"])
    if not final:
        keep |= template_files(vs_dir)
    actual = {p.name for p in vs_dir.glob("*.vpy")} if vs_dir.is_dir() else set()
    missing = sorted(keep - actual)
    if missing:
        common.fail(f"pack={cfg['name']} 启用的 vpy 不在包里: " + ", ".join(missing))
    stray = sorted(actual - keep)
    if stray:
        common.fail(f"pack={cfg['name']} 里有多余的 vpy（清单未启用）: " + ", ".join(stray))
