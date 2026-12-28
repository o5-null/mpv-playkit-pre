# 右键菜单设计（agent 约定）

适用范围：本仓库生成的 `portable_config/menu.conf`。唯一来源是 `manifests/config.yml`，
由 `build/config.py` 生成标记区（另会追加自动发现的 k7sfunc 模板预设，见 `AUTO_LABELS`）；
**不要手改 menu.conf 标记区**。

## 一条原则

右键**直接菜单**只负责「启用/切换」和「简单倍率」，参数一律进**设置菜单**。

| 层 | 位置 | 放什么 |
| --- | --- | --- |
| 直接菜单 | `VS 滤镜 (&F)`、`原生滤镜 (&P)`、`倍数 (&M)`、`DLSS 超分 (&U)` | 套用/清空、引擎与预设切换、整数或半档倍率、开启/关闭 |
| 设置菜单 | `设置 (&V)` → 参数面板（`k7f_vpypar.lua`） | 阈值、顺序、模型、设备、日志、仅超分等需要解释的参数 |
| 原生滤镜选项 | `原生滤镜 (&P)` → 某引擎 → 参数 | `vf_playkit` 建链时才读的参数（cut/dup/mode/log），只能在子菜单里 |

硬规则：

1. 一级菜单项只做一件事：套用一个预设、切一个引擎、选一个倍率、开或关。
2. 需要读说明才知道含义的选项（阈值、顺序、模式、路径、模型号）不进直接菜单。
3. 父行只分组（`hidden` 或不可点），真正执行的是子行。
4. 一项一条命令，不把多个语义动作用 `;` 串在同一行（生成器负责的
   `set hwdec …; vf set …` 除外）。
5. 倍率只列常用档（1.5× / 2× / 3× …），上限由引擎能力表决定；
   「仅超分」这种改变语义的模式属于参数，不占直接菜单。
6. 菜单文案 ≤ 12 个全角字符，括号里放单键快捷键。

## DLSS 超分（vdlssg）

目标是「在 DLSS 补帧预设上叠加超分」，因此：

### 直接菜单

```
DLSS 超分 (&U)
    关闭 (&F)              script-message-to k7f_multi sr clear
    1.5× (&1)              script-message-to k7f_multi sr 1.5x
    2× (&2)                script-message-to k7f_multi sr 2x
```

- 只写倍率，不写顺序、不写「仅超分」。
- 当前链不是 `MEMC_DLSSG_NV.vpy`（vdlssg）时给出 OSD 提示：
  先套用 `Dlss` 预设，超分设置随后生效。`k7f_multi` 的实际做法是自动套用
  `~~/vs/MEMC_DLSSG_NV.vpy`（找不到才 OSD 报错）。
- 倍率是相对源尺寸的放大倍数；vpy 侧按源分辨率折算成绝对目标尺寸，
  必须严格大于源（插件只做 upscale）。

### 设置菜单（参数面板）

| 参数 | 取值 | 命令 |
| --- | --- | --- |
| DLSS 超分 | 关闭 / 1.5× / 2× / 仅超分 1.5× / 仅超分 2× | `script-message-to k7f_multi sr <clear\|1.5x\|2x\|1.5x only\|2x only>` |
| 超分顺序 | 先超分后插帧（0）/ 先插帧后超分（1） | `script-message-to k7f_multi sro 0\|1` |

- 面板里的「DLSS 超分」项只在当前帧生成层是 vdlssg 时出现；它把直接菜单省略的
  `1.5x only` / `2x only` 写法和 `sr_order` 一并覆盖。
- 「仅超分」= `multi=1`：只放大、不插帧；此时顺序无效，vpy 不向插件传 `sr_order`。
- 面板只做三件事：读 `~~/_cache/k7f_multi.json` 显示当前值、选中后发消息、重新打开面板。
  它**不**直接改 `vf` 链 —— 面板的 `apply()` 对单层预设会早退（`k7f_vpypar.lua:705-713`），
  两处同时写 `user-data` 会互相覆盖。

### 状态归属

`k7f_multi.lua` 是超分状态的唯一所有者：

- 持久化：`~~/_cache/k7f_multi.json` 的 `multi` / `sr` / `sro` / `sr_only`；
- 注入：观察 `vf`，把状态写进 `MEMC_DLSSG_NV.vpy` 的 `user-data`
  （`multi=N;sr=2x;sr_order=0`），与现有倍数注入同一条路径；
- 重设倍数会退出「仅超分」（用户选 4× 就是要 4×），但保留超分倍率；
- SR 会话是进程级单例，播放中换目标或开关超分只能提示「需重启 mpv」，
  不假装已经生效。

## vpy 侧语义（k7sfunc）

- `sr` 接受 `2x` / `2` / `1920x1080` / `1080p`；`FRAMEGEN_VPY` 按源尺寸折算成
  `WxH` 再交给插件。
- 只支持 vdlssg；其它引擎带 `sr` 直接报错（插件自己的文案）。
- 插件 SR 只收 RGBS（`vs-dlssg/src/sr_session.cpp:367-370`），
  所以打开 `sr` 时 `FRAMEGEN_VPY` 必须强制 RGBS，输出再转回 10bit YUV。
- `multi=1` 只能与 `sr` 同用，且不能传 `sr_order`（`fg_create.cpp` 的
  `readSuperResolution` / `validateMulti`）。

## 生成链与验收

```
manifests/config.yml  →  build/config.py  →  menu.conf 标记区 / input_uosc.conf
```

- 新增一段菜单要同时补：标记常量、`load()` 校验、`pack_config()` 开关、
  `render_*()`、`apply()` / `check()`。
- 改完用临时 stage 重新生成（`python -m build config --stage <dir> --pack vsdlssg`），
  再把 `menu.conf` 拷回 `portable_config/`；`check()` 必须通过。
- 真跑验证走 `python -m build regress --gpu`（或解 stage 直接起 mpv）。
