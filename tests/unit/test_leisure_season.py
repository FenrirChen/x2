import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.unit.test_origin_season import env
from tests.unit.test_battle import packet, request
from tests.unit.test_season_protocol_tasks import task, ctx
from tests.unit.test_season_sealed_rifts import checkout
from x2server.messages.activity import ACTIVITY_SCHEMAS
from x2server.messages.battle import CHECKOUT, OUTSIDE_ITEM
from x2server.player.battle import BattleService
from x2server.player.economy import UnresolvedEconomy
from x2server.player.season import SeasonService
from x2server.player.season_schedule import LEISURE_START, LEISURE_END
from x2server.player.system_mail import deliver_daily_welfare


@pytest.fixture
def leisure(env):
    env[1].clock = lambda: LEISURE_START
    return env


def enter(s, battle, session, config, rid):
    sid = s.configs[config]['SectionGroup'][0]
    row = s.sections[sid]
    data = request()
    data.update(missionId=sid, chapter=config, sceneId=row['Maps'][0])
    result = asyncio.run(battle.enter(session, packet(data, rid)))
    assert result.values['result'] == 10, result.values
    return sid, row


def test_calendar_and_shop(leisure):
    store, e, s = leisure
    tz = timezone(timedelta(hours=8))
    assert LEISURE_START == datetime(2027, 1, 26, tzinfo=tz).timestamp()
    assert LEISURE_END == datetime(2027, 3, 2, tzinfo=tz).timestamp()
    assert s.active(1) and s.calendar()['activity_id'] == 74007
    rows = [ACTIVITY_SCHEMAS['ActivityData'].decode(v) for v in s.activity_values()]
    assert [(r['actId'], r['param1']) for r in rows] == [(74007, [10002]), (74008, [875])]
    assert rows[1]['param4'] == [1202903]
    assert rows[0]['activityTaps'] == 'SeasonEquipIcon/S2'
    for _ in range(2):
        deliver_daily_welfare(store, LEISURE_START)
    mail = store.db.execute("SELECT attachments FROM player_mail WHERE source_key LIKE 'daily_season_ticket:%'")
    assert [json.loads(r[0]) for r in mail] == [{'1202903': 10}]
    with e.transaction():
        e._grant(1, 'coins', {1237998: 80})
    assert len(s.shop.listing(1)['goods']) == 9
    req = dict(shopId=875, goodsId=1993801, buyNum=1)
    assert s.shop.buy(1, req, 'one')['itemId'] == 1202903
    assert s.shop.buy(1, req, 'one')['hasBuyTimes'] == 1
    key = s.instance
    e.clock = lambda: LEISURE_END - 1
    assert s.instance == key
    e.clock = lambda: LEISURE_END
    assert s.ACTIVITY == 74001 and s.active(1) and s.instance != key
    assert s.calendar()['start_sec'] == LEISURE_END


def test_pass_and_rewards(leisure):
    store, e, s = leisure
    assert len(s.achievements) == 66 and len(s.tasks) == 36
    assert set(s.levels) == set(range(1001, 1401))
    assert len(s.sections) == 1195
    assert set(s.sections) <= set(e.entry_catalog.sections) & set(e.section_rewards.sections)
    groups = {v for r in s.levels.values() for k, v in r.items() if k.startswith('GiftGroup')}
    groups.update(v for r in [*s.tasks.values(), *s.achievements.values()] for v in r['GiftGroup'])
    assert len(groups) == 376
    for g in groups:
        assert e.gifts([g], allow_daily_random=True)
    with e.transaction():
        s.operate(1, 'SignBattlePass', {}, 'daily')
        e._grant(1, 'pass', {1291001: 400000})
        s.operate(1, 'ReceiveBattlePass', {'configIds': []}, 'all')
    state = s.state(1)
    assert len(state['levels_claimed']) == 400
    assert state['items_obtained']['1222204'] == 1
    assert state['items_obtained']['1290020'] >= 1
    assert len(s.shop.listing(1)['goods']) == 53


def test_trial_boxes_and_refund(leisure):
    store, e, s = leisure
    battle, session = BattleService(store, e), ctx()
    with e.transaction():
        snap = store.get(1)['snapshot']
        snap['mobility']['power'] = 300
        e.save_snapshot(1, snap)
        e._grant(1, 'old', {1202902: 100})
    with pytest.raises(UnresolvedEconomy):
        s.admission(1, 2192001)
    with e.transaction():
        e._grant(1, 'new', {1202903: 5})
        state = s.state(1)
        state['selected_tasks'] = [6008001, 6008025]
        s.write(1, state)
    for i in range(6):
        sid, row = enter(s, battle, session, 2092001, 100+i)
        result, req = checkout(battle, session, sid, row, [(68701, 5), (68702, 5), (68701, 5)],
                               rid=200+i, success=i != 0)
        assert result.values['result'] == 10
        assert asyncio.run(battle.checkout(session, req)).values == result.values
    assert s.state(1)['stats']['park_boxes'] == 50
    assert task(s, 6008001)['taskStatus'] == 3
    assert task(s, 6008025)['taskStatus'] == 3
    with e.transaction():
        assert s.operate(1, 'SeasonAchvReward', {'achvId': 6007611}, 'boxes')['code'] == 10


def test_ultimate_free_no_drops(leisure):
    store, e, s = leisure
    battle, session = BattleService(store, e), ctx()
    with e.transaction():
        state = s.state(1)
        state['selected_tasks'] = [6008032, 6008001]
        s.write(1, state)
    with pytest.raises(UnresolvedEconomy):
        s.admission(1, 2193003 + 10)
    power = store.get(1)['snapshot']['mobility']['power']
    for i in range(3):
        sid, row = enter(s, battle, session, 2093001, 300+i)
        data = CHECKOUT.encode(dict(sectionId=sid, chapterId=row['ChapterID'], success=i != 0,
            fightTime=30, outsideItems=[OUTSIDE_ITEM.encode(dict(id=1202903, num=10))]))
        result = asyncio.run(battle.checkout(session, packet({'checkout': data}, 400+i, 'C2L_CheckoutMainMissionSign')))
        assert result.values['result'] == 10
    assert store.get(1)['snapshot']['mobility']['power'] == power
    assert not store.db.execute('SELECT 1 FROM inventory WHERE player_id=1 AND item_id=1202903').fetchone()
    assert task(s, 6008032)['taskStatus'] == 3 and task(s, 6008001)['taskProgress'] == 0
    assert s.state(1)['max_layer'] == 0
    assert SeasonService(e).mission_values(1)['maxChallengepassId'] == 2093001
    with pytest.raises(UnresolvedEconomy):
        s.admission(1, s.configs[2093003]['SectionGroup'][0])


def test_ultimate_all_layers(leisure):
    store, e, s = leisure
    battle, session = BattleService(store, e), ctx()
    with pytest.raises(UnresolvedEconomy), e.transaction():
        s.operate(1, 'BattlePassLevelReceiveReward', {'rewardId': 1}, 'early')
    assert len(s.awards) == 12
    for i in range(1, 101):
        sid, row = enter(s, battle, session, 2093000+i, 1000+i)
        result, _ = checkout(battle, session, sid, row, [], rid=2000+i)
        assert result.values['result'] == 10
        values = s.mission_values(1)
        assert values['maxChallengepassId'] == values['lastChallengepassId'] == 2093000+i
        assert values['maxSeasonId'] == 2092001 and values['maxPassId'] == 0
        for aid, award in s.awards.items():
            if award['Layer'] != 2093000 + i:
                continue
            msg = packet(dict(rewardId=aid), 3000+i, 'C2L_BattlePassLevelReceiveReward')
            result = asyncio.run(s.handle(session, msg))
            assert result.values['code'] == 10 and result.values['rewardId'] == aid
            assert asyncio.run(s.handle(session, msg)).values == result.values
            with pytest.raises(UnresolvedEconomy), e.transaction():
                s.operate(1, 'BattlePassLevelReceiveReward', {'rewardId': aid}, 'again')
    assert SeasonService(e).mission_values(1)['levelRewardList'] == list(range(1, 13))


def test_trial_equipment_and_expiry(leisure):
    from tests.unit.test_equipment_drop_delivery import reward_equips
    from x2server.messages.battle import FIGHT_DATA, FIGHT_HERO
    from x2server.messages.equipment import HERO_EQUIP
    from x2server.player.equipment import EquipmentService
    from x2server.player.hero import encode_hero_data
    from x2server.messages.core import HERO_DATA

    store, e, s = leisure
    battle, session = BattleService(store, e), ctx()
    gear = EquipmentService(store, e)
    with e.transaction():
        e._grant(1, 'ticket', {1202903: 1})
    sid, row = enter(s, battle, session, 2092001, 1)
    data = CHECKOUT.encode(dict(sectionId=sid, chapterId=row['ChapterID'], success=True, fightTime=30,
        outsideItems=[OUTSIDE_ITEM.encode(dict(id=1240001, num=1, quality=5, eNum=0))]))
    result = asyncio.run(battle.checkout(session, packet({'checkout': data}, 2, 'C2L_CheckoutMainMissionSign')))
    equip = reward_equips(result.values['rewardData'])[0]
    assert equip['seasonId'] == 74007
    wear = packet(dict(heroID=1003, equipID=equip['id'], optType=2), 3, 'C2L_DoEquip')
    assert asyncio.run(gear.handle(session, wear)).values['code'] == 10
    hero = store.get(1)['snapshot']['heroes'][0]
    assert not hero.get('equips') and hero['season_equips'][0]['equip_id'] == equip['id']
    req = request()
    req.update(missionId=2193001, chapter=2093001, sceneId=2293001)
    fight = asyncio.run(battle.enter(session, packet(req, 4)))
    wire = FIGHT_HERO.decode(FIGHT_DATA.decode(fight.values['data'])['fightHeros'][0])
    assert HERO_EQUIP.decode(wire['heroEquip'][0])['seasonId'] == 74007
    assert HERO_EQUIP.decode(gear.values(1)['equip'][0])['seasonId'] == 74007
    from x2server.player.bag_items import bag_pushes
    pushed = next(msg for msg in bag_pushes(e, 1) if msg.message_name == 'L2C_EquipUpdate')
    assert HERO_EQUIP.decode(pushed.values['equip'][0])['seasonId'] == 74007
    e.clock = lambda: LEISURE_END
    assert not HERO_DATA.decode(encode_hero_data(hero, season=s, player_id=1)).get('seasonEquips')
    assert HERO_EQUIP.decode(gear.values(1)['equip'][0])['seasonId'] == 0
    assert asyncio.run(gear.handle(session, wear)).values['code'] == 13


def test_special_hero_passives(leisure):
    from x2server.messages.battle import FIGHT_DATA, FIGHT_HERO, PROFILE_HERO
    store, e, s = leisure
    for unit, first in [(1022, 242941), (1028, 242940), (1040, 242942)]:
        assert s.battle_passives(2192001, unit) == [first, first+3]
        assert not s.battle_passives(2110801, unit)
    player = store.get(1)
    hero = dict(player['snapshot']['heroes'][0], id=1022)
    store.save_snapshot(1, dict(player['snapshot'], heroes=[hero]), player['revision'])
    req = request()
    req.update(missionId=2193001, chapter=2093001, sceneId=2293001,
               heros=[PROFILE_HERO.encode({'heroId': 1022, 'leader': 1})])
    fight = asyncio.run(BattleService(store, e).enter(ctx(), packet(req, 1)))
    assert fight.values['result'] == 10
    wire = FIGHT_HERO.decode(FIGHT_DATA.decode(fight.values['data'])['fightHeros'][0])
    assert wire['seasonUnitAttr'] == [242941, 242944]
