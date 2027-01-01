# -*- coding: utf-8 -*-
"""电池充电上限 — 机械革命/同方(Uniwill)笔记本 EC 充电上限设置。

最终方案(已实测持久化):
  1) 写 0x07B9 = <上限%>           设置实时上限
  2) 临时写 0x07C3 = 0x04 停 2.5 秒再恢复原值
     —— 让固件在这几秒里把实时上限抄进存储区(0x087F),
        之后门控由存储值维持,重启/关机/拔电源都不丢,不需要任何后台程序。
  取消:上限写 0,再走一次同样的"临时开门控"让存储值也归零,门控自动回落。

注意(踩过的坑):
  - 判断是否生效要看 0x0742 的 bit2,但它有滞后,写入后需等几秒再读;
  - 取消时若只关 0x0770 而不清 0x07B9,电池会被卡住不充电;
  - 本程序不写 ROMID(0x0770),不改任何身份字节。
"""
import ctypes
import struct
import sys
import time
import tkinter as tk

# ---------- EC 访问 ----------
IOCTL_EC_READ = 0x9C40A488
IOCTL_EC_WRITE = 0x9C40A48C
DEVICE_PATHS = ["\\\\.\\ACPIDriver", "\\\\.\\ACPIH"]
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_RW = 0x3
OPEN_EXISTING = 3

REG_ROMID = 0x0770
REG_PLATFORM = 0x07C3
REG_GATE = 0x0742
REG_LIMIT = 0x07B9
STORE_MAGIC = 0x04        # 临时写入的值:让固件的门控条件成立
STORE_HOLD_SEC = 2.5      # 保持时长:给固件控制循环(每秒一次)留足执行时间
GATE_SETTLE_SEC = 7.0     # 之后等待门控位更新

LIMIT_CHOICES = [50, 60, 70, 80, 90, 100]

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateFileW.restype = ctypes.c_void_p
kernel32.DeviceIoControl.restype = ctypes.c_bool
kernel32.CloseHandle.restype = ctypes.c_bool


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_byte), ("BatteryFlag", ctypes.c_byte),
                ("BatteryLifePercent", ctypes.c_byte), ("SystemStatusFlag", ctypes.c_byte),
                ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]


def _open_driver():
    for path in DEVICE_PATHS:
        h = kernel32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE,
                                 FILE_SHARE_RW, None, OPEN_EXISTING, 0, None)
        if h and h != ctypes.c_void_p(-1).value:
            return h
    return None


def _ec_read(h, addr):
    inb = (ctypes.c_ubyte * 4).from_buffer_copy(struct.pack("<I", addr))
    outb = (ctypes.c_ubyte * 4)()
    ret = ctypes.c_ulong(0)
    if not kernel32.DeviceIoControl(h, IOCTL_EC_READ, inb, 4, outb, 4,
                                    ctypes.byref(ret), None):
        raise OSError(ctypes.get_last_error())
    return struct.unpack("<I", bytes(outb))[0] & 0xFF


def _ec_write(h, addr, val):
    inb = (ctypes.c_ubyte * 8).from_buffer_copy(struct.pack("<II", addr, val))
    outb = (ctypes.c_ubyte * 4)()
    ret = ctypes.c_ulong(0)
    kernel32.DeviceIoControl(h, IOCTL_EC_WRITE, inb, 8, outb, 4,
                             ctypes.byref(ret), None)


def read_state():
    st = {"error": None, "pct": None, "ac": None, "charging": None,
          "limit": None, "gate": None, "romid": None, "platform": None}
    sps = SYSTEM_POWER_STATUS()
    if kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
        st["pct"] = sps.BatteryLifePercent if sps.BatteryLifePercent != 255 else None
        st["ac"] = sps.ACLineStatus == 1
        st["charging"] = bool(sps.BatteryFlag & 8) and sps.BatteryFlag != 255
    h = _open_driver()
    if h is None:
        st["error"] = "无法打开 EC 通道(未找到 UWACPIDriver 设备)"
        return st
    try:
        st["limit"] = _ec_read(h, REG_LIMIT) & 0x7F
        st["gate"] = (_ec_read(h, REG_GATE) >> 2) & 1
        st["romid"] = _ec_read(h, REG_ROMID)
        st["platform"] = _ec_read(h, REG_PLATFORM)
    except OSError as exc:
        st["error"] = f"EC 读取失败(err={exc})"
    finally:
        kernel32.CloseHandle(h)
    return st


def _store_trigger(h):
    """临时开门控 2.5 秒,让固件把当前实时上限抄进存储区;然后恢复平台值。

    返回 (是否成功恢复, 恢复后的平台值)。
    """
    if _ec_read(h, REG_PLATFORM) in (STORE_MAGIC, 5):
        return True, _ec_read(h, REG_PLATFORM)      # 门控本来就开着,无需临时改动
    original = _ec_read(h, REG_PLATFORM)
    _ec_write(h, REG_PLATFORM, STORE_MAGIC)
    time.sleep(STORE_HOLD_SEC)
    _ec_write(h, REG_PLATFORM, original)
    time.sleep(0.3)
    restored = _ec_read(h, REG_PLATFORM)
    if restored != original:                        # 恢复失败重试一次
        _ec_write(h, REG_PLATFORM, original)
        time.sleep(0.5)
        restored = _ec_read(h, REG_PLATFORM)
    return restored == original, restored


def apply_limit(limit):
    """设置上限:写实时上限 -> 触发固件存储 -> 等门控置位。返回 (成功?, 说明)"""
    h = _open_driver()
    if h is None:
        return False, "无法打开 EC 通道"
    try:
        _ec_write(h, REG_LIMIT, limit & 0x7F)
        ok, plat = _store_trigger(h)
        if not ok:
            return False, f"平台寄存器(0x07C3)恢复失败,当前值 {plat:#04x},请手动检查"
        time.sleep(GATE_SETTLE_SEC)
        gate = (_ec_read(h, REG_GATE) >> 2) & 1
        live = _ec_read(h, REG_LIMIT) & 0x7F
        if gate != 1:
            return False, "写入完成,但门控未置位(固件可能未响应),请重试一次"
        if live != limit:
            return False, f"上限被固件改成了 {live}%,未达到 {limit}%"
        return True, f"已设为 {limit}% 并写入固件(重启/关机都不失效)"
    except OSError as exc:
        return False, f"EC 写入失败(err={exc})"
    finally:
        kernel32.CloseHandle(h)


def clear_limit():
    """取消上限:实时上限归零 -> 触发存储 -> 等门控回落。返回 (成功?, 说明)"""
    h = _open_driver()
    if h is None:
        return False, "无法打开 EC 通道"
    try:
        _ec_write(h, REG_LIMIT, 0x00)
        ok, plat = _store_trigger(h)
        if not ok:
            return False, f"平台寄存器(0x07C3)恢复失败,当前值 {plat:#04x},请手动检查"
        time.sleep(GATE_SETTLE_SEC)
        gate = (_ec_read(h, REG_GATE) >> 2) & 1
        if gate == 1:
            return False, "已解除上限,但门控未回落;电池仍可能受限,请再点一次"
        return True, "已取消限充,电池恢复充满"
    except OSError as exc:
        return False, f"EC 写入失败(err={exc})"
    finally:
        kernel32.CloseHandle(h)


# ---------- 界面（原创 Fluent 浅色 + 深色侧栏，高 DPI） ----------
import os
import threading
import customtkinter as ctk

ctk.set_appearance_mode("light")
ctk.set_default_color_theme("blue")

APP_VERSION = "1.5"

FONT = "Microsoft YaHei UI"
BG = "#F3F5FA"
SURFACE = "#FFFFFF"
INK = "#111827"
MUTED = "#6B7280"
DIM = "#9CA3AF"
BORDER = "#E5E7EB"
SOFT = "#F8FAFC"
ACCENT = "#4F46E5"
ACCENT_HOVER = "#4338CA"
ACCENT_SOFT = "#EEF2FF"
ACCENT_BORDER = "#C7D2FE"
GREEN = "#059669"
GREEN_SOFT = "#ECFDF5"
GREEN_BORDER = "#A7F3D0"
AMBER = "#D97706"
AMBER_SOFT = "#FFFBEB"
AMBER_BORDER = "#FDE68A"
BLUE = "#2563EB"
BLUE_SOFT = "#EFF6FF"
BLUE_BORDER = "#BFDBFE"
RED = "#DC2626"
RED_SOFT = "#FEF2F2"
RED_BORDER = "#FECACA"
SIDEBAR = "#0B1324"
SIDEBAR_TEXT = "#F8FAFC"
SIDEBAR_MUTED = "#94A3B8"
SIDEBAR_ACCENT = "#818CF8"

LIMIT_LABELS = {
    50: "极致防鼓包",
    60: "原厂工作站",
    70: "长效均衡",
    80: "官方平衡",
    90: "准满电通勤",
    100: "恢复充满",
}

STATE_DIR = os.path.dirname(os.path.abspath(__file__))
TARGET_FILE = os.path.join(STATE_DIR, "target_limit.txt")


def _write_target(value):
    try:
        with open(TARGET_FILE, "w", encoding="utf-8") as f:
            f.write(str(int(value)))
    except Exception:
        pass


class App(ctk.CTk):
    def __init__(self):
        super().__init__(fg_color=BG)
        self.title("电池养护 · 充电上限")
        self.geometry("1040x730")
        self.minsize(1000, 700)
        self.configure(fg_color=BG)
        icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "battery_limit.ico")
        if os.path.exists(icon):
            try:
                self.iconbitmap(icon)
            except Exception:
                pass

        self._busy = False
        self._flash = ""
        self._flash_color = GREEN
        self.pending = 80
        self.slider = None
        self._build()
        self.after(120, self.refresh)

    # ---------- 布局 ----------
    def _build(self):
        root = ctk.CTkFrame(self, fg_color=BG)
        root.pack(fill="both", expand=True, padx=24, pady=24)
        root.grid_columnconfigure(0, weight=0, minsize=292)
        root.grid_columnconfigure(1, weight=1)
        root.grid_rowconfigure(0, weight=1)

        # ===== 深色侧栏：核心上限 =====
        side = ctk.CTkFrame(root, fg_color=SIDEBAR, corner_radius=26)
        side.grid(row=0, column=0, sticky="nsew", padx=(0, 18))
        side.grid_columnconfigure(0, weight=1)
        side.grid_rowconfigure(5, weight=1)

        brand = ctk.CTkFrame(side, fg_color="transparent")
        brand.grid(row=0, column=0, sticky="ew", padx=26, pady=(24, 0))
        ctk.CTkLabel(
            brand, text=f"BATTERY CARE  ·  v{APP_VERSION}", text_color=SIDEBAR_ACCENT,
            font=ctk.CTkFont(family="Bahnschrift", size=13, weight="bold"),
        ).pack(side="left")
        ctk.CTkLabel(
            brand, text="●  本地固件", text_color="#34D399",
            font=ctk.CTkFont(family=FONT, size=11, weight="bold"),
        ).pack(side="right")

        ctk.CTkLabel(
            side, text="当前充电上限", text_color=SIDEBAR_MUTED,
            font=ctk.CTkFont(family=FONT, size=13),
        ).grid(row=1, column=0, sticky="w", padx=26, pady=(32, 0))

        self.side_limit = ctk.CTkLabel(
            side, text="—", text_color=SIDEBAR_TEXT,
            font=ctk.CTkFont(family="Bahnschrift", size=74, weight="bold"),
        )
        self.side_limit.grid(row=2, column=0, sticky="w", padx=22, pady=(0, 0))

        self.side_bar = ctk.CTkProgressBar(
            side, width=226, height=12, corner_radius=6,
            fg_color="#1E293B", progress_color="#818CF8",
        )
        self.side_bar.set(0)
        self.side_bar.grid(row=3, column=0, sticky="w", padx=26, pady=(2, 0))

        self.side_caption = ctk.CTkLabel(
            side, text="正在读取 EC…", text_color=SIDEBAR_MUTED,
            font=ctk.CTkFont(family=FONT, size=12),
            anchor="w", justify="left", wraplength=228,
        )
        self.side_caption.grid(row=4, column=0, sticky="w", padx=26, pady=(16, 0))

        # 底部特性列表
        features = ctk.CTkFrame(side, fg_color="#111C33", corner_radius=18)
        features.grid(row=6, column=0, sticky="ew", padx=20, pady=(0, 18))
        features.grid_columnconfigure(1, weight=1)
        rows = [
            ("01", "重启不丢失", "登录守护自动恢复门控"),
            ("02", "后台轻量守护", "约 1 秒心跳，免管理员"),
            ("03", "随时可恢复", "一键清除上限，恢复 100%"),
        ]
        for i, (num, title, sub) in enumerate(rows):
            ctk.CTkLabel(
                features, text=num, width=34, height=34, corner_radius=10,
                fg_color="#1E2A44", text_color=SIDEBAR_ACCENT,
                font=ctk.CTkFont(family="Bahnschrift", size=13, weight="bold"),
            ).grid(row=i, column=0, padx=(14, 10), pady=(12 if i == 0 else 6, 12 if i == 2 else 6), sticky="n")
            box = ctk.CTkFrame(features, fg_color="transparent")
            box.grid(row=i, column=1, sticky="w", pady=(10 if i == 0 else 4, 10 if i == 2 else 4))
            ctk.CTkLabel(
                box, text=title, text_color=SIDEBAR_TEXT,
                font=ctk.CTkFont(family=FONT, size=12, weight="bold"),
            ).pack(anchor="w")
            ctk.CTkLabel(
                box, text=sub, text_color=SIDEBAR_MUTED,
                font=ctk.CTkFont(family=FONT, size=10),
            ).pack(anchor="w", pady=(1, 0))

        ctk.CTkLabel(
            side, text="EC  0x07B9 实时上限  ·  0x07C3 平台门控",
            text_color="#475569", font=ctk.CTkFont(family=FONT, size=10),
        ).grid(row=7, column=0, pady=(0, 20))

        # ===== 右侧主区 =====
        right = ctk.CTkFrame(root, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(3, weight=1)

        # Header
        header = ctk.CTkFrame(right, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(2, 14))
        header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header, text="充电控制", text_color=INK,
            font=ctk.CTkFont(family=FONT, size=26, weight="bold"),
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            header, text="设定上限后写入 EC，由固件接管充电回路",
            text_color=MUTED, font=ctk.CTkFont(family=FONT, size=12),
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        self.badge = ctk.CTkFrame(
            header, fg_color=GREEN_SOFT, corner_radius=18,
            border_width=1, border_color=GREEN_BORDER,
        )
        self.badge.grid(row=0, column=1, rowspan=2, sticky="e")
        self.badge_label = ctk.CTkLabel(
            self.badge, text="● 限充保护中", text_color=GREEN,
            font=ctk.CTkFont(family=FONT, size=12, weight="bold"),
        )
        self.badge_label.pack(padx=16, pady=8)

        # 流程卡：现在 → 目标 → 供电
        flow = ctk.CTkFrame(
            right, fg_color=SURFACE, corner_radius=20,
            border_width=1, border_color=BORDER,
        )
        flow.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        flow.grid_columnconfigure(0, weight=1, uniform="flow")
        flow.grid_columnconfigure(2, weight=1, uniform="flow")
        flow.grid_columnconfigure(4, weight=1, uniform="flow")
        flow.grid_columnconfigure(1, minsize=42)
        flow.grid_columnconfigure(3, minsize=42)

        self.node_now = self._flow_node(flow, 0, "现在电量", "—", "—", ACCENT_SOFT, ACCENT_BORDER, INK, ACCENT)
        ctk.CTkLabel(flow, text="→", text_color=DIM, font=ctk.CTkFont(family=FONT, size=22, weight="bold")).grid(row=0, column=1)
        self.node_target = self._flow_node(flow, 2, "目标上限", "—", "固件限充", ACCENT_SOFT, ACCENT_BORDER, INK, ACCENT)
        ctk.CTkLabel(flow, text="→", text_color=DIM, font=ctk.CTkFont(family=FONT, size=22, weight="bold")).grid(row=0, column=3)
        self.node_supply = self._flow_node(flow, 4, "供电方式", "—", "—", GREEN_SOFT, GREEN_BORDER, INK, GREEN)

        # 细信息条
        info = ctk.CTkFrame(
            right, fg_color=SURFACE, corner_radius=16,
            border_width=1, border_color=BORDER,
        )
        info.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        for c in range(4):
            info.grid_columnconfigure(c, weight=1, uniform="info")
        self.info_charge = self._info_cell(info, 0, "充电状态", "—", "—")
        self.info_gate = self._info_cell(info, 1, "限充门控", "—", "—")
        self.info_platform = self._info_cell(info, 2, "平台码", "—", "—")
        self.info_rom = self._info_cell(info, 3, "ROM ID", "—", "—")

        # 控制器卡片
        control = ctk.CTkFrame(
            right, fg_color=SURFACE, corner_radius=20,
            border_width=1, border_color=BORDER,
        )
        control.grid(row=3, column=0, sticky="new")
        control.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(control, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 4))
        top.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            top, text="设定新的上限", text_color=INK,
            font=ctk.CTkFont(family=FONT, size=16, weight="bold"),
        ).grid(row=0, column=0, sticky="w")
        self.preset_label = ctk.CTkLabel(
            top, text="官方平衡 · 80%", text_color=ACCENT,
            font=ctk.CTkFont(family=FONT, size=12, weight="bold"),
        )
        self.preset_label.grid(row=0, column=1, sticky="e")

        self.slider_var = ctk.DoubleVar(value=80)
        self.slider = ctk.CTkSlider(
            control, from_=50, to=100, number_of_steps=5,
            variable=self.slider_var, command=self._on_slider,
            height=22, corner_radius=11, button_corner_radius=11,
            button_length=18, fg_color="#E5EAF4", progress_color=ACCENT,
            button_color=ACCENT, button_hover_color=ACCENT_HOVER,
        )
        self.slider.grid(row=1, column=0, sticky="ew", padx=24, pady=(16, 2))

        ticks = ctk.CTkFrame(control, fg_color="transparent")
        ticks.grid(row=2, column=0, sticky="ew", padx=19)
        for c, pct in enumerate(LIMIT_CHOICES if "LIMIT_CHOICES" in globals() else [50, 60, 70, 80, 90, 100]):
            ticks.grid_columnconfigure(c, weight=1)
            ctk.CTkLabel(
                ticks, text=f"{pct}", text_color=DIM,
                font=ctk.CTkFont(family="Bahnschrift", size=11),
            ).grid(row=0, column=c)

        actions = ctk.CTkFrame(control, fg_color="transparent")
        actions.grid(row=3, column=0, sticky="ew", padx=24, pady=(18, 8))
        actions.grid_columnconfigure(1, weight=1)
        self.btn_apply = ctk.CTkButton(
            actions, text="写入 80% 并持久化", width=226, height=44,
            corner_radius=12, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            text_color="#FFFFFF", font=ctk.CTkFont(family=FONT, size=14, weight="bold"),
            command=self.on_apply_pending,
        )
        self.btn_apply.grid(row=0, column=0, sticky="w")
        self.btn_clear = ctk.CTkButton(
            actions, text="恢复充满", width=116, height=44,
            corner_radius=12, fg_color="#FFFFFF", hover_color=RED_SOFT,
            border_width=1, border_color=BORDER, text_color="#374151",
            font=ctk.CTkFont(family=FONT, size=13, weight="bold"),
            command=self.on_cancel,
        )
        self.btn_clear.grid(row=0, column=1, sticky="w", padx=(10, 0))
        self.btn_refresh = ctk.CTkButton(
            actions, text="刷新状态", width=116, height=44,
            corner_radius=12, fg_color=SOFT, hover_color="#EEF2F7",
            border_width=1, border_color=BORDER, text_color="#374151",
            font=ctk.CTkFont(family=FONT, size=13, weight="bold"),
            command=self.refresh,
        )
        self.btn_refresh.grid(row=0, column=2, sticky="e")

        self.msg_label = ctk.CTkLabel(
            control, text="", text_color=MUTED, anchor="w", justify="left",
            font=ctk.CTkFont(family=FONT, size=12), wraplength=650,
        )
        self.msg_label.grid(row=4, column=0, sticky="ew", padx=25, pady=(4, 20))

    def _flow_node(self, parent, col, title, value, sub, bg, border, text_color, accent):
        card = ctk.CTkFrame(
            parent, fg_color=bg, corner_radius=16,
            border_width=1, border_color=border,
        )
        card.grid(row=0, column=col, sticky="ew", padx=12, pady=12)
        card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            card, text=title, text_color=MUTED,
            font=ctk.CTkFont(family=FONT, size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=16, pady=(12, 0))
        value_label = ctk.CTkLabel(
            card, text=value, text_color=text_color,
            font=ctk.CTkFont(family=FONT, size=24, weight="bold"),
        )
        value_label.grid(row=1, column=0, sticky="w", padx=16)
        sub_label = ctk.CTkLabel(
            card, text=sub, text_color=accent,
            font=ctk.CTkFont(family=FONT, size=11, weight="bold"),
        )
        sub_label.grid(row=2, column=0, sticky="w", padx=16, pady=(0, 12))
        return value_label, sub_label

    def _info_cell(self, parent, col, title, value, sub):
        cell = ctk.CTkFrame(parent, fg_color="transparent")
        cell.grid(row=0, column=col, sticky="ew", padx=18, pady=12)
        ctk.CTkLabel(
            cell, text=title, text_color=MUTED,
            font=ctk.CTkFont(family=FONT, size=10, weight="bold"),
        ).pack(anchor="w")
        value_label = ctk.CTkLabel(
            cell, text=value, text_color=INK,
            font=ctk.CTkFont(family=FONT, size=15, weight="bold"),
        )
        value_label.pack(anchor="w", pady=(1, 0))
        sub_label = ctk.CTkLabel(
            cell, text=sub, text_color=DIM,
            font=ctk.CTkFont(family=FONT, size=10),
        )
        sub_label.pack(anchor="w")
        return value_label, sub_label

    # ---------- 滑块 ----------
    def _on_slider(self, value):
        if self._busy:
            return
        self.pending = int(round(float(value) / 10.0) * 10)
        self._update_pending_ui()

    def _update_pending_ui(self):
        p = self.pending
        self.preset_label.configure(text=f"{LIMIT_LABELS.get(p, '')} · {p}%")
        if p >= 100:
            self.btn_apply.configure(
                text="恢复充满（清除限充）", fg_color="#374151", hover_color="#1F2937")
            self.preset_label.configure(text_color=MUTED)
        else:
            self.btn_apply.configure(
                text=f"写入 {p}% 并持久化", fg_color=ACCENT, hover_color=ACCENT_HOVER)
            self.preset_label.configure(text_color=ACCENT)

    # ---------- 数据刷新 ----------
    def refresh(self):
        if self._busy:
            return
        st = read_state()
        if st["error"]:
            self._set_message("读取 EC 失败：" + str(st["error"]), RED)
            self.badge.configure(fg_color=RED_SOFT, border_color=RED_BORDER)
            self.badge_label.configure(text="● 读取失败", text_color=RED)
            return

        active = st["gate"] == 1 and 0 < st["limit"] <= 100
        limit = st["limit"] if active else None
        pct = st["pct"]

        # 侧栏
        if active:
            self.side_limit.configure(text=f"{limit}%", text_color=SIDEBAR_TEXT)
            self.side_bar.configure(progress_color="#818CF8")
            self.side_bar.set(max(0.0, min(1.0, limit / 100.0)))
            self.side_caption.configure(text=f"EC 门控保持中\n实时上限 0x07B9 = 0x{limit:02X}")
            self.badge.configure(fg_color=GREEN_SOFT, border_color=GREEN_BORDER)
            self.badge_label.configure(text="● 限充保护中", text_color=GREEN)
        else:
            self.side_limit.configure(text="未限制", text_color=AMBER)
            self.side_bar.configure(progress_color=AMBER)
            self.side_bar.set(0)
            self.side_caption.configure(text="当前会一直充到 100%\n选择右侧上限并写入即可启用")
            self.badge.configure(fg_color=AMBER_SOFT, border_color=AMBER_BORDER)
            self.badge_label.configure(text="○ 尚未限充", text_color=AMBER)

        # 流程节点
        nv, ns = self.node_now
        if pct is not None:
            nv.configure(text=f"{pct}%", text_color=INK)
            ns.configure(text="已连接适配器" if st["ac"] else "正在使用电池",
                         text_color=GREEN if st["ac"] else BLUE)
        else:
            nv.configure(text="—", text_color=DIM)
            ns.configure(text="无法读取电量", text_color=MUTED)

        tv, ts = self.node_target
        if active:
            tv.configure(text=f"{limit}%", text_color=ACCENT)
            ts.configure(text=LIMIT_LABELS.get(limit, "自定义") + " · 固件限充", text_color=ACCENT)
        else:
            tv.configure(text="未限制", text_color=AMBER)
            ts.configure(text="电池会充到 100%", text_color=AMBER)

        sv, ss = self.node_supply
        if not st["ac"]:
            sv.configure(text="电池供电", text_color=AMBER)
            ss.configure(text="未连接适配器", text_color=AMBER)
        elif active and pct is not None and pct >= limit:
            sv.configure(text="适配器直供", text_color=GREEN)
            ss.configure(text="已停止充电", text_color=GREEN)
        elif st["charging"]:
            sv.configure(text="正在充电", text_color=BLUE)
            ss.configure(text=f"充到 {limit}% 自动停止" if active else "未设置上限", text_color=BLUE)
        else:
            sv.configure(text="适配器供电", text_color=MUTED)
            ss.configure(text="未检测到充电电流", text_color=MUTED)

        # 信息条
        if not st["ac"]:
            charge, charge_sub, ccolor = "使用电池", "未接电源", AMBER
        elif active and pct is not None and pct >= limit:
            charge, charge_sub, ccolor = "已停止充电", "已达上限", GREEN
        elif st["charging"]:
            charge, charge_sub, ccolor = "充电中", "限充保护中" if active else "无上限", BLUE
        else:
            charge, charge_sub, ccolor = "未充电", "无充电电流", MUTED
        self.info_charge[0].configure(text=charge, text_color=ccolor)
        self.info_charge[1].configure(text=charge_sub)
        self.info_gate[0].configure(text="工作中" if active else "未开启",
                                    text_color=GREEN if active else AMBER)
        self.info_gate[1].configure(text=f"0x0742 bit2 = {st['gate']}")
        self.info_platform[0].configure(text=f"0x{st['platform']:02X}")
        self.info_platform[1].configure(text="平台门控码")
        self.info_rom[0].configure(text=f"0x{st['romid']:02X}")
        self.info_rom[1].configure(text="未修改身份字节")

        # 同步滑块到当前生效值
        self.pending = limit if active else 100
        self.slider.set(self.pending)
        self._update_pending_ui()

        # 消息
        if self._flash:
            self._set_message(self._flash, self._flash_color)
            self._flash = ""
        elif active and pct is not None and pct >= limit:
            self._set_message(f"限充已生效：电池充到 {limit}% 就会停止，插着电源也不会继续充。", GREEN)
        elif active:
            self._set_message(f"限充已生效：当前 {pct}% 低于上限，充电到 {limit}% 自动停止。", ACCENT)
        else:
            self._set_message("当前未限制充电，电池会一直充到 100%。拖动滑块并写入即可启用。", AMBER)

    def _set_message(self, text, color=MUTED):
        self.msg_label.configure(text=text, text_color=color)

    # ---------- 操作 ----------
    def _set_busy(self, busy):
        self._busy = busy
        state = "disabled" if busy else "normal"
        try:
            self.btn_apply.configure(state=state)
            self.btn_clear.configure(state=state)
            self.btn_refresh.configure(state=state)
            self.slider.configure(state=state)
            self.configure(cursor="watch" if busy else "")
        except Exception:
            pass

    def _run(self, fn, pending_text):
        if self._busy:
            return
        self._set_busy(True)
        self._set_message(pending_text, MUTED)

        def worker():
            try:
                ok, msg = fn()
            except Exception as exc:
                ok, msg = False, f"操作失败：{exc}"
            self.after(0, lambda: self._finish(ok, msg))

        threading.Thread(target=worker, daemon=True).start()

    def _finish(self, ok, msg):
        self._flash = msg
        self._flash_color = GREEN if ok else RED
        self._set_busy(False)
        self.refresh()

    def on_apply_pending(self):
        if self._busy:
            return
        p = self.pending
        if p >= 100:
            fn = clear_limit
            pending = "正在恢复充满（清除限充）…"
            _write_target(0)
        else:
            fn = lambda p=p: apply_limit(p)
            pending = f"正在写入 {p}% 并等待固件确认（约 10 秒）…"
            _write_target(p)
        self._run(fn, pending)

    def on_cancel(self):
        if self._busy:
            return
        _write_target(0)
        self._run(clear_limit, "正在恢复充满（清除限充）…")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        s = read_state()
        print({k: s[k] for k in ("pct", "limit", "gate", "romid", "platform",
                                 "ac", "charging", "error")})
        sys.exit(0)
    App().mainloop()
