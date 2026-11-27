#!/usr/bin/env python3
"""Run repeated zero-cost trial matches and keep one dataset directory per game."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
from rapidocr_onnxruntime import RapidOCR

import analyze_battle_screen as vision
from autoplay_agent import Agent, Device


HERE = Path(__file__).resolve().parent
TRAINING_ROOT = HERE / "training_runs"
START_TRIAL = (372, 1193)
EXIT_RESULT = (360, 1125)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def start_visual_monitors(mode: str, density: str = "compact"):
    """启动独立可视化进程；它们只读 latest_state.json，不参与训练决策。"""
    if mode == "none":
        return []
    monitor = HERE / "visual_monitor.py"
    processes = []
    if mode in ("dashboard", "both"):
        processes.append(subprocess.Popen([sys.executable, str(monitor), "--dashboard", "--density", density],
                                          cwd=str(HERE)))
    if mode in ("overlay", "both"):
        processes.append(subprocess.Popen([sys.executable, str(monitor), "--overlay", "--density", density],
                                          cwd=str(HERE), creationflags=NO_WINDOW))
    return processes


def stop_visual_monitors(processes):
    for process in processes:
        try:
            if process.poll() is None:
                process.terminate()
        except Exception:
            pass


def page_text(ocr: RapidOCR, image) -> str:
    result, _ = ocr(np.asarray(image.convert("RGB")))
    return " | ".join(str(row[1]) for row in (result or []))


def tap_reward_button(device: Device, image, verify: bool = True) -> str:
    """点击当前页面识别出的领取奖励按钮，并返回按钮类型。"""
    kind, points = Agent.reward_button_points(image)
    if "\u672a\u77e5" in kind:
        print(json.dumps({"event": "reward_button_not_found", "kind": kind},
                          ensure_ascii=False))
        return kind
    before = image
    for index, point in enumerate(points):
        device.tap(*point)
        print(json.dumps({"event": "reward_button_tap", "kind": kind,
                          "point": point, "candidate": index}, ensure_ascii=False))
        if not verify:
            return kind
        time.sleep(0.6)
        captured = safe_capture(device)
        if captured is None:
            return kind
        if _frame_diff(before, captured[0]) > 6.0:   # advanced past the reward page
            return kind
        before = captured[0]                          # unchanged: try the next candidate point
    return kind


def _frame_diff(first, second) -> float:
    """Low-res luminance delta to tell whether a tap advanced the screen."""
    ga = np.asarray(first.convert("L").resize((36, 64)), dtype=np.float32)
    gb = np.asarray(second.convert("L").resize((36, 64)), dtype=np.float32)
    return float(np.mean(np.abs(ga - gb)))


def safe_capture(device: Device, attempts: int = 3):
    """Retry the entry-page screenshot so one transient ADB failure does not abort a batch."""
    for attempt in range(1, attempts + 1):
        try:
            return device.capture()
        except Exception as error:
            print(json.dumps({"event": "entry_capture_error", "attempt": attempt,
                              "error": str(error)[:200]}, ensure_ascii=False))
            if attempt < attempts:
                time.sleep(0.5 * attempt)
    return None


def enter_trial(device: Device, ocr: RapidOCR, timeout: float = 25.0) -> bool:
    deadline = time.time() + timeout
    last_text = ""
    while time.time() < deadline:
        captured = safe_capture(device)
        if captured is None:
            time.sleep(0.5)
            continue
        image, _ = captured
        try:
            text = page_text(ocr, image)
        except Exception as error:
            print(json.dumps({"event": "entry_ocr_error", "error": str(error)[:200]},
                             ensure_ascii=False))
            time.sleep(0.5)
            continue
        last_text = text
        if "\u56de\u5408" in text:
            return True
        if "\u5f00\u59cb\u5bf9\u5c40" in text:
            device.tap(*START_TRIAL)
            time.sleep(0.6)
            continue
        if any(word in text for word in ("\u5bf9\u5c40\u5931\u8d25", "\u5bf9\u5c40\u80dc\u5229",
                                         "\u8bd5\u73a9\u7ed3\u675f", "\u9886\u53d6\u5956\u52b1")):
            tap_reward_button(device, image)
            time.sleep(0.8)
            continue
        time.sleep(0.45)
    print(json.dumps({"event": "enter_trial_timeout", "ocr_text": last_text}, ensure_ascii=False))
    return False

def next_index() -> int:
    indexes = []
    for path in TRAINING_ROOT.glob("trial_*"):
        try:
            indexes.append(int(path.name.split("_")[-1]))
        except ValueError:
            pass
    return max(indexes, default=0) + 1


LOCK_PATH = TRAINING_ROOT / ".autotrain.lock"


def _pid_alive(pid: int) -> bool:
    """Win32 进程存活检查，零第三方依赖（本机 .venv 未安装 psutil）。"""
    import ctypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION,
                                                False, int(pid))
    if not handle:
        return False
    ctypes.windll.kernel32.CloseHandle(handle)
    return True


def acquire_lock() -> bool:
    """单实例保护：原子锁文件 + PID 存活校验。

    两个实例会竞争同一画面/同一 trial 编号/同一 summary 文件，导致动作互踩
    与统计覆盖。os.O_EXCL 创建锁文件是原子操作，即使两个进程几乎同时启动
    也只有一个能拿到锁（进程列表扫描存在毫秒级竞态，不可靠）。进程被强杀时
    锁文件残留，靠 PID 存活校验自动清理。多模拟器场景需显式设置
    MUMU_ALLOW_MULTI=1 绕过。
    """
    import os

    if os.environ.get("MUMU_ALLOW_MULTI") == "1":
        return True
    TRAINING_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        pass
    try:
        owner = int(LOCK_PATH.read_text(encoding="utf-8").strip())
    except Exception:
        owner = -1
    if owner > 0 and _pid_alive(owner):
        return False                  # 锁持有者仍存活
    try:
        LOCK_PATH.unlink()            # 孤儿锁（持有者已死）：清除后重试一次
        return acquire_lock()
    except Exception:
        return False


def release_lock() -> None:
    try:
        LOCK_PATH.unlink()
    except Exception:
        pass


def load_prior_session(output: Path) -> dict | None:
    """续跑：载入既有 training_summary.json 的 games，避免重启后覆盖历史记录。

    每局 flush() 是全量写 session["games"]；若无继承，重启会从空 session
    开始，第一次 flush 就丢掉之前所有局。"""
    try:
        data = json.loads(output.read_text(encoding="utf-8"))
        if isinstance(data.get("games"), list):
            return data
    except Exception:
        pass
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--games", type=int, default=10000,
                        help="连续训练局数（默认 10000，可用 --games 临时覆盖）")
    parser.add_argument("--seconds-per-game", type=int, default=300)
    parser.add_argument("--start-index", type=int)
    parser.add_argument("--max-consecutive-failures", type=int, default=6,
                        help="连续失败到此数则中止整晚批跑（默认 6）")
    parser.add_argument("--visual-mode", choices=("both", "dashboard", "overlay", "none"),
                        default="both", help="可视化输出，默认同时启动控制台和叠加层")
    parser.add_argument("--visual-density", choices=("compact", "full"), default="compact",
                        help="叠加层密度；compact 减少遮挡，full 显示全部识别标签")
    args = parser.parse_args()

    if not acquire_lock():
        print(json.dumps({"event": "already_running",
                          "hint": "另一个 autotrain.py 持有锁（training_runs/.autotrain.lock）；"
                                  "同一模拟器上多实例会互相干扰，本进程退出。"},
                         ensure_ascii=False))
        return

    visual_processes = start_visual_monitors(args.visual_mode, args.visual_density)

    TRAINING_ROOT.mkdir(parents=True, exist_ok=True)
    device = Device()
    ocr = vision.get_engine()  # 与 Agent 共享同一 OCR 单例
    start_index = args.start_index or next_index()
    output = TRAINING_ROOT / "training_summary.json"
    session = load_prior_session(output) or {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "requested_games": args.games,
        "games": [],
    }
    session.setdefault("games", [])
    session["resumed_at"] = datetime.now().isoformat(timespec="seconds")

    def flush() -> None:
        session["wins"] = sum(g.get("outcome") == "WIN" for g in session["games"])
        session["losses"] = sum(g.get("outcome") == "LOSS" for g in session["games"])
        session["draws"] = sum(g.get("outcome") == "DRAW" for g in session["games"])
        decided = session["wins"] + session["losses"] + session["draws"]
        session["win_rate"] = round(session["wins"] / decided, 4) if decided else 0.0
        output.write_text(json.dumps(session, ensure_ascii=False, indent=2), encoding="utf-8")

    consecutive_failures = 0
    try:
      for offset in range(args.games):
        trial_no = start_index + offset
        run_dir = TRAINING_ROOT / f"trial_{trial_no:03d}"
        run_dir.mkdir(parents=True, exist_ok=True)

        if not enter_trial(device, ocr):
            session["games"].append({"trial": trial_no, "outcome": "START_TIMEOUT"})
            consecutive_failures += 1
            flush()
            captured = safe_capture(device)
            if captured is not None:
                tap_reward_button(device, captured[0])
            else:
                device.tap(*EXIT_RESULT)
            time.sleep(0.8)
            device.tap(*START_TRIAL)
            time.sleep(0.8)
            if consecutive_failures >= args.max_consecutive_failures:
                session["aborted"] = "too_many_consecutive_failures"
                break
            continue

        outcome, game_over = "UNKNOWN", False
        try:
            agent = Agent(run_dir)
            agent.log("trial_started", trial=trial_no, strategy_version=agent.strategy_version)
            agent.run(args.seconds_per_game)
            game_over = agent.game_over
            outcome = agent.outcome or ("TIMEOUT" if not agent.game_over else "UNKNOWN")
            session["games"].append({
                "trial": trial_no,
                "strategy_version": agent.strategy_version,
                "outcome": outcome,
                "match_score": agent.match_score,
                "reward_multiplier": agent.reward_multiplier,
                "captures": len(agent.capture_times),
                "selected_rounds": sorted(agent.selected_rounds),
                "ended_rounds": sorted(agent.ended_rounds),
            })
        except Exception as error:                     # 单局崩溃不拖垮整晚
            session["games"].append({"trial": trial_no, "outcome": "CRASH",
                                     "error": str(error)})

        flush()

        if outcome in ("WIN", "LOSS", "DRAW") and game_over:
            consecutive_failures = 0
        else:
            consecutive_failures += 1
            if consecutive_failures >= args.max_consecutive_failures:
                session["aborted"] = "too_many_consecutive_failures"
                break

        if game_over:
            # agent 已在 GAME_OVER/FINAL_READY 领过奖，这里不再重复点击，
            # 交给下一局 enter_trial 兜底翻页，避免在已翻页的主页误点。
            time.sleep(0.8)
        else:
            captured = safe_capture(device)             # 超时/崩溃局：agent 没领，兜底领一次
            if captured is not None:
                tap_reward_button(device, captured[0])
            else:
                device.tap(*EXIT_RESULT)
            time.sleep(0.8)
    finally:
      stop_visual_monitors(visual_processes)
      release_lock()

    session["finished_at"] = datetime.now().isoformat(timespec="seconds")
    flush()   # 统一口径：wins/losses/draws/win_rate 一次算齐并落盘
    print(json.dumps(session, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
