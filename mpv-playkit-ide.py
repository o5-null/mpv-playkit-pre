"""mpv-playkit 构建助手的前端小工具（由 mpv-playkit-build.bat 调用）。

    python mpv-playkit-ide.py list [--pack NAME]

输出制表符分隔的 `<锁键>\t<版本>\t<说明>`，每行一个组件；版本取
sources.lock.json。bat 只负责对齐排版，格式别改。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCK = ROOT / "sources.lock.json"


def load_components(lock: Path) -> dict:
    data = json.loads(lock.read_text(encoding="utf-8"))
    components = data.get("components", data)
    return {k: v for k, v in components.items() if isinstance(v, dict)}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("cmd", nargs="?", default="list")
    parser.add_argument("--pack", default="")
    args = parser.parse_args(argv)

    if args.cmd != "list":
        print(f"[x] 未知子命令: {args.cmd}", file=sys.stderr)
        return 2
    if not LOCK.is_file():
        print(f"[x] 找不到 {LOCK}", file=sys.stderr)
        return 1

    for key, entry in load_components(LOCK).items():
        note = "档位包 " + key.split("/", 1)[0] if "/" in key else ""
        if args.pack and note != "档位包 " + args.pack:
            continue
        version = entry.get("version") or ("最新内容" if entry.get("track") else "?")
        print(f"{key}\t{version}\t{note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
