#!/usr/bin/env python3
"""分析 720×1280 对局截图中的回合、三路战力、能量和手牌坐标。"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw
from rapidocr_onnxruntime import RapidOCR


BASE_SIZE = (720, 1280)
FIELD_CENTERS = [140, 362, 584]
FIELD_RECTS = [(42, 349, 238, 585), (264, 349, 460, 585), (486, 349, 682, 585)]
FIELD_NAME_ROIS = [(60, 378, 220, 416), (282, 378, 442, 416), (504, 378, 664, 416)]
DROP_RECTS = [(40, 608, 240, 819), (262, 608, 462, 819), (484, 608, 684, 819)]
OPPONENT_BOARD_ROIS = [(40, 150, 240, 320), (262, 150, 462, 320), (484, 150, 684, 320)]
UPPER_POWER_CENTERS = [(140, 356), (362, 356), (584, 356)]
LOWER_POWER_CENTERS = [(140, 584), (362, 584), (584, 584)]
ROUND_ROI = (270, 20, 455, 85)
ENERGY_ROI = (325, 1160, 400, 1250)
HAND_ROI = (15, 870, 705, 1145)
# The disconnected-state fish is always drawn over the central logo.  Keeping
# the search window tight is the main false-positive reduction; the template
# bank then handles its rapid rotation.
OFFLINE_ICON_ROI = (250, 540, 470, 750)
HERE = Path(__file__).resolve().parent

_ENGINE: RapidOCR | None = None
_LIBRARY: list[tuple[dict, np.ndarray]] | None = None


def parse_round_text(text: str, expected_max: int = 6) -> tuple[int | None, int | None]:
    """Parse the round banner and repair a stray OCR prefix such as ``23/6``.

    The trial rules have exactly six rounds.  RapidOCR can occasionally attach
    a nearby glyph to the current round (the observed example was round 3 read
    as 23), so values outside 1..6 are accepted only when their final digit is
    itself a valid round.  This keeps downstream state and draw selection from
    ever receiving round 23 while avoiding a blind numeric clamp.
    """
    match = re.search(r"(\d+)\s*/\s*(\d+)", str(text or ""))
    if not match:
        return None, None
    current_text, maximum_text = match.groups()
    maximum = int(maximum_text)
    if maximum != expected_max:
        return None, None
    current = int(current_text)
    if not 1 <= current <= maximum:
        repaired = int(current_text[-1])
        if not 1 <= repaired <= maximum:
            return None, None
        current = repaired
    return current, maximum


def get_engine() -> RapidOCR:
    """懒加载单例 OCR 引擎（onnx 模型加载约数百 ms，绝不能每帧重建）。"""
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = RapidOCR()
    return _ENGINE


def direct_text(engine: RapidOCR, image: Image.Image, sizes: list[tuple[int, int]]) -> str:
    candidates = []
    for size in sizes:
        result, _ = engine.text_recognizer([np.asarray(image.resize(size).convert("RGB"))])
        text, score = result[0]
        candidates.append((str(text), float(score)))
    return max(candidates, key=lambda item: item[1])[0]


def read_number(engine: RapidOCR, image: Image.Image, center: tuple[int, int]) -> int | None:
    x, y = center
    crop = image.crop((x - 16, y - 20, x + 16, y + 20))
    text = direct_text(engine, crop, [(120, 160), (180, 180), (240, 160), (300, 120)])
    match = re.search(r"\d+", text)
    return int(match.group()) if match else None


def detect_hand_cards(image: Image.Image) -> list[dict]:
    bgr = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    mask = cv2.threshold(gray, 35, 255, cv2.THRESH_BINARY_INV)[1]
    contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    centers = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if 120 <= w <= 138 and 145 <= h <= 190 and 850 <= y <= 1080:
            cx = x + w // 2
            if not any(abs(cx - old) < 12 for old in centers):
                centers.append(cx)
    centers.sort()
    library = load_card_library()
    cards = []
    for index, cx in enumerate(centers, 1):
        bbox = [cx - 65, 883, cx + 65, 1064]
        matched, score, gap = match_card(image.crop(tuple(bbox)), library)
        cards.append({
            "index": index,
            "bbox": bbox,
            "drag_start": [cx, 973],
            "name": matched.get("name") if matched else None,
            "energy": matched.get("energy") if matched else None,
            "power": matched.get("power") if matched else None,
            "name_match_score": round(score, 4) if score is not None else None,
            "name_match_gap": round(gap, 4) if gap is not None else None,
        })
    return cards


def portrait_feature(image: Image.Image) -> np.ndarray:
    # 去掉四角数值图标，主要比较卡面人物；缩放后的均方差对当前素材很稳定。
    resized = image.convert("RGB").resize((78, 105))
    center = resized.crop((6, 10, 72, 100)).resize((44, 60))
    return np.asarray(center, dtype=np.float32) / 255.0


def load_card_library() -> list[tuple[dict, np.ndarray]]:
    global _LIBRARY
    if _LIBRARY is not None:
        return _LIBRARY
    database = HERE / "cards_merged.json"
    if not database.exists():
        return []
    cards = json.loads(database.read_text(encoding="utf-8"))
    library = []
    for card in cards:
        path = HERE / card.get("image", "")
        if path.exists():
            library.append((card, portrait_feature(Image.open(path))))
    _LIBRARY = library
    return library


_OFFLINE_BANK = "unloaded"


def load_offline_templates() -> tuple[np.ndarray, np.ndarray] | None:
    """Load the multi-angle dead-fish bank generated from the supplied frames."""
    global _OFFLINE_BANK
    if _OFFLINE_BANK == "unloaded":
        path = HERE / "dead_fish_templates" / "bank.npz"
        if path.exists():
            try:
                data = np.load(path)
                gray = np.asarray(data["gray"], dtype=np.uint8)
                mask = np.asarray(data["mask"], dtype=np.uint8)
                if (gray.ndim == 3 and mask.shape == gray.shape
                        and gray.shape[0] >= 4 and gray.shape[1:] == (96, 96)):
                    _OFFLINE_BANK = (gray, mask)
                else:
                    _OFFLINE_BANK = None
            except Exception:
                _OFFLINE_BANK = None
        else:
            # Backward-compatible single-template support.  The new bank is
            # preferred because the icon rotates through many orientations.
            legacy = HERE / "dead_fish.png"
            if legacy.exists():
                gray = cv2.cvtColor(np.asarray(Image.open(legacy).convert("RGB")),
                                    cv2.COLOR_RGB2GRAY)
                gray = cv2.resize(gray, (96, 96), interpolation=cv2.INTER_AREA)
                _OFFLINE_BANK = (gray[None, ...], np.full((1, 96, 96), 255, np.uint8))
            else:
                _OFFLINE_BANK = None
    return _OFFLINE_BANK


def _offline_shape_candidates(image: Image.Image) -> list[dict]:
    """Find fish-shaped blue/yellow blobs without reading any UI text."""
    x1, y1, x2, y2 = OFFLINE_ICON_ROI
    roi = np.asarray(image.convert("RGB"))[y1:y2, x1:x2]
    hsv = cv2.cvtColor(roi, cv2.COLOR_RGB2HSV)
    hue, sat, value = cv2.split(hsv)
    # Body/outline are blue-white; the eye supplies a small yellow anchor.
    mask = (((hue > 100) & (hue < 135) & (sat > 35) & (value > 80)) |
            ((hue < 35) & (sat > 100) & (value > 120))).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    eye_mask = (hue < 35) & (sat > 100) & (value > 120)
    for contour in contours:
        area = float(cv2.contourArea(contour))
        x, y, w, h = cv2.boundingRect(contour)
        if not (5200 <= area <= 7800 and 85 <= w <= 130 and 82 <= h <= 125):
            continue
        center_x, center_y = x + w / 2, y + h / 2
        density = area / float(w * h)
        yellow_pixels = int(eye_mask[y:y + h, x:x + w].sum())
        if not (95 <= center_x <= 125 and 92 <= center_y <= 115):
            continue
        if not (0.52 <= density <= 0.75 and 50 <= yellow_pixels <= 250):
            continue
        candidates.append({
            "bbox": (x, y, w, h),
            "center": (center_x, center_y),
            "density": density,
            "yellow_pixels": yellow_pixels,
        })
    return candidates


def _offline_candidate_crop(image: Image.Image, candidate: dict) -> np.ndarray:
    """Normalize a candidate to the same square used by the template bank."""
    x, y, w, h = candidate["bbox"]
    cx, cy = candidate["center"]
    side = 150
    rx, ry = OFFLINE_ICON_ROI[0], OFFLINE_ICON_ROI[1]
    left = max(0, min(OFFLINE_ICON_ROI[2] - OFFLINE_ICON_ROI[0] - side,
                      int(round(cx - side / 2))))
    top = max(0, min(OFFLINE_ICON_ROI[3] - OFFLINE_ICON_ROI[1] - side,
                     int(round(cy - side / 2))))
    crop = np.asarray(image.convert("RGB"))[ry + top:ry + top + side,
                                               rx + left:rx + left + side]
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
    return cv2.resize(gray, (96, 96), interpolation=cv2.INTER_AREA)


def is_offline(image: Image.Image, threshold: float = 0.16) -> tuple[bool, float]:
    """Rotation-aware, text-free dead-fish detection.

    ``threshold`` is a masked mean-square error; lower is a closer template
    match.  A geometric/color candidate is required before any template score
    is considered, which prevents the central logo from triggering a match.
    """
    bank = load_offline_templates()
    if bank is None:
        return False, 0.0
    templates, masks = bank
    candidates = _offline_shape_candidates(image)
    if not candidates:
        return False, 0.0
    best_error = 9.0
    for candidate in candidates:
        crop = _offline_candidate_crop(image, candidate).astype(np.float32)
        for template, mask in zip(templates, masks):
            active = mask > 0
            if not np.any(active):
                continue
            error = float(np.mean(((crop[active] - template[active]) / 255.0) ** 2))
            best_error = min(best_error, error)
    return best_error <= threshold, (1.0 - best_error if best_error < 9.0 else 0.0)


def match_card(card_image: Image.Image, library: list[tuple[dict, np.ndarray]]) -> tuple[dict | None, float | None, float | None]:
    if not library:
        return None, None, None
    feature = portrait_feature(card_image)
    scores = sorted((float(np.mean((feature - template) ** 2)), card.get("name", ""), card)
                    for card, template in library)
    score, _, card = scores[0]
    # 与次优模板的间隔：间隔小说明卡面易混（如珍妮↔警员鲍勃），据此判低置信。
    gap = float(scores[1][0] - score) if len(scores) > 1 else 9.0
    # Live cards include effect text and mild animation/scale changes. Trial 1
    # confirmed correct portrait matches at 0.082 and 0.100.
    return (card if score < 0.12 else None), score, gap


def detect_opponent_cards(engine: RapidOCR, image: Image.Image) -> list[dict]:
    bgr = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    mask = cv2.threshold(gray, 30, 255, cv2.THRESH_BINARY_INV)[1]
    contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if 70 <= w <= 90 and 90 <= h <= 150 and 150 <= y <= 330:
            if not any(abs(x - old[0]) < 8 for old in boxes):
                boxes.append((x, y, w, h))
    boxes.sort(key=lambda box: (box[0], box[1]))
    result = []
    library = load_card_library()
    for index, (x, y, w, h) in enumerate(boxes, 1):
        center_x = x + w // 2
        battlefield = min(range(3), key=lambda i: abs(center_x - FIELD_CENTERS[i])) + 1
        power_center = (x + w - 12, y + 15)
        crop = image.crop((power_center[0] - 10, power_center[1] - 15,
                           power_center[0] + 10, power_center[1] + 18))
        text = direct_text(engine, crop, [(120, 160), (180, 180), (240, 160)])
        match = re.search(r"\d+", text)
        matched, match_score, match_gap = match_card(image.crop((x, y, x + w, y + h)), library)
        result.append({
            "index": index,
            "battlefield": battlefield,
            "bbox": [x, y, x + w, y + h],
            "center": [center_x, y + h // 2],
            "power_center": list(power_center),
            "power": int(match.group()) if match else None,
            "name": matched.get("name") if matched else None,
            "name_match_score": round(match_score, 4) if match_score is not None else None,
            "name_match_gap": round(match_gap, 4) if match_gap is not None else None,
        })
    return result


def detect_friendly_cards(image: Image.Image) -> list[dict]:
    """Detect the compact card frames already placed below the three fields.

    Played cards are consistently about 78 px wide at 720x1280.  Their visible
    height varies because cards in the middle/right fields are partly covered
    by the hand area, so width and x/y position are more reliable than height.
    """
    bgr = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    mask = cv2.threshold(gray, 35, 255, cv2.THRESH_BINARY_INV)[1]
    contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    boxes: list[tuple[int, int, int, int]] = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if 70 <= w <= 88 and 80 <= h <= 155 and 590 <= y <= 820:
            if not any(abs(x - old[0]) < 7 and abs(y - old[1]) < 7 for old in boxes):
                boxes.append((x, y, w, h))
    boxes.sort(key=lambda box: (box[0], box[1]))
    result = []
    for index, (x, y, w, h) in enumerate(boxes, 1):
        center_x = x + w // 2
        battlefield = min(range(3), key=lambda i: abs(center_x - FIELD_CENTERS[i])) + 1
        result.append({
            "index": index,
            "battlefield": battlefield,
            "bbox": [x, y, x + w, y + h],
            "center": [center_x, y + h // 2],
        })
    return result


def analyze_image(image: Image.Image, source: str | None = None) -> dict:
    image = image.convert("RGB")
    if image.size != BASE_SIZE:
        raise ValueError(f"期望 720×1280，实际 {image.width}×{image.height}")
    engine = get_engine()

    round_text = direct_text(engine, image.crop(ROUND_ROI), [(240, 160), (300, 120)])
    round_current, round_max = parse_round_text(round_text)
    energy_text = direct_text(engine, image.crop(ENERGY_ROI), [(180, 180), (240, 160)])
    energy_match = re.search(r"\d+", energy_text)

    friendly_cards = detect_friendly_cards(image)
    fields = []
    for index in range(3):
        name_crop = image.crop(FIELD_NAME_ROIS[index]).resize((480, 114))
        name = direct_text(engine, name_crop, [(480, 114), (400, 95)])
        fields.append({
            "index": index + 1,
            "name": name,
            "name_roi": list(FIELD_NAME_ROIS[index]),
            "battlefield_rect": list(FIELD_RECTS[index]),
            "upper_power_center": list(UPPER_POWER_CENTERS[index]),
            "upper_power": read_number(engine, image, UPPER_POWER_CENTERS[index]),
            "lower_power_center": list(LOWER_POWER_CENTERS[index]),
            "lower_power": read_number(engine, image, LOWER_POWER_CENTERS[index]),
            "drop_rect": list(DROP_RECTS[index]),
            "drop_point": [FIELD_CENTERS[index], 713],
            "friendly_card_count": sum(
                1 for card in friendly_cards if card["battlefield"] == index + 1
            ),
            "capacity": 4,
            "has_capacity": sum(
                1 for card in friendly_cards if card["battlefield"] == index + 1
            ) < 4,
        })

    return {
        "source": source,
        "resolution": list(BASE_SIZE),
        "round_roi": list(ROUND_ROI),
        "round_current": round_current,
        "round_max": round_max,
        "energy_roi": list(ENERGY_ROI),
        "energy_center": [362, 1207],
        "energy": int(energy_match.group()) if energy_match else None,
        "battlefields": fields,
        "hand_roi": list(HAND_ROI),
        "hand_cards": detect_hand_cards(image),
        "friendly_board_cards": friendly_cards,
        "opponent_hand_visible": False,
        "opponent_hand_count": None,
        "opponent_board_rois": [list(box) for box in OPPONENT_BOARD_ROIS],
        "opponent_board_cards": detect_opponent_cards(engine, image),
    }


def analyze(path: Path) -> dict:
    return analyze_image(Image.open(path), source=str(Path(path).resolve()))


def annotate(source: Path, report: dict, output: Path) -> None:
    image = Image.open(source).convert("RGB")
    draw = ImageDraw.Draw(image)
    draw.rectangle(ROUND_ROI, outline="lime", width=3)
    draw.rectangle(ENERGY_ROI, outline="cyan", width=3)
    draw.rectangle(HAND_ROI, outline="magenta", width=3)
    for field in report["battlefields"]:
        draw.rectangle(field["battlefield_rect"], outline="blue", width=3)
        draw.rectangle(field["name_roi"], outline="orange", width=3)
        draw.rectangle(field["drop_rect"], outline="yellow", width=4)
        x, y = field["drop_point"]
        draw.line((x - 10, y, x + 10, y), fill="yellow", width=3)
        draw.line((x, y - 10, x, y + 10), fill="yellow", width=3)
        for key in ("upper_power_center", "lower_power_center"):
            px, py = field[key]
            draw.ellipse((px - 20, py - 24, px + 20, py + 24), outline="red", width=3)
    for card in report["hand_cards"]:
        draw.rectangle(card["bbox"], outline="magenta", width=3)
    for card in report["opponent_board_cards"]:
        draw.rectangle(card["bbox"], outline="red", width=3)
        px, py = card["power_center"]
        draw.ellipse((px - 10, py - 15, px + 10, py + 18), outline="yellow", width=2)
    output.parent.mkdir(parents=True, exist_ok=True)
    image.save(output)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("image", type=Path)
    parser.add_argument("--json", type=Path, default=Path("battle_screen_state.json"))
    parser.add_argument("--annotated", type=Path, default=Path("battle_screen_coordinates.png"))
    args = parser.parse_args()
    report = analyze(args.image)
    args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    annotate(args.image, report, args.annotated)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
