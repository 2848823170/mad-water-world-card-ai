#!/usr/bin/env python3
"""MuMu ADB 快速截屏：二进制直出 PNG，支持连续抓图。"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import datetime
from pathlib import Path


ADB = Path(r"C:\Program Files\Netease\MuMu\nx_main\adb.exe")
MANAGER = Path(r"C:\Program Files\Netease\MuMu\nx_main\MuMuManager.exe")
DEFAULT_OUT = Path(__file__).resolve().parent / "adb_screenshots"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def command(args: list[str], timeout: float = 12) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, timeout=timeout,
                          creationflags=NO_WINDOW)


def find_serial(vm: int) -> str:
    result = command([str(MANAGER), "info", "-v", str(vm)])
    info = json.loads(result.stdout.decode("utf-8", "replace"))
    host = info.get("adb_host_ip", "127.0.0.1")
    port = info.get("adb_port")
    if not port:
        raise RuntimeError(f"实例 {vm} 没有返回 ADB 端口")
    return f"{host}:{port}"


def prepare(serial: str) -> None:
    command([str(ADB), "start-server"])
    result = command([str(ADB), "connect", serial])
    state = command([str(ADB), "-s", serial, "get-state"])
    if state.returncode or state.stdout.strip() != b"device":
        detail = (result.stdout + result.stderr + state.stdout + state.stderr).decode("utf-8", "replace")
        raise RuntimeError("ADB 连接未就绪。请先在 MuMu 设置中开启 ADB 调试。\n" + detail.strip())


def screenshot(serial: str, output: Path) -> int:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as file:
        proc = subprocess.run(
            [str(ADB), "-s", serial, "exec-out", "screencap", "-p"],
            stdout=file,
            stderr=subprocess.PIPE,
            timeout=15,
            creationflags=NO_WINDOW,
        )
    size = output.stat().st_size
    with output.open("rb") as file:
        signature = file.read(8)
    if proc.returncode or signature != b"\x89PNG\r\n\x1a\n":
        output.unlink(missing_ok=True)
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError("截屏结果不是完整 PNG：" + detail)
    return size


def main() -> None:
    parser = argparse.ArgumentParser(description="MuMu ADB 快速截屏")
    parser.add_argument("--vm", type=int, default=1, help="MuMu 实例编号")
    parser.add_argument("--serial", help="直接指定 ADB 地址，例如 127.0.0.1:16416")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="输出目录")
    parser.add_argument("--count", type=int, default=1, help="截图数量")
    parser.add_argument("--interval", type=float, default=0.5, help="连续截图间隔秒数")
    args = parser.parse_args()

    if not ADB.exists():
        raise SystemExit(f"未找到 {ADB}")
    serial = args.serial or find_serial(args.vm)
    prepare(serial)
    count = max(1, args.count)
    started = time.perf_counter()
    for index in range(count):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        path = args.out.resolve() / f"screen_{stamp}.png"
        size = screenshot(serial, path)
        print(f"[{index + 1}/{count}] {path}  {size} bytes")
        if index + 1 < count:
            time.sleep(max(0.0, args.interval))
    elapsed = time.perf_counter() - started
    print(f"完成：{count} 张，耗时 {elapsed:.2f} 秒")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise SystemExit(str(exc))
