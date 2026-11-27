#!/usr/bin/env python3
"""MuMu 卡牌图鉴固定坐标采集器（原生 720×1280 截图，无窗口校准）。"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

try:
    import numpy as np
    from PIL import Image
    from rapidocr_onnxruntime import RapidOCR
except ImportError as exc:
    print("缺少组件：", exc)
    print("请运行：python -m pip install pillow numpy rapidocr-onnxruntime")
    raise SystemExit(2)


HERE = Path(__file__).resolve().parent
MANAGER_CANDIDATES = [
    Path(r"C:\Program Files\Netease\MuMu\nx_main\MuMuManager.exe"),
    Path(r"D:\Program Files\Netease\MuMu\nx_main\MuMuManager.exe"),
]
SCREENSHOT_DIR = Path.home() / "Documents" / "MuMu共享文件夹" / "Screenshots"
WORK_SHOTS = HERE / "fixed_shots"
CARD_SHOTS = HERE / "fixed_card_shots"
CSV_FILE = HERE / "cards.csv"
JSON_FILE = HERE / "cards.json"

# 对 12 张原始 720×1280 截图做轮廓分析后的固定值。
# 卡牌外轮廓：(63/217/371/525, 316/582/848, 130×179)
CARD_LEFTS = [63, 217, 371, 525]
CARD_TOPS = [316, 582, 848]
CARD_W, CARD_H = 130, 179
TAP_DX, TAP_DY = 65, 92
BLANK_POINT = (350, 270)


def find_manager() -> Path:
    for path in MANAGER_CANDIDATES:
        if path.exists():
            return path
    raise SystemExit("未找到 MuMuManager.exe，请在脚本顶部补充实际安装路径。")


def run_manager(manager: Path, vm: int, *args: str) -> str:
    command = [str(manager), *args]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", creationflags=flags, timeout=15)
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout or "MuMu 命令执行失败").strip())
    return proc.stdout.strip()


class MuMuNative:
    """使用 MuMu 自带控制通道；截图为 Android 原始分辨率，不受窗口缩放影响。"""

    def __init__(self, vm: int):
        self.vm = vm
        self.manager = find_manager()
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

    def tap(self, x: int, y: int) -> None:
        run_manager(self.manager, self.vm, "control", "-v", str(self.vm), "tool", "cmd",
                    "-c", f"input tap {x} {y}")

    def capture(self, save_as: Path | None = None) -> Image.Image:
        previous = max(SCREENSHOT_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime, default=None)
        previous_key = (previous.name, previous.stat().st_mtime_ns) if previous else None
        run_manager(self.manager, self.vm, "control", "-v", str(self.vm), "tool", "func",
                    "-n", "screenshot")
        deadline = time.time() + 6
        newest: Path | None = None
        image: Image.Image | None = None
        last_size = -1
        stable_reads = 0
        while time.time() < deadline:
            newest = max(SCREENSHOT_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime, default=None)
            key = (newest.name, newest.stat().st_mtime_ns) if newest else None
            if newest and key != previous_key and newest.stat().st_size > 10000:
                size = newest.stat().st_size
                stable_reads = stable_reads + 1 if size == last_size else 0
                last_size = size
                if stable_reads >= 2:
                    try:
                        with Image.open(newest) as source:
                            source.load()  # 强制完整解码；MuMu 此时可能仍在写文件。
                            image = source.convert("RGB").copy()
                        break
                    except (OSError, ValueError):
                        image = None
            time.sleep(0.1)
        else:
            raise RuntimeError("MuMu 截图等待超时")
        if image is None:
            raise RuntimeError("MuMu 截图未完整写入")
        if save_as:
            save_as.parent.mkdir(parents=True, exist_ok=True)
            image.save(save_as)
        return image


def scale_box(box: tuple[int, int, int, int], size: tuple[int, int]) -> tuple[int, int, int, int]:
    sx, sy = size[0] / 720.0, size[1] / 1280.0
    x1, y1, x2, y2 = box
    return round(x1 * sx), round(y1 * sy), round(x2 * sx), round(y2 * sy)


def ocr_items(engine: RapidOCR, image: Image.Image) -> list[dict]:
    result, _ = engine(np.asarray(image))
    items = []
    for entry in result or []:
        try:
            box, text, score = entry[0], str(entry[1]).strip(), float(entry[2])
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
            if text:
                items.append({"text": text, "score": score, "x": min(xs), "y": min(ys)})
        except (IndexError, TypeError, ValueError):
            pass
    return items


def clean_name(text: str) -> str:
    text = re.sub(r"[\s|丨]+", "", text)
    text = text.replace("持续", "").replace("揭示", "")
    text = text.strip("【】[]()（）:：,，。.")
    # 当前描边字体中“士”的横线容易被 OCR 看成“土”。
    return {"骑土瑞文": "骑士瑞文"}.get(text, text)


def read_name(engine: RapidOCR, base: Image.Image, left: int, top: int) -> str:
    # 名字恰好在卡轮廓下沿：top+177 到 top+218；不包含下面的类型行。
    box = scale_box((left - 4, top + 177, left + 134, top + 218), base.size)
    crop = base.crop(box).resize((414, 123))
    candidates = []
    for item in ocr_items(engine, crop):
        name = clean_name(item["text"])
        if name and len(name) <= 12:
            candidates.append((name, item["score"]))
    return max(candidates, key=lambda z: z[1])[0] if candidates else ""


def direct_digit_candidates(engine: RapidOCR, crop: Image.Image) -> list[tuple[str, float]]:
    candidates: list[tuple[str, float]] = []
    for size in ((120, 160), (180, 180), (240, 200), (160, 120)):
        try:
            results, _ = engine.text_recognizer([np.asarray(crop.convert("RGB").resize(size))])
            text, score = results[0]
            match = re.search(r"\d+", str(text))
            if match:
                candidates.append((match.group(0), float(score)))
        except (AttributeError, IndexError, TypeError, ValueError):
            pass
    return candidates


def read_digit(engine: RapidOCR, base: Image.Image, left: int, top: int, power: bool) -> str:
    # 精确覆盖整个水滴图标。战力图标在卡左边+92；能量图标从卡左边-2 开始。
    if power:
        raw_box = (left + 92, top - 2, left + 134, top + 48)
    else:
        raw_box = (left - 2, top - 2, left + 44, top + 48)
    crop = base.crop(scale_box(raw_box, base.size))
    candidates = direct_digit_candidates(engine, crop)
    if not candidates:
        return "" if power else "1"
    value, score = max(candidates, key=lambda z: z[1])
    # 当前字体的“1”与蓝色水滴连在一起，模型置信度稳定低于 0.20；
    # 2/3/4 等数字在 12 个样本中均为 0.40 以上。
    if not power and score < 0.20:
        return "1"
    return value


def join_with_overlap(parts: list[str]) -> str:
    output = ""
    for part in parts:
        part = re.sub(r"\s+", "", part)
        if not part or part in output:
            continue
        overlap = 0
        for length in range(min(len(output), len(part)), 0, -1):
            if output.endswith(part[:length]):
                overlap = length
                break
        output += part[overlap:]
    return output


def split_effect(raw: str) -> tuple[str, str]:
    match = re.search(r"(持续|揭示)", raw)
    kind = match.group(1) if match else ""
    effect = raw[match.end():] if match else raw
    effect = re.sub(r"^[】\]\)）:：,，。.]+", "", effect)
    effect = effect.replace("已方", "己方").replace("[揭示]", "【揭示】").replace("[持续]", "【持续】")
    # 极短的换行末字“力”有时不会形成 OCR 检测框；游戏数值措辞统一为“战力”。
    effect = re.sub(r"([+-]\d+)战$", r"\1战力", effect)
    return kind, effect


def read_effect(engine: RapidOCR, screenshot: Image.Image, card_top: int) -> tuple[str, str, str]:
    # 三行提示框实测：x=45..675，y=card_top+60..+176。
    popup_box = scale_box((45, card_top + 60, 675, card_top + 176), screenshot.size)
    crop = screenshot.crop(popup_box).resize((1260, 232))
    items = [item for item in ocr_items(engine, crop) if item["score"] >= 0.25]
    items.sort(key=lambda item: (item["y"] // 35, item["x"]))
    raw = join_with_overlap([item["text"] for item in items])
    kind, effect = split_effect(raw)
    return kind, effect, raw


def backup_previous() -> None:
    existing = [path for path in (CSV_FILE, JSON_FILE) if path.exists()]
    if not existing:
        return
    backup = HERE / "previous_results" / datetime.now().strftime("%Y%m%d_%H%M%S")
    backup.mkdir(parents=True, exist_ok=True)
    for path in existing:
        shutil.copy2(path, backup / path.name)


def save(cards: list[dict]) -> None:
    JSON_FILE.write_text(json.dumps(cards, ensure_ascii=False, indent=2), encoding="utf-8")
    fields = ["name", "energy", "power", "type", "effect", "row", "column", "image"]
    with CSV_FILE.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(cards)


def collect(vm: int, wait: float) -> list[dict]:
    device = MuMuNative(vm)
    engine = RapidOCR()
    WORK_SHOTS.mkdir(exist_ok=True)
    CARD_SHOTS.mkdir(exist_ok=True)

    device.tap(*BLANK_POINT)
    time.sleep(0.35)
    base = device.capture(WORK_SHOTS / "base.png")
    if base.size != (720, 1280):
        print(f"提示：原始画面为 {base.width}×{base.height}，坐标将按 720×1280 等比换算。")

    backup_previous()
    cards: list[dict] = []
    for row, top in enumerate(CARD_TOPS, 1):
        for column, left in enumerate(CARD_LEFTS, 1):
            name = read_name(engine, base, left, top) or f"未识别_R{row}C{column}"
            energy = read_digit(engine, base, left, top, False)
            power = read_digit(engine, base, left, top, True)

            sx, sy = base.width / 720.0, base.height / 1280.0
            device.tap(round((left + TAP_DX) * sx), round((top + TAP_DY) * sy))
            time.sleep(wait)
            popup_path = WORK_SHOTS / f"popup_r{row}c{column}.png"
            popup = device.capture(popup_path)
            kind, effect, raw = read_effect(engine, popup, top)

            safe_name = re.sub(r'[<>:"/\\|?*]', "_", name)
            card_file = f"{len(cards) + 1:02d}_{safe_name}.png"
            card_box = scale_box((left, top, left + CARD_W, top + CARD_H), base.size)
            base.crop(card_box).save(CARD_SHOTS / card_file)

            cards.append({
                "name": name,
                "energy": energy,
                "power": power,
                "type": kind,
                "effect": effect,
                "row": row,
                "column": column,
                "image": f"card_shots/{card_file}",
                "raw_effect_ocr": raw,
            })
            save(cards)
            print(f"[{len(cards):02d}/12] {name}  能量={energy or '?'} 战力={power or '?'}  {kind}：{effect}")
            device.tap(round(BLANK_POINT[0] * sx), round(BLANK_POINT[1] * sy))
            time.sleep(0.2)

    return cards


def main() -> None:
    parser = argparse.ArgumentParser(description="MuMu 原始分辨率固定坐标卡牌采集")
    parser.add_argument("--vm", type=int, default=1, help="MuMu 实例编号，当前运行实例默认为 1")
    parser.add_argument("--wait", type=float, default=0.65, help="点击卡牌后等待提示框的秒数")
    args = parser.parse_args()
    print("固定坐标模式：720×1280，4列×3行；不进行鼠标校准。")
    cards = collect(args.vm, max(0.4, args.wait))
    missing = [f"R{x['row']}C{x['column']}" for x in cards
               if x["name"].startswith("未识别_") or not x["energy"] or not x["power"] or not x["type"]]
    print(f"\n完成：固定处理 {len(cards)}/12 张")
    print("CSV：", CSV_FILE)
    print("JSON：", JSON_FILE)
    print("待复核位置：", "、".join(missing) if missing else "无")


if __name__ == "__main__":
    main()
