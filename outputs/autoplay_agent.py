#!/usr/bin/env python3
"""试玩局自动采集/调试代理：识别状态、选择卡牌、出牌、验证并记录经验。"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import subprocess
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from rapidocr_onnxruntime import RapidOCR

import analyze_battle_screen as vision
from visualization_state import StateStore

# 可选探针（为离线规则反推刷场景）。删除 probe.py 即彻底关闭，无需改本文件。
try:
    import probe
except Exception:
    probe = None


HERE = Path(__file__).resolve().parent
ADB = Path(r"C:\Program Files\Netease\MuMu\nx_main\adb.exe")
MUMU_MANAGER = Path(r"C:\Program Files\Netease\MuMu\nx_main\MuMuManager.exe")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CHOICE_CARD_BOXES = [(76, 555, 206, 736), (296, 555, 426, 736), (516, 555, 646, 736)]
CHOICE_BUTTONS = [(140, 870), (360, 870), (580, 870)]
END_ROUND = (646, 1190)
STRATEGY_VERSION = "v8.7_calibrated_final_turn_search_20260824"
THREE_ZERO_REWARD = 2.0
BATTLE_STABLE_FRAMES = 3  # 出牌/快照前要求的连续同帧数（越大越能避开特效动画中途读数）
FREEZE_STALL_SECONDS = 12.0  # 画面完全冻结超过此秒数 → 疑似断网卡死（无需图标/关键词的兜底）
ACTION_STALL_SECONDS = 5.0   # 出牌后语义状态不推进但画面持续变化，优先按动图卡死处理
ACTION_STALL_MOTION_FRAMES = 6
DRAW_SELECT_DELAY = 0.6      # 抽卡前停顿：先把3张候选推给叠加层渲染，再落选，避免选择框一闪而过

# P0 修复：v1.1 估值表列名带后缀（风栖港≥3 / 哨塔首 / 山景城锚），
# 而 OCR 出来的战场名不带后缀，导致这三个战场在规划时永远回退到裸基础战力。
KNOWN_FIELDS = ("堡垒", "要塞", "水之都", "铁锈湾", "太阳岛", "营地",
                "风栖港", "哨塔", "山景城")
FIELD_COLUMN_ALIASES = {"风栖港": "风栖港≥3", "哨塔": "哨塔首", "山景城": "山景城锚"}


class Device:
    """MuMu ADB transport with automatic instance discovery and reconnect."""

    def __init__(self, serial: str | None = None, vm: int | None = None):
        self.serial = serial or os.environ.get("MUMU_SERIAL") or ""
        raw_vm = os.environ.get("MUMU_VM")
        self.vm = vm if vm is not None else (int(raw_vm) if raw_vm and raw_vm.isdigit() else None)

    @staticmethod
    def _host_command(args: list[str], timeout: float = 8) -> subprocess.CompletedProcess:
        if not ADB.exists():
            raise RuntimeError(f"ADB executable not found: {ADB}")
        return subprocess.run([str(ADB), *args], capture_output=True, timeout=timeout,
                              creationflags=NO_WINDOW)

    def _manager_serials(self) -> list[str]:
        if not MUMU_MANAGER.exists():
            return []
        # Instance 1 is MuMu's usual first playable VM.  If no explicit VM was
        # configured, scan the small local index range and retain only running
        # Android instances that publish an ADB port.
        indexes = [self.vm] if self.vm is not None else [1, 0, *range(2, 10)]
        serials: list[str] = []
        for index in indexes:
            try:
                proc = subprocess.run([str(MUMU_MANAGER), "info", "-v", str(index)],
                                      capture_output=True, timeout=4,
                                      creationflags=NO_WINDOW)
                info = json.loads(proc.stdout.decode("utf-8", "replace"))
                port = info.get("adb_port")
                if port and info.get("is_android_started", True):
                    serials.append(f"{info.get('adb_host_ip') or '127.0.0.1'}:{port}")
                    if self.vm is None:
                        break
            except Exception:
                continue
        return serials

    def _attached_serials(self) -> list[str]:
        try:
            proc = self._host_command(["devices"])
            lines = proc.stdout.decode("utf-8", "replace").splitlines()[1:]
            return [line.split()[0] for line in lines
                    if len(line.split()) >= 2 and line.split()[1] == "device"]
        except Exception:
            return []

    def _ready(self, serial: str) -> bool:
        try:
            proc = self._host_command(["-s", serial, "get-state"], timeout=5)
            return proc.returncode == 0 and proc.stdout.strip() == b"device"
        except Exception:
            return False

    def ensure_connected(self, force: bool = False) -> str:
        if self.serial and not force and self._ready(self.serial):
            return self.serial
        self._host_command(["start-server"])
        candidates: list[str] = []
        for candidate in ([self.serial] if self.serial else []) + self._manager_serials() + self._attached_serials():
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        errors = []
        for candidate in candidates:
            try:
                # TCP serials disappear from `adb devices` after an ADB server
                # restart.  Reconnect them explicitly before checking state.
                if ":" in candidate:
                    proc = self._host_command(["connect", candidate], timeout=8)
                    if proc.returncode:
                        errors.append(proc.stderr.decode("utf-8", "replace").strip())
                if self._ready(candidate):
                    self.serial = candidate
                    return candidate
            except Exception as error:
                errors.append(str(error))
        detail = "; ".join(x for x in errors if x)[:300]
        raise RuntimeError("MuMu ADB device is not ready" + (f": {detail}" if detail else ""))

    def _device_command(self, args: list[str], timeout: float) -> subprocess.CompletedProcess:
        serial = self.ensure_connected()
        proc = self._host_command(["-s", serial, *args], timeout=timeout)
        if proc.returncode == 0:
            return proc
        # Covers `device not found`, offline transports and an ADB server
        # restart during a long training session.
        serial = self.ensure_connected(force=True)
        return self._host_command(["-s", serial, *args], timeout=timeout)

    def capture(self) -> tuple[Image.Image, float]:
        started = time.perf_counter()
        proc = self._device_command(["exec-out", "screencap", "-p"], timeout=12)
        if proc.returncode == 0 and not proc.stdout.startswith(b"\x89PNG"):
            # A transport can return an empty frame while still reporting exit
            # code zero.  Refresh discovery once before surfacing the error.
            self.ensure_connected(force=True)
            proc = self._device_command(["exec-out", "screencap", "-p"], timeout=12)
        if proc.returncode or not proc.stdout.startswith(b"\x89PNG"):
            detail = (proc.stderr or proc.stdout[:200]).decode("utf-8", "replace")
            raise RuntimeError(detail or "ADB screenshot returned no PNG data")
        image = Image.open(io.BytesIO(proc.stdout)).convert("RGB")
        return image, time.perf_counter() - started

    def tap(self, x: int, y: int) -> bool:
        try:
            proc = self._device_command(["shell", "input", "tap", str(x), str(y)], timeout=8)
            return proc.returncode == 0
        except Exception:                      # 网络/ADB 抖动不应中断整局
            return False

    def drag(self, start: tuple[int, int], end: tuple[int, int], duration_ms: int = 600) -> bool:
        try:
            proc = self._device_command(["shell", "input", "swipe",
                                         str(start[0]), str(start[1]), str(end[0]), str(end[1]),
                                         str(duration_ms)], timeout=8)
            return proc.returncode == 0
        except Exception:
            return False


class Agent:
    def __init__(self, run_dir: Path):
        self.device = Device()
        self.ocr = vision.get_engine()  # 复用单例，避免每帧重建 OCR 引擎
        self.library = vision.load_card_library()
        self.database = json.loads((HERE / "cards_merged.json").read_text(encoding="utf-8"))
        self.cards = {card["name"]: card for card in self.database}
        strategy = json.loads((HERE / "strategy_v1_1_machine.json").read_text(encoding="utf-8"))
        self.lookup = self._build_lookup(strategy["card_field_lookup"])
        calibration_path = HERE / "strategy_calibration_v86.json"
        try:
            self.calibration = json.loads(calibration_path.read_text(encoding="utf-8"))
        except Exception:
            self.calibration = None
        self.run_dir = run_dir
        self.shot_dir = run_dir / "screenshots"
        self.shot_dir.mkdir(parents=True, exist_ok=True)
        self.events_file = run_dir / "events.jsonl"
        # 可视化总线与本次对局目录解耦，多个观察窗口始终读取同一份最新状态。
        self.visual_state = StateStore(HERE / "visualization", STRATEGY_VERSION)
        self.ended_rounds: set[int] = set()
        self.selected_rounds: set[int] = set()
        self.snapshotted_rounds: set[int] = set()  # 被动观测：每回合只快照一次
        self.last_state = ""
        self.last_round: int | None = None
        self.last_hash = ""
        self.last_small_frame: np.ndarray | None = None
        self.stable_count = 0
        self.stable_logged_key: tuple[str, int | None] | None = None
        self.frozen_since = time.time()   # 断网卡死兜底：画面冻结起始时刻
        self.frozen_logged = False
        self.frozen_motion_frames = 0
        self.offline_votes = deque(maxlen=4)
        self.offline_logged = False
        self.capture_times: list[float] = []
        self.failed_actions: set[tuple[int, str, int]] = set()
        self.blocked_fields: set[tuple[int, int]] = set()
        self.replan_rounds: set[int] = set()
        self.action_attempts: dict[tuple[int, str, int], int] = {}
        self.final_clicked = False
        self.final_click_attempts = 0
        self.last_final_click_at = 0.0
        self.game_over = False
        self.outcome: str | None = None
        self.match_score: str | None = None
        self.reward_multiplier: float = 0.0
        self.settlement_screenshot: str | None = None
        self.last_candidates: list[dict] = []
        self.last_planner_ms: float = 0.0
        self.last_calibration_override = False
        self.played_persistent_count = 0
        self.strategy_version = STRATEGY_VERSION

    @staticmethod
    def _normalize_card(name: str) -> str:
        return re.sub(r"[（(].*?[）)]", "", name).strip()

    def _build_lookup(self, rows: list[dict]) -> dict:
        result = {}
        for row in rows:
            name = self._normalize_card(row.get("卡名", ""))
            result[name] = row
        return result

    @staticmethod
    def image_hash(image: Image.Image) -> str:
        small = np.asarray(image.convert("L").resize((18, 32)), dtype=np.int16)
        return __import__("hashlib").sha1(small.tobytes()).hexdigest()[:12]

    def frame_delta(self, image: Image.Image) -> float:
        """Low-resolution luminance delta; tolerates harmless ADB capture noise."""
        small = np.asarray(image.convert("L").resize((36, 64)), dtype=np.float32)
        previous = self.last_small_frame
        self.last_small_frame = small
        if previous is None:
            return 0.0
        return float(np.mean(np.abs(small - previous)))

    def observe_progress(self, state: str, round_no: int | None, digest: str,
                         visual_delta: float | None = None) -> tuple[float, int]:
        """Track semantic progress separately from pixel animation.

        A dead-fish animation changes pixels without advancing the round or
        screen state.  The timer therefore resets only on semantic progress;
        pixel changes are counted as motion evidence instead of resetting it.
        """
        now = time.time()
        if not self.last_state or state != self.last_state or round_no != self.last_round:
            self.frozen_since = now
            self.frozen_logged = False
            self.frozen_motion_frames = 0
        elif ((visual_delta is not None and visual_delta > 1.5) or
              (visual_delta is None and digest != self.last_hash)):
            self.frozen_motion_frames += 1
        return now - self.frozen_since, self.frozen_motion_frames

    def log(self, event: str, **data) -> None:
        record = {"time": datetime.now().isoformat(timespec="milliseconds"), "event": event, **data}
        with self.events_file.open("a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")
        try:
            self.visual_state.update(event, dict(record))
        except Exception:
            # 观测通道故障不应影响 ADB/策略主循环。
            pass
        print(json.dumps(record, ensure_ascii=False))

    def save_shot(self, image: Image.Image, label: str) -> Path:
        stamp = datetime.now().strftime("%H%M%S_%f")[:-3]
        path = self.shot_dir / f"{stamp}_{label}.png"
        image.save(path)
        return path

    def safe_capture(self, attempts: int = 3) -> tuple[Image.Image, float] | None:
        """带重试的截图；持续失败（网络/ADB 无响应）返回 None，让调用方丢弃动作并重来。"""
        for i in range(attempts):
            try:
                return self.device.capture()
            except Exception as error:
                self.log("capture_error", attempt=i + 1, error=str(error)[:200])
                time.sleep(0.5 * (i + 1))
        return None

    def read_round(self, image: Image.Image) -> tuple[int | None, int | None]:
        crop = image.crop(vision.ROUND_ROI)
        text = vision.direct_text(self.ocr, crop, [(240, 160), (300, 120)])
        return vision.parse_round_text(text)

    @staticmethod
    def blue_choice_buttons(image: Image.Image) -> int:
        bgr = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, np.array([95, 90, 120]), np.array([130, 255, 255]))
        roi = mask[800:930]
        contours, _ = cv2.findContours(roi, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        return sum(1 for c in contours if (lambda b: 90 < b[2] < 180 and 30 < b[3] < 80)(cv2.boundingRect(c)))

    @staticmethod
    def reward_button_points(image: Image.Image) -> tuple[str, tuple[tuple[int, int], ...]]:
        """识别试玩结束页和结算页的领取奖励按钮。"""
        arr = np.asarray(image.convert("RGB"))
        height, width = arr.shape[:2]
        sx, sy = width / 720.0, height / 1280.0
        hsv = cv2.cvtColor(arr, cv2.COLOR_RGB2HSV)

        def score(x1, y1, x2, y2, hue_low, hue_high):
            xa, xb = max(0, int(x1 * sx)), min(width, int(x2 * sx))
            ya, yb = max(0, int(y1 * sy)), min(height, int(y2 * sy))
            if xb <= xa or yb <= ya:
                return 0.0
            roi = hsv[ya:yb, xa:xb]
            mask = ((roi[:, :, 0] >= hue_low) & (roi[:, :, 0] <= hue_high) &
                    (roi[:, :, 1] >= 90) & (roi[:, :, 2] >= 100))
            return float(mask.mean())

        green = score(540, 1080, 720, 1260, 35, 90)
        blue = score(220, 1030, 500, 1200, 95, 135)
        if green >= max(0.035, blue * 1.15):
            return "试玩结束领取奖励", ((650, 1180), (620, 1180), (360, 1125))
        if blue >= 0.035:
            return "结算领取奖励", ((360, 1125), (360, 1160), (650, 1180))
        return "未知领取奖励", ((360, 1125), (650, 1180), (620, 1180))

    def classify(self, image: Image.Image) -> tuple[str, int | None]:
        offline_hit, offline_confidence = vision.is_offline(image)
        self.offline_votes.append(1 if offline_hit else 0)
        # The fish rotates quickly.  Require two hits in four captures rather
        # than one-frame confirmation, reducing accidental icon-like matches.
        if sum(self.offline_votes) >= 2:
            if not self.offline_logged:
                self.log("offline_icon_confirmed", confidence=round(offline_confidence, 4),
                         votes=list(self.offline_votes))
                self.offline_logged = True
            return "STALLED", None
        if sum(self.offline_votes) == 0:
            self.offline_logged = False
        current, maximum = self.read_round(image)
        if current is not None:
            if maximum is not None and current >= maximum:
                # The final button has outlined text that the direct recognizer
                # sometimes reads as 越玩. Full-page detection reliably returns
                # 试玩结束 and is only needed after the first round-6 tap.
                button_text = ""
                if current in self.ended_rounds:
                    result, _ = self.ocr(np.asarray(image.convert("RGB")))
                    button_text = " ".join(str(line[1]) for line in (result or []))
                if ("\u9886\u53d6\u5956\u52b1" in button_text or
                        "\u8bf7\u73a9\u7ed3\u675f" in button_text):
                    return "FINAL_READY", current
                button_kind, _ = self.reward_button_points(image)
                if "\u672a\u77e5" not in button_kind:
                    return "FINAL_READY", current
            if self.blue_choice_buttons(image) >= 3:
                return "DRAW_CHOICE", current
            # 回合横幅会显著压暗画面，且中上部出现大块高饱和蓝色。
            arr = np.asarray(image)
            hsv = cv2.cvtColor(arr, cv2.COLOR_RGB2HSV)
            banner_blue = ((hsv[95:230, :, 0] > 95) & (hsv[95:230, :, 0] < 130) &
                           (hsv[95:230, :, 1] > 100)).mean()
            if banner_blue > 0.28:
                return "ROUND_TRANSITION", current
            return "BATTLE", current
        # Full-page OCR is only used off the battle screen, so normal polling
        # stays fast while result pages can still be learned automatically.
        # The result banner is a narrow, high-contrast strip; focused OCR is
        # substantially more reliable than asking RapidOCR to read the whole
        # dimmed result page (which once returned only a stray digit).
        try:
            banner_text = vision.direct_text(
                self.ocr, image.crop((0, 80, 720, 260)),
                [(720, 270), (960, 360)])
            score_text = vision.direct_text(
                self.ocr, image.crop((100, 220, 620, 360)),
                [(720, 190), (960, 260)])
        except Exception:
            banner_text, score_text = "", ""
        result, _ = self.ocr(np.asarray(image.convert("RGB")))
        text = " ".join((banner_text, score_text,
                         " ".join(str(line[1]) for line in (result or []))))
        result_banner = any(word in text for word in (
            "\u80dc\u5229", "\u5931\u8d25", "\u83b7\u80dc", "\u7ed3\u7b97",
            "\u518d\u6765\u4e00\u6b21", "\u5bf9\u5c40\u7ed3\u675f", "\u6bd4\u5206"))
        if "\u9886\u53d6\u5956\u52b1" in text and not result_banner:
            return "FINAL_READY", None
        # “试玩”也会出现在主世界/试玩入口页面，不应单独作为结算判据。
        # 只有明确的胜负或结算文案才进入 GAME_OVER。
        if any(word in text for word in (
                "\u80dc\u5229", "\u5931\u8d25", "\u83b7\u80dc", "\u7ed3\u7b97",
                "\u518d\u6765\u4e00\u6b21", "\u5bf9\u5c40\u7ed3\u675f", "\u6bd4\u5206")):
            return "GAME_OVER", None
        return "NON_BATTLE", None

    def result_text(self, image: Image.Image) -> str:
        result, _ = self.ocr(np.asarray(image.convert("RGB")))
        focused = []
        for box, sizes in (((0, 80, 720, 260), [(720, 270), (960, 360)]),
                           ((100, 220, 620, 360), [(720, 190), (960, 260)])):
            try:
                focused.append(vision.direct_text(self.ocr, image.crop(box), sizes))
            except Exception:
                pass
        return " | ".join(focused + [str(line[1]) for line in (result or [])])

    @staticmethod
    def parse_match_score(text: str) -> str | None:
        match = re.search(r"(?:\u6bd4\u5206)?\s*(\d)\s*[:\uff1a]\s*(\d)", text)
        return f"{match.group(1)}:{match.group(2)}" if match else None

    def offered_cards(self, image: Image.Image) -> list[dict]:
        offered = []
        for index, box in enumerate(CHOICE_CARD_BOXES):
            matched, score, gap = vision.match_card(image.crop(box), self.library)
            offered.append({
                "index": index,
                "name": matched.get("name") if matched else None,
                "energy": int(matched.get("energy")) if matched and str(matched.get("energy", "")).isdigit() else 99,
                "match_score": round(score, 4) if score is not None else None,
                "match_gap": round(gap, 4) if gap is not None else None,
            })
        return offered

    def choose_draw(self, offered: list[dict], round_no: int) -> dict:
        if probe is not None and probe.enabled():            # 探针钩子（删 probe.py 即失效）
            forced = probe.choose_draw(offered, round_no, self)
            if forced is not None:
                return forced

        def score(card: dict) -> float:
            energy = int(card.get("energy") or 99)
            name = card.get("name") or ""
            value = 0.0
            # A draw is a resource for all later turns, not just an immediate
            # play. Prefer cards that fit the current curve while retaining
            # useful power for the final two turns.
            if energy == round_no:
                value += 6.0
            elif energy < round_no:
                value += 3.0
            elif energy == round_no + 1:
                value += 1.0
            else:
                value -= 3.5 * (energy - round_no - 1)
            value += max(0, 4 - min(4, energy)) * 0.45
            row = self.cards.get(name, {})
            base = int(row.get("power") or 0)
            value += min(4.0, base * 0.35)
            effect_bonus = {
                "???": 4.5, "????": 4.2, "????": 3.8,
                "???": 3.6, "????": 3.4, "????": 3.0,
                "??": 2.5, "????": 2.0, "???": 1.8,
                "????": 1.7, "????": 1.6, "????": 1.5,
                "???": 1.4, "????": 1.4, "???": 1.4,
                "????": 1.2, "????": 1.0, "??": 1.0,
            }
            value += effect_bonus.get(name, 0.0)
            if energy >= 90:
                value -= 20.0
            return value
        return max(offered, key=score)

    @staticmethod
    def parse_value(raw: str) -> int:
        match = re.search(r"\d+", str(raw))
        return int(match.group()) if match else 0

    def _canonical_field(self, ocr_name: str) -> str | None:
        text = re.sub(r"\s+", "", ocr_name or "")
        if not text:
            return None
        for field in KNOWN_FIELDS:            # 子串双向匹配，吸收 OCR 截断/多字
            if field in text or text in field:
                return field
        best = max(KNOWN_FIELDS, key=lambda field: len(set(field) & set(text)))
        return best if set(best) & set(text) else None

    def field_value(self, card_name: str, field_name: str) -> int:
        row = self.lookup.get(card_name, {})
        base = self.cards.get(card_name, {}).get("power", 0)
        field = self._canonical_field(field_name)
        if field is None:
            self.log("lookup_miss", field_name=field_name, card=card_name)
            return self.parse_value(base)
        column = FIELD_COLUMN_ALIASES.get(field, field)
        return self.parse_value(row.get(column, base))

    @staticmethod
    def exact_spend_cards(hand: list[dict], energy: int) -> tuple[list[dict], int]:
        """Keep cards that occur in at least one maximum-energy subset.

        This is recomputed after every verified play.  It converts the v1.1
        'spend energy exactly' rule into a hard planning constraint instead of
        the old +5 soft bonus that lost 1-2 energy in trials 3 and 4.
        """
        plans: list[tuple[int, tuple[int, ...]]] = [(0, ())]
        for pos, card in enumerate(hand):
            cost = int(card.get("energy") or 99)
            plans += [(spent + cost, indexes + (pos,))
                      for spent, indexes in list(plans) if spent + cost <= energy]
        best_spend = max((spent for spent, _ in plans), default=0)
        allowed_positions = {
            pos for spent, indexes in plans if spent == best_spend for pos in indexes
        }
        return [card for pos, card in enumerate(hand) if pos in allowed_positions], best_spend

    def estimate_delta(self, card: dict, field: dict, state: dict) -> int:
        name = card["name"]
        value = self.field_value(name, field["name"])
        own_power = int(field.get("lower_power") or 0)
        enemy_power = int(field.get("upper_power") or 0)
        count = int(field.get("friendly_card_count") or 0)
        # 本场敌方卡（供减益类卡估值；估值表只含“我方战力”，不含削敌）。
        field_index = int(field.get("index") or 0)
        enemy_here = [c for c in state.get("opponent_board_cards", [])
                      if int(c.get("battlefield") or 0) == field_index]
        enemy_powers = [int(c.get("power") or 0) for c in enemy_here]
        if name == "戴安娜":
            # Doubling the current displayed field total is itself the delta.
            value = max(value, own_power)
        elif name == "铁腿红魔":
            # Clearing the field changes the margin by all visible enemy power.
            value = max(value, enemy_power + 1)
        elif name == "巨石绿魔" and count + 1 < 2:
            # The +3 condition is not active when it would be the first card.
            value = min(value, 4)
        elif name == "蜜雪儿" and own_power < enemy_power:
            value = max(value, 9)
        elif name == "不死州长":
            remaining_hand = max(0, len(state.get("hand_cards", [])) - 1)
            value = 7 + 2 * remaining_hand
        # v8.4(F2)：增益/减益卡对“他牌”的边际贡献。估值表只算卡自身，这些卡因此被系统性
        # 低估；加友/削敌都直接改变本场差值(我方-敌方)，与自身价值相加。
        elif name == "喷火莉莉":
            value += count                       # 本场己方全体+1：已在场每张友军各 +1
        elif name == "骑士瑞文":
            value += len(enemy_here)             # 本场敌方全体-1：敌每张 -1 → 差值 +1/张
        elif name == "米娅":
            value += 3 if enemy_here else 0      # 本场随机敌 -3
        elif name == "小丑杰克":
            value += (max(enemy_powers) // 2 if enemy_powers else 0)  # 敌最高战力减半
        elif name == "大嘴山姆":
            # The card itself is a persistent card, so it also contributes to
            # the count.  The old estimate used ``count`` and missed the first
            # +2, which made Sam systematically lose to cheaper flips.
            value += 2 * (count + 1)              # 所在战场[持续]+2（按落牌后友军数）
        elif name == "小布":
            # 小布 scales with the number of friendly cards in this lane,
            # including itself.  The lookup table is a four-card upper bound;
            # use the live count whenever it is lower.
            value = min(value, 2 + count + 1)
        elif name == "警员鲍勃":
            # Bob is +3 when he is the first friendly card in a lane.
            if count == 0:
                value = max(value, 5)
            else:
                value = min(value, max(2, value - 3))
        elif name == "骑士瑞文":
            # Every enemy card loses one.  The contribution is already added
            # above; keep a minimum for OCR cases where enemy cards are not
            # individually detected but the displayed enemy total is known.
            value = max(value, 3 + len(enemy_here), 3 + min(enemy_power, 3))
        elif name == "海森堡":
            # Persistent +1 at each round end.  Give the remaining rounds a
            # bounded present-value bonus; on the final playable round there
            # is no future tick.
            remaining_rounds = max(0, 5 - int(state.get("round", 0) or 0))
            value += min(3, remaining_rounds)
        elif name == "小飞侠":
            # Locking the enemy out of this lane next round is worth more when
            # the lane is contested and when another round remains.
            remaining_rounds = max(0, 5 - int(state.get("round", 0) or 0))
            if remaining_rounds:
                value += 3 if enemy_here or enemy_power > own_power else 1
        elif name == "鬼火杰森":
            # Suppressing enemy reveal effects is a high-variance defensive
            # play.  Its value rises with visible enemy cards and remaining
            # rounds, but is capped so it cannot dominate a guaranteed flip.
            remaining_rounds = max(0, 5 - int(state.get("round", 0) or 0))
            value += min(6, 2 * len(enemy_here) + remaining_rounds)
        elif name == "雷教授":
            # Professor scales with friendly persistent cards across the board.
            persistent = int(state.get("friendly_persistent_count") or 0)
            value += min(10, 2 * (persistent + 1))
        elif name == "珍妮":
            # Extra draw is flexibility rather than immediate power.  Preserve
            # a small value so it can still be selected when it enables an
            # exact-spend sequence.
            value += 1
        elif name == "重炮琼斯":
            # Extra energy next round is useful before the final turn.
            if int(state.get("round", 0) or 0) < 5:
                value += 2
        elif name == "兰博":
            # Copying a reveal effect is uncertain; value it only when an
            # enemy reveal card is visible in this lane.
            if any(c.get("name") for c in enemy_here):
                value += 3
        return value

    @staticmethod
    def _project_margins(margins: list[float], field_index: int, delta: float) -> list[float]:
        projected = list(margins)
        pos = int(field_index) - 1
        if 0 <= pos < len(projected):
            projected[pos] += delta
        return projected

    @staticmethod
    def _lane_utility(margins: list[float], final_turn: bool) -> float:
        """Risk-adjusted value of a projected board.

        The two strongest lanes dominate because the match is won by taking
        two battlefields.  Small positive margins are discounted: visible
        opponent reveals and location effects commonly erase a one-to-three
        point lead before settlement.
        """
        ordered = sorted(margins, reverse=True)
        wins = sum(m > 0 for m in margins)
        top_two = ordered[:2]
        robust = sum(max(0.0, m - 3.0) for m in top_two)
        fragile = sum(1 for m in top_two if 0 < m < 4)
        deficit = sum(max(0.0, -m) for m in margins)
        value = 42.0 * wins + 2.4 * sum(top_two) + 3.0 * robust
        value -= 10.0 * fragile + 0.35 * deficit
        if final_turn:
            value += 95.0 if wins >= 2 else -95.0 * (2 - wins)
        return value

    def _best_followup_utility(self, state: dict, margins: list[float],
                               round_no: int, used_card: dict, energy_left: int) -> float:
        """Cheap two-ply lookahead bounded to the current hand.

        This is deliberately deterministic and bounded (at most hand × three
        fields); it stays well below the five-second turn budget while
        capturing the value of preserving a second playable card.
        """
        if energy_left <= 0:
            return self._lane_utility(margins, round_no >= 5)
        best = self._lane_utility(margins, round_no >= 5)
        for card in state.get("hand_cards", []):
            if card is used_card or not card.get("name"):
                continue
            cost = int(card.get("energy") or 99)
            if cost > energy_left:
                continue
            for field in state.get("battlefields", []):
                if int(field.get("index") or 0) > max(1, round_no):
                    continue
                value = self.estimate_delta(card, field, state)
                projected = self._project_margins(
                    margins, int(field.get("index") or 0), value)
                best = max(best, self._lane_utility(projected, round_no >= 5))
        return best

    def _calibrated_win_probability(self, margins: list[float], state: dict) -> float | None:
        """Estimate final-turn win probability from observed v8.6 outcomes.

        This is a regularized empirical prior, not a replacement for the
        deterministic board evaluator.  It is only used as a bounded tie-break
        on the real final playable turn, where hidden opponent reveals create
        the largest model error.
        """
        model = self.calibration
        if not model or len(margins) < 2:
            return None
        try:
            ordered = sorted((float(x) for x in margins), reverse=True)
            opponents = state.get("opponent_board_cards", []) or []
            raw = [
                float(sum(x > 0 for x in margins)),
                float(min(margins)),
                float(ordered[1]),
                float(sum(int(c.get("power") or 0) for c in opponents)),
                float(len(opponents)),
                float(state.get("energy") or 0),
            ]
            mean = model.get("mean", [0.0] * 6)
            scale = model.get("scale", [1.0] * 6)
            features = [1.0] + [
                (value - float(mean[i])) / max(1e-6, float(scale[i]))
                for i, value in enumerate(raw)
            ]
            weights = model.get("weights", [])
            if len(weights) != len(features):
                return None
            z = sum(float(a) * float(b) for a, b in zip(weights, features))
            return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))
        except Exception:
            return None

    def _apply_projection(self, state: dict, card: dict, field_index: int,
                          delta: float) -> dict:
        """Apply one deterministic action to a lightweight search state.

        This is intentionally a projection, not a replay of animation or OCR.
        It keeps the planner bounded while preserving the two pieces that drive
        subsequent choices: lane totals/counts and visible enemy threats.
        """
        child = dict(state)
        child["round"] = state.get("round", 0)
        child["hand_cards"] = [c for c in state.get("hand_cards", []) if c is not card]
        child["battlefields"] = [dict(f) for f in state.get("battlefields", [])]
        target = next((f for f in child["battlefields"]
                       if int(f.get("index") or 0) == int(field_index)), None)
        if target is not None:
            target["lower_power"] = int(target.get("lower_power") or 0) + int(delta)
            target["friendly_card_count"] = int(target.get("friendly_card_count") or 0) + 1
        enemies = [dict(c) for c in state.get("opponent_board_cards", [])]
        name = card.get("name")
        lane = [c for c in enemies if int(c.get("battlefield") or 0) == int(field_index)]
        if name == "铁腿红魔":
            enemies = [c for c in enemies if int(c.get("battlefield") or 0) != int(field_index)]
        elif name == "巫师老倪" and len(lane) > 2:
            keep = sorted(lane, key=lambda c: int(c.get("power") or 0), reverse=True)[:2]
            keep_ids = {id(c) for c in keep}
            enemies = [c for c in enemies
                       if int(c.get("battlefield") or 0) != int(field_index) or id(c) in keep_ids]
        elif name == "小丑杰克" and lane:
            strongest = max(lane, key=lambda c: int(c.get("power") or 0))
            strongest["power"] = int(strongest.get("power") or 0) // 2
        elif name == "骑士瑞文":
            for c in lane:
                c["power"] = max(0, int(c.get("power") or 0) - 1)
        elif name == "米娅" and lane:
            weakest = min(lane, key=lambda c: int(c.get("power") or 0))
            weakest["power"] = max(0, int(weakest.get("power") or 0) - 3)
        child["opponent_board_cards"] = enemies
        child["energy"] = max(0, int(state.get("energy") or 0) - int(card.get("energy") or 99))
        return child

    def _search_turn_plan(self, state: dict, round_no: int,
                          margins: list[float], energy: int,
                          max_nodes: int = 1200) -> tuple[float, tuple[dict, dict] | None, int]:
        """Enumerate all legal same-turn sequences, returning the first move.

        Energy is at most six and the hand is at most four cards, so exhaustive
        same-turn search is tiny in practice.  A node cap is retained as a
        guard against malformed OCR producing a huge hand.  This replaces the
        old single-follow-up approximation with an exact best sequence for the
        information currently visible on screen.
        """
        final_turn = round_no >= 5
        nodes = 0
        best_value = float("-inf")
        best_first = None
        def recurse(cur: dict, cur_margins: list[float], left: int,
                    first: tuple[dict, dict] | None) -> None:
            nonlocal nodes, best_value, best_first
            nodes += 1
            if nodes > max_nodes:
                return
            terminal = self._lane_utility(cur_margins, final_turn)
            wins = sum(1 for m in cur_margins if m > 0)
            # A sequence that spends all available energy is preferred, but a
            # forced pass remains valid when every remaining placement is bad.
            terminal += 2.0 * (energy - left)
            if final_turn and wins >= 2:
                terminal += 12.0 * sum(max(0.0, m - 3.0) for m in cur_margins)
            if terminal > best_value and first is not None:
                best_value, best_first = terminal, first
            for candidate in cur.get("hand_cards", []):
                cost = int(candidate.get("energy") or 99)
                if cost > left or not candidate.get("name"):
                    continue
                for field in cur.get("battlefields", []):
                    index = int(field.get("index") or 0)
                    if index > max(1, round_no) or not field.get("has_capacity", True):
                        continue
                    if int(field.get("friendly_card_count") or 0) >= 4:
                        continue
                    delta = self.estimate_delta(candidate, field, cur)
                    child = self._apply_projection(cur, candidate, index, delta)
                    child_margins = list(cur_margins)
                    if 0 < index <= len(child_margins):
                        child_margins[index - 1] += delta
                    action = first or (candidate, field)
                    recurse(child, child_margins, left - cost, action)
        recurse(dict(state), list(margins), int(energy), None)
        return best_value, best_first, nodes

    def choose_play(self, state: dict, round_no: int) -> tuple[dict, dict] | None:
        planner_started = time.perf_counter()
        if probe is not None and probe.enabled():            # 探针钩子（删 probe.py 即失效）
            forced = probe.choose_play(state, round_no, self)
            if forced is not None:
                self.last_candidates = []
                return forced
        energy = state.get("energy") or 0
        hand = [card for card in state.get("hand_cards", [])
                if card.get("name") and int(card.get("energy") or 99) <= energy]
        if not hand:
            return None
        hand, planned_spend = self.exact_spend_cards(hand, energy)
        fields = state["battlefields"]
        margins = [(field.get("lower_power") or 0) - (field.get("upper_power") or 0)
                   for field in fields]
        # Exact same-turn search.  The previous planner looked only one card
        # ahead; this enumerates every legal sequence for the current energy
        # budget and gives the first move a bounded continuation bonus.
        search_state = dict(state)
        search_state["round"] = round_no
        search_state["hand_cards"] = hand
        search_value, search_first, search_nodes = self._search_turn_plan(
            search_state, round_no, margins, int(energy))
        winning_count = sum(1 for margin in margins if margin > 0)
        # The last round is a survival decision, not merely a highest-local-
        # score decision.  A one-point flip is very fragile because the
        # opponent's reveal effects are resolved after the drop; prefer moves
        # that leave at least two lanes positive with some buffer.
        # Logs show round 5 is the last round with a playable decision; the
        # following 6/6 screen is settlement.  Apply the survival objective
        # to the real last decision instead of waiting for a nonexistent
        # round-6 play.
        final_turn = round_no >= 5
        best = None
        calibration_best = None
        self.last_calibration_override = False
        candidates = []
        for card in hand:
            cost = int(card["energy"])
            for field in fields:
                # Only one field is open in round 1, two in round 2.
                if int(field["index"]) > max(1, round_no):
                    continue
                action_key = (round_no, card["name"], int(field["index"]))
                field_key = (round_no, int(field["index"]))
                if (not field.get("has_capacity", True)
                        or action_key in self.failed_actions
                        or field_key in self.blocked_fields):
                    continue
                margin = (field.get("lower_power") or 0) - (field.get("upper_power") or 0)
                pursuing_three_zero = winning_count >= 2 and margin <= 0
                if (pursuing_three_zero and not final_turn and card["name"] not in
                        {"铁腿红魔", "巫师老倪"}):
                    # A third-field flip is worth pursuing because the game
                    # pays double for a 3:0. It does not weaken the two fields
                    # already ahead; only candidates that can actually turn
                    # the third field positive are admitted.
                    provisional = margin + self.estimate_delta(card, field, state)
                    if provisional <= 0:
                        continue
                if margin < -15 and card["name"] not in {"铁腿红魔", "巫师老倪", "兰博"}:
                    continue
                value = self.estimate_delta(card, field, state)
                after = margin + value
                after_margins = list(margins)
                after_margins[int(field["index"]) - 1] = after
                winning_after = sum(1 for item in after_margins if item > 0)
                current_utility = self._lane_utility(after_margins, final_turn)
                followup_utility = self._best_followup_utility(
                    state, after_margins, round_no, card, max(0, energy - cost))
                lookahead_bonus = max(-35.0, min(35.0,
                    (followup_utility - current_utility) * 0.35))
                robust_bonus = (2.0 * sum(sorted(after_margins, reverse=True)[:2])
                                - 7.0 * sum(1 for item in after_margins
                                            if 0 < item < 4)) if final_turn else 0.0
                calibrated_probability = None
                calibration_bonus = 0.0
                if final_turn:
                    calibrated_probability = self._calibrated_win_probability(
                        after_margins, state)
                    if calibrated_probability is not None:
                        # Keep the empirical prior bounded.  Deterministic
                        # board effects remain dominant; calibration only
                        # corrects the hidden-final-reveal bias seen in v8.6.
                        calibration_bonus = max(-36.0, min(36.0,
                            (calibrated_probability - 0.5) * 90.0))
                flip_bonus = 30 if margin <= 0 < after else 0
                secure_bonus = max(0, 18 - margin) if margin > 0 and after > 0 else 0
                exact_bonus = 5 if cost == energy else 0
                overkill_penalty = max(0, after - 22) * 0.35
                # On the final turn equal margins are not equally robust:
                # prefer the field with more existing power, which better
                # survives an unseen simultaneous enemy card.
                foundation_bonus = (min(8.0, (field.get("lower_power") or 0) * 0.25)
                                    if final_turn and margin <= 0 else 0.0)
                foundation_bonus = max(0.0, foundation_bonus)
                # Keep the 3:0 incentive, but only pay the full premium for a
                # robust flip.  A barely-positive lane is not a reliable win
                # after the opponent's final reveal and should not outweigh
                # preserving a second lane.
                if pursuing_three_zero and final_turn and after >= 8:
                    # On the actual last playable round, survival is worth
                    # more than chasing a fragile 3:0 multiplier.
                    three_zero_bonus = 18.0
                elif pursuing_three_zero and after >= 6:
                    three_zero_bonus = 45.0 * THREE_ZERO_REWARD
                elif pursuing_three_zero and after > 0:
                    three_zero_bonus = 10.0
                else:
                    three_zero_bonus = 0.0
                final_survival_bonus = 0.0
                if final_turn:
                    # Winning two lanes is the primary objective.  Reward the
                    # resulting count and strongly penalize candidates that
                    # still leave two or more lanes behind.
                    final_survival_bonus += 42.0 * winning_after
                    if winning_after < 2:
                        final_survival_bonus -= 55.0 * (2 - winning_after)
                    if margin <= 0 < after and after < 4:
                        final_survival_bonus -= 16.0  # fragile one-point flip
                    if winning_after > winning_count:
                        final_survival_bonus += 18.0
                sequence_bonus = 0.0
                if search_first is not None:
                    first_card, first_field = search_first
                    if (first_card.get("name") == card.get("name") and
                            int(first_field.get("index") or 0) == int(field.get("index") or 0)):
                        # Search utility is on a deliberately larger scale than
                        # the local score.  Clamp the bonus so a speculative
                        # long line cannot override a guaranteed lane flip.
                        sequence_bonus = max(-24.0, min(48.0,
                            (search_value - current_utility) * 0.28))
                score = (value + flip_bonus + secure_bonus + exact_bonus
                         + foundation_bonus + three_zero_bonus + final_survival_bonus
                         + lookahead_bonus + robust_bonus + sequence_bonus
                         + calibration_bonus
                         - max(0, -after) * 0.15 - overkill_penalty)
                if (calibrated_probability is not None and
                        (calibration_best is None or
                         calibrated_probability > calibration_best[0])):
                    calibration_best = (calibrated_probability, card, field, score)
                candidates.append({
                    "card": card["name"], "cost": cost,
                    "field": field["name"], "field_index": field["index"],
                    "margin_before": margin, "estimated_delta": value,
                    "margin_after": after, "score": round(score, 2),
                    "planned_energy_spend": planned_spend,
                    "foundation_bonus": round(foundation_bonus, 2),
                    "three_zero_bonus": round(three_zero_bonus, 2),
                    "win_count_before": winning_count,
                    "win_count_after": winning_after,
                    "final_survival_bonus": round(final_survival_bonus, 2),
                    "lookahead_bonus": round(lookahead_bonus, 2),
                    "robust_bonus": round(robust_bonus, 2),
                    "sequence_bonus": round(sequence_bonus, 2),
                    "calibrated_win_probability": (round(calibrated_probability, 4)
                                                    if calibrated_probability is not None else None),
                    "calibration_bonus": round(calibration_bonus, 2),
                    "search_nodes": search_nodes,
                    "two_lane_target": final_turn and winning_after >= 2,
                })
                candidate = (score, card, field)
                if best is None or candidate[0] > best[0]:
                    best = candidate
        self.last_candidates = sorted(candidates, key=lambda row: row["score"], reverse=True)
        self.last_planner_ms = round((time.perf_counter() - planner_started) * 1000.0, 2)
        # Conservative rescue rule learned from v8.6: only override a low-
        # confidence final-turn choice when another legal action raises the
        # calibrated win probability by at least 0.15.  This avoids letting a
        # noisy empirical prior replace deterministic high-margin plays.
        if (final_turn and best is not None and calibration_best is not None):
            chosen_probability = self._calibrated_win_probability(
                self._project_margins(margins, int(best[2].get("index") or 0),
                                      self.estimate_delta(best[1], best[2], state)), state)
            alternate_probability = calibration_best[0]
            if (chosen_probability is not None and chosen_probability < 0.45 and
                    alternate_probability >= chosen_probability + 0.15 and
                    calibration_best[1] is not best[1]):
                best = (best[0], calibration_best[1], calibration_best[2])
                self.last_calibration_override = True
        return (best[1], best[2]) if best else None

    @staticmethod
    def board_counts(state: dict) -> list[int]:
        return [int(field.get("friendly_card_count") or 0)
                for field in state.get("battlefields", [])]

    @staticmethod
    def _recenter_hand(full_cards: list[dict], removed: dict) -> list[dict]:
        """出牌后把剩余手牌按游戏内“回中”重排 x：用原完整手牌的相邻间距，
        以 x=360 为中心把剩余牌均匀居中，避免留空位/不居中。返回副本，不改原对象。"""
        ordered = sorted(full_cards, key=lambda c: (c.get("drag_start") or [0])[0])
        xs = [(c.get("drag_start") or [0])[0] for c in ordered]
        if len(xs) >= 2:
            spacing = sum(xs[i + 1] - xs[i] for i in range(len(xs) - 1)) / (len(xs) - 1)
        else:
            spacing = 136.0
        spacing = max(120.0, min(150.0, spacing))     # 收敛到合理卡距，防异常
        remaining = [dict(c) for c in ordered if c is not removed]
        n = len(remaining)
        for i, card in enumerate(remaining):
            cx = int(round(360.0 + (i - (n - 1) / 2.0) * spacing))
            card["drag_start"] = [cx, 973]
            card["bbox"] = [cx - 65, 883, cx + 65, 1064]
        return remaining

    @staticmethod
    def placement_restricted_field(image: Image.Image) -> int | None:
        """Return the restricted battlefield using each drop zone's bottom band.

        The red toast is rendered at the bottom edge of the affected yellow
        placement zone.  We therefore derive three independent ROIs from the
        existing DROP_RECTS instead of using one global screen position.
        """
        try:
            arr = np.asarray(image.convert("RGB"))
            height, width = arr.shape[:2]
            hsv = cv2.cvtColor(arr, cv2.COLOR_RGB2HSV)
            drops = getattr(vision, "DROP_RECTS",
                            ((40, 608, 240, 819), (262, 608, 462, 819),
                             (484, 608, 684, 819)))
            candidates = []
            sx, sy = width / 720.0, height / 1280.0
            for index, drop in enumerate(drops, 1):
                x1 = max(0, int((drop[0] - 12) * sx)); x2 = min(width, int((drop[2] + 12) * sx))
                # 文本位于黄色区域底部：向上取 120px，向下保留 30px。
                y1 = max(0, int((drop[3] - 120) * sy)); y2 = min(height, int((drop[3] + 30) * sy))
                roi = hsv[y1:y2, x1:x2]
                red = (((roi[:, :, 0] < 12) | (roi[:, :, 0] > 168)) &
                       (roi[:, :, 1] > 100) & (roi[:, :, 2] > 100))
                if red.mean() <= 0.012:
                    continue
                mask = cv2.dilate(red.astype(np.uint8) * 255,
                                  cv2.getStructuringElement(cv2.MORPH_RECT, (3, 15)))
                _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
                boxes = [s for s in stats[1:] if s[2] >= 40 and s[3] >= 12 and s[4] >= 300]
                if boxes:
                    candidates.append((max(int(s[4]) for s in boxes), index))
            return max(candidates)[1] if candidates else None
        except Exception:
            return None

    @classmethod
    def placement_restricted(cls, image: Image.Image) -> bool:
        return cls.placement_restricted_field(image) is not None

    def block_action_for_round(self, round_no: int, card: dict, field: dict,
                               reason: str) -> None:
        """Stop a non-progressing action from being selected indefinitely."""
        key = (round_no, card.get("name"), int(field.get("index", 0)))
        self.failed_actions.add(key)
        self.blocked_fields.add((round_no, int(field.get("index", 0))))
        self.replan_rounds.add(round_no)
        self.log("action_blocked", round=round_no, card=card.get("name"),
                 field=field.get("name"), field_index=int(field.get("index", 0)),
                 reason=reason, action_blacklisted=True,
                 field_blocked_for_round=True)

    def attempt_play(self, image: Image.Image, battle: dict, round_no: int,
                     card: dict, field: dict) -> bool:
        key = (round_no, card["name"], int(field["index"]))
        self.frozen_since = time.time(); self.frozen_logged = False  # 出牌=有进展，刷新卡死计时
        before_energy = int(battle.get("energy") or 0)
        before_hand = len(battle.get("hand_cards", []))
        before_counts = self.board_counts(battle)
        conf = {"match_score": card.get("name_match_score"),
                "match_gap": card.get("name_match_gap")}
        last_after_image = image
        # The game can leave the red placement notice on screen for the rest
        # of the match.  Only a notice that was absent before this drag is new
        # evidence about this particular action.
        restriction_visible_before = self.placement_restricted_field(image) is not None

        # 同一(卡,战场)最多试 2 次：机械拖拽/网络抖动常导致“没抓起牌”（曾见兰博拖哨塔
        # 首次失败）。只有“截图正常但两次都确无变化”才判真失败并锁场。
        for pass_no in (1, 2):
            self.action_attempts[key] = self.action_attempts.get(key, 0) + 1
            self.log("play_attempt", round=round_no, attempt=self.action_attempts[key],
                     card=card["name"], cost=card["energy"], start=card["drag_start"],
                     field=field["name"], field_index=field["index"],
                     end=field["drop_point"], energy_before=before_energy,
                     hand_before=before_hand, board_before=before_counts, **conf)
            if not self.device.drag(tuple(card["drag_start"]), tuple(field["drop_point"])):
                self.log("drag_error", round=round_no, card=card["name"], field=field["name"])

            deadline = time.time() + 3.0
            saw_non_battle = False
            while time.time() < deadline:
                time.sleep(0.28)
                cap = self.safe_capture()
                if cap is None:                     # 截图无响应=网络无响应：丢弃动作，不锁场
                    self.log("play_stalled", round=round_no, card=card["name"],
                             field=field["name"], reason="capture_unresponsive")
                    self.stable_count = 0
                    return False
                after_image, capture_time = cap
                self.capture_times.append(capture_time)
                last_after_image = after_image
                restricted_index = self.placement_restricted_field(after_image)
                if (restricted_index is not None and not restriction_visible_before
                        and self.blue_choice_buttons(after_image) < 3):
                    # 规则拒绝不是 ADB 故障：立即锁定该回合的该战场，
                    # 防止原地重拖同一张牌造成卡死。
                    attempted_index = int(field["index"])
                    self.failed_actions.add(key)
                    # 拒绝发生在刚刚拖入的目标战场，因此动作目标是权威归属。
                    # 红字分区结果仅保留作诊断，不再额外锁住另一条战场。
                    self.blocked_fields.add((round_no, attempted_index))
                    self.replan_rounds.add(round_no)
                    self.log("placement_restricted", round=round_no,
                             card=card["name"], field=field["name"],
                             field_index=attempted_index,
                             attempted_field_index=attempted_index,
                             detected_field_index=int(restricted_index),
                             field_detection_mismatch=(int(restricted_index) != attempted_index),
                             reason="red_restriction_toast")
                    self.stable_count = 0
                    return False
                screen_state, after_round = self.classify(after_image)
                after_digest = self.image_hash(after_image)
                after_delta = self.frame_delta(after_image)
                stall_seconds, motion_frames = self.observe_progress(
                    screen_state, after_round, after_digest, after_delta)
                self.last_state, self.last_round, self.last_hash = (
                    screen_state, after_round, after_digest)
                if screen_state == "STALLED":       # 重连画面：丢弃动作，不锁场
                    self.log("play_stalled", round=round_no, card=card["name"],
                             field=field["name"], reason="reconnect_screen")
                    self.stable_count = 0
                    return False
                if screen_state == "NON_BATTLE":
                    # A network overlay may hide the round counter.  It is
                    # not proof that the card was accepted; keep polling and
                    # leave the route unlocked if the overlay persists.
                    saw_non_battle = True
                    continue
                if (screen_state == "BATTLE"
                        and after_round == round_no
                        and stall_seconds >= ACTION_STALL_SECONDS
                        and motion_frames >= ACTION_STALL_MOTION_FRAMES):
                    self.block_action_for_round(round_no, card, field,
                                                "animated_no_progress")
                    self.log("play_stalled", round=round_no, card=card["name"],
                             field=field["name"], reason="animated_no_progress",
                             seconds=round(stall_seconds, 1),
                             motion_frames=motion_frames)
                    self.stable_count = 0
                    return False
                if screen_state == "DRAW_CHOICE" and after_round == round_no:
                    shot = self.save_shot(after_image, "play_interrupted_by_draw")
                    self.log("play_interrupted", round=round_no, card=card["name"],
                             field=field["name"], reason="same_round_draw_choice",
                             screenshot=str(shot))
                    self.stable_count = 0
                    return False
                if screen_state != "BATTLE" or after_round != round_no:
                    if self.cards.get(card.get("name"), {}).get("type") == "持续":
                        self.played_persistent_count += 1
                    self.log("play_verified", round=round_no, card=card["name"],
                             field=field["name"], field_index=int(field["index"]),
                             proof="screen_advanced", **conf)
                    self.stable_count = 0
                    return True
                last_after = self.analyze_battle(after_image)
                after_energy = int(last_after.get("energy") or 0)
                after_hand = len(last_after.get("hand_cards", []))
                after_counts = self.board_counts(last_after)
                proof = None
                if after_energy < before_energy:
                    proof = "energy_decreased"
                elif after_hand < before_hand:
                    proof = "hand_decreased"
                elif sum(after_counts) > sum(before_counts):
                    proof = "board_increased"
                if proof:
                    if self.cards.get(card.get("name"), {}).get("type") == "持续":
                        self.played_persistent_count += 1
                    shot = self.save_shot(after_image, "play_verified")
                    self.log("play_verified", round=round_no, card=card["name"],
                             field=field["name"], field_index=int(field["index"]),
                             proof=proof, energy_after=after_energy, hand_after=after_hand,
                             board_after=after_counts, screenshot=str(shot), **conf)
                    self.stable_count = 0
                    return True
            if pass_no == 1:                        # 首次无变化：原地再拖一次
                self.log("play_retry", round=round_no, card=card["name"], field=field["name"])

            if saw_non_battle:
                self.log("play_stalled", round=round_no, card=card["name"],
                         field=field["name"], reason="non_battle_no_progress")
                self.stable_count = 0
                return False

        self.failed_actions.add(key)
        # 两次都确无变化：判定该战场本回合无法落此路线，锁场改投别处。
        self.blocked_fields.add((round_no, int(field["index"])))
        self.replan_rounds.add(round_no)
        shot = self.save_shot(last_after_image, "play_failed")
        self.log("play_failed", round=round_no, card=card["name"],
                 field=field["name"], attempt=self.action_attempts[key],
                 blacklisted=True, field_blocked_for_round=True,
                 screenshot=str(shot), **conf)
        self.stable_count = 0
        return False

    def analyze_battle(self, image: Image.Image) -> dict:
        temp = self.run_dir / "latest.png"
        image.save(temp)                       # 保留最近战斗截图供人工查看
        return vision.analyze_image(image, source=str(temp))  # 直接吃内存图，省磁盘往返

    def log_board_snapshot(self, round_no: int, battle: dict) -> None:
        """被动地面真值转储，供离线规则反推使用；不影响任何决策。"""
        try:
            self.log(
                "board_snapshot", round=round_no, resolved_through=round_no - 1,
                battlefields=[{
                    "index": field.get("index"), "name": field.get("name"),
                    "self_power": field.get("lower_power"),
                    "enemy_power": field.get("upper_power"),
                    "friendly_count": field.get("friendly_card_count"),
                } for field in battle.get("battlefields", [])],
                opponent_cards=[{
                    "battlefield": card.get("battlefield"), "name": card.get("name"),
                    "power": card.get("power"), "match": card.get("name_match_score"),
                } for card in battle.get("opponent_board_cards", [])],
            )
        except Exception as error:             # 观测绝不能中断对局
            self.log("board_snapshot_error", round=round_no, error=str(error))

    def _confirm_settled(self, battle: dict) -> dict | None:
        """特效动画会让战力数字滚动。再截一帧确认三路战力不变，才认定已结算。"""
        powers = [(f.get("lower_power"), f.get("upper_power"))
                  for f in battle.get("battlefields", [])]
        cap = self.safe_capture()
        if cap is None:
            return None
        image, capture_time = cap
        self.capture_times.append(capture_time)
        battle2 = self.analyze_battle(image)
        powers2 = [(f.get("lower_power"), f.get("upper_power"))
                   for f in battle2.get("battlefields", [])]
        return battle2 if powers == powers2 else None

    def robust_hand(self, battle: dict) -> list[dict]:
        """对易混手牌（与次优卡间隔小）跨帧多数投票，减少“鲍勃读成珍妮”类误标。"""
        hand = battle.get("hand_cards", [])

        def confident(card: dict) -> bool:
            gap = card.get("name_match_gap")
            return bool(card.get("name")) and (gap is None or gap >= 0.02)

        if all(confident(card) for card in hand):
            return hand
        votes: dict[int, dict] = {}

        def ingest(cards: list[dict]) -> None:
            for card in cards:
                bucket = round((card.get("drag_start") or [0])[0] / 20)
                slot = votes.setdefault(bucket, {})
                rec = slot.setdefault(card.get("name"), [0, 9.0, card])
                rec[0] += 1
                score = card.get("name_match_score")
                if score is not None and score < rec[1]:
                    rec[1], rec[2] = score, card

        ingest(hand)
        for _ in range(2):
            cap = self.safe_capture()
            if cap is None:
                break
            image, capture_time = cap
            self.capture_times.append(capture_time)
            state, _ = self.classify(image)
            if state != "BATTLE":
                break
            ingest(self.analyze_battle(image).get("hand_cards", []))
        resolved = []
        for bucket in sorted(votes):
            slot = votes[bucket]
            real = {name: rec for name, rec in slot.items() if name}
            winner = max((real or slot).values(), key=lambda rec: (rec[0], -rec[1]))
            resolved.append(winner[2])
        self.log("hand_vote", resolved=[c.get("name") for c in resolved],
                 raw=[c.get("name") for c in hand])
        return resolved

    def run(self, max_seconds: int) -> None:
        deadline = time.time() + max_seconds
        next_poll = 0.0
        while time.time() < deadline:
            if time.time() < next_poll:
                time.sleep(min(0.1, next_poll - time.time()))
                continue
            cap = self.safe_capture()
            if cap is None:                      # 网络无响应：等待重连，丢弃在途动作后重来
                self.log("device_stalled", where="main_loop")
                self.stable_count = 0
                time.sleep(1.5)
                continue
            image, capture_time = cap
            self.capture_times.append(capture_time)
            state, round_no = self.classify(image)
            digest = self.image_hash(image)
            visual_delta = self.frame_delta(image)
            stall_seconds, motion_frames = self.observe_progress(
                state, round_no, digest, visual_delta)
            if state == self.last_state and (digest == self.last_hash or visual_delta <= 1.5):
                self.stable_count += 1
            else:
                self.stable_count = 1
            stable_key = (state, round_no)
            if (self.stable_count == BATTLE_STABLE_FRAMES and
                    stable_key != self.stable_logged_key):
                self.log("stable_frames_reached", state=state, round=round_no,
                         frames=self.stable_count, visual_delta=round(visual_delta, 3))
                self.stable_logged_key = stable_key
            changed = state != self.last_state
            if changed:
                path = self.save_shot(image, state.lower())
                self.log("state_change", state=state, round=round_no, screenshot=str(path),
                         capture_ms=round(capture_time * 1000))
            self.last_state, self.last_round, self.last_hash = state, round_no, digest

            if state == "STALLED":               # 死鱼图标/重连画面：只等待，不做任何动作
                time.sleep(1.0)
                next_poll = time.time() + 0.5
                continue

            # frozen_since 每次动作后都会刷新，所以这里衡量的是“距上次动作”的时长。
            # 超时 = 断网卡死 或 死局（能量0且无可出牌却没能结束回合）。
            if (time.time() - self.frozen_since > FREEZE_STALL_SECONDS
                    and state in {"BATTLE", "ROUND_TRANSITION", "NON_BATTLE"}
                    and not (round_no in self.replan_rounds if round_no is not None else False)):
                if not self.frozen_logged:
                    self.log("freeze_suspected", state=state,
                             seconds=round(time.time() - self.frozen_since, 1))
                    self.frozen_logged = True
                # 死局/卡死自恢复：BATTLE 里长时间无进展就直接结束回合，而不是空等。
                if state == "BATTLE" and round_no is not None and round_no not in self.ended_rounds:
                    self.log("force_end_round", round=round_no, reason="freeze_recovery")
                    self.device.tap(*END_ROUND)
                    self.ended_rounds.add(round_no)
                    self.frozen_since = time.time(); self.frozen_logged = False
                    next_poll = time.time() + 0.4
                    continue
                time.sleep(1.0)
                next_poll = time.time() + 0.5
                continue

            if state == "DRAW_CHOICE" and round_no not in self.selected_rounds and self.stable_count >= 1:
                offered = self.offered_cards(image)
                choice = self.choose_draw(offered, round_no or 1)
                self.log("draw_choice", round=round_no, offered=offered, selected=choice)
                time.sleep(DRAW_SELECT_DELAY)     # 让叠加层先顶掉战斗绘制、画出3张候选，再落选
                self.device.tap(*CHOICE_BUTTONS[choice["index"]])
                self.selected_rounds.add(round_no or 0)
                self.frozen_since = time.time(); self.frozen_logged = False  # 抽牌=有进展
                next_poll = time.time() + 0.35
                continue

            if state == "FINAL_READY":
                # The result banner animation can expose the button before it
                # accepts input. Retry at a restrained interval instead of
                # setting a permanent one-shot latch and waiting until timeout.
                now = time.time()
                if now - self.last_final_click_at >= 1.25:
                    if self.final_click_attempts == 0:
                        shot = self.save_shot(image, "final_ready")
                        self.log("final_ready", round=round_no, screenshot=str(shot))
                    elif self.final_click_attempts <= 3 or self.final_click_attempts % 10 == 0:
                        self.log("final_click_retry", round=round_no,
                                 attempt=self.final_click_attempts + 1)
                    button_kind, points = self.reward_button_points(image)
                    self.log("reward_button_detected", round=round_no,
                             kind=button_kind,
                             points=list(points),
                             attempt=self.final_click_attempts + 1)
                    self.device.tap(*points[self.final_click_attempts % len(points)])
                    self.final_click_attempts += 1
                    self.last_final_click_at = now
                    self.final_clicked = True
                next_poll = time.time() + 0.25
                continue

            if state == "GAME_OVER":
                if not self.game_over:
                    shot = self.save_shot(image, "game_over")
                    # Dedicated copy of the final settlement page.  This is
                    # captured before tapping the reward button so the saved
                    # image always contains the complete result and score.
                    settlement_shot = self.save_shot(image, "settlement")
                    self.settlement_screenshot = str(settlement_shot)
                    self.log("settlement_screenshot", round=round_no,
                             screenshot=str(settlement_shot))
                    text = self.result_text(image)
                    self.match_score = self.parse_match_score(text)
                    if any(word in text for word in ("\u80dc\u5229", "\u83b7\u80dc")):
                        outcome = "WIN"
                    elif "\u5931\u8d25" in text:
                        outcome = "LOSS"
                    elif self.match_score and self.match_score.split(":", 1)[0] == \
                            self.match_score.split(":", 1)[1]:
                        # Even results are labelled only as ``\u5bf9\u5c40\u7ed3\u675f`` by the
                        # banner; classify them explicitly for batch statistics.
                        outcome = "DRAW"
                    else:
                        outcome = "UNKNOWN"
                    self.reward_multiplier = (THREE_ZERO_REWARD if self.match_score == "3:0"
                                              else 1.0 if outcome == "WIN" else 0.0)
                    self.log("game_over", outcome=outcome, ocr_text=text,
                             match_score=self.match_score,
                             reward_multiplier=self.reward_multiplier,
                             screenshot=str(shot),
                             settlement_screenshot=str(settlement_shot))
                    self.outcome = outcome
                    self.game_over = True
                    # The settlement screen has its own centered blue
                    # ``领取奖励`` button; collect it before leaving the run.
                    button_kind, points = self.reward_button_points(image)
                    self.device.tap(*points[0])
                    self.log("settlement_reward_click", kind=button_kind,
                             point=points[0])
                break

            if state == "BATTLE" and (self.stable_count >= BATTLE_STABLE_FRAMES
                    or round_no in self.replan_rounds) and (
                    round_no not in self.ended_rounds
                    or (round_no and round_no not in self.snapshotted_rounds)):
                self.replan_rounds.discard(round_no)
                battle = self.analyze_battle(image)
                battle["round"] = round_no or 0
                battle["friendly_persistent_count"] = self.played_persistent_count
                try:
                    self.visual_state.update_battle(battle, round_no)
                except Exception:
                    pass
                # 被动观测：每回合首个稳定战斗帧反映“上一回合已全部揭牌”。再确认一帧战力
                # 未再变动才落快照，避开特效水滴动画中途的半截数字。
                if round_no and round_no not in self.snapshotted_rounds:
                    settled = self._confirm_settled(battle)
                    if settled is not None:
                        battle = settled
                        self.log_board_snapshot(round_no, battle)
                        self.snapshotted_rounds.add(round_no)
                if round_no not in self.ended_rounds:
                    battle["hand_cards"] = self.robust_hand(battle)   # 跨帧投票降误标
                    try:
                        self.visual_state.update_battle(battle, round_no)
                    except Exception:
                        pass
                    decision = self.choose_play(battle, round_no or 0)
                    if decision:
                        card, field = decision
                        self.log("decision", round=round_no,
                                 state={"energy": battle.get("energy"),
                                        "hand": [c.get("name") for c in battle.get("hand_cards", [])],
                                        "field_margins": [
                                            (f.get("lower_power") or 0) - (f.get("upper_power") or 0)
                                            for f in battle.get("battlefields", [])],
                                        "board_counts": self.board_counts(battle)},
                                 planner_ms=self.last_planner_ms,
                                 candidate_count=len(self.last_candidates),
                                 calibration_override=self.last_calibration_override,
                                 candidates=self.last_candidates,
                                 selected={"card": card["name"], "field": field["name"]})
                        # 乐观更新：出牌前就从手牌池移除该牌、剩余手牌回中，叠加层立即反映；
                        # 不改 battle 本身（attempt_play 仍要用完整手牌做落牌校验），失败再补回。
                        optimistic = dict(battle)
                        optimistic["hand_cards"] = self._recenter_hand(
                            battle.get("hand_cards", []), card)
                        try:
                            self.visual_state.update_battle(optimistic, round_no)
                        except Exception:
                            pass
                        if not self.attempt_play(image, battle, round_no or 0, card, field):
                            try:
                                self.visual_state.update_battle(battle, round_no)  # 失败：手牌补回
                            except Exception:
                                pass
                        next_poll = time.time() + 0.25
                        continue
                    self.log("end_round", round=round_no, reason="no_playable_or_energy_spent")
                    self.device.tap(*END_ROUND)
                    self.ended_rounds.add(round_no or 0)
                    self.frozen_since = time.time(); self.frozen_logged = False  # 结束回合=有进展
                    next_poll = time.time() + 0.2   # 回合结束后紧接抽卡：快轮询以尽早发现转场
                    continue

            # 变化态快速轮询（转场/抽卡尽快被发现并推送到叠加层），稳定战斗态稍慢。
            next_poll = time.time() + (0.15 if state in {"ROUND_TRANSITION", "DRAW_CHOICE"} else 0.4)

        summary = {
            "strategy_version": self.strategy_version,
            "match_score": self.match_score,
            "reward_multiplier": self.reward_multiplier,
            "settlement_screenshot": self.settlement_screenshot,
            "captures": len(self.capture_times),
            "capture_ms_avg": round(sum(self.capture_times) / len(self.capture_times) * 1000, 1),
            "capture_ms_max": round(max(self.capture_times) * 1000, 1),
            "selected_rounds": sorted(self.selected_rounds),
            "ended_rounds": sorted(self.ended_rounds),
        }
        (self.run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        self.log("run_complete", **summary)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=240)
    parser.add_argument("--run-dir", type=Path)
    args = parser.parse_args()
    run_dir = args.run_dir or HERE / "training_runs" / datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    Agent(run_dir).run(args.seconds)


if __name__ == "__main__":
    main()
