"""Watch 盛宴殿堂 on one MuMu instance and send its special dining march."""

from __future__ import annotations

import argparse
from hashlib import sha256
from pathlib import Path
import re
import sys
import time

import cv2
import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" if (ROOT / "src" / "wjdr_backend.py").is_file() else ROOT
sys.path.insert(0, str(SOURCE))

from wjdr_backend import (AdbError, CONFIG_DIR, GAME_PACKAGE, DeviceLease,
                          MuMuADB, content_viewport, map_content_point)
from wjdr_beast_supervision import verify_bound_identity
from wjdr_daily_timer import consistent_countdown, parse_countdown_text
from wjdr_fortress_ocr import _local_chinese_line


REFERENCE = (648, 1152)
ICON_POINT = (502, 946)
MEAL_POINT = (416, 960)
POLL = 0.15
TIMER_END_GRACE = 4
TEMPLATES = ("world", "icon", "icon_no_badge", "possible_rewards", "meal_log",
             "meal_button", "special_march", "meal_finished")


class BanquetVision:
    def __init__(self):
        self.templates = {}
        for name in TEMPLATES:
            with Image.open(ROOT / "assets" / "banquet" / f"{name}.png") as template:
                self.templates[name] = np.asarray(template.convert("RGB"))

    @staticmethod
    def pixels(frame):
        viewport = content_viewport(frame)
        return np.asarray(frame.crop(viewport.box).convert("RGB").resize(
            REFERENCE, Image.Resampling.LANCZOS))

    def scores(self, pixels, name, box):
        left, top, right, bottom = box
        return cv2.matchTemplate(pixels[top:bottom, left:right], self.templates[name],
                                 cv2.TM_CCOEFF_NORMED)

    def match(self, pixels, name, box, threshold=.94):
        return self.scores(pixels, name, box).max() >= threshold

    def badge(self, pixels):
        """Return None outside the supported world-map layout."""
        if not self.world(pixels):
            return None
        icon_box = (475, 938, 529, 965)
        if not any(self.match(pixels, name, icon_box, .88)
                   for name in ("icon", "icon_no_badge")):
            return None
        red, green, blue = pixels[919:925, 522:528].transpose(2, 0, 1)
        return bool(np.mean((red >= 240) & (green <= 60) & (blue <= 70)) >= .80)

    def world(self, pixels):
        return self.match(pixels, "world", (573, 1112, 623, 1147), .88)

    def meal_card(self, pixels):
        return self.world(pixels) and all(self.match(pixels, name, box) for name, box in (
            ("possible_rewards", (284, 806, 366, 837)),
            ("meal_log", (187, 944, 285, 978)),
            ("meal_button", (387, 942, 447, 980)),
        ))

    def special_count(self, pixels):
        scores = self.scores(pixels, "special_march", (9, 171, 55, 1120))
        count = 0
        while True:
            row, col = np.unravel_index(scores.argmax(), scores.shape)
            if scores[row, col] < .91:
                break
            count += 1
            scores[max(0, row - 24):row + 25, :] = -1
        return count

    def meal_finished(self, pixels):
        return self.match(pixels, "meal_finished", (298, 574, 354, 608), .91)

    def countdown(self, pixels):
        reader = _local_chinese_line()
        if reader is None:
            raise RuntimeError("无法加载本地 OCR，不能确认宴会倒计时")
        text, confidence = reader.recognize(Image.fromarray(pixels[963:985, 461:543]))
        if confidence < .95 or not re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}", text):
            return None
        return parse_countdown_text(text)


def format_seconds(seconds):
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def confirm(capture, vision, predicate, seconds):
    """Only consecutive fresh IPC observations can advance to the next step."""
    deadline = time.monotonic() + seconds
    previous = False
    while time.monotonic() < deadline:
        frame = capture()
        pixels = vision.pixels(frame)
        current = bool(predicate(pixels))
        if current and previous and time.monotonic() < deadline:
            return frame, pixels
        previous = current
        time.sleep(POLL)
    return None


def dispatch(capture, vision, tap, frame, pending):
    tap(frame, ICON_POINT)
    card = confirm(capture, vision, vision.meal_card, 5)
    if card is None:
        raise RuntimeError("已点宴席入口，未确认可用餐的餐桌，停止本次运行")
    frame, pixels = card
    before = vision.special_count(pixels)
    already_finished = vision.meal_finished(pixels)
    with pending.open("x", encoding="utf-8") as record:
        record.write(time.strftime("%Y-%m-%d %H:%M:%S"))
    tap(frame, MEAL_POINT)

    def has_receipt(pixels):
        if vision.badge(pixels) is None or vision.meal_card(pixels):
            return False
        return (vision.special_count(pixels) > before
                or (not already_finished and vision.meal_finished(pixels)))

    if confirm(capture, vision, has_receipt, 20) is None:
        raise RuntimeError("已点一次「用餐」，未确认特殊行军或已用餐回执")
    pending.unlink()
    print("已确认赴宴出征。", flush=True)


def watch(capture, vision, tap, pending, *, observe=False, once=False):
    if observe:
        pixels = vision.pixels(capture())
        state = vision.badge(pixels)
        print({True: "宴席有红点", False: "宴席暂无红点", None: "未确认野外宴席入口"}[state])
        if state is not None and (seconds := vision.countdown(pixels)) is not None:
            print(f"宴会剩余 {format_seconds(seconds)}")
        return

    deadline_to_find_timer = time.monotonic() + 6
    previous_badge = None
    previous_timer = None
    due_at = None
    waiting = False
    print("正在监看宴席红点，按 Ctrl+C 停止。", flush=True)
    while True:
        frame = capture()
        now = time.monotonic()
        pixels = vision.pixels(frame)
        badge = vision.badge(pixels)
        seconds = vision.countdown(pixels) if badge is not None else None
        if seconds is not None and previous_timer is not None:
            first, first_at = previous_timer
            reading = consistent_countdown(first, seconds, first_at, now)
            if reading is not None:
                if seconds == 0:
                    print("宴会倒计时结束。", flush=True)
                    return
                if due_at is None:
                    print(f"已确认宴会剩余 {format_seconds(seconds)}。", flush=True)
                due_at = reading.due_at
        previous_timer = (seconds, now) if seconds is not None else None

        if due_at is None:
            if now >= deadline_to_find_timer:
                raise RuntimeError("未能确认宴会倒计时，请在野外显示宴席图标后运行")
        elif seconds is None and now >= due_at + TIMER_END_GRACE:
            print("已到宴会倒计时结束时间，倒计时不可见。", flush=True)
            return
        elif now < due_at and badge is previous_badge:
            if badge and seconds:
                print("有宴席红点，正在打开餐桌。", flush=True)
                dispatch(capture, vision, tap, frame, pending)
                if once:
                    return
                waiting = False
                badge = None
                previous_timer = None
            elif badge is False and not waiting:
                print("当前没有宴席红点，继续监看到宴会结束。", flush=True)
                waiting = True
        previous_badge = badge
        time.sleep(POLL)


def main(argv=None):
    parser = argparse.ArgumentParser(description="盛宴殿堂红点 → 用餐 → 确认特殊行军")
    parser.add_argument("--index", type=int, required=True, help="MuMu 多开器编号")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--once", action="store_true", help="确认一条赴宴行军后退出")
    modes.add_argument("--observe", action="store_true", help="只查看当前红点状态")
    args = parser.parse_args(argv)

    adb = None
    lease = None
    pending = None
    try:
        adb = MuMuADB()
        adb.players = adb._manager_players()
        players = [player for player in adb.players if str(player.get("index")) == str(args.index)
                   and player.get("is_android_started") and player.get("adb_port")]
        if len(players) != 1:
            raise ValueError(f"未找到已启动的 MuMu {args.index} 号")
        player = players[0]
        device = f"{player.get('adb_host_ip') or '127.0.0.1'}:{int(player['adb_port'])}"
        adb.set_device(device)
        try:
            adb._run(["-s", device, "get-state"], timeout=3)
        except AdbError:
            adb._run(["connect", device], timeout=4)
        identity = adb.device_identity()
        boot_id = adb._device_boot_id(device)
        if not re.fullmatch(rf"mumu:{args.index}:android:[0-9a-f]+", identity) or not boot_id:
            raise ValueError(f"未确认 MuMu {args.index} 号的当前账号与启动状态")
        lock = DeviceLease(identity)
        if not lock.acquire():
            raise RuntimeError(f"MuMu {args.index} 号账号有其他任务运行")
        lease = lock
        if verify_bound_identity(adb, device, identity) is not True:
            raise RuntimeError("MuMu 账号绑定已变化")
        pending = CONFIG_DIR / f"banquet_pending_{sha256(identity.encode()).hexdigest()[:24]}.txt"
        if not args.observe and pending.exists():
            raise RuntimeError("上一次用餐结果待核实，已停止自动输入")

        def verify_live_binding():
            current_boot = adb.shell(["cat", "/proc/sys/kernel/random/boot_id"], timeout=3).strip()
            android_id = adb.shell(["settings", "get", "secure", "android_id"], timeout=3).strip()
            if current_boot != boot_id or android_id.lower() != identity.rsplit(":", 1)[-1]:
                raise RuntimeError("已绑定的 MuMu 设备发生变化")
            output = adb.shell(["dumpsys", "window"], timeout=3)
            focus = [line for line in output.splitlines() if "mCurrentFocus=" in line]
            if not any(GAME_PACKAGE in line for line in focus):
                raise RuntimeError("请将无尽冬日切到该 MuMu 实例的前台")

        def capture():
            return adb.screenshot(timeout=3)

        def tap(frame, point):
            verify_live_binding()
            x, y = map_content_point(point, REFERENCE, frame)
            adb.shell(["input", "tap", str(x), str(y)], timeout=3)

        verify_live_binding()
        print(f"MuMu {args.index} 号 · {device}", flush=True)
        watch(capture, BanquetVision(), tap, pending, observe=args.observe, once=args.once)
        return 0
    except KeyboardInterrupt:
        print("已停止监看。", flush=True)
        return 130
    except (AdbError, OSError, RuntimeError, ValueError) as error:
        print(f"宴席脚本停止 · {error}", file=sys.stderr, flush=True)
        return 1
    finally:
        if pending is not None and not args.observe and pending.exists():
            print(f"待核实用餐记录 · {pending}", file=sys.stderr, flush=True)
        try:
            if adb is not None:
                adb._ipc_screenshots.close()
        finally:
            if lease is not None:
                lease.release()


if __name__ == "__main__":
    raise SystemExit(main())
