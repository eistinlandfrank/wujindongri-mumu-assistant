"""Recognition and account-bound execution for the 盛宴殿堂 activity."""

from __future__ import annotations

from hashlib import sha256
import re
import time

import cv2
import numpy as np
from PIL import Image, ImageOps

from wjdr_backend import CONFIG_DIR, GAME_PACKAGE, IMAGE_MATCH_THRESHOLD, content_viewport, map_content_point, resource_path
from wjdr_daily_timer import consistent_countdown, parse_countdown_text
from wjdr_fortress_ocr import _local_chinese_line
from wjdr_recognition_debug import ocr_trace, recognition_trace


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
            with Image.open(resource_path("assets/banquet") / f"{name}.png") as template:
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

    def match(self, pixels, name, box):
        score = float(self.scores(pixels, name, box).max())
        hit = score >= IMAGE_MATCH_THRESHOLD
        recognition_trace("识图", f"盛宴殿堂/{name}", score=round(score, 4), min_score=IMAGE_MATCH_THRESHOLD,
                          region=box, canvas=REFERENCE, hit=hit)
        return hit

    def badge(self, pixels):
        """Return None outside the supported world-map layout."""
        if not self.world(pixels):
            return None
        icon_box = (475, 938, 529, 965)
        if not any(self.match(pixels, name, icon_box)
                   for name in ("icon", "icon_no_badge")):
            return None
        red, green, blue = pixels[919:925, 522:528].transpose(2, 0, 1)
        return bool(np.mean((red >= 240) & (green <= 60) & (blue <= 70)) >= .80)

    def world(self, pixels):
        return self.match(pixels, "world", (573, 1112, 623, 1147))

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
            if scores[row, col] < IMAGE_MATCH_THRESHOLD:
                break
            count += 1
            scores[max(0, row - 24):row + 25, :] = -1
        return count

    def meal_finished(self, pixels):
        return self.match(pixels, "meal_finished", (298, 574, 354, 608))

    def countdown(self, pixels, frame=None):
        reader = _local_chinese_line()
        if reader is None:
            raise RuntimeError("无法加载本地 OCR，不能确认宴会倒计时")
        text, confidence = reader.recognize(Image.fromarray(pixels[963:985, 461:543]))
        hit = confidence >= .95 and bool(re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}", text))
        ocr_trace("盛宴殿堂/倒计时", [text], size=(82, 22), confidence=round(confidence, 4),
                  min_confidence=.95, region=(461, 963, 543, 985), hit=hit)
        if hit:
            return parse_countdown_text(text)

        # Use a tighter native-resolution luminance crop when the shortcut
        # overlaps the clock. Restore one separator without changing any digit.
        readings = set()
        for left, top, right, bottom, padded in (
            (461, 963, 543, 985, False), (460, 964, 544, 982, False), (465, 966, 544, 981, True),
        ):
            if frame is None:
                crop = Image.fromarray(pixels[top:bottom, left:right])
            else:
                box = (*map_content_point((left, top), REFERENCE, frame),
                       *map_content_point((right, bottom), REFERENCE, frame))
                crop = frame.crop(box)
            gray = ImageOps.grayscale(crop)
            if padded:
                gray = ImageOps.expand(gray, border=(0, 4, 0, 3), fill=150)
            text, confidence = reader.recognize(gray)
            hit = confidence >= .90 and ":" in text and bool(re.fullmatch(r"[0-9]{2}:?[0-9]{2}:?[0-9]{2}", text))
            ocr_trace("盛宴殿堂/倒计时补读", [text], size=gray.size, confidence=round(confidence, 4),
                      min_confidence=.90, region=(left, top, right, bottom), hit=hit)
            if not hit:
                continue
            digits = text.replace(":", "")
            seconds = parse_countdown_text(f"{digits[:2]}:{digits[2:4]}:{digits[4:]}")
            if seconds is not None:
                readings.add(seconds)
        return next(iter(readings)) if len(readings) == 1 else None


def format_seconds(seconds):
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def console(message):
    print(message, flush=True)


def _wait(seconds):
    time.sleep(seconds)
    return False


def wait_for_poll(wait):
    if wait(POLL):
        raise InterruptedError("盛宴殿堂已停止")


def confirm(capture, vision, predicate, seconds, *, wait=_wait):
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
        wait_for_poll(wait)
    return None


def dispatch(capture, vision, tap, frame, pending, *, report=console, wait=_wait):
    tap(frame, ICON_POINT)
    card = confirm(capture, vision, vision.meal_card, 5, wait=wait)
    if card is None:
        raise RuntimeError("已点宴席入口，未确认可用餐的餐桌，停止本次运行")
    frame, pixels = card
    before = vision.special_count(pixels)
    already_finished = vision.meal_finished(pixels)
    if wait(0):
        raise InterruptedError("盛宴殿堂已停止")
    with pending.open("x", encoding="utf-8") as record:
        record.write(time.strftime("%Y-%m-%d %H:%M:%S"))
    tap(frame, MEAL_POINT)

    def has_receipt(pixels):
        if vision.badge(pixels) is None or vision.meal_card(pixels):
            return False
        return (vision.special_count(pixels) > before
                or (not already_finished and vision.meal_finished(pixels)))

    if confirm(capture, vision, has_receipt, 20, wait=wait) is None:
        raise RuntimeError("已点一次「用餐」，未确认特殊行军或已用餐回执")
    pending.unlink()
    report("已确认赴宴出征。")


def watch(capture, vision, tap, pending, *, observe=False, once=False, report=console,
          wait=_wait, on_countdown=None):
    if observe:
        frame = capture()
        pixels = vision.pixels(frame)
        state = vision.badge(pixels)
        report({True: "宴席有红点", False: "宴席暂无红点", None: "未确认野外宴席入口"}[state])
        if state is not None and (seconds := vision.countdown(pixels, frame)) is not None:
            report(f"宴会剩余 {format_seconds(seconds)}")
        return

    deadline_to_find_timer = time.monotonic() + 6
    previous_badge = None
    previous_timer = None
    due_at = None
    last_seconds = None
    waiting = False
    report("正在监看宴席红点。")
    while True:
        frame = capture()
        now = time.monotonic()
        pixels = vision.pixels(frame)
        badge = vision.badge(pixels)
        seconds = vision.countdown(pixels, frame) if badge is not None else None
        if seconds is not None and previous_timer is not None:
            first, first_at = previous_timer
            reading = consistent_countdown(first, seconds, first_at, now)
            if reading is not None:
                if on_countdown is not None and seconds != last_seconds:
                    on_countdown(seconds)
                last_seconds = seconds
                if seconds == 0:
                    report("宴会倒计时结束。")
                    return
                if due_at is None:
                    report(f"已确认宴会剩余 {format_seconds(seconds)}。")
                due_at = reading.due_at
        if seconds is None and last_seconds is not None:
            if on_countdown is not None:
                on_countdown(None)
            last_seconds = None
        previous_timer = (seconds, now) if seconds is not None else None

        if due_at is None:
            if now >= deadline_to_find_timer:
                raise RuntimeError("未能确认宴会倒计时，请在野外显示宴席图标后运行")
        elif seconds is None and now >= due_at + TIMER_END_GRACE:
            report("已到宴会倒计时结束时间，倒计时不可见。")
            return
        elif now < due_at and badge is previous_badge:
            # A verified running banquet stays active through a hidden clock.
            # Still require the fresh two-frame icon and red badge proof above.
            if badge and seconds != 0:
                report("有宴席红点，正在打开餐桌。")
                if on_countdown is not None:
                    on_countdown(None)
                last_seconds = None
                dispatch(capture, vision, tap, frame, pending, report=report, wait=wait)
                if once:
                    return
                waiting = False
                badge = None
                previous_timer = None
            elif badge is False and not waiting:
                report("当前没有宴席红点，继续监看到宴会结束。")
                waiting = True
        previous_badge = badge
        wait_for_poll(wait)


def pending_path(identity):
    digest = sha256(identity.encode()).hexdigest()[:24]
    return CONFIG_DIR / f"banquet_pending_{digest}.txt"


def run_bound_banquet(adb, identity, *, observe=False, once=False, report=console,
                      wait=_wait, on_countdown=None):
    """Run only while the caller holds this device's verified account lease."""
    pending = pending_path(identity)
    if not observe and pending.exists():
        raise RuntimeError("上一次用餐结果待核实，已停止自动输入")
    boot_id = adb._device_boot_id(adb.device)
    if not boot_id:
        raise RuntimeError("未确认 MuMu 启动状态")

    def verify_live_binding():
        if wait(0):
            raise InterruptedError("盛宴殿堂已停止")
        current_boot = adb.shell(["cat", "/proc/sys/kernel/random/boot_id"], timeout=3).strip()
        android_id = adb.shell(["settings", "get", "secure", "android_id"], timeout=3).strip()
        if current_boot != boot_id or android_id.lower() != identity.rsplit(":", 1)[-1]:
            raise RuntimeError("已绑定的 MuMu 设备发生变化")
        output = adb.shell(["dumpsys", "window"], timeout=3)
        focus = [line for line in output.splitlines() if "mCurrentFocus=" in line]
        if not any(GAME_PACKAGE in line for line in focus):
            raise RuntimeError("请将无尽冬日切到该 MuMu 实例的前台")

    def capture():
        if wait(0):
            raise InterruptedError("盛宴殿堂已停止")
        return adb.screenshot(timeout=3)

    def tap(frame, point):
        verify_live_binding()
        if wait(0):
            raise InterruptedError("盛宴殿堂已停止")
        x, y = map_content_point(point, REFERENCE, frame)
        adb.shell(["input", "tap", str(x), str(y)], timeout=3)

    verify_live_binding()
    watch(capture, BanquetVision(), tap, pending, observe=observe, once=once, report=report,
          wait=wait, on_countdown=on_countdown)


