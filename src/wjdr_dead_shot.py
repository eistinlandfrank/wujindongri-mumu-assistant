"""Recognize and play 正中靶心 on a device leased by the caller."""

from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from hashlib import sha256
from itertools import count
import json
from pathlib import Path
from random import choice
import time

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageStat

from wjdr_backend import CONFIG_DIR, GAME_PACKAGE, _atomic_json_write, content_viewport, map_content_point, resource_path
from wjdr_fortress_ocr import _local_chinese_line
from wjdr_mumu_ipc import RouteCapture
from wjdr_recognition_debug import ocr_trace, operation_trace, recognition_debug_enabled, recognition_trace


CANVAS = (720, 1280)
TARGETS = tuple((x, y) for y in (732, 927, 1122) for x in (115, 277, 439, 601))
TILE_LABELS = ("closed", "key", "upgrade", "plus")
BOXES = {
    "title": (39, 210, 209, 253),
    "title_scaled": (39, 210, 209, 253),
    "ticket": (523, 266, 562, 311),
    "start": (247, 1098, 479, 1171),
    "start5": (247, 1098, 479, 1171),
    "start_scaled": (247, 1098, 479, 1171),
    "x1": (558, 1115, 610, 1153),
    "x5": (558, 1115, 610, 1153),
    "cost1": (355, 1141, 403, 1170),
    "cost5": (355, 1141, 403, 1170),
    "resume": (222, 1091, 496, 1163),
    "pause": (34, 35, 86, 86),
    "quality": (215, 571, 348, 607),
    "info": (654, 34, 687, 67),
    "result": (263, 1168, 457, 1201),
    "result_scaled": (257, 1168, 463, 1201),
    "skip": (313, 1171, 408, 1201),
    "skip_scaled": (306, 1169, 416, 1203),
}
POINTS = {"start": (359, 1131), "mode": (583, 1135), "resume": (356, 1130),
          "skip": (357, 1186), "exit": (356, 1185)}
TICKET_BOX = (568, 274, 638, 304)
GLYPH_SIZE = (16, 24)
MULTIPLIERS = (1, 5)
ACTION_TIMEOUT = 6
ACTION_LABELS = {"start": "开局", "mode": "切换倍率", "resume": "继续射击",
                 "shot": "射击靶子", "skip": "跳过动画", "exit": "退出奖励页"}


class Page(Enum):
    UNKNOWN = "unknown"
    HOME = "home"
    RESUME = "resume"
    BOARD = "board"
    SKIP = "skip"
    RESULT = "result"


@dataclass(frozen=True)
class Reading:
    page: Page
    tickets: int | None = None
    tiles: tuple[str, ...] = ()
    image: Image.Image | None = field(default=None, compare=False, repr=False)
    mode: int | None = None

    @property
    def playable(self) -> bool:
        return self.page is Page.BOARD and len(self.tiles) == len(TARGETS)

    def same_layout(self, other):
        return (self.page, self.mode, self.tiles) == (other.page, other.mode, other.tiles)


def difference(first, second):
    return sum(ImageStat.Stat(ImageChops.difference(first, second)).mean) / 3


def tile_box(cell):
    x, y = TARGETS[cell]
    return x - 49, y - 49, x + 49, y + 49


def white_mask(image, minimum=138, spread=45):
    rgb = np.asarray(image)
    low = rgb.min(axis=2)
    return (low > minimum) & ((rgb.max(axis=2) - low) < spread)


def ticket_glyphs(image):
    mask = white_mask(image, 175, 44)
    edges = np.flatnonzero(np.diff(np.r_[False, mask.any(axis=0), False]))
    if len(edges) < 2 or edges[0] == 0 or edges[-1] == mask.shape[1]:
        return ()
    glyphs = []
    for left, right in zip(edges[::2], edges[1::2]):
        ink = mask[:, left:right]
        rows = np.flatnonzero(ink.any(axis=1))
        height = rows[-1] - rows[0] + 1
        if not 10 <= height <= 23 or not 4 <= right - left <= 16:
            return ()
        tile = cv2.resize(ink[rows[0]:rows[-1] + 1].astype(np.float32), GLYPH_SIZE,
                          interpolation=cv2.INTER_LINEAR)
        glyphs.append(tile)
    return tuple(glyphs)


class DeadShotVision:
    def __init__(self):
        assets = resource_path("assets/dead_shot")
        self.samples = {}
        for name in (*BOXES, "targets", "ticket_digits", *TILE_LABELS[1:]):
            with Image.open(assets / f"{name}.png") as image:
                self.samples[name] = image.convert("RGB")
        self.closed = tuple(self.samples["targets"].crop((n * 98, 0, (n + 1) * 98, 98))
                            for n in range(len(TARGETS)))
        self.captions = {name: white_mask(self.samples[name], 145, 36) for name in ("result", "skip")}
        self.scaled_result = np.asarray(self.samples["result_scaled"])[:, :, 0].copy()
        self.skip_shape = white_mask(self.samples["skip"], 120, 44).astype(np.uint8) * 255
        self.scaled_skip = np.asarray(self.samples["skip_scaled"])[:, :, 0].copy()
        bank = np.asarray(self.samples["ticket_digits"])[:, :, 0].astype(np.float32) / 255
        width, height = GLYPH_SIZE
        self.digits = tuple((digit, sample) for row in range(bank.shape[0] // height) for digit in range(10)
                            if (sample := bank[row * height:(row + 1) * height,
                                               digit * width:(digit + 1) * width]).any())

    def matches(self, image, name, threshold):
        error = difference(image.crop(BOXES[name]), self.samples[name])
        hit = error < threshold
        recognition_trace("识图", f"正中靶心/{name}", difference=round(error, 4),
                          max_difference=threshold, hit=hit, region=BOXES[name], canvas=CANVAS)
        return hit

    def entrance_anchor(self, image, name, correlation, error):
        """Allow a small local offset for scaled Android content."""
        left, top, right, bottom = BOXES[name]
        sample = self.samples[name]
        box = left - 16, top - 12, right + 16, bottom + 12
        region = image.crop(box)
        pixels = np.asarray(region)
        debugging = recognition_debug_enabled()
        for scale in (1, .96, 1.04):
            size = (round(sample.width * scale), round(sample.height * scale))
            probe = sample if scale == 1 else sample.resize(size, Image.Resampling.BICUBIC)
            scores = cv2.matchTemplate(pixels, np.asarray(probe), cv2.TM_CCOEFF_NORMED)
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            actual_error = difference(region.crop((x, y, x + size[0], y + size[1])), probe) if score >= correlation else None
            hit = actual_error is not None and actual_error < error
            if debugging:
                recognition_trace("识图", f"正中靶心/{name}", score=round(score, 4), min_score=correlation,
                                  difference=round(actual_error, 4) if actual_error is not None else None,
                                  max_difference=error, scale=scale, region=box, hit=hit, canvas=CANVAS)
            if hit:
                return True
        return False

    def mode(self, image):
        visible = [mode for mode in MULTIPLIERS
                   if self.entrance_anchor(image, f"x{mode}", .93, 16)
                   and self.entrance_anchor(image, f"cost{mode}", .93, 16)]
        return visible[0] if len(visible) == 1 else None

    def caption(self, image, name):
        sample = self.captions[name]
        pixels = int(sample.sum())
        overlap = float(white_mask(image.crop(BOXES[name]))[sample].mean()) if pixels > 75 else None
        hit = overlap is not None and overlap > .76
        recognition_trace("识图", f"正中靶心/{name} 字幕", overlap=round(overlap, 4) if overlap is not None else None,
                          min_overlap=.76, template_pixels=pixels, min_template_pixels=75, hit=hit,
                          region=BOXES[name], canvas=CANVAS)
        return hit

    def aligned_caption(self, image, name, template, *, scales=(1,), minimum_score=.82):
        left, top, right, bottom = BOXES[name]
        box = left - 6, top - 6, right + 6, bottom + 6
        visible = white_mask(image.crop(box), 120, 44)
        pixels = visible.astype(np.uint8) * 255
        height, width = template.shape
        for scale in scales:
            size = (round(width * scale), round(height * scale))
            probe = template if scale == 1 else cv2.resize(template, size, interpolation=cv2.INTER_NEAREST_EXACT)
            scores = cv2.matchTemplate(pixels, probe, cv2.TM_CCOEFF_NORMED)
            score = float(scores.max())
            hit = score >= minimum_score
            recognition_trace("识图", f"正中靶心/{name} 对齐", score=round(score, 4), min_score=minimum_score,
                              scale=scale, region=box, hit=hit, canvas=CANVAS)
            if hit:
                return True
        return False

    def result_caption(self, image, backdrop):
        if self.caption(image, "result"):
            return True
        if backdrop >= 110:
            return False
        expected = self.captions["result"]
        visible = white_mask(image.crop(BOXES["result"]), 120, 44)
        matching = (expected & visible).sum()
        expected_pixels, visible_pixels = expected.sum(), visible.sum()
        hit = bool(matching > .78 * expected_pixels and matching > .52 * visible_pixels)
        recognition_trace("识图", "正中靶心/result 字幕交集", matching=int(matching),
                          expected_overlap=round(float(matching / expected_pixels), 4) if expected_pixels else None,
                          visible_overlap=round(float(matching / visible_pixels), 4) if visible_pixels else None,
                          min_expected_overlap=.78, min_visible_overlap=.52, hit=hit, region=BOXES["result"])
        if hit:
            return True
        return self.aligned_caption(image, "result_scaled", self.scaled_result)

    def tiles(self, image):
        values = []
        for cell in range(len(TARGETS)):
            tile = image.crop(tile_box(cell))
            if difference(tile, self.closed[cell]) < 12:
                values.append("closed")
                continue
            scores = sorted((difference(tile, self.samples[label]), label) for label in TILE_LABELS[1:])
            gap = scores[1][0] - scores[0][0]
            if scores[0][0] >= 12.5 or gap <= 4:
                recognition_trace("识图", "正中靶心/靶格", cell=cell, candidate=scores[0][1],
                                  difference=round(scores[0][0], 4), max_difference=12.5,
                                  gap=round(gap, 4), min_gap=4, hit=False, region=tile_box(cell))
                return ()
            values.append(scores[0][1])
        return tuple(values)

    def visual_balance(self, image, *, min_score=.83, min_gap=.08):
        glyphs = ticket_glyphs(image.crop(TICKET_BOX))
        if not glyphs:
            recognition_trace("识图", "正中靶心/票数字形", region=TICKET_BOX, reason="未分出有效数字", hit=False)
            return None
        result = []
        for glyph in glyphs:
            scores = {}
            for digit, template in self.digits:
                score = float(np.minimum(glyph, template).sum() / np.maximum(glyph, template).sum())
                scores[digit] = max(scores.get(digit, 0), score)
            best, second = sorted(scores, key=scores.get, reverse=True)[:2]
            gap = scores[best] - scores[second]
            hit = scores[best] >= min_score and gap >= min_gap
            recognition_trace("识图", "正中靶心/票数字形", digit=best, score=round(scores[best], 4),
                              min_score=min_score, alternate=second, gap=round(gap, 4), min_gap=min_gap, hit=hit,
                              region=TICKET_BOX)
            if not hit:
                return None
            result.append(str(best))
        return int("".join(result))

    def balance(self, image):
        visual = self.visual_balance(image)
        if visual is not None:
            return visual
        return self.ocr_balance(image)

    def recovery_balance(self, image):
        # Outside the normal loop, an old paid action can use a stricter
        # runner-up margin or optional OCR for an unsupported digit.
        visual = self.visual_balance(image, min_score=.82, min_gap=.10)
        if visual is not None:
            return visual
        try:
            return self.ocr_balance(image)
        except Exception as exc:
            recognition_trace("OCR", "正中靶心/券数复核", hit=False, error=type(exc).__name__)
            return None

    def ocr_balance(self, image):
        model = _local_chinese_line()
        if model is None:
            recognition_trace("OCR", "正中靶心/票数", hit=False, reason="本地 OCR 不可用")
            return None
        boxes = (TICKET_BOX, (579, 275, 638, 305))
        first, alternate = (model.recognize(image.crop(box)) for box in boxes)
        text, confidence = first
        hit = (min(confidence, alternate[1]) >= .94 and text == alternate[0]
               and text.isascii() and text.isdecimal())
        ocr_trace("正中靶心/票数双区域", [text, alternate[0]], size=image.size, regions=boxes,
                  confidence=[round(confidence, 4), round(alternate[1], 4)], min_confidence=.94,
                  agreement=text == alternate[0], hit=hit)
        if hit:
            return int(text)
        return None

    def read_entrance(self, image, screenshot):
        if not self.entrance_anchor(image, "ticket", .94, 15):
            return None
        title = self.entrance_anchor(image, "title", .87, 23) or self.entrance_anchor(
            image, "title_scaled", .90, 20)
        if title:
            if any(self.entrance_anchor(image, name, .91, 24)
                   for name in ("start", "start5", "start_scaled")):
                return Reading(Page.HOME, self.visual_balance(image), image=screenshot, mode=self.mode(image))
            if self.entrance_anchor(image, "resume", .92, 16):
                return Reading(Page.RESUME, self.visual_balance(image), image=screenshot)

        if not title and not self.entrance_anchor(image, "title", .81, 23):
            return None
        if self.entrance_anchor(image, "resume", .88, 10):
            return Reading(Page.RESUME, self.visual_balance(image), image=screenshot)

        # Both the multiplier badge and the price must independently match
        # before accepting a weaker title or start button on a scaled display.
        mode = self.mode(image)
        if mode is None:
            return None
        starts = ("start5",) if mode == 5 else ("start", "start_scaled")
        if any(self.entrance_anchor(image, name, .87, 12) for name in starts):
            return Reading(Page.HOME, self.visual_balance(image), image=screenshot, mode=mode)
        return None

    def read(self, screenshot):
        result = self._read_frame(screenshot)
        recognition_trace("判定", "正中靶心/页面", page=result.page.value, tickets=result.tickets,
                          mode=result.mode, keys=result.tiles.count("key"), frame=screenshot.size)
        return result

    def _read_frame(self, screenshot):
        viewport = content_viewport(screenshot)
        if not .52 < viewport.width / viewport.height < .61:
            return Reading(Page.UNKNOWN, image=screenshot)
        image = screenshot.crop(viewport.box).convert("RGB").resize(CANVAS, Image.Resampling.BICUBIC)
        entrance = self.read_entrance(image, screenshot)
        if entrance is not None:
            return entrance
        if self.matches(image, "pause", 7) and self.matches(image, "info", 9):
            if self.matches(image, "quality", 10):
                return Reading(Page.BOARD, tiles=self.tiles(image), image=screenshot)
            if self.entrance_anchor(image, "quality", .89, 24) and (tiles := self.tiles(image)):
                return Reading(Page.BOARD, tiles=tiles, image=screenshot)
        # A colored reward glow can make one channel bright on an otherwise dim board.
        backdrop = sorted(image.getpixel((350, 110)))[1]
        if backdrop < 166:
            if self.caption(image, "skip"):
                return Reading(Page.SKIP, image=screenshot)
            if self.result_caption(image, backdrop):
                return Reading(Page.RESULT, image=screenshot)
            if (self.aligned_caption(image, "skip_scaled", self.scaled_skip, minimum_score=.78)
                    or self.aligned_caption(image, "skip", self.skip_shape,
                                            scales=(1, .96, 1.04), minimum_score=.78)):
                return Reading(Page.SKIP, image=screenshot)
        return Reading(Page.UNKNOWN, image=screenshot)


@dataclass(frozen=True)
class Action:
    kind: str
    tickets: int | None = None
    tiles: tuple[str, ...] = ()
    cell: int | None = None
    cost: int = 1

    def receipt(self, view):
        if self.kind == "start":
            return view.playable and view.tiles == ("closed",) * len(TARGETS)
        if self.kind == "resume":
            return view.playable
        if self.kind == "mode":
            return view.page is Page.HOME and view.mode == self.cost
        if self.kind == "shot":
            if view.page in (Page.SKIP, Page.RESULT):
                return self.tiles.count("key") == 1
            return (view.playable and view.tiles[self.cell] != "closed"
                    and view.tiles[:self.cell] == self.tiles[:self.cell]
                    and view.tiles[self.cell + 1:] == self.tiles[self.cell + 1:])
        if self.kind == "skip":
            return view.page is Page.RESULT
        return view.page is Page.HOME


class Journal:
    def __init__(self, path: Path):
        self.path = path

    def read(self):
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if value == {}:
            return None
        if not isinstance(value, dict) or value.get("kind") not in (*POINTS, "shot"):
            raise RuntimeError("上次射击记录无法读取。")
        action = Action(value["kind"], value.get("tickets"), tuple(value.get("tiles", ())),
                        value.get("cell"), value.get("cost", 1))
        if action.kind == "shot" and (
            type(action.cell) is not int or not 0 <= action.cell < len(TARGETS)
            or len(action.tiles) != len(TARGETS) or not set(action.tiles) <= set(TILE_LABELS)
            or action.tiles[action.cell] != "closed"
        ):
            raise RuntimeError("上次射击记录不完整。")
        if action.kind in ("start", "mode") and (
            action.cost not in MULTIPLIERS or (
                action.tickets is not None and (type(action.tickets) is not int
                or action.tickets < (action.cost if action.kind == "start" else 0)))
        ):
            raise RuntimeError("上次开局票数记录不完整。")
        return action

    def write(self, action):
        _atomic_json_write(self.path, asdict(action) if action else {})

    def acknowledgement_wait(self):
        age = time.time() - self.path.stat().st_mtime
        return max(0, ACTION_TIMEOUT - max(0, age))


class DeadShotRun:
    def __init__(self, read, tap, journal, stop, report, progress, *, estimate_balance=None, recovery_read=None):
        self.read = read
        self.tap = tap
        self.journal = journal
        self.stop = stop
        self.report = report
        self.progress = progress
        self.estimate_balance = estimate_balance
        self.recovery_read = recovery_read

    def check_stop(self):
        if self.stop.is_set():
            raise InterruptedError()

    def observe(self, accepts, message, *, timeout=6, earliest=0, read=None):
        read = read or self.read
        deadline = time.monotonic() + timeout
        previous = None
        while time.monotonic() < deadline:
            self.check_stop()
            view = read()
            if time.monotonic() >= earliest and accepts(view):
                if previous is not None and view.same_layout(previous):
                    stable = view if view.tickets == previous.tickets else replace(view, tickets=None)
                    if accepts(stable):
                        return stable
                previous = view
                continue
            previous = None
            self.stop.wait(.09)
        raise RuntimeError(message)

    def act(self, view, action, *, settle=0, timeout=ACTION_TIMEOUT):
        self.check_stop()
        if self.journal.read() is not None:
            raise RuntimeError("上一次操作回执待核对。")
        point = TARGETS[action.cell] if action.kind == "shot" else POINTS[action.kind]
        label = ACTION_LABELS[action.kind]
        phase = "输入前检查"
        operation_trace(label, phase=phase, page=view.page.value, mode=view.mode, tickets=view.tickets,
                        requested_mode=action.cost if action.kind in ("mode", "start") else None,
                        cell=action.cell + 1 if action.cell is not None else None, point=point)

        def reserve():
            nonlocal phase
            self.journal.write(action)
            phase = "向模拟器发送"
            operation_trace(label, phase="已记录待核对操作")

        try:
            self.tap(view, point, reserve)
            phase = "等待游戏画面确认"
            operation_trace(label, phase=phase, timeout_s=timeout)
            next_view = self.observe(action.receipt, "游戏未确认上次操作，请核对当前画面后再启动。",
                                     timeout=timeout, earliest=time.monotonic() + settle)
        except Exception as exc:
            operation_trace(label, phase="已中止", at=phase, reason=str(exc) or type(exc).__name__)
            raise
        operation_trace(label, phase="游戏画面已确认", page=next_view.page.value, mode=next_view.mode,
                        tickets=next_view.tickets, keys=next_view.tiles.count("key"))
        self.journal.write(None)
        return next_view

    @staticmethod
    def known(view):
        return view.playable or view.page in (Page.SKIP, Page.RESULT, Page.HOME, Page.RESUME)

    def reconcile(self, view):
        pending = self.journal.read()
        if pending is None:
            return view, 0
        operation_trace("核对上次操作", phase="查验当前画面", action=ACTION_LABELS[pending.kind],
                        previous_tickets=pending.tickets, tickets=view.tickets, page=view.page.value, mode=view.mode)

        if (pending.kind == "start" and pending.tickets is not None and self.recovery_read is not None
                and view.page is Page.HOME and view.tickets is None):
            delay = self.journal.acknowledgement_wait()
            operation_trace("核对上次操作", phase="复核券数字形", previous_tickets=pending.tickets)
            try:
                view = self.observe(lambda current: self.known(current) and (current.page is not Page.HOME
                                    or (current.mode in MULTIPLIERS and current.tickets is not None)),
                                    f"上次开局前有 {pending.tickets} 张券，仍未读到一致的当前券数。请确认游戏里的待续局或结算。",
                                    timeout=delay + ACTION_TIMEOUT, earliest=time.monotonic() + delay,
                                    read=self.recovery_read)
            except RuntimeError as exc:
                operation_trace("核对上次操作", phase="券数复核未完成", reason=str(exc))
                raise
            operation_trace("核对上次操作", phase="券数复核结束", previous_tickets=pending.tickets,
                            tickets=view.tickets, page=view.page.value, mode=view.mode)

        def recoverable_home(current):
            return (current.page is Page.HOME and current.mode in MULTIPLIERS
                    and (pending.kind == "mode" or (pending.kind == "start"
                        and pending.tickets is not None and current.tickets == pending.tickets)))

        # A stopped worker may have left the tap in flight. Use its original
        # acknowledgement window before treating an unchanged home as stale.
        if recoverable_home(view) and not pending.receipt(view):
            delay = self.journal.acknowledgement_wait()
            if delay:
                view = self.observe(self.known, "还在等待上次操作回执，请确认游戏仍在活动页。",
                                    timeout=delay + ACTION_TIMEOUT, earliest=time.monotonic() + delay)

        paid_start = (pending.kind == "start" and pending.tickets is not None
                      and view.tickets == pending.tickets - pending.cost)
        settled = view.page is Page.HOME and (paid_start or pending.kind in ("resume", "shot", "skip", "exit"))
        if settled:
            self.journal.write(None)
            self.report("上次已回到活动首页，原局计入本次第 1 轮。")
            return view, 1

        entered = pending.kind == "start" and (
            view.playable or view.page in (Page.SKIP, Page.RESULT) or (
                view.page is Page.RESUME and (paid_start or None in (pending.tickets, view.tickets))))
        resumed_after_mode = pending.kind == "mode" and (
            view.playable or view.page in (Page.RESUME, Page.SKIP, Page.RESULT))
        if pending.receipt(view) or entered or resumed_after_mode:
            self.journal.write(None)
            self.report("已从当前画面核对上次操作。")
            return view, 0

        if recoverable_home(view):
            self.journal.write(None)
            if pending.kind == "mode":
                self.report("已确认当前倍率，清除上次切换倍率的待核对记录。")
            else:
                self.report(f"活动首页仍有 {view.tickets} 张券，已清除上次开局的待核对记录。")
            return view, 0

        detail = f"上次{ACTION_LABELS[pending.kind]}回执仍待核对。"
        if pending.tickets is not None and view.tickets is not None:
            detail += f"操作前 {pending.tickets} 张券，当前 {view.tickets} 张。"
        raise RuntimeError(f"{detail}请在游戏中确认待续局或结算后再启动。")

    def finish_board(self, view):
        while view.page is Page.BOARD:
            if view.tiles.count("key") == 2:
                return self.observe(lambda current: current.page in (Page.SKIP, Page.RESULT),
                                    "两把钥匙已开出，等待结算超时。", timeout=8)
            cells = [cell for cell, label in enumerate(view.tiles) if label == "closed"]
            if not cells:
                raise RuntimeError("本轮靶子已经打开，暂时无法确认结算。")
            cell = choice(cells)
            view = self.observe(lambda current: current == view, "靶面发生变化，已停止射击。")
            view = self.act(view, Action("shot", tiles=view.tiles, cell=cell), timeout=7)
        return view

    def enough_tickets(self, balance, needed, cost, completed, total):
        if balance is None or balance >= needed:
            return True
        if total:
            raise RuntimeError(f"剩余 {balance} 张神枪券，×{cost} 这批还需 {needed} 张。")
        self.report(f"已结算 {completed} 轮，剩余 {balance} 张神枪券，×{cost} 开局需要 {needed} 张。")
        return False

    def run(self, total, cost=1):
        if total < 0:
            raise ValueError("轮数不能为负数。")
        if cost not in MULTIPLIERS:
            raise ValueError("请选择 ×1 或 ×5。")
        view = self.observe(self.known,
                            "未识别到「正中靶心」活动。请打开游戏中的活动页面。")
        view, settled = self.reconcile(view)
        if settled:
            self.progress(settled, total)
        if view.page is not Page.HOME:
            self.report("当前待续局计入第 1 轮。")
        balance = view.tickets
        rounds = range(settled + 1, total + 1) if total else count(settled + 1)
        for completed in rounds:
            operation_trace("射击轮次", phase="开始处理", number=completed, total=total or None,
                            mode=cost, page=view.page.value)
            if view.page in (Page.HOME, Page.RESUME):
                resume = view.page is Page.RESUME
                boards_remaining = total - completed + 1 if total else 1
                needed = (boards_remaining - int(resume)) * cost
                if not self.enough_tickets(balance, needed, cost, completed - 1, total):
                    return
                if not resume:
                    if view.mode is None:
                        view = self.observe(lambda current: current.page is Page.HOME
                                            and current.mode in MULTIPLIERS,
                                            "活动已识别，但倍率按钮与开局票价未能一致确认。")
                    if view.mode != cost:
                        view = self.act(view, Action("mode", tickets=view.tickets, cost=cost))
                    if view.tickets is not None and view.tickets != balance:
                        balance = view.tickets
                        if not self.enough_tickets(balance, needed, cost, completed - 1, total):
                            return
                    if view.tickets is None:
                        self.report(f"未读到券数，本局按已识别的 ×{cost} 票价预估使用 {cost} 张券。")
                view = self.act(view, Action("resume" if resume else "start", tickets=view.tickets, cost=cost),
                                settle=1.75)
                if not resume and balance is not None:
                    balance -= cost
            view = self.finish_board(view)
            if view.page is Page.SKIP:
                view = self.act(view, Action("skip"), timeout=8)
                self.report("已点击跳过动画。")
            self.progress(completed, total)
            round_label = f"{completed}/{total}" if total else str(completed)
            self.report(f"第 {round_label} 轮已结算。")
            view = self.observe(lambda current: current.page is Page.RESULT, "结算提示未稳定。",
                                earliest=time.monotonic() + .75)
            view = self.act(view, Action("exit"))
            if view.tickets is not None:
                if balance is not None and view.tickets != balance:
                    self.report(f"预估余额 {balance} 张，活动首页读到 {view.tickets} 张，按当前券数继续。")
                balance = view.tickets
        if view.tickets is not None:
            self.report(f"已完成 {total} 轮，剩余 {view.tickets} 张神枪券。")
        else:
            estimate = balance
            if estimate is None and self.estimate_balance is not None:
                try:
                    estimate = self.estimate_balance(view)
                except Exception:
                    # Optional OCR cannot change a completed round's status.
                    estimate = None
            if estimate is not None:
                self.report(f"已完成 {total} 轮，预估剩余 {estimate} 张神枪券。")
            else:
                self.report(f"已完成 {total} 轮，暂未读取到剩余神枪券数量。")


def run_bound_dead_shot(adb, identity, total, stop, report, progress, *, cost=1):
    """Call under the standard worker's account lease."""
    index = int(identity.split(":")[1])
    boot = adb._device_boot_id(adb.device)
    if not boot:
        raise RuntimeError("未能核对 MuMu 的启动身份。")
    digest = sha256(identity.encode()).hexdigest()[:24]
    journal = Journal(CONFIG_DIR / f"dead_shot_pending_{digest}.json")
    vision = DeadShotVision()

    def verify():
        if stop.is_set():
            raise InterruptedError()
        output = adb.shell(["settings get secure android_id; cat /proc/sys/kernel/random/boot_id; dumpsys window"],
                           timeout=3).splitlines()
        if len(output) < 2 or output[0].strip().lower() != identity.rsplit(":", 1)[-1] or output[1].strip() != boot:
            raise RuntimeError("启动时绑定的 MuMu 账号或启动身份已变化。")
        if not any("mCurrentFocus=" in line and GAME_PACKAGE in line for line in output[2:]):
            raise RuntimeError("请让无尽冬日在所选 MuMu 实例内保持前台。")

    def tap(view, point, reserve):
        verify()
        if view.page in (Page.HOME, Page.RESUME) and point in (POINTS["start"], POINTS["mode"], POINTS["resume"]):
            fresh = read()
            tickets_changed = (point == POINTS["start"] and fresh.tickets is not None
                               and view.tickets is not None and fresh.tickets != view.tickets)
            if not fresh.same_layout(view) or tickets_changed:
                raise RuntimeError("输入前活动倍率或票数发生变化，已停止。")
            if point == POINTS["start"] and fresh.tickets is not None and fresh.tickets < fresh.mode:
                raise RuntimeError(f"开始前读到 {fresh.tickets} 张券，×{fresh.mode} 开局票数不足。")
            view = fresh
        if stop.is_set():
            raise InterruptedError()
        x, y = map_content_point(point, CANVAS, view.image)
        reserve()
        adb.shell(["input", "tap", str(x), str(y)], timeout=3)

    verify()
    with RouteCapture(adb, index) as capture:
        def read():
            return vision.read(capture.screenshot(timeout=3))

        def normalized(view):
            viewport = content_viewport(view.image)
            return view.image.crop(viewport.box).convert("RGB").resize(CANVAS, Image.Resampling.BICUBIC)

        def recovery_read():
            view = read()
            if view.page is Page.HOME and view.mode in MULTIPLIERS and view.tickets is None:
                return replace(view, tickets=vision.recovery_balance(normalized(view)))
            return view

        def estimate_balance(view):
            if stop.is_set():
                return None
            return vision.balance(normalized(view))

        DeadShotRun(read, tap, journal, stop, report, progress,
                    estimate_balance=estimate_balance, recovery_read=recovery_read).run(total, cost)
