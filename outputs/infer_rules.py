#!/usr/bin/env python3
"""从被动记录的对局日志离线反推 3 条未验证规则（只读，不改变任何决策）。

数据来源（均由 autoplay_agent 被动记录）：
  - play_verified ：我方权威落子（round / card / field / field_index）
  - board_snapshot：每回合场面（各路我方/敌方战力、敌方卡与识别置信）
  - game_over     ：结算截图（用于读终局各路总战力）

方法：对每一路，用 power_model 在“规则成立 / 不成立”两种假设下分别预测我方终局
总战力，与实测比对投票。每条规则只在自己的“干净判定集”上统计。

被反推的 3 条规则：
  Rule3 风栖港阈值   ：己方≥3 时是否真的全体 +3
  Rule2 首张持久性   ：警员鲍勃“首张+3”在其后又落子后是否仍保留（快照 vs 实时）
  Rule1 微醺含自身   ：微醺之龙“全场揭示再触发”是否把自己也算进去（触发 3 次 vs 2 次）

用法：
  python infer_rules.py                # 汇总 training_runs 下所有 trial_*
  python infer_rules.py --dump 12      # 每条规则多打印几条样本
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

from PIL import Image

import analyze_battle_screen as vision
import power_model as pm

HERE = Path(__file__).resolve().parent
ROOT = HERE / "training_runs"
RESULT_SCORE_X = (140, 362, 584)   # 结算页三路中心 x
RESULT_ENEMY_Y = 378               # 结算页敌方（上）战力 y
RESULT_SELF_Y = 607                # 结算页我方（下）战力 y
TOL = 1                            # OCR 容差（战力为求和值，容 ±1）
HIGH_CONF = 0.11                   # 敌方卡识别 MSE 阈值（越小越可信）


def read_events(path: Path) -> list[dict]:
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def build_game_state(events: list[dict]) -> dict | None:
    """从单局事件重建：我方各路构成、各路战场名、敌方各路卡、终局战力。"""
    verified = [e for e in events if e.get("event") == "play_verified"]
    snaps = [e for e in events if e.get("event") == "board_snapshot"]
    over = [e for e in events if e.get("event") == "game_over"]
    if not over or not snaps:
        return None   # 老对局没有 board_snapshot，无法反推，跳过

    our: dict[int, list[dict]] = defaultdict(list)
    our_lowconf: dict[int, bool] = defaultdict(bool)
    seq = 0
    for event in verified:
        index = event.get("field_index")
        name = event.get("card")
        if index is None or not name:
            continue
        seq += 1
        our[int(index)].append({"name": name, "round": int(event.get("round") or 0),
                                "seq": seq})
        gap = event.get("match_gap")
        score = event.get("match_score")
        if (gap is not None and gap < 0.02) or (score is not None and score > 0.11):
            our_lowconf[int(index)] = True   # 该卡识别不确定 → 整路样本作废

    field_name: dict[int, str] = {}
    enemy: dict[int, set] = defaultdict(set)
    enemy_lowconf: dict[int, bool] = defaultdict(bool)
    for snap in snaps:
        for field in snap.get("battlefields", []):
            index = field.get("index")
            if index is not None and field.get("name"):
                field_name[int(index)] = field["name"]
        for card in snap.get("opponent_cards", []):
            index = card.get("battlefield")
            if index is None:
                continue
            name = card.get("name")
            match = card.get("match")
            if name and (match is None or match <= HIGH_CONF):
                enemy[int(index)].add(name)
            else:
                enemy_lowconf[int(index)] = True

    finals: dict[int, dict] = {}
    shot = over[-1].get("screenshot")
    if shot and Path(shot).exists():
        try:
            image = Image.open(shot).convert("RGB")
            engine = vision.get_engine()
            for index, x in enumerate(RESULT_SCORE_X, 1):
                finals[index] = {
                    "self": vision.read_number(engine, image, (x, RESULT_SELF_Y)),
                    "enemy": vision.read_number(engine, image, (x, RESULT_ENEMY_Y)),
                }
        except Exception:
            finals = {}

    return {"our": our, "field_name": field_name, "enemy": enemy,
            "enemy_lowconf": enemy_lowconf, "our_lowconf": our_lowconf, "finals": finals}


def per_field(state: dict) -> list[dict]:
    fields = []
    for index, cards in state["our"].items():
        cards = sorted(cards, key=lambda card: (card["round"], card["seq"]))
        fields.append({
            "index": index,
            "field": pm.canonical_field(state["field_name"].get(index, "")),
            "our": cards,
            "our_names": [card["name"] for card in cards],
            "enemy": sorted(state["enemy"].get(index, set())),
            "enemy_lowconf": bool(state["enemy_lowconf"].get(index, False)),
            "our_lowconf": bool(state["our_lowconf"].get(index, False)),
            "actual_self": state["finals"].get(index, {}).get("self"),
        })
    return fields


def vote(actual: float, pred_h1: float, pred_h0: float) -> str:
    match_h1 = abs(actual - pred_h1) <= TOL
    match_h0 = abs(actual - pred_h0) <= TOL
    if match_h1 and not match_h0:
        return "H1"
    if match_h0 and not match_h1:
        return "H0"
    return "inconclusive"


def collect() -> dict:
    samples = {"fengqi": [], "vanguard": [], "weilong": []}
    for directory in sorted(ROOT.glob("trial_*")):
        state = build_game_state(read_events(directory / "events.jsonl"))
        if not state:
            continue
        for field in per_field(state):
            actual = field["actual_self"]
            names = field["our_names"]
            if actual is None or field["field"] is None:
                continue
            if (field["enemy_lowconf"] or field["our_lowconf"]
                    or not pm.enemy_side_clean(field["enemy"])):
                continue
            enemy = field["enemy"]
            trial = directory.name

            # ---- Rule3：风栖港 ≥3 → 全体 +3 ----
            if (field["field"] == "风栖港" and pm.our_side_clean(names)
                    and "警员鲍勃" not in names and "微醺之龙" not in names):
                common = dict(include_vanguard=False, weilong_fires=1)
                pred_on = pm.model_self_total(field["field"], field["our"], enemy,
                                              include_fengqi=True, **common)
                pred_off = pm.model_self_total(field["field"], field["our"], enemy,
                                               include_fengqi=False, **common)
                count = len(names)
                if count >= 3:
                    decision = vote(actual, pred_on, pred_off)       # H1=生效
                else:
                    # count<3 两假设相同，仅用来核对 baseline 模型是否可信
                    decision = "baseline_ok" if abs(actual - pred_off) <= TOL else "baseline_off"
                samples["fengqi"].append({
                    "trial": trial, "n": count, "cards": names, "actual": actual,
                    "pred_active": pred_on, "pred_inactive": pred_off, "vote": decision,
                })

            # ---- Rule2：警员鲍勃 首张+3 落子后是否仍保留 ----
            if ("警员鲍勃" in names and len(names) >= 2 and names[0] == "警员鲍勃"
                    and "微醺之龙" not in names and field["field"] != "哨塔"
                    and pm.our_side_clean(names)):
                common = dict(include_fengqi=(field["field"] == "风栖港"), weilong_fires=1)
                pred_keep = pm.model_self_total(field["field"], field["our"], enemy,
                                                include_vanguard=True, **common)
                pred_lost = pm.model_self_total(field["field"], field["our"], enemy,
                                                include_vanguard=False, **common)
                samples["vanguard"].append({
                    "trial": trial, "cards": names, "actual": actual,
                    "pred_persist": pred_keep, "pred_reset": pred_lost,
                    "vote": vote(actual, pred_keep, pred_lost),   # H1=保留
                })

            # ---- Rule1：微醺之龙 是否含自身（以警员鲍勃作可量化揭示）----
            if ("微醺之龙" in names and "警员鲍勃" in names
                    and names[0] == "警员鲍勃" and pm.our_side_clean(names)):
                common = dict(include_fengqi=(field["field"] == "风栖港"),
                              include_vanguard=True)
                pred_self = pm.model_self_total(field["field"], field["our"], enemy,
                                                weilong_fires=3, **common)
                pred_noself = pm.model_self_total(field["field"], field["our"], enemy,
                                                  weilong_fires=2, **common)
                samples["weilong"].append({
                    "trial": trial, "cards": names, "actual": actual,
                    "pred_include_self": pred_self, "pred_exclude_self": pred_noself,
                    "vote": vote(actual, pred_self, pred_noself),   # H1=含自身
                })
    return samples


def verdict(rows: list[dict], h1_label: str, h0_label: str) -> tuple[str, dict]:
    counts = defaultdict(int)
    for row in rows:
        counts[row["vote"]] += 1
    h1, h0 = counts["H1"], counts["H0"]
    decided = h1 + h0
    if decided < 3:
        return f"数据不足（可区分样本 {decided} 条，建议开启定向探针补数据）", dict(counts)
    if h1 >= h0 and h1 / decided >= 0.8:
        return f"{h1_label}（{h1}/{decided} 支持）", dict(counts)
    if h0 > h1 and h0 / decided >= 0.8:
        return f"{h0_label}（{h0}/{decided} 支持）", dict(counts)
    return f"不一致（H1={h1} / H0={h0}，需更多样本或模型修正）", dict(counts)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dump", type=int, default=8, help="每条规则展示的样本行数")
    args = parser.parse_args()

    samples = collect()
    v3, c3 = verdict(samples["fengqi"], "风栖港阈值成立：≥3 即全体+3", "风栖港+3 未按预期生效")
    v2, c2 = verdict(samples["vanguard"], "首张+3 落子后仍保留（快照式）",
                     "首张+3 被后续落子清除（实时式）")
    v1, c1 = verdict(samples["weilong"], "微醺之龙【含自身】（触发 3 次）",
                     "微醺之龙【不含自身】（触发 2 次）")

    report = {
        "rule3_fengqi": {"verdict": v3, "votes": c3, "n": len(samples["fengqi"]),
                         "samples": samples["fengqi"]},
        "rule2_vanguard": {"verdict": v2, "votes": c2, "n": len(samples["vanguard"]),
                           "samples": samples["vanguard"]},
        "rule1_weilong": {"verdict": v1, "votes": c1, "n": len(samples["weilong"]),
                          "samples": samples["weilong"]},
    }
    (ROOT / "rule_inference.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# 规则自动反推报告", "",
        f"- **风栖港阈值 (Rule3)**：{v3}",
        f"- **首张持久性 (Rule2)**：{v2}",
        f"- **微醺之龙含自身 (Rule1)**：{v1}", "",
        f"样本量：风栖港 {len(samples['fengqi'])} / 首张 {len(samples['vanguard'])} "
        f"/ 微醺 {len(samples['weilong'])}",
        f"投票明细：Rule3={dict(c3)}  Rule2={dict(c2)}  Rule1={dict(c1)}", "",
        "> H1=规则成立假设，H0=不成立假设；inconclusive=两假设都对不上（多为模型近似或 OCR 偏差）。",
        "> Rule3 的 baseline_ok/off 为 n<3 样本对基线模型的自检，不参与裁决。", "",
    ]
    for key, title in (("fengqi", "风栖港"), ("vanguard", "首张"), ("weilong", "微醺")):
        lines += [f"## {title} 样本（前 {args.dump} 条）", ""]
        for row in samples[key][:args.dump]:
            lines.append(f"- {json.dumps(row, ensure_ascii=False)}")
        if not samples[key]:
            lines.append("- （无样本）")
        lines.append("")
    (ROOT / "rule_inference_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:9]))


if __name__ == "__main__":
    main()
