#!/usr/bin/env python3
"""统一可视化入口：--dashboard、--overlay 或 --both。

两个窗口只读取 visualization/latest_state.json；不会执行 ADB、截图或 OCR。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import time
import unicodedata
import tkinter as tk
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "visualization" / "latest_state.json"
# 可选：OVERLAY_TARGET 环境变量固定目标窗口（标题/类名/进程名的子串，忽略大小写）。
# 多开/换屏认错窗口时设置它，即可把叠加层钉死到指定窗口（绕过"安卓+MuMu"严格判定）。
TARGET_HINT = os.environ.get("OVERLAY_TARGET", "").strip().lower()


def _enable_per_monitor_dpi() -> None:
    """Keep overlay geometry physical when crossing monitors with different scaling."""
    try:
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    except Exception:
        pass
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:
            return
    except Exception:
        pass
    ctypes.windll.user32.SetProcessDPIAware()

if os.name == "nt":
    try:
        # 叠加层要跨屏物理坐标 → Per-Monitor-V2；控制台保持 system-aware，
        # 否则高 DPI 屏上控制台文字会变小。
        if "--overlay" in sys.argv:
            _enable_per_monitor_dpi()
        else:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
    try:
        # 关键：显式声明 SetWindowPos 的 argtypes。否则 64 位下 HWND_TOPMOST(-1) 与句柄被按
        # 32 位 int 编组 → 句柄非法 → SetWindowPos 静默失败，叠加层定位/置顶/穿透全部无效。
        _u32 = ctypes.windll.user32
        _u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        _u32.SetWindowPos.restype = wintypes.BOOL
        _u32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
        _u32.GetAncestor.restype = wintypes.HWND
    except Exception:
        pass


def read_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {"screen_state": "WAITING", "round": {}, "battlefields": [], "hand_cards": [],
                "statistics": {}, "state_machine": {}, "recent_events": [], "alerts": []}


def _fmt(v):
    return "?" if v is None else str(v)


class Dashboard:
    """克制的终端风控制台：等宽、暗色、单绿强调 + 语义红绿；左侧固定 HUD / 右侧滚动事件流。"""
    BG = "#0b0f14"; FG = "#c9d1d9"; DIM = "#5c6773"
    ACCENT = "#3fb950"; RED = "#f85149"; CYAN = "#39c5cf"; YELLOW = "#d29922"; MAGENTA = "#bc8cff"
    COLS = 58
    STATE_TAG = {"BATTLE": "accent", "DRAW_CHOICE": "yellow", "ROUND_TRANSITION": "cyan",
                 "GAME_OVER": "red", "STALLED": "red", "FINAL_READY": "magenta"}

    def __init__(self):
        self.root = tk.Tk()
        self.root.title("shelter-bot · console")
        self.root.configure(bg=self.BG)
        self.root.geometry("1200x780+40+40")
        self.root.minsize(1000, 640)
        self.root.protocol("WM_DELETE_WINDOW", self.root.destroy)
        mono = self._pick_font()
        body = tk.Frame(self.root, bg=self.BG); body.pack(fill="both", expand=True, padx=14, pady=12)
        self.screen = tk.Text(body, bg=self.BG, fg=self.FG, width=self.COLS, relief="flat",
                              highlightthickness=0, borderwidth=0, wrap="none", padx=10, pady=8,
                              spacing1=3, font=(mono, 11), state="disabled", cursor="arrow")
        self.screen.pack(side="left", fill="y")
        tk.Frame(body, bg="#182430", width=1).pack(side="left", fill="y", padx=10)
        self.log = tk.Text(body, bg=self.BG, fg=self.DIM, relief="flat", highlightthickness=0,
                           borderwidth=0, wrap="none", padx=10, pady=8, spacing1=2,
                           font=(mono, 9), state="disabled", cursor="arrow")
        self.log.pack(side="right", fill="both", expand=True)
        for widget in (self.screen, self.log):
            for tag, col in (("accent", self.ACCENT), ("dim", self.DIM), ("fg", self.FG),
                             ("red", self.RED), ("cyan", self.CYAN), ("yellow", self.YELLOW),
                             ("magenta", self.MAGENTA)):
                widget.tag_configure(tag, foreground=col)
        self.root.after(150, self.refresh)

    @staticmethod
    def _pick_font():
        try:
            from tkinter import font as tkfont
            fams = set(tkfont.families())
        except Exception:
            fams = set()
        for name in ("Cascadia Mono", "Cascadia Code", "JetBrains Mono", "Consolas",
                     "DejaVu Sans Mono", "Courier New"):
            if name in fams:
                return name
        return "Consolas"

    @staticmethod
    def _dw(s):
        return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in str(s))

    @classmethod
    def _pad(cls, s, width, right=False):
        s = str(s); gap = max(0, width - cls._dw(s))
        return (" " * gap + s) if right else (s + " " * gap)

    def _rule(self, label):
        head = f"── {label} "
        return head + "─" * max(0, self.COLS - self._dw(head) - 1)

    def refresh(self):
        s = read_state(); st = s.get("statistics", {}); rnd = s.get("round", {})
        rc = rnd.get("current")
        L = self.screen; L.configure(state="normal"); L.delete("1.0", "end")

        def line(*segs):
            for text, tag in segs:
                L.insert("end", text, tag)
            L.insert("end", "\n")

        line(("shelter-bot", "accent"), (" ~ ", "dim"),
             (str(s.get("strategy_version", "")), "dim"), (" _", "accent"))
        state = s.get("screen_state", "—")
        line((self._pad(state, 16), self.STATE_TAG.get(state, "fg")),
             ("R ", "dim"), (f"{_fmt(rc)}/{_fmt(rnd.get('max'))}", "cyan"),
             ("   E ", "dim"), (f"{_fmt(s.get('energy'))}", "cyan"))
        line()
        line((self._rule("STATS"), "accent"))
        line(("  win ", "dim"), (f"{float(st.get('win_rate', 0)) * 100:.0f}%", "fg"),
             (f"  {st.get('wins', 0)}胜 {st.get('losses', 0)}负 {st.get('draws', 0)}平", "dim"),
             ("   3:0 ", "dim"), (f"{st.get('perfect_3_0', 0)}", "yellow"))
        line()
        line((self._rule("BATTLEFIELDS"), "accent"))
        fields = s.get("battlefields", [])
        for i in range(3):
            f = fields[i] if i < len(fields) else None
            idx = (f or {}).get("index", i + 1)
            if (f is None) or (isinstance(rc, int) and idx > rc):
                line((f"  {idx}  ", "dim"), (self._pad("未解锁", 12), "dim"))
                continue
            up, lo = f.get("upper_power"), f.get("lower_power")
            m = (lo - up) if isinstance(lo, int) and isinstance(up, int) else None
            badge, btag = (("—", "dim") if m is None else
                           (f"+{m}", "accent") if m > 0 else
                           (f"{m}", "red") if m < 0 else ("0", "yellow"))
            line((f"  {idx}  ", "dim"), (self._pad(f.get("name") or "战场", 12), "fg"),
                 ("我 ", "dim"), (self._pad(_fmt(lo), 3, True), "accent"),
                 ("  敌 ", "dim"), (self._pad(_fmt(up), 3, True), "red"),
                 ("   ", "dim"), (badge, btag))
        line()
        line((self._rule("HAND"), "accent"))
        cards = s.get("hand_cards", [])
        if not cards:
            line(("  —", "dim"))
        for c in cards:
            named = bool(c.get("name"))
            line(("  · ", "accent"), (self._pad(c.get("name") or "未识别", 12), "fg" if named else "dim"),
                 ("E", "dim"), (self._pad(_fmt(c.get("energy")), 2), "cyan"),
                 (" P", "dim"), (self._pad(_fmt(c.get("power")), 2), "fg"))
        line()
        line((self._rule("ACTION"), "accent"))
        act = s.get("current_action") or {}
        if act.get("card"):
            line(("  ", ""), (str(act.get("card")), "magenta"), (" → ", "dim"),
                 (str(act.get("field", "—")), "fg"), (f"  [F{_fmt(act.get('field_index'))}]", "dim"))
        else:
            line(("  idle", "dim"))
        sm = s.get("state_machine", {})
        line(("  cap ", "dim"), (self._pad(sm.get("capture", "—"), 10), "dim"),
             ("rec ", "dim"), (self._pad(sm.get("recognition", "—"), 16), "dim"),
             ("act ", "dim"), (str(sm.get("action", "—")), "dim"))
        alerts = s.get("alerts", [])[-3:]
        if alerts:
            line(); line((self._rule("ALERTS"), "red"))
            for a in alerts:
                msg = str(a.get("reason", a.get("error", "")) or "")[:22]
                line(("  ! ", "red"), (self._pad(a.get("event", ""), 22), "red"), (msg, "dim"))
        L.configure(state="disabled")

        G = self.log; G.configure(state="normal"); G.delete("1.0", "end")
        for e in s.get("recent_events", [])[-200:]:
            ev = e.get("event", ""); t = (e.get("time", "") or "")[-12:]
            tag = ("accent" if ev in ("play_verified", "game_over") else
                   "red" if ("fail" in ev or "stall" in ev or "error" in ev or
                             ev in ("offline_icon_confirmed", "freeze_suspected", "device_stalled")) else
                   "yellow" if ev in ("draw_choice", "placement_restricted", "play_interrupted") else
                   "cyan" if ev in ("decision", "state_change") else "dim")
            detail = {k: v for k, v in e.items() if k not in ("time", "event")}
            G.insert("end", f"{t} ", "dim")
            G.insert("end", self._pad(ev, 20), tag)
            G.insert("end", json.dumps(detail, ensure_ascii=False)[:80] + "\n", "dim")
        G.see("end"); G.configure(state="disabled")
        self.root.after(200, self.refresh)

    def run(self): self.root.mainloop()


class Overlay:
    def __init__(self, density="compact"):
        self.density = density
        self.root = tk.Tk(); self.root.overrideredirect(True); self.root.attributes("-topmost", True)
        self.root.withdraw()  # 找到 MuMu 客户区后才显示，避免悬浮在桌面左上角
        try: self.root.wm_attributes("-transparentcolor", "#010101")
        except tk.TclError: pass
        self.root.configure(bg="#010101"); self.canvas = tk.Canvas(self.root, bg="#010101", highlightthickness=0); self.canvas.pack(fill="both", expand=True)
        self.hwnd = None; self._wnd_proc = None; self._old_proc = None
        self._cached_state = read_state(); self._state_mtime = 0.0
        self._geometry_cache = None; self._next_geometry = 0.0
        self._shown = False
        self._last_place_dump = 0.0
        self._make_clickthrough(); self.root.after(16, self.refresh)

    def _make_clickthrough(self):
        try:
            user32 = ctypes.windll.user32
            user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            user32.GetAncestor.restype = ctypes.c_void_p
            hwnd = int(user32.GetAncestor(self.root.winfo_id(), 2)) or self.root.winfo_id()
            self.hwnd = hwnd
            GWL_EXSTYLE, GWLP_WNDPROC = -20, -4
            WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x00080000, 0x00000020
            WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x08000000, 0x00000080
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                  ex | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            # Tk 的 transparentcolor 不是所有 Windows 版本都能作用到 Canvas，
            # 因此再用原生色键明确抠除 #010101。
            user32.SetLayeredWindowAttributes(hwnd, 0x010101, 0, 0x00000001)
            # 末位 0x0020 = SWP_FRAMECHANGED，让上面的扩展样式立即生效。
            user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0003 | 0x0010 | 0x0040 | 0x0020)

            # WS_EX_TRANSPARENT 主要影响绘制顺序；命中测试返回 HTTRANSPARENT
            # 才能让鼠标事件真正落到 MuMu 窗口。
            WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p,
                                         ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
            user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.GetWindowLongPtrW.restype = ctypes.c_void_p
            user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            user32.SetWindowLongPtrW.restype = ctypes.c_void_p
            user32.CallWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
                                               ctypes.c_size_t, ctypes.c_ssize_t]
            user32.CallWindowProcW.restype = ctypes.c_ssize_t
            old = user32.GetWindowLongPtrW(hwnd, GWLP_WNDPROC)
            self._old_proc = old
            @WNDPROC
            def proc(h, msg, wparam, lparam):
                if msg == 0x0084:  # WM_NCHITTEST
                    return -1          # HTTRANSPARENT
                return user32.CallWindowProcW(old, h, msg, wparam, lparam)
            self._wnd_proc = proc
            user32.SetWindowLongPtrW(hwnd, GWLP_WNDPROC, ctypes.cast(proc, ctypes.c_void_p))
        except Exception as error:
            # 记录到状态文件旁边，避免叠加层异常时完全无提示。
            try:
                (ROOT / "visualization" / "overlay_error.log").write_text(str(error), encoding="utf-8")
            except Exception:
                pass

    def _reassert_clickthrough(self):
        """deiconify 后重贴扩展样式：确保整窗（含已绘制面板）鼠标穿透到下方 MuMu。"""
        try:
            if not self.hwnd:
                return
            user32 = ctypes.windll.user32
            GWL_EXSTYLE = -20
            WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x00080000, 0x00000020
            WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x08000000, 0x00000080
            ex = user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE,
                                  ex | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            user32.SetLayeredWindowAttributes(self.hwnd, 0x010101, 0, 0x00000001)
            # HWND_TOPMOST + NOMOVE|NOSIZE|NOACTIVATE|SHOWWINDOW|FRAMECHANGED
            user32.SetWindowPos(self.hwnd, -1, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010 | 0x0040 | 0x0020)
        except Exception:
            pass

    def _place_overlay(self, x: int, y: int, width: int, height: int) -> None:
        """Place at an absolute virtual-desktop coordinate, including negatives."""
        if os.name == "nt":
            try:
                user32 = ctypes.windll.user32
                # 关键：定位/置顶必须作用在“顶层窗口”上。__init__（withdraw 未实现时）取到的
                # 句柄常是内层内容窗口，对它 SetWindowPos 无效 → 窗口卡在 (0,0)。此处窗口已实现，
                # 重新取顶层祖先再定位，并回填 self.hwnd 供置顶/穿透/诊断复用。
                top = user32.GetAncestor(self.root.winfo_id(), 2) or self.root.winfo_id()
                self.hwnd = top
                user32.SetWindowPos(top, -1, int(x), int(y), int(width), int(height),
                                    0x0010 | 0x0040)  # HWND_TOPMOST, SWP_NOACTIVATE|SHOWWINDOW
                return
            except Exception:
                pass
        self.root.geometry(f"{width}x{height}+{max(0, x)}+{max(0, y)}")

    def _find_mumu(self):
        try:
            import win32gui
            import win32process
            try:
                import psutil
            except Exception:
                psutil = None
            candidates = []
            def inspect(h, _):
                if not win32gui.IsWindowVisible(h):
                    return
                title = win32gui.GetWindowText(h) or ""
                cls = win32gui.GetClassName(h) or ""
                android_title = "\u5b89\u5353" in title
                try:
                    pid = win32process.GetWindowThreadProcessId(h)[1]
                    pname = psutil.Process(pid).name() if psutil else self._process_name_ctypes(h)
                except Exception:
                    pname = self._process_name_ctypes(h)
                key = (title + " " + cls + " " + pname).lower()
                score = sum(x in key for x in ("mumu", "网易", "nemu", "emulator", "模拟器"))
                try:
                    l, t, r, b = win32gui.GetWindowRect(h)
                    width, height = r-l, b-t
                    ratio = width / max(1, height)
                    # 无标题栏/本地化标题时，使用手机模拟器常见的竖屏或横屏比例兜底。
                    portrait_like = abs(ratio - 720/1280) < 0.10
                    landscape_like = abs(ratio - 1280/720) < 0.16
                    excluded = any(x in key for x in (
                        "pycharm", "python", "codex", "code", "taskbar", "shelter-bot", "console",
                        "explorer", "program manager", "chrome", "edge", "firefox",
                        "powershell", "cmd", "terminal", "设置"))
                    # 宽高比只参与排序，不能作为身份依据；否则 MuMu 最小化时
                    # 16:9 的桌面或普通窗口可能被选中，叠加层就会铺满屏幕。
                    qualifies = ((TARGET_HINT in key) if TARGET_HINT
                                 else (bool(score) and android_title))
                    if width > 300 and height > 300 and not excluded and qualifies:
                        candidates.append((score, int(portrait_like or landscape_like), width*height, h))
                except Exception:
                    pass
            win32gui.EnumWindows(inspect, None)
            best = max(candidates, key=lambda x: (x[0], x[1], x[2]))[3] if candidates else None
            self._dump_targets(best)
            return best
        except Exception:
            return self._find_mumu_ctypes()

    @staticmethod
    def _dump_targets(chosen) -> None:
        """把所有可见大窗口(标题/类名/进程/坐标)写盘并标注选中项；纯 ctypes，不依赖 pywin32。"""
        try:
            user32 = ctypes.windll.user32
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            rows = []
            chosen_int = int(chosen) if chosen else 0
            CALLBACK = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def visit(hwnd, _):
                try:
                    if not user32.IsWindowVisible(hwnd):
                        return True
                    rect = wintypes.RECT()
                    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                        return True
                    width, height = rect.right - rect.left, rect.bottom - rect.top
                    if width < 300 or height < 300:
                        return True
                    n = user32.GetWindowTextLengthW(hwnd)
                    tbuf = ctypes.create_unicode_buffer(max(1, n + 1))
                    user32.GetWindowTextW(hwnd, tbuf, n + 1)
                    cbuf = ctypes.create_unicode_buffer(256)
                    user32.GetClassNameW(hwnd, cbuf, 256)
                    rows.append({"hwnd": int(hwnd), "title": tbuf.value, "class": cbuf.value,
                                 "process": Overlay._process_name_ctypes(hwnd),
                                 "rect": [rect.left, rect.top, rect.right, rect.bottom],
                                 "chosen": int(hwnd) == chosen_int})
                except Exception:
                    pass
                return True

            cb = CALLBACK(visit); user32.EnumWindows(cb, 0)
            (ROOT / "visualization" / "overlay_target.json").write_text(
                json.dumps({"target_hint": TARGET_HINT or None, "windows": rows},
                           ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def _process_name_ctypes(hwnd) -> str:
        """Read a window owner's executable without psutil/pywin32."""
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                            wintypes.LPWSTR,
                                                            ctypes.POINTER(wintypes.DWORD)]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            process = kernel32.OpenProcess(0x1000, False, pid.value)
            if not process:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(len(buf))
                if kernel32.QueryFullProcessImageNameW(process, 0, buf, ctypes.byref(size)):
                    return Path(buf.value).name
            finally:
                kernel32.CloseHandle(process)
        except Exception:
            pass
        return ""

    @staticmethod
    def _find_mumu_ctypes():
        """pywin32 不在 PyCharm 虚拟环境时的纯 ctypes 窗口发现。"""
        try:
            user32 = ctypes.windll.user32
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            candidates = []
            CALLBACK = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def inspect(hwnd, _):
                if not user32.IsWindowVisible(hwnd):
                    return True
                n = user32.GetWindowTextLengthW(hwnd)
                title_buf = ctypes.create_unicode_buffer(max(1, n + 1)); user32.GetWindowTextW(hwnd, title_buf, n + 1)
                cls_buf = ctypes.create_unicode_buffer(256); user32.GetClassNameW(hwnd, cls_buf, 256)
                android_title = "\u5b89\u5353" in title_buf.value
                pname = Overlay._process_name_ctypes(hwnd)
                key = (title_buf.value + " " + cls_buf.value + " " + pname).lower()
                score = sum(x in key for x in ("mumu", "网易", "nemu", "emulator", "模拟器"))
                rect = wintypes.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                width, height = rect.right-rect.left, rect.bottom-rect.top
                ratio = width / max(1, height)
                portrait = abs(ratio - 720/1280) < .10
                landscape = abs(ratio - 1280/720) < .16
                excluded = any(x in key for x in (
                    "pycharm", "python", "codex", "code", "taskbar", "shelter-bot", "console",
                    "explorer", "program manager", "chrome", "edge", "firefox",
                    "powershell", "cmd", "terminal", "设置"))
                qualifies = ((TARGET_HINT in key) if TARGET_HINT
                             else (bool(score) and android_title))
                if width > 300 and height > 300 and not excluded and qualifies:
                    candidates.append((score, int(portrait or landscape), width*height, hwnd))
                return True
            cb = CALLBACK(inspect); user32.EnumWindows(cb, 0)
            best = max(candidates, key=lambda x: (x[0], x[1], x[2]))[3] if candidates else None
            Overlay._dump_targets(best)
            return best
        except Exception:
            return None

    def _geometry(self, target_ratio=720/1280):
        try:
            import win32gui
            h = self._find_mumu()
            if not h:
                return None
            # MuMu 顶层常含工具栏/边框，优先选其内部接近 720×1280 的渲染子窗口。
            windows = [h]
            try:
                win32gui.EnumChildWindows(h, lambda c, _: windows.append(c), None)
            except Exception:
                pass
            candidates = []
            for w in windows:
                try:
                    l, t, r, b = win32gui.GetClientRect(w)
                    width, height = r-l, b-t
                    if width < 300 or height < 300:
                        continue
                    p = win32gui.ClientToScreen(w, (0, 0))
                    ratio = width / height
                    candidates.append((abs(ratio-target_ratio), -(width*height), p[0], p[1], width, height))
                except Exception:
                    continue
            if not candidates:
                return None
            _, _, x, y, width, height = min(candidates)
            return x, y, width, height
        except Exception:
            return self._geometry_ctypes(self._find_mumu_ctypes(), target_ratio)

    @staticmethod
    def _geometry_ctypes(hwnd, target_ratio):
        if not hwnd:
            return None
        try:
            user32 = ctypes.windll.user32
            user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            windows = [hwnd]
            CALLBACK = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def child(hwnd2, _):
                windows.append(hwnd2); return True
            child_cb = CALLBACK(child); user32.EnumChildWindows(hwnd, child_cb, 0)
            candidates = []
            for window in windows:
                if not user32.IsWindowVisible(window):
                    continue
                rect = wintypes.RECT()
                if not user32.GetClientRect(window, ctypes.byref(rect)):
                    continue
                width, height = rect.right-rect.left, rect.bottom-rect.top
                if width < 300 or height < 300:
                    continue
                point = wintypes.POINT(0, 0)
                if not user32.ClientToScreen(window, ctypes.byref(point)):
                    continue
                candidates.append((abs(width/height-target_ratio), -(width*height),
                                   point.x, point.y, width, height))
            if not candidates:
                return None
            _, _, x, y, width, height = min(candidates)
            return x, y, width, height
        except Exception:
            return None

    def refresh(self):
        try:
            # 只在“代理正在发布新状态”时显示：状态文件超 5s 未更新（没在对局/没开模拟器）
            # 就隐藏，避免空霸屏。高频绘制，仅在 mtime 变化时才重读文件。
            fresh = False
            try:
                stat = STATE.stat()
                if stat.st_mtime_ns != self._state_mtime:
                    self._cached_state = read_state(); self._state_mtime = stat.st_mtime_ns
                fresh = (time.time() - stat.st_mtime) < 5.0
            except OSError:
                fresh = False
            s = self._cached_state
            resolution = s.get("resolution") or [720, 1280]
            target_ratio = float(resolution[0]) / max(1, float(resolution[1]))
            now = time.monotonic()
            if fresh and now >= self._next_geometry:
                self._geometry_cache = self._geometry(target_ratio)
                self._next_geometry = now + 0.3
            geometry = self._geometry_cache if fresh else None
            if geometry is None:
                if self._shown:
                    self.root.withdraw(); self._shown = False
                self.root.after(150, self.refresh)
                return
            self.root.deiconify()
            if not self._shown:                       # 隐藏→显示：重贴穿透样式（deiconify 会重置）
                self._reassert_clickthrough()
                self._shown = True
            x, y, w, h = geometry
            self._place_overlay(x, y, w, h)
            base_w, base_h = float(resolution[0]), float(resolution[1])
            C = self.canvas; C.update_idletasks()
            cw = C.winfo_width() if C.winfo_width() > 1 else w
            ch = C.winfo_height() if C.winfo_height() > 1 else h
            # 用画布真实像素算缩放：Tk 在混合 DPI 下可能对画布另作缩放，以画布为准可让绘制
            # 始终铺满窗口、与下方 MuMu 对齐（而不是假设画布尺寸=MuMu 物理尺寸）。
            sx, sy = cw / base_w, ch / base_h; C.delete("all")
            if self.hwnd and time.time() - self._last_place_dump > 1.0:
                self._last_place_dump = time.time()          # 落位诊断：对齐问题一看三组坐标即知
                try:
                    user32 = ctypes.windll.user32
                    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
                    wr = wintypes.RECT(); user32.GetWindowRect(self.hwnd, ctypes.byref(wr))
                    (ROOT / "visualization" / "overlay_place.json").write_text(json.dumps({
                        "mumu_client_xywh": [x, y, w, h], "canvas_wh": [cw, ch],
                        "overlay_window_rect": [wr.left, wr.top, wr.right, wr.bottom],
                    }, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
            def rect(box, color, width=2):
                if not box or len(box) < 4: return
                C.create_rectangle(box[0]*sx, box[1]*sy, box[2]*sx, box[3]*sy,
                                   outline=color, width=width)
            def txt(x0, y0, t, color="#ffffff", size=11, anchor="nw"):
                # 黑色描边提升在游戏背景上的可读性。
                C.create_text(x0*sx, y0*sy, text=str(t), fill=color, anchor=anchor,
                              font=("Segoe UI", max(7, int(size*min(sx, sy))), "bold"),
                              width=0, justify="left",
                              **({"stroke_width": 2, "stroke_fill": "#070b12"} if False else {}))
            def label(x0, y0, text, color, width=160, height=24):
                # 外长方形 + 内小长方形(留边距) + 文本在内框居中
                px, py = x0*sx, y0*sy; bw, bh = width*sx, height*sy
                C.create_rectangle(px, py, px+bw, py+bh, fill="#08111f", outline=color, width=1)
                C.create_rectangle(px+4*sx, py+4*sy, px+bw-4*sx, py+bh-4*sy, outline=color, width=1)
                C.create_text(px+bw/2, py+bh/2, text=text, fill=color, anchor="center",
                              font=("Segoe UI", max(7, int(10*min(sx,sy))), "bold"))

            def roi_label(roi, text, color):
                # 用 ROI 本身作外长方形，内缩出小长方形，文本在小长方形内居中
                if not roi or len(roi) < 4: return
                x1, y1, x2, y2 = roi
                C.create_rectangle(x1*sx, y1*sy, x2*sx, y2*sy, outline=color, width=2)
                C.create_rectangle((x1+5)*sx, (y1+5)*sy, (x2-5)*sx, (y2-5)*sy, outline=color, width=1)
                C.create_text((x1+x2)/2*sx, (y1+y2)/2*sy, text=text, fill=color, anchor="center",
                              font=("Segoe UI", max(8, int(12*min(sx,sy))), "bold"))
            def circle(cx, cy, r, color, text_value=None):
                C.create_oval((cx-r)*sx,(cy-r)*sy,(cx+r)*sx,(cy+r)*sy,outline=color,width=2)
                if text_value is not None: txt(cx, cy, text_value, color, 9, "center")
            state = s.get("screen_state", "WAITING")
            rnd = s.get("round", {}); rc = rnd.get("current")
            status_color = {"BATTLE":"#38e58c", "DRAW_CHOICE":"#f6c85f",
                            "ROUND_TRANSITION":"#55b7ff", "GAME_OVER":"#ff6680",
                            "STALLED":"#ff4d6d", "FINAL_READY":"#bd7cff"}.get(state, "#aeb8c8")
            if state in ("GAME_OVER", "FINAL_READY"):
                # 结算/准备点击阶段保持鼠标穿透，但不绘制结束统计或 GAME_OVER 文本。
                self.root.after(16, self.refresh)
                return
            # 状态机改为左上角一小块，不横向铺满。
            hud_w = 150
            C.create_rectangle(8*sx, 8*sy, (8+hud_w)*sx, 44*sy,
                               fill="#07101d", outline=status_color, width=2)
            txt(8+hud_w/2, 26, str(state), status_color, 12, "center")

            def unlocked(field):
                idx = field.get("index", 9)
                if isinstance(rc, int):
                    return idx <= rc            # 战场 i 在第 i 回合解锁
                return isinstance(field.get("upper_power"), int) or isinstance(field.get("lower_power"), int)

            if state == "BATTLE":
                # 回合/能量标签贴在各自 ROI（外框内套小框，文本居中）
                roi_label(s.get("round_roi") or [270,20,455,85],
                          f"R {_fmt(rc)}/{_fmt(rnd.get('max'))}", "#39e58c")
                roi_label(s.get("energy_roi") or [325,1160,400,1250],
                          f"E {_fmt(s.get('energy'))}", "#39d7ff")
                rect(s.get("hand_roi"), "#d27cff", 2)
                for idx, box in enumerate(s.get("opponent_board_rois", []), 1):
                    if isinstance(rc, int) and idx > rc:     # 未解锁战场：对手 ROI 也不画
                        continue
                    rect(box, "#ff667d", 2)
                    if self.density == "full": label(box[0], box[1], f"OPP ROI {idx}", "#ff667d", 100)
                for f in s.get("battlefields", []):
                    if not unlocked(f):                       # 未解锁战场不绘制
                        continue
                    fcolor = "#38e58c" if isinstance(f.get("lower_power"), int) and isinstance(f.get("upper_power"), int) and f["lower_power"] > f["upper_power"] else "#ff667d"
                    rect(f.get("battlefield_rect"), fcolor, 2); rect(f.get("name_roi"), "#ffae57", 2); rect(f.get("drop_rect"), "#ffd34d", 3)
                    up, lo = f.get("upper_power"), f.get("lower_power")
                    margin = lo-up if isinstance(lo,int) and isinstance(up,int) else "?"
                    drop=f.get("drop_rect",[0,0,0,0])
                    if self.density == "full":
                        label(drop[0]+3, drop[1]+3, f"{f.get('name') or 'FIELD'}  {up}/{lo}  Δ{margin}", fcolor, 190)
                    else:
                        txt(drop[0]+5, drop[1]+5, f"F{f.get('index','?')} {f.get('name') or ''} {up}/{lo} Δ{margin}", fcolor, 8)
                    if f.get("upper_power_center"): circle(*f["upper_power_center"], 18, "#ff667d", up)
                    if f.get("lower_power_center"): circle(*f["lower_power_center"], 18, "#38e58c", lo)
                for card in s.get("opponent_board_cards", []):
                    bf = card.get("battlefield")
                    if isinstance(rc, int) and isinstance(bf, int) and bf > rc:
                        continue
                    rect(card.get("bbox"), "#ff667d", 2)
                    if card.get("name"):
                        b=card.get("bbox",[0,0,0,0]); txt((b[0]+b[2])/2, b[1]-10, card["name"], "#ffb3c0", 8, "center")
                for card in s.get("friendly_board_cards", []):
                    bf = card.get("battlefield")
                    if isinstance(rc, int) and isinstance(bf, int) and bf > rc:
                        continue
                    rect(card.get("bbox"), "#38e58c", 2)
                for card in s.get("hand_cards", []):
                    b=card.get("bbox",[0,0,0,0]); rect(b, "#d27cff", 2)
                    nm = card.get("name") or "?"
                    if self.density == "full":
                        label(b[0], max(0,b[1]-24), f"{nm} E{_fmt(card.get('energy'))} P{_fmt(card.get('power'))}", "#e3b3ff", 150)
                    else:
                        txt((b[0]+b[2])/2, max(6, b[1]-12), nm, "#e3b3ff", 9, "center")  # 补回英雄名
                candidates=s.get("candidate_actions",[])[:3]
                if candidates and self.density == "full":
                    C.create_rectangle(12*sx, 118*sy, 285*sx, (128+25*len(candidates))*sy, fill="#07101d", outline="#c88cff", width=2)
                    txt(20,124,"TOP ACTIONS", "#c88cff",9)
                    for i,cand in enumerate(candidates):
                        txt(20,145+23*i,f"{i+1}. {cand.get('card','?')} -> F{cand.get('field_index','?')}  S{cand.get('score','?')}","#e8edf7",8)
            elif state == "DRAW_CHOICE":
                # 抽卡页只绘制抽卡区域，并标出候选英雄名。
                opts = s.get("draw_options", [])
                for i, box in enumerate(((76,555,206,736),(296,555,426,736),(516,555,646,736))):
                    rect(box, "#f6c85f", 3)
                    nm = opts[i].get("name") if i < len(opts) else None
                    label(box[0], box[1]-28, f"{i+1}. {nm or '?'}", "#f6c85f", 130)
                label(230, 770, "DRAW CHOICE", "#f6c85f", 180)
            else:
                # 开始页/过渡页/断联页只显示状态，不绘制战斗区域。
                C.create_rectangle(95*sx, 500*sy, (base_w-95)*sx, 650*sy, fill="#07101d", outline=status_color, width=3)
                txt(base_w/2, 535, state, status_color, 22, "center")
                if s.get("alerts"): txt(base_w/2, 590, s["alerts"][-1].get("event",""), "#ff6680", 11, "center")
        except Exception as error:
            try:
                (ROOT / "visualization" / "overlay_error.log").write_text(str(error), encoding="utf-8")
            except Exception:
                pass
        self.root.after(16, self.refresh)

    def run(self): self.root.mainloop()


def main():
    p=argparse.ArgumentParser(); p.add_argument("--dashboard",action="store_true"); p.add_argument("--overlay",action="store_true"); p.add_argument("--both",action="store_true"); p.add_argument("--density",choices=("compact","full"),default="compact"); a=p.parse_args()
    if not (a.dashboard or a.overlay or a.both): a.both=True
    if a.both:
        # Tk 主循环只能在一个线程中运行；先开控制台，叠加层作为子进程。
        import subprocess
        child = subprocess.Popen([sys.executable, __file__, "--overlay", "--density", a.density], creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        dashboard = Dashboard()
        dashboard.root.protocol("WM_DELETE_WINDOW", lambda: (child.terminate(), dashboard.root.destroy()))
        dashboard.run()
    elif a.dashboard: Dashboard().run()
    else: Overlay(a.density).run()

if __name__ == "__main__": main()
