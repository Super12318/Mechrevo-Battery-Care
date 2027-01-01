# -*- coding: utf-8 -*-
"""Mechrevo / Uniwill 电池限充守护进程（登录自启、免管理员）。

在部分机型（例如 JIGUANG / RPL_HX）上，固件不会把 0x07B9 的实时上限
真正写入掉电保持区；只要 0x07C3 回到原厂值，限充就会被撤销并清零。
因此需要一个极轻量的守护进程：登录后把 0x07C3 保持为 0x04 并持续写入
目标上限，保证重启 / 关机后仍然生效。退出守护（或删除登录启动项）
即可让控制中心重新接管。
"""
import ctypes
import json
import os
import struct
import sys
import time

IOCTL_EC_READ = 0x9C40A488
IOCTL_EC_WRITE = 0x9C40A48C
DEVICE_PATHS = [r"\\.\ACPIDriver", r"\\.\ACPIH"]
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_RW = 0x3
OPEN_EXISTING = 3

REG_ROMID = 0x0770
REG_PLATFORM = 0x07C3
REG_GATE = 0x0742
REG_LIMIT = 0x07B9
GATE_MAGIC = 0x04
DEFAULT_LIMIT = 80

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TARGET_FILE = os.path.join(BASE_DIR, "target_limit.txt")
STATE_FILE = os.path.join(BASE_DIR, "keepalive_state.json")
LOG_FILE = os.path.join(BASE_DIR, "keepalive.log")

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateFileW.restype = ctypes.c_void_p
kernel32.DeviceIoControl.restype = ctypes.c_bool
kernel32.CloseHandle.restype = ctypes.c_bool
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
kernel32.CreateMutexW.restype = ctypes.c_void_p


def log(msg):
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 128 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg) + "\n")
    except Exception:
        pass


def read_target():
    try:
        with open(TARGET_FILE, "r", encoding="utf-8") as f:
            value = int(f.read().strip())
        if 0 <= value <= 100:
            return value
    except Exception:
        pass
    return DEFAULT_LIMIT


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def open_driver():
    for path in DEVICE_PATHS:
        h = kernel32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE,
                                 FILE_SHARE_RW, None, OPEN_EXISTING, 0, None)
        if h and h != ctypes.c_void_p(-1).value:
            return h
    return None


def ec_read(h, addr):
    inb = (ctypes.c_ubyte * 4).from_buffer_copy(struct.pack("<I", addr))
    outb = (ctypes.c_ubyte * 4)()
    ret = ctypes.c_ulong(0)
    if not kernel32.DeviceIoControl(h, IOCTL_EC_READ, inb, 4, outb, 4,
                                    ctypes.byref(ret), None):
        raise OSError(ctypes.get_last_error())
    return struct.unpack("<I", bytes(outb))[0] & 0xFF


def ec_write(h, addr, val):
    inb = (ctypes.c_ubyte * 8).from_buffer_copy(struct.pack("<II", addr, val))
    outb = (ctypes.c_ubyte * 4)()
    ret = ctypes.c_ulong(0)
    ok = kernel32.DeviceIoControl(h, IOCTL_EC_WRITE, inb, 8, outb, 4,
                                  ctypes.byref(ret), None)
    if not ok:
        raise OSError(ctypes.get_last_error())


def main():
    mutex = kernel32.CreateMutexW(None, False, "Local\\MechrevoBatteryKeepAlive.v1")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        return
    log("keepalive start")
    state = load_state()
    missing_driver_logged = False

    while True:
        h = open_driver()
        if not h:
            if not missing_driver_logged:
                log("waiting for \\\\.\\ACPIDriver ...")
                missing_driver_logged = True
            time.sleep(2.0)
            continue
        missing_driver_logged = False
        try:
            target = read_target()
            platform = ec_read(h, REG_PLATFORM)
            limit = ec_read(h, REG_LIMIT) & 0x7F

            # 保存接管前的原厂平台码（只保存一次；必须是非 4/5 的真实值）
            orig = state.get("original_platform")
            if (not isinstance(orig, int) or orig in (4, 5)) and platform not in (4, 5):
                orig = platform
                state["original_platform"] = orig
                state["first_seen_platform"] = platform
                save_state(state)
                log("saved original_platform=0x%02X" % orig)

            if target <= 0 or target > 100:
                # 恢复模式：清除实时上限并把门控还原给控制中心
                if limit != 0:
                    ec_write(h, REG_LIMIT, 0)
                    log("release: cleared limit")
                if isinstance(orig, int) and platform != orig and platform in (4, 5):
                    ec_write(h, REG_PLATFORM, orig)
                    log("release: restored platform=0x%02X" % orig)
            else:
                if platform not in (4, 5):
                    # 先写目标上限，再打开门控
                    ec_write(h, REG_LIMIT, target & 0x7F)
                    ec_write(h, REG_PLATFORM, GATE_MAGIC)
                    log("pin: limit=%d gate=0x%02X (from 0x%02X)" % (target, GATE_MAGIC, platform))
                else:
                    if limit != target:
                        ec_write(h, REG_LIMIT, target & 0x7F)
                        log("pin: rewrite limit=%d (was %d)" % (target, limit))
                    # 心跳：持续写入门控值，防止固件/控制中心把它恢复成原厂值
                    ec_write(h, REG_PLATFORM, GATE_MAGIC)
        except OSError as exc:
            log("EC error: %s" % exc)
            time.sleep(1.5)
        finally:
            try:
                kernel32.CloseHandle(h)
            except Exception:
                pass
        time.sleep(0.9)


if __name__ == "__main__":
    main()
