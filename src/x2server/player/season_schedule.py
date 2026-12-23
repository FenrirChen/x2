"""Repeating 35-day seasons with the historical November closure."""
import os
from datetime import datetime, timedelta, timezone

ANCHOR = int(datetime(2026,10,13,tzinfo=timezone(timedelta(hours=8))).timestamp())
DURATION = 35 * 86400
# Keep the missed November slot closed. Shift the next rotation by one slot.
# Local playtest shortens only the closed gap. Keep the original instance
# keys so restarting with a different calendar cannot duplicate rewards.
_ADVANCE = 86400 if os.getenv('X2_LOCAL_MOON_DAY_ONE') == '2026-12-21' else 0
MOON_START = ANCHOR + 2 * DURATION - _ADVANCE
MOON_END = MOON_START + DURATION
LEISURE_START = MOON_END
LEISURE_END = LEISURE_START + DURATION
# Same order as BattlePassModule.GetBattlePassSeason's native groups 16/23/34.
SEASONS = (
    {'key':'origin','name':'起源悖论','activity':74001,'ticket':1202901,'implemented':True},
    {'key':'moon','name':'月相明暗','activity':74004,'ticket':1202902,'implemented':True},
    {'key':'leisure','name':'暇裕时光','activity':74007,'ticket':1202903,'implemented':True},
)


def origin_start(cycle):
    return ANCHOR if cycle == 0 else LEISURE_END + (cycle - 1) * 3 * DURATION


def current_season(now):
    if now < ANCHOR:
        return None
    if now < MOON_START:
        index = (int(now) - ANCHOR) // DURATION
        start = ANCHOR + index * DURATION
        end = min(start + DURATION, MOON_START)
    else:
        index = 2 + (int(now) - MOON_START) // DURATION
        start = MOON_START + (index - 2) * DURATION
        end = start + DURATION
    # Index 1 was missed. Index 2 is the first playable moon season.
    slot = index - int(now >= MOON_START)
    result = dict(SEASONS[slot % len(SEASONS)])
    if index == 1:
        result.pop('activity')
        result['implemented'] = False
    result.update(index=index, cycle=slot//len(SEASONS), start=start, end=end)
    return result
