"""Account-scoped fortress routes and conservative game-screen recognition."""
from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import Counter, deque
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from statistics import median
from threading import Event, Lock, Thread

import cv2
import numpy as np
from PIL import Image, ImageOps

from wjdr_backend import (
    IMAGE_MATCH_THRESHOLD,
    AdbError, CONFIG_DIR, _atomic_json_write, _serialized_account_write,
    content_viewport, map_content_point, resource_path,
)
from wjdr_bear import WIDTH as WAR_WIDTH, _detail_title_visible
from wjdr_fortress_ocr import embedded_text, matches_ui_label

SHANGHAI = timezone(timedelta(hours=8))
PROFILE_PATH = CONFIG_DIR / "fortress_routes.json"
HISTORY_KEY = "history"
REFERENCE = (673, 1196)
CLAIM_POINT = (336, 762)
SOLO_INTERVAL = timedelta(minutes=3)
KEY_MAIL_DELAY = timedelta(minutes=30)
KEY_MARCH_GAP = timedelta(seconds=20)
KEY_RETURN_LEAD = timedelta(seconds=25)
KEY_EXIT_PREPARATION = KEY_RETURN_LEAD + timedelta(seconds=25)
KEY_RALLY_PRIORITY = timedelta(minutes=5)
VICTORY_MAIL_LEAD = timedelta(seconds=15)
MARCH_TIME_TOLERANCE = timedelta(seconds=2)
APPLICATION_TIMEOUT = 180
RECOVERY_SECONDS = 5.0
APPLICATION_POLL = RECOVERY_SECONDS
RAPID_JOIN_INTERVAL = 0.1
RAPID_JOIN_DURATION = 300.0
RAPID_JOIN_FRAME_TTL = 0.28
FORTRESS_MAIL = {"堡垒争夺胜利", "要塞争夺胜利"}
CONTROL_MAIL = "成功控制堡垒"
STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
TARGET_LIMITS = {"堡垒": 12, "要塞": 4}
ALL_REGISTERED = "全部报名"
UNSPECIFIED_TACTIC = "按安排"
TARGET_CARD_LEFTS = (36, 226, 416)


def compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def fortress_reward_title(text: str) -> str | None:
    title = compact(text)
    if title in FORTRESS_MAIL:
        return title
    match = re.fullmatch(r"(堡垒|要塞)争夺[(\[【〔〖]?参与奖励[)\]】〕〗]?", title)
    return f"{match[1]}争夺(参与奖励)" if match else None


@dataclass(frozen=True)
class Target:
    kind: str
    number: int | None
    mode: str


@dataclass(frozen=True)
class Stop:
    alliance: str
    targets: tuple[Target, ...]


def parse_targets(text: str) -> tuple[Target, ...]:
    targets = []
    for piece in re.split(r"[,，、；;\n]+", text):
        value = compact(piece)
        automatic = re.fullmatch(r"(?:默认|全部报名)(单撞|撞|集结|按安排)?", value)
        if automatic:
            mode = automatic[1] or UNSPECIFIED_TACTIC
            targets.append(Target(ALL_REGISTERED, None, "单撞" if mode == "撞" else mode))
            continue
        sole = re.fullmatch(r"(?:唯一)?堡垒(单撞|撞|集结|按安排)?", value)
        if sole:
            targets.append(Target("堡垒", None, "单撞" if sole[1] == "撞" else sole[1] or UNSPECIFIED_TACTIC))
            continue
        match = re.fullmatch(r"(堡垒|要塞)([1-9][0-9]?)号?(单撞|撞|集结|按安排)?", value)
        if not match:
            raise ValueError("请选择全部报名，或填写目标，例如堡垒8、要塞4 集结")
        kind, number, mode = match.groups()
        if int(number) > TARGET_LIMITS[kind]:
            raise ValueError(f"{kind}编号范围为 1–{TARGET_LIMITS[kind]}")
        targets.append(Target(kind, int(number), "单撞" if mode == "撞" else mode or UNSPECIFIED_TACTIC))
    if len(targets) > 1 and any(target.kind == ALL_REGISTERED for target in targets):
        raise ValueError("全部报名适用于整站，请选择一种目标模式")
    if len({(target.kind, target.number) for target in targets}) != len(targets):
        raise ValueError("同一联盟的目标重复")
    return tuple(targets)


def target_text(kind: str, number: int | None, mode: str) -> str:
    if kind == ALL_REGISTERED:
        return kind if mode == UNSPECIFIED_TACTIC else f"{kind} {mode}"
    label = f"{kind}{number}" if number is not None else "唯一堡垒"
    if mode == UNSPECIFIED_TACTIC:
        return label
    return f"{label} {mode}"


def parse_route(rows: list[tuple[str, str]]) -> tuple[Stop, ...]:
    stops = []
    for name, targets in rows:
        tag = compact(name)
        if not re.fullmatch(r"[\w-]{1,16}", tag):
            raise ValueError("请为每站填写游戏卡片方括号里的联盟短标签")
        stops.append(Stop(tag, parse_targets(targets)))
    if not stops or len({stop.alliance for stop in stops}) != len(stops):
        raise ValueError("请填写路线，同一联盟的多个目标写在同一行")
    return tuple(stops)


def parse_stamp(text: str) -> datetime:
    text = unicodedata.normalize("NFKC", text).strip().lstrip("'’")
    text = re.sub(r"\s", "", text)
    match = re.fullmatch(r"([0-9]{4})[-–—一.·]([0-9]{2})[-–—一.·]([0-9]{2})([0-9]{2}):([0-9]{2}):([0-9]{2})", text)
    if not match:
        raise ValueError("发件时间无法完整读出")
    return datetime(*map(int, match.groups()), tzinfo=SHANGHAI)


def parse_cropped_mail_stamp(text: str) -> datetime:
    text = unicodedata.normalize("NFKC", text).strip()
    # Header OCR can replace either clock separator with whitespace.
    match = re.fullmatch(
        r"([0-9]{4}\s*[-–—一.·]\s*[0-9]{2}\s*[-–—一.·]\s*[0-9]{2})\s+"
        r"([0-9]{2})(?:\s*:\s*|\s+)([0-9]{2})(?:\s*:\s*|\s+)([0-9]{2})", text)
    if match:
        date, hour, minute, second = match.groups()
        text = f"{date} {hour}:{minute}:{second}"
    return parse_stamp(text)


def format_stamp(value: datetime) -> str:
    return value.astimezone(SHANGHAI).strftime(STAMP_FORMAT)


def victory_stamp(receipt: str) -> datetime:
    return parse_stamp(receipt.partition("#")[0])


def new_run(stops: tuple[Stop, ...], round_start: datetime) -> dict:
    return {
        "route": [{"alliance": stop.alliance, "targets": [asdict(target) for target in stop.targets]} for stop in stops],
        "round_start": format_stamp(round_start), "index": 0,
        "occupied": [], "mail": {}, "last_solo": None, "returned": {}, "keys": {}, "applications": {},
    }


def rally_join_tags(route: list[dict], tags) -> list[str]:
    if not isinstance(tags, (list, tuple)) or any(not isinstance(tag, str) for tag in tags):
        raise ValueError("单兵上车设置格式异常")
    eligible = {station["alliance"] for station in route
                if any(item["mode"] in {"集结", UNSPECIFIED_TACTIC} for item in station["targets"])}
    if len(set(tags)) != len(tags) or any(tag not in eligible for tag in tags):
        raise ValueError("只能给包含「集结」或「按安排」目标的站点启用单兵上车")
    return list(tags)


def run_from_schedule(previous: dict, job: dict) -> dict:
    stamp = datetime.fromtimestamp(job["run_at"], SHANGHAI)
    take_keys = job["fortress_take_keys"]
    if type(take_keys) is not bool:
        raise ValueError("预约的拿钥匙选项无效")
    try:
        route = parse_route([(station["alliance"], "，".join(target_text(**target) for target in station["targets"]))
                             for station in job["route"]])
    except (KeyError, TypeError) as exc:
        raise ValueError("预约的堡垒路线格式异常") from exc
    run = new_run(route, stamp)
    joins = rally_join_tags(run["route"], job.get("fortress_rally_joins", []))
    check_garrison = job.get("fortress_check_garrison", False)
    if type(check_garrison) is not bool:
        raise ValueError("预约的驻防核对选项无效")
    if run["route"] != job["route"] or previous["round_start"] > run["round_start"]:
        raise ValueError("预约路线无效或当前已保存更晚的路线")
    if previous["round_start"] == run["round_start"]:
        if (run["route"] != previous["route"] or take_keys != previous.get("take_keys", True)
                or joins != previous.get("rally_joins", [])
                or check_garrison != previous.get("check_garrison", False)):
            raise ValueError("本轮已保存的路线或选项与预约不同")
        return previous
    run["applications"] = {tag: record for tag, record in previous.get("applications", {}).items()
                           if record["state"] != "joined"}
    run["take_keys"] = take_keys
    if check_garrison:
        run["check_garrison"] = True
    if joins:
        run["rally_joins"] = joins
    if previous.get("key_time_accounts"):
        run["key_time_accounts"] = list(previous["key_time_accounts"])
    return run


def resolved_station(run: dict, station: dict) -> dict:
    detected = run.get("resolved_targets", {}).get(station["alliance"])
    requested = station["targets"]
    if requested[0]["kind"] == ALL_REGISTERED:
        if not isinstance(detected, list) or not detected:
            return station
        targets = [dict(kind=kind, number=number, mode=requested[0]["mode"]) for kind, number in detected]
        return dict(station, targets=targets, all_registered=True)
    if type(detected) is not int or all(target["number"] is not None for target in requested):
        return station
    targets = [dict(target, number=detected) if target["number"] is None else target for target in requested]
    if len({(target["kind"], target["number"]) for target in targets}) != len(targets):
        raise ValueError("自动识别的堡垒与本站指定目标重复")
    return dict(station, targets=targets)


def reference_key_times(run: dict) -> dict[str, str]:
    accounts = run.get("key_time_accounts", [])
    if not accounts:
        return {}
    profiles = _profiles(PROFILE_PATH)
    candidates = []
    for account in accounts:
        history = profiles.get(HISTORY_KEY, {}).get(account, [])
        same_round = next((record for record in (profiles.get(account), *reversed(history))
                           if record and record["round_start"] == run["round_start"] and record["route"] == run["route"]), None)
        if same_round is None:
            return {}
        candidates.append({tag: format_stamp(min(victory_stamp(stamp) for stamp, status in mails.items()
                                                 if status == "claimed"))
                           for tag, mails in same_round["mail"].items() if "claimed" in mails.values()})
    return {tag: min(record[tag] for record in candidates)
            for tag in candidates[0] if all(tag in record for record in candidates)}


def sync_key_reference(run: dict, alliance: str, peers) -> tuple[datetime, ...]:
    stations = [station for station in run["route"] if station["alliance"] == alliance]
    if len(stations) != 1 or not peers or any(
            peer["round_start"] != run["round_start"] or peer["route"] != run["route"] for peer in peers):
        raise ValueError("同步钥匙时间需要同一轮、同一路线的账号记录")
    counts = [Counter(victory_stamp(stamp) for stamp, state in peer["mail"].get(alliance, {}).items()
                      if state == "claimed") for peer in peers]
    complete = max(counts, key=lambda counter: sum(counter.values()))
    if not complete or any(counter - complete for counter in counts):
        raise ValueError(f"[{alliance}] 其他账号的胜利邮件时间需要核对")
    station = stations[0]
    registrations = run.get("resolved_targets", {})
    targets = None
    if any(target["number"] is None for target in station["targets"]):
        readings = [peer.get("resolved_targets", {}).get(alliance) for peer in peers]
        verified = [found for found in readings if found is not None]
        if not verified or any(found != verified[0] for found in verified):
            raise ValueError(f"[{alliance}] 其他账号的报名目标需要核对")
        local = registrations.get(alliance)
        if local is not None and local != verified[0]:
            raise ValueError(f"[{alliance}] 本账号的报名目标与参考记录不一致")
        targets = verified[0]
        candidate = {**run, "resolved_targets": {**registrations, alliance: targets}}
        station = resolved_station(candidate, station)
    if sum(complete.values()) > len(station["targets"]):
        raise ValueError(f"[{alliance}] 参考邮件数量超出报名数量，需要核对")
    if targets is not None:
        run.setdefault("resolved_targets", {})[alliance] = deepcopy(targets)
    run.setdefault("key_reference_victories", {})[alliance] = [format_stamp(stamp) for stamp in sorted(complete.elements())]
    return key_settlements(run, alliance)


def return_deadline(run: dict, alliance: str, reference: dict[str, str] | None = None) -> datetime | None:
    if has_garrison_schedule(run, alliance):
        pending = pending_key_settlements(run, alliance, reference)
        return min((garrison_key_time(run, alliance, due) or due for due in pending), default=None)
    reference = reference_key_times(run) if reference is None else reference
    shared = run.get("key_reference_victories", {}).get(alliance, ())
    if alliance in reference and not shared:
        due = parse_stamp(reference[alliance]) + KEY_MAIL_DELAY
        return garrison_key_time(run, alliance, due) or due
    stamps = [victory_stamp(stamp) for stamp in run["mail"].get(alliance, {})]
    stamps += [parse_stamp(stamp) for stamp in shared]
    if alliance in reference:
        stamps.append(parse_stamp(reference[alliance]))
    estimates = (stamp + KEY_MAIL_DELAY for stamp in stamps)
    return min((garrison_key_time(run, alliance, due) or due for due in estimates), default=None)


def has_garrison_schedule(run, alliance) -> bool:
    return bool(run.get("check_garrison") and alliance in run.get("garrison_schedule", {})
                and run.get("garrison_keys", {}).get(alliance))


def _key_settlement_counts(run, alliance):
    if has_garrison_schedule(run, alliance):
        return Counter(victory_stamp(slot) for slot in run["garrison_keys"][alliance])
    own = Counter(victory_stamp(stamp) + KEY_MAIL_DELAY
                  for stamp, state in run["mail"].get(alliance, {}).items() if state == "claimed")
    shared = Counter(parse_stamp(stamp) + KEY_MAIL_DELAY
                     for stamp in run.get("key_reference_victories", {}).get(alliance, ()))
    return own | shared


def key_settlements(run: dict, alliance: str, reference: dict[str, str] | None = None) -> tuple[datetime, ...]:
    """Combine verified local times and explicitly synchronized reference times."""
    counts = _key_settlement_counts(run, alliance)
    if counts:
        return tuple(sorted(counts))
    reference = reference_key_times(run) if reference is None else reference
    return (parse_stamp(reference[alliance]) + KEY_MAIL_DELAY,) if alliance in reference else ()


def pending_key_settlements(run: dict, alliance: str, reference: dict[str, str] | None = None) -> tuple[datetime, ...]:
    if any(alliance in run.get(field, {}) for field in ("keys", "key_unavailable", "key_skipped")):
        return ()
    finished = set(run.get("key_conflicts", {}).get(alliance, {}))
    settlements = key_settlements(run, alliance, reference)
    if len(settlements) > 1:
        expected = {format_stamp(due): count for due, count in _key_settlement_counts(run, alliance).items()}
        settled = Counter()
        for name, receipt in run.get("key_mail", {}).get(alliance, {}).items():
            if receipt["state"] != "claimed":
                continue
            checked = garrison_settlement_for_target(run, alliance, name) if has_garrison_schedule(run, alliance) else None
            slot = format_stamp(checked) if checked is not None else receipt.get("settlement", receipt["stamp"])
            settled[slot] += 1
        finished.update(stamp for stamp, count in settled.items() if stamp in expected and count >= expected[stamp])
    return tuple(due for due in settlements if format_stamp(due) not in finished)


def key_windows(run: dict) -> list[tuple[datetime, str]]:
    if not run.get("take_keys", True):
        return []
    reference = reference_key_times(run)
    tags = (run["mail"].keys() | reference.keys() | run.get("key_reference_victories", {}).keys()
            | run.get("garrison_schedule", {}).keys())
    windows = [(due, tag) for tag in tags for due in pending_key_settlements(run, tag, reference)]
    return sorted(windows, key=lambda item: (garrison_key_time(run, item[1], item[0]) or item[0], *item))


def key_return_by(run: dict, tag: str, settlement: datetime) -> datetime:
    checked = garrison_key_time(run, tag, settlement)
    if checked is not None:
        return checked
    # A linked account can have an earlier, confirmed clock for the first return.
    reference = reference_key_times(run)
    if tag in reference and settlement == key_settlements(run, tag, reference)[0]:
        return min(settlement, parse_stamp(reference[tag]) + KEY_MAIL_DELAY)
    return settlement


def garrison_key_time(run, tag, settlement, *, target=None):
    if not run.get("check_garrison", False):
        return None
    records = {info["target"]: parse_stamp(info["due"])
               for stamp, info in run.get("garrison_keys", {}).get(tag, {}).items()
               if victory_stamp(stamp) == settlement}
    if target is not None:
        return records.get(target)
    if not records:
        return None
    received = run.get("key_mail", {}).get(tag, {})
    claimed = {name for name, mail in received.items()
               if mail["state"] == "claimed"
               and (name in records or mail.get("settlement", mail["stamp"]) == format_stamp(settlement))}
    pending = [payout for name, payout in records.items() if name not in claimed]
    if len(records.keys() | claimed) < _key_settlement_counts(run, tag).get(settlement, 1):
        pending.append(settlement)
    return min(pending, default=None)


def garrison_settlement_for_target(run, tag, name):
    if run.get("check_garrison", False):
        return next((victory_stamp(stamp) for stamp, info in run.get("garrison_keys", {}).get(tag, {}).items()
                     if info["target"] == name), None)
    return None


def corresponding_settlement(settlements, sent):
    if sent is None or not settlements:
        return None
    closest = sorted((abs(due - sent), due) for due in settlements)
    if len(closest) > 1 and closest[0][0] == closest[1][0]:
        return None
    return closest[0][1]


def key_collection_status(run: dict, alliance: str, now: datetime) -> str:
    if alliance in run["keys"]:
        return "已领取"
    receipts = run.get("key_mail", {}).get(alliance, {})
    claimed = sum(receipt["state"] == "claimed" for receipt in receipts.values())
    conflicts = run.get("key_conflicts", {}).get(alliance, {})
    pending = pending_key_settlements(run, alliance)
    if conflicts and not pending:
        skipped = f"行军冲突跳过 {len(conflicts)} 封"
        return f"已领取 {claimed} 封 · {skipped}" if claimed else skipped
    if claimed:
        return f"部分领取（{claimed} 封）"
    if receipts:
        return "领取待核对"
    if alliance in run.get("key_skipped", {}):
        return "已跳过钥匙"
    if alliance in run.get("key_unavailable", {}):
        return "未检测到钥匙邮件 · 已转下站"
    if not run.get("take_keys", True):
        return "本轮关闭"
    due = pending[0] if pending else return_deadline(run, alliance)
    if due is None:
        return "待登记胜利邮件"
    arrival = run["returned"].get(alliance)
    if arrival:
        if parse_stamp(arrival) >= due:
            return "超时返回 · 无领取记录"
        return "已返回 · 等待结算" if now < due else "已返回 · 领取待核对"
    return "待返回" if now < due else "已过返回截止 · 无领取记录"


def return_queue(run: dict) -> list[tuple[datetime, str]]:
    """Return the first outstanding window per alliance for manual return."""
    first = {}
    for due, tag in key_windows(run):
        first.setdefault(tag, due)
    return [(due, tag) for tag, due in first.items()]


def record_mail(run: dict, alliance: str, stamp: datetime, status: str, now: datetime, *, receipt=None) -> None:
    if not parse_stamp(run["round_start"]) <= stamp <= now:
        raise ValueError("邮件发件时间超出本轮核对范围")
    if status not in {"pending", "claimed"}:
        raise ValueError("未知的领取状态")
    key = receipt or format_stamp(stamp)
    if victory_stamp(key) != stamp.replace(microsecond=0):
        raise ValueError("邮件发件时间与领取记录不一致")
    for tag, mails in run["mail"].items():
        if tag != alliance and any(victory_stamp(entry) == stamp for entry in mails):
            raise ValueError("同一发件时间已归入另一站，请人工核对")
    mails = run["mail"].setdefault(alliance, {})
    if status == "pending" and key in mails:
        raise ValueError("这封邮件已有领取记录，请检查游戏结果")
    mails[key] = status


def _profiles(path: Path) -> dict:
    if not path.exists():
        return {}
    profiles = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(profiles, dict):
        raise ValueError("堡垒路线存档格式异常")
    return profiles


def load_run(identity: str, path: Path = PROFILE_PATH) -> dict | None:
    return _profiles(path).get(identity)


def has_run_progress(run: dict) -> bool:
    if any(run.get(key) for key in ("scheduled_start", "index", "occupied", "mail", "last_solo",
                                    "returned", "keys", "resolved_targets", "march_forecast", "key_reference_victories",
                                    "rally_boardings")):
        return True
    round_start = parse_stamp(run["round_start"]).timestamp()
    return any(entry.get("started_at", 0) >= round_start
               for entry in run.get("applications", {}).values())


def load_history(identity: str, path: Path = PROFILE_PATH) -> list[dict]:
    profiles = _profiles(path)
    entries = list(profiles.get(HISTORY_KEY, {}).get(identity, []))
    active = profiles.get(identity)
    if (active and active["index"] >= len(active["route"]) and not active.get("deferred_victory")
            and active not in entries):
        entries.append(active)
    return sorted(reversed(entries), key=lambda run: run["round_start"], reverse=True)


def _append_history(profiles: dict, identity: str, run: dict) -> bool:
    entries = profiles.setdefault(HISTORY_KEY, {}).setdefault(identity, [])
    if run in entries:
        return False
    entries.append(run)
    return True


@_serialized_account_write
def archive_run(identity: str, run: dict, path: Path = PROFILE_PATH) -> None:
    if not identity.startswith("mumu:") or ":android:" not in identity:
        raise ValueError("请先绑定已核验的 MuMu 账号")
    profiles = _profiles(path)
    if _append_history(profiles, identity, run):
        _atomic_json_write(path, profiles)


@_serialized_account_write
def save_run(identity: str, expected: dict | None, run: dict, path: Path = PROFILE_PATH) -> None:
    if not identity.startswith("mumu:") or ":android:" not in identity:
        raise ValueError("请先绑定已核验的 MuMu 账号")
    profiles = _profiles(path)
    if profiles.get(identity) != expected:
        raise ValueError("另一窗口已更新此账号的路线，请重新加载")
    if expected and expected["round_start"] != run["round_start"] and has_run_progress(expected):
        _append_history(profiles, identity, expected)
    profiles[identity] = run
    _atomic_json_write(path, profiles)


def normalize_frame(frame: Image.Image) -> Image.Image:
    viewport = content_viewport(frame).box
    if viewport != (0, 0, *frame.size):
        frame = frame.crop(viewport)
    if frame.mode != "RGB":
        frame = frame.convert("RGB")
    return frame.resize(REFERENCE, Image.Resampling.LANCZOS)


def _text_in(lines: list[dict], box: tuple[int, int, int, int]) -> list[str]:
    x1, y1, x2, y2 = box
    return [
        compact(line["text"]) for line in lines if line.get("words")
        and x1 <= line["words"][0]["x"] < x2 and y1 <= line["words"][0]["y"] < y2
    ]


def is_game_root(lines: list[dict]) -> bool:
    return sum(text in _text_in(lines, (x1, 1148, x2, 1190)) for text, x1, x2 in (
        ("探险", 25, 90), ("背包", 245, 320), ("商店", 354, 425), ("联盟", 457, 530),
    )) >= 3


def game_root_picture(image) -> bool:
    controls = (
        ("root_explore", (25, 1106, 105, 1195)),
        ("root_backpack", (242, 1106, 325, 1195)),
        ("root_shop", (353, 1106, 435, 1195)),
        ("root_alliance", (452, 1106, 543, 1195)),
    )
    return sum(_picture_matches(image, name, box) for name, box in controls) >= 3


def with_game_navigation(image, lines, ocr):
    if is_game_root(lines):
        return lines
    left, top, right, bottom = 4, 1139, 662, 1194
    nav = image.crop((left, top, right, bottom)).resize((1316, 110), Image.Resampling.LANCZOS)
    local = []
    for line in ocr(nav):
        words = [{**word, "x": left + word["x"] / 2, "y": top + word["y"] / 2,
                  "width": word["width"] / 2, "height": word["height"] / 2} for word in line["words"]]
        local.append({**line, "words": words})
    return [*lines, *local] if is_game_root(local) else lines


def root_entry(image: Image.Image, lines: list[dict], entry: str) -> tuple[int, int] | None:
    if not (game_root_picture(image) or is_game_root(lines)):
        return None
    if entry == "activity":
        pixels = np.asarray(image.crop((608, 135, 637, 156)), dtype=np.int16)
        red, green, blue = pixels.transpose(2, 0, 1)
        green_check = ((green > 105) & (green - red > 37) & (green - blue > 29)).mean()
        white = ((pixels.min(axis=2) > 165) & (np.ptp(pixels, axis=2) < 50)).mean()
        return (621, 144) if 0.20 < green_check < 0.40 and white > 0.55 else None
    if entry == "mail":
        pixels = np.asarray(image.crop((595, 957, 645, 1005)), dtype=np.int16)
        red, green, blue = pixels.transpose(2, 0, 1)
        white = ((pixels.min(axis=2) > 165) & (np.ptp(pixels, axis=2) < 50)).mean()
        blue_frame = ((blue - red > 45) & (green - red > 22)).mean()
        return (620, 981) if 0.37 < white < 0.60 and 0.36 < blue_frame < 0.63 else None
    return None


def is_regular_activity(lines: list[dict]) -> bool:
    return any(matches_ui_label(text[-4:], "常规活动") for text in _text_in(lines, (0, 0, 210, 65)))


def regular_activity_picture(image) -> bool:
    return _picture_matches(image, "activity_title", (73, 5, 240, 64))


def is_alliance_relocation_prompt(lines: list[dict]) -> bool:
    details = "".join(_text_in(lines, (60, 838, 610, 946)))
    return (
        "迁城" in _text_in(lines, (280, 100, 419, 194))
        and "联盟总部" in details
        and ("距离过" in details or "请迁城至联盟总部" in details)
        and "迁城" in _text_in(lines, (265, 986, 410, 1051))
    )


def is_fortress_activity(lines: list[dict]) -> bool:
    return is_regular_activity(lines) and "堡垒争夺" in _text_in(lines, (470, 1120, 645, 1175))


def fortress_activity_picture(image) -> bool:
    return regular_activity_picture(image) and _picture_matches(image, "activity_entry", (523, 1057, 625, 1156))


@lru_cache(maxsize=1)
def _fortress_tab_image() -> np.ndarray | None:
    try:
        with Image.open(resource_path("assets/fortress_activity_tab.png")) as tile:
            return np.asarray(tile.convert("RGBA"))
    except OSError:
        return None


def fortress_tab_point(image: Image.Image, lines: list[dict]) -> tuple[int, int] | None:
    if not (regular_activity_picture(image) or is_regular_activity(lines)):
        return None
    if (asset := _fortress_tab_image()) is not None:
        left, top = 8, 93
        strip = np.asarray(image.crop((left, top, 657, 174)))
        # Unselected tabs put their name over the lower part of the icon.
        template = asset[:45]
        scores = cv2.matchTemplate(
            strip, np.ascontiguousarray(template[:, :, :3]), cv2.TM_SQDIFF_NORMED,
            mask=np.ascontiguousarray(template[:, :, 3]),
        )
        scores[~np.isfinite(scores)] = 1
        error, _, (x, y), _ = cv2.minMaxLoc(scores)
        if 1.0 - error >= IMAGE_MATCH_THRESHOLD:
            scores[:, max(0, x - template.shape[1] // 2):x + template.shape[1] // 2] = 1
            if float(scores.min()) - error >= 0.06:
                return left + x + template.shape[1] // 2, top + y + 33
    points = []
    for line in lines:
        if line.get("words") and compact(line["text"]) == "堡垒争夺":
            first, last = line["words"][0], line["words"][-1]
            if 138 <= first["y"] <= 165 and 25 < first["x"] < 565:
                points.append((round((first["x"] + last["x"] + last["width"]) / 2), 133))
    return points[0] if len(points) == 1 else None


def is_mail_list(lines: list[dict]) -> bool:
    title = any(text.endswith("邮件") for text in _text_in(lines, (0, 0, 120, 66)))
    tabs = set(_text_in(lines, (38, 75, 620, 140)))
    return title and len(tabs & {"战争", "联盟", "系统", "报告", "收藏"}) >= 3


def mail_list_picture(image) -> bool:
    if not _picture_matches(image, "mail_title", (68, 6, 176, 63)):
        return False
    tabs = (
        ("mail_war_tab", (38, 86, 128, 140)),
        ("mail_system_tab", (292, 86, 381, 140)),
        ("mail_report_tab", (418, 86, 508, 140)),
        ("mail_favorite_tab", (545, 86, 635, 140)),
    )
    return sum(_picture_matches(image, name, box) for name, box in tabs) >= 3


def alliance_war_entry_picture(image) -> bool:
    return _picture_matches(image, "alliance_war_entry", (47, 590, 314, 660))


def alliance_mail_selected(image: Image.Image, lines: list[dict]) -> bool:
    if not (mail_list_picture(image) or is_mail_list(lines)):
        return False
    tab = np.asarray(image.crop((154, 115, 177, 137)), dtype=np.int16)
    return bool((tab.min(axis=2) >= 183).mean() > 0.70)


def mail_row_stamp(image, lines, y: int, ocr=None) -> datetime | None:
    fields = _text_in(lines, (142, y + 48, 281, y + 81))
    if len(fields) == 1:
        try:
            return parse_stamp(fields[0])
        except ValueError:
            pass
    if image is not None and ocr is not None:
        crop = image.crop((151, y + 59, 414, y + 87)).resize((789, 84), Image.Resampling.LANCZOS)
        fields = ocr(crop)
        if len(fields) == 1:
            try:
                return parse_cropped_mail_stamp(fields[0]["text"])
            except ValueError:
                pass
    return None


def visible_reward_stamps(lines: list[dict], since: datetime, now: datetime, *, image=None, ocr=None) -> list[datetime]:
    dates = set()
    for line in lines:
        if not line.get("words") or compact(line["text"]) not in FORTRESS_MAIL:
            continue
        word = line["words"][0]
        y = word["y"]
        if not 140 < word["x"] < 215 or not 156 < y < 1070:
            continue
        stamp = mail_row_stamp(image, lines, round(y), ocr)
        if stamp is not None and since <= stamp <= now:
            dates.add(stamp)
    return sorted(dates)


@dataclass(frozen=True)
class RewardMail:
    stamp: datetime
    title: str
    claimed: bool
    claim_point: tuple[int, int] = CLAIM_POINT


def _mail_detail_stamp(image, lines, ocr):
    header = _text_in(lines, (360, 105, 640, 157))
    sent = None
    if len(header) == 1:
        try:
            sent = parse_stamp(header[0])
        except ValueError:
            pass
    if ocr is not None:
        stamp_crop = image.crop((386, 113, 639, 151))
        local = embedded_text(ocr, stamp_crop)
        local_stamp = None
        if local:
            try:
                local_stamp = parse_stamp(local)
            except ValueError:
                pass
            if local_stamp is not None and (sent is None or local_stamp == sent):
                return local_stamp
        pale_stamp = image.crop((384, 114, 640, 150)).convert("RGB")
        pixels = np.asarray(pale_stamp, dtype=np.int16)
        bright, dark = pixels.max(axis=2), pixels.min(axis=2)
        glyphs = (dark >= 215) & (bright - dark < 38)
        if 0.02 < glyphs.mean() < 0.45:
            mask = Image.fromarray(np.where(glyphs, 0, 255).astype(np.uint8)).convert("RGB")
            stencil = ImageOps.expand(mask.resize((1024, 144), Image.Resampling.LANCZOS), border=20, fill="white")
            try:
                filtered = parse_stamp(embedded_text(ocr, stencil) or "")
            except ValueError:
                pass
            else:
                if (sent is None or filtered == sent) and (local_stamp is None or filtered == local_stamp):
                    return filtered
        for scale, resample, border in ((3, Image.Resampling.LANCZOS, 0),
                                        (3, Image.Resampling.LANCZOS, 18),
                                        (4, Image.Resampling.NEAREST, 18)):
            enlarged = stamp_crop.resize((stamp_crop.width * scale, stamp_crop.height * scale), resample)
            if border:
                enlarged = ImageOps.expand(enlarged, border=border, fill=255)
            cropped_lines = ocr(enlarged)
            if len(cropped_lines) != 1:
                continue
            try:
                cropped = parse_cropped_mail_stamp(cropped_lines[0]["text"])
            except ValueError:
                continue
            return cropped if sent is None or cropped in {sent, local_stamp} else None
        if local_stamp is not None and local_stamp != sent:
            return None
    return sent


def reward_detail_titles(lines: list[dict]) -> set[str]:
    headings = _text_in(lines, (188, 248, 454, 301))
    titles = {title for text in headings if (title := fortress_reward_title(text))}
    if CONTROL_MAIL in headings:
        titles.add(CONTROL_MAIL)
    return titles


def read_mail(image: Image.Image, lines: list[dict], ocr=None) -> RewardMail | None:
    if not any(text.endswith("邮件") for text in _text_in(lines, (0, 0, 120, 66))):
        return None
    titles = reward_detail_titles(lines) - {CONTROL_MAIL}
    if len(titles) != 1:
        return None
    title = titles.pop()
    sent = _mail_detail_stamp(image, lines, ocr)
    if sent is None:
        return None
    button_rows = (CLAIM_POINT[1], 627) if title not in FORTRESS_MAIL else (CLAIM_POINT[1],)
    for y in button_rows:
        buttons = _text_in(lines, (260, y - 32, 430, y + 30))
        pixels = np.asarray(image.crop((232, y - 23, 438, y + 21)).convert("RGB"), dtype=np.int16)
        red, green, blue = pixels.transpose(2, 0, 1)
        claim_green = ((green > 130) & (green - red > 55) & (green - blue > 48)).mean()
        disabled_gray = ((abs(red - green) < 32) & (abs(blue - green) < 32) & (green < 155)).mean()
        if buttons == ["领取"] and claim_green > 0.62:
            return RewardMail(sent, title, False, (336, y))
        if buttons == ["已领取"] and disabled_gray > 0.62:
            return RewardMail(sent, title, True, (336, y))
    return None


@dataclass(frozen=True)
class ControlReward:
    target: str
    stamp: datetime
    claimed: bool
    point: tuple[int, int]


def _control_mail_target(text: str) -> str | None:
    matches = re.findall(r"(?<![0-9])([1-9][0-9]?)号(堡垒|要塞)", text)
    return f"{matches[0][1]}{matches[0][0]}" if len(matches) == 1 else None


def rally_war_page(image, lines, tab="集结") -> bool:
    if not isinstance(image, Image.Image):
        return False
    tabs = (("集结", 75, 160), ("单人", 285, 376), ("活动", 495, 598))
    visible = sum(label in _text_in(lines, (left, 90, right, 149)) for label, left, right in tabs)
    selected = 0 if tab == "集结" else 1
    palette = [image.getpixel((x, 115)) for x in (48, 270, 475)]
    red, green, blue = palette[selected]
    if not (red > 185 and green > 205 and blue > 215):
        return False
    tabs_visible = visible >= 2 or all(
        red < 172 and green - red > 30 and blue - green > 22
        for index, (red, green, blue) in enumerate(palette) if index != selected
    )
    return tabs_visible and _detail_title_visible(image.resize((WAR_WIDTH, round(WAR_WIDTH * 1196 / 673))))


def solo_war_badge_visible(image) -> bool:
    badge = np.asarray(image.crop((406, 80, 437, 113)), dtype=np.int16)
    red, green, blue = badge.transpose(2, 0, 1)
    return np.count_nonzero((red > 150) & (red - green > 75) & (red - blue > 60)) >= 24


def solo_war_empty(lines) -> bool:
    return "当前暂无战事" in _text_in(lines, (210, 515, 460, 680))



def _march_seconds(texts, phase="行军中"):
    # OCR can split the status and clock into two lines on the same card.
    text = "".join(compact(part) for part in texts)
    clocks = re.findall(rf"{phase}:?([0-9]{{1,2}}):([0-5][0-9]):([0-5][0-9])(?![0-9:])", text)
    if len(clocks) != 1:
        return None
    hours, minutes, seconds = map(int, clocks[0])
    return hours * 3600 + minutes * 60 + seconds


def _verified_march_seconds(image, box, lines, ocr, phase="行军中"):
    timer = _march_seconds(lines, phase)
    crop = image.crop(box)
    local = embedded_text(ocr, crop)
    if local:
        alternate = _march_seconds([local], phase)
        if alternate is not None:
            return alternate if timer is None or alternate == timer else None
    if timer is not None:
        return timer
    enlarged = crop.resize((crop.width * 2, crop.height * 2))
    return _march_seconds([item["text"] for item in ocr(enlarged)], phase)


def _solo_fortress_marches(image, lines, ocr):
    marches = []
    for line in lines:
        word = (line.get("words") or [None])[0]
        if not word or not (504 <= word["x"] < 642 and 164 < word["y"] < 1110):
            continue
        name = _control_mail_target(compact(line["text"]))
        if name is None or not 1 <= int(name[2:]) <= TARGET_LIMITS[name[:2]]:
            continue
        center = (210, round(word["y"]) - 15, 470, round(word["y"]) + 28)
        contents = _text_in(lines, center)
        seconds = _verified_march_seconds(image, center, ["".join(contents)], ocr)
        if seconds:
            marches.append((name, seconds))
    return tuple(sorted(marches))


def fortress_marches(image, lines, ocr, *, tab="集结", phase="行军中") -> tuple[tuple[str, int], ...] | None:
    """Read named fortress and stronghold marches on the verified rally page."""
    if not rally_war_page(image, lines, tab):
        return None
    if tab == "单人":
        return _solo_fortress_marches(image, lines, ocr)
    readings = _fortress_rally_readings(image, lines, ocr, phase)
    return tuple(sorted((name, seconds) for name, seconds, _, _ in readings)) if readings is not None else None


def _fortress_rally_readings(image, lines, ocr, phase):
    header_lines = []
    for line in lines:
        word = (line.get("words") or [None])[0]
        if not word or not 164 <= word["y"] < 1058:
            continue
        text = compact(line["text"])
        left = 30 <= word["x"] <= 166 and text in {"集结", "进攻", "攻击"}
        right = 385 <= word["x"] <= 605 and text.startswith(("行军中", "集结中"))
        if left or right:
            header_lines.append(round(word["y"]))
    headers = []
    for y in sorted(header_lines):
        if not headers or y - headers[-1] > 22:
            headers.append(y)

    marches = []
    incomplete = False
    for y, bottom in zip(headers, (*headers[1:], 1058)):
        names = _text_in(lines, (36, y + 199, 190, min(bottom, y + 315)))
        names += _text_in(lines, (223, y + 186, 432, min(bottom, y + 256)))
        labels = {f"{kind}{number}" for name in names
                  if (match := re.fullmatch(r"[@的]*([1-9][0-9]?)号(堡垒|要塞)", name))
                  for number, kind in (match.groups(),) if int(number) <= TARGET_LIMITS[kind]}
        if not labels:
            if not names and y + 300 > 1058:
                incomplete = True
            continue
        if len(labels) != 1:
            incomplete = True
            continue
        timer_box = (385, max(162, y - 15), 646, y + 33)
        timer_texts = _text_in(lines, timer_box)
        other_phase = "行军中" if phase == "集结中" else "集结中"
        if any(text.startswith(other_phase) for text in timer_texts):
            continue

        seconds = _verified_march_seconds(image, timer_box, timer_texts, ocr, phase)
        if seconds is None:
            incomplete = True
            continue
        if seconds:
            marches.append((labels.pop(), seconds, y, bottom))
    return tuple(marches) if marches or not incomplete else None


def control_gift_visible(image: Image.Image, title_y: int) -> bool:
    gift = np.asarray(image.crop((585, title_y + 28, 640, title_y + 93)), dtype=np.int16)
    red, green, blue = gift.transpose(2, 0, 1)
    return bool(((red > 135) & (blue > 100) & (red - green > 45) & (blue - green > 35)).mean() > .055)


def control_reward_banner_visible(image: Image.Image) -> bool:
    if not isinstance(image, Image.Image):
        return False

    def gold_fraction(box):
        rgb = np.asarray(image.crop(box).convert("RGB"), dtype=np.int16)
        red, green, blue = rgb.transpose(2, 0, 1)
        return ((red >= 135) & (green >= 65) & (red - green >= 18)
                & (green - blue >= 24) & (red - blue >= 58)).mean()

    # The notification colors the blue left rail for a full band of rows.
    return (gold_fraction((2, 208, 22, 384)) >= 0.82
            and gold_fraction((2, 430, 22, 465)) <= 0.15)


def victory_banner_top_row_visible(image: Image.Image) -> bool:
    if not control_reward_banner_visible(image):
        return False
    red, green, blue = np.asarray(image.crop((620, 155, 665, 191)), dtype=np.int16).transpose(2, 0, 1)
    if np.count_nonzero((red >= 170) & (red - green >= 92) & (red - blue >= 84)) < 40:
        return False
    red, green, blue = np.asarray(image.crop((584, 198, 660, 290)), dtype=np.int16).transpose(2, 0, 1)
    gift = (red > 135) & (blue > 100) & (red - green > 45) & (blue - green > 35)
    return np.count_nonzero(gift) >= 30 and np.count_nonzero(gift.sum(axis=0)) >= 4


def read_control_reward(image, lines, ocr=None) -> ControlReward | None:
    if not any(text.endswith("邮件") for text in _text_in(lines, (0, 0, 120, 66))):
        return None
    if _text_in(lines, (200, 248, 454, 301)) != [CONTROL_MAIL]:
        return None
    target = _control_mail_target("".join(_text_in(lines, (32, 310, 641, 389))))
    if target is None:
        return None
    stamp = _mail_detail_stamp(image, lines, ocr)
    if stamp is None:
        return None
    actions = []
    for line in lines:
        word = (line.get("words") or [None])[0]
        text = compact(line["text"])
        if word and 258 <= word["x"] <= 410 and 520 <= word["y"] <= 785 and text in {"领取", "已领取"}:
            actions.append((text, round(word["y"])))
    if len(actions) != 1:
        return None
    button, y = actions[0]
    r, g, b = np.asarray(image.crop((223, y - 9, 439, y + 34)), dtype=np.int16).transpose(2, 0, 1)
    if button == "领取" and ((g > 130) & (g - r > 55) & (g - b > 48)).mean() > .62:
        return ControlReward(target, stamp, False, (336, y + 14))
    if button == "已领取" and ((abs(r - g) < 32) & (abs(b - g) < 32) & (g < 155)).mean() > .62:
        return ControlReward(target, stamp, True, (336, y + 14))
    return None


@lru_cache(maxsize=1)
def _target_art() -> dict[str, np.ndarray]:
    with Image.open(resource_path("assets/fortress_target_art.png")) as image:
        return {
            "堡垒": np.asarray(image.crop((0, 0, 112, 97)).convert("RGB")),
            "要塞": np.asarray(image.crop((0, 97, 112, 194)).convert("RGB")),
        }


def _target_kind(image: Image.Image, left: int) -> str | None:
    card = np.asarray(image.crop((left + 34, 868, left + 146, 965)))
    scores = sorted((
        (float(cv2.matchTemplate(card, artwork, cv2.TM_CCOEFF_NORMED)[0, 0]), kind)
        for kind, artwork in _target_art().items()
    ), reverse=True)
    score, kind = scores[0]
    return kind if score >= IMAGE_MATCH_THRESHOLD and score - scores[1][0] > 0.13 else None


def _target_number(white, ocr) -> int | None:
    digit = Image.fromarray(np.where(white, 0, 255).astype(np.uint8))
    zoom = digit.resize((digit.width * 5, digit.height * 5))
    read = compact("".join(line["text"] for line in ocr(ImageOps.expand(zoom, border=20, fill=255), "en-US")))
    if re.fullmatch(r"[1-9][0-9]?", read):
        return int(read)
    # WinRT skips isolated digits on several live cards. Three identical tiles
    # allow a number only when all three readings agree.
    zoom = digit.resize((digit.width * 3, digit.height * 3), Image.Resampling.LANCZOS)
    repeated = Image.new("L", (zoom.width * 3 + 20, zoom.height + 20), 255)
    for index in range(3):
        repeated.paste(zoom, (10 + index * zoom.width, 10))
    read = compact("".join(line["text"] for line in ocr(repeated, "en-US")))
    matched = re.fullmatch(r"([1-9][0-9]?)\1\1", read)
    if matched:
        return int(matched[1])
    ys, xs = np.where(white)
    if not ys.size:
        return None
    glyph = white[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    height, width = glyph.shape
    # The outlined in-game 1 has a short cap and a straight, right-aligned stem.
    if (13 <= height <= 16 and 5 <= width <= 7
            and glyph[:3, :width - 3].any()
            and not glyph[3:, :width - 4].any()
            and glyph[3:, -3:].all()):
        return 1
    read = _read_repeated_glyphs(glyph, ocr)
    matched = re.fullmatch(r"([1-9][0-9]?)\1\1", read)
    if matched:
        return int(matched[1])
    read = _read_repeated_glyphs(glyph, ocr, scale=4, resample=Image.Resampling.NEAREST, language="zh-CN")
    matched = re.fullmatch(r"([1-9][0-9]?)\1\1", read)
    return int(matched[1]) if matched else None


def _read_repeated_glyphs(glyph, ocr, *, scale=3, resample=Image.Resampling.LANCZOS, language="en-US") -> str:
    ys, xs = np.where(glyph)
    if not ys.size:
        return ""
    tight = glyph[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    cropped = Image.fromarray(np.where(tight, 0, 255).astype(np.uint8))
    zoom = cropped.resize((cropped.width * scale, cropped.height * scale), resample)
    repeated = Image.new("L", (zoom.width * 3 + 50, zoom.height + 40), 255)
    for index in range(3):
        repeated.paste(zoom, (20 + index * (zoom.width + 5), 20))
    return compact("".join(line["text"] for line in ocr(repeated, language)))


def _card_number_mask(image, left):
    number = np.asarray(image.crop((left + 8, 839, left + 34, 863)), dtype=np.int16)
    return (number.min(axis=2) > 170) & (np.ptp(number, axis=2) < 39)


def read_unique_fortress(image, lines, ocr) -> int | None:
    """Resolve a number only when the visible cards establish a single fortress."""
    if not is_fortress_activity(lines):
        return None
    forts = []
    for left in TARGET_CARD_LEFTS:
        white = _card_number_mask(image, left)
        kind = _target_kind(image, left)
        if kind is None:
            if white.sum() >= 10:
                return None
            continue
        if kind == "堡垒":
            forts.append(white)
    return _target_number(forts[0], ocr) if len(forts) == 1 and forts[0].sum() >= 10 else None


def read_registered_count(image, lines, ocr) -> int | None:
    if not (fortress_activity_picture(image) or is_fortress_activity(lines)):
        return None
    box = (277, 782, 397, 814)
    labels = _text_in(lines, box)
    count = _registered_count(labels)
    if count is None:
        local = embedded_text(ocr, image.crop(box))
        count = _registered_count([local]) if local else None
    if count is None:
        crop = np.asarray(image.crop(box), dtype=np.int16)
        for threshold in (130, 125, 120):
            mask = (crop.min(axis=2) > threshold) & (np.ptp(crop, axis=2) < 44)
            glyphs = Image.fromarray(np.where(mask, 0, 255).astype(np.uint8))
            enlarged = glyphs.resize((glyphs.width * 4, glyphs.height * 4))
            labels = [line["text"] for line in ocr(ImageOps.expand(enlarged, border=20, fill=255))]
            count = _registered_count(labels)
            if count is not None:
                break
    return count


def read_registered_targets(image, lines, ocr) -> tuple[tuple[str, int], ...] | None:
    count = read_registered_count(image, lines, ocr)
    if count is None or not 1 <= count <= len(TARGET_CARD_LEFTS):
        return None
    targets = []
    for index, left in enumerate(TARGET_CARD_LEFTS):
        kind = _target_kind(image, left)
        white = _card_number_mask(image, left)
        if index >= count:
            if kind is not None or white.sum() >= 10:
                return None
            continue
        if kind is None or white.sum() < 10:
            return None
        number = _target_number(white, ocr)
        if number is None or not 1 <= number <= TARGET_LIMITS[kind] or (kind, number) in targets:
            return None
        targets.append((kind, number))
    return tuple(targets)


def explicit_overflow_matches(image, lines, ocr, required) -> bool:
    # The fourth card is clipped, but its number is still visible at the right edge.
    count = len(TARGET_CARD_LEFTS) + 1
    if len(required) != count or read_registered_count(image, lines, ocr) != count:
        return False
    visible = set()
    for left in TARGET_CARD_LEFTS:
        kind = _target_kind(image, left)
        digits = _card_number_mask(image, left)
        if kind is None or digits.sum() < 10:
            return False
        visible.add((kind, _target_number(digits, ocr)))
    if len(visible) != count - 1 or not visible < required:
        return False
    _, expected_number = next(iter(required - visible))
    digits = _card_number_mask(image, 606)
    return digits.sum() >= 10 and _target_number(digits, ocr) == expected_number


def _registered_count(labels: list[str]) -> int | None:
    for text in labels:
        match = re.fullmatch(r"已[报報]名([0-9]+)[/／]([0-9]+)", compact(text))
        if match:
            count, capacity = map(int, match.groups())
            if count <= capacity:
                return count
    return None


def _card_is_occupied(image: Image.Image, left: int) -> bool:
    label = image.crop((left + 16, 979, left + 168, 1037))
    red, green, blue = np.asarray(label, dtype=np.int16).transpose(2, 0, 1)
    blue_text = (blue > 145) & (green - red > 46) & (blue - green > 34)
    return bool(blue_text.sum() >= 45 and np.count_nonzero(blue_text.sum(axis=0) >= 2) >= 6
                and np.count_nonzero(blue_text.sum(axis=1) >= 3) >= 4)


def _visible_registration_cards(image: Image.Image, ocr):
    # Match the artwork across the carousel. Only use cards whose number,
    # artwork and status all fit inside the clipped viewport.
    first, last = 25, 640
    strip = np.asarray(image.crop((first + 34, 868, last - 32, 965)))
    scores = {kind: cv2.matchTemplate(strip, art, cv2.TM_CCOEFF_NORMED)[0]
              for kind, art in _target_art().items()}
    cards = []
    for kind, matches in scores.items():
        other = scores["要塞" if kind == "堡垒" else "堡垒"]
        peaks = np.flatnonzero((matches >= IMAGE_MATCH_THRESHOLD) & (matches - other > .13))
        while peaks.size:
            peak = int(peaks[np.argmax(matches[peaks])])
            left = first + peak
            peaks = peaks[np.abs(peaks - peak) > 32]
            white = _card_number_mask(image, left)
            number = _target_number(white, ocr) if white.sum() >= 10 else None
            if number is not None and 1 <= number <= TARGET_LIMITS[kind]:
                cards.append((left, (kind, number), _card_is_occupied(image, left)))
    if len({key for _, key, _ in cards}) != len(cards):
        return ()
    return tuple(sorted(cards))


def scan_registration_carousel(target, ocr, stop_event, count: int, *, notify=None):
    """Read a wide registration list with same-page confirmation after every swipe."""
    if not len(TARGET_CARD_LEFTS) < count <= 5:
        raise ValueError("报名卡片数量超出可扫描范围")

    def read_view(image, lines):
        if read_registered_count(image, lines, ocr) == count:
            return _visible_registration_cards(image, ocr)
        return None

    frame, view = _wait_alliance_page(target, ocr, stop_event, read_view, "未确认报名卡片及数量")
    observed = {}
    for start, end in ((139, 304), (537, 372)):
        for _ in range(count - len(TARGET_CARD_LEFTS) + 2):
            for _, key, occupied in view:
                if key in observed and observed[key] != occupied:
                    raise PageNotVerified("滑动时据点占领状态发生变化")
                observed[key] = occupied
            if len(observed) == count:
                return tuple(sorted(observed)), {key for key, occupied in observed.items() if occupied}
            if len(observed) > count:
                raise PageNotVerified("识别出的报名据点超过页面数量")
            if stop_event.is_set() or not target.foreground_is_game():
                raise InterruptedError()
            a = map_content_point((start, 915), REFERENCE, frame)
            b = map_content_point((end, 915), REFERENCE, frame)
            if notify:
                direction = "从左往右" if start < end else "向右未收齐，从右往左"
                notify(f"堡垒报名卡片 · {direction}滑动")
            target.shell(["input", "swipe", *map(str, (*a, *b, 470))], timeout=5)
            if stop_event.wait(.32):
                raise InterruptedError()
            frame, fresh = _wait_alliance_page(target, ocr, stop_event, read_view, "滑动后未确认报名卡片")
            if fresh == view:
                break
            view = fresh
    raise PageNotVerified(f"左右滑动后仅核对到 {len(observed)}/{count} 张报名卡片")


def read_occupation(image: Image.Image, lines: list[dict], ocr) -> set[tuple[str, int]] | None:
    """Identify target cards that show the current alliance's blue occupation color."""
    if not (fortress_activity_picture(image) or is_fortress_activity(lines)):
        return None
    occupied = set()
    for left in TARGET_CARD_LEFTS:
        white = _card_number_mask(image, left)
        if white.sum() < 10:
            continue
        if not _card_is_occupied(image, left):
            continue
        kind = _target_kind(image, left)
        if not kind:
            continue
        number_value = _target_number(white, ocr)
        if number_value is not None:
            key = (kind, number_value)
            if key in occupied:
                return None
            occupied.add(key)
    return occupied


def read_alliance(lines: list[dict]) -> str | None:
    if "联盟" not in _text_in(lines, (70, 0, 170, 60)):
        return None
    tags = _text_in(lines, (230, 84, 420, 139))
    labels = _text_in(lines, (245, 145, 378, 280))
    if len(tags) != 1 or sum(any(label.endswith(field) for label in labels)
                             for field in ("盟主:", "实力:", "排名:", "成员:")) < 3:
        return None
    match = re.match(r"\[([\w-]{1,16})\]", tags[0])
    return match.group(1) if match else None


def alliance_exit_point(lines: list[dict]) -> tuple[int, int] | None:
    title = "管理" in _text_in(lines, (70, 0, 170, 60))
    merged_title = ("令管理" in _text_in(lines, (0, 0, 55, 40))
                    and "联盟关系" in _text_in(lines, (435, 245, 590, 305)))
    if not (title or merged_title):
        return None
    original_list = "联盟列表" in _text_in(lines, (435, 130, 590, 187))
    relocated_list = any(text.endswith("盟列表") for text in _text_in(lines, (130, 252, 285, 550)))
    if not (original_list or relocated_list):
        return None
    locations = (
        ((435, 370, 590, 430), (510, 402)),
        ((130, 488, 290, 545), (179, 520)),
        ((130, 725, 290, 781), (179, 757)),
    )
    visible = [point for box, point in locations if "退出联盟" in _text_in(lines, box)]
    return visible[0] if len(visible) == 1 else None


@lru_cache(maxsize=16)
def _fortress_ui_template(name):
    try:
        with Image.open(resource_path(f"assets/fortress_{name}.png")) as image:
            return np.asarray(image.convert("L"))
    except OSError:
        return None


def _match_fortress_ui_template(image, box, template):
    region = np.asarray(image.crop(box).convert("L"))
    scores = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(scores)
    return (box[0] + x, box[1] + y) if score >= IMAGE_MATCH_THRESHOLD else None


def _picture_matches(image, name, box):
    if not isinstance(image, Image.Image):
        return False
    template = _fortress_ui_template(name)
    if template is None:
        return False
    match = _match_fortress_ui_template(image, box, template)
    if match is None:
        return False
    x, y = match
    height, width = template.shape
    pixels = np.asarray(image.crop((x, y, x + width, y + height)).convert("L"))
    # A dimmed background can have the same normalized correlation as the foreground.
    bright = template >= 190
    return bool((pixels[bright] >= template[bright] - 32).mean() >= 0.72)


def _orange_button_visible(image, box):
    red, green, blue = np.asarray(image.crop(box).convert("RGB"), dtype=np.int16).transpose(2, 0, 1)
    return ((red >= 220) & (red - green >= 65) & (green - blue >= 35)).mean() >= 0.45


def _visible_alliance_exit_button(image, box, template):
    position = _match_fortress_ui_template(image, box, template)
    if position is None:
        return False
    x, y = position
    height, width = template.shape
    # An overlay may dim the original button without breaking its grayscale match.
    return _orange_button_visible(image, (x, y, x + width, y + height))


def alliance_exit_in_frame(image: Image.Image) -> tuple[int, int] | None:
    if not _picture_matches(image, "alliance_management_title", (66, 5, 178, 68)):
        return None
    button = _fortress_ui_template("alliance_exit_button")
    if button is None:
        return None
    # The management menu can add rows for alliance roles and move the exit to the left.
    regions = (
        ((347, 355, 583, 448), (510, 402)),
        ((37, 475, 273, 567), (179, 520)),
        ((37, 712, 273, 804), (179, 757)),
    )
    matches = [point for box, point in regions if _visible_alliance_exit_button(image, box, button)]
    return matches[0] if len(matches) == 1 else None


def _alliance_exit_from_text(image, lines):
    point = alliance_exit_point(lines)
    if point is not None:
        x, y = point
        if _orange_button_visible(image, (x - 46, y - 23, x + 46, y + 23)):
            return point
    return None


def is_alliance_settings(lines: list[dict]) -> bool:
    return alliance_exit_point(lines) is not None


def is_empty_alliance_management(image, lines) -> bool:
    if not isinstance(image, Image.Image) or not any(
            text in {"管理", "令管理"} for text in _text_in(lines, (0, 0, 151, 65))):
        return False
    body = np.asarray(image.crop((35, 354, 637, 899)), dtype=np.int16)
    if (np.abs(body - (13, 69, 125)).max(axis=2) <= 5).mean() < .99:
        return False
    arrow = np.asarray(image.crop((9, 8, 71, 68)), dtype=np.int16)
    light_blue = (arrow.min(axis=2) > 135) & (arrow[:, :, 2] - arrow[:, :, 0] > 7)
    return bool(.20 < light_blue.mean() < .55)


def alliance_exit_countdown(lines: list[dict]) -> int | None:
    if not (
        "退出联盟" in _text_in(lines, (250, 386, 450, 471))
        and any("失去联盟所有科技加成" in text for text in _text_in(lines, (137, 483, 595, 563)))
        and "取消" in _text_in(lines, (145, 688, 275, 756))
    ):
        return None
    buttons = _text_in(lines, (410, 688, 565, 756))
    if buttons == ["确定"]:
        return 0
    if len(buttons) == 1 and (clock := re.fullmatch(r"确定\(([1-9][0-9]?)\)", buttons[0])):
        seconds = int(clock[1])
        return seconds if seconds <= 30 else None
    return None



def can_confirm_alliance_exit(lines: list[dict]) -> bool:
    return alliance_exit_countdown(lines) == 0


def can_confirm_inactive_alliance_join(lines: list[dict]) -> bool:
    body = _text_in(lines, (138, 500, 599, 631))
    return (
        "温馨提示" in _text_in(lines, (250, 386, 450, 471))
        and any("该联盟盟主处于非活跃状态" in line for line in body)
        and any(line.startswith("是否继续加入该联盟") for line in body)
        and "取消" in _text_in(lines, (145, 688, 275, 756))
        and "确定" in _text_in(lines, (410, 688, 565, 756))
    )


def is_inactive_alliance_leave_warning(lines: list[dict]) -> bool:
    return (
        "温馨提示" in _text_in(lines, (250, 380, 450, 451))
        and any(line.startswith("当前联盟的盟主暂时处于非活跃") for line in _text_in(lines, (138, 493, 599, 555)))
        and "该联盟不再提示" in _text_in(lines, (255, 646, 488, 698))
        and "取消" in _text_in(lines, (145, 709, 275, 769))
        and "退出联盟" in _text_in(lines, (395, 709, 565, 769))
    )


def is_join_recommendation(lines: list[dict]) -> bool:
    return (
        "温馨提示" in _text_in(lines, (253, 167, 421, 218))
        and any("盟主最近不太活跃" in text for text in _text_in(lines, (45, 249, 628, 326)))
        and any("将加入以上推荐联盟" in text for text in _text_in(lines, (130, 854, 565, 924)))
        and "加入" in _text_in(lines, (280, 934, 400, 985))
    )


def is_member_announcement(lines):
    return (any(matches_ui_label(text, "联盟公告") for text in _text_in(lines, (243, 250, 455, 313)))
            and "仅限联盟成员阅读" in _text_in(lines, (33, 319, 255, 369)))


def is_member_announcement_editor(lines):
    return (any(matches_ui_label(text, "联盟公告") for text in _text_in(lines, (240, 106, 464, 188)))
            and "仅限联盟成员阅读" in _text_in(lines, (31, 258, 254, 321))
            and "即时发布" in _text_in(lines, (112, 195, 275, 253))
            and "预约发布" in _text_in(lines, (407, 195, 575, 253)))


def is_alliance_chat(lines):
    return (any(text.endswith("聊天") for text in _text_in(lines, (0, 0, 125, 70)))
            and "联盟" in _text_in(lines, (250, 75, 435, 145))
            and any(text.startswith("[联盟]点击输入") for text in _text_in(lines, (15, 1110, 250, 1160))))


def _join_button_under_notice(banner):
    rgb = np.asarray(banner.resize((672, 94), Image.Resampling.BILINEAR).convert("RGB"), dtype=np.int16)
    light = (rgb.min(axis=2) > 155) & (np.ptp(rgb, axis=2) < 80)
    rules = np.flatnonzero((light[:, :15].mean(axis=1) > .65)
                           & (light[:, -15:].mean(axis=1) > .65) & (light.mean(axis=1) > .75))
    if not any(35 <= right - left <= 64 for left in rules for right in rules):
        return False
    # A transient notice tints the button and the adjacent row at the same opacity.
    hue = rgb[:, :, 1] - rgb[:, :, 0]
    contrast = np.median(hue[:, 495:519], axis=1) - np.median(hue[:, 444:471], axis=1)
    return bool((contrast[27:59] > 26).mean() > .72)


def is_unaffiliated_alliance_page(lines: list[dict]) -> bool:
    return (
        "联盟" in _text_in(lines, (65, 2, 187, 65))
        and "建立联盟" in _text_in(lines, (51, 85, 211, 150))
        and "邀请/申请" in _text_in(lines, (471, 85, 648, 150))
    )


def is_unaffiliated_in_frame(image, lines, ocr) -> bool:
    if is_unaffiliated_alliance_page(lines):
        return True
    if ("联盟" not in _text_in(lines, (65, 2, 187, 65))
            or "建立联盟" not in _text_in(lines, (51, 85, 211, 150))
            or "加入联盟" not in _text_in(lines, (260, 85, 411, 150))):
        return False
    entry = image.crop((465, 88, 653, 150)).resize((376, 124), Image.Resampling.LANCZOS)
    return [compact(item["text"]) for item in ocr(entry)] == ["邀请/申请"]


def search_tag_in_frame(image, lines, ocr) -> str | None:
    query = alliance_search_field(lines)
    if query is not None:
        return query
    if not is_unaffiliated_in_frame(image, lines, ocr):
        return None
    field = image.crop((36, 171, 300, 232)).resize((1056, 244), Image.Resampling.LANCZOS)
    values = [compact(item["text"]).upper() for item in ocr(field, "en-US")]
    return values[0] if len(values) == 1 else None


def alliance_search_field(lines: list[dict]) -> str | None:
    if is_unaffiliated_alliance_page(lines):
        field = _text_in(lines, (40, 178, 475, 235))
    elif any(text.endswith("联盟列表") for text in _text_in(lines, (0, 0, 245, 65))):
        field = _text_in(lines, (40, 108, 475, 155))
    else:
        return None
    return field[0].upper() if len(field) == 1 else None


@dataclass(frozen=True)
class AllianceListing:
    members: int
    capacity: int
    access: str


def read_alliance_listing(lines: list[dict], tag: str) -> AllianceListing | None:
    row = _alliance_listing_row(lines, tag)
    return row[1] if row else None


def _alliance_listing_row(lines: list[dict], tag: str, *, verified_field=None,
                          unaffiliated=None) -> tuple[int, AllianceListing] | None:
    if (verified_field or alliance_search_field(lines)) != tag.upper():
        return None
    for line in lines:
        if not line.get("words"):
            continue
        # The closing bracket sometimes blends into the first Chinese glyph.
        label = re.match(r"^\[([A-Za-z0-9-]{1,16})(?:\]|(?=[\u3400-\u9fff]))", compact(line["text"]))
        if not label or label.group(1) != tag:
            continue
        word = line["words"][0]
        y = word["y"]
        if not 175 <= word["x"] <= 310 or not 185 <= y <= 1000:
            continue
        capacity = _text_in(lines, (179, y + 47, 369, y + 92))
        no_alliance = is_unaffiliated_alliance_page(lines) if unaffiliated is None else unaffiliated
        access = set(_text_in(lines, (455, y + 49, 660, y + 101))) & {
            "需要申请", "可直接加入", "白名单联盟",
        }
        if no_alliance:
            labels = _text_in(lines, (492, y + 45, 626, y + 101))
            controls = {mode for button, mode in (("加入", "可直接加入"), ("申请", "需要申请"))
                        if button in labels}
            if controls:
                access = controls
        if len(capacity) != 1 or len(access) != 1:
            return None
        match = re.search(r"([0-9]{1,3})/([0-9]{1,3})$", capacity[0])
        if match:
            current, limit = map(int, match.groups())
            if 0 <= current <= limit and limit > 0:
                return round(y), AllianceListing(current, limit, access.pop())
    return None


def _listing_in_frame(image, lines, ocr, tag):
    query = search_tag_in_frame(image, lines, ocr)
    if query != tag.upper():
        return None
    detached = is_unaffiliated_in_frame(image, lines, ocr)
    row = _alliance_listing_row(lines, tag, verified_field=query, unaffiliated=detached)
    if row or not detached or len(tag) != 3:
        return row
    matches = []
    for line in lines:
        if not line.get("words"):
            continue
        x, y = (round(line["words"][0][key]) for key in ("x", "y"))
        label = compact(line["text"])
        if not label.startswith("["):
            tail = re.match(r"^([A-Za-z0-9-]{1,2})\]", label)
            if not tail or not tag.endswith(tail[1]) or not 195 <= x < 230:
                continue
            x = 190  # OCR dropped the opening bracket and the first glyph of the row label.
        if not (175 <= x <= 310 and 255 <= y <= 1000):
            continue
        if _cropped_listing_tag(image, x, y, ocr) != tag:
            continue
        count = image.crop((209, y + 59, 343, y + 93)).resize((402, 102), Image.Resampling.LANCZOS)
        counts = [compact(item["text"]) for item in ocr(count, "en-US")]
        listing = _reviewed_listing_row(lines, y, counts)
        if listing:
            matches.append(listing)
    if matches:
        return matches[0] if len(matches) == 1 else None
    label = image.crop((191, 285, 244, 308)).resize((159, 69), Image.Resampling.LANCZOS)
    if [compact(item["text"]) for item in ocr(label, "en-US")] != [f"[{tag}]"]:
        return None
    return _reviewed_listing_row(lines, 284, _text_in(lines, (179, 345, 369, 376)))


def _reviewed_listing_row(lines, y, counts):
    actions = set(_text_in(lines, (505, y + 42, 601, y + 85))) & {"加入", "申请"}
    if len(counts) != 1 or len(actions) != 1:
        return None
    match = re.fullmatch(r"([0-9]{1,3})/([0-9]{1,3})", counts[0])
    if not match:
        return None
    current, limit = map(int, match.groups())
    if not 0 <= current <= limit or not limit:
        return None
    return y, AllianceListing(current, limit, "可直接加入" if "加入" in actions else "需要申请")


def _cropped_listing_tag(image, x, y, ocr) -> str | None:
    """Separate the three-letter tag from its name by its two visible brackets."""
    pixels = np.asarray(image.crop((x - 6, y - 4, x + 83, y + 26)), dtype=np.int16)
    dark = (pixels.min(axis=2) < 85) & (pixels.max(axis=2) < 148)
    _, _, components, _ = cv2.connectedComponentsWithStats(dark.astype(np.uint8))
    opening = [(left, top, width, height) for left, top, width, height, _ in components[1:]
               if 2 <= left <= 9 and 2 <= width <= 8 and 15 <= height <= 26]
    if len(opening) != 1:
        return None
    left, top, width, height = opening[0]
    bottom = top + height
    closing = [
        col for col in range(left + width + 24, min(left + width + 62, dark.shape[1]))
        if dark[top + 2:bottom - 2, col].mean() > .68
        and dark[top:top + 3, col - 3:col].mean() > .37
        and dark[bottom - 3:bottom, col - 3:col].mean() > .37
        and dark[top + 4:bottom - 4, col - 3].mean() < .25
    ]
    if not closing or closing[-1] - closing[0] > 3:
        return None
    # First keep descenders, then try a tighter crop if a bracket cap leaked in.
    for last_row, last_column in ((bottom + 2, closing[-1] - 2), (bottom - 2, closing[-1] - 3)):
        glyph = dark[top + 2:last_row, left + width:last_column]
        read = _read_repeated_glyphs(glyph, ocr)
        match = re.fullmatch(r"([A-Za-z0-9-]{3})\1\1", read)
        if match:
            return match[1]
    return None


def _paste_alliance_tag(target, tag, stop_event, *, replace=False):
    focus_until = time.monotonic() + 2
    while time.monotonic() < focus_until:
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        ime = target.shell(["dumpsys", "input_method"], timeout=2)
        if "mInputShown=true" in ime and "mServedView=com.unity3d.player." in ime:
            break
        stop_event.wait(.08)
    else:
        raise ValueError("搜索框输入状态未确认")

    if stop_event.is_set() or not target.foreground_is_game():
        raise InterruptedError()
    if replace:
        target.shell(["input", "keycombination", "113", "29"], timeout=3)
    target.shell(["input", "text", tag], timeout=3)
    target.shell(["input", "keyevent", "66"], timeout=3)


def precheck_alliance(target, ocr, stop_event, tag: str) -> AllianceListing:
    _, first_image, first = _alliance_frame(target, ocr, stop_event)
    frame, second_image, second = _alliance_frame(target, ocr, stop_event)
    field = search_tag_in_frame(first_image, first, ocr)
    if field is None or search_tag_in_frame(second_image, second, ocr) != field:
        frame, field = _wait_alliance_page(target, ocr, stop_event,
                                           lambda image, lines: search_tag_in_frame(image, lines, ocr),
                                           "请打开联盟 → 设置 → 联盟列表")
        second_image = normalize_frame(frame)
        second = ocr(second_image)
    field_y = 204 if is_unaffiliated_in_frame(second_image, second, ocr) else 133
    previous = _listing_in_frame(first_image, first, ocr, tag)
    observed = _listing_in_frame(second_image, second, ocr, tag)
    if observed is not None and observed == previous:
        return observed[1]
    if field != tag.upper():
        if not re.fullmatch(r"[A-Za-z0-9-]{1,16}", tag):
            raise ValueError("请在游戏搜索框手动输入该联盟的短标签")
        if field != "点击输入" and not re.fullmatch(r"[A-Z0-9-]{1,16}", field):
            raise ValueError("当前搜索框内容未确认")
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        tap_game_point(target, frame, (225, field_y))
        _paste_alliance_tag(target, tag, stop_event, replace=field != "点击输入")
        frame, _ = _wait_alliance_page(
            target, ocr, stop_event, lambda im, ln: search_tag_in_frame(im, ln, ocr) == tag.upper(),
            "搜索框中的联盟标签未确认")
    if stop_event.is_set() or not target.foreground_is_game():
        raise InterruptedError()
    tap_game_point(target, frame, (598, field_y))
    _, (_, listing) = _wait_alliance_page(
        target, ocr, stop_event, lambda im, ln: _listing_in_frame(im, ln, ocr, tag),
        f"未确认 [{tag}] 的搜索结果，请在游戏中核对短标签和人数")
    return listing


@dataclass(frozen=True)
class AllianceApplication:
    tag: str
    status: str


def read_alliance_application(image: Image.Image, lines: list[dict], ocr) -> AllianceApplication | None:
    if "联盟资讯" not in _text_in(lines, (240, 146, 433, 209)):
        return None
    headers = _text_in(lines, (211, 220, 460, 272))
    match = next((re.match(r"^\[([\w-]{1,16})\]", text) for text in headers if text.startswith("[")), None)
    if not match:
        header = image.crop((211, 219, 384, 269)).resize((519, 150))
        for line in ocr(header):
            match = re.match(r"^\[([\w-]{1,16})\]", compact(line["text"]))
            if match:
                break
    tag = match[1] if match else None
    if not tag:
        red, green, blue = np.asarray(image.crop((225, 231, 296, 270)), dtype=np.int16).transpose(2, 0, 1)
        ink = (red < 132) & (green < 158) & (blue < 180)
        if (ink[13:30, 7:9].mean() > .85 and ink[10:13, 9:11].mean() > .55
                and ink[13:30, 65:68].mean() > .85 and ink[10:13, 63:65].mean() > .50):
            tag = _read_repeated_glyphs(ink[:, 11:63], ocr)
            repeated = re.fullmatch(r"([A-Za-z0-9-]{3})\1\1", tag)
            tag = repeated[1] if repeated else None
    if not tag:
        return None
    actions = set(_text_in(lines, (235, 903, 455, 967)))
    pending = {"已申请", "申请中", "审核中", "等待审核", "已提交申请"}
    apply = {"申请", "申请加入", "申请入盟"}
    if not actions & (pending | apply):
        pixels = np.asarray(image.crop((265, 913, 409, 969)), dtype=np.int16)
        white = (pixels.min(axis=2) > 177) & (np.ptp(pixels, axis=2) < 54)
        label = Image.fromarray(np.where(white, 0, 255).astype(np.uint8)).resize((576, 224), Image.Resampling.LANCZOS)
        actions = {compact(line["text"]) for line in ocr(ImageOps.expand(label, border=18, fill=255))}
    if actions & pending:
        return AllianceApplication(tag, "pending")
    if not actions & apply:
        return None
    pixels = np.asarray(image.crop((222, 912, 450, 958)), dtype=np.int16)
    red, green, blue = pixels.transpose(2, 0, 1)
    enabled = ((green > 105) & (green - red > 52) & ((green - blue > 28) | (blue - red > 48))).mean()
    return AllianceApplication(tag, "ready" if enabled > 0.60 else "gray")


def _alliance_frame(target, ocr, stop_event):
    if stop_event.is_set():
        raise InterruptedError()
    frame = target.screenshot(timeout=6)
    image = normalize_frame(frame)
    return frame, image, ocr(image) if ocr is not None else []


class PageNotVerified(ValueError):
    pass


def _wait_alliance_page(target, ocr, stop_event, identify, error, *, timeout=RECOVERY_SECONDS,
                        identify_frame=None, identify_image=None):
    previous = None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        frame, image, lines = _alliance_frame(target, None if identify_image else ocr, stop_event)
        match = identify_image(image) if identify_image else None
        if not match:
            if identify_image and ocr is not None:
                lines = ocr(image)
            match = identify(image, lines)
        if not match and identify_frame is not None:
            match = identify_frame(frame)
        if match and match == previous:
            return frame, match
        previous = match
        stop_event.wait(min(0.08, max(0, deadline - time.monotonic())))
        if stop_event.is_set():
            raise InterruptedError()
    raise PageNotVerified(error)


def dismiss_member_announcement_editor(target, ocr, stop_event):
    def editor(_image, lines):
        if is_member_announcement_editor(lines):
            return "keyboard" if "OK" in _text_in(lines, (418, 330, 672, 1100)) else "editor"
        return None

    frame, state = _wait_alliance_page(target, ocr, stop_event, editor, "联盟公告编辑页未核对")
    if state == "keyboard":
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        target.shell(["cmd", "input", "keyevent", "4"], timeout=2)
        frame, _ = _wait_alliance_page(target, ocr, stop_event,
                                       lambda im, ln: editor(im, ln) == "editor", "公告输入框未关闭")
    tap_verified_transition(target, stop_event, frame, (622, 148))


def dismiss_inactive_alliance_warning(target, ocr, stop_event) -> None:
    box = (230, 660, 263, 691)

    def checkbox(image):
        return np.asarray(image.crop(box), dtype=np.int16)

    def state(image, lines):
        if not is_inactive_alliance_leave_warning(lines):
            return None
        pixels = checkbox(image)
        red, green, blue = pixels.transpose(2, 0, 1)
        tick = (pixels.min(axis=2) >= 217) | ((green > 130) & (green - red > 45) & (green - blue > 30))
        if tick.mean() >= 0.075:
            return "checked"
        empty = (np.abs(pixels - (148, 178, 196)).max(axis=2) <= 16).mean()
        return "empty" if empty >= 0.85 else None

    def tap(frame, point):
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        tap_game_point(target, frame, point)

    frame, selected = _wait_alliance_page(
        target, ocr, stop_event, state, "该联盟不再提示的复选框状态未确认")
    if selected == "empty":
        before = checkbox(normalize_frame(frame))
        tap(frame, (246, 676))

        def changed(image, lines):
            if not is_inactive_alliance_leave_warning(lines):
                return None
            pixels = checkbox(image)
            return "checked" if (np.abs(pixels - before).max(axis=2) > 26).mean() >= 0.075 else None

        frame, _ = _wait_alliance_page(
            target, ocr, stop_event, changed, "未确认「该联盟不再提示」已勾选")
    tap(frame, (204, 745))


def _check_key_exit_window(cutoff):
    if cutoff is not None and not cutoff - KEY_RETURN_LEAD <= datetime.now(SHANGHAI) < cutoff:
        raise PageNotVerified("当前时间超出钥匙退盟窗口，停止退盟操作")


def _key_exit_frame(target, ocr, stop_event, frame, cutoff):
    earliest = cutoff - KEY_RETURN_LEAD
    wait = (earliest - datetime.now(SHANGHAI)).total_seconds()
    if wait > 0:
        if stop_event.wait(wait):
            raise InterruptedError()
        remaining = (cutoff - datetime.now(SHANGHAI)).total_seconds()
        if remaining > 0:
            frame, _ = _wait_alliance_page(target, ocr, stop_event,
                                            lambda _image, lines: can_confirm_alliance_exit(lines),
                                            "退盟窗口内未重新确认退出按钮",
                                            timeout=min(RECOVERY_SECONDS, remaining))
    _check_key_exit_window(cutoff)
    return frame


def prepare_alliance_route(target, ocr, stop_event, tag: str, *, leave_current: bool, verified_root=None,
                           exit_cutoff=None, notify=None) -> bool:
    """Open the verified unaffiliated page, or confirm the account is already in this station."""
    def state(image, lines):
        if is_alliance_relocation_prompt(lines):
            return ("relocation", None)
        if is_member_announcement(lines):
            return ("announcement", None)
        if is_unaffiliated_in_frame(image, lines, ocr):
            return ("available", None)
        application = read_alliance_application(image, lines, ocr)
        if application and application.tag == tag:
            return ("available", None)
        current = read_joined_in_frame(image, lines, ocr)
        if current:
            return ("member", current)
        if alliance_exit_in_frame(image) or _alliance_exit_from_text(image, lines):
            return ("management", None)
        if is_game_root(lines):
            return ("root", None)
        if is_game_root(with_game_navigation(image, lines, ocr)):
            return ("root", None)
        return None

    def tap(frame, point):
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        tap_game_point(target, frame, point)

    def open_alliance_from_root(frame, identify, error):
        tap(frame, (498, 1138))
        try:
            return _wait_alliance_page(target, ocr, stop_event, identify, error)
        except PageNotVerified:
            def current_page(image, lines):
                if joined := identify(image, lines):
                    return joined
                if is_game_root(with_game_navigation(image, lines, ocr)):
                    return "root", None
                return None

            frame, result = _wait_alliance_page(
                target, ocr, stop_event, current_page, "打开联盟后未重新核对当前位置",
                identify_image=lambda image: ("root", None) if game_root_picture(image) else None)
            if result[0] != "root":
                return frame, result
            tap(frame, (498, 1138))
            return _wait_alliance_page(target, ocr, stop_event, identify, error)

    if verified_root is None:
        frame, (mode, current) = _wait_alliance_page(
            target, ocr, stop_event, state, "请从野外、主城、联盟主页或管理页开始本站流程")
    else:
        frame, mode, current = verified_root, "root", None
    if mode == "root":
        def entered(image, lines):
            result = state(image, lines)
            return result if result and result[0] != "root" else None

        frame, (mode, current) = open_alliance_from_root(frame, entered, "联盟入口未确认")
    if mode == "relocation":
        tap_verified_transition(target, stop_event, frame, (622, 148))
        frame, (mode, current) = _wait_alliance_page(
            target, ocr, stop_event,
            lambda image, lines: visible if (visible := state(image, lines))
            and visible[0] in {"member", "announcement", "management", "available"} else None,
            "关闭迁城提示后未确认联盟入口")
    if mode == "announcement":
        tap(frame, (622, 285))
        frame, current = _wait_alliance_page(
            target, ocr, stop_event, lambda image, lines: read_joined_in_frame(image, lines, ocr),
            "关闭联盟公告后未确认当前联盟")
        mode = "member"
    def read_member_from_management(frame):
        tap(frame, (37, 36))
        return _wait_alliance_page(
            target, ocr, stop_event, lambda image, lines: read_joined_in_frame(image, lines, ocr),
            "从联盟管理返回后，未确认当前联盟")

    if mode == "management":
        frame, current = read_member_from_management(frame)
        mode = "member"
    if mode == "available":
        return False
    if current == tag:
        return True
    if not leave_current:
        raise ValueError(f"当前仍在 [{current}]。请退出当前联盟，或使用「退盟并去本站」")

    def after_exit(image, lines):
        if is_unaffiliated_in_frame(image, lines, ocr):
            return "available", None
        if is_empty_alliance_management(image, lines):
            return "empty-management", None
        if is_game_root(with_game_navigation(image, lines, ocr)):
            return "root", None
        return None

    def locate_management(image, lines):
        point = _alliance_exit_from_text(image, lines)
        if point:
            return "management", point
        if (read_joined_in_frame(image, lines, ocr) == current
                and "设置" in _text_in(lines, (430, 1138, 544, 1192))):
            return "overview", None
        return None

    def exit_outcome(image, lines):
        return after_exit(image, lines) or (("confirmation", None) if can_confirm_alliance_exit(lines) else None)

    def ready_to_leave():
        error = "退盟确认页或确认按钮未就绪"

        def countdown(_image, lines):
            seconds = alliance_exit_countdown(lines)
            return ("countdown", seconds) if seconds is not None else None

        confirmed, read = _wait_alliance_page(target, ocr, stop_event, countdown, error)
        if read[1] == 0:
            return confirmed
        timeout = read[1] + RECOVERY_SECONDS
        if exit_cutoff is not None:
            timeout = min(timeout, (exit_cutoff - datetime.now(SHANGHAI)).total_seconds())
        return _wait_alliance_page(
            target, ocr, stop_event, lambda _image, lines: can_confirm_alliance_exit(lines),
            error, timeout=timeout)[0]

    for attempt in range(2):
        tap(frame, (488, 1126))
        try:
            frame, exit_point = _wait_alliance_page(
                target, ocr, stop_event, _alliance_exit_from_text, "联盟管理页面的退出按钮未确认",
                identify_image=alliance_exit_in_frame)
        except PageNotVerified:
            frame, (page, exit_point) = _wait_alliance_page(
                target, ocr, stop_event, locate_management, "退盟入口无法确认，保持当前联盟",
                identify_image=lambda image: ("management", point) if (point := alliance_exit_in_frame(image)) else None)
            if page == "overview":
                tap(frame, (488, 1126))
                frame, exit_point = _wait_alliance_page(
                    target, ocr, stop_event, _alliance_exit_from_text, "联盟管理页面的退出按钮未确认",
                    identify_image=alliance_exit_in_frame)
        tap_verified_transition(target, stop_event, frame, exit_point)
        frame = ready_to_leave()
        if exit_cutoff is None:
            tap(frame, (473, 727))
        else:
            frame = _key_exit_frame(target, ocr, stop_event, frame, exit_cutoff)
            tap_verified_transition(target, stop_event, frame, (473, 727), key_exit_cutoff=exit_cutoff)
        if notify:
            notify(f"[{tag}] 已点击退盟确认，等待无盟回执")
        try:
            frame, (mode, _) = _wait_alliance_page(target, ocr, stop_event, after_exit, "退盟结果未确认")
            break
        except PageNotVerified:
            if attempt:
                raise
            frame, (mode, _) = _wait_alliance_page(target, ocr, stop_event, exit_outcome, "退盟结果未确认")
            if mode != "confirmation":
                break
            tap(frame, (200, 726))
            frame, _ = _wait_alliance_page(
                target, ocr, stop_event, _alliance_exit_from_text, "取消退盟后未确认管理页面",
                identify_image=alliance_exit_in_frame)
            frame, still_member = read_member_from_management(frame)
            if still_member != current:
                raise PageNotVerified("取消退盟后，当前联盟与退盟前不一致")
    if mode == "empty-management":
        frame, (mode, _) = _wait_alliance_page(
            target, ocr, stop_event, after_exit, "退盟后未重新确认管理页或无盟页")
        if mode == "empty-management":
            if notify:
                notify(f"[{tag}] 退盟后停留在空白管理页，正在返回核对无盟")
            tap_verified_transition(target, stop_event, frame, (37, 36))

            def after_back(image, lines):
                visible = after_exit(image, lines)
                return visible if visible and visible[0] != "empty-management" else None

            frame, (mode, _) = _wait_alliance_page(
                target, ocr, stop_event, after_back, "离开空白管理页后未确认退出原联盟")
    if mode == "available":
        return False
    open_alliance_from_root(
        frame, lambda im, ln: ("available", None) if is_unaffiliated_in_frame(im, ln, ocr) else None,
        "未确认退出原联盟，请核对游戏")
    return False


def join_available_alliance(target, ocr, stop_event, tag: str, remember) -> None:
    def available(image, lines):
        if not is_unaffiliated_in_frame(image, lines, ocr):
            return None
        row = _listing_in_frame(image, lines, ocr, tag)
        if not row:
            return None
        top, listing = row
        if listing.access != "可直接加入" or listing.members >= listing.capacity:
            return None
        pixels = np.asarray(image.crop((480, top + 53, 615, top + 87)), dtype=np.int16)
        red, green, blue = pixels.transpose(2, 0, 1)
        if ((green > 105) & (green - red > 50) & (green - blue > 35)).mean() > 0.55:
            return top
        return None

    frame, top = _wait_alliance_page(target, ocr, stop_event, available, "本站绿色加入按钮未确认")
    if stop_event.is_set() or not target.foreground_is_game():
        raise InterruptedError()
    remember()
    if stop_event.is_set() or not target.foreground_is_game():
        raise InterruptedError()
    tap_game_point(target, frame, (549, top + 69))
    confirm_direct_join(target, ocr, stop_event, tag)


def rapid_join_anchor(target, ocr, stop_event, tag: str):
    """Confirm the exact search result and green button before arming the clicker."""
    def identify(image, lines):
        if not is_unaffiliated_in_frame(image, lines, ocr) or search_tag_in_frame(image, lines, ocr) != tag.upper():
            return None
        row = _listing_in_frame(image, lines, ocr, tag)
        if row:
            top, entry = row
            if entry.access != "可直接加入":
                return None
        elif len(tag) == 3 and "加入" in _text_in(lines, (505, 326, 601, 369)):
            # A compact first row can lose letters in the whole-page OCR.
            prefix = f"[{tag}]"
            row_labels = _text_in(lines, (175, 271, 310, 310))
            if not any(label.startswith(prefix) for label in row_labels):
                label = image.crop((191, 285, 244, 308)).resize((159, 69), Image.Resampling.LANCZOS)
                if [compact(item["text"]) for item in ocr(label, "en-US")] != [prefix]:
                    return None
            top = 284
        else:
            return None
        red, green, blue = np.asarray(image.crop((480, top + 53, 615, top + 87)), dtype=np.int16).transpose(2, 0, 1)
        ready = ((green > 105) & (green - red > 50) & (green - blue > 35)).mean() > .55
        labels = [round(line["words"][0]["y"]) for line in lines if line.get("words")
                  and compact(line["text"]) == "加入" and 505 <= line["words"][0]["x"] < 601
                  and top + 40 <= line["words"][0]["y"] <= top + 85]
        return (top, labels[0] + 13 if len(labels) == 1 else top + 69) if ready else None

    frame, (top, button_y) = _wait_alliance_page(target, ocr, stop_event, identify, f"[{tag}] 的绿色加入按钮未确认")
    tag_right = 190 + 12 + 14 * len(tag)
    boxes = ((42, 184, 180, 225), (186, top - 5, tag_right, top + 28), (481, top + 53, 610, top + 85))
    physical_boxes = [
        (*map_content_point((left, y), REFERENCE, frame), *map_content_point((right, bottom), REFERENCE, frame))
        for left, y, right, bottom in boxes
    ]
    signatures = [np.asarray(frame.crop(box).convert("RGB"), dtype=np.int16) for box in physical_boxes[:2]]
    notice_box = (*map_content_point((0, top + 23), REFERENCE, frame),
                  *map_content_point((672, top + 117), REFERENCE, frame))

    def same_page(current):
        if current.size != frame.size or not all(
            np.abs(np.asarray(current.crop(box).convert("RGB"), dtype=np.int16) - signature).mean() < 3.0
            for box, signature in zip(physical_boxes[:2], signatures)
        ):
            return False
        red, green, blue = np.asarray(current.crop(physical_boxes[2]).convert("RGB"), dtype=np.int16).transpose(2, 0, 1)
        return (((green > 90) & (green - red > 36) & (green - blue > 26)).mean() > .45
                or _join_button_under_notice(current.crop(notice_box)))

    return map_content_point((549, button_y), REFERENCE, frame), same_page


def run_fixed_join(target, ocr, stop_event, tag: str, notify) -> str:
    """Pin one verified Join button for an operator-controlled continuous run."""
    point, _ = rapid_join_anchor(target, ocr, stop_event, tag)
    with target.touch_session() as touch:
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        notify(f"[{tag}] 固定坐标连点已启动 · MuMu IPC 不限速、不限时")
        last_report = time.monotonic()
        sent = 0
        while not stop_event.is_set():
            touch.touch_request(point)
            sent += 1
            now = time.monotonic()
            elapsed = now - last_report
            if elapsed >= 10:
                notify(f"[{tag}] 固定坐标连点中 · 最近 {elapsed:.1f} 秒收到 {sent} 次触控回执")
                last_report, sent = now, 0
    return f"[{tag}] 固定坐标连点已停止"


def rapid_join_taps(tap, inspect, stop_event, *, duration=RAPID_JOIN_DURATION, interval=RAPID_JOIN_INTERVAL,
                    missing_timeout=0.5):
    """Run a fixed cadence while an independent reader confirms the same live page."""
    done = Event()
    guard = Lock()
    started = time.monotonic()
    deadline = float("inf") if duration is None else started + duration
    valid_until = started
    failures = []
    count = 0

    def click_loop():
        nonlocal count
        try:
            tick = started
            while not stop_event.is_set() and time.monotonic() < deadline:
                if interval is not None and done.wait(max(0.0, tick - time.monotonic())):
                    break
                now = time.monotonic()
                if now >= deadline or stop_event.is_set():
                    break
                with guard:
                    allowed = now < valid_until
                if allowed and not done.is_set():
                    tap()
                    count += 1
                if interval is None:
                    if not allowed and done.wait(.005):
                        break
                    continue
                # A stalled transport drops ticks instead of sending a catch-up burst.
                tick += interval
                after = time.monotonic()
                if tick <= after:
                    tick += (int((after - tick) / interval) + 1) * interval
        except (OSError, RuntimeError, ValueError) as exc:
            failures.append(exc)
            done.set()

    worker = Thread(target=click_loop, name="fortress-rapid-join")
    worker.start()
    try:
        missing_since = None
        while not done.is_set() and not stop_event.is_set() and time.monotonic() < deadline:
            sampled = time.monotonic()
            visible = inspect()
            with guard:
                valid_until = sampled + RAPID_JOIN_FRAME_TTL if visible else 0
            if visible:
                missing_since = None
            elif missing_since is None:
                missing_since = sampled
            elif sampled - missing_since >= missing_timeout:
                break
            done.wait(0.025)
    finally:
        done.set()
        worker.join()
    if failures:
        raise failures[0]
    return count


def confirm_direct_join(target, ocr, stop_event, tag: str, *, timeout=RECOVERY_SECONDS, retry_ready=None,
                        confirm_by=None) -> bool:
    handled = set()

    def identify(image, lines):
        if joined_tag_matches(image, lines, ocr, tag):
            return "joined"
        if "inactive_join" not in handled and can_confirm_inactive_alliance_join(lines):
            return "inactive_join"
        if "inactive_leave" not in handled and is_inactive_alliance_leave_warning(lines):
            return "inactive_leave"
        if "recommendation" not in handled and is_join_recommendation(lines):
            return "recommendation"
        if "relocation" not in handled and is_alliance_relocation_prompt(lines):
            return "relocation"
        if "announcement_editor" not in handled and is_member_announcement_editor(lines):
            return "announcement_editor"
        if "announcement" not in handled and is_member_announcement(lines):
            return "announcement"
        if "chat" not in handled and is_alliance_chat(lines):
            return "chat"
        if "chat" in handled and "chat_root" not in handled and is_game_root(lines):
            return "chat_root"
        if ("recommendation" in handled and "exact_result" not in handled
                and is_unaffiliated_in_frame(image, lines, ocr)):
            row = _listing_in_frame(image, lines, ocr, tag)
            if row and row[1].access == "可直接加入" and row[1].members < row[1].capacity:
                return "exact_result", row[0]
        return None

    def exact_info(_image, lines):
        return (
            "联盟资讯" in _text_in(lines, (240, 146, 433, 209))
            and any(text.startswith(f"[{tag}]") for text in _text_in(lines, (208, 217, 460, 272)))
            and any("任何人均可加入" in text for text in _text_in(lines, (211, 810, 490, 885)))
            and "加入" in _text_in(lines, (273, 903, 420, 968))
        )

    raw = {"identify_frame": lambda candidate: "retry" if retry_ready(candidate) else None} if retry_ready else {}
    for _ in range(6):
        window = timeout
        if confirm_by is not None:
            window = min(window, (confirm_by - datetime.now(SHANGHAI)).total_seconds())
            if window <= 0:
                raise PageNotVerified(f"[{tag}] 已到入盟核对时限")
        frame, outcome = _wait_alliance_page(
            target, ocr, stop_event, identify, f"[{tag}] 的入盟结果未确认", timeout=window, **raw)
        if outcome == "joined":
            return True
        if outcome == "retry":
            return False
        if isinstance(outcome, tuple):
            handled.add("exact_result")
            tap_verified_transition(target, stop_event, frame, (125, outcome[1] + 58))
            frame, _ = _wait_alliance_page(
                target, ocr, stop_event, exact_info, f"[{tag}] 的联盟资讯加入按钮未确认")
            tap_verified_transition(target, stop_event, frame, (336, 938))
            continue
        handled.add(outcome)
        if outcome == "inactive_join":
            if stop_event.is_set() or not target.foreground_is_game():
                raise InterruptedError()
            tap_game_point(target, frame, (451, 725))
        elif outcome == "announcement":
            if stop_event.is_set() or not target.foreground_is_game():
                raise InterruptedError()
            tap_game_point(target, frame, (622, 285))
        elif outcome == "announcement_editor":
            dismiss_member_announcement_editor(target, ocr, stop_event)
        elif outcome in {"chat", "chat_root"}:
            tap_verified_transition(target, stop_event, frame, (37, 36) if outcome == "chat" else (498, 1138))
        elif outcome in {"relocation", "recommendation"}:
            tap_verified_transition(target, stop_event, frame, (622, 195 if outcome == "recommendation" else 148))
        else:
            dismiss_inactive_alliance_warning(target, ocr, stop_event)
    raise ValueError(f"[{tag}] 的入盟结果未确认")


def _join_page_still_ready(inspect, stop_event) -> bool:
    deadline = time.monotonic() + 0.60
    stable_since = None
    while not stop_event.is_set() and time.monotonic() < deadline:
        if inspect():
            now = time.monotonic()
            if stable_since is not None and now - stable_since >= 0.22:
                return True
            if stable_since is None:
                stable_since = now
        else:
            stable_since = None
        stop_event.wait(0.06)
    return False


def run_rapid_join(target, ocr, stop_event, run, tag, save, *, rate=10, duration=RAPID_JOIN_DURATION,
                   check_only=False, notify=None, on_timeout=None, single_first=True, confirm_by=None):
    records = run["applications"]
    prior = records.get(tag)
    if not check_only and prior and prior.get("method", "application") == "application" and prior["state"] != "joined":
        raise ValueError(f"[{tag}] 正在审核，请继续查看审核结果")
    point, same_page = rapid_join_anchor(target, ocr, stop_event, tag)
    checked_focus = time.monotonic()
    ticks = deque(maxlen=512)

    def inspect():
        nonlocal checked_focus
        if time.monotonic() - checked_focus >= 0.5:
            if not target.foreground_is_game():
                return False
            checked_focus = time.monotonic()
        return same_page(target.screenshot(timeout=1.5))

    started = time.monotonic()
    count = 0
    if not check_only:
        started_at = (prior["started_at"] if prior and prior.get("method") == "direct"
                      and prior["state"] == "waiting" else time.time())
        records[tag] = {"started_at": started_at, "state": "waiting", "confirmed": False, "method": "direct"}
        save()

    reached_limit = False
    while True:
        run_clicker = check_only or not single_first
        if not check_only and single_first and not stop_event.is_set() and target.foreground_is_game() and inspect():
            if stop_event.is_set():
                raise InterruptedError()
            target.shell(["cmd", "input", "tap", str(point[0]), str(point[1])], timeout=0.8)
            count += 1
            if notify:
                notify(f"[{tag}] 已单点加入，正在核对入盟或提示框")
            run_clicker = _join_page_still_ready(inspect, stop_event)
        if run_clicker:
            with target.touch_session() as touch:
                remaining = None if duration is None else max(0, duration - (time.monotonic() - started))
                if notify:
                    limit = "不限时" if remaining is None else f"剩余 {remaining:.1f} 秒"
                    speed = "最快速度" if rate is None else f"目标每秒 {rate} 次"
                    notify(f"[{tag}] MuMu IPC 连点 · {speed} · {limit}")

                def repeat_tap():
                    ticks.append(time.monotonic())
                    touch.touch_request(None if check_only else point)

                repeated = rapid_join_taps(repeat_tap, inspect, stop_event, duration=2.1 if check_only else remaining,
                                            interval=None if rate is None else 1/rate)
            count += repeated

        rhythm = ""
        if len(ticks) >= 2:
            spacing = median(right - left for left, right in pairwise(ticks))
            rhythm = f" · 近期中位发送间隔 {spacing * 1000:.2f} ms"
        if check_only:
            if count < 2:
                raise ValueError("加入按钮画面在只读检测期间变化")
            return AllianceVisit(False, f"[{tag}] 只读连点检查 {count} 个节拍{rhythm}")
        if notify and run_clicker:
            notify(f"[{tag}] 连点已停止 · 本段发送 {repeated} 次{rhythm}")
        if stop_event.is_set() or not target.foreground_is_game():
            message = f"[{tag}] 连点已停止"
            break
        def retry_ready(frame):
            return (duration is None or time.monotonic() - started < duration) and same_page(frame)

        try:
            outcome = confirm_direct_join(target, ocr, stop_event, tag, retry_ready=retry_ready, confirm_by=confirm_by)
        except ValueError:
            reached_limit = ((duration is not None and time.monotonic() - started >= duration)
                             or (confirm_by is not None and datetime.now(SHANGHAI) >= confirm_by))
            if reached_limit:
                if count:
                    records[tag]["state"] = "timed_out"
                    save()
                message = f"[{tag}] 连点时间已到，仍未确认入盟。"
                if on_timeout:
                    on_timeout(message)
            else:
                message = f"[{tag}] 连点已停止，入盟结果待核对"
            break
        if outcome is False:
            single_first = False
            continue
        records[tag]["state"] = "joined"
        save()
        return AllianceVisit(True, f"已进入 [{tag}]")
    if count == 0:
        if prior is None:
            records.pop(tag)
        else:
            records[tag] = prior
        save()
    return AllianceVisit(False, message, can_return_for_key=reached_limit)


def open_alliance_application(
    target, ocr, stop_event, tag: str,
) -> tuple[Image.Image, AllianceApplication] | AllianceListing:
    _, image, lines = _alliance_frame(target, ocr, stop_event)
    dialog_header = "联盟资讯" in _text_in(lines, (240, 146, 433, 209))
    if not dialog_header:
        listing = precheck_alliance(target, ocr, stop_event, tag)
        if listing.access != "需要申请" or listing.members >= listing.capacity:
            return listing
        _, first_image, first = _alliance_frame(target, ocr, stop_event)
        frame, second_image, second = _alliance_frame(target, ocr, stop_event)
        row = _listing_in_frame(second_image, second, ocr, tag)
        if row is None or row != _listing_in_frame(first_image, first, ocr, tag) or row[1] != listing:
            raise ValueError("联盟搜索结果发生变化，请重新核对本站")
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        tap_game_point(target, frame, (125, row[0] + 58))
    previous = None
    for _ in range(4):
        frame, image, lines = _alliance_frame(target, ocr, stop_event)
        observed = read_alliance_application(image, lines, ocr)
        if observed and observed.tag != tag:
            raise ValueError(f"当前联盟资讯为 [{observed.tag}]，本站为 [{tag}]")
        if observed and observed == previous:
            return frame, observed
        previous = observed
    raise ValueError(f"未确认 [{tag}] 的申请控件")


def start_alliance_application(target, ocr, stop_event, tag, remember) -> AllianceListing | None:
    result = open_alliance_application(target, ocr, stop_event, tag)
    if isinstance(result, AllianceListing):
        return result
    frame, application = result
    if stop_event.is_set() or not target.foreground_is_game():
        raise InterruptedError()
    remember(application.status in {"pending", "gray"})
    if application.status == "ready":
        if stop_event.is_set():
            raise InterruptedError()
        tap_game_point(target, frame, (336, 943))
        def result(image, lines):
            if can_confirm_inactive_alliance_join(lines):
                return "confirm"
            if is_unaffiliated_in_frame(image, lines, ocr) or joined_tag_matches(image, lines, ocr, tag):
                return "changed"
            observed = read_alliance_application(image, lines, ocr)
            return "pending" if observed and observed.tag == tag and observed.status in {"pending", "gray"} else None

        try:
            frame, outcome = _wait_alliance_page(target, ocr, stop_event, result, "申请结果待核对")
        except PageNotVerified:
            return None
        if outcome == "confirm":
            if stop_event.is_set() or not target.foreground_is_game():
                raise InterruptedError()
            tap_game_point(target, frame, (451, 725))
    return None


def read_joined_alliance(lines: list[dict]) -> str | None:
    tag = read_alliance(lines)
    controls = set(_text_in(lines, (140, 1138, 544, 1192)))
    return tag if len(controls & {"成员", "激励", "设置"}) >= 2 else None


def joined_tag_matches(image, lines, ocr, tag: str) -> bool:
    return read_joined_in_frame(image, lines, ocr) == tag


def read_joined_in_frame(image, lines, ocr) -> str | None:
    exact = read_joined_alliance(lines)
    if exact:
        return exact
    controls = set(_text_in(lines, (140, 1138, 544, 1192)))
    if len(controls & {"成员", "激励", "设置"}) < 2:
        return None
    if "联盟" not in _text_in(lines, (70, 0, 170, 60)):
        return None
    titles = _text_in(lines, (230, 84, 490, 139))
    if len(titles) != 1:
        return None
    if titles[0].startswith("["):
        header = re.match(r"^\[([A-Za-z0-9-]{1,16})\]", titles[0])
        if header and {"成员", "激励", "设置"} <= controls:
            return header[1]
        if re.match(r"^\[[A-Za-z0-9-]{3}[\u3400-\u9fff]", titles[0]):
            tight = np.asarray(image.crop((253, 95, 305, 132)), dtype=np.int16)
            bright = (tight.min(axis=2) > 140) & (np.ptp(tight, axis=2) < 54)
            glyphs = Image.fromarray(np.where(bright, 0, 255).astype(np.uint8))
            enlarged = glyphs.resize((glyphs.width * 4, glyphs.height * 4), Image.Resampling.LANCZOS)
            values = ocr(ImageOps.expand(enlarged, border=16, fill=255), "en-US")
            local = re.fullmatch(r"\[([A-Za-z0-9-]{3})\]", "".join(compact(row["text"]) for row in values))
            if local and titles[0].startswith(f"[{local[1]}"):
                return local[1]
        pixels = np.asarray(image.crop((257, 93, 338, 133)), dtype=np.int16)
        text = (pixels.min(axis=2) > 143) & (np.ptp(pixels, axis=2) < 48)
        isolated = Image.fromarray(np.where(text, 0, 255).astype(np.uint8))
        zoom = isolated.resize((243, 120), Image.Resampling.LANCZOS)
        values = ocr(ImageOps.expand(zoom, border=16, fill=255), "en-US")
        tag = re.match(r"^\[([A-Za-z0-9-]{1,16})\]", "".join(compact(row["text"]) for row in values))
        if tag and titles[0].startswith(f"[{tag[1]}"):
            return tag[1]
    tail = re.match(r"^([A-Za-z0-9-]{2})\]", titles[0])
    head = re.match(r"^\[([A-Za-z0-9-]{2})(?:[A-Za-z0-9-][Il|])?(?=[\u3400-\u9fff])", titles[0])
    if not tail and not head:
        return None
    for box, size, pattern in (
        ((261, 99, 321, 130), (180, 93), r"\[([A-Za-z0-9-]{3})\]?"),
        ((252, 93, 320, 134), (272, 164), r"\[([A-Za-z0-9-]{3})\]"),
    ):
        crop = image.crop(box).resize(size, Image.Resampling.LANCZOS)
        values = [compact(line["text"]) for line in ocr(crop, "en-US")]
        local = re.fullmatch(pattern, values[0]) if len(values) == 1 else None
        if local and ((tail is not None and local[1][1:] == tail[1])
                      or (head is not None and local[1][:2] == head[1])):
            return local[1]
    return None


def wait_for_alliance(deadline, stop_event, probe, *, clock=time.monotonic) -> bool:
    while not stop_event.is_set():
        if probe():
            return True
        remaining = deadline - clock()
        if remaining <= 0:
            return False
        stop_event.wait(min(remaining, APPLICATION_POLL))
    raise InterruptedError()


def observe_alliance_application(
    target, ocr, stop_event, tag: str, navigation: set[str], *, confirmed: bool,
) -> str | None:
    if not target.foreground_is_game():
        return None
    _, image, lines = _alliance_frame(target, ocr, stop_event)
    if joined_tag_matches(image, lines, ocr, tag):
        _, fresh_image, fresh = _alliance_frame(target, ocr, stop_event)
        return "joined" if joined_tag_matches(fresh_image, fresh, ocr, tag) else None
    if confirmed and is_alliance_relocation_prompt(lines) and "relocation" not in navigation:
        frame, _ = _wait_alliance_page(
            target, ocr, stop_event, lambda _im, current: is_alliance_relocation_prompt(current),
            "迁城提示未稳定")
        navigation.add("relocation")
        tap_verified_transition(target, stop_event, frame, (622, 148))
        return None
    if confirmed and is_inactive_alliance_leave_warning(lines) and "post_join_warning" not in navigation:
        navigation.add("post_join_warning")
        dismiss_inactive_alliance_warning(target, ocr, stop_event)
        _, first_image, first = _alliance_frame(target, ocr, stop_event)
        _, second_image, second = _alliance_frame(target, ocr, stop_event)
        return "joined" if (joined_tag_matches(first_image, first, ocr, tag)
                            and joined_tag_matches(second_image, second, ocr, tag)) else None
    if is_game_root(lines) and "alliance_home" not in navigation:
        frame, _, fresh = _alliance_frame(target, ocr, stop_event)
        if not is_game_root(fresh) or stop_event.is_set():
            return None
        if not target.foreground_is_game():
            return None
        navigation.discard("back_no_alliance")
        navigation.add("alliance_home")
        tap_game_point(target, frame, (498, 1138))
        _, first_image, first = _alliance_frame(target, ocr, stop_event)
        _, second_image, second = _alliance_frame(target, ocr, stop_event)
        return "joined" if (joined_tag_matches(first_image, first, ocr, tag)
                            and joined_tag_matches(second_image, second, ocr, tag)) else None
    if confirmed and is_unaffiliated_alliance_page(lines) and "back_no_alliance" not in navigation:
        frame, _, fresh = _alliance_frame(target, ocr, stop_event)
        if is_unaffiliated_alliance_page(fresh) and not stop_event.is_set() and target.foreground_is_game():
            navigation.discard("alliance_home")
            navigation.add("back_no_alliance")
            tap_game_point(target, frame, (37, 36))
            return None
    dialog = read_alliance_application(image, lines, ocr)
    if dialog and dialog.tag == tag and dialog.status in {"pending", "gray"}:
        frame, fresh_image, fresh_lines = _alliance_frame(target, ocr, stop_event)
        if read_alliance_application(fresh_image, fresh_lines, ocr) == dialog:
            if stop_event.is_set():
                raise InterruptedError()
            if confirmed and "close_info" not in navigation and target.foreground_is_game():
                navigation.add("close_info")
                tap_game_point(target, frame, (620, 183))
            return "pending"
    if confirmed and alliance_search_field(lines) == tag.upper() and "back_search" not in navigation:
        frame, _, fresh = _alliance_frame(target, ocr, stop_event)
        if (alliance_search_field(fresh) == tag.upper() and not stop_event.is_set()
                and target.foreground_is_game()):
            navigation.add("back_search")
            tap_game_point(target, frame, (37, 36))
    if confirmed and is_alliance_settings(lines) and "back_management" not in navigation:
        frame, _, fresh = _alliance_frame(target, ocr, stop_event)
        if is_alliance_settings(fresh) and not stop_event.is_set() and target.foreground_is_game():
            navigation.add("back_management")
            tap_game_point(target, frame, (37, 36))
    return None


@dataclass(frozen=True)
class AllianceVisit:
    joined: bool
    message: str
    can_return_for_key: bool = False


def enter_route_alliance(
    target, ocr, stop_event, run: dict, tag: str, save, *, leave_current: bool,
    notify=None, on_timeout=None, return_by: datetime | None = None, rapid_rate: int | None = None, verified_root=None,
    exit_cutoff=None,
) -> AllianceVisit:
    applications = run.setdefault("applications", {})
    navigation = set()

    def remember(confirmed, *, method="application"):
        applications[tag] = {
            "started_at": time.time(), "state": "waiting", "confirmed": confirmed, "method": method,
        }
        try:
            save()
        except (OSError, ValueError, RuntimeError):
            applications.pop(tag)
            raise

    def deadline_passed() -> bool:
        return return_by is not None and datetime.now(SHANGHAI) >= return_by

    if deadline_passed():
        return AllianceVisit(False, f"[{tag}] 已到钥匙返回截止时间")
    record = applications.get(tag)
    if record is None or record["state"] == "joined" or leave_current:
        if leave_current and not re.fullmatch(r"[A-Za-z0-9-]{1,16}", tag):
            raise ValueError("请先填写游戏方括号里的联盟短标签")
        root = {"verified_root": verified_root} if verified_root is not None else {}
        if exit_cutoff is not None:
            root["exit_cutoff"] = exit_cutoff
        if notify is not None:
            root["notify"] = notify
        if prepare_alliance_route(target, ocr, stop_event, tag, leave_current=leave_current, **root):
            if record and record["state"] != "joined":
                record["state"] = "joined"
                save()
            return AllianceVisit(True, f"当前已在 [{tag}]")
        if record and record["state"] == "joined":
            applications.pop(tag)
            record = None
    if record is None:
        if deadline_passed():
            return AllianceVisit(False, f"[{tag}] 已到钥匙返回截止时间")
        try:
            listing = start_alliance_application(target, ocr, stop_event, tag, remember)
        except (OSError, AdbError):
            if tag not in applications:
                raise
            listing = None
        if listing:
            if rapid_rate is not None and listing.access == "可直接加入":
                seconds = RAPID_JOIN_DURATION
                if return_by is not None:
                    seconds = min(seconds, (return_by - datetime.now(SHANGHAI)).total_seconds())
                if seconds <= 0:
                    return AllianceVisit(False, f"[{tag}] 已到钥匙返回截止时间")
                return run_rapid_join(target, ocr, stop_event, run, tag, save, rate=rapid_rate,
                                      duration=seconds, notify=notify, on_timeout=on_timeout, confirm_by=return_by)
            if listing.access == "可直接加入" and listing.members < listing.capacity:
                join_available_alliance(target, ocr, stop_event, tag, lambda: remember(False, method="direct"))
                applications[tag]["state"] = "joined"
                save()
                return AllianceVisit(True, f"已进入 [{tag}]")
            full = " · 已满员" if listing.members >= listing.capacity else ""
            return AllianceVisit(False, f"[{tag}] {listing.members}/{listing.capacity} · {listing.access}{full}",
                                 can_return_for_key=bool(full))
        record = applications[tag]

    def probe():
        try:
            observed = observe_alliance_application(
                target, ocr, stop_event, tag, navigation, confirmed=record["confirmed"])
        except (OSError, AdbError, ValueError):
            return False
        if stop_event.is_set():
            raise InterruptedError()
        if observed == "pending" and not record["confirmed"]:
            record["confirmed"] = True
            save()
            if notify:
                notify(f"[{tag}] 已确认申请送出，正在核对入盟。")
        return observed == "joined"

    if record.get("method") == "direct" or record["state"] == "timed_out":
        if not probe():
            if record.get("method") == "direct" and record["state"] == "waiting" and rapid_rate is not None:
                remaining = RAPID_JOIN_DURATION - max(0, time.time() - record["started_at"])
                if return_by is not None:
                    remaining = min(remaining, (return_by - datetime.now(SHANGHAI)).total_seconds())
                if remaining > 0:
                    # Rearm only if the exact unaffiliated search and its green Join button are verified again.
                    return run_rapid_join(target, ocr, stop_event, run, tag, save, rate=rapid_rate,
                                          duration=remaining, notify=notify, on_timeout=on_timeout, confirm_by=return_by)
            return AllianceVisit(False, f"[{tag}] 仍未确认入盟，请查看游戏中的结果。",
                                 can_return_for_key=record["state"] == "timed_out")
    else:
        elapsed = max(0, time.time() - record["started_at"])
        remaining = max(0, APPLICATION_TIMEOUT - elapsed)
        if return_by is not None:
            remaining = min(remaining, max(0, (return_by - datetime.now(SHANGHAI)).total_seconds()))
        if notify:
            notify(f"[{tag}] 正在核对申请和入盟。")
        if not wait_for_alliance(time.monotonic() + remaining, stop_event, probe):
            if stop_event.is_set():
                raise InterruptedError()
            if deadline_passed() and time.time() - record["started_at"] < APPLICATION_TIMEOUT:
                return AllianceVisit(False, f"[{tag}] 到返回截止仍未确认入盟")
            record["state"] = "timed_out"
            save()
            message = (f"[{tag}] 的申请已提交，3 分钟内未确认进入联盟。请查看游戏中的审核结果。"
                       if record["confirmed"] else
                       f"[{tag}] 在 3 分钟内未确认申请结果或入盟，请打开游戏核对。")
            if on_timeout:
                on_timeout(message)
            return AllianceVisit(False, message, can_return_for_key=True)
    record["state"] = "joined"
    save()
    return AllianceVisit(True, f"已进入 [{tag}]")


def occupation_complete(occupied: set[tuple[str, int]], stop: dict) -> bool:
    return bool(stop["targets"]) and all(
        (target["kind"], target["number"]) in occupied for target in stop["targets"]
    )


def registration_matches(image, lines, ocr, stop: dict) -> bool:
    if not stop.get("all_registered"):
        return True
    registered = read_registered_targets(image, lines, ocr)
    return registered is not None and set(registered) == {
        (target["kind"], target["number"]) for target in stop["targets"]
    }


def verify_occupation_view(target, ocr, stop_event, stop: dict):
    _, image, lines = _alliance_frame(target, ocr, stop_event)
    count = read_registered_count(image, lines, ocr)
    if count is not None and count > len(TARGET_CARD_LEFTS):
        registered, occupied = scan_registration_carousel(target, ocr, stop_event, count)
        required = {(entry["kind"], entry["number"]) for entry in stop["targets"]}
        if not required <= set(registered) or (stop.get("all_registered") and required != set(registered)):
            raise PageNotVerified("路线目标与本轮报名不符")
        return occupied

    first = read_occupation(image, lines, ocr)
    first_registered = registration_matches(image, lines, ocr, stop)
    _, image, lines = _alliance_frame(target, ocr, stop_event)
    second = read_occupation(image, lines, ocr)
    if first is None or second is None:
        raise PageNotVerified("请打开常规活动 → 堡垒争夺，确保底部目标卡片完整可见")
    if first != second:
        raise PageNotVerified("两次画面的占领状态不同，请等页面稳定后再检查")
    if not first_registered or not registration_matches(image, lines, ocr, stop):
        raise PageNotVerified("请核对报名数量和全部目标卡片")
    return second


def capture_reward(target, ocr) -> tuple[Image.Image, RewardMail | None]:
    frame = target.screenshot(timeout=6)
    image = normalize_frame(frame)
    return frame, read_mail(image, ocr(image), ocr)


def claim_reward(target, frame: Image.Image) -> None:
    tap_game_point(target, frame, CLAIM_POINT)


def tap_game_point(target, frame: Image.Image, normalized_point: tuple[int, int]) -> None:
    point = map_content_point(normalized_point, REFERENCE, frame)
    target.shell(["input", "tap", str(point[0]), str(point[1])], timeout=5)


def tap_verified_transition(target, stop_event, frame, point, *, key_exit_cutoff=None) -> None:
    if stop_event.is_set() or not target.foreground_is_game():
        raise InterruptedError()
    _check_key_exit_window(key_exit_cutoff)
    tap_game_point(target, frame, point)


def game_screen_picture(image):
    visible = [name for name, matches in (
        ("mail", mail_list_picture), ("activity", regular_activity_picture), ("root", game_root_picture),
    ) if matches(image)]
    return visible[0] if len(visible) == 1 else None


def open_game_screen(target, ocr, stop_event, entry: str) -> tuple[Image.Image, list[dict]]:
    def read():
        if stop_event.is_set():
            raise InterruptedError()
        frame = target.screenshot(timeout=6)
        image = normalize_frame(frame)
        page = game_screen_picture(image)
        if page:
            return frame, image, page, None
        lines = ocr(image)
        if is_regular_activity(lines):
            page = "activity"
        elif is_mail_list(lines):
            page = "mail"
        else:
            lines = with_game_navigation(image, lines, ocr)
            page = "root" if is_game_root(lines) else None
        return frame, image, page, lines

    def tap(frame, point):
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        tap_game_point(target, frame, point)

    def await_page(expected):
        deadline = time.monotonic() + RECOVERY_SECONDS
        previous = False
        while time.monotonic() < deadline:
            frame, image, page, lines = read()
            visible = page == expected
            if visible and previous:
                return frame, image, page, lines
            previous = visible
            stop_event.wait(0.08)
        raise PageNotVerified("页面未按预期切换")

    frame, image, page, lines = read()
    if entry == "activity" and page == "mail":
        frame, image, page, lines = read()
        if page != "mail":
            raise PageNotVerified("联盟邮件页面发生变化")
        tap(frame, (636, 36))
        try:
            frame, image, page, lines = await_page("root")
        except PageNotVerified:
            def destination(fresh, rows):
                if is_mail_list(rows):
                    return "mail"
                if is_game_root(with_game_navigation(fresh, rows, ocr)):
                    return "root"
                return None

            frame, visible = _wait_alliance_page(target, ocr, stop_event, destination,
                                                 "无法确认邮件页是否已退出",
                                                 identify_image=lambda im: state if (state := game_screen_picture(im))
                                                 in {"mail", "root"} else None)
            if visible == "mail":
                tap_verified_transition(target, stop_event, frame, (37, 36))
            frame, image, page, lines = await_page("root")
    if entry == "mail" and page == "activity":
        frame, image, page, lines = read()
        if page != "activity":
            raise ValueError("常规活动画面发生变化")
        tap(frame, (37, 36))
        frame, image, page, lines = await_page("root")
    if page != entry:
        point = root_entry(image, lines or [], entry)
        for _ in range(5):
            frame, image, page, lines = read()
            fresh = root_entry(image, lines or [], entry)
            if fresh is not None and fresh == point:
                break
            point = fresh
            stop_event.wait(.08)
        else:
            raise PageNotVerified("主城或野外的目标入口未确认")
        tap(frame, point)
        frame, image, page, lines = await_page(entry)
    if entry == "mail" and not alliance_mail_selected(image, lines or []):
        frame, image, page, lines = read()
        if page != "mail" or (lines is not None and "联盟" not in _text_in(lines, (165, 78, 268, 138))):
            raise ValueError("请打开邮件的联盟标签")
        if not alliance_mail_selected(image, lines or []):
            tap(frame, (212, 107))
            for _ in range(3):
                _, image, _, lines = read()
                if alliance_mail_selected(image, lines or []):
                    break
            else:
                raise ValueError("联盟邮件标签未确认")
    return image, ocr(image) if lines is None else lines


class MailNotYetVisible(ValueError):
    pass


class MailClaimUnconfirmed(ValueError):
    pass


def open_recent_victory_mail(
    target, ocr, stop_event, since: datetime, known: set[datetime], *, expected=None, repeatable=frozenset(),
    arrival_windows=(),
):
    """Open one visible candidate; the detail header remains the claim gate."""
    open_game_screen(target, ocr, stop_event, "mail")
    reviewed = set()
    banner_row = (176, None, None)

    def within_arrival_window(stamp):
        return not arrival_windows or any(start <= stamp <= end for start, end in arrival_windows)

    def row(image, lines):
        if not alliance_mail_selected(image, lines):
            return None
        candidates = []
        for line in lines:
            title = fortress_reward_title(line["text"])
            if not title or not line.get("words"):
                continue
            position = line["words"][0]
            x, y = position["x"], round(position["y"])
            if 140 < x < 215 and 156 < y < 1070:
                candidates.append((y, title))
        choices = []
        stamped = [(y, title, mail_row_stamp(image, lines, y, ocr)) for y, title in candidates]
        victory_times = {stamp for _, title, stamp in stamped if title in FORTRESS_MAIL and stamp is not None}
        for y, title, stamp in stamped:
            victory = title in FORTRESS_MAIL
            if not victory and (stamp is None or stamp in known or stamp in victory_times):
                continue
            gift = control_gift_visible(image, y)
            if stamp is not None and (stamp < since or (stamp in known and not (stamp in repeatable and gift))):
                continue
            if stamp is not None and not within_arrival_window(stamp):
                continue
            if expected is not None and stamp != expected:
                continue
            if (y, title, stamp) not in reviewed:
                choices.append((not gift, stamp is None, stamp or since, y, title, stamp))
        if choices:
            return min(choices)[3:]
        if expected is None and banner_row not in reviewed and victory_banner_top_row_visible(image):
            return banner_row
        return None

    for _ in range(3):
        try:
            frame, (y, title, stamp) = _wait_alliance_page(
                target, ocr, stop_event, row, "未看到本次入盟后的胜利邮件")
        except PageNotVerified as exc:
            raise MailNotYetVisible(str(exc)) from exc
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        from_banner = (y, title, stamp) == banner_row
        if from_banner:
            tap_verified_transition(target, stop_event, frame, (312, y))
        else:
            tap_game_point(target, frame, (312, y + 36))

        def detail(image, lines):
            if from_banner and reward_detail_titles(lines) == {CONTROL_MAIL}:
                return "control"
            return read_mail(image, lines, ocr)

        try:
            frame, mail = _wait_alliance_page(
                target, ocr, stop_event, detail, "胜利邮件详情或右上角发件时间未确认")
        except PageNotVerified:
            if not from_banner:
                raise
            _wait_alliance_page(target, ocr, stop_event, alliance_mail_selected, "横幅下打开邮件未确认")
            reviewed.add(banner_row)
            continue
        if not from_banner and mail.title != title:
            raise PageNotVerified("邮件列表与详情标题不一致")
        if (isinstance(mail, RewardMail) and (not from_banner or mail.title in FORTRESS_MAIL)
                and since <= mail.stamp <= datetime.now(SHANGHAI)
                and within_arrival_window(mail.stamp)
                and (mail.stamp not in known or (mail.title in FORTRESS_MAIL
                     and mail.stamp in repeatable and not mail.claimed))
                and (expected is None or mail.stamp == expected)):
            return frame, mail
        reviewed.add((y, title, stamp))
        tap_verified_transition(target, stop_event, frame, (37, 36))
        _wait_alliance_page(target, ocr, stop_event, alliance_mail_selected, "返回联盟邮件列表未确认")
    raise MailNotYetVisible("本轮胜利邮件尚未在联盟列表确认")


def open_fortress_activity(target, ocr, stop_event, *, notify=None) -> tuple[Image.Image, list[dict]]:
    image, lines = open_game_screen(target, ocr, stop_event, "activity")
    strip_box = (20, 95, 650, 167)
    toward_earlier = False
    before_swipe = None
    blocked = set()
    wider_swipes = set()
    selection_retried = False

    for _ in range(12):
        if fortress_activity_picture(image) or is_fortress_activity(lines):
            return image, lines
        strip = np.asarray(image.crop(strip_box), dtype=np.int16)
        settle_by = time.monotonic() + RECOVERY_SECONDS
        while time.monotonic() < settle_by:
            if stop_event.is_set():
                raise InterruptedError()
            frame = target.screenshot(timeout=6)
            fresh = normalize_frame(frame)
            fresh_strip = np.asarray(fresh.crop(strip_box), dtype=np.int16)
            still = np.abs(strip - fresh_strip).mean() < 3
            moved = before_swipe is None or np.abs(fresh_strip - before_swipe).mean() >= 3
            if still and moved:
                if before_swipe is not None:
                    wider_swipes.discard(toward_earlier)
                break
            strip = fresh_strip
            stop_event.wait(min(0.08, max(0, settle_by - time.monotonic())))
        else:
            if before_swipe is not None and np.abs(strip - before_swipe).mean() < 3:
                if toward_earlier not in wider_swipes:
                    wider_swipes.add(toward_earlier)
                else:
                    blocked.add(toward_earlier)
                if len(blocked) == 2:
                    raise PageNotVerified("活动标签双向滑动未确认")
            else:
                raise PageNotVerified("活动栏持续移动，标签未确认")
        if stop_event.is_set() or not target.foreground_is_game():
            raise InterruptedError()
        if fortress_activity_picture(fresh):
            return fresh, ocr(fresh)
        point = fortress_tab_point(fresh, [])
        if point is None:
            lines = ocr(fresh)
            if is_fortress_activity(lines):
                return fresh, lines
            point = fortress_tab_point(fresh, lines)
        if stop_event.is_set():
            raise InterruptedError()
        if point is not None:
            def activity_location(image, lines):
                if fortress_activity_picture(image) or is_fortress_activity(lines):
                    return "open", None
                fresh_point = fortress_tab_point(image, lines)
                if fresh_point:
                    return "tab", fresh_point
                return None

            try:
                frame, (location, current_point) = _wait_alliance_page(
                    target, ocr, stop_event, activity_location, "堡垒争夺标签位置未稳定",
                    identify_image=lambda image: activity_location(image, []))
                if location == "tab":
                    tap_verified_transition(target, stop_event, frame, current_point)
                    frame, _ = _wait_alliance_page(
                        target, ocr, stop_event, lambda _im, current: is_fortress_activity(current),
                        "堡垒争夺页面未确认", identify_image=fortress_activity_picture)
            except PageNotVerified:
                if selection_retried:
                    raise
                selection_retried = True
                image = normalize_frame(target.screenshot(timeout=6))
                lines = ocr(image)
                before_swipe = None
                continue
            image = normalize_frame(frame)
            return image, ocr(image)
        if not (regular_activity_picture(fresh) or is_regular_activity(lines)):
            break
        if toward_earlier in blocked:
            previous_direction = "从左往右" if toward_earlier else "从右往左"
            toward_earlier = not toward_earlier
            if notify:
                notify(f"常规活动标签 · {previous_direction}划了两次，活动栏未移动，反向找堡垒争夺")
        if toward_earlier in wider_swipes:
            left, right = (108, 334) if toward_earlier else (565, 339)
        else:
            left, right = (113, 287) if toward_earlier else (560, 386)
        start = map_content_point((left, 125), REFERENCE, frame)
        end = map_content_point((right, 125), REFERENCE, frame)
        if notify:
            direction = "从左往右" if left < right else "从右往左"
            notify(f"常规活动标签 · {direction}滑动")
        target.shell(["input", "swipe", *map(str, (*start, *end, 460))], timeout=5)
        before_swipe = fresh_strip
        stop_event.wait(0.32)
        image = normalize_frame(target.screenshot(timeout=6))
        lines = ocr(image)
    raise PageNotVerified("尚未找到堡垒争夺标签，请在常规活动中核对")


def collect_reward(target, ocr, stop_event, record, *, claim: bool,
                   verified: tuple[Image.Image, RewardMail] | None = None, on_claimed=None) -> RewardMail:
    """Require two agreeing reads and persist intent before a single input."""
    if stop_event.is_set():
        raise InterruptedError()
    if verified is None:
        _, first = capture_reward(target, ocr)
        frame, second = capture_reward(target, ocr)
        if first is None or first != second:
            raise ValueError("请打开本联盟的胜利邮件详情，等待标题、右上角发件时间和领取状态清晰")
    else:
        frame, first = verified
    if stop_event.is_set():
        raise InterruptedError()

    def complete(confirmed_frame, mail):
        record(mail, "claimed")
        if on_claimed is not None:
            on_claimed(confirmed_frame)
        return mail

    if first.claimed:
        return complete(frame, first)
    if not claim:
        raise ValueError("这封邮件尚未领取，请核对后使用「领取当前邮件」")
    if not target.foreground_is_game():
        raise ValueError("游戏不在 Android 前台")
    record(first, "pending")
    if stop_event.is_set():
        raise InterruptedError()
    if first.claim_point == CLAIM_POINT:
        claim_reward(target, frame)
    else:
        tap_game_point(target, frame, first.claim_point)
    for attempt in range(2):
        deadline = time.monotonic() + RECOVERY_SECONDS
        while time.monotonic() < deadline:
            if stop_event.is_set():
                raise InterruptedError()
            confirmed_frame, observed = capture_reward(target, ocr)
            if observed == RewardMail(first.stamp, first.title, True, first.claim_point):
                return complete(confirmed_frame, observed)
            stop_event.wait(min(0.08, max(0, deadline - time.monotonic())))
        if attempt:
            break

        def same_mail(image, lines):
            mail = read_mail(image, lines, ocr)
            if mail and (mail.title, mail.stamp, mail.claim_point) == (first.title, first.stamp, first.claim_point):
                return mail
            return None

        try:
            frame, observed = _wait_alliance_page(target, ocr, stop_event, same_mail, "未确认同一封胜利邮件")
        except PageNotVerified as exc:
            raise MailClaimUnconfirmed("领取结果未确认，无法复核同一封胜利邮件") from exc
        if observed.claimed:
            return complete(frame, observed)
        tap_verified_transition(target, stop_event, frame, observed.claim_point)
    raise MailClaimUnconfirmed("领取结果未确认，等待游戏显示「已领取」")
