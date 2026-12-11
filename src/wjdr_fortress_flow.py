"""Run the verified fortress checkpoints for one leased account."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic

import wjdr_fortress as fortress
import wjdr_fortress_garrison as garrison
from wjdr_fortress_boarding import FortressBoarding
from wjdr_schedule import GRACE_SECONDS


WAR_SWEEP_SECONDS = 5


class RecoveryFailed(ValueError):
    """A verified continuation was unavailable after the recovery attempt."""


class AllianceNotJoined(ValueError):
    def __init__(self, result):
        super().__init__(result.message)
        self.can_return_for_key = result.can_return_for_key


@dataclass(frozen=True)
class VictoryWatch:
    until: datetime
    arrival_windows: tuple[tuple[datetime, datetime], ...] = ()
    planned_arrivals: tuple[datetime, ...] = ()


def claim_scheduled_start(run: dict, start_at: datetime, save, *, now: datetime | None = None) -> None:
    current = now if now is not None else datetime.now(fortress.SHANGHAI)
    if current < start_at:
        raise ValueError("首站预约还未到点")
    if (current - start_at).total_seconds() > GRACE_SECONDS:
        raise ValueError("到点核验已超过首站预约时间 30 秒")
    if run["index"] != 0 or run.get("scheduled_start"):
        raise ValueError("本轮首站预约已提交，后续请按保存进度手动续跑")
    run["scheduled_start"] = fortress.format_stamp(start_at)
    save()


def _tap(target, stop_event, frame, point):
    if stop_event.is_set() or not target.foreground_is_game():
        raise InterruptedError()
    fortress.tap_game_point(target, frame, point)


def _close_known_overlay(target, ocr, stop_event):
    def picture(image):
        if _war_tab(image, []):
            return "war"
        if fortress.alliance_exit_in_frame(image):
            return "alliance"
        return fortress.game_screen_picture(image)

    def page(image, lines):
        if fortress.is_member_announcement_editor(lines):
            return "announcement-editor"
        if fortress.is_member_announcement(lines):
            return "announcement"
        if fortress.is_alliance_chat(lines):
            return "chat"
        if _war_tab(image, lines):
            return "war"
        if fortress.is_alliance_relocation_prompt(lines):
            return "relocation"
        if fortress.alliance_exit_countdown(lines) is not None:
            return "exit-confirmation"
        if fortress.is_game_root(lines):
            return "root"
        if fortress.is_regular_activity(lines):
            return "activity"
        if fortress.is_alliance_settings(lines):
            return "alliance"
        if fortress.is_mail_list(lines):
            return "mail"
        if fortress.reward_detail_titles(lines):
            return "mail-detail"
        if (fortress.is_unaffiliated_in_frame(image, lines, ocr) or fortress.read_joined_in_frame(image, lines, ocr)
                or fortress.read_alliance_application(image, lines, ocr)):
            return "alliance"
        controls = set(fortress._text_in(lines, (140, 1138, 544, 1192)))
        if "联盟" in fortress._text_in(lines, (70, 0, 170, 60)) and len(controls & {"成员", "设置", "激励"}) >= 2:
            return "alliance"
        if fortress.is_game_root(fortress.with_game_navigation(image, lines, ocr)):
            return "root"
        return None

    frame, visible = fortress._wait_alliance_page(
        target, ocr, stop_event, page, "请打开野外、联盟或本轮已核对邮件", identify_image=picture)
    if visible in {"announcement", "announcement-editor", "chat", "war"}:
        if visible == "announcement-editor":
            fortress.dismiss_member_announcement_editor(target, ocr, stop_event)
        else:
            point = (622, 285) if visible == "announcement" else (37, 36)
            _tap(target, stop_event, frame, point)
        frame, visible = fortress._wait_alliance_page(
            target, ocr, stop_event,
            lambda image, lines: state if (state := page(image, lines)) in {"root", "alliance"} else None,
            "关闭联盟页面后未确认当前位置")
    if visible == "relocation":
        _tap(target, stop_event, frame, (622, 148))
        frame, visible = fortress._wait_alliance_page(
            target, ocr, stop_event,
            lambda image, lines: state if (state := page(image, lines)) in {"root", "alliance"} else None,
            "关闭迁城提示后未确认当前位置")
    if visible == "exit-confirmation":
        fortress.tap_verified_transition(target, stop_event, frame, (200, 726))
        fortress._wait_alliance_page(
            target, ocr, stop_event, lambda image, lines: page(image, lines) == "alliance",
            "关闭联盟提示后，联盟页面未确认")
    if visible == "mail-detail":
        def after_detail(image, lines):
            result = page(image, lines)
            return result if result in {"root", "mail", "alliance"} else None

        fortress.tap_verified_transition(target, stop_event, frame, (636, 36))
        try:
            frame, visible = fortress._wait_alliance_page(
                target, ocr, stop_event, after_detail, "关闭奖励邮件详情后的页面未确认")
        except fortress.PageNotVerified:
            def recovery_page(image, lines):
                state = page(image, lines)
                return state if state in {"root", "mail", "alliance", "mail-detail"} else None

            frame, visible = fortress._wait_alliance_page(
                target, ocr, stop_event, recovery_page, "关闭后无法重新核对奖励邮件页面")
            if visible == "mail-detail":
                _detail_back(target, ocr, stop_event)
                frame, visible = fortress._wait_alliance_page(
                    target, ocr, stop_event, after_detail, "返回奖励邮件列表后的页面未确认")
    if visible in {"activity", "mail"}:
        source = visible
        destinations = {"root", "alliance"}

        def wait_for_exit(allowed, message):
            return fortress._wait_alliance_page(
                target, ocr, stop_event,
                lambda image, lines: state if (state := page(image, lines)) in allowed else None,
                message,
                identify_image=lambda image: state if (state := picture(image)) in allowed else None,
            )

        fortress.tap_verified_transition(target, stop_event, frame, (37, 36) if source == "activity" else (636, 36))
        try:
            frame, visible = wait_for_exit(destinations, "返回野外或联盟页的结果未确认")
        except fortress.PageNotVerified:
            if source != "mail":
                raise
            frame, visible = wait_for_exit(destinations | {"mail"}, "退出邮件后无法重新核对页面")
            if visible == "mail":
                fortress.tap_verified_transition(target, stop_event, frame, (37, 36))
                frame, visible = wait_for_exit(destinations, "邮件返回后未确认野外或联盟页")
    return frame if visible == "root" else None


def _visit(target, ocr, stop_event, run, tag, save, notify, on_timeout, rate, due=None, *, key_return=False):
    root = _close_known_overlay(target, ocr, stop_event)
    exit_window = {"exit_cutoff": due} if key_return else {}
    result = fortress.enter_route_alliance(target, ocr, stop_event, run, tag, save, leave_current=True,
                                         notify=notify, on_timeout=on_timeout, return_by=due, rapid_rate=rate,
                                         verified_root=root, **exit_window)
    recovered = False
    if (not result.joined and result.message.endswith("连点已停止，入盟结果待核对")
            and (due is None or datetime.now(fortress.SHANGHAI) < due)):
        def verify_join(image, lines):
            if fortress.is_alliance_relocation_prompt(lines):
                return "relocation"
            return "joined" if fortress.joined_tag_matches(image, lines, ocr, tag) else None

        try:
            _, confirmed = fortress._wait_alliance_page(target, ocr, stop_event, verify_join, "入盟状态无法重新确认")
            if confirmed == "relocation":
                _close_known_overlay(target, ocr, stop_event)
                fortress._wait_alliance_page(
                    target, ocr, stop_event, lambda im, ln: verify_join(im, ln) == "joined",
                    "关闭迁城提示后未能确认目标联盟")
        except fortress.PageNotVerified:
            pass
        else:
            recovered = True
            result = fortress.AllianceVisit(True, f"[{tag}] 已补核入盟结果")
    if not result.joined:
        raise AllianceNotJoined(result)
    save_needed = run.get("current_alliance") != tag
    if save_needed:
        run["current_alliance"] = tag
        run["current_alliance_entered_at"] = fortress.format_stamp(datetime.now(fortress.SHANGHAI))
    if not run["applications"].get(tag):
        run["applications"][tag] = {
            "state": "joined", "method": "direct", "confirmed": True,
            "started_at": fortress.parse_stamp(run["round_start"]).timestamp(),
        }
        save_needed = True
    elif recovered:
        run["applications"][tag].update(state="joined", confirmed=True)
        save_needed = True
    if save_needed:
        save()
    notify(result.message)


def _refresh_tab_point(image, lines, ocr):
    def visible_tab(names):
        for line in lines:
            if fortress.compact(line["text"]) not in names or not line.get("words"):
                continue
            first, last = line["words"][0], line["words"][-1]
            center = round((first["x"] + last["x"] + last["width"]) / 2)
            if 138 <= first["y"] <= 170 and 45 <= center <= 627:
                return center, 133
        return None

    result = visible_tab({"联盟争霸赛", "巨熊行动"})
    if result:
        return result
    selected = fortress.fortress_tab_point(image, lines)
    if selected:
        for shift, name in ((190, "巨熊行动"), (-190, "联盟争霸赛")):
            center = selected[0] + shift
            if 75 <= center <= 598:
                label = image.crop((center - 70, 137, center + 71, 173)).resize((282, 72))
                if any(name in fortress.compact(row["text"]) for row in ocr(label)):
                    return center, 133
    return visible_tab({"全军参战", "全军參战", "日历"})


def resolve_targets(target, ocr, stop_event, run, station, save, *, notify=None):
    station = fortress.resolved_station(run, station)
    if all(entry["number"] is not None for entry in station["targets"]):
        return station
    image, lines = fortress.open_fortress_activity(target, ocr, stop_event, notify=notify)
    tag = station["alliance"]
    all_registered = station["targets"][0]["kind"] == fortress.ALL_REGISTERED
    reader = fortress.read_registered_targets if all_registered else fortress.read_unique_fortress
    required = "全部报名目标" if all_registered else "唯一堡垒"
    count = fortress.read_registered_count(image, lines, ocr)
    if count is not None and count > len(fortress.TARGET_CARD_LEFTS):
        cards, _ = fortress.scan_registration_carousel(target, ocr, stop_event, count, notify=notify)
        forts = [number for kind, number in cards if kind == "堡垒"]
        detected = cards if all_registered else forts[0] if len(forts) == 1 else None
        if detected is None:
            raise fortress.PageNotVerified(f"[{tag}] 未确认{required}，请在路线指定目标")
    else:
        _, detected = fortress._wait_alliance_page(
            target, ocr, stop_event, lambda image, lines: reader(image, lines, ocr),
            f"[{tag}] 未确认{required}，请核对报名数量和可见卡片")
    registered = run.setdefault("resolved_targets", {})
    previous = registered.get(tag)
    registered[tag] = [list(entry) for entry in detected] if all_registered else detected
    try:
        resolved = fortress.resolved_station(run, station)
    except ValueError:
        if previous is None:
            registered.pop(tag)
        else:
            registered[tag] = previous
        raise
    save()
    return resolved


def _occupation(target, ocr, stop_event, station, *, watch_march=None, notify=None):
    fortress.open_game_screen(target, ocr, stop_event, "activity")
    next_tap = monotonic()
    failures = 0
    required = {(entry["kind"], entry["number"]) for entry in station["targets"]}

    def state(image, lines):
        occupied = fortress.read_occupation(image, lines, ocr)
        if occupied is not None:
            count = fortress.read_registered_count(image, lines, ocr)
            if count is not None and count > len(fortress.TARGET_CARD_LEFTS):
                return "scan-cards", count
            if watch_march is not None:
                registered = fortress.read_registered_targets(image, lines, ocr)
                if registered is None:
                    return None
                if not required <= set(registered) or (station.get("all_registered") and required != set(registered)):
                    return "registration-mismatch", registered
            if fortress.occupation_complete(occupied, station) and fortress.registration_matches(image, lines, ocr, station):
                return "occupied", None
            if watch_march is not None:
                return "war", tuple(sorted(required & occupied))
            point = _refresh_tab_point(image, lines, ocr)
            return ("navigate", point) if point else ("observe", None)
        if fortress.regular_activity_picture(image) or fortress.is_regular_activity(lines):
            return "find-fortress", None
        return None

    while not stop_event.is_set():
        if stop_event.wait(max(0, next_tap - monotonic())):
            break
        try:
            frame, (action, point) = fortress._wait_alliance_page(
                target, ocr, stop_event, state, "堡垒争夺或相邻活动页未确认")
            if stop_event.is_set():
                break
            if action == "scan-cards":
                registered, occupied = fortress.scan_registration_carousel(target, ocr, stop_event, point, notify=notify)
                registered_set = set(registered)
                if not required <= registered_set or (station.get("all_registered") and required != registered_set):
                    action, point = "registration-mismatch", registered
                elif required <= occupied:
                    action = "occupied"
                elif watch_march is not None:
                    action, point = "war", tuple(sorted(required & occupied))
            if action == "occupied":
                return True
            if action == "registration-mismatch":
                found = "、".join(f"{kind}{number}" for kind, number in point)
                planned = "、".join(f"{kind}{number}" for kind, number in sorted(required))
                raise RecoveryFailed(f"[{station['alliance']}] 路线目标 {planned} 与本轮报名 {found} 不符")
            if action == "find-fortress":
                fortress.open_fortress_activity(target, ocr, stop_event, notify=notify)
            elif action == "navigate":
                _tap(target, stop_event, frame, point)
            failures = 0
        except fortress.PageNotVerified:
            failures += 1
            if failures >= 2 or not target.foreground_is_game():
                raise
        else:
            if action == "war":
                return watch_march(point)
        next_tap = monotonic() + 1
    return False


def _war_tab(image, lines=()):
    for tab in ("集结", "单人"):
        if fortress.rally_war_page(image, lines, tab):
            return tab
    return None


def _open_war(target, ocr, stop_event, tag):
    def picture(image):
        if tab := _war_tab(image, []):
            return "war", tab
        page = fortress.game_screen_picture(image)
        if page == "root":
            return "root", (498, 1138)
        if page == "activity":
            return "activity", (37, 36)
        return None

    def entry(image, lines):
        if tab := _war_tab(image, lines):
            return "war", tab
        if fortress.joined_tag_matches(image, lines, ocr, tag):
            if fortress.alliance_war_entry_picture(image):
                return "member", (205, 625)
            for box in ((176, 602, 279, 646), (151, 590, 285, 648)):
                strip = image.crop(box)
                local = fortress.embedded_text(ocr, strip)
                if local:
                    if fortress.matches_ui_label(local, "联盟战争"):
                        return "member", (205, 625)
                    continue
                crop = strip.resize((strip.width * 2, strip.height * 2))
                labels = {fortress.compact(item["text"]) for item in ocr(crop)}
                if any(fortress.matches_ui_label(label, "联盟战争") for label in labels):
                    return "member", (205, 625)
        if fortress.is_game_root(lines):
            return "root", (498, 1138)
        if fortress.is_regular_activity(lines):
            return "activity", (37, 36)
        if fortress.is_game_root(fortress.with_game_navigation(image, lines, ocr)):
            return "root", (498, 1138)
        return None

    transitions = {
        "activity": {"root"},
        "root": {"member"},
        "member": {"war"},
    }
    allowed = set(transitions) | {"war"}

    def expected(image, lines):
        match = entry(image, lines)
        return match if match and match[0] in allowed else None

    def expected_picture(image):
        match = picture(image)
        return match if match and match[0] in allowed else None

    previous_page = None
    for _ in range(4):
        error = "未核对联盟战争入口和当前联盟"
        try:
            frame, (page, item) = fortress._wait_alliance_page(
                target, ocr, stop_event, expected, error, identify_image=expected_picture)
        except fortress.PageNotVerified:
            if previous_page is None:
                raise

            def recovery_source(image, lines):
                match = entry(image, lines)
                return match if match and (match[0] == previous_page or match[0] in allowed) else None

            frame, (page, item) = fortress._wait_alliance_page(target, ocr, stop_event, recovery_source, error)
            if page == previous_page:
                _tap(target, stop_event, frame, item)
                frame, (page, item) = fortress._wait_alliance_page(
                    target, ocr, stop_event, expected, error, identify_image=expected_picture)
        if page == "war":
            return frame, item
        fortress.tap_verified_transition(target, stop_event, frame, item)
        previous_page = page
        allowed = transitions[page]
    return fortress._wait_alliance_page(target, ocr, stop_event, _war_tab, "未确认联盟战争页",
                                        identify_image=_war_tab)


def _close_war(target, ocr, stop_event, tag):
    frame, _ = fortress._wait_alliance_page(target, ocr, stop_event, _war_tab, "未确认当前联盟战争页",
                                            identify_image=_war_tab)
    fortress.tap_verified_transition(target, stop_event, frame, (37, 36))
    _member_to_root(target, ocr, stop_event, tag)


def march_tabs(station):
    modes = {target["mode"] for target in station["targets"]}
    if fortress.UNSPECIFIED_TACTIC in modes or modes == {"单撞", "集结"}:
        return ("集结", "单人")
    return ("单人",) if modes == {"单撞"} else ("集结",)


def _switch_war_tab(target, ocr, stop_event, frame, next_tab):
    deadline = monotonic() + fortress.RECOVERY_SECONDS
    point = (336 if next_tab == "单人" else 123, 118)
    error = f"未确认联盟战争「{next_tab}」页"

    def requested(image, lines):
        return next_tab if _war_tab(image, lines) == next_tab else None

    fortress.tap_verified_transition(target, stop_event, frame, point)
    try:
        return fortress._wait_alliance_page(target, ocr, stop_event, requested, error, timeout=3.0,
                                            identify_image=lambda image: requested(image, []))
    except fortress.PageNotVerified:
        fresh, visible = fortress._wait_alliance_page(target, ocr, stop_event, _war_tab, error, timeout=0.8,
                                                       identify_image=_war_tab)
        if visible == next_tab:
            return fresh, visible
        if monotonic() >= deadline:
            raise fortress.PageNotVerified(error)
        fortress.tap_verified_transition(target, stop_event, fresh, point)
        return fortress._wait_alliance_page(target, ocr, stop_event, requested, error,
                                            timeout=max(0, deadline - monotonic()),
                                            identify_image=lambda image: requested(image, []))


def _rally_timers_visible(lines):
    states = fortress._text_in(lines, (410, 163, 646, 1058))
    return any(text.startswith(("行军中", "集结中")) for text in states)


def _rally_target_clipped_at_top(lines, missing):
    # An intact card starts at y >= 164 and puts the target name well below it.
    names = fortress._text_in(lines, (36, 150, 190, 350))
    return any(fortress._control_mail_target(name) in missing for name in names)


def _scroll_war_list(target, stop_event, frame, *, up=True, wide=False):
    if stop_event.is_set() or not target.foreground_is_game():
        raise InterruptedError()
    start = fortress.map_content_point((172, 973), fortress.REFERENCE, frame)
    end = fortress.map_content_point((172, 308 if wide else 596), fortress.REFERENCE, frame)
    if not up:
        start, end = end, start
    duration_ms = 740 if wide else 540
    target.shell(["input", "swipe", *map(str, (*start, *end, duration_ms))], timeout=2)


def _confirm_march_rows(previous, current):
    """Confirm a row across frames even when adjacent cards enter or leave view."""
    tolerance = fortress.MARCH_TIME_TOLERANCE
    confirmed = []
    for name, arrival in current:
        candidates = [earlier for label, earlier in previous
                      if label == name and abs(earlier - arrival) <= tolerance]
        if len(candidates) != 1:
            continue
        prior = candidates[0]
        if sum(label == name and abs(prior - later) <= tolerance for label, later in current) == 1:
            confirmed.append((name, min(arrival, prior)))
    return tuple(confirmed)


def read_march_arrivals(target, ocr, stop_event, station, until, *, decide=None, on_rally=None,
                        boarding=None, max_watch=None, solo_pending=None, on_solo_empty=None):
    tag = station["alliance"]
    tabs = march_tabs(station)
    names_by_tab = {
        tab: {f"{item['kind']}{item['number']}" for item in station["targets"]
              if item["mode"] in {mode, fortress.UNSPECIFIED_TACTIC}}
        for tab, mode in (("集结", "集结"), ("单人", "单撞"))
    }
    frame, selected = _open_war(target, ocr, stop_event, tag)
    watch_ends = monotonic() + max_watch if max_watch is not None else None
    next_switch = monotonic() + (2 if selected in tabs else 0)
    previous = ()
    previous_rallies = {}
    page_seen = monotonic()
    searching = False
    next_sweep = monotonic() + WAR_SWEEP_SECONDS
    sweep_up = True
    last_rallies = {}
    gathering_seen = set()
    completed = False
    badge_reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fortress-solo-badge") if len(tabs) == 2 else None
    badge_handled = False
    next_solo_review = 0.0
    solo_empty_since = None
    waiting_board_frame = False
    try:
        while not stop_event.is_set():
            capture_timeout = fortress.RECOVERY_SECONDS
            if watch_ends is not None:
                remaining = watch_ends - monotonic()
                if remaining <= .10:
                    break
                capture_timeout = min(capture_timeout, remaining)
            deadline = until() if callable(until) else until
            if deadline is not None and datetime.now(fortress.SHANGHAI) >= deadline:
                break
            frame = target.screenshot(timeout=capture_timeout)
            observed = datetime.now(fortress.SHANGHAI).replace(microsecond=0)
            image = fortress.normalize_frame(frame)
            badge_check = (badge_reader.submit(fortress.solo_war_badge_visible, image)
                           if badge_reader is not None and selected == "集结" else None)
            lines = ocr(image)
            if watch_ends is not None and monotonic() >= watch_ends:
                break
            if _war_tab(image, lines) != selected:
                solo_empty_since = None
                if boarding is not None:
                    boarding.reset()
                if monotonic() - page_seen >= fortress.RECOVERY_SECONDS:
                    raise fortress.PageNotVerified("联盟战争行军页未能重新核对")
                stop_event.wait(0.08)
                continue
            page_seen = monotonic()
            may_navigate = watch_ends is None or page_seen + fortress.RECOVERY_SECONDS < watch_ends
            if badge_check is not None:
                badge = badge_check.result()
                due_review = solo_pending is not None and solo_pending() and page_seen >= next_solo_review
                if may_navigate and (due_review or (badge and not badge_handled)):
                    if boarding is not None:
                        boarding.reset()
                    badge_handled = badge
                    _, selected = _switch_war_tab(target, ocr, stop_event, frame, "单人")
                    previous = ()
                    previous_rallies = {}
                    page_seen = monotonic()
                    next_switch = page_seen + 2
                    continue
                if not badge:
                    badge_handled = False
            confirmed = ()
            current = ()
            if selected in tabs and (marches := fortress.fortress_marches(image, lines, ocr, tab=selected)) is not None:
                current = tuple((name, observed + timedelta(seconds=seconds))
                                for name, seconds in marches if name in names_by_tab[selected])
                confirmed = _confirm_march_rows(previous, current)
                previous = current
            else:
                previous = ()
            review_empty = (selected == "单人" and solo_pending is not None and solo_pending()
                            and not current and fortress.solo_war_empty(lines))
            if review_empty:
                if solo_empty_since is None:
                    solo_empty_since = page_seen
                elif page_seen - solo_empty_since >= fortress.RECOVERY_SECONDS:
                    on_solo_empty(observed)
                    review_empty = False
            else:
                solo_empty_since = None
            decision = decide(confirmed, selected) if decide is not None else confirmed or None
            if decision is not None and (boarding is None or not isinstance(decision, VictoryWatch)):
                completed = True
                return decision
            if selected == "集结" and selected in tabs:
                visible = {name for name, _ in current}
                gathering = ()
                if any(fortress.compact(line["text"]).startswith("集结中") for line in lines):
                    gathering = fortress._fortress_rally_readings(image, lines, ocr, "集结中") or ()
                active_rallies = {name: observed + timedelta(seconds=seconds) for name, seconds, _, _ in gathering
                                  if name in names_by_tab[selected]}
                if on_rally is not None:
                    for name, departure in active_rallies.items():
                        prior = previous_rallies.get(name)
                        if prior is not None and abs(departure - prior) <= fortress.MARCH_TIME_TOLERANCE:
                            on_rally(name, min(departure, prior))
                previous_rallies = active_rallies
                if (boarding is not None and may_navigate
                        and boarding.observe(frame, image, gathering, names_by_tab[selected], observed)):
                    previous = ()
                    waiting_board_frame = False
                    page_seen = monotonic()
                    continue
                if decision is not None:
                    if boarding.has_candidate and not waiting_board_frame:
                        waiting_board_frame = True
                        stop_event.wait(0.08)
                        continue
                    completed = True
                    return decision
                waiting_board_frame = False
                gathering_seen.update(active_rallies)
                visible.update(active_rallies)
                last_rallies.update(confirmed)
                matching = names_by_tab[selected]
                missing = matching - visible
                clipped_at_top = _rally_target_clipped_at_top(lines, missing)
                tracked = bool(missing & gathering_seen) or any(
                    last_rallies.get(name, observed) > observed for name in missing)
                if not missing:
                    searching = False
                    sweep_up = True
                    next_sweep = monotonic() + WAR_SWEEP_SECONDS
                elif (may_navigate and (clipped_at_top or visible or tracked or _rally_timers_visible(lines))
                      and monotonic() >= next_sweep):
                    if clipped_at_top and not searching:
                        sweep_up = False
                    _scroll_war_list(target, stop_event, frame, up=sweep_up, wide=len(matching) > 3)
                    sweep_up = not sweep_up
                    searching = True
                    next_sweep = monotonic() + WAR_SWEEP_SECONDS
                    previous = ()
                    previous_rallies = {}
                    if boarding is not None:
                        boarding.reset()
                    stop_event.wait(0.12)
                    continue
            if decision is not None:
                completed = True
                return decision
            inspect_other = len(tabs) == 2 and selected == "单人"
            if may_navigate and (selected not in tabs or (inspect_other and not review_empty)) and monotonic() >= next_switch:
                if boarding is not None:
                    boarding.reset()
                next_tab = "单人" if selected == "集结" else "集结"
                started_switch = monotonic()
                _, selected = _switch_war_tab(target, ocr, stop_event, frame, next_tab)
                if selected == "集结":
                    next_solo_review = monotonic() + fortress.RECOVERY_SECONDS
                previous = ()
                previous_rallies = {}
                page_seen = monotonic()
                next_switch = started_switch + 2
            else:
                stop_event.wait(0.08)
        completed = True
        return None if decide is not None else ()
    finally:
        if badge_reader is not None:
            badge_reader.shutdown(wait=True, cancel_futures=True)
        if completed and not stop_event.is_set():
            _close_war(target, ocr, stop_event, tag)


def march_key_conflict(arrivals, settlement):
    if not arrivals:
        return None
    target, arrival = min(arrivals, key=lambda item: abs(item[1] - settlement))
    return (target, arrival) if abs(arrival - settlement) < fortress.KEY_MARCH_GAP else None


def _key_during_march(run, station, arrivals, checked, save, notify, *, uncertainty=timedelta(),
                     lead=fortress.KEY_EXIT_PREPARATION):
    now = datetime.now(fortress.SHANGHAI)
    choices = []
    current = station["alliance"]
    for settlement, tag in fortress.key_windows(run):
        if tag == current or (settlement, tag) in checked:
            continue
        cutoff = fortress.key_return_by(run, tag, settlement)
        if now < cutoff <= now + lead:
            choices.append((cutoff, settlement, tag))
    if not choices:
        return None
    next_key = None
    first_arrival = min(arrival for _, arrival in arrivals)
    for cutoff, settlement, tag in sorted(choices):
        payout = fortress.garrison_key_time(run, tag, settlement) or settlement
        if conflict := march_key_conflict(arrivals, payout):
            name, arrival = conflict
            if abs(arrival - payout) + uncertainty >= fortress.KEY_MARCH_GAP:
                continue
            checked.add((settlement, tag))
            run.setdefault("key_conflicts", {}).setdefault(tag, {})[fortress.format_stamp(settlement)] = {
                "alliance": current, "target": name, "arrival": fortress.format_stamp(arrival),
            }
            save()
            notify(f"[{tag}] 跳过 {payout:%H:%M:%S} 的钥匙 · [{current}] {name} 行军到达 {arrival:%H:%M:%S}")
            continue
        if (next_key is None and payout + fortress.KEY_MARCH_GAP + uncertainty <= first_arrival
                and datetime.now(fortress.SHANGHAI) < cutoff):
            checked.add((settlement, tag))
            next_key = settlement, tag, first_arrival
    return next_key


def _key_while_waiting_mail(target, ocr, stop_event, run, station, checked, rechecked, save, notify):
    tag = station["alliance"]
    now = datetime.now(fortress.SHANGHAI)
    lead = fortress.KEY_RETURN_LEAD + timedelta(seconds=3 * fortress.RECOVERY_SECONDS)
    candidates = []
    for settlement, key_tag in fortress.key_windows(run):
        checkpoint = (settlement, key_tag)
        if key_tag == tag or checkpoint in checked or checkpoint in rechecked:
            continue
        cutoff = fortress.key_return_by(run, key_tag, settlement)
        if now < cutoff <= now + lead:
            candidates.append((cutoff, settlement, key_tag))
    if not candidates:
        return None
    cutoff, settlement, key_tag = min(candidates)
    rechecked.add((settlement, key_tag))
    notify(f"[{tag}] 已领取一波奖励，核对下一波行军与 [{key_tag}] {settlement:%H:%M:%S} 钥匙的间隔")
    try:
        _close_known_overlay(target, ocr, stop_event)
        until = max(now + fortress.MARCH_TIME_TOLERANCE, cutoff - fortress.KEY_RETURN_LEAD)
        arrivals = read_march_arrivals(target, ocr, stop_event, station, until)
    except fortress.PageNotVerified:
        _close_known_overlay(target, ocr, stop_event)
        notify(f"[{tag}] 行军间隔未确认，继续等本盟邮件")
        return None
    if not arrivals:
        return None
    return _key_during_march(run, station, arrivals, checked, save, notify, lead=lead,
                            uncertainty=fortress.MARCH_TIME_TOLERANCE)


def victory_watch_for(arrivals, now):
    grace = timedelta(seconds=fortress.RECOVERY_SECONDS) + fortress.MARCH_TIME_TOLERANCE
    end = None
    planned = []
    for arrival in sorted(arrivals):
        starts = arrival - fortress.VICTORY_MAIL_LEAD
        finishes = arrival + grace
        if finishes <= now:
            continue
        if end is None:
            if starts > now:
                return None
        elif starts > end:
            break
        end = finishes
        planned.append(arrival)
    return VictoryWatch(end, planned_arrivals=tuple(planned)) if end is not None else None


def remaining_victory_watch(watch, receipt_time):
    if watch is None or not watch.planned_arrivals:
        return None
    remaining = list(watch.planned_arrivals)
    matched = min(remaining, key=lambda arrival: abs(arrival - receipt_time))
    if matched - receipt_time > timedelta(seconds=fortress.RECOVERY_SECONDS) + fortress.MARCH_TIME_TOLERANCE:
        return watch
    remaining.remove(matched)
    return VictoryWatch(watch.until, watch.arrival_windows, tuple(remaining)) if remaining else None


def _archive_march_forecasts(run, tag, forecasts):
    if forecasts:
        archive = run.setdefault("march_timing_history", {}).setdefault(tag, [])
        archive.extend(row for row in forecasts if row not in archive)


def _missed_victory_targets(run, station):
    recorded = run.get("missed_victories", {}).get(station["alliance"], {})
    return {f"{target['kind']}{target['number']}" for target in station["targets"]} & recorded.keys()


def _check_prior_garrisons(target, ocr, stop_event, run, tag, arrivals, departures, save, notify, *, finish_by=None):
    now = datetime.now(fortress.SHANGHAI)
    recovery = timedelta(seconds=fortress.RECOVERY_SECONDS)
    deadlines = [departure - recovery for departure in departures if departure > now]
    if arrivals:
        deadlines.append(min(arrival for _, arrival in arrivals) - fortress.VICTORY_MAIL_LEAD - 2 * recovery)
    if finish_by is not None:
        deadlines.append(finish_by)
    if not deadlines:
        return
    march_deadline = min(deadlines)

    def time_left(clock):
        cutoffs = [cutoff - (fortress.VICTORY_MAIL_LEAD if key_tag == tag else fortress.KEY_EXIT_PREPARATION) - recovery
                   for due, key_tag in fortress.key_windows(run)
                   if (cutoff := fortress.key_return_by(run, key_tag, due)) > clock]
        return (min([march_deadline, *cutoffs]) - clock).total_seconds()

    last_probe = None
    uncertain = set()
    observed = {}
    unpaired = set()
    while not stop_event.is_set():
        visits = garrison.previous_targets(run, datetime.now(fortress.SHANGHAI), tag)
        if not visits:
            return
        if finish_by is not None:
            visits.sort(key=lambda visit: visit[0] != tag)
        if len(visits) > 1 and visits[0] == last_probe:
            visits = visits[1:] + visits[:1]
        for key_tag, name in visits:
            clock = datetime.now(fortress.SHANGHAI)
            if stop_event.is_set() or time_left(clock) < garrison.PROBE_SECONDS:
                return
            if last_probe is None:
                notify(f"[{tag}] 行军间隙，开始轮巡有待领钥匙的据点驻防")
            last_probe = (key_tag, name)
            mapped = fortress.garrison_settlement_for_target(run, key_tag, name)
            old_due = fortress.garrison_key_time(run, key_tag, mapped, target=name) if mapped is not None else None
            scout = garrison.GarrisonMap(target, ocr, stop_event, monotonic() + garrison.PROBE_SECONDS)
            try:
                expires = scout.read(name, key_tag)
            except (fortress.PageNotVerified, fortress.AdbError, OSError) as error:
                if last_probe not in uncertain:
                    notify(f"[{key_tag}] {name} 驻防未确认，沿用上次时间 · {error}")
                uncertain.add(last_probe)
                try:
                    garrison.GarrisonMap(target, ocr, stop_event,
                                         monotonic() + fortress.RECOVERY_SECONDS).restore_world()
                except (fortress.PageNotVerified, fortress.AdbError, OSError) as restore_error:
                    notify(f"[{tag}] 结束本次驻防巡查，交回邮件或行军流程恢复页面 · {restore_error}")
                    return
                continue
            checked_at = datetime.now(fortress.SHANGHAI)
            readings = observed.setdefault(key_tag, {})
            readings[name] = expires
            updated = garrison.record_countdown(run, key_tag, name, expires, checked_at)
            if updated is None:
                unpaired.add(key_tag)
            if key_tag in unpaired and garrison.install_verified_schedule(run, key_tag, readings, checked_at):
                save()
                unpaired.discard(key_tag)
                notify(f"[{key_tag}] 已按全部据点的驻防归零时间更新钥匙预约")
                continue
            if updated is None:
                if last_probe not in uncertain:
                    notify(f"[{key_tag}] {name} 驻防时点无法与本轮钥匙唯一对应，沿用上次时间")
                uncertain.add(last_probe)
                continue
            uncertain.discard(last_probe)
            if updated:
                save()
                if old_due is None:
                    notify(f"[{key_tag}] {name} 驻防归零 / 钥匙时间 {expires:%H:%M:%S}")
                else:
                    notify(f"[{key_tag}] {name} 驻防倒计时已刷新，钥匙 {old_due:%H:%M:%S} → {expires:%H:%M:%S}")
        if (finish_by is not None or
                time_left(datetime.now(fortress.SHANGHAI)) < garrison.PROBE_SECONDS + garrison.SWEEP_PAUSE_SECONDS):
            return
        stop_event.wait(garrison.SWEEP_PAUSE_SECONDS)


def _watch_station_marches(target, ocr, stop_event, run, station, occupied, checked_keys, save, notify):
    tag = station["alliance"]
    now = datetime.now(fortress.SHANGHAI)
    claimed = sum(state == "claimed" for state in run["mail"].get(tag, {}).values())
    grace = timedelta(seconds=fortress.RECOVERY_SECONDS) + fortress.MARCH_TIME_TOLERANCE
    missed = _missed_victory_targets(run, station)
    blue = {f"{kind}{number}" for kind, number in occupied} - missed
    settled = blue | missed
    saved = run.setdefault("march_forecast", {}).setdefault(tag, [])
    plans = [row for row in saved
             if row["target"] not in settled and fortress.parse_stamp(row["arrival"]) + grace > now]
    if plans != saved:
        _archive_march_forecasts(run, tag, [row for row in saved if row not in plans])
        saved[:] = plans
        save()
    if len(blue) > claimed:
        return VictoryWatch(now + grace)

    applicable = [row for row in station["targets"] if f"{row['kind']}{row['number']}" not in settled]
    if not applicable:
        return VictoryWatch(now + grace)
    station = dict(station, targets=applicable)
    seen = {}
    visibility_window = 2 * fortress.MARCH_TIME_TOLERANCE
    if len(applicable) > 2:
        visibility_window = max(visibility_window, timedelta(seconds=2 * WAR_SWEEP_SECONDS + 2))

    def live_at(clock, tab=None):
        fresh = clock - visibility_window
        return [(name, fortress.parse_stamp(arrival)) for (name, received_tab, arrival), seen_at in seen.items()
                if (tab is None or tab == received_tab) and seen_at >= fresh
                and fortress.parse_stamp(arrival) + fortress.MARCH_TIME_TOLERANCE >= clock]

    def decide(confirmed, tab):
        clock = datetime.now(fortress.SHANGHAI)
        added = []
        for name, arrival in confirmed:
            match = next((row for row in saved if row["target"] == name and row["tab"] == tab
                          and abs(fortress.parse_stamp(row["arrival"]) - arrival) <= fortress.MARCH_TIME_TOLERANCE), None)
            if match is None:
                match = {"target": name, "tab": tab, "arrival": fortress.format_stamp(arrival)}
                saved.append(match)
                added.append((name, arrival))
            seen[(name, tab, match["arrival"])] = clock
        if added:
            save()
            for name, arrival in added:
                estimated = arrival + fortress.KEY_MAIL_DELAY
                key_text = f" · 钥匙预计 {estimated:%H:%M:%S}" if run.get("take_keys", True) else ""
                notify(f"[{tag}] {name} · {tab}预计 {arrival:%H:%M:%S} 到达{key_text}")

        upcoming = [(row["target"], fortress.parse_stamp(row["arrival"])) for row in saved]
        live = live_at(clock)
        if live:
            key = _key_during_march(run, station, live, checked_keys, save, notify,
                                    uncertainty=fortress.MARCH_TIME_TOLERANCE)
            if key:
                return key
        present = {name for name, _ in live}
        return victory_watch_for((arrival for name, arrival in upcoming if name in present or arrival <= clock), clock)

    rally_departures = {}

    def announce_rally(name, departure):
        prior = rally_departures.get(name)
        if prior is None or abs(departure - prior) > fortress.MARCH_TIME_TOLERANCE:
            rally_departures[name] = departure
            notify(f"[{tag}] {name} · 集结预计 {departure:%H:%M:%S} 出发，等待行军计时")

    def solo_pending():
        now = datetime.now(fortress.SHANGHAI)
        return any(row["tab"] == "单人" and fortress.parse_stamp(row["arrival"]) > now for row in saved)

    def cancel_solo_forecasts(observed):
        cancelled = [row for row in saved if row["tab"] == "单人"
                     and fortress.parse_stamp(row["arrival"]) > observed + fortress.MARCH_TIME_TOLERANCE]
        if not cancelled:
            return
        saved[:] = [row for row in saved if row not in cancelled]
        for row in cancelled:
            seen.pop((row["target"], row["tab"], row["arrival"]), None)
        save()
        for row in cancelled:
            notify(f"[{tag}] {row['target']} 单人行军已消失，撤销 {row['arrival'][-8:]} 的预计到达和钥匙时间")

    tabs = march_tabs(station)
    rally_options = {"on_rally": announce_rally} if "集结" in tabs else {}
    if tag in run.get("rally_joins", []) and rally_options:
        rally_options["boarding"] = FortressBoarding(target, ocr, stop_event, run, tag, save, notify)
    if "单人" in tabs:
        rally_options.update(solo_pending=solo_pending, on_solo_empty=cancel_solo_forecasts)
    if not (run.get("check_garrison") and run.get("take_keys", True)):
        return read_march_arrivals(target, ocr, stop_event, station, None, decide=decide, **rally_options)

    last_observed = now

    def observe(confirmed, tab):
        nonlocal last_observed
        last_observed = datetime.now(fortress.SHANGHAI)
        return decide(confirmed, tab)

    while not stop_event.is_set():
        if not garrison.previous_targets(run, datetime.now(fortress.SHANGHAI), tag):
            return read_march_arrivals(target, ocr, stop_event, station, None, decide=decide, **rally_options)
        result = read_march_arrivals(target, ocr, stop_event, station, None, decide=observe,
                                     max_watch=garrison.WATCH_SECONDS, **rally_options)
        if result is not None:
            return result
        if (boarding := rally_options.get("boarding")) is not None:
            boarding.reset()
        arrivals = live_at(last_observed)
        if arrivals and datetime.now(fortress.SHANGHAI) - last_observed <= timedelta(seconds=2 * fortress.RECOVERY_SECONDS):
            _check_prior_garrisons(target, ocr, stop_event, run, tag, arrivals, rally_departures.values(),
                                   save, notify)
            decision = _key_during_march(run, station, arrivals, checked_keys, save, notify,
                                         uncertainty=fortress.MARCH_TIME_TOLERANCE)
            if decision:
                return decision
            watch = victory_watch_for((arrival for _, arrival in arrivals), datetime.now(fortress.SHANGHAI))
            if watch:
                return watch
        seen.clear()
    raise InterruptedError()


def claim_victory(target, ocr, stop_event, run, tag, save, *, opened=None, expected_stamp=None, arrival_windows=()):
    member = run["applications"].get(tag)
    if not member or member["state"] != "joined":
        raise ValueError("本站入盟记录未确认")
    mails = run["mail"].get(tag, {})
    original_entry = run.get("deferred_victory", {}).get(
        tag, run.get("victory_since", {}).get(tag, member["started_at"]))
    since = max(fortress.parse_stamp(run["round_start"]),
                datetime.fromtimestamp(original_entry, fortress.SHANGHAI).replace(microsecond=0))
    known = {fortress.victory_stamp(stamp) for records in run["mail"].values() for stamp in records}
    known.update(fortress.parse_stamp(entry["stamp"])
                 for entry in run.get("missed_victories", {}).get(tag, {}).values())
    pending_id = next((stamp for stamp, state in mails.items() if state == "pending"), None)
    pending = fortress.victory_stamp(pending_id) if pending_id else None
    if pending is not None and expected_stamp is not None and pending != expected_stamp:
        raise ValueError("配对的胜利邮件时间与待核对记录不一致")
    verified = None
    if opened is None:
        if pending_id and "#" in pending_id:
            raise RecoveryFailed("同秒邮件的领取详情已离开，请人工核对后继续")
        repeatable = {fortress.victory_stamp(stamp) for stamp, state in mails.items() if state == "claimed"}
        verified = fortress.open_recent_victory_mail(
            target, ocr, stop_event, since, known - {pending}, expected=pending or expected_stamp,
            repeatable=repeatable if pending is None and expected_stamp is None else frozenset(),
            arrival_windows=arrival_windows)
        _, opened = verified
    key = fortress.format_stamp(opened.stamp)
    repeat = (verified is not None and opened.title in fortress.FORTRESS_MAIL and not opened.claimed
              and pending_id is None and any(fortress.victory_stamp(entry) == opened.stamp for entry in mails))
    if repeat:
        base = key
        copy = 2
        while f"{base}#{copy}" in mails:
            copy += 1
        key = f"{base}#{copy}"
    if pending == opened.stamp:
        key = pending_id
    if (not since <= opened.stamp <= datetime.now(fortress.SHANGHAI)
            or (opened.stamp in known and mails.get(key) != "pending" and not repeat)
            or ("pending" in mails.values() and mails.get(key) != "pending")
            or (arrival_windows and not any(start <= opened.stamp <= end for start, end in arrival_windows))
            or (expected_stamp is not None and opened.stamp != expected_stamp)):
        raise ValueError("当前邮件不能与本站待领取记录匹配")
    if pending is not None and not opened.claimed:
        raise fortress.MailClaimUnconfirmed("当前邮件已发出领取操作，等待游戏结果")

    titles = run.setdefault("mail_titles", {}).setdefault(tag, {})
    participation = next((entry for entry, state in mails.items()
                          if state == "claimed" and entry != key and fortress.victory_stamp(entry) == opened.stamp
                          and "参与奖励" in titles.get(entry, "")), None)

    def record(mail, status):
        if (mail.stamp, mail.title) != (opened.stamp, opened.title):
            raise ValueError("当前邮件已变化")
        fortress.record_mail(run, tag, mail.stamp, status, datetime.now(fortress.SHANGHAI), receipt=key)
        titles[key] = mail.title
        if status == "claimed" and mail.title in fortress.FORTRESS_MAIL and participation is not None:
            run.setdefault("supplemental_mails", {}).setdefault(tag, {})[participation] = {
                "title": titles.pop(participation), "state": mails.pop(participation),
            }
        save()

    return fortress.collect_reward(target, ocr, stop_event, record, claim=True, verified=verified, on_claimed=None)


def _detail_back(target, ocr, stop_event):
    frame, _ = fortress._wait_alliance_page(
        target, ocr, stop_event,
        lambda _im, ln: fortress.reward_detail_titles(ln),
        "当前奖励邮件详情未确认",
    )
    _tap(target, stop_event, frame, (37, 36))
    fortress._wait_alliance_page(target, ocr, stop_event, lambda _im, ln: fortress.is_mail_list(ln),
                                  "已返回邮件列表的结果未确认", identify_image=fortress.mail_list_picture)


def _paired_victory_times(target, ocr, stop_event, run, pair, save):
    if "stamps" in pair:
        return tuple(fortress.parse_stamp(stamp) for stamp in pair["stamps"])
    earlier = pair["earlier"]
    confirmed_earlier = pair.get("earlier_stamp")
    if confirmed_earlier:
        start = fortress.parse_stamp(confirmed_earlier)
    else:
        start = datetime.fromtimestamp(run["deferred_victory"][earlier], fortress.SHANGHAI).replace(microsecond=0)
    known = {fortress.victory_stamp(stamp) for records in run["mail"].values() for stamp in records}
    fortress.open_game_screen(target, ocr, stop_event, "mail")

    def read(image, lines):
        if not fortress.alliance_mail_selected(image, lines):
            return None
        now = datetime.now(fortress.SHANGHAI)
        times = [stamp for stamp in fortress.visible_reward_stamps(lines, start, now, image=image, ocr=ocr)
                 if stamp not in known]
        if confirmed_earlier and len(times) == 1:
            return start, times[0]
        return tuple(times) if len(times) == 2 else None

    try:
        _, times = fortress._wait_alliance_page(target, ocr, stop_event, read, "等待两封胜利邮件供按时间配对")
    except fortress.PageNotVerified as exc:
        raise fortress.MailNotYetVisible(str(exc)) from exc
    pair["stamps"] = [fortress.format_stamp(stamp) for stamp in times]
    save()
    return times


def claim_key_mail(target, ocr, stop_event, run, tag, save, *, settlement=None, fast=False, prior_delivery=False):
    """Read the alliance mailbox directly. Return a verified claim or no new mail."""
    pending = fortress.pending_key_settlements(run, tag)
    if settlement is None:
        settlement = pending[0] if pending else None
    if settlement not in pending:
        raise ValueError(f"[{tag}] 没有待领取的钥匙时点")
    due = fortress.key_return_by(run, tag, settlement)
    settlements = fortress.key_settlements(run, tag)
    arrival = run["returned"].get(tag)
    if prior_delivery:
        if run.get("current_alliance") != tag or settlement >= datetime.now(fortress.SHANGHAI):
            raise ValueError("旧钥匙回执须在对应联盟核对")
    elif not due or not arrival or fortress.parse_stamp(arrival) >= due:
        raise ValueError(f"[{tag}] 没有截止前的入盟记录")
    earliest = fortress.parse_stamp(run["round_start"])
    if not prior_delivery:
        earliest = max(earliest, fortress.parse_stamp(arrival))
    station = fortress.resolved_station(run, next(stop for stop in run["route"] if stop["alliance"] == tag))
    if any(entry["number"] is None for entry in station["targets"]):
        raise ValueError(f"[{tag}] 钥匙邮件对应的堡垒编号未登记")
    wanted = {f"{entry['kind']}{entry['number']}" for entry in station["targets"]}
    confirmed_targets = run.get("key_targets", {}).get(tag)
    if confirmed_targets is not None:
        if not confirmed_targets or not set(confirmed_targets) <= wanted:
            raise ValueError(f"[{tag}] 已核对的钥匙目标与报名目标不一致")
        wanted = set(confirmed_targets)
    receipts = run.setdefault("key_mail", {}).setdefault(tag, {})

    def eligible_settlement(sent, label):
        if sent is not None and not earliest <= sent <= datetime.now(fortress.SHANGHAI):
            return None
        mapped = fortress.garrison_settlement_for_target(run, tag, label)
        if mapped is not None:
            observed_due = fortress.garrison_key_time(run, tag, mapped, target=label)
            if prior_delivery:
                if mapped != settlement or sent is None or abs(sent - observed_due) > fortress.MARCH_TIME_TOLERANCE:
                    return None
                return mapped
            if (mapped not in pending or fortress.parse_stamp(arrival) >= observed_due
                    or (sent is not None and abs(sent - observed_due) > 2 * fortress.MARCH_TIME_TOLERANCE)):
                return None
            return mapped
        if prior_delivery:
            return settlement if sent is not None and abs(sent - settlement) <= fortress.MARCH_TIME_TOLERANCE else None
        if len(settlements) > 1:
            match = fortress.corresponding_settlement(settlements, sent)
            if sent is not None and (match is None or match not in pending):
                nearby = [due for due in settlements if abs(due - sent) <= fortress.MARCH_TIME_TOLERANCE]
                skipped = run.get("key_conflicts", {}).get(tag, {})
                if not any(fortress.format_stamp(due) in skipped for due in nearby):
                    match = next((due for due in nearby if due in pending), match)
            if match not in pending or fortress.parse_stamp(arrival) >= fortress.key_return_by(run, tag, match):
                return None
            return match
        return settlement

    def outstanding(label, sent):
        if label not in wanted or eligible_settlement(sent, label) is None:
            return False
        prior = receipts.get(label)
        return prior is None or (prior["state"] == "pending"
                                 and (sent is None or fortress.format_stamp(sent) == prior["stamp"]))

    def row(image, lines, *, unclaimed=None):
        if not fortress.alliance_mail_selected(image, lines):
            return None
        undecoded = None
        for line in lines:
            word = (line.get("words") or [None])[0]
            if not word or fortress.compact(line["text"]) != fortress.CONTROL_MAIL:
                continue
            y = round(word["y"])
            if not (142 < word["x"] < 226 and 155 < y < 1063):
                continue
            body_box = (142, y + 19, 590, y + 58)
            body = "".join(fortress._text_in(lines, body_box))
            label = fortress._control_mail_target(body)
            if label is None:
                local = fortress.embedded_text(ocr, image.crop(body_box))
                label = fortress._control_mail_target(local or "")
            sent = fortress.mail_row_stamp(image, lines, y, ocr)
            if (label is None and unclaimed is None and not prior_delivery and undecoded is None
                    and sent is not None and any(abs(sent - (fortress.garrison_key_time(run, tag, pending_due)
                                                              or pending_due)) <= fortress.MARCH_TIME_TOLERANCE
                                                 for pending_due in pending)
                    and fortress.control_gift_visible(image, y)):
                undecoded = (312, y + 36), None, sent
            if not outstanding(label, sent):
                continue
            if unclaimed and ((label, sent) != (unclaimed.target, unclaimed.stamp)
                              or not fortress.control_gift_visible(image, y)):
                continue
            return (312, y + 36), label, sent
        return undecoded

    def open_row(identify, *, immediate=False):
        frame, (point, label, listed_stamp) = fortress._wait_alliance_page(
            target, ocr, stop_event, identify, "成功控制堡垒邮件列表在打开前发生变化")
        if immediate:
            fortress.tap_verified_transition(target, stop_event, frame, point)
        else:
            _tap(target, stop_event, frame, point)
        frame, opened = fortress._wait_alliance_page(
            target, ocr, stop_event, lambda im, ln: fortress.read_control_reward(im, ln, ocr),
            "钥匙邮件详情和右上角时间未确认")
        if (label is not None and opened.target != label
                or listed_stamp is not None and opened.stamp != listed_stamp):
            raise ValueError("钥匙邮件详情与列表不一致")
        if not outstanding(opened.target, opened.stamp):
            raise fortress.PageNotVerified("钥匙邮件详情与本站待领目标不符")
        return frame, opened

    frame, image, lines = fortress._alliance_frame(target, ocr, stop_event)
    fast = fast or fortress.control_reward_banner_visible(image)
    fresh_detail = False
    current = fortress.read_control_reward(image, lines, ocr)
    details = fortress.reward_detail_titles(lines)
    if current is None and details == {fortress.CONTROL_MAIL}:
        raise fortress.PageNotVerified("钥匙邮件详情和右上角时间未确认")
    if ((current and not outstanding(current.target, current.stamp))
            or (current is None and details - {fortress.CONTROL_MAIL})):
        _detail_back(target, ocr, stop_event)
        _, image, lines = fortress._alliance_frame(target, ocr, stop_event)
        current = None

    if current is None:
        if not fortress.alliance_mail_selected(image, lines):
            image, lines = fortress.open_game_screen(target, ocr, stop_event, "mail")
        if not row(image, lines):
            return None
        frame, current = open_row(row, immediate=fast)
        fresh_detail = True

    if not outstanding(current.target, current.stamp):
        raise ValueError("当前邮件不属于本站到期的钥匙奖励")
    if prior_delivery and not current.claimed:
        return None
    key, stamp = current.target, fortress.format_stamp(current.stamp)
    matched_settlement = eligible_settlement(current.stamp, current.target)
    def recover(reward, prior):
        elapsed = datetime.now(fortress.SHANGHAI).timestamp() - prior.get("attempt_at", 0)
        if elapsed < fortress.RECOVERY_SECONDS:
            raise fortress.MailClaimUnconfirmed("这封钥匙邮件已有领取操作，等待结果")
        if prior.get("recovery_checked") or prior.get("verified_recovery_sent"):
            raise RecoveryFailed(f"[{tag}] 钥匙领取纠错后仍未确认，流程已停止")
        prior["recovery_checked"] = True
        save()
        try:
            _detail_back(target, ocr, stop_event)
            verified_frame, checked = open_row(lambda im, ln: row(im, ln, unclaimed=reward))
        except fortress.PageNotVerified as error:
            raise RecoveryFailed(f"[{tag}] 无法重新核对钥匙邮件或礼物图标，流程已停止 · {error}") from error
        if not checked.claimed:
            _tap(target, stop_event, verified_frame, checked.point)
        return checked

    def acknowledge(reward):
        fortress._wait_alliance_page(
            target, ocr, stop_event,
            lambda im, ln: ((mail := fortress.read_control_reward(im, ln, ocr)) is not None
                            and (mail.target, mail.stamp) == (reward.target, reward.stamp) and mail.claimed),
            "钥匙领取结果待核对")

    def confirm_recovery(reward):
        if not reward.claimed:
            try:
                acknowledge(reward)
            except fortress.PageNotVerified as error:
                raise RecoveryFailed(f"[{tag}] 钥匙补领仍无回执，流程已停止") from error

    prior = receipts.get(key)
    if not current.claimed and prior is not None:
        current = recover(current, prior)
        confirm_recovery(current)
    elif not current.claimed:
        if not (fast and fresh_detail):
            frame, _ = fortress._wait_alliance_page(
                target, ocr, stop_event, lambda im, ln: fortress.read_control_reward(im, ln, ocr) == current,
                "钥匙领取控件已变化")
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        receipts[key] = {"stamp": stamp, "state": "pending",
                         "attempt_at": datetime.now(fortress.SHANGHAI).timestamp()}
        save()
        _tap(target, stop_event, frame, current.point)

        try:
            acknowledge(current)
        except fortress.PageNotVerified:
            reward = current
            try:
                _, latest = fortress._wait_alliance_page(
                    target, ocr, stop_event,
                    lambda im, ln: (mail if (mail := fortress.read_control_reward(im, ln, ocr)) is not None
                                    and (mail.target, mail.stamp) == (reward.target, reward.stamp) else None),
                    "未重新确认同一封钥匙邮件")
            except fortress.PageNotVerified as error:
                raise RecoveryFailed(f"[{tag}] 钥匙纠错时无法确认同一封邮件，流程已停止") from error
            current = latest if latest.claimed else recover(latest, receipts[key])
            confirm_recovery(current)
    if key in receipts and receipts[key]["stamp"] != stamp:
        raise ValueError("当前邮件与本站钥匙发件时间记录不一致")
    receipts[key] = {"stamp": stamp, "state": "claimed"}
    if len(settlements) > 1:
        receipts[key]["settlement"] = fortress.format_stamp(matched_settlement)
    if all(receipts.get(target_key, {}).get("state") == "claimed" for target_key in wanted):
        run["keys"][tag] = fortress.format_stamp(datetime.now(fortress.SHANGHAI))
    save()
    return current


def _member_to_root(target, ocr, stop_event, tag):
    def root_picture(image):
        return "root" if fortress.game_root_picture(image) else None

    def state(image, lines):
        if fortress.is_game_root(lines):
            return "root"
        if fortress.joined_tag_matches(image, lines, ocr, tag):
            return "member"
        if fortress.is_game_root(fortress.with_game_navigation(image, lines, ocr)):
            return "root"
        return None

    frame, page = fortress._wait_alliance_page(target, ocr, stop_event, state, f"[{tag}] 的成员页未确认",
                                               identify_image=root_picture)
    if page == "member":
        _tap(target, stop_event, frame, (37, 36))
        try:
            fortress._wait_alliance_page(target, ocr, stop_event, lambda im, ln: state(im, ln) == "root",
                                          "返回野外未确认", identify_image=fortress.game_root_picture)
        except fortress.PageNotVerified:
            frame, page = fortress._wait_alliance_page(target, ocr, stop_event, state,
                                                       f"[{tag}] 纠错时未确认成员页或野外", identify_image=root_picture)
            if page == "member":
                fortress.tap_verified_transition(target, stop_event, frame, (37, 36))
                fortress._wait_alliance_page(target, ocr, stop_event, lambda _im, ln: fortress.is_game_root(ln),
                                              "返回野外纠错失败，流程已停止", identify_image=fortress.game_root_picture)


def _currently_returned(run, tag):
    current = run.get("current_alliance")
    if current is None:
        current = max(run["returned"], key=run["returned"].get, default=None)
    if current != tag:
        return None
    return max(filter(None, (run["returned"].get(tag), run.get("current_alliance_entered_at"))), default=None)


def _key_after_rally(run, station, receipts):
    sent = max(fortress.victory_stamp(stamp) for stamp, state in receipts.items() if state == "claimed")
    if any(target["mode"] != "集结" for target in station["targets"]):
        names = {f"{target['kind']}{target['number']}" for target in station["targets"]}
        tolerance = fortress.MARCH_TIME_TOLERANCE + timedelta(seconds=fortress.RECOVERY_SECONDS)
        tabs = {row["tab"] for row in run.get("march_forecast", {}).get(station["alliance"], ())
                if row["target"] in names and abs(fortress.parse_stamp(row["arrival"]) - sent) <= tolerance}
        if tabs != {"集结"}:
            return None
    now = datetime.now(fortress.SHANGHAI)
    end = sent + fortress.KEY_RALLY_PRIORITY
    eligible = [(cutoff, due, tag) for due, tag in fortress.key_windows(run)
                if now < (cutoff := fortress.key_return_by(run, tag, due)) <= end]
    if eligible:
        _, due, tag = min(eligible)
        return due, tag
    return None


def _next_key(run, *, start_return):
    now = datetime.now(fortress.SHANGHAI)
    waiting = run.get("key_waiting")
    eligible = []
    for settlement, tag in fortress.key_windows(run):
        checkpoint = [fortress.format_stamp(settlement), tag]
        if waiting == checkpoint:
            return settlement, tag
        if start_return:
            cutoff = fortress.key_return_by(run, tag, settlement)
            arrival = _currently_returned(run, tag)
            if (arrival and fortress.parse_stamp(arrival) < cutoff) or cutoff > now:
                eligible.append((cutoff, settlement, tag))
    if eligible:
        _, settlement, tag = min(eligible)
        return settlement, tag
    return None


def _key_during_admission(run, station):
    if (run.get("current_alliance") == station
            and run["applications"].get(station, {}).get("state") == "joined"):
        return None
    now = datetime.now(fortress.SHANGHAI)
    choices = ((fortress.key_return_by(run, tag, due), due, tag)
               for due, tag in fortress.key_windows(run) if tag != station)
    return min((choice for choice in choices if choice[0] > now), default=None)


def _wait_for_key_mail_update(target, stop_event, settlements):
    now = datetime.now(fortress.SHANGHAI)
    if not any(abs(now - due) <= timedelta(seconds=15) for due in settlements):
        stop_event.wait(1)
        return False
    deadline = monotonic() + 1
    while not stop_event.is_set() and monotonic() < deadline:
        try:
            frame = target.screenshot(timeout=max(0.08, deadline - monotonic()))
        except (OSError, fortress.AdbError):
            return False
        if fortress.control_reward_banner_visible(fortress.normalize_frame(frame)):
            return True
        stop_event.wait(min(0.10, max(0, deadline - monotonic())))
    return False


def _key_visit(target, ocr, stop_event, run, tag, settlement, save, notify, on_timeout, rate, *,
               march_at=None, leave_now=False):
    cutoff = fortress.key_return_by(run, tag, settlement)
    payout = fortress.garrison_key_time(run, tag, settlement) or settlement
    arrival = _currently_returned(run, tag)
    if not arrival or fortress.parse_stamp(arrival) >= cutoff:
        prepare_at = cutoff - fortress.KEY_EXIT_PREPARATION
        delay = (prepare_at - datetime.now(fortress.SHANGHAI)).total_seconds()
        if leave_now:
            notify(f"[{tag}] [{run['current_alliance']}] 的钥匙已领齐，直接返回等待联盟邮件")
        elif delay > 0 and run.get("current_alliance") not in (None, tag):
            _, image, lines = fortress._alliance_frame(target, ocr, stop_event)
            if not fortress.is_unaffiliated_in_frame(image, lines, ocr):
                notify(f"[{tag}] 等待钥匙返回窗口 · 预计 {cutoff - fortress.KEY_RETURN_LEAD:%H:%M:%S} 可以退盟")
                if stop_event.wait(max(0, (prepare_at - datetime.now(fortress.SHANGHAI)).total_seconds())):
                    raise InterruptedError()
        _visit(target, ocr, stop_event, run, tag, save, notify, on_timeout, rate, cutoff, key_return=not leave_now)
        arrived = datetime.now(fortress.SHANGHAI)
        run["returned"][tag] = fortress.format_stamp(arrived)
        save()
        if arrived >= cutoff:
            raise ValueError(f"[{tag}] 入盟时已超过钥匙返回截止")
        notify(f"[{tag}] 已在截止前返回")
        _member_to_root(target, ocr, stop_event, tag)
    else:
        _, image, lines = fortress._alliance_frame(target, ocr, stop_event)
        if fortress.joined_tag_matches(image, lines, ocr, tag):
            _member_to_root(target, ocr, stop_event, tag)
        run["returned"][tag] = arrival
    run["key_waiting"] = [fortress.format_stamp(settlement), tag]
    if march_at is not None:
        run["key_march_at"] = fortress.format_stamp(march_at)
    else:
        run.pop("key_march_at", None)
    save()
    notify(f"[{tag}] 在联盟邮件等待 {fortress.format_stamp(payout)} 的钥匙")
    read_failed = False
    banner_seen = False
    while not stop_event.is_set() and settlement in fortress.pending_key_settlements(run, tag):
        if march_at is not None and datetime.now(fortress.SHANGHAI) >= march_at - timedelta(seconds=fortress.RECOVERY_SECONDS):
            notify(f"[{tag}] 尚未收到 {payout:%H:%M:%S} 的钥匙邮件，返回堡垒路线")
            break
        try:
            shortcut = {"fast": True} if banner_seen else {}
            mail = claim_key_mail(target, ocr, stop_event, run, tag, save, settlement=settlement, **shortcut)
        except fortress.PageNotVerified as error:
            if read_failed:
                raise RecoveryFailed(f"[{tag}] 无法核对联盟邮件，流程已停止 · {error}") from error
            read_failed = True
            continue
        except fortress.MailClaimUnconfirmed:
            stop_event.wait(1)
            continue
        read_failed = False
        if mail is None:
            expected = [fortress.garrison_key_time(run, tag, due) or due
                        for due in fortress.pending_key_settlements(run, tag)]
            detected = _wait_for_key_mail_update(target, stop_event, expected)
            if detected and not banner_seen:
                notify(f"[{tag}] 检测到钥匙奖励横幅，立即核对邮件")
            banner_seen = detected
            continue
        notify(f"[{tag}] 已确认领取 {mail.target} 钥匙 · {fortress.format_stamp(mail.stamp)}")
    if not stop_event.is_set():
        if settlement not in fortress.pending_key_settlements(run, tag):
            for older in fortress.pending_key_settlements(run, tag):
                if older >= settlement:
                    break
                if march_at is not None and datetime.now(fortress.SHANGHAI) + timedelta(seconds=15) >= march_at:
                    break
                try:
                    mail = claim_key_mail(target, ocr, stop_event, run, tag, save, settlement=older, prior_delivery=True)
                except (fortress.PageNotVerified, fortress.MailClaimUnconfirmed, RecoveryFailed) as exc:
                    notify(f"[{tag}] 较早的钥匙邮件仍待核对 · {exc}")
                    break
                if mail:
                    notify(f"[{tag}] 已补核 {mail.target} 钥匙 · {fortress.format_stamp(mail.stamp)}")
        run.pop("key_waiting", None)
        run.pop("key_march_at", None)
        save()


def run_route(target, ocr, stop_event, run, save, *, notify, on_timeout, rate=100, initial_watch=None):
    active = run.get("current_alliance") if initial_watch is not None else None
    watch = initial_watch
    victory_read_failed = False
    waiting_notice = False
    waiting_on_list = False
    resume_marches = None
    checked_keys = set()
    mail_key_checks = set()
    patrolled_before_keys = set()
    keys_only = run.get("keys_only", False)
    if keys_only:
        notify("仅领取已登记的钥匙 · 返回后直接等待联盟邮件")
    while not stop_event.is_set():
        normal_station = run["index"] < len(run["route"])
        deferred = run.get("deferred_victory", {})
        remaining_sites = not keys_only and (normal_station or bool(deferred))
        key_visit = _next_key(run, start_return=not remaining_sites)
        if key_visit:
            due, tag = key_visit
            same_wait = run.get("key_waiting") == [fortress.format_stamp(due), tag]
            march = run.get("key_march_at") if same_wait else None
            timing = {"march_at": fortress.parse_stamp(march)} if march else {}
            current = run.get("current_alliance")
            patrol = (current, due, tag)
            if (not remaining_sites and not same_wait and run.get("check_garrison")
                    and current and (not keys_only or current == tag) and patrol not in patrolled_before_keys):
                now = datetime.now(fortress.SHANGHAI)
                safety = timedelta(seconds=fortress.RECOVERY_SECONDS)
                lead = fortress.VICTORY_MAIL_LEAD if current == tag else fortress.KEY_EXIT_PREPARATION
                cutoff = fortress.key_return_by(run, tag, due) - lead - safety
                if cutoff - now > timedelta(seconds=garrison.PROBE_SECONDS) + 2 * safety and garrison.previous_targets(run, now, current):
                    patrolled_before_keys.add(patrol)
                    try:
                        if _close_known_overlay(target, ocr, stop_event) is None:
                            _member_to_root(target, ocr, stop_event, current)
                        _check_prior_garrisons(target, ocr, stop_event, run, current, (), (), save, notify, finish_by=cutoff)
                    except (fortress.PageNotVerified, fortress.AdbError, OSError) as error:
                        notify(f"[{current}] 驻防未确认，按已登记时间接续钥匙 · {error}")
                    continue
            if not remaining_sites and not march and current != tag and current in run["keys"]:
                timing["leave_now"] = True
            _key_visit(target, ocr, stop_event, run, tag, due, save, notify, on_timeout, rate, **timing)
            active = None
            watch = None
            waiting_on_list = False
            continue
        if not remaining_sites:
            now = datetime.now(fortress.SHANGHAI)
            missed = [f"{tag} {due:%H:%M:%S}" for due, tag in fortress.key_windows(run)
                      if fortress.key_return_by(run, tag, due) <= now]
            finished = "钥匙流程已完成" if keys_only else "堡垒路线已完成"
            return finished + (f" · 超过钥匙截止：{'、'.join(missed)}" if missed else "")

        requested = (run["route"][run["index"]] if normal_station
                     else next(stop for stop in run["route"] if stop["alliance"] in deferred))
        station = fortress.resolved_station(run, requested)
        tag = station["alliance"]
        wanted = len(station["targets"]) - len(_missed_victory_targets(run, station))
        mails = run["mail"].get(tag, {})
        pending_victory = "pending" in mails.values()
        if (all(entry["number"] is not None for entry in station["targets"])
                and sum(state == "claimed" for state in mails.values()) >= wanted):
            priority = None
            if normal_station:
                run["index"] += 1
                if run["index"] < len(run["route"]):
                    priority = _key_after_rally(run, station, mails)
                    if priority:
                        due, key_tag = priority
                        run["key_waiting"] = [fortress.format_stamp(due), key_tag]
            else:
                deferred.pop(tag)
            _archive_march_forecasts(run, tag, run.get("march_forecast", {}).pop(tag, None))
            watch = None
            waiting_on_list = False
            save()
            if priority:
                notify(f"[{key_tag}] [{tag}] 集结奖励已领齐，先返回等待 {due:%H:%M:%S} 的钥匙")
            continue

        checked_detail = None
        if pending_victory and run.get("current_alliance") not in (None, tag):
            raise RecoveryFailed(f"[{tag}] 胜利邮件领取仍待核对，请确认当前联盟")
        if (run.get("current_alliance") in (None, tag) and (not waiting_on_list or pending_victory)
                and (tag in run["occupied"] or watch is not None or pending_victory)):
            _, checked_detail = fortress.capture_reward(target, ocr)
        if active != tag and checked_detail is None and not pending_victory:
            upcoming_key = _key_during_admission(run, tag)
            if upcoming_key is None:
                _visit(target, ocr, stop_event, run, tag, save, notify, on_timeout, rate)
            else:
                cutoff, due, key_tag = upcoming_key
                join_by = cutoff - fortress.KEY_RETURN_LEAD
                try:
                    _visit(target, ocr, stop_event, run, tag, save, notify, notify, rate, due=join_by)
                except AllianceNotJoined as error:
                    now = datetime.now(fortress.SHANGHAI)
                    if now >= cutoff or not (error.can_return_for_key or now >= join_by):
                        raise
                    run["key_waiting"] = [fortress.format_stamp(due), key_tag]
                    save()
                    notify(f"[{tag}] 入盟尚未确认，先回 [{key_tag}] 等待 {due:%H:%M:%S} 的钥匙")
                    continue
            _member_to_root(target, ocr, stop_event, tag)
            victory_read_failed = False
            waiting_notice = False
        active = tag
        if tag in run["applications"] and tag not in run.setdefault("victory_since", {}):
            run["victory_since"][tag] = run["applications"][tag]["started_at"]
            save()
        if tag not in run["occupied"] and watch is None and not pending_victory:
            if any(entry["number"] is None for entry in station["targets"]):
                station = resolve_targets(target, ocr, stop_event, run, station, save, notify=notify)
                wanted = len(station["targets"]) - len(_missed_victory_targets(run, station))
                names = "、".join(f"{entry['kind']}{entry['number']}" for entry in station["targets"])
                notify(f"[{tag}] 已识别目标 {names}")
            def watch_march(occupied):
                return _watch_station_marches(target, ocr, stop_event, run, station, occupied,
                                                checked_keys, save, notify)

            if resume_marches and resume_marches[0] == tag:
                _, received_at = resume_marches
                resume_marches = None
                _close_known_overlay(target, ocr, stop_event)
                tolerance = timedelta(seconds=fortress.RECOVERY_SECONDS) + fortress.MARCH_TIME_TOLERANCE
                matched = {row["target"] for row in run.get("march_forecast", {}).get(tag, ())
                           if abs(fortress.parse_stamp(row["arrival"]) - received_at) <= tolerance}
                occupied = tuple((name[:2], int(name[2:])) for name in matched) if len(matched) == 1 else ()
                occupation = watch_march(occupied)
            else:
                notify(f"[{tag}] 核对堡垒报名，跟踪对应行军和胜利邮件")
                occupation = _occupation(target, ocr, stop_event, station, watch_march=watch_march, notify=notify)
            if not occupation:
                continue
            if isinstance(occupation, tuple):
                settlement, key_tag, march_at = occupation
                _key_visit(target, ocr, stop_event, run, key_tag, settlement, save, notify, on_timeout, rate,
                           march_at=march_at)
                active = None
                continue
            if isinstance(occupation, VictoryWatch):
                watch = occupation
                notify(f"[{tag}] 进入联盟邮件等待这一波胜利奖励")
            else:
                run["occupied"].append(tag)
                save()
        try:
            expected_stamp = None
            pair = run.get("paired_victory")
            if pair and pair["later"] == tag:
                if checked_detail and "stamps" not in pair:
                    _detail_back(target, ocr, stop_event)
                    checked_detail = None
                earlier_stamp, expected_stamp = _paired_victory_times(target, ocr, stop_event, run, pair, save)
                earlier = pair["earlier"]
                earlier_text = fortress.format_stamp(earlier_stamp)
                if run["mail"].get(earlier, {}).get(earlier_text) != "claimed":
                    prior = checked_detail if checked_detail and checked_detail.stamp == earlier_stamp else None
                    mail = claim_victory(target, ocr, stop_event, run, earlier, save, opened=prior,
                                         expected_stamp=earlier_stamp)
                    notify(f"[{earlier}] 已登记较早的胜利邮件 · {fortress.format_stamp(mail.stamp)}")
                    _detail_back(target, ocr, stop_event)
                    checked_detail = None
                elif checked_detail and checked_detail.stamp == earlier_stamp:
                    _detail_back(target, ocr, stop_event)
                    checked_detail = None
                if earlier in deferred:
                    deferred.pop(earlier)
                    save()
            mail = claim_victory(target, ocr, stop_event, run, tag, save, opened=checked_detail,
                                 expected_stamp=expected_stamp, arrival_windows=watch.arrival_windows if watch else ())
        except fortress.MailNotYetVisible as error:
            if pending_victory:
                raise RecoveryFailed(f"[{tag}] 未找到待核对的胜利邮件，已保留领取记录") from error
            victory_read_failed = False
            waiting_on_list = True
            if watch is not None and "claimed" in mails.values():
                key = _key_while_waiting_mail(target, ocr, stop_event, run, station, checked_keys,
                                              mail_key_checks, save, notify)
                if key is not None:
                    settlement, key_tag, march_at = key
                    _key_visit(target, ocr, stop_event, run, key_tag, settlement, save, notify, on_timeout, rate,
                               march_at=march_at)
                    active = None
                    watch = None
                    waiting_on_list = False
                    continue
            if watch is not None and datetime.now(fortress.SHANGHAI) >= watch.until:
                if not waiting_notice:
                    notify(f"[{tag}] 还有胜利邮件未到，继续停在联盟邮件页等待")
                    waiting_notice = True
            stop_event.wait(0.1)
            continue
        except fortress.MailClaimUnconfirmed as error:
            pending = {fortress.victory_stamp(stamp) for mails in run["mail"].values()
                       for stamp, state in mails.items() if state == "pending"}
            try:
                fortress._wait_alliance_page(
                    target, ocr, stop_event,
                    lambda im, ln: ((mail := fortress.read_mail(im, ln, ocr)) is not None
                                    and mail.stamp in pending and mail.claimed),
                    "胜利邮件仍未确认已领取")
            except fortress.PageNotVerified:
                raise RecoveryFailed(f"[{tag}] 胜利邮件纠错后仍无领取回执，流程已停止") from error
            continue
        except fortress.PageNotVerified as error:
            if victory_read_failed:
                raise RecoveryFailed(f"[{tag}] 无法核对胜利邮件页面，流程已停止 · {error}") from error
            victory_read_failed = True
            waiting_on_list = False
            _, _, lines = fortress._alliance_frame(target, ocr, stop_event)
            if fortress.reward_detail_titles(lines) - {fortress.CONTROL_MAIL}:
                _detail_back(target, ocr, stop_event)
            continue
        victory_read_failed = False
        notify(f"[{tag}] 已领取胜利邮件 · {fortress.format_stamp(mail.stamp)}")
        if sum(state == "claimed" for state in run["mail"][tag].values()) < wanted:
            _detail_back(target, ocr, stop_event)
            waiting_on_list = True
            if tag not in run["occupied"]:
                watch = remaining_victory_watch(watch, mail.stamp)
                if watch is None:
                    waiting_on_list = False
                    waiting_notice = False
                    resume_marches = (tag, mail.stamp)
                    notify(f"[{tag}] 这一波奖励已领取，返回联盟战争跟踪下一波")
    raise InterruptedError()
