"""Recognize the bear trap and prepare one separately tracked self rally."""
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
import re
import time

import cv2
import numpy as np
from PIL import Image, ImageOps

from wjdr_backend import (
    IMAGE_MATCH_THRESHOLD,
    match_beast_rally_progress_sidebar_expanded, match_beast_rally_world_search,
    resource_path,
)
from wjdr_bear import (
    BEAR_TARGET, ZONE, Preset, WIDTH, _color, _in, _detail_title_visible,
    compact, ledger, lines, nickname, normalized, record_dispatch, selected_soldiers, troop_limit_dialog,
)
from wjdr_beast_hunt import (
    CompactRallyRow, read_compact_capacity, read_compact_countdown_rows, read_compact_marching_rows,
    read_compact_queue_icons, read_compact_rally_rows,
)
from wjdr_fortress_ocr import embedded_text


@dataclass(frozen=True)
class CombinedBearSettings:
    formation: str
    captains: tuple[str, ...] | None
    join_formation: str | None = None

    @classmethod
    def make(cls, formation, captains, join_formation=None):
        name = compact(formation)
        allowed = None if captains is None else tuple(
            dict.fromkeys(nickname(captain) for captain in captains if captain.strip()))
        if not name or len(name) > 32:
            raise ValueError("请填写熊坑自开集结的准确编组名")
        if allowed is not None and (
                not 7 <= len(allowed) <= 40 or any(len(captain) > 32 for captain in allowed)):
            raise ValueError("请提供 7 到 40 个不同的车头昵称")
        boarding = compact(join_formation) if join_formation is not None else None
        if boarding is not None and (not boarding or len(boarding) > 32):
            raise ValueError("请填写加入集结的准确编组名")
        return cls(name, allowed, boarding)


CLOCK = re.compile(r"(\d{2}):(\d{2}):(\d{2})")
OWN_RALLY_SECONDS = 300


def hms(text):
    match = CLOCK.search(text)
    if match:
        hours, minutes, seconds = map(int, match.groups())
        if hours < 24 and minutes < 60 and seconds < 60:
            return hours * 3600 + minutes * 60 + seconds
    return None


def alliance_territory_title(items):
    return any(row.text.endswith("联盟领地") and 8 <= row.x <= 240 and 15 <= row.y <= 71
               for row in items)


def special_buildings_tab(image, items):
    if alliance_territory_title(items):
        return _in(items, "特殊建筑", 335, 655, 92, 167)
    return None


def trap_territory_entry(image, items):
    if not alliance_territory_title(items):
        return None
    if not any(row.text.endswith("活动建筑") and 40 <= row.x <= 160 and 183 <= row.y <= 260
               for row in items):
        return None
    title = _in(items, "狩猎陷阱", 178, 402, 260, 350)
    if title:
        return _in(items, "前往", 545, 748, title.y + 45, title.y + 126)
    return None


def trap_card(image, items):
    """Recognize the trap card independently of the map label above it."""
    title = next((row for row in items if 272 <= row.x <= 477 and 850 <= row.y <= 990
                  and (row.text == "狩猎陷阱" or BEAR_TARGET.fullmatch(row.text))), None)
    if title is None:
        return None
    durability = _in(items, "耐久度", 270, 495, title.y + 21, title.y + 89)
    rally = _in(items, "集结", 165, 620, title.y + 85, min(1240, title.y + 280))
    activate = _in(items, "开启", 180, 453, title.y + 85, min(1240, title.y + 280))
    reward = _in(items, "奖励", 395, 636, title.y + 85, min(1240, title.y + 280))
    if activate and durability and reward:
        return "inactive", None
    damage_reward = _in(items, "伤害奖励", 285, 516, title.y + 17, title.y + 85)
    if rally and damage_reward and BEAR_TARGET.fullmatch(title.text) and not activate:
        red, green, blue = _color(image, (rally.x - 14, rally.y))
        if red >= 220 and 70 <= green <= 170 and blue < 75:
            return "active", rally.point
    return None


def own_formation_button(image, items):
    if not any(_in(items, title, 65, 248, 7, 80) for title in ("出征", "集结")):
        return None
    button = next((result for label in ("出征", "集结")
                   if (result := _in(items, label, 510, 750, 1240, 1390))), None)
    if button:
        red, green, blue = _color(image, (button.x - 15, button.y))
        if 25 < red < 145 and green > red + 32 and blue > green + 24:
            return button
    return None


def duration_dialog(image, items):
    if not (_in(items, "发起集结", 278, 507, 430, 510)
            and any(row.text.startswith("请设定集结时间") and 230 <= row.x <= 410 and 545 <= row.y <= 622
                    for row in items)):
        return None
    five = _in(items, "5分钟", 160, 321, 630, 712)
    ten = _in(items, "10分钟", 432, 607, 630, 712)
    launch = _in(items, "发起集结", 275, 507, 837, 928)
    if not (five and ten and launch):
        return None
    check = five.x - 39, five.y
    x, y = check
    red, green, blue = np.asarray(image.crop((x - 17, y - 15, x + 18, y + 16)),
                                  dtype=np.int16).transpose((2, 0, 1))
    selected = ((green > 140) & (green - red > 30) & (green - blue > 45)).sum() >= 35
    return (144, 669), (393, 884), bool(selected)


@lru_cache(maxsize=1)
def _formation_flag():
    with Image.open(resource_path("assets/bear_formation_flag.png")) as image:
        return np.asarray(image.convert("L"))


def named_formations(image, ocr, wanted):
    """Read each individually visible flag tab, matching the whole OCR label."""
    left, top = 16, 78
    pixels = np.asarray(image.crop((left, top, 685, 204)))
    white = ((pixels.min(axis=2) >= 194) & (np.ptp(pixels, axis=2) < 56)).astype(np.uint8) * 255
    template = _formation_flag()
    matches = []
    for scale in (1.0, 0.95, 0.9, 1.05, 1.1):
        flag = cv2.resize(template, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
        scores = cv2.matchTemplate(white, flag, cv2.TM_CCOEFF_NORMED)
        for _ in range(8):
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < IMAGE_MATCH_THRESHOLD:
                break
            center = left + x + flag.shape[1] // 2
            matches.append((score, center, top + y, scale))
            scores[:, max(0, x - 31):x + 32] = -1
    results = []
    visited = []
    for _, x, y, scale in sorted(matches, reverse=True):
        if any(abs(x - other) < 32 for other in visited) or x - 30 < left or x + 30 > 682:
            continue
        visited.append(x)
        for offset in (21, 14):
            text_box = (x - 31, y + round(offset * scale), x + 31, y + round(58 * scale))
            text = image.crop(text_box).resize((248, round((58 - offset) * scale * 4)))
            if compact(ocr(text) or "") == wanted:
                break
            letters = ImageOps.grayscale(text).point(lambda value: 0 if value >= 207 else 255)
            if compact(ocr(letters) or "") == wanted:
                break
        else:
            continue
        edge = np.asarray(image.crop((x - 25, y - 11, x + 26, y + 7)))
        red, green, blue = edge.transpose((2, 0, 1))
        selected = ((red > 185) & (green > 145) & (blue < 140)).mean() > 0.14
        badge = np.asarray(image.crop((x + 15, y - 16, x + 47, y + 13)))
        red, green, blue = badge.transpose((2, 0, 1))
        blocked = ((red > 205) & (green < 100) & (blue < 100)).sum() > 45
        if blocked:
            continue
        warned = ((red > 215) & (green > 90) & (green < 177) & (blue < 85)).sum() > 30
        results.append(Preset((x, y + 19), bool(selected), bool(warned)))
    return tuple(sorted(results, key=lambda preset: preset.point))


def named_formation(image, ocr, wanted):
    matches = named_formations(image, ocr, wanted)
    return matches[0] if len(matches) == 1 else None


def own_detail(image, items):
    return (_detail_title_visible(image)
            and any(BEAR_TARGET.fullmatch(row.text) and 45 <= row.x <= 290 and 280 <= row.y <= 510
                    for row in items)
            and _in(items, "解散", 120, 315, 1230, 1375)
            and _in(items, "邀请盟友", 435, 685, 1230, 1375))


def same_green_rally(before, current):
    return next((row for row in current if row.owner == "own" and any(
        earlier.owner == "own" and abs(earlier.point[1] - row.point[1]) <= 10
        and (earlier.seconds is None or row.seconds is None or 0 <= earlier.seconds - row.seconds <= 3)
        for earlier in before)), None)


def earliest_due(first, second, observed_at):
    """A timer is usable only while its row and phase agree across two frames."""
    paired = [(row.phase, observed_at + row.seconds) for row in second if row.seconds is not None
              and any(earlier.phase == row.phase and earlier.owner == row.owner
                      and abs(earlier.point[1] - row.point[1]) <= 10
                      and earlier.seconds is not None and 0 <= earlier.seconds - row.seconds <= 3
                      for earlier in first)]
    arrivals = [due for phase, due in paired if phase in {"marching", "returning"}]
    if arrivals:
        return "行军到达", min(arrivals)
    if paired:
        phase, due = min(paired, key=lambda row: row[1])
        return ("集结倒计时" if phase == "rallying" else "行军栏倒计时"), due
    return None


def _split_march_header(image, items, read):
    header = next((row for row in items if 12 <= row.x <= 95 and 222 <= row.y <= 291
                   and row.text.endswith("行军")), None)
    if not header:
        return None
    crop = image.crop((207, header.y - 19, 274, header.y + 18)).resize((268, 148))
    count = re.fullmatch(r"([0-9])/([1-9])", compact(read(crop) or ""))
    if not count:
        return None
    used, total = map(int, count.groups())
    if used > total:
        return None
    special = any(row.text.endswith("特殊") and 9 <= row.x <= 97
                  and header.y + 75 < row.y < 981 for row in items)
    if not special:
        center = header.y + 119 + round(used * 122 * WIDTH / 1440)
        label = image.crop((46, center - 19, 111, center + 19)).resize((260, 152))
        special = compact(read(label) or "") == "特殊"
    return (header.y, used, total) if special else None


def split_march_count(image, items, read):
    """Read the ordinary header independently from the separate 特殊 section."""
    header = _split_march_header(image, items, read)
    return header[1:] if header else None


def special_rally_seconds(image, items, read):
    headers = [row for row in items if 9 <= row.x <= 97 and 315 <= row.y <= 981
               and row.text.endswith("特殊")]
    if len(headers) != 1:
        return None
    (header,) = headers
    if not any(row.text.strip(".,、·《》") == "集结中"
               and 42 <= row.x <= 151 and 34 <= row.y - header.y <= 66 for row in items):
        return None
    clocks = [value for row in items
              if 20 <= row.x <= 174 and 57 <= row.y - header.y <= 92
              and (value := hms(row.text)) is not None]
    if len(clocks) == 1:
        return clocks[0]
    timer = image.crop((91, header.y + 59, 194, header.y + 88)).resize((412, 116))
    return hms(compact(read(timer) or ""))


def split_march_rows(image, items, read, width_scale):
    header = _split_march_header(image, items, read)
    if not header:
        return ()
    header_y, used, _ = header
    rows = []
    for index in range(used):
        center = header_y + 73 + round(index * 122 * WIDTH / 1440)
        timer = image.crop((91, center - 13, 193, center + 14)).resize((408, 108))
        seconds = hms(compact(read(timer) or ""))
        if seconds is None:
            continue
        label = image.crop((55, center - 38, 173, center - 12)).resize((472, 104))
        text = compact(read(label) or "")
        phases = {"集结中": "rallying", "返回中": "returning", "行军中": "marching"}
        point = (round(38 * width_scale), round((center - 8) * width_scale))
        rows.append(CompactRallyRow("joined", point, seconds, phases.get(text, "countdown")))
    return tuple(rows)


class OwnBearRally:
    def __init__(self, flow, settings, path: Path):
        self.flow = flow
        self.settings = settings
        self.path = path
        self.key = "bear-trap"
        self.next_check = 0.0
        self.priority_wait = False
        self._reported_due = None
        self._next_arrival = None
        self._last_opened_due = None
        self._previous_own = ()

    def _frame(self):
        raw = self.flow.target.screenshot(timeout=3)
        image, view = normalized(raw)
        return raw, image, view

    def _paired(self, predicate, label, *, first_seconds=4):
        first, _ = self.flow.await_page(predicate, label, seconds=first_seconds)
        for _ in range(2):
            second, view = self.flow.await_page(predicate, label, seconds=3)
            if first == second:
                return second, view
            first = second
        raise ValueError(f"{label}出现变化，暂停")

    def _known_world(self, raw):
        return (match_beast_rally_world_search(raw, .90)[0]
                and not match_beast_rally_progress_sidebar_expanded(raw, .90)[0])

    def _world_queue(self, raw):
        if not self._known_world(raw):
            return None
        capacity = read_compact_capacity(raw, world_proven=True)
        if not capacity:
            return None
        if capacity.evidence == "hidden_idle":
            return capacity, ()
        icons = read_compact_queue_icons(raw, capacity)
        if capacity.total and len(icons) == capacity.used:
            return capacity, icons
        return None

    def split_queue(self, image):
        return self.flow.read(image, lambda frame, items: split_march_count(
            frame, items, lambda crop: embedded_text(self.flow.ocr, crop)))

    def _go_to_trap(self):
        flow = self.flow

        def alliance(raw, image):
            if self._known_world(raw):
                return flow.read(image, lambda frame, items: (
                    _in(items, "联盟", 512, 631, 1320, 1395)
                    if (_in(items, "背包", 248, 385, 1320, 1395)
                        and _in(items, "商店", 393, 520, 1320, 1395)) else None))
            return None

        def territory(raw, image):
            alliance_home = flow.read(image, lambda frame, items: (
                _in(items, "联盟", 75, 230, 18, 68)
                and _in(items, "联盟战争", 150, 340, 680, 780)))
            if not alliance_home:
                return None
            tile = image.crop((200, 852, 340, 900)).resize((420, 144))
            if compact(embedded_text(flow.ocr, tile) or "") == "联盟领地":
                return 270, 875
            return None

        alliance_button, view = self._paired(alliance, "野外联盟入口")
        flow.tap(alliance_button.point, view)
        point, view = self._paired(territory, "联盟领地按钮")
        flow.tap(point, view)
        special, view = self._paired(lambda raw, image: flow.read(image, special_buildings_tab), "特殊建筑标签")
        flow.tap(special.point, view)
        go, view = self._paired(lambda raw, image: flow.read(image, trap_territory_entry), "狩猎陷阱一行的前往")
        flow.tap(go.point, view)

        return self._open_centered_trap()

    def _centered_trap(self, raw, image):
        if not self._known_world(raw):
            return None
        flow = self.flow
        if state := flow.read(image, trap_card):
            return "card", state
        label = next((row for row in flow.ocr_lines if "狩猎陷阱" in row.text
                      and 354 <= row.right <= 493 and 602 <= row.y <= 654), None)
        if label:
            return "map", (WIDTH // 2, 556)
        tile = image.crop((387, 615, 466, 639))
        red, green, blue = np.asarray(tile, dtype=np.int16).transpose((2, 0, 1))
        cyan = (green - red > 65) & (blue - red > 65) & (green > 105)
        letters = Image.fromarray(np.where(cyan, 0, 255).astype(np.uint8)).resize((395, 120))
        if (compact(embedded_text(flow.ocr, letters) or "") == "狩猎陷阱"
                or any(row.text == "狩猎陷阱" for row in lines(flow.ocr(letters)))):
            return "map", (WIDTH // 2, 556)
        return None

    def _open_centered_trap(self):
        state_and_point, view = self._paired(self._centered_trap, "地图中心的狩猎陷阱")
        state, point = state_and_point
        if state == "card":
            return point, view
        self.flow.tap(point, view)
        return self._paired(lambda raw, image: self.flow.read(image, trap_card), "熊坑菜单")

    def _formation(self, raw, image):
        flow = self.flow
        button = flow.read(image, own_formation_button)
        if not button:
            return None
        preset = named_formation(image, lambda crop: embedded_text(flow.ocr, crop), self.settings.formation)
        if preset:
            return preset, button.point
        return None

    def _ready_to_send(self, raw, image):
        match = self._formation(raw, image)
        if not match:
            return None
        preset, button = match
        troops = selected_soldiers(raw, self.flow.ocr_lines)
        if preset.selected and troops:
            return preset.point, button, troops
        return None

    def _receipt(self, raw, image):
        flow = self.flow
        if flow.read(image, own_detail):
            return "detail", None
        if point := flow.read(image, troop_limit_dialog):
            return "rejected", point
        if self._known_world(raw):
            rows = read_compact_rally_rows(raw)
            confirmed = same_green_rally(self._previous_own, rows)
            self._previous_own = rows
            if confirmed and confirmed.seconds is not None and 255 <= confirmed.seconds <= 300:
                return "world", None
        return None

    def _wait_for_active_trap(self):
        flow = self.flow
        flow.report("熊坑尚未开放，等待「集结」出现")
        previous = None
        last_known = time.monotonic()
        while not flow.input_stopped():
            _, image, view = self._frame()
            state = flow.read(image, trap_card)
            if state:
                last_known = time.monotonic()
                if state[0] == "active" and state == previous:
                    return state[1], view
            elif time.monotonic() - last_known > 5:
                raise ValueError("等待巨熊活动时已无法确认熊坑菜单")
            previous = state
            flow.stop.wait(0.15)
        raise InterruptedError()

    def _open_formation(self):
        flow = self.flow

        def page(raw, image):
            if dialog := flow.read(image, duration_dialog):
                return "duration", dialog
            if flow.read(image, own_formation_button):
                return "formation", None
            return None

        (state, selection), _ = self._paired(page, "巨熊集结时长或出征页")
        if state == "duration":
            check, _, selected = selection
            if not selected:
                _, view = self._paired(lambda raw, image: flow.read(image, duration_dialog), "巨熊集结时长")
                flow.tap(check, view)

            def five_selected(raw, image):
                dialog = flow.read(image, duration_dialog)
                return dialog[1] if dialog and dialog[2] else None

            button, view = self._paired(five_selected, "已选 5 分钟的巨熊集结")
            flow.tap(button, view)
        flow.await_page(lambda raw, image: flow.read(image, own_formation_button),
                        "巨熊自开集结的出征页", seconds=5)

    def open_if_due(self):
        flow = self.flow
        now = time.time()
        if now < self.next_check:
            return
        records = ledger(self.path, flow.day, all_waves=True)
        reserved_until = max((record["expires"] for record in records if record["key"] == self.key),
                             default=0.0)
        if now < reserved_until:
            self.next_check = reserved_until
            return

        first_raw, first_image, _ = self._frame()
        second_raw, second_image, _ = self._frame()
        first = read_compact_countdown_rows(first_raw) if self._known_world(first_raw) else ()
        second = read_compact_countdown_rows(second_raw) if self._known_world(second_raw) else ()
        running = same_green_rally(
            tuple(row for row in first if row.phase == "rallying"),
            tuple(row for row in second if row.phase == "rallying"),
        )
        seconds = running.seconds if running else None
        if seconds is None and self._known_world(first_raw) and self._known_world(second_raw):
            def visible_special(image):
                return flow.read(image, lambda frame, items: special_rally_seconds(
                    frame, items, lambda crop: embedded_text(flow.ocr, crop)))

            earlier = visible_special(first_image)
            later = visible_special(second_image)
            if earlier is not None and later is not None and 0 <= earlier - later <= 3:
                seconds = later
        if seconds:
            self.priority_wait = False
            self.next_check = time.time() + seconds
            flow.report(f"特殊集结剩余 {seconds // 60:02}:{seconds % 60:02}")
            return
        self.priority_wait = True
        if self.split_queue(first_image) or self.split_queue(second_image):
            self.next_check = now + 3
            return
        first_proof = self._world_queue(first_raw)
        second_proof = self._world_queue(second_raw)
        if not first_proof or not second_proof:
            self.next_check = now + 3
            return
        if (first_proof[0].used, first_proof[0].total) != (second_proof[0].used, second_proof[0].total):
            self.next_check = now + 1
            return
        owned = [row for row in (*first, *second, *first_proof[1], *second_proof[1]) if row.owner == "own"]
        if owned:
            self.next_check = now + 3
            return

        if self._centered_trap(second_raw, second_image):
            (state, point), view = self._open_centered_trap()
        else:
            (state, point), view = self._go_to_trap()
        if state != "active":
            point, view = self._wait_for_active_trap()
        flow.tap(point, view)
        self.finish_opening()

    def finish_opening(self):
        flow = self.flow
        self._open_formation()
        (preset, _), view = self._paired(
            self._formation, f"已保存的「{self.settings.formation}」编组", first_seconds=20)
        if preset.warned:
            raise ValueError(f"「{self.settings.formation}」编组显示占用提醒")
        if not preset.selected:
            flow.tap(preset.point, view)
        (_, button, _), view = self._paired(self._ready_to_send, "已选中的自开编组及兵力")
        flow.require_active()
        expires = time.time() + OWN_RALLY_SECONDS
        ledger(self.path, flow.day, all_waves=True)
        record_dispatch(flow.day, self.key, expires=expires, path=self.path, limit_per_wave=False)
        try:
            flow.tap(button, view)
        except InterruptedError:
            record_dispatch(flow.day, self.key, expires=expires, rejected=True, path=self.path)
            raise
        self._previous_own = ()
        (receipt, point), view = flow.await_page(self._receipt, "自己的巨熊集结回执", seconds=11)
        if receipt == "rejected":
            record_dispatch(flow.day, self.key, expires=expires, rejected=True, path=self.path)
            if not flow.input_stopped():
                flow.tap(point, view)
            raise ValueError("游戏拒绝自开巨熊集结")
        record_dispatch(flow.day, self.key, expires=expires, confirm=True, path=self.path)
        self.next_check = expires
        self.priority_wait = False
        flow.report(f"已用「{self.settings.formation}」自开一队巨熊集结")
        if receipt == "detail":
            flow.await_page(lambda raw, image: flow.read(image, own_detail), "自己发起的巨熊详情", seconds=3)
            flow.require_active()
            flow.target.back()
            flow.await_page(lambda raw, image: self._known_world(raw), "返回野外", seconds=4)

    def wait_for_arrival(self):
        first, first_image, _ = self._frame()
        second, second_image, _ = self._frame()
        if not (self._known_world(first) and self._known_world(second)):
            return

        def rows(raw, image):
            if self.split_queue(image):
                return self.flow.read(image, lambda frame, items: split_march_rows(
                    frame, items, lambda crop: embedded_text(self.flow.ocr, crop), raw.width / WIDTH))
            visible = read_compact_rally_rows(raw) + read_compact_marching_rows(raw, include_joined=True)
            width_scale = raw.width / WIDTH
            ordinary = tuple(row for row in visible if row.owner == "joined")
            self.flow.read(image, lambda frame, items: True)
            returning = []
            for label in self.flow.ocr_lines:
                if label.text != "返回中" or not (44 <= label.x <= 150 and 255 <= label.y <= 742):
                    continue
                tile = image.crop((label.x - 4, label.y + 14, label.x + 151, label.y + 47))
                seconds = hms(embedded_text(self.flow.ocr, tile.resize((465, 99))) or "")
                if seconds is not None:
                    returning.append(CompactRallyRow(
                        "unknown", (0, round((label.y + 19) * width_scale)), seconds, "returning"))
            return ordinary + tuple(returning)

        now = time.time()
        arrival = earliest_due(rows(first, first_image), rows(second, second_image), now)
        if arrival:
            phase, due = arrival
            if self._last_opened_due is None or abs(self._last_opened_due - due) > 3:
                if self._next_arrival is None or due < self._next_arrival:
                    self._next_arrival = due
            # Use the short world recheck interval for an early return and
            # cap the last sleep so the red rally list can open near arrival.
            if self._reported_due is None or abs(self._reported_due - due) > 3:
                self._reported_due = due
                stamp = datetime.fromtimestamp(due, ZONE).strftime("%H:%M:%S")
                action = {"行军到达": "到达", "集结倒计时": "结束集结"}.get(phase, "倒计时结束")
                self.flow.report(f"最早一队预计 {stamp} {action}")
        else:
            due = now + 2
        until = min(due - 1, self.flow.stop_at)
        if self._next_arrival is not None:
            until = min(until, self._next_arrival - 1)
        if self.next_check > now:
            until = min(until, self.next_check)
        self.flow.stop.wait(max(0.08, min(8, until - now)))

    def expired_arrival(self):
        due = self._next_arrival
        if due is None or time.time() < due:
            return None
        self._next_arrival = None
        self._last_opened_due = due
        return due

    def clear_arrival(self):
        self._next_arrival = None
