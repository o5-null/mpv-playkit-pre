"""命令行入口：python -m build <子命令>

    python -m build fetch                 只下载组件
    python -m build assemble              装配 stage
    python -m build smoke                 冒烟测试
    python -m build regress               打包后回归：逐个跑启用的 VS 预设与原生滤镜
    python -m build package               打包 zip（含 .sha256）
    python -m build verify                校验 stage / 归档
    python -m build all                   assemble -> smoke -> regress -> verify（不压缩）
    python -m build ci                    等同 CI：fetch -> assemble -> smoke -> regress -> verify（不压缩）
    python -m build sync                  同步上游 hooke007/mpv_PlayKit 的着色器目录
    python -m build pack                  构建拓展补丁包（默认全部，或 --name）
    python -m build release               出发布包：装配 + 打全部档位包 + 校验归档
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import assemble as assemble_mod
from . import common, config as config_mod, fetch, pack as pack_mod, package, regress as regress_mod, smoke, sync as sync_mod, verify

def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--version", help="包版本，默认取 VERSION + 提交短哈希")
    parser.add_argument("--with", dest="with_ids", action="append", default=[],
                        metavar="ID", help="启用清单里 disable 的组件（可重复）")
    parser.add_argument("--without", dest="without_ids", action="append", default=[],
                        metavar="ID", help="跳过某组件（可重复）")
    parser.add_argument("--force", action="store_true", help="忽略下载缓存")
    parser.add_argument("--format", choices=package.FORMATS, default=package.DEFAULT_FORMAT,
                        help="归档格式，默认 7z（最高压缩率）；zip 仅兼容旧流程")


def _stage(args, version: str) -> Path:
    return common.STAGE_ROOT / common.package_basename(version)


def _pack_command(name: str, version: str, out_dir: Path, args) -> list[str]:
    """子进程命令行：单个档位包，自身再串行（--jobs 1）避免层层并发。"""
    cmd = [sys.executable, "-m", "build", "pack", "--name", name,
           "--version", version, "--format", args.format,
           "--out-dir", str(out_dir), "--jobs", "1"]
    for value in args.with_ids:
        cmd += ["--with", value]
    for value in args.without_ids:
        cmd += ["--without", value]
    if args.force:
        cmd += ["--force"]
    return cmd


def _run_packs(names: list[str], version: str, out_dir: Path, args) -> int:
    """并行构建多个档位包。

    每个档位包放进独立子进程：装配主要是复制与解压文件，用线程做只会被 GIL
    串行化，还和压缩阶段的等待混在一起。父进程负责预取组件、分发任务，并把
    子进程日志按 `[包名]` 前缀转发出来。

    组件必须先串行预取：各档位包共用 base 组件，同时解开同一份缓存会互相踩。
    """
    import queue
    import subprocess
    import threading

    jobs = getattr(args, "jobs", 0)
    jobs = jobs if jobs > 0 else min(len(names), 4)
    if jobs <= 1 or len(names) <= 1:
        for name in names:
            archive = pack_mod.build_pack(name, version, out_dir,
                                          args.with_ids, args.without_ids,
                                          fmt=args.format)
            common.log(f"档位包完成: {archive}")
        return 0

    common.log(f"并行构建 {len(names)} 个档位包（并发 {jobs}）: " + ", ".join(names))
    for name in names:
        selected = pack_mod.select_pack_components(name, args.with_ids, args.without_ids)
        fetch.fetch_all(selected, force=args.force)

    root = Path(__file__).resolve().parents[1]
    tasks: queue.Queue[str] = queue.Queue()
    for name in names:
        tasks.put(name)
    failures: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        while True:
            try:
                name = tasks.get_nowait()
            except queue.Empty:
                return
            proc = subprocess.Popen(
                _pack_command(name, version, out_dir, args), cwd=str(root),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1)
            assert proc.stdout is not None
            for line in proc.stdout:
                print(f"[{name}] {line.rstrip()}", flush=True)
            code = proc.wait()
            if code != 0:
                with lock:
                    failures.append(name)
            tasks.task_done()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    if failures:
        common.fail("档位包构建失败: " + ", ".join(failures))
    common.log(f"全部档位包完成: {len(names)} 个")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m build")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_fetch = sub.add_parser("fetch", help="下载并校验组件")
    _add_common(p_fetch)

    p_asm = sub.add_parser("assemble", help="装配 stage")
    _add_common(p_asm)
    p_asm.add_argument("--pack", help="按该档位包的配置清单生成 portable_config（默认 base）")

    p_cfg = sub.add_parser("config", help="只对已有 stage 重算配置（不下载、不重装）")
    p_cfg.add_argument("--stage", required=True, help="已有 stage 目录")
    p_cfg.add_argument("--pack", help="档位包名（默认 base）")

    p_smoke = sub.add_parser("smoke", help="冒烟测试")
    _add_common(p_smoke)
    p_smoke.add_argument("--stage", nargs="?", const=None,
                         help="stage 目录，默认按版本推导（可只写 --stage）")

    p_reg = sub.add_parser("regress", help="打包后回归：逐个跑启用的 VS 预设与原生滤镜")
    _add_common(p_reg)
    p_reg.add_argument("--stage", nargs="?", const=None,
                       help="只测这一个 stage（默认从 dist/stage 里按档位包各取最新的一个）")
    p_reg.add_argument("--pack", action="append", default=[], metavar="NAME",
                       help="档位包名（可重复），默认 dist/stage 里有 stage 的全部档位")
    p_reg.add_argument("--gpu", action="store_true",
                       help="真跑需要 GPU 的条目（默认标 SKIP，CI 无显卡也能跑）")
    p_reg.add_argument("--only", action="append", default=[], metavar="ID",
                       help="只跑这些预设/原生条目（可重复）")
    p_reg.add_argument("--frames", type=int, default=2, help="每个条目渲染的输入帧数")
    p_reg.add_argument("--timeout", type=int, default=600, help="单条目超时（秒）")

    p_pkg = sub.add_parser("package", help="打包归档（默认 7z）")
    _add_common(p_pkg)
    p_pkg.add_argument("--stage", nargs="?", const=None,
                       help="stage 目录，默认按版本推导（可只写 --stage）")
    p_pkg.add_argument("--out-dir")

    p_ver = sub.add_parser("verify", help="校验 stage 或归档")
    _add_common(p_ver)
    p_ver.add_argument("--stage", nargs="?", const=None,
                       help="stage 目录，默认按版本推导（可只写 --stage）")
    p_ver.add_argument("--asset")
    p_ver.add_argument("--pack", nargs="?", const=True, default=None,
                       help="--asset 时按拓展包（overlay 归档）校验；--stage 时可指定档位包名")

    p_all = sub.add_parser("all", help="完整构建")
    _add_common(p_all)
    p_all.add_argument("--out-dir")

    p_ci = sub.add_parser("ci", help="在本地复现 CI 的全流程（fetch 起头，不压缩）")
    _add_common(p_ci)

    p_rel = sub.add_parser("release", help="出发布包：装配 + 打全部档位包 + 校验归档")
    _add_common(p_rel)
    p_rel.add_argument("--out-dir")
    p_rel.add_argument("--name", action="append", default=[], metavar="NAME",
                       help="只打这些档位包（可重复），默认 manifests/packs/ 下全部")
    p_rel.add_argument("--jobs", type=int, default=0,
                       help="并行装配的档位包数量，默认自动（不超过 4），1 = 串行")

    p_sync = sub.add_parser("sync", help="同步上游着色器目录（portable_config/shaders）")
    p_sync.add_argument("--commit", help="指定上游 commit，默认取上游分支最新")
    p_sync.add_argument("--check", action="store_true", help="只检查，有更新时返回 3")

    p_pack = sub.add_parser("pack", help="构建拓展补丁包（overlay 归档）")
    _add_common(p_pack)
    p_pack.add_argument("--name", action="append", default=[], metavar="NAME",
                        help="补丁包名（可重复），默认 manifests/packs/ 下全部")
    p_pack.add_argument("--out-dir")
    p_pack.add_argument("--jobs", type=int, default=0,
                        help="并行装配的档位包数量，默认自动（不超过 4），1 = 串行")

    args = parser.parse_args(argv)

    # sync 不涉及打包，先处理：它不读 lock、不算版本
    if args.cmd == "sync":
        try:
            return sync_mod.run(args.commit, args.check)
        except common.BuildError as exc:
            print(f"[build] 失败: {exc}", file=sys.stderr, flush=True)
            return 1

    version = common.project_version(getattr(args, "version", None))

    try:
        if args.cmd == "fetch":
            selected = assemble_mod.select_components(args.with_ids, args.without_ids)
            fetch.fetch_all(selected, force=args.force)
            return 0

        if args.cmd == "assemble":
            assemble_mod.assemble(version, args.with_ids, args.without_ids,
                                  pack=args.pack)
            return 0

        if args.cmd == "config":
            config_mod.apply(Path(args.stage), args.pack)
            return 0

        if args.cmd == "smoke":
            smoke.smoke(Path(args.stage) if args.stage else _stage(args, version))
            return 0

        if args.cmd == "regress":
            return regress_mod.run(args.pack, Path(args.stage) if args.stage else None,
                                   version, args.gpu, args.only,
                                   args.frames, args.timeout)

        if args.cmd == "package":
            stage = Path(args.stage) if args.stage else _stage(args, version)
            out_dir = Path(args.out_dir) if args.out_dir else common.OUT_DIR
            package.package_stage(stage, out_dir, version, fmt=args.format)
            return 0

        if args.cmd == "verify":
            if args.asset:
                if args.pack:
                    verify.check_pack_archive(Path(args.asset))
                else:
                    verify.check_archive(Path(args.asset))
            else:
                stage = Path(args.stage) if args.stage else _stage(args, version)
                pack = args.pack if isinstance(args.pack, str) else None
                verify.check_stage(stage, pack)
            return 0

        if args.cmd == "pack":
            names = args.name or common.pack_names()
            if not names:
                common.fail("manifests/packs/ 下没有档位包清单")
            out_dir = Path(args.out_dir) if args.out_dir else common.OUT_DIR
            return _run_packs(names, version, out_dir, args)

        if args.cmd == "ci":
            # 与 .github/workflows/build.yml 同序：fetch -> assemble -> smoke -> regress -> verify
            # 压缩只在出发布包（release）时做，日常构建不再生成 7z。
            selected = assemble_mod.select_components(args.with_ids, args.without_ids)
            fetch.fetch_all(selected, force=args.force)
            stage = assemble_mod.assemble(version, args.with_ids, args.without_ids)
            smoke.smoke(stage)
            regress_mod.regress(stage, "base", gpu=False, only=[])
            verify.check_stage(stage)
            common.log("CI 复现通过（stage 已校验；出包请用 python -m build release）")
            return 0

        if args.cmd == "all":
            stage = assemble_mod.assemble(version, args.with_ids, args.without_ids)
            smoke.smoke(stage)
            regress_mod.regress(stage, "base", gpu=False, only=[])
            verify.check_stage(stage)
            common.log(f"全部完成（stage 已校验；出包请用 python -m build release）: {stage}")
            return 0

        if args.cmd == "release":
            selected = assemble_mod.select_components(args.with_ids, args.without_ids)
            fetch.fetch_all(selected, force=args.force)
            stage = assemble_mod.assemble(version, args.with_ids, args.without_ids)
            smoke.smoke(stage)
            verify.check_stage(stage)
            names = args.name or common.pack_names()
            if not names:
                common.fail("manifests/packs/ 下没有档位包清单")
            out_dir = Path(args.out_dir) if args.out_dir else common.OUT_DIR
            code = _run_packs(names, version, out_dir, args)
            if code:
                return code
            archives = sorted(out_dir.glob(f"*-{version}-windows-x64*"))
            for archive in archives:
                if archive.suffix in {".7z", ".zip"}:
                    verify.check_full_pack_archive(archive)
                    common.log(f"发布资产就绪: {archive}")
            common.log("release 完成：归档已生成并校验，可以上传了")
            return 0
    except common.BuildError as exc:
        print(f"[build] 失败: {exc}", file=sys.stderr, flush=True)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
