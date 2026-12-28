"""打包后的回归测试：拿 stage 里的 mpv 逐个跑清单启用的滤镜链。

与 smoke 的分工：

- `smoke` 只管"这个包能起来"：一次恒等 vpy，覆盖 mpv / python / yt-dlp 三个入口；
- `regress` 管"包里每条链真的能建起来"：按档位包读 manifests/config.yml，
  逐个预设起一次 mpv，面板预设直接用 user-data 驱动（不经过菜单与脚本 IPC），
  再逐个原生滤镜条目跑一帧。装配阶段漏文件、vpy 与插件参数对不上、DLL 依赖
  缺失，都会在这里变成一条 FAIL，而不是等到用户点菜单才发现。

默认只跑不需要 GPU 的条目，清单里标了 `gpu: true` 的报 SKIP——CI 的
windows runner 没有显卡，这样它也能跑；本机加 `--gpu` 才真正渲染，GPU 条目
失败即 FAIL。原生滤镜必须走 D3D11 硬件帧，`--gpu` 时先用 ffmpeg 现造一段
h264（lavfi 是软件帧，hwdec 不会生效）。

输出形如：

    [regress] vs-aji  portable_config 里 9 个预设
      PASS  预设 补帧 MVTools_快速        (vs/MEMC_MVT_LQ.vpy)
      FAIL  预设 补帧 Dlss 2-6x           FrameGen: Function does not take ...
      SKIP  预设 补帧 XeSS-FG 2×          需要 GPU（加 --gpu 真跑）

任何一条 FAIL 都以 BuildError 结束（退出码 1）。
"""

from __future__ import annotations

import shutil
from pathlib import Path

from . import common, config as config_mod

SOURCE = "av://lavfi:testsrc=duration=1:size=320x240:rate=10"
NO_BYTECODE = {"PYTHONDONTWRITEBYTECODE": "1"}

# 这些行出现就说明滤镜链没建起来（与 smoke 同一套判定，另加 VS 侧的具体症状）：
# mpv 在 vf 初始化失败时只打 "could not init VS" 再 "Disabling filter"，
# 参数不匹配的异常文本来自 VapourSynth 的 python 层。
FATAL = (
    "could not init VS",
    "Disabling filter",
    "Failed to load script",
    "Can not load",
    "Cannot load",
    "Script evaluation failed",
    "does not take argument",
    "failed to load",
    "error 126",
)
NON_FATAL = (
    "Could not open/initialize audio device",
    "Error parsing option",
)
PASS_MARK = "VO: [null]"


def _vf_arg(preset: dict) -> str:
    """把一个预设变成 `--vf=` 的值。

    - 面板预设：MIX_AJI.vpy + user-data；panel_set 的 "stages u" 在这里写成
      `stages=u`（菜单那条命令走 IPC，这里直接给 user-data，等价且不依赖脚本）。
    - 普通预设：一条 vapoursynth 链，多条 vpys 就是"插帧 → 超分 → 时序"。
    - 统一前置 format=nv12：aji 只收 4:2:0（lavfi testsrc 是 rgb24），
      对其它链它是无操作。
    """
    vpys = preset.get("vpys") or [preset["vpy"]]
    if preset.get("panel_set"):
        pairs = []
        for kv in preset["panel_set"]:
            key, _, value = kv.partition(" ")
            pairs.append(f"{key}={value}" if value else key)
        return (f'format=nv12,vapoursynth="~~/{vpys[0]}"'
                f':user-data="{";".join(pairs)}"')
    chain = [f'vapoursynth="~~/{p}"' for p in vpys]
    return "format=nv12," + ",".join(chain)


def _native_arg(entry: dict) -> str:
    """原生滤镜条目的 vf 规格：与 config.py 生成的命令同一份参数。"""
    params = [f"{key}={value}" for key, value in (entry.get("params") or {}).items()]
    return ":".join([entry["vf"], *params])


def _fatal_line(text: str) -> str | None:
    """找到第一条致命行；异常文本通常在下一行，一并带上。"""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if any(skip in line for skip in NON_FATAL):
            continue
        if any(word in line for word in FATAL):
            detail = [line.strip()]
            for follow in lines[index + 1:index + 8]:
                text = follow.strip()
                if "Error" in text or "exception" in text:
                    detail.append(text)
                    break
            return " / ".join(detail)
    return None


def _run_case(stage: Path, vf: str, source: str, frames: int,
              timeout: int) -> tuple[bool, str]:
    """起一次 mpv，返回 (是否通过, 说明)。"""
    cmd = [
        stage / "mpv.exe",
        "--idle=no", "--keep-open=no",
        "--vo=null", "--ao=null",
        f"--frames={frames}",
        f"--vf={vf}",
        source,
    ]
    proc = common.run(cmd, cwd=stage, timeout=timeout, env=NO_BYTECODE)
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    bad = _fatal_line(text)
    if bad:
        return False, bad
    if proc.returncode != 0:
        tail = [ln for ln in text.splitlines() if ln.strip()][-1:] or ["(无输出)"]
        return False, f"mpv 退出码 {proc.returncode}: {tail[0].strip()}"
    if PASS_MARK not in text:
        return False, "没有输出帧（日志里没有 VO: [null]）"
    return True, ""


def _make_clip(work: Path) -> Path | None:
    """造一段 h264 供原生滤镜走 d3d11va；没有 ffmpeg 就返回 None。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    clip = work / "regress-src.mp4"
    if clip.exists():
        return clip
    work.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg, "-y", "-loglevel", "error",
           "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
           "-t", "1", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
           clip]
    proc = common.run(cmd, timeout=120)
    if proc.returncode != 0 or not clip.exists():
        common.log("ffmpeg 造片源失败，原生滤镜一并跳过")
        return None
    return clip


def _stage_for(pack: str, version: str) -> Path | None:
    """找一个档位包的 stage：优先最新一次装配留下的目录。"""
    if pack == config_mod.DEFAULT_PACK:
        cand = common.STAGE_ROOT / common.package_basename(version)
        return cand if cand.exists() else None
    hits = sorted(common.STAGE_ROOT.glob(f"*-{pack}"),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    return hits[0] if hits else None


def regress(stage: Path, pack: str, gpu: bool, only: list[str],
            frames: int = 2, timeout: int = 600) -> None:
    """一个 stage + 一个档位包：跑完启用的预设与原生滤镜。"""
    stage = stage.resolve()
    if not (stage / "mpv.exe").exists():
        common.fail(f"stage 里没有 mpv.exe: {stage}")
    pc = config_mod.effective_config(stage, pack)

    presets = [p for p in pc["presets"] if p["id"] in pc["enable"]]
    natives = list(pc["native_entries"])
    if only:
        want = set(only)
        presets = [p for p in presets if p["id"] in want]
        natives = [e for e in natives if e["id"] in want]
        if not presets and not natives:
            common.fail(f"--only 没有匹配的条目: {', '.join(sorted(want))}")

    common.log(f"[regress] {pack}: {stage.name}")
    common.log(f"[regress] {len(presets)} 个预设、{len(natives)} 个原生滤镜")

    failures: list[str] = []
    skipped: list[str] = []

    for preset in presets:
        name = preset["label"]
        pid = preset["id"]
        if preset.get("gpu") and not gpu:
            skipped.append(name)
            print(f"  SKIP  {name}  需要 GPU（加 --gpu 真跑）", flush=True)
            continue
        ok, detail = _run_case(stage, _vf_arg(preset), SOURCE, frames, timeout)
        if ok:
            print(f"  PASS  {name}  ({preset['vpys'][0]})", flush=True)
        else:
            failures.append(f"{name} ({pid}): {detail}")
            print(f"  FAIL  {name}  {detail}", flush=True)

    if natives:
        clip = _make_clip(common.ROOT / ".work")
        if clip is None:
            skipped.extend(f"原生 {e['label']}" for e in natives)
        else:
            for entry in natives:
                name = f"原生 {entry['label']}"
                if entry.get("gpu") and not gpu:
                    skipped.append(name)
                    print(f"  SKIP  {name}  需要 GPU（加 --gpu 真跑）", flush=True)
                    continue
                vf = _native_arg(entry)
                ok, detail = _run_case(stage, vf, str(clip), frames, timeout)
                if ok:
                    print(f"  PASS  {name}  ({vf})", flush=True)
                else:
                    failures.append(f"{name} ({entry['id']}): {detail}")
                    print(f"  FAIL  {name}  {detail}", flush=True)

    if skipped:
        common.log(f"[regress] 跳过 {len(skipped)} 项（未加 --gpu 或缺少 ffmpeg）")
    if failures:
        common.fail("回归测试失败:\n  " + "\n  ".join(failures))
    common.log(f"[regress] {pack} 通过")


def run(packs: list[str], stage: Path | None, version: str, gpu: bool,
        only: list[str], frames: int, timeout: int) -> int:
    """入口：把 --pack / --stage 展开成若干 (stage, pack) 再逐个跑。"""
    if stage is not None:
        stage = stage.resolve()
        # 从目录名反推包名（默认档没有后缀）
        name = stage.name
        pack = name.rsplit("-windows-x64-", 1)[1] if "-windows-x64-" in name \
            else config_mod.DEFAULT_PACK
        regress(stage, pack, gpu, only, frames, timeout)
        return 0

    names = packs or [p for p in common.pack_names() if _stage_for(p, version)]
    if not names:
        common.fail("dist/stage 下找不到任何档位包的 stage，先用 build pack 构建")
    for name in names:
        target = _stage_for(name, version)
        if target is None:
            common.fail(f"dist/stage 下没有 {name} 的 stage，先构建该档位包")
        regress(target, name, gpu, only, frames, timeout)
    return 0
