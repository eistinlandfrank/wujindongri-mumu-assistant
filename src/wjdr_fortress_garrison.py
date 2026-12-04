"""Check the fortress control countdown on the verified kingdom map."""
from __future__ import annotations

from datetime import datetime, timedelta
import re
from time import monotonic

import numpy as np
from PIL import Image

import wjdr_fortress as fortress


KINGDOM = 700
MAP_POINTS = {
    "堡垒1": (237, 828), "堡垒2": (237, 606), "堡垒3": (237, 348), "堡垒4": (366, 237),
    "堡垒5": (588, 237), "堡垒6": (846, 237), "堡垒7": (957, 348), "堡垒8": (957, 606),
    "堡垒9": (957, 828), "堡垒10": (846, 957), "堡垒11": (606, 957), "堡垒12": (366, 957),
    "要塞1": (597, 800), "要塞2": (400, 597), "要塞3": (597, 400), "要塞4": (800, 597),
}
PROBE_SECONDS = 18
WATCH_SECONDS = 30
SWEEP_PAUSE_SECONDS = 2
FIELD_BOXES = ((178, 550, 273, 617), (426, 550, 523, 617))
FIELD_DIGITS = ((189, 567, 257, 601), (442, 567, 515, 601))
MAP_BAR = (90, 920, 470, 1035)


def map_coordinate(lines):
    return _parse_coordinate(fortress._text_in(lines, MAP_BAR))


def _parse_coordinate(words):
    for text in words:
        match = re.search(r"#\s*(\d+)[(〔\[【](\d+)[,、](\d+)[)〕\]】]", text)
        if match:
            return tuple(map(int, match.groups()))
    return None


def coordinate_form(lines):
    return ("坐标" in fortress._text_in(lines, (273, 367, 400, 435))
            and "前往" in fortress._text_in(lines, (262, 648, 410, 725)))


def coordinate_editor(lines):
    return ("坐标" in fortress._text_in(lines, (273, 367, 400, 435))
            and "OK" in fortress._text_in(lines, (579, 1120, 672, 1194)))


def _local_words(image, ocr, box, language="zh-Hans-CN"):
    crop = image.crop(box)
    return [fortress.compact(row["text"]) for row in
            ocr(crop.resize((crop.width * 3, crop.height * 3), Image.Resampling.LANCZOS), language)]


def _control_seconds(text):
    text = text.removeprefix("距离控制").lstrip(":：").translate(str.maketrans("Oo.", "00:"))
    match = re.fullmatch(r"([0-9]{1,2}):([0-5][0-9]):([0-5][0-9])", text)
    if not match:
        return None
    hours, minutes, seconds = map(int, match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    return total if total <= int(fortress.KEY_MAIL_DELAY.total_seconds()) else None


def _owner_matches(image, lines, ocr, y, tag):
    owner_box = (160, y + 12, 510, y + 56)
    boundary = r"(?:\]|[\u3400-\u9fff])" if re.fullmatch(r"[A-Za-z0-9-]+", tag) else r"\]"
    pattern = rf"^\[{re.escape(tag)}{boundary}"
    if any(re.match(pattern, text) for text in fortress._text_in(lines, owner_box)):
        return True
    opening = fortress._fortress_ui_template("garrison_owner_open")
    closing = fortress._fortress_ui_template("garrison_owner_close")
    if opening is None or closing is None:
        return False
    left = fortress._match_fortress_ui_template(image, owner_box, opening)
    if left is None:
        return False
    x, top = left
    local = fortress.embedded_text(ocr, image.crop((x - 3, top - 3, x + 93, top + opening.shape[0] + 5)))
    if local and re.match(pattern, fortress.compact(local)):
        return True
    search = (x + 5 * len(tag), top - 3, x + 11 * len(tag) + closing.shape[1], top + closing.shape[0] + 3)
    right = fortress._match_fortress_ui_template(image, search, closing)
    if right is None:
        return False
    # The two visible brackets bound the exact tag, even when OCR renders the
    # closing bracket as an l or I next to a Chinese player name.
    box = (x - 3, top - 3, right[0] + closing.shape[1] + 2, top + opening.shape[0] + 5)
    words = _local_words(image, ocr, box, "en-US")
    bracketed = rf"[\[(]{re.escape(tag)}[\])lI|]"
    return any(re.fullmatch(bracketed, text) for text in words)


def control_seconds(image, lines, ocr, name, tag):
    expected = MAP_POINTS.get(name)
    if expected is None or coordinate_in_frame(image, lines, ocr) != (KINGDOM, *expected):
        return None
    labels = [row for row in lines if row.get("words") and fortress.compact(row["text"]).startswith("距离控制")
              and 170 < row["words"][0]["x"] < 480 and 320 < row["words"][0]["y"] < 750]
    if len(labels) > 1:
        return None
    timer_text = ""
    if labels:
        first = labels[0]["words"][0]
        x, y = round(first["x"]), round(first["y"])
        timer_text = fortress.compact(labels[0]["text"])
    else:
        clock = fortress._fortress_ui_template("garrison_clock")
        if clock is None:
            return None
        mark = fortress._match_fortress_ui_template(image, (140, 315, 535, 796), clock)
        if mark is None:
            return None
        x, y = mark[0] + 31, mark[1] + 5
    heading = (175, y - 56, 515, y - 9)
    wanted = name[2:] + "号" + name[:2]
    if wanted not in fortress._text_in(lines, heading):
        if wanted not in _local_words(image, ocr, heading):
            return None
    if not _owner_matches(image, lines, ocr, y, tag):
        return None
    seconds = _control_seconds(timer_text)
    if seconds is not None:
        return seconds
    timer_box = (x + 64, y - 7, x + 155, y + 23)
    local = fortress.embedded_text(ocr, image.crop(timer_box))
    if local and (seconds := _control_seconds(fortress.compact(local))) is not None:
        return seconds
    cropped = _local_words(image, ocr, timer_box)
    values = [time for text in cropped if (time := _control_seconds(text)) is not None]
    return values[0] if len(values) == 1 else None


def coordinate_in_frame(image, lines, ocr):
    current = map_coordinate(lines)
    if current:
        return current
    return _parse_coordinate(_local_words(image, ocr, (193, 966, 427, 1025)))


def _coordinate_search_button(lines, coordinate):
    for row in lines:
        if not row.get("words"):
            continue
        word = row["words"][0]
        x, y = word["x"], word["y"]
        if 90 <= x < 470 and 920 <= y < 1035:
            if _parse_coordinate((fortress.compact(row["text"]),)) == coordinate:
                return round(x - 20), round(y + 5)
    return 220, 996


def previous_targets(run, now, current):
    visits = []
    for station in run["route"][:run["index"]]:
        tag = station["alliance"]
        if tag == current:
            continue
        eligible = {due: cutoff for due in fortress.pending_key_settlements(run, tag)
                    if (cutoff := fortress.key_return_by(run, tag, due)) > now}
        if not eligible:
            continue
        received = run.get("key_mail", {}).get(tag, {})
        missed = run.get("missed_victories", {}).get(tag, {})
        for entry in fortress.resolved_station(run, station)["targets"]:
            name = f"{entry['kind']}{entry['number']}"
            if name not in MAP_POINTS or name in received or name in missed:
                continue
            mapped = fortress.garrison_settlement_for_target(run, tag, name)
            if mapped is not None:
                if mapped in eligible:
                    visits.append((eligible[mapped], False, tag, name))
                continue
            forecasts = [fortress.parse_stamp(row["arrival"]) + fortress.KEY_MAIL_DELAY
                         for row in run.get("march_timing_history", {}).get(tag, []) if row["target"] == name]
            ranked = [cutoff for due, cutoff in eligible.items() if any(
                abs(due - forecast) <= 2 * fortress.MARCH_TIME_TOLERANCE for forecast in forecasts)]
            visits.append((min(ranked or eligible.values()), not bool(ranked), tag, name))
    return [(tag, name) for _, _, tag, name in sorted(visits)]


def record_countdown(run, tag, name, expires, now) -> bool | None:
    """Return True for a changed key time, False for a stable read, None if unpaired."""
    tolerance = fortress.MARCH_TIME_TOLERANCE
    if not now - tolerance <= expires <= now + fortress.KEY_MAIL_DELAY + tolerance:
        return None
    if name in run.get("key_mail", {}).get(tag, {}):
        return None
    existing = run.get("garrison_keys", {}).get(tag, {})
    pending = fortress.pending_key_settlements(run, tag)
    mapped = fortress.garrison_settlement_for_target(run, tag, name)
    if mapped is not None:
        if mapped not in pending:
            return None
        prior = fortress.garrison_key_time(run, tag, mapped)
        if expires == prior or (expires > now and abs(expires - prior) <= tolerance):
            return False
        settle = mapped
    else:
        unpaired = [due for due in pending if fortress.format_stamp(due) not in existing]
        forecasts = [fortress.parse_stamp(row["arrival"]) + fortress.KEY_MAIL_DELAY
                     for row in run.get("march_timing_history", {}).get(tag, []) if row["target"] == name]
        supported = [due for due in unpaired if any(abs(due - estimate) <= 2 * tolerance for estimate in forecasts)]
        if len(supported) == 1:
            settle = supported[0]
        else:
            ordered = sorted((due for due in unpaired if abs(expires - due) <= fortress.KEY_MARCH_GAP),
                             key=lambda due: abs(expires - due))
            if not ordered or (len(ordered) > 1
                               and abs(expires - ordered[1]) - abs(expires - ordered[0]) <= 2 * tolerance):
                return None
            settle = ordered[0]
    run.setdefault("garrison_keys", {}).setdefault(tag, {})[fortress.format_stamp(settle)] = {
        "target": name, "due": fortress.format_stamp(expires),
    }
    return True


class GarrisonMap:
    def __init__(self, target, ocr, stop, deadline):
        self.target, self.ocr, self.stop = target, ocr, stop
        self.deadline = deadline

    def _remaining(self):
        if self.stop.is_set():
            raise InterruptedError()
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            raise fortress.PageNotVerified("驻防核对时间窗口已用完")
        return seconds

    def _read(self):
        frame = self.target.screenshot(timeout=min(fortress.RECOVERY_SECONDS, self._remaining()))
        observed = datetime.now(fortress.SHANGHAI).replace(microsecond=0)
        image = fortress.normalize_frame(frame)
        return frame, image, self.ocr(image), observed

    def _wait(self, identify, error, *, tolerance=None):
        previous = None
        until = min(self.deadline, monotonic() + fortress.RECOVERY_SECONDS)
        while monotonic() < until:
            frame, image, lines, clock = self._read()
            result = identify(image, lines, clock)
            if result is not None and previous is not None:
                if tolerance is None and previous == result:
                    return frame, result
                if tolerance is not None and abs(previous - result) <= tolerance:
                    return frame, min(previous, result)
            previous = result
            self.stop.wait(min(.08, max(0, until - monotonic())))
        raise fortress.PageNotVerified(error)

    def _tap(self, frame, point):
        x, y = fortress.map_content_point(point, fortress.REFERENCE, frame)
        self._input(["input", "tap", str(x), str(y)])

    def _input(self, args):
        if not self.target.foreground_is_game():
            raise InterruptedError()
        self.target.shell(args, timeout=min(3, self._remaining()))

    def _world(self, image, lines, _clock):
        if not (fortress.game_root_picture(image) or fortress.is_game_root(lines)):
            return None
        coordinate = coordinate_in_frame(image, lines, self.ocr)
        return coordinate

    @staticmethod
    def _form(_image, lines, _clock):
        return True if coordinate_form(lines) and not coordinate_editor(lines) else None

    @staticmethod
    def _editor(_image, lines, _clock):
        return True if coordinate_editor(lines) else None

    def _fields(self, image, lines):
        if not coordinate_form(lines):
            return None
        values = []
        for digits, box in zip(FIELD_DIGITS, FIELD_BOXES):
            pixels = np.asarray(image.crop(digits), dtype=np.int16)
            glyphs = (pixels.min(axis=2) > 206) & (np.ptp(pixels, axis=2) < 45)
            repeated = fortress._read_repeated_glyphs(glyphs, self.ocr)
            if match := re.fullmatch(r"([0-9]{1,4})\1\1", repeated):
                values.append(int(match[1]))
                continue
            words = _local_words(image, self.ocr, box, "en-US")
            if len(words) != 1 or not re.fullmatch(r"[0-9]{1,4}", words[0]):
                return None
            values.append(int(words[0]))
        return tuple(values)

    def read(self, name, tag):
        xy = MAP_POINTS[name]
        def source(image, lines, clock):
            coordinate = self._world(image, lines, clock)
            if coordinate:
                return coordinate
            if fortress.game_root_picture(image) and "野外" in fortress._text_in(lines, (557, 1148, 668, 1192)):
                return "town"
            return None

        frame, coordinate = self._wait(source, "未确认王国地图坐标栏")
        if coordinate == "town":
            self._tap(frame, (611, 1141))
            frame, coordinate = self._wait(self._world, "出城后未确认野外坐标")
        if coordinate[0] != KINGDOM:
            raise fortress.PageNotVerified(f"王国 {coordinate[0]} 没有已核对的据点坐标")
        if coordinate[1:] != xy:
            def map_entry(image, lines, clock):
                current = self._world(image, lines, clock)
                return _coordinate_search_button(lines, current) if current else None

            frame, search = self._wait(map_entry, "地图坐标搜索入口未确认")
            self._tap(frame, search)
            frame, _ = self._wait(self._form, "坐标输入框未确认")
            for x, value in zip((229, 479), xy):
                self._tap(frame, (x, 582))
                self._wait(self._editor, "坐标数字编辑框未确认")
                self._input(["input", "keyevent", "123", "67", "67", "67", "67"])
                self._input(["input", "text", str(value)])
                frame, _ = self._wait(self._editor, "坐标输入回执未确认")
                self._tap(frame, (637, 1164))
                frame, _ = self._wait(self._form, "坐标输入未返回表单")
            frame, _ = self._wait(
                lambda image, lines, _clock: xy if self._fields(image, lines) == xy else None,
                "坐标表单与目标不符")
            self._tap(frame, (333, 702))

        def expires(image, lines, clock):
            if not (fortress.game_root_picture(image) or fortress.is_game_root(lines)):
                return None
            seconds = control_seconds(image, lines, self.ocr, name, tag)
            return clock + timedelta(seconds=seconds) if seconds is not None else None

        _, due = self._wait(expires, "驻防计时、据点编号或占领联盟未确认",
                            tolerance=fortress.MARCH_TIME_TOLERANCE)
        return due

    def restore_world(self):
        def root(image, lines, _clock):
            return True if fortress.game_root_picture(image) or fortress.is_game_root(lines) else None

        def page(image, lines, clock):
            if self._editor(image, lines, clock):
                return "editor"
            if self._form(image, lines, clock):
                return "form"
            if root(image, lines, clock):
                return "world"
            return None

        _, state = self._wait(page, "核对驻防后未能确认野外或坐标表单")
        if state == "editor":
            self._input(["input", "keyevent", "4"])
            self._wait(self._form, "关闭坐标输入后未确认表单")
            state = "form"
        if state == "form":
            self._input(["input", "keyevent", "4"])
            self._wait(root, "关闭坐标表单后未确认野外")
