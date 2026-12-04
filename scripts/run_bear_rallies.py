"""Join Mutated Bear rallies from the Alliance War list with 1:1:98 troops."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import random
import re
import signal
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wjdr_backend import (
    DeviceLease, MuMuADB, match_beast_rally_progress_sidebar_expanded, match_beast_rally_world_search,
    _atomic_json_write,
)
from wjdr_bear_combined import CombinedBearSettings, OwnBearRally, named_formations, trap_card, trap_territory_entry
from wjdr_bear import (
    POLL_SECONDS, TRAP_END, ZONE, PageTimeout, _color, _in, _read_ledger,
    account_file, compact, ledger, nickname, normalized, record_dispatch, selected_soldiers,
    troop_limit_dialog, wave_at,
)
from wjdr_bear_war import WarBearFlow, list_position, war_page, war_rallies
from wjdr_beast_hunt import read_compact_capacity, read_compact_queue_icons
from wjdr_beast_supervision import verify_bound_identity
from wjdr_fortress_ocr import FortressOcr, embedded_text


RATIO = ("1", "1", "98")
RATIO_LABELS = tuple(f"{value}%" for value in RATIO)
RATIO_INPUT_ROWS = (578, 738, 898)
CLOCK = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})")
QUEUE_RECHECK_GAP = 45


def clock_seconds(text):
    match = CLOCK.search(text)
    if match:
        hours, minutes, secs = map(int, match.groups())
        if minutes < 60 and secs < 60:
            return 3600 * hours + 60 * minutes + secs
    return None


def readable_rally_rows(items):
    times = [(row, compact(row.text).strip("()。·-")) for row in items if 600 <= row.x <= 738]
    for row in items:
        if not row.text.startswith("集结中:") or clock_seconds(row.text) is not None:
            yield row
        elif 480 <= row.x <= 580:
            clocks = [(other, text) for other, text in times
                      if abs(other.y - row.y) <= 10 and CLOCK.fullmatch(text)]
            if len(clocks) == 1:
                other, text = clocks[0]
                yield replace(row, text=f"集结中:{text}", right=other.right)


def late_warning(image, items):
    if (_in(items, "确认", 335, 442, 440, 545)
            and any("必须加速" in row.text and 587 < row.y < 654 for row in items)
            and any("仍要派兵" in row.text and 635 < row.y < 697 for row in items)):
        return _in(items, "取消", 155, 270, 818, 905)
    return None


def departure_page(image, items):
    return _in(items, "出征", 65, 250, 8, 78) and _in(items, "出征", 510, 750, 1250, 1390)


def event_window(now, event_end):
    if now.tzinfo is None:
        raise ValueError("请使用带时区的活动时间")
    now = now.astimezone(ZONE)
    end = datetime.combine(now.date(), event_end, ZONE)
    next_end = end + timedelta(days=1)
    if now >= next_end - timedelta(minutes=30):
        end = next_end
    return end - timedelta(minutes=30), end - timedelta(minutes=5)


def list_bottom_edge(image):
    card = np.asarray(image.crop((35, 1191, 725, 1204)))
    gap = np.asarray(image.crop((35, 1209, 725, 1221)), dtype=np.int16)
    red, green, blue = gap.transpose((2, 0, 1))
    light_card = (card[:, :, 0] > 150) & (card[:, :, 1] > 100) & (card[:, :, 2] > 85)
    blue_gap = (red < 68) & (green > red + 20) & (blue > green + 24) & (blue > 83)
    return light_card.mean() > .90 and blue_gap.mean() > .95


class RatioBearFlow(WarBearFlow):
    own = None
    join_formation = None
    next_join_check = 0.0

    def require_active(self):
        if self.input_stopped():
            raise InterruptedError()

    def form(self, raw, image):
        def check(current, items):
            dispatch = departure_page(current, items)
            ratio = _in(items, "比例分配", 250, 420, 1270, 1390)
            if dispatch and ratio:
                red, green, blue = _color(current, (dispatch.x - 15, dispatch.y))
                if 25 < red < 145 and green > red + 36 and blue > green + 31:
                    return dispatch, ratio
            return None

        return self.read(image, check)

    def footer(self, image):
        return tuple(
            compact(embedded_text(self.ocr, image.crop((left, 1170, right, 1210)).resize((238, 126))) or "")
            for left, right in ((288, 373), (454, 537), (625, 727))
        )

    def ratio_dialog(self, image):
        def check(current, items):
            if not _in(items, "比例分配", 270, 475, 300, 394):
                return None
            other_controls = (_in(items, "盾兵", 145, 270, 480, 560)
                              and _in(items, "矛兵", 145, 270, 640, 724)
                              and any("默认使用当前比例分配" in row.text
                                      and 110 <= row.x <= 282 and 938 <= row.y <= 1022 for row in items))
            if not (_in(items, "射手", 145, 270, 780, 881) or other_controls):
                return None
            return _in(items, "确定", 315, 470, 1020, 1110)

        return self.read(image, check)

    def ratio_without_keyboard(self, raw, image):
        dialog = self.ratio_dialog(image)
        return dialog if dialog and not _in(self.ocr_lines, "OK", 690, 770, 1320, 1388) else None

    def keyboard(self, raw, image):
        if self.ratio_dialog(image):
            return _in(self.ocr_lines, "OK", 690, 770, 1320, 1388)
        return None

    def modal_value(self, image, y):
        crop = image.crop((618, y - 21, 682, y + 21)).resize((256, 168))
        return compact(embedded_text(self.ocr, crop) or "")

    def apply_ratio(self, ratio_button, view):
        self.tap(ratio_button.point, view)
        self.await_page(self.ratio_without_keyboard, "比例分配弹窗", seconds=3)
        for y, wanted in zip(RATIO_INPUT_ROWS, RATIO):
            def current_value(raw, image):
                if self.ratio_without_keyboard(raw, image):
                    value = self.modal_value(image, y)
                    return value if value.isdecimal() else None
                return None

            current, view = self.await_page(current_value, "比例数字", seconds=3)
            if current == wanted:
                continue
            self.tap((649, y), view)
            self.await_page(self.keyboard, "比例数字输入框", seconds=2)
            self.require_active()
            self.target.shell(["input", "keyevent", "123", "67", "67", "67"], timeout=3)
            self.require_active()
            self.target.shell(["input", "text", wanted], timeout=3)
            ok, view = self.await_page(self.keyboard, "比例数字输入完成", seconds=2)
            self.tap(ok.point, view)
            self.await_page(lambda raw, image: current_value(raw, image) == wanted,
                            "已填写的比例数字", seconds=3)

        def confirm(raw, image):
            confirm_button = self.ratio_without_keyboard(raw, image)
            if confirm_button and tuple(self.modal_value(image, y) for y in RATIO_INPUT_ROWS) == RATIO:
                return confirm_button
            return None

        ok, view = self.await_page(confirm, "比例 1:1:98", seconds=3)
        self.tap(ok.point, view)

    def eligible(self, image):
        if not self.read(image, war_page):
            return None
        # This mode requires a readable timer. The existing named mode can
        # fall back to five minutes when OCR only identifies the timer label.
        items = list(readable_rally_rows(self.ocr_lines))
        visible_names = {nickname(row.text.lstrip(".,·、~`'@")) for row in items
                         if 264 <= row.x <= 382 and 200 <= row.y <= 1070}
        if self.own is not None and self.own.settings.captains is not None:
            visible_names.intersection_update(self.own.settings.captains)
        now = time.time()
        return [rally for rally in war_rallies(image, items, visible_names)
                if rally.seconds > 12 and self.ignored.get(rally.card.key, 0) <= now]

    def back_from_form(self):
        self.await_page(lambda raw, image: self.read(image, departure_page), "返回集结列表前核对出征页", seconds=3)
        self.require_active()
        self.target.back()
        self.open_war()

    def checked_formation(self, raw, image):
        controls = self.form(raw, image)
        if not controls:
            return None
        if self.join_formation:
            if not any(preset.selected for preset in self.join_presets(raw, image)):
                return None
        elif self.footer(image) != RATIO_LABELS:
            return None
        dispatch, _ = controls
        travel = next((value for row in self.ocr_lines
                       if 490 <= row.x <= 665 and 1230 <= row.y <= 1285
                       and (value := clock_seconds(row.text)) is not None), None)
        if travel is None:
            crop = image.crop((490, 1233, 683, 1282)).resize((579, 147))
            travel = clock_seconds(embedded_text(self.ocr, crop) or "")
        troops = selected_soldiers(raw, self.ocr_lines)
        if troops:
            return dispatch, troops, travel
        return None

    def join_presets(self, raw, image):
        if self.form(raw, image):
            return named_formations(image, lambda crop: embedded_text(self.ocr, crop), self.join_formation)
        return ()

    def read_join_preset(self, raw, image):
        return min(self.join_presets(raw, image),
                   key=lambda preset: (preset.warned, not preset.selected, preset.point), default=None)

    def select_join_preset(self):
        label = f"已保存的「{self.join_formation}」上车编组"
        first, _ = self.await_page(self.read_join_preset, label, seconds=4)
        preset, view = self.await_page(self.read_join_preset, label, seconds=3)
        if first.point != preset.point:
            raise PageTimeout("上车编组位置仍在变化")
        if not preset.selected:
            self.tap(preset.point, view)

    def receipt(self, raw, image):
        if cancel := self.read(image, late_warning):
            return "rejected", cancel.point
        if point := self.read(image, troop_limit_dialog):
            return "rejected", point
        if self.read(image, war_page):
            return "submitted", None
        return None

    def board_one(self, rally, view, seen_at):
        expiry = seen_at + rally.seconds
        key = rally.card.key
        self.tap(rally.card.point, view)
        try:
            self.await_page(self.form, "绿色加号的出征页", seconds=4)
        except PageTimeout:
            for _ in range(2):
                image, _ = normalized(self.target.screenshot(timeout=3))
                if not self.read(image, war_page):
                    raise
            self.ignored[key] = expiry
            self.report("集结位已变化，继续找下一条")
            return False

        raw = self.target.screenshot(timeout=3)
        image, view = normalized(raw)
        controls = self.form(raw, image)
        if not controls:
            raise PageTimeout("出征页不再可确认")
        if self.join_formation:
            try:
                self.select_join_preset()
            except PageTimeout:
                self.back_from_form()
                self.next_join_check = time.time() + 15
                self.report(f"这次未核对到可用的「{self.join_formation}」，留在集结列表等编组")
                return False
        elif self.footer(image) != RATIO_LABELS:
            self.apply_ratio(controls[1], view)
        verification = f"核对「{self.join_formation}」已选和兵力" if self.join_formation else "核对比例 1:1:98 和兵力"
        try:
            first, _ = self.await_page(self.checked_formation, verification, seconds=4)
            (dispatch, troops, travel), view = self.await_page(self.checked_formation, "复核出征配置", seconds=3)
        except PageTimeout:
            if not self.join_formation:
                raise
            self.back_from_form()
            self.next_join_check = time.time() + 15
            self.report(f"「{self.join_formation}」还未通过选中和兵力复核，继续在列表等")
            return False
        if troops != first[1]:
            raise PageTimeout("出征兵力仍在变化")
        if (rally.room is not None and troops > rally.room) or travel is None or expiry <= time.time() + travel + 5:
            self.ignored[key] = expiry
            self.report("集结剩余兵力或到达时间未满足要求，继续找下一条")
            self.back_from_form()
            return False
        if self.own is not None and time.time() >= self.own.next_check:
            self.back_from_form()
            return False

        self.require_active()
        record_dispatch(self.day, key, expires=expiry + 5, path=self.path, limit_per_wave=False)
        try:
            self.tap(dispatch.point, view)
        except InterruptedError:
            record_dispatch(self.day, key, expires=expiry + 5, rejected=True, path=self.path)
            raise
        (outcome, point), view = self.await_page(self.receipt, "巨熊出征回执", seconds=10)
        self.ignored[key] = expiry + 5
        if outcome == "submitted":
            record_dispatch(self.day, key, expires=expiry + 5, submitted=True, path=self.path)
            return True
        # The recognized negative receipt settles the attempt even if the
        # deadline arrives before the dialog can be dismissed.
        record_dispatch(self.day, key, expires=expiry + 5, rejected=True, path=self.path)
        if self.input_stopped():
            return False
        self.tap(point, view)

        def resolved(raw, image):
            if self.read(image, war_page):
                return "list"
            if self.read(image, departure_page):
                return "form"
            return None

        page, _ = self.await_page(resolved, "关闭派兵提示后的回执", seconds=4)
        self.report("已关闭派兵提示，继续查找")
        if page == "form":
            self.back_from_form()
        return False

    def queue(self):
        def read(raw, image):
            if (not match_beast_rally_world_search(raw, .90)[0]
                    or match_beast_rally_progress_sidebar_expanded(raw, .90)[0]):
                return None
            capacity = read_compact_capacity(raw, world_proven=True)
            if capacity and capacity.total and len(read_compact_queue_icons(raw, capacity)) == capacity.used:
                return capacity.used, capacity.total
            if self.own is not None and (split := self.own.split_queue(image)):
                if not capacity or not capacity.total or split == (capacity.used, capacity.total):
                    return split
            if capacity and capacity.evidence == "hidden_idle":
                return 0, 0
        first, _ = self.await_page(read, "野外行军计数", seconds=5)
        for _ in range(3):
            second, _ = self.await_page(read, "复核野外行军计数", seconds=4)
            if first == second:
                return second
            first = second
        raise PageTimeout("行军队列正在变化")

    def enter_world(self):
        def page(raw, image):
            if self.own is not None and self.read(image, trap_card):
                return "trap", None
            if self.own is not None and self.read(image, war_page):
                return "war", None
            if match_beast_rally_world_search(raw, .90)[0]:
                return "world", None
            if self.own is not None and self.read(image, lambda frame, items: (
                    _in(items, "聊天", 65, 210, 15, 78)
                    and _in(items, "世界", 88, 235, 94, 158)
                    and _in(items, "联盟公告", 440, 650, 193, 260))):
                return "chat", None

            def city(current, items):
                if (_in(items, "背包", 250, 385, 1330, 1393)
                        and _in(items, "联盟", 510, 635, 1330, 1393)):
                    return _in(items, "野外", 610, 755, 1320, 1393)
                return None

            if button := self.read(image, city):
                return "city", button.point
            return None

        (state, point), view = self.await_page(page, "已登录的城镇或野外", seconds=6)
        if state in {"chat", "war"}:
            starting_page = state
            (state, point), view = self.await_page(page, "复核已打开的面板", seconds=4)
            if state == starting_page:
                self.require_active()
                self.target.back()
                (state, point), view = self.await_page(
                    lambda raw, image: match if (match := page(raw, image)) and match[0] != starting_page else None,
                    "返回城镇或野外", seconds=5)
        if state == "city":
            self.tap(point, view)
            self.await_page(lambda raw, image: match_beast_rally_world_search(raw, .90)[0],
                            "进入野外", seconds=6)
        elif state == "trap":
            self.await_page(lambda raw, image: self.read(image, trap_card), "复核已打开的熊坑菜单", seconds=3)
            self.require_active()
            self.target.back()
            self.await_page(lambda raw, image: match_beast_rally_world_search(raw, .90)[0]
                            and self.read(image, trap_card) is None, "关闭熊坑菜单后的野外", seconds=4)

    def run_event(self):
        prior = ledger(self.path, self.day, all_waves=True)
        self.ignored.update((row["key"], row["expires"]) for row in prior)
        current_wave = wave_at()
        self.enter_world()
        used, total = self.queue()

        def capacity_text():
            return f"{used}/{total}" if total else "0（行军列表收起，上限待读取）"

        self.report(f"野外行军 {capacity_text()} · 本轮已出征 {len(ledger(self.path, self.day))} 次")
        at_war = False
        last_position = None
        last_motion = time.monotonic()
        next_scroll = 0.0
        toward_bottom = True
        scan_descent = self.own is not None and self.own.settings.captains is None
        bottom_held = False
        edge_seen_at = None
        return_watch_until = 0.0
        retry_full_check_at = 0.0

        def check_world():
            nonlocal return_watch_until
            amount, limit = self.queue()
            if self.own is not None and (not limit or amount < limit):
                self.own.clear_arrival()
                return_watch_until = 0.0
            return amount, limit

        while not self.input_stopped():
            wave = wave_at()
            if wave != current_wave:
                current_wave = wave
                count = len(ledger(self.path, self.day))
                self.report(f"进入新一轮 · 本轮已出征 {count} 次")
            if self.own is not None and time.time() >= self.own.next_check:
                if at_war:
                    self.return_to_world()
                    at_war = False
                self.own.open_if_due()
                if not self.own.priority_wait:
                    used, total = check_world()
            if self.own is not None and self.own.priority_wait:
                self.stop.wait(POLL_SECONDS)
                continue
            if total and used >= total:
                if at_war:
                    if time.time() < retry_full_check_at:
                        self.stop.wait(POLL_SECONDS)
                        continue
                    self.return_to_world()
                    at_war = False
                    if self.own is not None:
                        self.own.clear_arrival()
                    used, total = check_world()
                    self.report(f"野外行军 {capacity_text()}")
                    if total and used >= total:
                        retry_full_check_at = 0.0
                        self.report("队列已满，在野外等待回兵")
                    else:
                        retry_full_check_at = time.time() + QUEUE_RECHECK_GAP
                        self.report("已校准这批队列，留在集结列表补位")
                if not total or used < total:
                    continue
                if self.own is not None and (due := self.own.expired_arrival()) is not None:
                    return_watch_until = max(return_watch_until, due + 20)
                    self.report("最早倒计时已归零，正在核对实际回兵")
                used, total = check_world()
                if total and used >= total:
                    if self.own is not None and time.time() >= return_watch_until:
                        self.own.wait_for_arrival()
                    else:
                        self.stop.wait(POLL_SECONDS)
                    continue
            if not at_war:
                self.open_war()
                at_war = True
                if self.own is not None and not scan_descent:
                    self.reach_bottom()
                last_position = None
                toward_bottom = True
                bottom_held = False
                edge_seen_at = None
            image, view = normalized(self.target.screenshot(timeout=3))
            eligible = self.eligible(image)
            if eligible is None:
                self.await_page(lambda raw, image: self.read(image, war_page), "联盟战争列表", seconds=4)
                continue
            if eligible:
                if time.time() < self.next_join_check:
                    self.stop.wait(POLL_SECONDS)
                    continue
                pick = random.choice(eligible)
                seen_at = time.time()
                image, view = normalized(self.target.screenshot(timeout=3))
                match = next((row for row in self.eligible(image) or ()
                              if row.card.key == pick.card.key
                              and abs(row.card.point[1] - pick.card.point[1]) <= 5), None)
                if match is not None:
                    if self.board_one(match, view, seen_at):
                        count = len(ledger(self.path, self.day))
                        label = f"用「{self.join_formation}」出征" if self.join_formation else "按 1:1:98 出征"
                        self.report(f"{label} · 本轮已出征 {count} 次")
                        used += 1
                        if self.own is None or not total:
                            self.return_to_world()
                            at_war = False
                            if self.own is not None:
                                self.own.clear_arrival()
                            used, total = check_world()
                            self.report(f"野外行军 {capacity_text()}")
                            if total and used >= total:
                                self.report("队列已满，在野外等待回兵")
                        elif used < total:
                            self.report(f"本次连续补位已计 {used}/{total}，继续看集结列表")
                        elif time.time() < retry_full_check_at:
                            self.report(f"本次连续补位已计 {used}/{total}，留在列表等占用更新")
                    last_position = None
                    toward_bottom = True
                continue
            if self.own is not None and (not scan_descent or bottom_held):
                self.stop.wait(POLL_SECONDS)
                continue
            position = list_position(image)
            now = time.monotonic()
            if scan_descent and list_bottom_edge(image):
                if edge_seen_at is None:
                    edge_seen_at = now
                elif now - edge_seen_at >= 0.3:
                    bottom_held = True
                    self.report("已到列表底部，停住等最下面的集结")
                self.stop.wait(POLL_SECONDS)
                continue
            edge_seen_at = None
            changed = last_position is None or np.abs(last_position - position).mean() > 5
            if changed:
                last_motion = now
            at_end = not changed and now - last_motion >= 0.8
            if now >= next_scroll and (changed or at_end):
                if at_end:
                    if scan_descent:
                        bottom_held = True
                        self.report("已到列表底部，停住等最下面的集结")
                        continue
                    toward_bottom = not toward_bottom
                self.scroll(view, toward_bottom=toward_bottom)
                last_position = position
                last_motion = time.monotonic()
                next_scroll = last_motion + 0.15
            self.stop.wait(POLL_SECONDS)

    def reach_bottom(self):
        deadline = time.monotonic() + 16
        before_scroll = None
        scrolled_at = 0.0
        edge_seen_at = None
        while time.monotonic() < deadline:
            self.require_active()
            image, view = normalized(self.target.screenshot(timeout=3))
            if self.read(image, war_page):
                position = list_position(image)
                now = time.monotonic()
                if list_bottom_edge(image):
                    if edge_seen_at is None:
                        edge_seen_at = now
                    elif now - edge_seen_at >= 0.3:
                        self.report("已到列表底部，停住等最下面的集结")
                        return
                    self.stop.wait(POLL_SECONDS)
                    continue
                edge_seen_at = None
                if before_scroll is None or np.abs(before_scroll - position).mean() > 5:
                    self.scroll(view, toward_bottom=True)
                    before_scroll = position
                    scrolled_at = time.monotonic()
                elif now - scrolled_at >= 0.7:
                    self.report("已到列表底部，停住等最下面的集结")
                    return
            self.stop.wait(POLL_SECONDS)
        self.report("这一轮向下滚动已停止，留在当前最后一屏")

    def return_to_world(self):
        def page(raw, image):
            if match_beast_rally_world_search(raw, .90)[0]:
                return "world"
            if self.read(image, war_page):
                return "war"
            return None

        self.await_page(page, "核对联盟战争或野外", seconds=3)
        state, _ = self.await_page(page, "退出前复核", seconds=3)
        if state == "war":
            self.require_active()
            self.target.back()
            self.await_page(lambda raw, image: page(raw, image) == "world", "退出集结后的野外", seconds=4)


def report_status(flow):
    records = _read_ledger(flow.path, flow.day)
    pending = any(row["state"] == "sent" for row in records)
    raw = flow.target.screenshot(timeout=3)
    image, _ = normalized(raw)
    if trap := flow.read(image, trap_card):
        status = "熊坑菜单，已出现集结" if trap[0] == "active" else "熊坑未开放集结"
    elif flow.read(image, trap_territory_entry):
        status = "联盟领地的狩猎陷阱已定位"
    elif match_beast_rally_world_search(raw, .90)[0]:
        used, total = flow.queue()
        status = f"野外行军 {used}/{total}" if total else "野外无行军队伍"
    elif flow.read(image, war_page):
        status = "联盟战争集结列表"
    elif flow.read(image, late_warning) or flow.read(image, troop_limit_dialog):
        status = "游戏拒绝派兵提示"
    elif flow.read(image, departure_page):
        status = "出征编队页"
    else:
        status = "未识别到野外、集结列表或编队页"
    detail = "有待核实的出征" if pending else f"本轮已出征 {len(ledger(flow.path, flow.day))} 次"
    flow.report(f"{status} · {detail}")
    if flow.own is not None:
        own_pending = any(row["state"] == "sent" for row in _read_ledger(flow.own.path, flow.day))
        if own_pending:
            flow.report("自开集结有一笔回执待核实")


def run_account(account, stop, *, status, event_end, use_combined=False, settings=None, save_config=False,
                join_formation=None):
    def report(message):
        print(f"{datetime.now(ZONE):%H:%M:%S} [{account}] {message}", flush=True)

    target = MuMuADB()
    lease = None
    cutoff = None
    try:
        target.players = target._manager_players()
        matches = [player for player in target.players
                   if (player.get("name") == account if isinstance(account, str)
                       else str(player.get("index")) == str(account))
                   and (player.get("is_process_started") or player.get("is_android_started"))]
        if len(matches) != 1:
            raise ValueError("请使用唯一的、运行中的 MuMu 实例名称")
        player = matches[0]
        device = f"{player.get('adb_host_ip') or '127.0.0.1'}:{player['adb_port']}"
        target._run(["connect", device], timeout=4)
        target.set_device(device)
        identity = target.device_identity()
        if not identity.startswith(f"mumu:{player['index']}:android:"):
            raise ValueError("无法匹配当前 MuMu 实例和 Android 身份")
        path = account_file(identity, "ledger")
        lease = DeviceLease(identity)
        if not lease.acquire():
            raise ValueError("该账号已有任务运行")
        if use_combined:
            config_path = account_file(identity, "combined")
            if settings is None:
                if not config_path.is_file():
                    raise ValueError("尚未保存自开集结的编组名和车头名单")
                saved = json.loads(config_path.read_text(encoding="utf-8"))
                settings = CombinedBearSettings.make(saved["formation"], saved["captains"], saved.get("join_formation"))
            if save_config:
                _atomic_json_write(config_path, asdict(settings))
                captains = "随机上车" if settings.captains is None else f"{len(settings.captains)} 个车头"
                report(f"已保存编组「{settings.formation}」及{captains}设置")
                return True
        if not target.foreground_is_game():
            raise ValueError("请先在这个实例中打开并登录无尽冬日")
        with TemporaryDirectory(prefix="wjdr-bear-ocr-") as scratch, FortressOcr(Path(scratch), stop) as ocr:
            flow = RatioBearFlow(target, stop, ocr, {}, path, report)
            flow.join_formation = join_formation or (settings.join_formation if settings else None)
            if settings is not None:
                flow.own = OwnBearRally(flow, settings, account_file(identity, "own_rally"))
            if status:
                report_status(flow)
            else:
                now = datetime.now(ZONE)
                start, cutoff = event_window(now, event_end)
                if not start <= now < cutoff:
                    raise ValueError(f"本场可加入集结的时间是 {start:%H:%M} 至 {cutoff:%H:%M}（北京时间）")
                if verify_bound_identity(target, device, identity) is not True:
                    raise ValueError("运行前无法重新确认实例身份")
                flow.day = start.date().isoformat()
                flow.stop_at = cutoff.timestamp()
                report(f"每 5 分钟重新计数，{cutoff:%H:%M} 停止派兵")
                flow.run_event()
                report("已到截止时间，停止派兵" if not stop.is_set() else "已停止")
    except InterruptedError:
        message = "已到截止时间，停止派兵" if cutoff and datetime.now(ZONE) >= cutoff else "已停止"
        report(message)
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        report(f"已暂停 · {exc}")
        return False
    finally:
        try:
            target._ipc_screenshots.close()
        finally:
            if lease is not None:
                lease.release()
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    targets = parser.add_mutually_exclusive_group(required=True)
    targets.add_argument("--account", action="append", help="MuMu 的实例名称，可重复传入")
    targets.add_argument("--mumu-index", action="append", type=int, help="MuMu 的实例编号，可重复传入")
    parser.add_argument("--event-end", default=TRAP_END.strftime("%H:%M"),
                        help="本场活动的北京时间结束点，默认为 21:00")
    parser.add_argument("--status", action="store_true", help="仅查看状态，不执行游戏操作")
    parser.add_argument("--combined", action="store_true", help="使用本账号已保存的编组和车头名单")
    parser.add_argument("--own-formation", help="自开集结用的已保存编组名")
    parser.add_argument("--join-formation", help="加入集结用的已保存编组名")
    captains = parser.add_mutually_exclusive_group()
    captains.add_argument("--captain", action="append", help="加入名单内的车头，可以重复传入")
    captains.add_argument("--random-captains", action="store_true", help="自开后随机加入可上车的巨熊集结")
    parser.add_argument("--save-config", action="store_true", help="只保存配置，不执行游戏操作")
    args = parser.parse_args()
    if args.join_formation is not None:
        args.join_formation = compact(args.join_formation)
        if not args.join_formation or len(args.join_formation) > 32:
            parser.error("请填写 1 到 32 个字符的上车编组名")
    try:
        event_end = datetime.strptime(args.event_end, "%H:%M").time()
    except ValueError:
        parser.error("活动结束时间须使用 HH:MM")
    settings = None
    if args.own_formation or args.captain or args.random_captains:
        if not args.own_formation or not (args.captain or args.random_captains):
            parser.error("请同时传入 --own-formation 及 --captain 或 --random-captains")
        try:
            settings = CombinedBearSettings.make(args.own_formation, args.captain, args.join_formation)
        except (TypeError, ValueError) as error:
            parser.error(str(error))
    if args.save_config and (settings is None or args.status):
        parser.error("--save-config 需要完整配置，且与 --status 分开使用")
    accounts = list(dict.fromkeys(args.account or args.mumu_index))
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    with ThreadPoolExecutor(max_workers=len(accounts)) as executor:
        tasks = [executor.submit(run_account, account, stop, status=args.status, event_end=event_end,
                                 use_combined=args.combined or settings is not None,
                                 settings=settings, save_config=args.save_config, join_formation=args.join_formation)
                 for account in accounts]
        results = [task.result() for task in tasks]
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
