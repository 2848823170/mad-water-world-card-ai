#!/usr/bin/env python3
"""Consolidate every trial directory into reusable experience data."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from PIL import Image
from rapidocr_onnxruntime import RapidOCR

import analyze_battle_screen as vision


HERE = Path(__file__).resolve().parent
ROOT = HERE / "training_runs"
SCORE_X = (140, 362, 584)


def read_events(path: Path) -> list[dict]:
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def main() -> None:
    ocr = RapidOCR()
    trials = []
    for directory in sorted(ROOT.glob("trial_*")):
        events = read_events(directory / "events.jsonl")
        if not events:
            continue
        game_over = [row for row in events if row.get("event") == "game_over"]
        if not game_over:
            continue
        verified = [row for row in events if row.get("event") == "play_verified"]
        failed = [row for row in events if row.get("event") == "play_failed"]
        decisions = [row for row in events if row.get("event") == "decision"]
        result_path = Path(game_over[-1]["screenshot"])
        if not result_path.is_absolute():
            result_path = (HERE.parent / result_path).resolve()
        scores = []
        if result_path.exists():
            image = Image.open(result_path).convert("RGB")
            scores = [{
                "field_index": index + 1,
                "opponent": vision.read_number(ocr, image, (x, 378)),
                "self": vision.read_number(ocr, image, (x, 607)),
            } for index, x in enumerate(SCORE_X)]
        derived_score = None
        ocr_score = re.search(r"比分\s*(\d)\s*[:：]\s*(\d)",
                              str(game_over[-1].get("ocr_text", "")))
        if ocr_score:
            derived_score = f"{ocr_score.group(1)}:{ocr_score.group(2)}"
        if scores and all(s["self"] is not None and s["opponent"] is not None for s in scores):
            if derived_score is None:
                self_wins = sum(s["self"] > s["opponent"] for s in scores)
                opp_wins = sum(s["self"] < s["opponent"] for s in scores)
                derived_score = f"{self_wins}:{opp_wins}"
        run_complete = [row for row in events if row.get("event") == "run_complete"]
        started = [row for row in events if row.get("event") == "trial_started"]
        strategy_version = ((started[-1].get("strategy_version") if started else None)
                            or (run_complete[-1].get("strategy_version") if run_complete else None)
                            or "v1_legacy")
        last_play_by_round = {}
        for row in verified:
            last_play_by_round[int(row.get("round") or 0)] = row
        known_energy_left = sum(int(row.get("energy_after") or 0)
                                for row in last_play_by_round.values())
        trials.append({
            "trial": int(directory.name.split("_")[-1]),
            "strategy_version": strategy_version,
            "outcome": game_over[-1].get("outcome", "UNKNOWN"),
            "match_score": game_over[-1].get("match_score") or derived_score,
            "reward_multiplier": game_over[-1].get("reward_multiplier",
                                  2.0 if derived_score == "3:0" else 1.0
                                  if game_over[-1].get("outcome") == "WIN" else 0.0),
            "scores": scores,
            "verified_plays": len(verified),
            "failed_plays": len(failed),
            "known_energy_left_after_last_play": known_energy_left,
            "failed_actions": [{"round": row.get("round"), "card": row.get("card"),
                                "field": row.get("field")} for row in failed],
            "decision_records": len(decisions),
            "capture_ms_avg": (run_complete[-1].get("capture_ms_avg") if run_complete else None),
            "events": str((directory / "events.jsonl").resolve()),
            "result_screenshot": str(result_path),
        })

    wins = sum(row["outcome"] == "WIN" for row in trials)
    losses = sum(row["outcome"] == "LOSS" for row in trials)
    perfect_wins = sum(row.get("match_score") == "3:0" for row in trials)
    reward_total = sum(float(row.get("reward_multiplier") or 0.0) for row in trials)
    tuned = [row for row in trials if row["strategy_version"] != "v1_legacy"]
    versions = {}
    for row in trials:
        bucket = versions.setdefault(row["strategy_version"], {"trials": 0, "wins": 0,
                                     "losses": 0, "failed_plays": 0,
                                     "known_energy_left_after_last_play": 0})
        bucket["trials"] += 1
        bucket["wins"] += row["outcome"] == "WIN"
        bucket["losses"] += row["outcome"] == "LOSS"
        bucket["failed_plays"] += row["failed_plays"]
        bucket["known_energy_left_after_last_play"] += row["known_energy_left_after_last_play"]
    for bucket in versions.values():
        bucket["win_rate"] = round(bucket["wins"] / bucket["trials"], 4)
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "trial_count": len(trials),
        "wins": wins,
        "losses": losses,
        "perfect_3_0_wins": perfect_wins,
        "reward_multiplier_total": reward_total,
        "overall_win_rate": round(wins / len(trials), 4) if trials else None,
        "tuned_strategy_trials": len(tuned),
        "tuned_strategy_wins": sum(row["outcome"] == "WIN" for row in tuned),
        "tuned_strategy_win_rate": round(
            sum(row["outcome"] == "WIN" for row in tuned) / len(tuned), 4
        ) if tuned else None,
        "by_strategy_version": versions,
        "confirmed_experience": [
            "落牌必须由能量下降、手牌减少或己方场面卡数增加至少一项确认",
            "同一回合同卡同场失败后拉黑并换路，可消除无限重复拖动",
            "第6回合先点回合结束，动画完成出现试玩结束后必须再点一次才进入结算",
            "已有两场领先时，优先加固领先较小的一场并惩罚过量战力",
            "ADB截图耗时约0.3秒，抽卡转战斗很快，回合结算波动大，必须按画面状态轮询",
        ],
        "remaining_uncertainties": [
            "当前样本量仍小，3胜0负只作为初步调参信号",
            "叠放卡牌在完全重合时可能低估己方卡数，落牌验证已兜底",
            "对手暗牌与随机揭示效果尚未进入精确概率模型",
        ],
        "trials": trials,
    }
    output = ROOT / "training_experience.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    md = [
        "# 自主试玩训练报告",
        "",
        f"- 总样本：{len(trials)} 局；{wins} 胜 {losses} 负；总胜率 {wins / len(trials):.0%}" if trials else "- 尚无完整样本",
        f"- 3:0 完胜：{perfect_wins} 局；双倍奖励倍率累计：{reward_total:g}",
        f"- 策略调参后：{len(tuned)} 局；{sum(r['outcome'] == 'WIN' for r in tuned)} 胜；胜率 {sum(r['outcome'] == 'WIN' for r in tuned) / len(tuned):.0%}" if tuned else "",
        "",
        "## 已确认经验",
        *[f"- {item}" for item in report["confirmed_experience"]],
        "",
        "## 对局结果",
        "",
        "| 局 | 版本 | 结果 | 三路比分（我:敌） | 倍率 | 已知余能 | 失败换路 |",
        "|---:|:---|:---:|:---|---:|---:|---:|",
    ]
    for row in trials:
        score_text = " / ".join(f"{s['self']}:{s['opponent']}" for s in row["scores"])
        md.append(f"| {row['trial']} | {row['strategy_version']} | {row['outcome']} | {score_text} | {row['reward_multiplier']:g} | {row['known_energy_left_after_last_play']} | {row['failed_plays']} |")
    (ROOT / "training_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
