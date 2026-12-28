#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地测试构建（build dev）：用工作区里的最新代码装配档位包，直接覆盖本机测试播放器。

和 ``python -m build all`` 的区别只有「代码从哪来」，外加「本地源码强制重编」：

  * 普通组件（python / vapoursynth / 插件 wheel ...）照 lock 下载，走缓存；
  * **K7sfunc 与邻近仓库**直接读磁盘工作区，不为未提交的改去 commit + push + 改 lock；
  * **mpv** 来源可选：``--mpv-source official`` 用 shinchiro 官方构建（默认，
    不重编，无 playkit 原生滤镜）；``fork`` 从本地 mpv-src 重编（含原生滤镜）；
    ``cache`` 用缓存；
  * **vs-fg** 来源可选：``--vsfg-source local`` 从 vs-fg/src 重编引擎 DLL，
    并用 vs-fg/bin 的引擎运行时目录与 DLL 覆盖（引擎清单由 src/common/profiles.h
    自动发现，加新引擎无需改 build_dev.py）（默认）；``official`` 用 lock 里的 vs-framegen 正式版（不重编，运行时不留）；
    ``cache`` 全走 lock（等同旧 ``--no-local-dlls``，vsaji 也不重编）。
  * **``--interop`` 本地互操作整套**：d 动作使用。mpv / FFmpeg / VapourSynth R82 /
    vsxexport / vs-fg 引擎 / 互操作配置（portable_config，VS 预设带 gpu-in）全部
    从 ``..\\vk-interop`` 用 ninja 并行重编并覆盖进包，不下载 lock 的正式版。

产物布局::

    <工作区根>\\dev\\mpv\\            装配结果直接镜像到这里（默认，跑里面的 mpv.exe）
    mpv-playkit\\.work\\dev-stage\\   装配暂存目录；镜像完即删，--keep-stage 才留
    mpv-playkit\\dev\\<包名>.dev.json 本次构建摘要（不再生成 zip/7z 归档）

用法::

    build_dev.py [档位包...] [--no-mpv] [--no-local-dlls]
                 [--mpv-source official|fork|cache]
                 [--vsfg-source local|official|cache]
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
import hashlib
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from build import common, config as config_mod, fetch, pack as pack_mod, verify  # noqa: E402

# 构建摘要（.dev.json）落在仓库内的 dev\；装配暂存在 .work\（gitignore），镜像完就删
DEV_DIR = common.DEV_DIR
DEV_STAGE_ROOT = common.WORK_DIR / "dev-stage"

# 本机测试播放器：根仓库下的 dev\mpv，每次构建按 stage 内容整体覆盖
DEFAULT_PLAYER_DIR = common.ROOT.parent / "dev" / "mpv"

# 正式清单里这些组件在 dev 构建中改读工作区（其余组件仍走 lock）
ALWAYS_LOCAL = ("k7sfunc",)

# k7sfunc 的工作区不在本仓库里：它是根下相邻的 k7sfunc 仓库（清单里的 source 也写这份）。
# 用户要求「本地最新代码」时，这个仓库的未提交改动也必须进包。
K7SFUNC_SRC = common.ROOT.parent / "k7sfunc"

# 本地互操作整套（vk-interop）：自己的 mpv / FFmpeg / VapourSynth R82 + GPU 驻留补丁 /
# vsxexport / vs-fg 引擎。`d` 动作选「本地互操作」时全部从这里构建与取件，不碰 lock。
VK_INTEROP = common.ROOT.parent / "vk-interop"
VK_RESIDENT = VK_INTEROP / "dev" / "mpv-playkit-resident"
VK_SRC = VK_INTEROP / "mpv-src"
VK_BUILD = VK_SRC / "build-interop"
VK_VS_BUILD = VK_INTEROP / "vs-build82"
VK_PREFIX = VK_INTEROP / "prefix"
VK_PREFIX_VS = VK_INTEROP / "prefix-vs82"

# 互操作 mpv 的构建产物（同步到 dev\mpv 包根）
INTEROP_MPV_FILES = ("mpv.exe", "mpv.com", "libmpv-2.dll")
# 互操作 FFmpeg 的运行时 DLL（vvdec/vvc 等开关会改变集合，这里只同步 prefix\bin 下实际存在的）
INTEROP_FFMPEG_DLLS = ("avcodec-63.dll", "avdevice-63.dll", "avfilter-12.dll",
                       "avformat-63.dll", "avutil-61.dll", "swresample-7.dll",
                       "swscale-10.dll")
# 互操作 VapourSynth R82 的核心 DLL（包根 + Lib\site-packages\vapoursynth 各一份）
INTEROP_VS_DLLS = ("libvapoursynth.dll", "libvapoursynthfilters.dll",
                   "libvapoursynthfilters_avx2.dll", "libvapoursynthfilters_zn4.dll")
# 互操作 vsxexport 的落点（包根 vs-plugins + vapoursynth\plugins 自动加载）
INTEROP_VSXEXPORT = "vsxexport.dll"
# 互操作除引擎插件 DLL 外还要额外带进 vs-plugins 的共享运行时文件
INTEROP_ENGINE_HELPERS = ("dlssg_kernels.cubin", "vsgpu_kernels.cubin", "vsgpucopy.dll")

# 本地编译的 mpv 放这里；打包链用 PLAYKIT_MPV_ARCHIVE 指向它
MPV_LOCAL_ZIP = common.DIST_DIR / "mpv-x86_64-playkit-local.zip"

# mpv-src 的构建目录与产物
MPV_SRC = common.ROOT.parent / "mpv-src"
MPV_BUILD = MPV_SRC / "build-msys"

# 本地插件源码（dev 每次从这两处重编 DLL）。vs-fg 曾经叫 vs-dlssg，54c4357 改名后
# 目录已搬走；这里留旧路径会让重编被静默跳过、包里混进旧 DLL。
VS_FG_SRC = common.ROOT.parent / "vs-fg"
VSAJI_SRC = common.ROOT.parent / "vsaji"

# ---------------------------------------------------------------- 构建时效（源码指纹）
# dev 构建只在「源码有改动 / 产物缺失」时才触发源码编译；源码未变则直接复用。
# 判断依据：产物齐全 + 源码树指纹与上次成功构建一致（.work/build-stamps/<label>.stamp
# 第二行保存指纹）。指纹由每个源码文件的路径 + mtime_ns + 大小做 SHA1 得到，源码集合
# 优先取 git 跟踪 + 未忽略文件（排除 ffmpeg-src 的 config.h 等构建产物），非 git 目录
# 退回目录遍历。不在比较「最新产物 mtime vs 最新源码 mtime」：
# 增量构建只刷新受影响的 DLL（手动 build.bat vdlssg 时更是只有一件），最新产物会比
# 源码新，但其余产物可能是旧的，时间戳比较会被这种部分构建误判为「已最新」。
_SOURCE_SKIP_DIRS = frozenset({
    ".git", ".svn", ".hg", "__pycache__", ".vs", ".idea", "node_modules", ".deps",
    "obj", "bin", "dist", "out", "build", "build-interop", "build-main",
    "build-msys", "vs-build82", "vs-build82-abi3", "prefix", "prefix-vs82",
})
_SOURCE_SKIP_SUFFIXES = frozenset({
    ".obj", ".o", ".a", ".lib", ".dll", ".exe", ".d", ".pdb", ".exp", ".ilk",
    ".log", ".cubin", ".tmp", ".bak", ".pyc", ".res", ".ipdb", ".iobj", ".tlog",
})

# build_is_fresh 判定需要重编时把当时的源码指纹暂存这里，构建成功后 mark_build_done
# 写进 stamp：若构建期间源码又被改动，下次比对的指纹会不一致而再次触发重编。
_PENDING_FINGERPRINTS: dict[str, str] = {}


def _force_rebuild() -> bool:
    """PLAYKIT_FORCE_BUILD=1 时忽略指纹、强制重新编译（逃生阀）。"""
    return os.environ.get("PLAYKIT_FORCE_BUILD", "").strip().lower() in ("1", "true", "yes", "on")


def build_stamp_path(label: str) -> Path:
    return common.WORK_DIR / "build-stamps" / f"{label}.stamp"


def mark_build_done(label: str) -> None:
    """构建成功后写入源码指纹标记（失败时调用方不应调用）。"""
    stamp = build_stamp_path(label)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    fp = _PENDING_FINGERPRINTS.pop(label, "")
    stamp.write_text(f"{label}\n{fp}\n", encoding="utf-8")


def _skip_source_file(p: Path) -> bool:
    if p.suffix.lower() in _SOURCE_SKIP_SUFFIXES:
        return True
    return p.name.lower().endswith(".gen.asm")  # 构建期生成，不参与源码指纹


def _git_toplevel(path: Path) -> Path | None:
    base = path if path.is_dir() else path.parent
    for cand in (base, *base.parents):
        if (cand / ".git").exists():
            return cand
    return None


def _iter_source_files(root: Path) -> list[Path]:
    """返回该源码根下的文件；git 仓库内只取跟踪/未忽略文件，否则遍历目录。"""
    if root.is_file():
        return [] if _skip_source_file(root) else [root]
    repo = _git_toplevel(root) if shutil.which("git") else None
    if repo is not None:
        try:
            rel = root.resolve().relative_to(repo.resolve()).as_posix()
        except ValueError:
            repo = None
        else:
            proc = subprocess.run(
                ["git", "-C", str(repo), "ls-files", "-z", "--cached", "--others",
                 "--exclude-standard", "--", rel],
                capture_output=True, check=False)
            if proc.returncode == 0:
                files = []
                for raw in proc.stdout.split(b"\0"):
                    if not raw:
                        continue
                    p = repo / raw.decode("utf-8", "surrogateescape")
                    if not _skip_source_file(p):
                        files.append(p)
                if files:
                    return files
                # 目录被外层仓库 ignore（如 vk-interop/vs-src 被 vk-interop/.gitignore
                # 排除）时 ls-files 为空，退回目录遍历，别把源码集合算成空集。
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.lower() not in _SOURCE_SKIP_DIRS]
        for name in filenames:
            p = Path(dirpath) / name
            if not _skip_source_file(p):
                files.append(p)
    return files


def _source_snapshot(sources: list[Path]) -> tuple[str, Path | None]:
    """返回（源码树 SHA1 指纹, 最新修改的文件）；跳过构建目录与生成物。"""
    entries: list[tuple[str, int, int]] = []
    newest_ns, newest_p = 0, None
    for root in sources:
        if not root.exists():
            continue
        for p in _iter_source_files(root):
            try:
                st = p.stat()
            except OSError:
                continue
            entries.append((str(p.resolve()), st.st_mtime_ns, st.st_size))
            if st.st_mtime_ns > newest_ns:
                newest_ns, newest_p = st.st_mtime_ns, p
    entries.sort(key=lambda e: e[0])
    h = hashlib.sha1()
    for path, mtime_ns, size in entries:
        h.update(f"{path}|{mtime_ns}|{size}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest(), newest_p


def _read_stamp_fingerprint(label: str) -> str | None:
    stamp = build_stamp_path(label)
    if not stamp.is_file():
        return None
    try:
        lines = stamp.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if len(lines) < 2 or not lines[1].strip():
        return None
    return lines[1].strip()


def build_is_fresh(label: str, products: list[Path], sources: list[Path]) -> bool:
    """产物齐全且源码指纹与上次成功构建一致时可复用（跳过编译）。"""
    fp, newest_p = _source_snapshot(sources)
    _PENDING_FINGERPRINTS[label] = fp
    if _force_rebuild():
        common.log(f"[dev] {label}: PLAYKIT_FORCE_BUILD 已设置，强制重编")
        return False
    missing = [p for p in products if not p.is_file()]
    if missing:
        common.log(f"[dev] {label}: 产物缺失 {missing[0]}，需要构建")
        return False
    recorded = _read_stamp_fingerprint(label)
    if recorded is None:
        # 没有指纹标记的既有产物：无法确认是所有产物都晚于源码（可能只手动编过
        # 一个目标），保守重编一次建立基线；只此一次，之后正常复用。
        common.log(f"[dev] {label}: 缺少源码指纹标记，需要构建一次以建立基线")
        return False
    if recorded == fp:
        common.log(f"[dev] {label}: 源码未改动，复用已有产物（跳过构建）")
        return True
    common.log(f"[dev] {label}: 源码有改动（最新 {newest_p}），需要重编")
    return False


def discover_vsfg_engines() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """从 vs-fg/src/common/profiles.h 自动发现引擎 DLL 与运行时目录。

    每个 FG 插件 profile 都声明一对：
      ``#define FG_NS "vdlssg"``       -> bin/vdlssg.dll（FG_NS 本身已带 v 前缀）
      ``#define FG_PROXY_DIR L"dlss45"`` -> 引擎包目录，也是 bin 下的运行时目录名
    文件中间的 ``#ifdef FG_SR_ONLY`` 段（控制构建 sront 复用 DLSS 配置，重定义 FG_NS）
    不在发现范围内；加新引擎只要在 profiles.h 加 profile，构建覆盖会自动跟上。

    返回 ``(dll_names, dir_names)``，保持 profiles.h 中的声明顺序；profiles.h 不存在时
    返回空元组（非本地 vs-fg 构建不会用到这里的覆盖逻辑）。
    """
    profiles = VS_FG_SRC / "src" / "common" / "profiles.h"
    if not profiles.is_file():
        return (), ()
    text = profiles.read_text(encoding="utf-8", errors="replace")
    # FG_SR_ONLY 从 #ifdef 到 #endif 只重定义 FG_NS 为 sront，不是独立引擎，跳过整段
    head = text.split("#ifdef FG_SR_ONLY", 1)[0]
    dlls: list[str] = []
    dirs: list[str] = []
    ns = ""
    for raw in head.splitlines():
        line = raw.strip()
        m = re.match(r'#\s*define\s+FG_NS\s+"([^"]+)"', line)
        if m:
            ns = m.group(1)
            continue
        m = re.match(r'#\s*define\s+FG_PROXY_DIR\s+L"([^"]+)"', line)
        if m and ns:
            dll = f"{ns}.dll"
            if dll not in dlls:
                dlls.append(dll)
            if m.group(1) not in dirs:
                dirs.append(m.group(1))
            ns = ""
    return tuple(dlls), tuple(dirs)


# 各源码构建目标的产物与源码集合（供 build_is_fresh 判断）
MPV_INTEROP_PRODUCTS = tuple(VK_BUILD / name for name in INTEROP_MPV_FILES)
FFMPEG_INTEROP_PRODUCTS = tuple(VK_PREFIX / "bin" / name for name in INTEROP_FFMPEG_DLLS)
VS_INTEROP_PRODUCTS = tuple(VK_VS_BUILD / name for name in INTEROP_VS_DLLS)
VSX_PRODUCTS = (VK_INTEROP / "vs-plugin" / "vsxexport.dll",)
VSX_SOURCES = (VK_INTEROP / "vs-plugin" / "vsxexport.c",
               VK_INTEROP / "vs-plugin" / "vsx_ring.h")
# vs-fg build.bat（CMake 全量目标）会刷新的产物：引擎 DLL 自动发现 + CMake 额外目标；
# 不含 build_pilot.bat 单独编的 vsgpucopy.dll（改源码不会重编它，算进去会导致每次判定过期）
VSFG_ENGINE_DLLS, VSFG_ENGINE_DIRS = discover_vsfg_engines()
VSFG_BUILD_PRODUCTS = tuple(VS_FG_SRC / "bin" / name for name in (
    *VSFG_ENGINE_DLLS,
    "sront.dll", "dlssg_kernels.cubin", "vsgpu_kernels.cubin",
))
VSFG_BUILD_SOURCES = tuple(p for p in (VS_FG_SRC / "src", VS_FG_SRC / "third_party") if p.is_dir())
VSAJI_PRODUCTS = (VSAJI_SRC / "out" / "vsaji.dll",)
VSAJI_SOURCES = (VSAJI_SRC / "src", VSAJI_SRC / "scripts" / "build-plugin.ps1")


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
    mark_build_done("mpv-fork")
    return MPV_LOCAL_ZIP


def local_mpv_zip_fresh() -> bool:
    """`--mpv-source fork` 的本地 mpv zip 是否可直接复用：revision 一致且源码指纹未变。"""
    # 提前记录构建前指纹：zip 缺失/revision 变化时会在 build_is_fresh 之前返回，
    # 随后 rebuild_mpv 成功时 mark_build_done("mpv-fork") 需要用到它。
    _PENDING_FINGERPRINTS["mpv-fork"] = _source_snapshot([MPV_SRC])[0]
    if not MPV_LOCAL_ZIP.is_file():
        common.log(f"[dev] mpv-fork: 产物缺失 {MPV_LOCAL_ZIP}，需要构建")
        return False
    rev_file = common.DIST_DIR / ".mpv-local-revision"
    if not rev_file.is_file():
        common.log(f"[dev] mpv-fork: 缺少 revision 记录 {rev_file}，需要构建")
        return False
    recorded = rev_file.read_text(encoding="utf-8").strip()
    current = mpv_src_revision()
    if recorded != current:
        common.log(f"[dev] mpv-fork: revision 变化（{recorded} -> {current}），需要构建")
        return False
    return build_is_fresh("mpv-fork", [MPV_LOCAL_ZIP], [MPV_SRC])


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
        if local_mpv_zip_fresh():
            common.log(f"[dev] mpv 本地源码未改动，直接复用 {MPV_LOCAL_ZIP}（{want}）")
        else:
            common.log(f"[dev] 从 mpv-src 重编 mpv（fork: {want}）")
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


def _job_count() -> int:
    """并行编译的 -j 数：PLAYKIT_JOBS 优先，否则 CPU 逻辑核数（至少 4）。"""
    raw = os.environ.get("PLAYKIT_JOBS", "").strip()
    if raw.isdigit() and int(raw) >= 1:
        return int(raw)
    return max(4, os.cpu_count() or 8)


def _run_build(cmd: list[str], cwd: Path, what: str, extra_env: dict[str, str] | None = None) -> bool:
    """跑一段构建脚本，输出直通；失败只记日志，由调用方决定是否中止。"""
    common.log(f"[dev] {what}（输出直通）...")
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    rc = subprocess.call(cmd, cwd=str(cwd), env=env)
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
        if build_is_fresh("vsfg", list(VSFG_BUILD_PRODUCTS), list(VSFG_BUILD_SOURCES)):
            ok = True
        else:
            ok = _run_build(["cmd", "/c", str(bat)], bat.parent,
                            "重编 vs-fg 插件 DLL",
                            {"CMAKE_BUILD_PARALLEL_LEVEL": str(_job_count())}) and ok
            if ok:
                mark_build_done("vsfg")
    else:
        common.log(f"[dev] 跳过 vs-fg：{bat} 不存在")
    return compile_local_vsaji() and ok


def compile_local_vsfg() -> bool:
    """只重编 vs-fg 的引擎 DLL（不动 vsaji）；产物晚于源码时直接复用：--vsfg-source local 用。"""
    if build_is_fresh("vsfg", list(VSFG_BUILD_PRODUCTS), list(VSFG_BUILD_SOURCES)):
        return True
    bat = VS_FG_SRC / "src" / "build.bat"
    if not bat.is_file():
        common.fail(f"[dev] --vsfg-source local 需要 {bat}（vs-fg 仓库），当前不存在；"
                    "改用 --vsfg-source official 或先检出 vs-fg")
    ok = _run_build(["cmd", "/c", str(bat)], bat.parent, "重编 vs-fg 插件 DLL",
                    {"CMAKE_BUILD_PARALLEL_LEVEL": str(_job_count())})
    if ok:
        mark_build_done("vsfg")
    return ok


def compile_local_vsaji() -> bool:
    """重编 vsaji.dll（独立于 vs-fg 的来源）；产物晚于源码时复用，仓库不存在时跳过并返回 True。"""
    ps1 = VSAJI_SRC / "scripts" / "build-plugin.ps1"
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not ps1.is_file():
        common.log(f"[dev] 跳过 vsaji：{ps1} 不存在")
        return True
    if build_is_fresh("vsaji", list(VSAJI_PRODUCTS), list(VSAJI_SOURCES)):
        return True
    if not shell:
        common.log("[dev] 找不到 pwsh / powershell，无法重编 vsaji.dll")
        return False
    ok = _run_build([shell, "-NoProfile", "-ExecutionPolicy", "Bypass",
                     "-File", str(ps1)], VSAJI_SRC, "重编 vsaji.dll")
    if ok:
        mark_build_done("vsaji")
    return ok


# 运行时目录里会随运行留下的日志/缓存，覆盖时一律剔除，别带进包
VSFG_RUNTIME_IGNORE = ("*.log", "*.pdb")


def overlay_local_vsfg(stage: Path) -> int:
    """把本地 vs-fg/bin 的全部引擎运行时目录覆盖进 stage（目录由 profiles.h 自动发现）。

    与 overlay_local_plugins 的分工：那个管引擎插件 DLL 与 vsaji.dll；
    这里补上引擎运行时目录（以后新增的引擎也会自动带上），
    让 --vsfg-source local 真正「全套本地构建」。缺失目标目录时自动在 stage 中新建，
    而不是要求 lock 包里已经存在；bin 里还没有的引擎目录跳过。清单里的 includes 反而
    用 verify 检查必需文件。

    **注意**：本地 vs-fg/bin 的运行时目录里常带一层同名子目录（如
    bin/dlss45/dlss45/dlssg_sm86/...），那是开发期产物布局；包里要的是
    去掉这一层（vs-plugins/dlss45/dlssg_sm86/...）。所以每个目录按
    「vs-fg/bin/<name>/<name> 存在就取它，否则取 vs-fg/bin/<name>」定位，
    再与 stage 里的旧内容对齐（新增覆盖、旧文件删除），避免残留旧版本的 DLL。
    """
    bin_dir = (VS_FG_SRC / "bin").resolve()
    count = 0
    for name in VSFG_ENGINE_DIRS:
        target = stage / "vs-plugins" / name
        src = bin_dir / name
        nested = src / name
        if nested.is_dir():
            src = nested
        if not src.is_dir():
            continue
        if not target.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        common.copy_tree(src, target, ignore=list(VSFG_RUNTIME_IGNORE))
        count += sum(1 for p in src.rglob("*") if p.is_file())
        # 旧版本文件（src 里没有的）删掉；logs/.gitkeep 保留
        keep: set[str] = set()
        for p in src.rglob("*"):
            if not p.is_file():
                continue
            if any(p.match(pat) for pat in VSFG_RUNTIME_IGNORE):
                continue
            keep.add(p.relative_to(src).as_posix())
        removed = 0
        for existing in sorted(target.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            rel = existing.relative_to(target).as_posix()
            if rel.endswith("/.gitkeep") or rel == ".gitkeep":
                continue
            if any(existing.match(pat) for pat in VSFG_RUNTIME_IGNORE):
                continue
            if existing.is_file() and rel not in keep:
                existing.unlink(missing_ok=True)
                removed += 1
            elif existing.is_dir() and not any(existing.iterdir()):
                existing.rmdir()
        common.log(f"[dev] vs-fg 运行时目录 {name} <- {src}（清掉旧文件 {removed} 个）")
    common.log(f"[dev] 本地 vs-fg 运行时覆盖 {count} 个文件")
    return count


def overlay_local_plugins(stage: Path) -> int:
    """把本地重编的引擎插件 DLL 与 vsaji.dll 覆盖到装配结果上。

    引擎 DLL 列表由 profiles.h 自动发现（未来新增引擎自动带上，不再手工维护）；
    目标不存在时自动创建（未来新增引擎或旧 release 缺目录时，本地构建要能补进去）。
    vsaji 只在完整档里出现（vs-plugins/aji/ 与 vapoursynth/plugins/ 各一份），逐个探测目标再写。
    返回覆盖的文件数。
    """
    count = 0
    bin_dir = VS_FG_SRC / "bin"
    for name in VSFG_ENGINE_DLLS:
        src = bin_dir / name
        if not src.is_file():
            continue
        target = stage / "vs-plugins" / name
        target.parent.mkdir(parents=True, exist_ok=True)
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


def interop_mpv_revision() -> str:
    """vk-interop/mpv-src（interop 分支）的版本串；目录不是 git 仓库时返回 unknown。"""
    git = shutil.which("git")
    if git is None or not VK_SRC.is_dir():
        return "unknown"
    proc = subprocess.run([git, "-C", str(VK_SRC), "describe", "--always", "--dirty"],
                          capture_output=True, text=True, errors="replace")
    if proc.returncode != 0:
        return "unknown"
    describe = proc.stdout.strip()
    match = re.search(r"(?:^|-)g([0-9a-f]{7,})", describe)
    short = match.group(1)[:7] if match else re.sub(r"[^0-9a-f]", "", describe)[:7]
    return f"interop-{short}{'+dirty' if describe.endswith('-dirty') else ''}"


def check_interop_layout() -> None:
    """本地互操作整套的前置检查：缺源码目录就直接报错，别装到一半才失败。"""
    missing = [str(p) for p in (VK_INTEROP, VK_SRC, VK_INTEROP / "vs-src",
                                VK_INTEROP / "vs-plugin" / "vsxexport.c",
                                VK_INTEROP / "ffmpeg-src")
               if not p.exists()]
    if missing:
        common.fail("[dev] 本地互操作整套缺少: " + "; ".join(missing))
    if not (VK_INTEROP / "43-vs-configure.sh").is_file() or \
            not (VK_INTEROP / "45-vs-install.sh").is_file():
        common.fail(f"[dev] {VK_INTEROP} 下缺 43-vs-configure.sh / 45-vs-install.sh")


def build_interop_all() -> bool:
    """按 vk-interop 自己的脚本 ninja 并行重编整套（mpv / FFmpeg / VS R82 / vsxexport / 引擎）。

    刻意不复用 vk-interop/build.ps1：它的 vs 目标跑的是 43-vs-configure.sh +
    45-vs-install.sh，前者只在构建目录不存在时 meson setup，后者 `ninja -C vs-build82 install`
    装进 prefix-vs82（不是 dev 包消费的 vs-build82），并且脚本内部把 ROOT 写死了绝对路径。
    这里按同样的顺序直接调 ninja / meson / clang / build.bat，参数都走环境与路径推导，
    搬动工作区也能用。

    每个目标先用 build_is_fresh 按「源码指纹是否与上次成功构建一致」判断：源码未改动的
    直接复用已有产物、不调用任何编译器；PLAYKIT_FORCE_BUILD=1 可强制全部重编。
    """
    if not VK_INTEROP.is_dir():
        common.fail(f"[dev] 找不到 {VK_INTEROP}（本地互操作整套的 vk-interop 工作区）")

    todo = {
        "mpv": not build_is_fresh("interop-mpv", list(MPV_INTEROP_PRODUCTS), [VK_SRC]),
        "ffmpeg": not build_is_fresh("interop-ffmpeg", list(FFMPEG_INTEROP_PRODUCTS),
                                     [VK_INTEROP / "ffmpeg-src"]),
        "vsxexport": not build_is_fresh("interop-vsxexport", list(VSX_PRODUCTS), list(VSX_SOURCES)),
        "vs": not build_is_fresh("interop-vs", list(VS_INTEROP_PRODUCTS),
                                 [VK_INTEROP / "vs-src"]),
        "vsfg": not build_is_fresh("vsfg", list(VSFG_BUILD_PRODUCTS), list(VSFG_BUILD_SOURCES)),
    }
    if not any(todo.values()):
        common.log("[dev] 本地互操作整套产物均晚于源码，跳过全部编译，直接复用")
        return True

    jobs = _job_count()
    msys = bash = posix = None
    if any(todo[k] for k in ("mpv", "ffmpeg", "vsxexport", "vs")):
        msys = find_msys()
        if msys is None:
            common.fail("[dev] 找不到 MSYS2，无法构建 本地互操作 整套（mpv / FFmpeg / VS / vsxexport）")
        bash = str(msys / "usr" / "bin" / "bash.exe")
        posix = lambda p: _msys_path(p).replace("'", "")  # noqa: E731
        common.log(f"[dev] 本地互操作整套：ninja/clang 并行编译（-j {jobs}，MSYS2: {msys}）")

    # 1) mpv：build-interop 已 meson setup 过就只增量 ninja；否则先 meson setup
    if todo["mpv"]:
        mpv_script = (
            f"cd '{posix(VK_SRC)}' && export MSYSTEM=CLANG64 && "
            "export PATH=/clang64/bin:/usr/bin:$PATH && "
            f"if [ -f build-interop/build.ninja ]; then ninja -j{jobs} -C build-interop; "
            f"else meson setup build-interop --prefix='{posix(VK_PREFIX)}' "
            f"--pkg-config-path='{posix(VK_PREFIX)}/lib/pkgconfig' "
            "-Dlibmpv=true -Dd3d11=enabled -Dvulkan=enabled -Dshaderc=enabled "
            "-Dvapoursynth=enabled -Dbuildtype=release && "
            f"ninja -j{jobs} -C build-interop; fi"
        )
        if not _run_build([bash, "-lc", mpv_script], VK_SRC, "重编互操作 mpv（meson + ninja）"):
            return False
        mark_build_done("interop-mpv")

    # 2) FFmpeg：02-ffmpeg.sh 自己 configure + make -j$JOBS（它写的是 make，不是 ninja，
    #    这里不改上游脚本；JOBS 传进去让并行度跟本机一致）
    if todo["ffmpeg"]:
        if not _run_build([bash, "-lc", f"cd '{posix(VK_INTEROP)}' && source ./env.sh && bash 02-ffmpeg.sh"],
                          VK_INTEROP, "重编互操作 FFmpeg", {"JOBS": str(jobs)}):
            return False
        mark_build_done("interop-ffmpeg")

    # 3) vsxexport：clang 一次编出 dll（等价 vk-interop/build.ps1 的 vsxexport 目标）
    if todo["vsxexport"]:
        vsx_script = (
            f"cd '{posix(VK_INTEROP)}' && export MSYSTEM=CLANG64 && "
            "export PATH=/clang64/bin:/usr/bin:$PATH && "
            "clang -O2 -shared -std=c11 -DUNICODE -D_UNICODE "
            "-I'C:/msys64/clang64/lib/python3.14/site-packages/vapoursynth/include' "
            f"-I'{posix(VK_INTEROP / 'vs-plugin')}' "
            f"-o '{posix(VK_INTEROP / 'vs-plugin' / 'vsxexport.dll')}' "
            f"'{posix(VK_INTEROP / 'vs-plugin' / 'vsxexport.c')}' "
            "-lvapoursynth -lvulkan-1 -Wl,--out-implib,"
            f"'{posix(VK_INTEROP / 'vs-plugin' / 'libvsxexport.dll.a')}'"
        )
        if not _run_build([bash, "-lc", vsx_script], VK_INTEROP, "重编互操作 vsxexport.dll"):
            return False
        mark_build_done("interop-vsxexport")

    # 4) VapourSynth R82（GPU 驻留补丁）：43 配置（已有 vs-build82 就跳过 setup），
    #    然后 ninja -j install
    if todo["vs"]:
        if not _run_build([bash, "-lc", f"cd '{posix(VK_INTEROP)}' && export MSYSTEM=CLANG64 && "
                                       "export PATH=/clang64/bin:/usr/bin:$PATH && bash 43-vs-configure.sh"],
                          VK_INTEROP, "配置互操作 VapourSynth R82"):
            return False
        if not _run_build([bash, "-lc", f"cd '{posix(VK_INTEROP)}' && export MSYSTEM=CLANG64 && "
                                       "export PATH=/clang64/bin:/usr/bin:$PATH && "
                                       f"ninja -j{jobs} -C vs-build82 install"],
                          VK_INTEROP, "编译互操作 VapourSynth R82"):
            return False
        mark_build_done("interop-vs")

    # 5) vs-fg 引擎 DLL（CMake + Ninja，CMake 3.12+ 认 CMAKE_BUILD_PARALLEL_LEVEL）
    if todo["vsfg"]:
        bat = VS_FG_SRC / "src" / "build.bat"
        if bat.is_file():
            if not _run_build(["cmd", "/c", str(bat)], bat.parent, "重编 vs-fg 引擎 DLL",
                              {"CMAKE_BUILD_PARALLEL_LEVEL": str(jobs)}):
                return False
            mark_build_done("vsfg")
        else:
            common.log(f"[dev] 跳过 vs-fg：{bat} 不存在")
    return True


# Windows 系统自带 DLL（不在前缀/msys64 里，也不进包）；小写比较
_INTEROP_SYSTEM_DLLS = frozenset(name.lower() for name in (
    "avrt.dll", "dwmapi.dll", "gdi32.dll", "imm32.dll", "ntdll.dll", "ole32.dll",
    "shcore.dll", "user32.dll", "uxtheme.dll", "version.dll", "opengl32.dll",
    "kernel32.dll", "shell32.dll", "advapi32.dll", "msvcrt.dll", "ucrtbase.dll",
    "bcrypt.dll", "crypt32.dll", "comdlg32.dll", "comctl32.dll", "winmm.dll",
    "ws2_32.dll", "rpcrt4.dll", "secur32.dll", "setupapi.dll", "cfgmgr32.dll",
    "winmmbase.dll", "dbghelp.dll", "psapi.dll", "iphlpapi.dll", "dnsapi.dll",
    "netapi32.dll", "userenv.dll", "propsys.dll", "shlwapi.dll", "combase.dll",
    "oleaut32.dll", "powrprof.dll", "winhttp.dll", "ncrypt.dll", "wintrust.dll",
    "normaliz.dll", "ntoskrnl.exe", "wldap32.dll", "dhcpcsvc.dll",
    "dhcpcsvc6.dll", "mswsock.dll", "profapi.dll", "wtsapi32.dll",
    "usp10.dll", "dwrite.dll", "avicap32.dll", "winspool.drv", "oleacc.dll",
    "uiautomationcore.dll", "d3d11.dll", "dxgi.dll", "d3d9.dll", "d3d12.dll",
    "api-ms-win-crt-runtime-l1-1-0.dll",
))


def _pe_imports(path: Path) -> list[str]:
    """用 dumpbin /dependents 列出 PE 直接依赖的 DLL 名（按 import table 顺序）。"""
    dumpbin = shutil.which("dumpbin") or next(
        (str(p) for p in Path(r"C:\software\msvc\VC\Tools\MSVC").glob(
            "*/bin/Hostx64/x64/dumpbin.exe")), None) if Path(
            r"C:\software\msvc\VC\Tools\MSVC").is_dir() else None
    if not dumpbin:
        common.fail("[dev] 找不到 dumpbin（MSVC），无法求出 interop mpv 的 DLL 依赖")
    proc = subprocess.run([dumpbin, "/dependents", str(path)], capture_output=True,
                          text=True, errors="replace")
    if proc.returncode != 0:
        common.fail(f"[dev] dumpbin {path.name} 失败: {proc.stdout[-200:]}{proc.stderr[-200:]}")
    deps: list[str] = []
    for line in proc.stdout.splitlines():
        text = line.strip()
        if not text.lower().endswith(".dll") or text.lower().startswith("dump of"):
            continue
        deps.append(text)
    return deps


def _interop_mpv_deps(stage: Path, search_dirs: tuple[Path, ...]) -> tuple[int, list[str]]:
    """递归求 mpv.exe + libmpv-2.dll 的 DLL 依赖闭包，把库里/msys 里的那些拷进包根。

    返回 (拷贝数, 找不到源的依赖名)。逐层解析：先 import table 列出的直接依赖，
    再对每个被拷进来的 DLL 递归，直到闭包走完。api-ms-win-* 与系统自带跳过。
    不在白名单里、也不是本包/库里有的名字（如 DirectWrite 的 DWrite 大小写变体）
    记进 unresolved，由调用方决定是否报错。
    """
    by_name: dict[str, Path] = {}
    for d in search_dirs:
        for p in sorted(d.glob("*.dll")):
            by_name.setdefault(p.name.lower(), p)
    stage_names = {p.name.lower(): p for p in stage.glob("*.dll")}
    queue = [stage / n for n in INTEROP_MPV_FILES if (stage / n).suffix.lower() == ".dll"]
    seen: set[str] = set()
    copied = 0
    unresolved: list[str] = []
    while queue:
        cur = queue.pop()
        for dep in _pe_imports(cur):
            low = dep.lower()
            if low in seen or low.startswith("api-ms-win-") or low in _INTEROP_SYSTEM_DLLS:
                continue
            seen.add(low)
            src = by_name.get(low)
            if src is None:
                existing = stage_names.get(low)
                if existing is not None:
                    queue.append(existing)
                else:
                    unresolved.append(dep)
                continue
            dst = stage / src.name
            if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                common.copy_file(src, dst)
                copied += 1
            stage_names[low] = dst
            queue.append(dst)
    return copied, unresolved


def overlay_interop_mpv(stage: Path) -> int:
    """用 vk-interop 自己编的 mpv/FFmpeg/VapourSynth/vsxexport 替换 base 包里的对应件。

    必须是完整互操作路径：interop mpv（Vulkan/D3D11 互操作分支）+ 自建 FFmpeg
    + GPU 驻留补丁的 VS R82 + vsxexport。只编不换等于没换。
    """
    count = 0
    # mpv 构建产物 → 包根
    for name in INTEROP_MPV_FILES:
        src = VK_BUILD / name
        if not src.is_file():
            common.fail(f"[dev] 互操作 mpv 产物缺失: {src}（先重建 本地互操作）")
        common.copy_file(src, stage / name)
        count += 1

    # interop mpv 动态链接的运行时 DLL（FFmpeg / libplacebo / libass / lua51 / libcaca 等）：
    # - prefix\bin 下自建 FFmpeg + VS 的（av*/sw* / libz / libzimg / libvapoursynth / VSScript）
    # - C:\msys64\clang64\bin 里的 MSYS2 依赖（libplacebo-387 / libass-9 / libcurl-4 / lua51 /
    #   libshaderc_shared / libspirv-cross-c-shared / libva / vulkan-1 / libcaca 等）
    # 用 dumpbin 递归求 mpv.exe + libmpv-2.dll 的依赖闭包，全部从这两个目录取，
    # vk-interop\dev\mpv-playkit-resident 那份手工包就是这么凑出一套的（140 个 DLL）。
    ff_prefix_bin = VK_PREFIX / "bin"
    if not ff_prefix_bin.is_dir():
        common.fail(f"[dev] 互操作 prefix\\bin 不存在: {ff_prefix_bin}")
    msys_root = find_msys()
    msys_bin = (msys_root / "clang64" / "bin") if msys_root is not None else None
    if msys_bin is None or not msys_bin.is_dir():
        common.fail("[dev] 找不到 MSYS2 clang64\\bin（interop mpv 的 libplacebo/libass/lua51 等依赖）")
    copied, unresolved = _interop_mpv_deps(stage, (ff_prefix_bin, msys_bin))
    count += copied
    if unresolved:
        common.fail("[dev] 互操作 mpv 依赖缺件（找不到源 DLL，mpv 会 0xC0000135 起不来）: "
                    + ", ".join(unresolved))
    common.log(f"[dev] 互操作 mpv 运行时依赖覆盖 {copied} 个 DLL <- {ff_prefix_bin} + {msys_bin}")

    # VapourSynth R82（GPU 驻留补丁）核心 DLL → 包根 + Lib\site-packages\vapoursynth
    for name in INTEROP_VS_DLLS:
        src = VK_VS_BUILD / name
        if not src.is_file():
            common.fail(f"[dev] 互操作 VapourSynth 产物缺失: {src}（先重建 本地互操作）")
        for target in (stage / name,
                       stage / "Lib" / "site-packages" / "vapoursynth" / name):
            common.copy_file(src, target)
            count += 1

    # vsxexport：包根 vs-plugins\ + Lib\site-packages 自动加载
    vsx = VK_INTEROP / "vs-plugin" / "vsxexport.dll"
    if not vsx.is_file():
        common.fail(f"[dev] 互操作 vsxexport 产物缺失: {vsx}（先重建 本地互操作）")
    for target in (stage / "vs-plugins" / INTEROP_VSXEXPORT,
                   stage / "Lib" / "site-packages" / "vapoursynth" / "plugins" / INTEROP_VSXEXPORT):
        common.copy_file(vsx, target)
        count += 1
    common.log(f"[dev] 互操作 mpv/FFmpeg/VS/vsxexport 覆盖 {count} 个文件")
    return count


def overlay_interop_engines(stage: Path) -> int:
    """把 vk-interop 那套引擎运行时（profiles.h 自动发现的引擎目录 + DLL + 共享 helper）装进 vs-plugins。"""
    bin_dir = (VS_FG_SRC / "bin").resolve()
    count = 0
    for name in VSFG_ENGINE_DIRS:
        target = stage / "vs-plugins" / name
        src = bin_dir / name
        nested = src / name
        if nested.is_dir():
            src = nested
        if not src.is_dir():
            common.fail(f"[dev] 互操作引擎运行时缺失: {src}")
        if target.is_dir():
            common.remove_tree(target)
        common.copy_tree(src, target, ignore=list(VSFG_RUNTIME_IGNORE))
        count += sum(1 for p in src.rglob("*") if p.is_file())
        # 日志占位目录保留（dlssg_sm86/logs/.gitkeep 丢了引擎会静默失败）
        logs = target / "dlssg_sm86" / "logs"
        if not logs.is_dir() and (src / "dlssg_sm86" / "logs").is_dir():
            (logs).mkdir(parents=True, exist_ok=True)
        common.log(f"[dev] 互操作引擎运行时 {name} <- {src}")
    for name in (*VSFG_ENGINE_DLLS, *INTEROP_ENGINE_HELPERS):
        src = bin_dir / name
        if not src.is_file():
            common.fail(f"[dev] 互操作引擎文件缺失: {src}")
        common.copy_file(src, stage / "vs-plugins" / name)
        count += 1
    common.log(f"[dev] 互操作引擎运行时/ DLL 覆盖 {count} 个文件")
    return count


# 互操作 dev 构建自动搜索的 vpy 模板来源：k7sfunc 与 vs-fg 的 mpv 模板目录
DEV_VPY_DIRS = (
    ("k7sfunc", K7SFUNC_SRC / "mpv" / "portable_config" / "vs"),
    ("vs-fg", VS_FG_SRC / "mpv"),
)

# 右键菜单「VS 滤镜」自动生成时用的标签；未登记的 vpy 直接用文件名去后缀
DEV_VS_MENU_LABELS = {
    "MEMC_MVT_LQ": "预设 补帧 MVTools_快速",
    "MEMC_DLSSG_NV": "预设 补帧 DLSS-G 2-6× (DLC-vsFG)",
    "MEMC_XESSFG_NV": "预设 补帧 XeSS-FG 2-6× (DLC-vsFG)",
    "MEMC_VFG_NV": "预设 补帧 VFG 2-8× (DLC-vsFG)",
    "MEMC_FSR4": "预设 补帧 FSR4 2× (DLC-vsFG)",
    "MEMC_ANR": "预设 补帧 ANR 2-6× (DLC-vsFG)",
    "MEMC_FLYHIGH": "预设 补帧 FlyHigh 2-8× (DLC-vsFG)",
    "MEMC_LSFG_3.1": "预设 补帧 LSFG 3.1 2-8× (DLC-vsFG)",
    "MEMC_LSFG_4.0": "预设 补帧 LSFG 4.0 2-8× (DLC-vsFG)",
    "MEMC_RIFE_AJI": "预设 补帧 RIFE-AJI 2-6×",
    "MIX_AJI": "预设 叠加 AJI (MIX_AJI)",
    "MIX_TFIX_AJI": "预设 时序 AJI (MIX_TFIX_AJI)",
    "MIX_UPSCALE_AJI": "预设 超分 AJI (MIX_UPSCALE_AJI)",
    "VSFG_ANR": "预设 补帧 ANR (VSFG)",
    "VSFG_DLSSG": "预设 补帧 DLSS-G (VSFG)",
    "VSFG_FLYHIGH": "预设 补帧 FlyHigh (VSFG)",
    "VSFG_FSR4": "预设 补帧 FSR4 (VSFG)",
    "VSFG_LSFG": "预设 补帧 LSFG (VSFG)",
    "VSFG_VFG": "预设 补帧 VFG (VSFG)",
    "VSFG_XESSFG": "预设 补帧 XeSS-FG (VSFG)",
}


def overlay_dev_vpy(vs_dir: Path) -> list[str]:
    """自动搜索 k7sfunc 与 vs-fg 的 mpv vpy 模板，清空 stage 的 vs/ 后全部装入。

    - k7sfunc：`k7sfunc/mpv/portable_config/vs/*.vpy`（通用 MEMC_*/MIX_* 模板）
    - vs-fg：`vs-fg/mpv/*.vpy`（直连插件的 VSFG_*_*.vpy 模板）
    模板里带 `Resident = 0` 选项行的改成 `2`（interop 宿主要 GPU 驻留；
    vs-fg 里 ANR/FlyHigh/FSR4 没有 Resident 选项行，原样复制）。
    返回装入的 vpy 文件名（升序），供菜单生成与校验使用。
    """
    found: dict[str, Path] = {}
    for origin, src_dir in DEV_VPY_DIRS:
        if not src_dir.is_dir():
            common.fail(f"[dev] {origin} 的 mpv vpy 模板目录不存在: {src_dir}")
        for src in sorted(src_dir.glob("*.vpy")):
            if src.name.startswith("_"):
                continue
            if src.name in found:
                common.fail(f"[dev] vpy 模板重名: {src.name}（{found[src.name]} 与 {src}）")
            found[src.name] = src
    if not found:
        common.fail("[dev] k7sfunc / vs-fg 的 mpv 目录里没找到任何 .vpy 模板")

    # 旧 vpy（resident 手抄副本、探针模板等）一并清掉，保证 vs/ 与自动生成菜单一致
    if vs_dir.is_dir():
        for old in vs_dir.glob("*.vpy"):
            old.unlink(missing_ok=True)
    vs_dir.mkdir(parents=True, exist_ok=True)

    names = sorted(found)
    rewritten = 0
    for name in names:
        src = found[name]
        text = src.read_text(encoding="utf-8")
        # 只改选项字面量（行首 `Resident = 0`），注释/其他 `Resident` 提及不动
        new_text, n = re.subn(r"^Resident(\s*)=\s*0\b(.*)$", r"Resident\g<1>= 2\2", text, count=1, flags=re.M)
        if n == 1:
            rewritten += 1
        # 保持源码原样换行（模板是 LF），只改字面量
        with open(vs_dir / name, "w", encoding="utf-8", newline="") as fh:
            fh.write(new_text)
    common.log(f"[dev] vpy 自动搜索装入 {len(names)} 个（{rewritten} 个 Resident -> 2）: "
               + ", ".join(f"{origin}={src_dir}" for origin, src_dir in DEV_VPY_DIRS))
    return names


def render_dev_vs_menu(menu_text: str, vpy_names: list[str]) -> str:
    """按 vpy 列表重写 menu.conf 的「VS 滤镜 (&F)」段（/# >>> playkit-dev:vs-menu 标记）。

    只替换该标题行到下一个顶层段标题之间的内容；保留原有的「清空」条目，
    其余条目一律按扫描到的 vpy 自动生成（`hwdec vulkan` + `:gpu-in`）。
    换行风格沿用原文件。
    """
    eol = "\r\n" if "\r\n" in menu_text else "\n"
    lines = menu_text.splitlines()
    header = next((i for i, ln in enumerate(lines)
                   if ln.strip().startswith("VS 滤镜") and not ln.startswith(("\t", " "))), None)
    if header is None:
        common.fail("[dev] menu.conf 里找不到顶层「VS 滤镜 (&F)」段")
    end = next((i for i in range(header + 1, len(lines))
                if lines[i] and not lines[i].startswith(("\t", " "))), len(lines))

    # select.lua 不认 `#` 注释：只有 `标签<TAB>hidden=true` 才会被解析成隐藏子菜单，
    # 后续同缩进的条目挂到它下面显示（与 build/config.py 生成的标记区写法一致）。
    body = [
        "\t清空 (&C)\tvf clr \"\"; script-message-to k7f_vpypar reset",
        "",
        "\t# >>> playkit-dev:vs-menu（由 build_dev.py 扫描 vs/ 生成，勿手改）\thidden=true",
    ]
    for name in vpy_names:
        label = DEV_VS_MENU_LABELS.get(Path(name).stem, f"预设 {Path(name).stem}")
        body.append(f'\t{label}\tset hwdec vulkan; vf set vapoursynth="~~/vs/{name}":gpu-in')
    body.append("\t# <<< playkit-dev:vs-menu\thidden=true")
    body.append("")
    new_lines = lines[:header + 1] + body + lines[end:]
    return eol.join(new_lines) + (eol if menu_text.endswith(("\n", "\r")) else "")


def overlay_interop_config(stage: Path, pack: str | None = None) -> int:
    """把 dev\\mpv-playkit-resident 的互操作配置（mpv.conf / menu.conf / k7f 脚本 / 驻留配置）
    覆盖到装配好的 stage：interop 的 VS 预设要 `gpu-in` + `hwdec vulkan`。

    模板就是那份手工调过的 interop 配置（2026-12-09 起），整体拷过来即可：
    mpv.conf 的 gpu-api=vulkan / hwdec=vulkan、scripts/ 的 k7f_multi / k7f_vpypar / k7f_vpu。
    vs/ 里的 vpy 不沿用模板里的手抄副本：由 `overlay_dev_vpy` 自动搜索 k7sfunc 与
    vs-fg 的 mpv 模板目录装入（有 `Resident = 0` 的改成 2，保持 interop 驻留）。
    menu.conf 的「VS 滤镜」段随后由 `render_dev_vs_menu` 按实际 vpy 列表重新生成。
    只剔除测试期留下的缓存与探针脚本。
    """
    src_root = VK_RESIDENT / "portable_config"
    if not src_root.is_dir():
        common.fail(f"[dev] 互操作配置模板不存在: {src_root}")
    dst_root = stage / "portable_config"
    if dst_root.is_dir():
        common.remove_tree(dst_root)
    common.copy_tree(src_root, dst_root, ignore=["saved-props.json", "_cache", "__pycache__"])

    # 去掉调试/探针脚本、sidecar json 与缓存文件（_ 开头、*.k7f.json、*.bak*、*.tmp）
    vs_dir = dst_root / "vs"
    for p in sorted(vs_dir.iterdir()):
        if not p.is_file():
            continue
        drop = (p.name.startswith("_") or p.name.endswith(".k7f.json")
                or ".bak" in p.name or ".tmp" in p.name)
        if drop:
            p.unlink(missing_ok=True)

    # vpy 统一自动搜索 k7sfunc / vs-fg 的 mpv 模板，不再用 resident 手抄副本；
    # 通用版 `Resident = 0`（CPU 主线默认），interop 宿主需要 `Resident = 2` 才驻留。
    vpy_names = overlay_dev_vpy(vs_dir)

    # 右键菜单「VS 滤镜」按扫描到的 vpy 列表生成
    menu_path = dst_root / "menu.conf"
    menu_text = menu_path.read_text(encoding="utf-8", errors="replace")
    new_menu = render_dev_vs_menu(menu_text, vpy_names)
    with open(menu_path, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_menu)
    menu_text = new_menu

    # 最小校验：标记区在、每个 vpy 都在菜单里且带 gpu-in、input_uosc 也有 VS 预设区。
    input_text = (dst_root / "input_uosc.conf").read_text(encoding="utf-8", errors="replace")
    missing: list[str] = []
    for m in ("# >>> playkit-config:multi", "# >>> playkit-config:vpypar",
              "# >>> playkit-dev:vs-menu"):
        if m not in menu_text:
            missing.append(f"menu.conf:{m}")
    for name in vpy_names:
        m = f'vf set vapoursynth="~~/vs/{name}":gpu-in'
        if m not in menu_text:
            missing.append(f"menu.conf:{name}")
    for m in ("# >>> playkit-config:vf", "# >>> playkit-config:vpypar",
              'vf set vapoursynth="~~/vs/MEMC_DLSSG_NV.vpy":gpu-in',
              'vf set vapoursynth="~~/vs/MEMC_VFG_NV.vpy":gpu-in'):
        if m not in input_text:
            missing.append(f"input_uosc.conf:{m}")
    if missing:
        common.fail("[dev] 互操作配置校验失败，缺少: " + "; ".join(missing))
    common.log(f"[dev] 互操作配置 <- {src_root}（自动装入 {len(vpy_names)} 个 vpy，"
               f"菜单 VS 滤镜 {len(vpy_names)} 项，带 gpu-in）")
    return len(vpy_names)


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


def build_one(name: str, version: str,
              local_ids: list[str], player: Path | None = None,
              cleanup_stage: bool = True, vsfg_source: str = "local",
              interop: bool = False, stage_root: Path = DEV_STAGE_ROOT) -> int:
    """装配一个档位包：覆盖播放器目录、写摘要（不生成 zip/7z 归档）。

    cleanup_stage=False（多档位构建的中间轮次）时保留装配目录，交给最后一轮统一删。
    interop=True 时整套来自 vk-interop（mpv/FFmpeg/VS R82/vsxexport/引擎/配置），
    不走 vsfg_source 那套 lock 里的引擎。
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

    # 本地 vs-fg 的插件 DLL / 引擎运行时是在 assemble_pack 之后覆盖的：
    # 先别做最终裁剪，等覆盖完再生成配置，自动发现才能看到本地新增/新引擎的模板。
    defer_config = (not interop) and vsfg_source == "local"
    stage, selected = pack_mod.assemble_pack(
        name, version, stage_root=stage_root, local_ids=base_local_ids,
        config_final=not defer_config)

    local_dlls = 0
    if interop:
        # 本地互操作整套：mpv/FFmpeg/VS R82/vsxexport/引擎 + 互操作配置，全部覆盖
        common.log("[dev] 本地互操作整套：覆盖 mpv / FFmpeg / VapourSynth R82 / vsxexport / 引擎 / 配置")
        overlay_interop_mpv(stage)
        overlay_interop_engines(stage)
        overlay_interop_config(stage, name if full else None)
        # vsaji 仍是本地工作区那份（互操作包里 vsaji 运行时从 lock 来，DLL 用本地编译）
        aji = VSAJI_SRC / "out" / "vsaji.dll"
        if aji.is_file():
            for target in (stage / "vs-plugins" / "aji" / "vsaji.dll",
                           stage / "Lib" / "site-packages" / "vapoursynth"
                           / "plugins" / "vsaji.dll"):
                if target.is_file():
                    common.copy_file(aji, target)
                    local_dlls += 1
        # 本地互操作整套已经在上面的 build_interop_all() 里 ninja 重编完
        # （mpv / FFmpeg / VS R82 / vsxexport / vs-fg 引擎），这里不重编 vs-fg。
        common.log("[dev] 互操作模式：vs-fg 引擎由 build_interop_all 的 ninja 构建产出")
    elif vsfg_source == "local":
        # 上游发行包里的插件 DLL 是旧的/VS-only 的；本地重编的覆盖掉再校验。
        local_dlls = overlay_local_plugins(stage)
        overlay_local_vsfg(stage)
        # DLL/运行时装齐后再生成一次：自动发现据此追加本地新增的引擎模板预设。
        config_mod.apply(stage, name if full else None)
    else:
        # official / cache：不覆盖包里的 DLL 与运行时，保持 lock 资产的正式版内容；
        # 桥版 DLL（assemble.overlay_bridge_dlls）仍按 vs-fg/bin 存在与否处理。
        common.log(f"[dev] vs-fg 来源 {vsfg_source}：保留包内 lock 的正式版 DLL 与运行时")

    common.log(f"[dev] 校验本地 stage: {stage}")
    # interop 模式换了整套 portable_config（resident 模板）：build/config.py 的
    # config.check/stage 校验的是基准配置那套标记（native / sr / 缩进的 vf 标记），
    # 模板里没有这些，所以只做结构/组件校验，配置另行单独校验（见 overlay_interop_config）。
    if interop:
        verify.check_stage(stage, name if full else None, check_config=False)
    else:
        verify.check_stage(stage, name if full else None)
    if full:
        pack_mod.verify_pack_stage(stage, selected, full=True, pack=name,
                                   check_config=not interop)

    # 直接铺到播放器目录；不再生成 zip/7z 归档
    if player is not None:
        mirror_to_player(stage, player)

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
        "local_workspace": base_local_ids,
        "mpv": os.environ.get("PLAYKIT_MPV_ARCHIVE") or f"lock {locked_mpv_version()}",
        "vsfg_source": vsfg_source,
        "interop": interop,
        "interop_rev": interop_mpv_revision() if interop else None,
        "local_dlls": local_dlls,
        "built_at": datetime.now().replace(microsecond=0).isoformat(),
    }
    (DEV_DIR / f"{name}.dev.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


def resolve_vsfg_source(args: argparse.Namespace) -> str:
    """解析 vs-fg 来源：--no-local-dlls（旧写法）压过 --vsfg-source 变成 cache。"""
    if args.no_local_dlls:
        return "cache"
    return args.vsfg_source


def prepare_vsfg(vsfg_source: str) -> None:
    """按 vs-fg 来源准备：local 才重编 vs-fg + vsaji；其它保持包内 lock 版本。"""
    if vsfg_source == "cache":
        common.log("[dev] vs-fg 用缓存/lock 里那份（不重编，运行时也来自 lock）")
        return
    if vsfg_source == "official":
        common.log("[dev] vs-fg 用正式版（lock 里的 vs-framegen zip，不重编）")
        common.log("[dev] vsaji 也保持 lock 版本（vs-fg 正式版模式）")
        return
    if vsfg_source == "local":
        common.log("[dev] vs-fg 从本地源码构建（重编引擎 DLL + vs-fg/bin 运行时）")
        if not compile_local_vsfg():
            common.fail("[dev] vs-fg 本地重编失败；修好工具链，或用 --vsfg-source official")
        if not compile_local_vsaji():
            common.fail("[dev] vsaji 本地重编失败；修好工具链，或用 --vsfg-source official")
        return
    common.fail(f"[dev] 未知 vs-fg 来源: {vsfg_source}（local | official | cache）")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="build_dev.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("packs", nargs="*", help="档位包名（默认全部）")
    parser.add_argument("--version", help="包版本（默认 <VERSION>-dev-<时间戳>）")
    parser.add_argument("--no-mpv", action="store_true",
                        help="不重编也不下载新 mpv，直接用缓存（等价 --mpv-source cache）")
    parser.add_argument("--mpv-source", choices=("official", "fork", "cache"),
                        default=os.environ.get("PLAYKIT_MPV_SOURCE", "official"),
                        help="mpv 来源：official=shinchiro 官方构建（默认，含 vf vapoursynth，"
                             "无 playkit 原生滤镜）；fork=本地 mpv-src 重编（含原生滤镜）；"
                             "cache=用缓存那份")
    parser.add_argument("--vsfg-source", choices=("local", "official", "cache"),
                        default=os.environ.get("PLAYKIT_VSFG_SOURCE", "local"),
                        help="vs-fg 来源：local=本地 vs-fg/src 重编引擎 DLL，并用 "
                             "vs-fg/bin 的运行时目录覆盖（默认；需要 vs-fg 仓库）；"
                             "official=用 release 正式版（不重编 vs-fg，运行时来自 lock "
                             "里的 vs-framegen zip）；cache=全走 lock 缓存（等同旧的 "
                             "--no-local-dlls）")
    parser.add_argument("--no-local-dlls", action="store_true",
                        help="不重编 vs-fg / vsaji 的本地 DLL（兼容旧写法，等价 "
                             "--vsfg-source cache 的 vs-fg 部分）")
    parser.add_argument("--keep-stage", action="store_true",
                        help="保留装配暂存目录（默认镜像到播放器后删除）")
    parser.add_argument("--player", metavar="DIR", default=str(DEFAULT_PLAYER_DIR),
                        help=f"直接覆盖的播放器目录（默认 {DEFAULT_PLAYER_DIR}）")
    parser.add_argument("--no-player", action="store_true",
                        help="不覆盖本机播放器，只装配到 .work\\dev-stage")
    parser.add_argument("--stage-dir", metavar="DIR",
                        help="装配 stage 输出根目录（默认 .work\\dev-stage；"
                             "配 --no-player 可输出到 dist\\stage）")
    parser.add_argument("--local", action="append", default=[], metavar="ID",
                        help="改从本地工作区取源码的组件（可重复或逗号分隔）；"
                             "默认 k7sfunc；给 all = 所有能读工作区的组件；"
                             "给 none = 全部走 lock")
    parser.add_argument("--local-dlls-only", action="store_true",
                        help="只重编本地插件 DLL（vs-fg + vsaji）就退出，不装配/不打包")
    parser.add_argument("--interop", action="store_true",
                        help="本地互操作整套：mpv/FFmpeg/VS R82/vsxexport/vs-fg 引擎/"
                             "互操作配置全部来自 ..\\vk-interop 的 ninja 并行构建并覆盖进包"
                             "（d 动作默认开启；不下载 lock 的正式版 mpv/vsfg）")
    args = parser.parse_args(argv)

    if args.local_dlls_only:
        # 只做 cl 重编：编完即退，不碰 mpv/装配/播放器
        common.log("[dev] --local-dlls-only：只重编 vs-fg / vsaji 的本地 DLL")
        if not compile_local_plugins():
            common.fail("[dev] 本地插件 DLL 重编失败；修好工具链再重试")
        common.log("[dev] 本地插件 DLL 重编完成")
        return 0

    # 本地互操作整套：先在装配前把 vk-interop 那套 ninja 并行重编完，
    # 后面装配会直接消费它的产物（mpv.exe / FFmpeg / VS R82 / vsxexport / 引擎）。
    if args.interop:
        check_interop_layout()
        if not build_interop_all():
            common.fail("[dev] 本地互操作整套构建失败（看上面的 ninja / clang / build.bat 输出）")
        common.log("[dev] 本地互操作整套构建完成")

    known = common.pack_names()
    names = args.packs or known
    if not names:
        common.fail("manifests/packs/ 下没有档位包清单")
    unknown = [n for n in names if n not in known]
    if unknown:
        common.fail("未知档位包: " + ", ".join(unknown))

    version = dev_version(args.version)
    stage_root = Path(args.stage_dir).expanduser().resolve() if args.stage_dir else DEV_STAGE_ROOT
    DEV_DIR.mkdir(parents=True, exist_ok=True)
    stage_root.mkdir(parents=True, exist_ok=True)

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
    # interop 模式下 mpv 来自 vk-interop 的本地构建（已在 build_interop_all 编好），
    # 不碰 ensure_mpv —— 否则 --mpv-source official 会下载 lock 版把 mpv 换掉。
    if not args.interop:
        ensure_mpv(args.no_mpv, args.mpv_source)

    # vs-fg 来源：local 重编引擎 DLL 并用 vs-fg/bin 运行时覆盖；official 走
    # lock 里的正式版（运行时来自 vs-framegen zip）；cache/--no-local-dlls 全走缓存。
    vsfg_source = resolve_vsfg_source(args)
    if not args.interop:
        prepare_vsfg(vsfg_source)
    else:
        common.log("[dev] 互操作模式：跳过 lock 版 mpv / vsfg 准备（全部来自 vk-interop 本地构建）")

    if player is not None and len(names) > 1:
        common.log("[dev] 指定了多个档位包：播放器目录只容纳一份，最后覆盖的是 "
                   f"{names[-1]}；其余档位不会保留产物（不再生成压缩包）")

    for name in names:
        # 播放器目录只有一个，多档位时只镜像最后一个
        code = build_one(name, version,
                         local_ids=local_ids,
                         player=player if name == names[-1] else None,
                         cleanup_stage=player is not None and not args.keep_stage,
                         vsfg_source=vsfg_source, interop=args.interop,
                         stage_root=stage_root)
        if code:
            return code
    if player is not None:
        common.log(f"[dev] 全部完成。播放器: {player}")
    else:
        common.log(f"[dev] 全部完成。stage: {stage_root}\\<包名>")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except common.BuildError as exc:
        print(f"[build] 失败: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
