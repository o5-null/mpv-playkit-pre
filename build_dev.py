#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地测试构建（build dev）：用工作区里的最新代码装配档位包，直接覆盖本机测试播放器。

和 ``python -m build all`` 的区别只有「代码从哪来」，外加「本地源码强制重编」：

  * 普通组件（python / vapoursynth / 插件 wheel ...）照 lock 下载，走缓存；
  * **K7sfunc 与邻近仓库**直接读磁盘工作区，不为未提交的改去 commit + push + 改 lock；
  * **mpv** 每次都从 mpv-src 重编（``build-mpv.sh`` 里 meson --reconfigure + ninja
    增量），不再看版本串是否变化——同一份 dirty 状态下反复改源码也要重编；
  * **插件 DLL**（vs-fg 的四个引擎、vsaji）每次先就地重编，再覆盖包里的上游版本。

产物布局::

    <工作区根>\\dev\\mpv\\            装配结果直接镜像到这里（默认，跑里面的 mpv.exe）
    mpv-playkit\\.work\\dev-stage\\   装配暂存目录；镜像完即删，--keep-stage 才留
    mpv-playkit\\dev\\<包名>.zip     完整包（每个档位一个，--no-archive 不压）
    mpv-playkit\\dev\\<包名>.dev.json 本次构建摘要

用法::

    build_dev.py [档位包...] [--no-archive] [--no-mpv] [--no-local-dlls]
                 [--local ID[,ID]|all|none] [--player DIR] [--no-player]

``--local`` 决定哪些组件走工作区源码（默认 k7sfunc）：``all`` = 清单里所有
git-tree / walk 组件，``none`` = 全部走 lock。不给档位包 = manifests/packs 下全部。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from build import common, fetch, pack as pack_mod, package, verify  # noqa: E402

# 归档 / 摘要落在仓库内的 dev\；装配暂存放在 .work\（gitignore），镜像完就删
DEV_DIR = common.DEV_DIR
DEV_STAGE_ROOT = common.WORK_DIR / "dev-stage"

# 本机测试播放器：根仓库下的 dev\mpv，每次构建按 stage 内容整体覆盖
DEFAULT_PLAYER_DIR = common.ROOT.parent / "dev" / "mpv"

# 正式清单里这些组件在 dev 构建中改读工作区（其余组件仍走 lock）
ALWAYS_LOCAL = ("k7sfunc",)

# k7sfunc 的工作区不在本仓库里：它是根下相邻的 k7sfunc 仓库（清单里的 source 也写这份）。
# 用户要求「本地最新代码」时，这个仓库的未提交改动也必须进包。
K7SFUNC_SRC = common.ROOT.parent / "k7sfunc"

# 本地编译的 mpv 放这里；打包链用 PLAYKIT_MPV_ARCHIVE 指向它
MPV_LOCAL_ZIP = common.DIST_DIR / "mpv-x86_64-playkit-local.zip"

# mpv-src 的构建目录与产物
MPV_SRC = common.ROOT.parent / "mpv-src"
MPV_BUILD = MPV_SRC / "build-msys"

# 本地插件源码（dev 每次从这两处重编 DLL）。vs-fg 曾经叫 vs-dlssg，54c4357 改名后
# 目录已搬走；这里留旧路径会让重编被静默跳过、包里混进旧 DLL。
VS_FG_SRC = common.ROOT.parent / "vs-fg"
VSAJI_SRC = common.ROOT.parent / "vsaji"

# vs-fg\src\build.bat 一次编七个 DLL，包里只用这四个
FRAMEGEN_DLLS = ("vdlssg.dll", "vxessfg.dll", "vvfg.dll", "vfsr4.dll")


# ---------------------------------------------------------------- mpv 强制重编


def find_msys() -> Path | None:
    """本地编译 mpv 需要的 MSYS2 根目录。"""
    env = os.environ.get("PLAYKIT_MSYS")
    for cand in ([Path(env)] if env else []) + [Path(r"C:\msys64"),
                                               Path(r"C:\software\msys64")]:
        if (cand / "usr" / "bin" / "bash.exe").is_file():
            return cand
    return None


def _msys_path(path: Path) -> str:
    """Windows 绝对路径 -> MSYS2 认的 /c/... 形式。"""
    text = str(path).replace("\\", "/")
    if len(text) > 1 and text[1] == ":":
        text = f"/{text[0].lower()}{text[2:]}"
    return text


def _bash_command(script: str) -> list[str] | None:
    """用 MSYS2 bash 在根目录跑一段脚本。

    Windows 上 shell=True 拿到的是 cmd；这里统一走 bash，路径也换成
    MSYS 风格，否则 ``cd E:\\code`` 在 bash 里会丢反斜杠。
    """
    msys = find_msys()
    if msys is None:
        return None
    return [str(msys / "usr" / "bin" / "bash.exe"), "-lc",
            f"cd {_msys_path(common.ROOT.parent)} && {script}"]


def mpv_src_revision() -> str:
    """mpv 源码树能产出的版本串（与本地编译的 mpv.exe 同形）。

    与 lock 里的 mpv 版本标签同格式 ``<日期>-g<短哈希>``；mpv 0.40 起不再维护
    VERSION 文件，版本由构建时的 git describe 生成，所以这里也走 describe，
    编出来的 mpv.exe --version 才能和它逐字对上。
    """

    git = shutil.which("git")
    if git is None:
        return "unknown"
    proc = subprocess.run([git, "-C", str(MPV_SRC), "describe", "--always", "--dirty"],
                          capture_output=True, text=True, errors="replace")
    if proc.returncode != 0:
        return "unknown"
    # 形如 "v0.42.0-dev-123-g4170d4c28"，也可能只是 "4170d4c"（无 tag 时）
    describe = proc.stdout.strip()
    dirty = "+dirty" if describe.endswith("-dirty") else ""
    match = re.search(r"(?:^|-)g([0-9a-f]{7,})", describe)
    if match:
        short = match.group(1)[:7]
    else:
        # git describe --always 输出 "4170d4c" 或 "4170d4c-dirty"
        short = re.sub(r"[^0-9a-f]", "", describe)[:7]

    date = subprocess.run([git, "-C", str(MPV_SRC), "log", "-1", "--format=%ad",
                           "--date=format:%Y.%m.%d"],
                          capture_output=True, text=True, errors="replace")
    stamp = date.stdout.strip() if date.returncode == 0 else ""
    return f"{stamp}-g{short}{dirty}" if stamp else f"g{short}{dirty}"


def locked_mpv_version() -> str:
    """lock 里 / 缓存里那份 mpv 的版本标签。"""
    for comp in common.components():
        if comp["id"] == "mpv":
            return comp.get("version") or ""
    return ""


def rebuild_mpv() -> Path | None:
    """ninja 增量编译 mpv，再打成 zip。返回 zip 路径，失败返回 None。"""
    msys = find_msys()
    if msys is None:
        common.log("[dev] 找不到 MSYS2，无法本地重编 mpv")
        return None
    if not (MPV_BUILD / "build.ninja").is_file():
        common.log(f"[dev] {MPV_BUILD} 还没 meson setup 过，改走 build-mpv.sh 首次配置")

    revision = mpv_src_revision()
    common.log(f"[dev] mpv 源码: {revision}")

    # build-mpv.sh 是 MSYS2 bash 脚本：必须用 bash 跑。脚本里自己再 cd 一次，
    # 所以这里只把它挪到 <msys> 目录下执行，不拼 Windows 风格路径。
    common.log("[dev] ninja 编译 mpv（多线程，输出直通）...")
    script = (common.ROOT.parent / "build-mpv.sh").resolve()
    bash_script = str(script).replace("\\", "/")
    if len(bash_script) > 1 and bash_script[1] == ":":
        bash_script = f"/{bash_script[0].lower()}{bash_script[2:]}"
    rc = subprocess.call([str(msys / "usr" / "bin" / "bash.exe"), "-lc",
                          f"cd {_msys_path(msys)} && bash '{bash_script}'"],
                         cwd=str(common.ROOT.parent), env=os.environ.copy())
    if rc != 0:
        common.log("[dev] mpv 编译失败")
        return None

    MPV_LOCAL_ZIP.parent.mkdir(parents=True, exist_ok=True)
    common.log(f"[dev] 打包 mpv -> {MPV_LOCAL_ZIP}")
    rc = subprocess.call(
        [sys.executable, str(MPV_SRC / "scripts" / "package_windows.py"),
         "--out", str(MPV_LOCAL_ZIP), "--version", revision,
         "--msys-bin", str(msys / "clang64" / "bin")],
        cwd=str(MPV_SRC), env=os.environ.copy())
    if rc != 0:
        common.log("[dev] mpv 打包失败")
        return None

    (common.DIST_DIR / ".mpv-local-revision").write_text(revision + "\n", encoding="utf-8")
    return MPV_LOCAL_ZIP


def ensure_mpv(no_mpv: bool, source: str = "official") -> None:
    """决定本次 dev 用哪份 mpv，并把 zip/7z 交给打包链。

    source 取值（--mpv-source / PLAYKIT_MPV_SOURCE，默认 official）：
      * ``official``：用 shinchiro 官方构建（components.yml 里 kind=mpv-7z 的那份，
        lock 里 track 的 7z）。**不重编**，交给 fetch 正常下载/缓存——官方构建是静态的，
        自带 vf vapoursynth，但没有 playkit 原生滤镜。
      * ``fork``：从本地 mpv-src（o5-null/mpv fork）ninja 增量重编再打包 zip，
        通过 PLAYKIT_MPV_ARCHIVE 覆盖。以后要切回自维护构建时用它。
      * ``cache``：不下载也不重编，直接用缓存/lock 里已有的那份（等同旧 --no-mpv）。

    ``--no-mpv`` 保留为兼容旧脚本的写法，等价于 ``--mpv-source cache``。
    """
    if no_mpv:
        source = "cache"
    if source == "cache":
        common.log("[dev] mpv 用缓存/ lock 里那份（不重编、不下载新资产）")
        return
    if source == "fork":
        want = mpv_src_revision()
        common.log(f"[dev] 强制从 mpv-src 重编 mpv（fork: {want}）")
        if rebuild_mpv() is None:
            common.fail("[dev] mpv 重编失败；修好 MSYS2 / 工具链，或用 --mpv-source official")
        common.log(f"[dev] mpv 已重编（{want}）")
        os.environ["PLAYKIT_MPV_ARCHIVE"] = str(MPV_LOCAL_ZIP)
        return
    if source != "official":
        common.fail(f"[dev] 未知 mpv 来源: {source}（official | fork | cache）")
    # official：不重编，fetch 会按 lock 里 track 的 shinchiro 7z 下载/缓存。
    # 本地调试想强行指定某份时仍可用 PLAYKIT_MPV_ARCHIVE（fetch 认它为 mpv 覆盖）。
    override = os.environ.get("PLAYKIT_MPV_ARCHIVE")
    if override:
        common.log(f"[dev] mpv 官方构建：沿用 PLAYKIT_MPV_ARCHIVE 覆盖 {override}")
    else:
        common.log(f"[dev] mpv 官方构建（shinchiro，lock {locked_mpv_version()}，不重编）")


# ---------------------------------------------------------------- 本地插件 DLL


def _run_build(cmd: list[str], cwd: Path, what: str) -> bool:
    """跑一段构建脚本，输出直通；失败只记日志，由调用方决定是否中止。"""
    common.log(f"[dev] {what}（输出直通）...")
    rc = subprocess.call(cmd, cwd=str(cwd), env=os.environ.copy())
    if rc != 0:
        common.log(f"[dev] {what}失败（退出码 {rc}）")
        return False
    return True


def compile_local_plugins() -> bool:
    """强制重编本地插件 DLL：vs-fg 的四个引擎 DLL 与 vsaji.dll。

    仓库不存在就跳过（CI 或别的机器上没有这些源码）；仓库存在但编不过返回
    False，由调用方中止——dev 带着旧 DLL 往下走正是要避免的事。
    """
    ok = True
    bat = VS_FG_SRC / "src" / "build.bat"
    if bat.is_file():
        ok = _run_build(["cmd", "/c", str(bat)], bat.parent,
                        "重编 vs-fg 插件 DLL") and ok
    else:
        common.log(f"[dev] 跳过 vs-fg：{bat} 不存在")

    ps1 = VSAJI_SRC / "scripts" / "build-plugin.ps1"
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if ps1.is_file() and shell:
        ok = _run_build([shell, "-NoProfile", "-ExecutionPolicy", "Bypass",
                         "-File", str(ps1)], VSAJI_SRC,
                        "重编 vsaji.dll") and ok
    elif ps1.is_file():
        common.log("[dev] 找不到 pwsh / powershell，无法重编 vsaji.dll")
        ok = False
    else:
        common.log(f"[dev] 跳过 vsaji：{ps1} 不存在")
    return ok


def overlay_local_plugins(stage: Path) -> int:
    """把本地重编的 DLL 覆盖到装配结果上；包里没有的条目跳过。

    基础包只放四个帧生成 DLL（vs-plugins/），vsaji 只在完整档里出现
    （vs-plugins/aji/ 与 vapoursynth/plugins/ 各一份），所以逐个探测目标再写。
    返回覆盖的文件数（0 = 包里没有本地构建的对应项）。
    """
    count = 0
    for name in FRAMEGEN_DLLS:
        target = stage / "vs-plugins" / name
        src = VS_FG_SRC / "bin" / name
        if target.is_file() and src.is_file():
            common.copy_file(src, target)
            count += 1
    aji = VSAJI_SRC / "out" / "vsaji.dll"
    if aji.is_file():
        for target in (stage / "vs-plugins" / "aji" / "vsaji.dll",
                       stage / "Lib" / "site-packages" / "vapoursynth"
                       / "plugins" / "vsaji.dll"):
            if target.is_file():
                common.copy_file(aji, target)
                count += 1
    common.log(f"[dev] 本地重编 DLL 覆盖 {count} 个文件")
    return count


# ---------------------------------------------------------------- 本机播放器镜像


def player_locked(dest: Path) -> Path | None:
    """dev\\mpv 里有正在运行的 mpv/python 时返回被占用的文件。

    Windows 上正在运行的 exe / 已加载的 dll 不允许写，robocopy 会直接报错；
    提前探测能给出「先把 mpv 关掉」这种明确提示，而不是一串 0x5。
    """
    for name in ("mpv.exe", "mpv.com", "python.exe"):
        path = dest / name
        if not path.is_file():
            continue
        try:
            with open(path, "r+b"):
                pass
        except OSError:
            return path
    return None


def _mirror_pure(src: Path, dest: Path) -> None:
    """robocopy 缺席时的纯 Python 镜像：复制全部文件，再删掉目标里多出来的。"""
    wanted: set[str] = set()
    for root, _dirs, files in os.walk(src):
        rel_dir = Path(root).relative_to(src)
        (dest / rel_dir).mkdir(parents=True, exist_ok=True)
        for name in files:
            rel = rel_dir / name
            wanted.add(rel.as_posix())
            shutil.copy2(Path(root) / name, dest / rel)
    # 旧构建留下的多余文件/目录：自底向上清掉
    for existing in sorted(dest.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        rel = existing.relative_to(dest).as_posix()
        if existing.is_file():
            if rel not in wanted:
                existing.unlink(missing_ok=True)
        elif existing.is_dir() and not any(existing.iterdir()):
            existing.rmdir()


def mirror_to_player(stage: Path, dest: Path) -> None:
    """用 stage 的内容整体覆盖本机测试播放器（多出来的旧文件一并删掉）。

    只在「构建产物」这一侧做覆盖：dev\\mpv 是随时可重建的测试目录，
    镜像语义保证不会残留上一版的 dll/脚本，避免版本错配的假 bug。
    """
    dest.mkdir(parents=True, exist_ok=True)
    busy = player_locked(dest)
    if busy is not None:
        common.fail(f"dev\\mpv 正在被使用（{busy}），先关掉里面的 mpv / python 再构建")
    robocopy = shutil.which("robocopy")
    if robocopy:
        cmd = [robocopy, str(stage), str(dest), "/MIR", "/COPY:DAT", "/DCOPY:T",
               "/R:1", "/W:1", "/NJH", "/NJS", "/NP", "/NFL", "/NDL",
               "/XD", "__pycache__"]
        rc = subprocess.call(cmd, env=os.environ.copy())
        # robocopy：0-7 都算成功（1=有文件被复制），>=8 才是失败
        if rc >= 8:
            common.fail(f"镜像到 {dest} 失败（robocopy 退出码 {rc}），"
                        "确认 mpv 已关闭、目录没有被占用")
    else:
        _mirror_pure(stage, dest)
    common.log(f"[dev] 播放器已覆盖: {dest}")


# ---------------------------------------------------------------- 清单


def dev_version(explicit: str | None) -> str:
    if explicit:
        return explicit
    from datetime import datetime
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = (common.ROOT / "VERSION").read_text(encoding="utf-8").strip()
    return f"{base}-dev-{stamp}"


# ---------------------------------------------------------------- 主流程


def local_component_ids(requested: list[str] | None) -> list[str]:
    """解析 --local：默认 k7sfunc；all = 清单里所有能装本地工作区的组件。

    只有 git-tree / walk 两种 kind 能读工作区（其余是下载来的归档，没有源码树）。
    """
    source_kinds = {"git-tree", "walk"}
    candidates = [c["id"] for c in common.components() if c["kind"] in source_kinds]
    tokens: list[str] = []
    for raw in requested or ():
        tokens.extend(t.strip() for t in re.split(r"[,;]", raw) if t.strip())
    if not tokens:
        tokens = list(ALWAYS_LOCAL)
    if any(t.lower() == "all" for t in tokens):
        return candidates
    # none 只清掉默认项：`--local none,k7sfunc` 仍按显式列出的来
    tokens = [t for t in tokens if t.lower() != "none"]
    if not tokens:
        return []
    unknown = [t for t in tokens if t not in candidates]
    if unknown:
        common.fail("不能从工作区构建的组件: " + ", ".join(unknown)
                    + "（可选: " + ", ".join(candidates) + "）")
    return tokens


def build_one(name: str, version: str, archive: bool,
              local_ids: list[str], player: Path | None = None,
              cleanup_stage: bool = True) -> int:
    """装配一个档位包：覆盖播放器目录、按需打 zip、写摘要。

    cleanup_stage=False（多档位构建的中间轮次）时保留装配目录，交给最后一轮统一删。
    """
    full = pack_mod.is_full(name)
    # 注意：select_pack_components 返回的是「本档位包自己的组件」，
    # 全量包的基础组件（含 k7sfunc）不在这份表里，所以不能拿它过滤 local_ids。
    # 这里只丢掉清单里根本不存在的名字（比如拼错），改为对照全局组件表。
    if full:
        component_ids = {c["id"] for c in common.components()}
        local_ids = [cid for cid in local_ids if cid in component_ids]
    for cid in local_ids:
        common.log(f"[dev] 从工作区取 {cid}")
    # 先记下来：assemble_pack 的返回值会把 selected 换成档位包自己的组件表
    base_local_ids = list(local_ids)

    stage, selected = pack_mod.assemble_pack(
        name, version, stage_root=DEV_STAGE_ROOT, local_ids=base_local_ids)

    # 上游发行包里的插件 DLL 是旧的/VS-only 的；本地重编的覆盖掉再校验
    local_dlls = overlay_local_plugins(stage)

    common.log(f"[dev] 校验本地 stage: {stage}")
    verify.check_stage(stage, name if full else None)
    if full:
        pack_mod.verify_pack_stage(stage, selected, full=True, pack=name)

    # 先铺到播放器目录（想立刻跑 mpv 的不用等压缩），再打可分发 zip
    if player is not None:
        mirror_to_player(stage, player)

    target = None
    if archive:
        target = package.package_stage(stage, out_dir=DEV_DIR, version=version,
                                       flat=not full, fmt="zip")
        if full:
            verify.check_full_pack_archive(target)
        common.log(f"[dev] 本地包就绪: {target}")

    if cleanup_stage:
        # 装配目录只是中间产物，镜像完就删；要排错时用 --keep-stage 留着
        common.remove_tree(stage)

    from datetime import datetime
    summary = {
        "package": name,
        "version": version,
        "full": full,
        "stage": str(stage) if stage.is_dir() else None,
        "player": str(player) if player else None,
        "archive": str(target) if target else None,
        "local_workspace": base_local_ids,
        "mpv": os.environ.get("PLAYKIT_MPV_ARCHIVE") or f"lock {locked_mpv_version()}",
        "local_dlls": local_dlls,
        "built_at": datetime.now().replace(microsecond=0).isoformat(),
    }
    (DEV_DIR / f"{name}.dev.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="build_dev.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("packs", nargs="*", help="档位包名（默认全部）")
    parser.add_argument("--version", help="包版本（默认 <VERSION>-dev-<时间戳>）")
    parser.add_argument("--no-archive", action="store_true", help="不出 zip（播放器照样覆盖）")
    parser.add_argument("--no-mpv", action="store_true",
                        help="不重编也不下载新 mpv，直接用缓存（等价 --mpv-source cache）")
    parser.add_argument("--mpv-source", choices=("official", "fork", "cache"),
                        default=os.environ.get("PLAYKIT_MPV_SOURCE", "official"),
                        help="mpv 来源：official=shinchiro 官方构建（默认，含 vf vapoursynth，"
                             "无 playkit 原生滤镜）；fork=本地 mpv-src 重编（含原生滤镜）；"
                             "cache=用缓存那份")
    parser.add_argument("--no-local-dlls", action="store_true",
                        help="不重编 vs-fg / vsaji 的本地 DLL（默认每次都编）")
    parser.add_argument("--keep-stage", action="store_true",
                        help="保留装配暂存目录（默认镜像到播放器后删除）")
    parser.add_argument("--player", metavar="DIR", default=str(DEFAULT_PLAYER_DIR),
                        help=f"直接覆盖的播放器目录（默认 {DEFAULT_PLAYER_DIR}）")
    parser.add_argument("--no-player", action="store_true",
                        help="不覆盖本机播放器，只装配/打包")
    parser.add_argument("--local", action="append", default=[], metavar="ID",
                        help="改从本地工作区取源码的组件（可重复或逗号分隔）；"
                             "默认 k7sfunc；给 all = 所有能读工作区的组件；"
                             "给 none = 全部走 lock")
    parser.add_argument("--local-dlls-only", action="store_true",
                        help="只重编本地插件 DLL（vs-fg + vsaji）就退出，不装配/不打包")
    args = parser.parse_args(argv)

    if args.local_dlls_only:
        # 只做 cl 重编：编完即退，不碰 mpv/装配/播放器
        common.log("[dev] --local-dlls-only：只重编 vs-fg / vsaji 的本地 DLL")
        if not compile_local_plugins():
            common.fail("[dev] 本地插件 DLL 重编失败；修好工具链再重试")
        common.log("[dev] 本地插件 DLL 重编完成")
        return 0

    known = common.pack_names()
    names = args.packs or known
    if not names:
        common.fail("manifests/packs/ 下没有档位包清单")
    unknown = [n for n in names if n not in known]
    if unknown:
        common.fail("未知档位包: " + ", ".join(unknown))

    version = dev_version(args.version)
    DEV_DIR.mkdir(parents=True, exist_ok=True)
    DEV_STAGE_ROOT.mkdir(parents=True, exist_ok=True)

    player = None if args.no_player else Path(args.player).expanduser().resolve()
    local_ids = local_component_ids(args.local)
    common.log(f"[dev] 本地测试构建 {version}")
    if player is not None:
        common.log(f"[dev] 播放器目录: {player}（按本次产物整体覆盖）")
    if local_ids:
        common.log("[dev] 工作区组件: " + ", ".join(local_ids) + "（改完源码不用 commit/push）")
        if "k7sfunc" in local_ids and not (K7SFUNC_SRC / "src" / "k7sfunc").is_dir():
            common.log(f"[dev] 警告：找不到 {K7SFUNC_SRC / 'src' / 'k7sfunc'}，"
                       "k7sfunc 会退回下载 lock 里的 tarball")
    else:
        common.log("[dev] 全部组件走 lock（--local none）")

    # mpv 先跟上来源，再装配（所有档位共用同一份 mpv）
    ensure_mpv(args.no_mpv, args.mpv_source)

    # 插件 DLL 也先重编：编不过就中止，绝不让旧 DLL 混进 dev 包
    if args.no_local_dlls:
        common.log("[dev] --no-local-dlls：跳过 vs-fg / vsaji 的重编")
    elif not compile_local_plugins():
        common.fail("[dev] 本地插件 DLL 重编失败；修好工具链，或加 --no-local-dlls "
                    "改用包里自带的上游版本")

    if player is not None and len(names) > 1:
        common.log("[dev] 指定了多个档位包：播放器目录只容纳一份，最后覆盖的是 "
                   f"{names[-1]}；其余档位只出 zip")

    for name in names:
        # 播放器目录只有一个，多档位时只镜像最后一个（前面的只出归档）
        code = build_one(name, version, archive=not args.no_archive,
                         local_ids=local_ids,
                         player=player if name == names[-1] else None,
                         cleanup_stage=player is not None and not args.keep_stage)
        if code:
            return code
    if player is not None:
        common.log(f"[dev] 全部完成。播放器: {player}")
    else:
        common.log(f"[dev] 全部完成。stage: {DEV_STAGE_ROOT}\\<包名>")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except common.BuildError as exc:
        print(f"[build] 失败: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
