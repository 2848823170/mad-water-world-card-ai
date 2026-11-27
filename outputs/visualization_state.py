"""进程间可视化状态总线。

自动代理是唯一的截图/OCR拥有者；控制台和叠加层只读取本模块写出的
latest_state.json，因此绘制不会进入 ADB 截图，也不会改变决策时序。
"""
from __future__ import annotations

import json
import threading
from collections import deque
from datetime import datetime
from pathlib import Path


class StateStore:
    def __init__(self, root: Path, strategy_version: str = ""):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "latest_state.json"
        self._lock = threading.RLock()
        self.events = deque(maxlen=120)
        self.state = {
            "timestamp": None, "heartbeat": 0, "strategy_version": strategy_version,
            "screen_state": "STARTING", "round": {"current": None, "max": None},
            "resolution": [720, 1280], "round_roi": [270, 20, 455, 85],
            "energy": None, "energy_roi": [325, 1160, 400, 1250],
            "energy_center": [362, 1207], "hand_roi": [15, 870, 705, 1145],
            "opponent_board_rois": [], "offline_icon_roi": [250, 540, 470, 750],
            "battlefields": [], "hand_cards": [], "friendly_board_cards": [],
            "opponent_board_cards": [], "current_action": None,
            "draw_options": [], "draw_selected": None,
            "candidate_actions": [], "offline_detector": {"votes": [], "confidence": 0},
            "metrics": {"capture_ms": None, "visual_delta": None, "stable_frames": 0},
            "alerts": [], "statistics": {"wins": 0, "losses": 0, "draws": 0, "games": 0,
                "win_rate": 0.0, "perfect_3_0": 0, "reward_multiplier": 0.0},
            "state_machine": {"capture": "IDLE", "recognition": "IDLE", "action": "IDLE"},
            "last_event": None, "recent_events": []
        }
        self._load_history()
        self.publish()

    def _load_history(self):
        """将已有训练对局作为基线显示，并标注样本数；实时对局随后增量更新。"""
        base = self.root.parent / "training_runs"
        stats = self.state["statistics"]
        # 汇总文件优先，旧版 summary.json 没有 outcome 字段。
        aggregate = base / "training_summary.json"
        aggregate_loaded = False
        if aggregate.exists():
            try:
                row = json.loads(aggregate.read_text(encoding="utf-8"))
                stats["wins"] = int(row.get("wins", 0)); stats["losses"] = int(row.get("losses", 0))
                stats["draws"] = int(row.get("draws", 0))
                stats["games"] = stats["wins"] + stats["losses"] + stats["draws"]
                stats["perfect_3_0"] = int(row.get("perfect_3_0_wins", 0))
                stats["reward_multiplier"] = float(row.get("reward_multiplier_total", 0.0))
                aggregate_loaded = True
            except Exception:
                pass
        if not base.exists():
            return
        for path in ([] if aggregate_loaded else base.glob("**/summary.json")):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
                outcome = row.get("outcome")
                # 旧 summary 可能只保存 match_score，因此只对明确结果计数。
                if outcome not in ("WIN", "LOSS", "DRAW"):
                    continue
                stats["games"] += 1
                stats["wins"] += outcome == "WIN"
                stats["losses"] += outcome == "LOSS"
                stats["draws"] += outcome == "DRAW"
                stats["perfect_3_0"] += row.get("match_score") == "3:0"
                stats["reward_multiplier"] += float(row.get("reward_multiplier") or 0)
            except Exception:
                continue
        if stats["games"]:
            stats["win_rate"] = round(stats["wins"] / stats["games"], 4)

    @staticmethod
    def _now():
        return datetime.now().isoformat(timespec="milliseconds")

    def publish(self):
        with self._lock:
            self.state["timestamp"] = self._now()
            self.state["heartbeat"] += 1
            self.state["recent_events"] = list(self.events)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            tmp.replace(self.path)

    def update_battle(self, report: dict, round_no=None):
        with self._lock:
            self.state["screen_state"] = "BATTLE"
            for key in ("resolution", "round_roi", "energy_roi", "energy_center", "hand_roi",
                        "opponent_board_rois"):
                if report.get(key) is not None:
                    self.state[key] = report[key]
            self.state["round"] = {"current": report.get("round_current", round_no),
                                    "max": report.get("round_max")}
            self.state["energy"] = report.get("energy")
            self.state["energy_roi"] = report.get("energy_roi", self.state["energy_roi"])
            self.state["battlefields"] = report.get("battlefields", [])
            self.state["hand_cards"] = report.get("hand_cards", [])
            self.state["friendly_board_cards"] = report.get("friendly_board_cards", [])
            self.state["opponent_board_cards"] = report.get("opponent_board_cards", [])
            self.state["state_machine"]["recognition"] = "BATTLE_ANALYZED"
            self.publish()

    def update(self, event: str, data: dict):
        with self._lock:
            rec = {"time": data.pop("time", self._now()), "event": event, **data}
            self.events.append(rec)
            self.state["last_event"] = rec
            if event == "state_change":
                self.state["screen_state"] = data.get("state", self.state["screen_state"])
                if data.get("round") is not None:
                    self.state["round"]["current"] = data["round"]
                if data.get("screenshot"):
                    self.state["last_screenshot"] = data["screenshot"]
                if data.get("capture_ms") is not None:
                    self.state["metrics"]["capture_ms"] = data["capture_ms"]
                self.state["state_machine"]["capture"] = "CAPTURED"
            elif event == "decision":
                self.state["current_action"] = data.get("selected")
                self.state["candidate_actions"] = data.get("candidates", [])
                self.state["state_machine"]["action"] = "DECISION"
            elif event == "draw_choice":
                self.state["draw_options"] = data.get("offered", [])
                self.state["draw_selected"] = data.get("selected")
                self.state["screen_state"] = "DRAW_CHOICE"
                self.state["state_machine"]["action"] = "DRAWING"
            elif event == "stable_frames_reached":
                self.state["metrics"]["stable_frames"] = data.get("frames", 0)
                self.state["metrics"]["visual_delta"] = data.get("visual_delta")
            elif event in ("play_attempt", "play_retry"):
                self.state["state_machine"]["action"] = "DRAGGING"
                self.state["current_action"] = {k: data.get(k) for k in
                    ("card", "field", "field_index", "round", "start", "end", "drag_start", "drop_point", "attempt") if k in data}
            elif event in ("play_verified", "play_failed", "end_round"):
                self.state["state_machine"]["action"] = "CONFIRMED" if event == "play_verified" else "WAITING"
            elif event in ("offline_icon_confirmed", "freeze_suspected", "device_stalled", "capture_error", "play_stalled", "placement_restricted"):
                self.state["alerts"] = (self.state.get("alerts", []) + [rec])[-12:]
                self.state["state_machine"]["capture"] = "STALLED" if "stalled" in event or "offline" in event or "freeze" in event else "ERROR"
                self.state["offline_detector"].update({k: data[k] for k in ("confidence", "votes") if k in data})
            elif event == "game_over":
                outcome = data.get("outcome")
                stats = self.state["statistics"]
                stats["games"] += 1
                if outcome == "WIN": stats["wins"] += 1
                elif outcome == "LOSS": stats["losses"] += 1
                elif outcome == "DRAW": stats["draws"] += 1
                stats["win_rate"] = round(stats["wins"] / stats["games"], 4) if stats["games"] else 0.0
                if data.get("match_score") == "3:0": stats["perfect_3_0"] += 1
                stats["reward_multiplier"] += float(data.get("reward_multiplier") or 0)
                self.state["screen_state"] = "GAME_OVER"
            elif event == "run_complete":
                self.state["state_machine"]["action"] = "IDLE"
            self.publish()
