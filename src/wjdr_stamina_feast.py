"""Claim the free feast on a device whose caller already holds its lease."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageStat

from wjdr_backend import (
    BUILTIN_BEAST_RALLY_STAMINA_MORE_TITLE_ASSET,
    map_content_point,
    match_daily_city_entry,
    match_daily_city_wilderness_entry,
    match_daily_world_town_entry,
    match_template,
    resource_path,
)
from wjdr_daily_timer import _read_ocr_lines, consistent_countdown, parse_countdown_text

REFERENCE = (1440, 2560)


@dataclass(frozen=True)
class FeastPanel:
    state: str
    stamina: int
    countdown: int | None = None


@dataclass(frozen=True)
class FeastResult:
    claimed: bool
    note: str
    due_at: float | None = None


def _box(frame, bounds):
    return (*map_content_point(bounds[:2], REFERENCE, frame),
            *map_content_point(bounds[2:], REFERENCE, frame))


def _crop(frame, bounds):
    return frame.crop(_box(frame, bounds)).convert("RGB")


def _panel_close(frame):
    title, _ = match_template(
        frame, resource_path(BUILTIN_BEAST_RALLY_STAMINA_MORE_TITLE_ASSET),
        .985, REFERENCE, _box(frame, (545, 150, 900, 395)),
    )
    if title:
        close, _ = match_template(
            frame, resource_path("assets/beast_stamina_close_live.png"),
            .96, REFERENCE, _box(frame, (1245, 178, 1410, 360)),
        )
        return close
    return None


def _map_entry(frame):
    jar = np.asarray(_crop(frame, (16, 205, 79, 237)))
    r, g, b = jar.transpose(2, 0, 1)
    if np.mean((r > 110) & (r > b * 1.4) & (g > b * 1.15)) < .12:
        return None
    world, _ = match_daily_world_town_entry(frame, .90)
    if world or (match_daily_city_entry(frame, .90)[0]
                 and match_daily_city_wilderness_entry(frame, .90)[0]):
        return map_content_point((87, 214), REFERENCE, frame)
    return None


def _parse_panel(lines, *, green: bool, gray: bool) -> FeastPanel | None:
    text = ["".join(line.split()).replace("，", ",") for line in lines]
    if "丰盛的招待" not in text:
        return None
    quantities = [int(match[1].replace(",", "")) for line in text
                  if (match := re.fullmatch(r"(\d{1,7}|\d{1,3}(?:,\d{3}){1,2})/\d{1,4}", line))]
    if len(quantities) != 1:
        return None
    if green and "领取" in text:
        return FeastPanel("ready", quantities[0])
    timers = [seconds for line in text if (seconds := parse_countdown_text(line)) is not None]
    if gray and "下次补给" in text and len(timers) == 1:
        return FeastPanel("waiting", quantities[0], timers[0])
    return None


def _inspect(frame) -> FeastPanel | None:
    if not _panel_close(frame):
        return None
    pieces = (
        _crop(frame, (631, 503, 936, 574)),     # stamina counter
        _crop(frame, (323, 641, 629, 734)),     # feast title
        _crop(frame, (989, 642, 1350, 864)),    # claim or next-refill control
    )
    canvas = Image.new("RGB", (max(piece.width for piece in pieces) + 32,
                               sum(piece.height for piece in pieces) + 64), "white")
    top = 16
    for piece in pieces:
        canvas.paste(piece, (16, top))
        top += piece.height + 16
    r, g, b = ImageStat.Stat(_crop(frame, (1019, 748, 1081, 798))).mean
    return _parse_panel(
        _read_ocr_lines(canvas, timeout=2.5),
        green=g > 110 and g > 1.4 * r and g > 1.35 * b,
        gray=max(r, g, b) - min(r, g, b) < 50 and max(r, g, b) < 170,
    )


def run_stamina_feast(capture, tap, wait) -> FeastResult:
    """A verified waiting state never authorizes a tap on the feast row."""
    def pair(probe, seconds, agrees=lambda a, b: a == b):
        deadline = time.monotonic() + seconds
        previous = None
        while time.monotonic() < deadline and not wait(0):
            frame = capture()
            observed_at = time.time()
            observation = probe(frame)
            if previous is not None and observation is not None and agrees(previous[0], observation):
                return frame, observation, previous, observed_at
            previous = (observation, observed_at) if observation is not None else None
            if wait(.12):
                break
        return None

    opened = False

    def finish(result):
        if opened and not wait(0):
            close = pair(_panel_close, 2.0)
            if close and not wait(0):
                tap(*close[1])
        return result

    if not _panel_close(capture()):
        entry = pair(_map_entry, 2.4)
        if not entry or wait(0):
            return FeastResult(False, "未确认主城或野外的体力入口")
        tap(*entry[1])
        opened = True
    observation = pair(
        _inspect, 7.0,
        lambda first, second: first.state == second.state and first.stamina == second.stamina,
    )
    if not observation or wait(0):
        return FeastResult(False, "未确认「丰盛的招待」当前状态")
    frame, panel, (prior, prior_at), observed_at = observation
    if panel.state == "waiting":
        countdown = consistent_countdown(prior.countdown, panel.countdown, prior_at, observed_at)
        if countdown is None:
            return FeastResult(False, "下次补给倒计时未通过复核")
        remaining = countdown.due_at - time.time()
        if remaining > 5:
            return finish(FeastResult(False, "当前仍在补给倒计时，免费补给尚不可领", countdown.due_at))
        if wait(max(0, remaining)):
            return FeastResult(False, "已停止领取体力补给")
        ready = pair(lambda f: p if (p := _inspect(f)) and p.state == "ready" else None, 6.0)
        if not ready or wait(0):
            return FeastResult(False, "倒计时结束后尚未确认免费领取按钮")
        frame, panel = ready[:2]

    tap(*map_content_point((1159, 765), REFERENCE, frame))
    receipt = pair(
        lambda f: p if (p := _inspect(f)) and p.state == "waiting" and p.stamina > panel.stamina else None,
        8.0,
        lambda first, second: first.stamina == second.stamina,
    )
    if not receipt:
        return FeastResult(False, "已发出领取，到账结果未确认")
    _, after, (prior, prior_at), observed_at = receipt
    countdown = consistent_countdown(prior.countdown, after.countdown, prior_at, observed_at)
    due = countdown.due_at if countdown else None
    return finish(FeastResult(True, f"已领取 {after.stamina - panel.stamina} 体力", due))
