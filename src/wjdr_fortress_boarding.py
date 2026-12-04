"""Board a matched fortress rally with the same one-shield checks as Beast."""
from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from time import monotonic

import numpy as np

import wjdr_fortress as fortress
from wjdr_backend import map_content_point
from wjdr_bear import WIDTH as WAR_WIDTH
from wjdr_bear_war import green_plus
from wjdr_beast_hunt import beast_cleared_first_shield_plus, beast_mixed_single_shield


@dataclass(frozen=True)
class Rally:
    name: str
    departure: datetime
    plus: tuple[int, int]


def visible_rallies(image, rows, wanted, observed):
    width, height = image.size
    war_height = round(WAR_WIDTH * height / width)
    war = None
    for name, seconds, header, bottom in rows:
        if name not in wanted or seconds <= 0:
            continue
        if war is None:
            war = image.resize((WAR_WIDTH, war_height))
        top = round(header * war_height / height)
        end = round(bottom * war_height / height)
        # Bear's plus sits below the captain name inside this rally card.
        points = [point for offset in (66, 46, 86)
                  if (point := green_plus(war, top + offset)) and top + 115 < point[1] < end - 15]
        # An edge of a crop can shift the same template peak by a pixel.
        if points and all(max(axis) - min(axis) <= 3 for axis in zip(*points)):
            x, y = points[0]
            yield Rally(name, observed + timedelta(seconds=seconds),
                        (round(x * width / WAR_WIDTH), round(y * height / war_height)))


def _same_rally(a, b):
    return a.name == b.name and abs(a.departure - b.departure) <= fortress.MARCH_TIME_TOLERANCE


def _same_button(a, b):
    return _same_rally(a, b) and all(abs(x - y) <= 4 for x, y in zip(a.plus, b.plus))


def formation_target(image, lines):
    labels = fortress._text_in(lines, (0, 0, 320, 68))
    matches = [f"{kind}{int(number)}" for label in labels
               if (match := re.fullmatch(r"[令〈<‹く匕←]?目标:?([1-9][0-9]?)号(堡垒|要塞)", label))
               for number, kind in (match.groups(),) if int(number) <= fortress.TARGET_LIMITS[kind]]
    return matches[0] if len(matches) == 1 else None


def fortress_formation(frame, ocr, name):
    image = fortress.normalize_frame(frame)
    lines = ocr(image)
    if formation_target(image, lines) != name:
        return None
    red, green, blue = np.asarray(image.crop((465, 1094, 592, 1150)), dtype=np.int16).transpose(2, 0, 1)
    enabled = ((blue > 155) & (blue - green > 28) & (green - red > 27)).mean() > .35
    dispatch = None
    if enabled:
        if "出征" not in fortress._text_in(lines, (435, 1080, 630, 1168)):
            return None
        dispatch = map_content_point((523, 1132), image.size, frame)
    counts = beast_mixed_single_shield(frame, formation_enabled=bool(dispatch))
    return (*counts, dispatch) if counts is not None else None


def _await_two(target, stop, read, message):
    previous = None
    deadline = monotonic() + fortress.RECOVERY_SECONDS
    while monotonic() < deadline:
        if stop.is_set():
            raise InterruptedError()
        frame = target.screenshot(timeout=max(0.1, deadline - monotonic()))
        if monotonic() >= deadline:
            break
        state = read(frame)
        if state is not None and state == previous:
            return frame, state
        previous = state
        if stop.wait(0.08):
            raise InterruptedError()
    raise fortress.PageNotVerified(message)


class FortressBoarding:
    def __init__(self, target, ocr, stop, run, tag, save, notify):
        self.target, self.ocr, self.stop = target, ocr, stop
        self.run, self.tag, self.save, self.notify = run, tag, save, notify
        self.reset()

    def reset(self):
        self.previous = ()
        self.has_candidate = False

    def _war_list(self, frame):
        image = fortress.normalize_frame(frame)
        return "war" if fortress.rally_war_page(image, self.ocr(image)) else None

    def _tap_physical(self, point):
        if self.stop.is_set() or not self.target.foreground_is_game():
            raise InterruptedError()
        self.target.shell(["input", "tap", str(point[0]), str(point[1])], timeout=fortress.RECOVERY_SECONDS)

    def _leave_formation(self, rally, record, state, note):
        def editor(raw):
            image = fortress.normalize_frame(raw)
            return "formation" if formation_target(image, self.ocr(image)) == rally.name else None

        frame, _ = _await_two(self.target, self.stop, editor, note)
        fortress.tap_verified_transition(self.target, self.stop, frame, (37, 36))
        _await_two(self.target, self.stop, self._war_list, "尚未核对到返回后的堡垒集结页")
        record["state"] = state
        self.save()
        self.notify(f"[{self.tag}] {rally.name} · {note}，继续跟踪行军")

    def _board(self, frame, rally, record):
        def editor(raw):
            return fortress_formation(raw, self.ocr, rally.name)

        def source(raw):
            if (formation := editor(raw)) is not None:
                return "formation", formation
            if self._war_list(raw):
                return "war", None
            return None

        fortress.tap_verified_transition(self.target, self.stop, frame, rally.plus)
        frame, (page, formation) = _await_two(self.target, self.stop, source, "未核对到堡垒上车的编队或集结页")
        # A slow transition can leave the prior list visible for the first two frames.
        if page == "war":
            try:
                frame, formation = _await_two(
                    self.target, self.stop, editor, "上车按钮未进入编队")
            except fortress.PageNotVerified:
                _await_two(self.target, self.stop, self._war_list,
                           "点上车后未核对到当前页面")
                record["state"] = "unavailable"
                self.save()
                self.notify(f"[{self.tag}] {rally.name} 暂未进入编队，继续跟踪行军")
                return

        self.finish_formation(rally, record, formation)

    def finish_formation(self, rally, record, formation):
        def counts(raw):
            return fortress_formation(raw, self.ocr, rally.name)

        def one_shield(raw):
            state = counts(raw)
            return state[3] if state and state[:2] == (1, 1) else None

        try:
            total, shields, clear, _ = formation
            if (total, shields) != (1, 1):
                if total:
                    self._tap_physical(clear)
                _, plus = _await_two(self.target, self.stop, lambda raw: beast_cleared_first_shield_plus(raw, counts),
                                     "未核对到清零后的盾兵加号")
                self._tap_physical(plus)
            _, dispatch = _await_two(self.target, self.stop, one_shield,
                                     "未核对到 1 个盾兵和可用的出征按钮")
        except fortress.PageNotVerified as error:
            self._leave_formation(rally, record, "unverified", str(error))
            return
        if datetime.now(fortress.SHANGHAI) >= rally.departure:
            self._leave_formation(rally, record, "expired", "已到集结出发时间")
            return

        record["state"] = "dispatch_pending"
        self.save()
        self._tap_physical(dispatch)
        _await_two(self.target, self.stop, self._war_list,
                   "单兵出征已提交，未核对到集结页回执")
        record["state"] = "submitted"
        self.save()
        self.notify(f"[{self.tag}] {rally.name} 已提交 1 个盾兵上车")

    def observe(self, frame, image, rows, wanted, observed):
        previous = self.previous
        self.previous = tuple(visible_rallies(image, rows, wanted, observed))
        self.has_candidate = False
        records = self.run.get("rally_boardings", {}).get(self.tag, [])
        for rally in sorted(self.previous, key=lambda item: item.departure):
            if sum(_same_rally(rally, item) for item in self.previous) != 1:
                continue
            prior_target = [record for record in records if record["target"] == rally.name]
            if any(record["state"] in {"dispatch_pending", "submitted"} for record in prior_target):
                continue
            nearby = [record for record in prior_target if
                      abs(fortress.parse_stamp(record["departure"]) - rally.departure) <= timedelta(seconds=8)]
            if nearby and (len(nearby) > 1 or nearby[0]["state"] != "unverified"):
                continue
            if (rally.departure - datetime.now(fortress.SHANGHAI)).total_seconds() <= 2:
                continue
            self.has_candidate = True
            if not any(_same_button(rally, prior) for prior in previous):
                continue
            record = {"target": rally.name, "departure": fortress.format_stamp(rally.departure), "state": "opening"}
            self.run.setdefault("rally_boardings", {}).setdefault(self.tag, []).append(record)
            self.save()
            self.reset()
            self._board(frame, rally, record)
            return True
        return False
