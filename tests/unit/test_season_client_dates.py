import pytest

from tests.unit.test_origin_season import env
from x2server.messages.activity import ACTIVITY_SCHEMAS
from x2server.player.season_schedule import ANCHOR, DURATION, MOON_START, LEISURE_START


@pytest.mark.parametrize('activity, start', [(74001, ANCHOR), (74004, MOON_START), (74007, LEISURE_START)])
def test_live_voucher_window(env, activity, start):
    store, economy, service = env
    end = start + DURATION
    now = start
    economy.clock = lambda: now
    decode = ACTIVITY_SCHEMAS['ActivityData'].decode
    for now in (start, end-1):
        rows = [decode(w) for w in service.activity_values()]
        assert rows[0]['actId'] == activity
        assert all((r['startTime'], r['endTime']) == (start, end) for r in rows)
        with economy.transaction():
            result = service.operate(1, 'BuyBattlePassLevel', {'buyCount': 1}, str(now))
        assert result['code'] == 10
    assert service.state(1)['bought_levels'] == 2
    now = end
    assert activity not in {decode(w)['actId'] for w in service.activity_values()}
