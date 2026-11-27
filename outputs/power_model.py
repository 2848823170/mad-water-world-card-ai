#!/usr/bin/env python3
"""离线规则反推专用的战力模型（与实盘决策引擎完全隔离）。

只被 infer_rules.py 调用：在两种规则假设下分别预测“我方某战场终局总战力”，
再与实测值比对，从而反推 3 条未验证规则。不参与任何对局决策。

建模范围：只覆盖“我方总战力”里能被干净计算的持续/战场/首张/揭示效果。
无法干净建模的卡（跨场、条件、复制、自增、移除类）会让样本被标记为不干净，
由 infer_rules.py 在各规则的判定集中剔除。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent

KNOWN_FIELDS = ("堡垒", "要塞", "水之都", "铁锈湾", "太阳岛", "营地",
                "风栖港", "哨塔", "山景城")

# 我方一旦出现这些卡，其对“我方总战力”的贡献本模型无法干净给出（跨场/条件/复制/自增），
# 对应样本判为不干净。
UNMODELED_OUR = {"赏金猎人", "一龙", "蜜雪儿", "兰博", "雷教授", "海森堡"}

# 敌方一旦出现这些卡，说明发生“减我方战力”或“移除/移动卡牌”，
# 会让“我方战力预测”或“我方场上构成推断”失真，样本判为不干净。
ENEMY_CONTAMINATORS = {"骑士瑞文", "米娅", "小丑杰克", "神父欧玛",
                       "巫师老倪", "铁腿红魔"}

FINAL_ROUND = 6


def _int(value, default: int = 0) -> int:
    match = re.search(r"-?\d+", str(value))
    return int(match.group()) if match else default


def _load_db() -> dict:
    cards = json.loads((HERE / "cards_merged.json").read_text(encoding="utf-8"))
    return {
        card["name"]: {
            "energy": _int(card.get("energy"), 9),
            "power": _int(card.get("power"), 0),
            "type": card.get("type", ""),
        }
        for card in cards
    }


DB = _load_db()


def power(name: str) -> int:
    return DB.get(name, {}).get("power", 0)


def energy(name: str) -> int:
    return DB.get(name, {}).get("energy", 9)


def ctype(name: str) -> str:
    return DB.get(name, {}).get("type", "")


def canonical_field(name: str) -> str | None:
    text = re.sub(r"\s+", "", name or "")
    if not text:
        return None
    for field in KNOWN_FIELDS:
        if field in text or text in field:
            return field
    best = max(KNOWN_FIELDS, key=lambda field: len(set(field) & set(text)))
    return best if set(best) & set(text) else None


def our_side_clean(names: list[str]) -> bool:
    return not (set(names) & UNMODELED_OUR)


def enemy_side_clean(enemy_names: list[str]) -> bool:
    return not (set(enemy_names) & ENEMY_CONTAMINATORS)


def model_self_total(field: str, our_cards: list[dict], enemy_names: list[str], *,
                     include_fengqi: bool, include_vanguard: bool,
                     weilong_fires: int) -> float:
    """预测我方在该战场的终局总战力。

    our_cards   : [{"name": str, "round": int}]，按放置先后（round 升序）传入。
    enemy_names : 该战场敌方卡名列表（用于建模敌方对我方的减益）。

    3 个假设开关（infer_rules 会对每条规则各取两个值跑对照）：
      include_fengqi   —— 风栖港“己方≥3 → 全体+3”在终局是否生效
      include_vanguard —— 警员鲍勃“首张+3”在终局是否仍保留
      weilong_fires    —— 微醺之龙在同场时，可量化揭示效果触发次数
                          （2 = 不含自身，3 = 含自身；无微醺时恒为 1）
    """
    field = canonical_field(field)
    names = [card["name"] for card in our_cards]
    count = len(our_cards)
    persist = sum(1 for name in names if ctype(name) == "持续")
    total = 0.0

    # 基础战力
    for name in names:
        total += power(name)

    # 战场持续加成（逐卡）
    for card in our_cards:
        name = card["name"]
        cost = energy(name)
        kind = ctype(name)
        if field == "铁锈湾" and kind == "持续":
            total += 2
        elif field == "水之都" and kind == "揭示":
            total += 2
        elif field == "堡垒" and cost >= 4:
            total += 4
        elif field == "要塞" and cost <= 3:
            total += 2
        elif field == "太阳岛" and kind == "持续":
            total += max(0, FINAL_ROUND - int(card.get("round", FINAL_ROUND)) + 1)
    if field == "哨塔" and our_cards:
        total += 5   # 首张 +5
    if field == "山景城" and our_cards:
        total += 5   # 近似：加在我方一张卡上（高噪声场，判定集会排除）

    # 队友持续增益
    if "喷火莉莉" in names:
        total += count           # 本场己方全体 +1
    if "大嘴山姆" in names:
        total += 2 * persist     # 本场所有持续 +2
    if "小布" in names:
        total += count           # 小布随己方数自增（近似）
    if "巨石绿魔" in names and count >= 2:
        total += 3

    # 风栖港阈值
    if field == "风栖港" and include_fengqi and count >= 3:
        total += 3 * count

    # 首张（警员鲍勃）；微醺之龙在同场时按 weilong_fires 触发
    fires = weilong_fires if "微醺之龙" in names else 1
    if "警员鲍勃" in names and include_vanguard:
        total += 3 * fires

    # 敌方对我方的减益
    if "骑士瑞文" in enemy_names:
        total -= count           # 敌方骑士瑞文：本场我方全体 -1

    # 戴安娜翻倍（最后结算）
    if "戴安娜" in names:
        total *= 2
    return total
