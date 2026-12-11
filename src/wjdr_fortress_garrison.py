"""Check the fortress control countdown on the verified kingdom map."""
from __future__ import annotations

from datetime import datetime, timedelta
import re
from time import monotonic

import numpy as np
from PIL import Image

import wjdr_fortress as fortress
from wjdr_backend import match_daily_city_wilderness_entry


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
WORLD_NAV = (552, 1090, 673, 1196)
COORDINATE_DIALOG = (135, 360, 535, 730)
EDITOR_FOOTER = (535, 1084, 673, 1196)
GARRISON_PANEL = (140, 268, 545, 810)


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
    return _editor_confirm_point(lines) is not None


def _editor_confirm_point(lines):
    if not coordinate_form(lines):
        return None
    for row in lines:
        if fortress.compact(row["text"]).upper() != "OK" or not row.get("words"):
            continue
        word = row["words"][0]
        x, y = word["x"], word["y"]
        if 540 <= x < 672 and 1087 <= y < 1194:
            return round(x + word.get("width", 22) / 2), round(y + word.get("height", 22) / 2)
    return None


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
    lens = _coordinate_search_button(image)
    if lens is None:
        return None
    x, y = lens
    box = (x + 15, y - 15, x + 200, y + 17)
    local = fortress.embedded_text(ocr, image.crop(box))
    if local and (current := _parse_coordinate((fortress.compact(local),))):
        return current
    return _parse_coordinate(_local_words(image, ocr, box))


def _coordinate_search_button(image):
    icon = fortress._fortress_ui_template("garrison_coordinate_search")
    if icon is None:
        return None
    position = fortress._match_fortress_ui_template(image, MAP_BAR, icon)
    if position is None:
        return None
    x, y = position
    height, width = icon.shape
    pixels = np.asarray(image.crop((x, y, x + width, y + height)).convert("L"))
    bright = icon >= 190
    if (pixels[bright] >= icon[bright] - 32).mean() < .72:
        return None
    return x + width // 2, y + height // 2


def previous_targets(run, now, current):
    visits = []
    for index, station in enumerate(run["route"]):
        tag = station["alliance"]
        eligible = {due: cutoff for due in fortress.pending_key_settlements(run, tag)
                    if (cutoff := fortress.key_return_by(run, tag, due)) > now}
        if not eligible:
            continue
        received = run.get("key_mail", {}).get(tag, {})
        missed = run.get("missed_victories", {}).get(tag, {})
        targets = fortress.resolved_station(run, station)["targets"]
        reward_count = sum(fortress._key_settlement_counts(run, tag).values())
        claimed = run.get("mail", {}).get(tag, {})
        identified = run.get("victory_targets", {}).get(tag, {})
        for entry in targets:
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
            forecasts.extend(fortress.victory_stamp(receipt) + fortress.KEY_MAIL_DELAY
                             for receipt, target in identified.items() if target == name
                             and claimed.get(receipt) == "claimed")
            ranked = [cutoff for due, cutoff in eligible.items() if any(
                abs(due - forecast) <= 2 * fortress.MARCH_TIME_TOLERANCE for forecast in forecasts)]
            if tag == current and index >= run["index"] and reward_count + len(missed) < len(targets) and not ranked:
                continue
            visits.append((min(ranked or eligible.values()), not bool(ranked), tag, name))
    return [(tag, name) for _, _, tag, name in
            sorted(visits, key=lambda visit: (visit[0], visit[1], visit[2] != current, visit[2], visit[3]))]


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
        prior = fortress.garrison_key_time(run, tag, mapped, target=name)
        if expires == prior or (expires > now and abs(expires - prior) <= tolerance):
            return False
        settle = mapped
    else:
        paired = {}
        for stamp in existing:
            due = fortress.victory_stamp(stamp)
            paired[due] = paired.get(due, 0) + 1
        counts = fortress._key_settlement_counts(run, tag)
        unpaired = [due for due in pending if paired.get(due, 0) < counts.get(due, 1)]
        tagged_receipts = run.get("victory_targets", {}).get(tag, {})
        claimed = run.get("mail", {}).get(tag, {})
        confirmed = {fortress.victory_stamp(receipt) + fortress.KEY_MAIL_DELAY
                     for receipt, target in tagged_receipts.items()
                     if target == name and claimed.get(receipt) == "claimed"}
        forecasts = [fortress.parse_stamp(row["arrival"]) + fortress.KEY_MAIL_DELAY
                     for row in run.get("march_timing_history", {}).get(tag, []) if row["target"] == name]
        supported = [due for due in unpaired if due in confirmed] if confirmed else [
            due for due in unpaired if any(abs(due - estimate) <= 2 * tolerance for estimate in forecasts)]
        if len(supported) == 1:
            settle = supported[0]
        elif confirmed:
            return None
        else:
            ordered = sorted((due for due in unpaired if abs(expires - due) <= fortress.KEY_MARCH_GAP),
                             key=lambda due: abs(expires - due))
            if not ordered or (len(ordered) > 1
                               and abs(expires - ordered[1]) - abs(expires - ordered[0]) <= 2 * tolerance):
                return None
            settle = ordered[0]
    slot = next((stamp for stamp, info in existing.items() if info["target"] == name), None)
    if slot is None:
        slot = fortress.format_stamp(settle)
        if slot in existing:
            slot += f"#{name}"
    run.setdefault("garrison_keys", {}).setdefault(tag, {})[slot] = {
        "target": name, "due": fortress.format_stamp(expires),
    }
    return True


def install_verified_schedule(run, tag, observations, now) -> bool:
    """Use a full set of world readings as the reward schedule for this alliance."""
    if not run.get("check_garrison") or not run.get("take_keys", True):
        return False
    station = next((row for row in run["route"] if row["alliance"] == tag), None)
    if station is None or not fortress.key_settlements(run, tag):
        return False
    resolved = fortress.resolved_station(run, station)
    wanted = {f"{target['kind']}{target['number']}" for target in resolved["targets"]}
    if not wanted <= MAP_POINTS.keys():
        return False
    claimed = {name: fortress.parse_stamp(mail["stamp"])
               for name, mail in run.get("key_mail", {}).get(tag, {}).items()
               if name in wanted and mail["state"] == "claimed"}
    if set(observations) | claimed.keys() != wanted or set(observations) & claimed.keys():
        return False
    tolerance = fortress.MARCH_TIME_TOLERANCE
    if any(not now - tolerance <= due <= now + fortress.KEY_MAIL_DELAY + tolerance
           for due in observations.values()):
        return False

    old = run.get("garrison_keys", {}).get(tag, {})
    by_target = {entry["target"]: key for key, entry in old.items()}
    records = {}
    for name, due in sorted((observations | claimed).items()):
        slot = by_target.get(name) or f"{fortress.format_stamp(due)}#{name}"
        records[slot] = {"target": name, "due": fortress.format_stamp(due)}
    if old == records and fortress.has_garrison_schedule(run, tag):
        return False
    run.setdefault("garrison_keys", {})[tag] = records
    run.setdefault("garrison_schedule", {})[tag] = True
    waiting = run.get("key_waiting")
    if waiting and waiting[1] == tag:
        pending = fortress.pending_key_settlements(run, tag)
        if pending:
            first = min(pending, key=lambda due: fortress.key_return_by(run, tag, due))
            run["key_waiting"] = [fortress.format_stamp(first), tag]
        else:
            run.pop("key_waiting", None)
            run.pop("key_march_at", None)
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

    def _read(self, regions):
        frame = self.target.screenshot(timeout=min(fortress.RECOVERY_SECONDS, self._remaining()))
        observed = datetime.now(fortress.SHANGHAI).replace(microsecond=0)
        image = fortress.normalize_frame(frame)
        lines = []
        for box in regions:
            left, top = box[:2]
            for row in self.ocr(image.crop(box)):
                words = [{**word, "x": word["x"] + left, "y": word["y"] + top}
                         for word in row["words"]]
                lines.append({**row, "words": words})
        return frame, image, lines, observed

    def _wait(self, identify, error, regions, *, tolerance=None):
        previous = None
        until = min(self.deadline, monotonic() + fortress.RECOVERY_SECONDS)
        while monotonic() < until:
            frame, image, lines, clock = self._read(regions)
            result = identify(image, lines, clock)
            if result is not None and previous is not None:
                self._remaining()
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
        return coordinate_in_frame(image, lines, self.ocr)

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
        search = None
        map_regions = (MAP_BAR, WORLD_NAV)
        dialog_regions = (COORDINATE_DIALOG, EDITOR_FOOTER)

        def source(image, lines, clock):
            nonlocal search
            coordinate = self._world(image, lines, clock)
            if coordinate:
                search = _coordinate_search_button(image) if coordinate[1:] != xy else None
                return coordinate if search or coordinate[1:] == xy or coordinate[0] != KINGDOM else None
            if (match_daily_city_wilderness_entry(image, .95)[0]
                    or (fortress.game_root_picture(image)
                        and "野外" in fortress._text_in(lines, (557, 1148, 668, 1192)))):
                return "town"
            return None

        frame, coordinate = self._wait(source, "未确认王国地图坐标栏", map_regions)
        if coordinate == "town":
            self._tap(frame, (611, 1141))
            frame, coordinate = self._wait(
                lambda image, lines, clock: result if (result := source(image, lines, clock)) != "town" else None,
                "出城后未确认野外坐标", map_regions)
        if coordinate[0] != KINGDOM:
            raise fortress.PageNotVerified(f"王国 {coordinate[0]} 没有已核对的据点坐标")
        if coordinate[1:] != xy:
            self._tap(frame, search)
            frame, _ = self._wait(self._form, "坐标输入框未确认", dialog_regions)
            for x, value in zip((229, 479), xy):
                self._tap(frame, (x, 582))
                self._wait(self._editor, "坐标数字编辑框未确认", dialog_regions)
                self._input(["input", "keyevent", "123", "67", "67", "67", "67"])
                self._input(["input", "text", str(value)])
                button = None

                def confirm_editor(_image, lines, _clock):
                    nonlocal button
                    button = _editor_confirm_point(lines)
                    return True if button else None

                frame, _ = self._wait(confirm_editor, "坐标输入回执未确认", dialog_regions)
                self._tap(frame, button)
                frame, _ = self._wait(self._form, "坐标输入未返回表单", dialog_regions)
            frame, _ = self._wait(
                lambda image, lines, _clock: xy if self._fields(image, lines) == xy else None,
                "坐标表单与目标不符", dialog_regions)
            self._tap(frame, (333, 702))

        def expires(image, lines, clock):
            seconds = control_seconds(image, lines, self.ocr, name, tag)
            return clock + timedelta(seconds=seconds) if seconds is not None else None

        _, due = self._wait(expires, "驻防计时、据点编号或占领联盟未确认", (MAP_BAR, GARRISON_PANEL),
                            tolerance=fortress.MARCH_TIME_TOLERANCE)
        return due

    def restore_world(self):
        def root(image, lines, _clock):
            return True if self._world(image, lines, _clock) or fortress.game_root_picture(image) else None

        def page(image, lines, clock):
            if self._editor(image, lines, clock):
                return "editor"
            if self._form(image, lines, clock):
                return "form"
            if root(image, lines, clock):
                return "world"
            return None

        dialog_regions = (COORDINATE_DIALOG, EDITOR_FOOTER)
        _, state = self._wait(page, "核对驻防后未能确认野外或坐标表单", (*dialog_regions, MAP_BAR))
        if state == "editor":
            self._input(["input", "keyevent", "4"])
            self._wait(self._form, "关闭坐标输入后未确认表单", dialog_regions)
            state = "form"
        if state == "form":
            self._input(["input", "keyevent", "4"])
            self._wait(root, "关闭坐标表单后未确认野外", (MAP_BAR,))
