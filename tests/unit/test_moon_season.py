import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.unit.test_origin_season import env
from tests.unit.test_season_protocol_tasks import task
from tests.unit.test_season_sealed_rifts import checkout
from tests.unit.test_season_tower_skip import setup, enter
from x2server.messages.activity import ACTIVITY_SCHEMAS
from x2server.player.economy import UnresolvedEconomy
from x2server.player.season import SeasonService
from x2server.player.season_schedule import MOON_START, MOON_END, current_season
from x2server.player.system_mail import deliver_daily_welfare


@pytest.fixture
def moon(env):
    env[1].clock = lambda: MOON_START
    return env


def test_live_rollover(env):
    store, e, s = env
    old = s.instance
    with e.transaction():
        s.operate(1, 'SignBattlePass', {}, 'sign')
    tz = timezone(timedelta(hours=8))
    assert MOON_START == datetime(2026, 12, 22, tzinfo=tz).timestamp()
    assert MOON_END == datetime(2027, 1, 26, tzinfo=tz).timestamp()
    now = MOON_START - 1
    e.clock = lambda: now
    assert not s.active() and not s.activity_values()
    now += 1
    assert s.active(1) and s.instance != old and s.state(1)['exp'] == 0
    assert not SeasonService(e, enabled=False).active(1)
    assert s.calendar()['end_sec'] == MOON_END
    rows = [ACTIVITY_SCHEMAS['ActivityData'].decode(raw) for raw in s.activity_values()]
    assert [(r['actId'], r['param1'], r['activityGroup']) for r in rows] == [
        (74004, [10001], 23), (74006, [899], 23)]
    with e.transaction():
        s.operate(1, 'SignBattlePass', {}, 'sign')
    assert SeasonService(e).state(1)['exp'] == 680
    assert store.db.execute('SELECT activity_id FROM season_calendar WHERE instance_id=?',
                            (old,)).fetchone()[0] == 74001
    now = MOON_END - 1
    key = s.instance
    assert s.active(1) and s.ACTIVITY == 74004
    now += 1
    assert current_season(now)['key'] == 'leisure'
    assert s.instance not in (old, key) and s.CONFIG == 10002 and s.state(1)['exp'] == 0


def test_shop_and_mail(moon):
    store, e, s = moon
    for now in [MOON_START - 1, MOON_START, MOON_START, MOON_START + 86400]:
        deliver_daily_welfare(store, now)
    rows = store.db.execute("SELECT attachments FROM player_mail WHERE source_key LIKE 'daily_season_ticket:%'")
    assert [json.loads(r[0]) for r in rows] == [{'1202902': 10}] * 2
    assert s.shop.shop_id == 899 and len(s.shop.listing(1)['goods']) == 9
    with e.transaction():
        e._grant(1, 'coins', {1237998: 100})
    req = dict(shopId=899, goodsId=1988001, buyNum=2)
    result = s.shop.buy(1, req, 'buy')
    assert result['itemId'] == 1202902 and result['itemNum'] == 2
    assert s.shop.buy(1, req, 'buy')['hasBuyTimes'] == 2
    with pytest.raises(UnresolvedEconomy):
        s.shops['origin'].buy(1, dict(shopId=898, goodsId=1970101, buyNum=1), 'old')
    for i in range(1, 5):
        with e.transaction():
            e._grant(1, f'level:{i}', {1291001: 20000})
        assert len(s.shop.listing(1)['goods']) == 9 + 11 * i


def test_rewards_and_tasks(moon):
    store, e, s = moon
    assert set(s.levels) == set(range(501, 901))
    assert len(s.tasks) == 36 and len(s.achievements) == 66
    groups = {v for row in s.levels.values() for k, v in row.items() if k.startswith('GiftGroup')}
    groups.update(g for row in [*s.tasks.values(), *s.achievements.values()] for g in row['GiftGroup'])
    for group in groups:
        assert e.gifts([group], allow_daily_random=True), group
    with e.transaction():
        s.event(1, 'strengthen', 12, 0, 5)
    assert task(s, 6007055)['taskStatus'] == 3
    assert s.claim_task_response(1, 6007055, 'claim')['code'] == 10
    with e.transaction():
        e._grant(1, 'pass', {1291001: 400000})
        s.operate(1, 'ReceiveBattlePass', {'configIds': []}, 'claim-all')
    state = s.state(1)
    assert len(state['levels_claimed']) == 400
    assert state['items_obtained']['1221603'] == 1
    assert state['items_obtained']['1290020'] >= 1
    with pytest.raises(UnresolvedEconomy), e.transaction():
        s.operate(1, 'ReceiveBattlePass', {'configIds': [1]}, 'old')


def test_crystal_checkout(moon):
    store, e, s, battle, ctx = setup(moon, floor=1)
    assert len(s.sections) == 600 and len(s.configs) == 100
    with e.transaction():
        e._grant(1, 'moon-ticket', {1202902: 1})
    result, sid, row = enter(s, battle, ctx, 1, 1)
    assert result.values['result'] == 10
    response, request = checkout(battle, ctx, sid, row, [
        (68801, 2), (68804, 10), (68804, 10), (68805, 2), (68712, 3)])
    assert response.values['result'] == 10
    assert asyncio.run(battle.checkout(ctx, request)).values == response.values
    assert s.state(1)['stats']['purified_crystals'] == 10
    with e.transaction():
        for aid in [6007401, 6007412]:
            assert s.operate(1, 'SeasonAchvReward', {'achvId': aid}, str(aid))['code'] == 10

def test_gate_and_closure(moon):
    store, e, s = moon
    player = store.get(1)
    store.save_snapshot(1, dict(player['snapshot'], level=19), player['revision'])
    assert not s.active(1)
    with pytest.raises(UnresolvedEconomy):
        s.operate(1, 'SignBattlePass', {}, 'gate')
    with e.transaction():
        store.db.execute('UPDATE season_calendar SET closed=1 WHERE instance_id=?', (s.instance,))
    assert not SeasonService(e).active()


def test_protocol_entry_and_stale_shop(moon):
    from tests.unit.test_battle import packet
    from tests.unit.test_season_protocol_tasks import ctx
    from x2server.messages.season import SEASON_SCHEMAS
    from x2server.player.activity import ActivityService
    from x2server.player.activity_runtime import ActivityRuntime
    from x2server.player.mail import MailService
    from x2server.player.shop import ShopService

    store, e, s = moon
    session = ctx()
    e.activity = ActivityService(e)
    runtime = ActivityRuntime(e.activity, MailService(store, e))
    shop = ShopService(store, e)
    result = asyncio.run(runtime.handle(session, packet({'activityType': 4}, 1, 'C2L_ActivityShop')))
    goods = ACTIVITY_SCHEMAS['ActivityShopGoods'].decode(result.values['goodsList'][0])
    assert goods['shopId'] == 899 and len(goods['goods']) == 9
    for shop_id, code in [(898, 13), (899, 10)]:
        req = packet({'shopId': shop_id}, shop_id, 'C2L_ShopGoods')
        assert asyncio.run(shop.handle(session, req)).values['code'] == code
    req = packet({}, 4, 'C2L_QueryBattlePassInfo')
    result = asyncio.run(s.handle(session, req))
    assert len(result.values['rewardInfo']) == 400
    assert SEASON_SCHEMAS['BattlePassBaseInfo'].decode(result.values['baseInfo'])['configId'] == 10001


def test_expired_run_and_wrong_ticket(moon):
    store, e, s, battle, ctx = setup(moon, floor=1)
    sid = s.configs[2091001]['SectionGroup'][0]
    with pytest.raises(UnresolvedEconomy):
        s.admission(1, sid)
    with e.transaction():
        e._grant(1, 'one', {1202902: 1})
        s.bind_run(1, sid, 'december')
    e.clock = lambda: MOON_END
    with pytest.raises(UnresolvedEconomy), e.transaction():
        s.completed(1, 'december', True, 120)
    assert s.state(1)['max_layer'] == 0
