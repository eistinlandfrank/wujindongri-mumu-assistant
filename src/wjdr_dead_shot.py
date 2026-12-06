"""Recognize and play 正中靶心 on a device leased by the caller."""

from dataclasses import asdict, dataclass, field
from enum import Enum
from hashlib import sha256
import json
from pathlib import Path
from random import choice
import time

import numpy as np
from PIL import Image, ImageChops, ImageStat

from wjdr_backend import CONFIG_DIR, GAME_PACKAGE, _atomic_json_write, content_viewport, map_content_point, resource_path
from wjdr_fortress_ocr import _local_chinese_line
from wjdr_mumu_ipc import RouteCapture


CANVAS = (720, 1280)
TARGETS = tuple((x, y) for y in (732, 927, 1122) for x in (115, 277, 439, 601))
TILE_LABELS = ("closed", "key", "upgrade", "plus")
BOXES = {
    "title": (39, 210, 209, 253),
    "ticket": (523, 266, 562, 311),
    "start": (247, 1098, 479, 1171),
    "x1": (558, 1115, 610, 1153),
    "resume": (222, 1091, 496, 1163),
    "pause": (34, 35, 86, 86),
    "quality": (215, 571, 348, 607),
    "info": (654, 34, 687, 67),
    "result": (263, 1168, 457, 1201),
    "skip": (313, 1171, 408, 1201),
}
POINTS = {"start": (359, 1131), "resume": (356, 1130), "skip": (357, 1186), "exit": (356, 1185)}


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

    @property
    def playable(self) -> bool:
        return self.page is Page.BOARD and len(self.tiles) == len(TARGETS)


def difference(first, second):
    return sum(ImageStat.Stat(ImageChops.difference(first, second)).mean) / 3


def tile_box(cell):
    x, y = TARGETS[cell]
    return x - 49, y - 49, x + 49, y + 49


def white_mask(image, minimum=138, spread=45):
    rgb = np.asarray(image)
    low = rgb.min(axis=2)
    return (low > minimum) & ((rgb.max(axis=2) - low) < spread)


class DeadShotVision:
    def __init__(self):
        assets = resource_path("assets/dead_shot")
        self.samples = {}
        for name in (*BOXES, "targets", *TILE_LABELS[1:]):
            with Image.open(assets / f"{name}.png") as image:
                self.samples[name] = image.convert("RGB")
        self.closed = tuple(self.samples["targets"].crop((n * 98, 0, (n + 1) * 98, 98))
                            for n in range(len(TARGETS)))
        self.captions = {name: white_mask(self.samples[name], 145, 36) for name in ("result", "skip")}

    def matches(self, image, name, threshold):
        return difference(image.crop(BOXES[name]), self.samples[name]) < threshold

    def caption(self, image, name):
        sample = self.captions[name]
        return sample.sum() > 75 and white_mask(image.crop(BOXES[name]))[sample].mean() > .76

    def tiles(self, image):
        values = []
        for cell in range(len(TARGETS)):
            tile = image.crop(tile_box(cell))
            if difference(tile, self.closed[cell]) < 12:
                values.append("closed")
                continue
            scores = sorted((difference(tile, self.samples[label]), label) for label in TILE_LABELS[1:])
            if scores[0][0] >= 12.5 or scores[1][0] - scores[0][0] <= 4:
                return ()
            values.append(scores[0][1])
        return tuple(values)

    @staticmethod
    def balance(image):
        model = _local_chinese_line()
        if model is None:
            return None
        text, confidence = model.recognize(image.crop((568, 274, 638, 304)))
        if confidence >= .94 and text.isascii() and text.isdecimal():
            return int(text)
        return None

    def read(self, screenshot):
        viewport = content_viewport(screenshot)
        if not .52 < viewport.width / viewport.height < .61:
            return Reading(Page.UNKNOWN, image=screenshot)
        image = screenshot.crop(viewport.box).convert("RGB").resize(CANVAS, Image.Resampling.BICUBIC)
        if self.matches(image, "title", 7) and self.matches(image, "ticket", 9):
            if self.matches(image, "start", 9) and self.matches(image, "x1", 8):
                return Reading(Page.HOME, self.balance(image), image=screenshot)
            if self.matches(image, "resume", 8):
                return Reading(Page.RESUME, self.balance(image), image=screenshot)
        if self.matches(image, "pause", 7) and self.matches(image, "quality", 10) and self.matches(image, "info", 9):
            return Reading(Page.BOARD, tiles=self.tiles(image), image=screenshot)
        if max(image.getpixel((350, 110))) < 166:
            if self.caption(image, "result"):
                return Reading(Page.RESULT, image=screenshot)
            if self.caption(image, "skip"):
                return Reading(Page.SKIP, image=screenshot)
        return Reading(Page.UNKNOWN, image=screenshot)


@dataclass(frozen=True)
class Action:
    kind: str
    tickets: int | None = None
    tiles: tuple[str, ...] = ()
    cell: int | None = None

    def receipt(self, view):
        if self.kind == "start":
            return view.playable and view.tiles == ("closed",) * len(TARGETS)
        if self.kind == "resume":
            return view.playable
        if self.kind == "shot":
            if view.page in (Page.SKIP, Page.RESULT):
                return self.tiles.count("key") == 1
            return (view.playable and view.tiles[self.cell] != "closed"
                    and view.tiles[:self.cell] == self.tiles[:self.cell]
                    and view.tiles[self.cell + 1:] == self.tiles[self.cell + 1:])
        if self.kind == "skip":
            return view.page is Page.RESULT
        return view.page is Page.HOME and view.tickets is not None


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
        action = Action(value["kind"], value.get("tickets"), tuple(value.get("tiles", ())), value.get("cell"))
        if action.kind == "shot" and (
            type(action.cell) is not int or not 0 <= action.cell < len(TARGETS)
            or len(action.tiles) != len(TARGETS) or not set(action.tiles) <= set(TILE_LABELS)
            or action.tiles[action.cell] != "closed"
        ):
            raise RuntimeError("上次射击记录不完整。")
        if action.kind == "start" and (type(action.tickets) is not int or action.tickets <= 0):
            raise RuntimeError("上次开局票数记录不完整。")
        return action

    def write(self, action):
        _atomic_json_write(self.path, asdict(action) if action else {})


class DeadShotRun:
    def __init__(self, read, tap, journal, stop, report, progress):
        self.read = read
        self.tap = tap
        self.journal = journal
        self.stop = stop
        self.report = report
        self.progress = progress

    def check_stop(self):
        if self.stop.is_set():
            raise InterruptedError()

    def observe(self, accepts, message, *, timeout=6, earliest=0):
        deadline = time.monotonic() + timeout
        previous = None
        while time.monotonic() < deadline:
            self.check_stop()
            view = self.read()
            if time.monotonic() >= earliest and accepts(view):
                if view == previous:
                    return view
                previous = view
                continue
            previous = None
            self.stop.wait(.09)
        raise RuntimeError(message)

    def act(self, view, action, *, settle=0, timeout=6):
        self.check_stop()
        if self.journal.read() is not None:
            raise RuntimeError("上一次操作回执待核对。")
        point = TARGETS[action.cell] if action.kind == "shot" else POINTS[action.kind]
        self.tap(view, point, lambda: self.journal.write(action))
        next_view = self.observe(action.receipt, "游戏未确认上次操作，请核对当前画面后再启动。",
                                 timeout=timeout, earliest=time.monotonic() + settle)
        self.journal.write(None)
        return next_view

    @staticmethod
    def known(view):
        return view.playable or view.page in (Page.SKIP, Page.RESULT) or (
            view.page in (Page.HOME, Page.RESUME) and view.tickets is not None)

    def reconcile(self, view):
        pending = self.journal.read()
        if pending is None:
            return
        entered_and_settled = (view.page is Page.HOME and pending.kind == "start"
                               and view.tickets == pending.tickets - 1)
        manually_settled = view.page is Page.HOME and pending.kind in ("resume", "shot", "skip")
        entered_and_playable = pending.kind == "start" and view.playable
        if pending.receipt(view) or entered_and_playable or entered_and_settled or manually_settled:
            self.journal.write(None)
            self.report("已从当前画面核对上次操作。")
            return
        raise RuntimeError("上次操作回执仍待核对。请在游戏中确认待续局或结算后再启动。")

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

    def run(self, total):
        if total < 1:
            raise ValueError("轮数必须大于零。")
        view = self.observe(self.known, "请打开游戏内的「正中靶心」并选择 ×1，确认票数显示。")
        self.reconcile(view)
        if view.page is not Page.HOME:
            self.report("当前待续局计入第 1 轮。")
        for completed in range(1, total + 1):
            balance = view.tickets
            if view.page in (Page.HOME, Page.RESUME):
                resume = view.page is Page.RESUME
                needed = total - completed + (0 if resume else 1)
                if balance < needed:
                    raise RuntimeError(f"剩余 {balance} 张神枪券，这批还需 {needed} 张。")
                view = self.observe(lambda current: current == view, "活动入口或票数发生变化。")
                view = self.act(view, Action("resume" if resume else "start", tickets=balance), settle=1.75)
                if not resume:
                    balance -= 1
            view = self.finish_board(view)
            if view.page is Page.SKIP:
                view = self.act(view, Action("skip"), timeout=8)
            self.progress(completed, total)
            self.report(f"第 {completed}/{total} 轮已结算。")
            view = self.observe(lambda current: current.page is Page.RESULT, "结算提示未稳定。",
                                earliest=time.monotonic() + .75)
            view = self.act(view, Action("exit"))
            if balance is not None and view.tickets != balance:
                raise RuntimeError(f"票数回执不符，预计 {balance} 张，读到 {view.tickets} 张。")
        self.report(f"已完成 {total} 轮，剩余 {view.tickets} 张神枪券。")


def run_bound_dead_shot(adb, identity, total, stop, report, progress):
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
        if stop.is_set():
            raise InterruptedError()
        x, y = map_content_point(point, CANVAS, view.image)
        reserve()
        adb.shell(["input", "tap", str(x), str(y)], timeout=3)

    verify()
    with RouteCapture(adb, index) as capture:
        def read():
            return vision.read(capture.screenshot(timeout=3))

        DeadShotRun(read, tap, journal, stop, report, progress).run(total)
