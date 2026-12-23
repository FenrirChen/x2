from datetime import datetime, timedelta, timezone

import pytest

from tests.unit.test_economy import env
from tests.unit.test_activity_runtime import runtime
from tests.unit.test_activity_rotation import activity
from x2server.player.activity_exchange import ActivityExchange
from x2server.player.economy import UnresolvedEconomy
from x2server.messages.activity import ACTIVITY_SCHEMAS


def test_upgrade_partial_same_day_pickups(activity):
    import json
    from x2server.player.daily_pickups import capped_pickups
    from x2server.player.task_calendar import task_period
    store, e, a, now = activity
    now[0] = a.rotation.bounds(18)[0] + 3600
    day = task_period(1, now[0])[0]
    with e.transaction():
        store.db.execute("INSERT INTO activity_state VALUES(1,0,'daily-pickups','sakura-letters',?)",
                         (json.dumps({'day': day, 'counts': {'1104027': 9, '1104008': 0}}),))
        for source, amount in [('battle:a', 4), ('sweep:b', 2), ('mail:c', 9)]:
            store.db.execute('INSERT INTO economy_grants(player_id,source,rewards,created_at) VALUES(1,?,?,?)',
                             (source, json.dumps({1290234: amount, 1290235: 1}), now[0]))
        loot = {1104027: 5, 1290234: 9, 1290235: 1}
        assert capped_pickups(e, 1, 'battle:new', loot) == {1104027: 1, 1290234: 3}
        assert capped_pickups(e, 1, 'sweep:again', loot) == {}
        now[0] += 86400
        assert capped_pickups(e, 1, 'battle:tomorrow', loot) == loot


def test_sakura_end_rotation(activity):
    _, _, a, now = activity
    r = a.rotation
    periods = [r.at(r.bounds(i)[0]) for i in range(45)]
    assert len(set(p.index for p in periods)) == len(periods)
    assert [p.theme['group'] for p in periods[16:25]] == [37,33,95,99,7,13,10,15,17]
    assert [p.theme['group'] for p in periods[25:34]] == [37,33,95,99,7,13,10,15,17]
    assert datetime.fromtimestamp(periods[18].start, timezone(timedelta(hours=8))).date().isoformat() == '2027-02-15'
    now[0] = periods[17].end - 1
    with pytest.raises(UnresolvedEconomy):
        a.admission(1,2161301)
    now[0] += 1
    p = a.period(1)
    assert p == periods[18]
    assert len(p.theme['section_ids']) == 21
    assert len(a.task_catalog(p,9,70053)) == 30
    ACTIVITY_SCHEMAS['L2C_QueryActivity'].encode(a.query_activity(1))
    with pytest.raises(UnresolvedEconomy):
        a.admission(1,2161309)
    with pytest.raises(UnresolvedEconomy):
        a.admission(1,2161321)
    exchange = ActivityExchange(a)
    assert not exchange.unlocked(1,p,exchange.shops[864])
    ACTIVITY_SCHEMAS['L2C_ActivityShop'].encode(exchange.activity_listing(1,3))
    assert sum(len(exchange.shops[i]['goods']) for i in range(863,867)) == 88
    for sid in (2161301,2161302,2161303,2161304,2161305,2161306,2161307,2161308,2161309,2161310,2161311,2161321):
        assert a.admission(1,sid)==p
        with a.economy.transaction():
            r.bind_run(1,sid,str(sid))
            a.complete(1,str(sid),sid,True)
    assert exchange.unlocked(1,p,exchange.shops[864])
    for sid in (2161322, 2161323, 2161324,
                2161325, 2161326, 2161327, 2161328, 2161331):
        assert a.admission(1, sid) == p
        with a.economy.transaction():
            r.bind_run(1, sid, str(sid))
            a.complete(1, str(sid), sid, True)
    assert all(exchange.unlocked(1, p, exchange.shops[i]) for i in range(863, 867))
    now[0] = p.end - 1
    r.bind_run(1, 2161301, 'sakura-late')
    now[0] += 1
    assert r.run_period(1, 'sakura-late') == p
    with a.economy.transaction():
        a.complete(1, 'sakura-late', 2161301, True)
    assert not r.get(1, a.period(1), 'clear', 2161301)
    now[0] = periods[27].start
    assert not exchange.unlocked(1,a.period(1),exchange.shops[864])



@pytest.mark.parametrize('choice', [1, 2])
def test_sakura_end_battle_flow(runtime, choice):
    import asyncio
    from itertools import count
    from tests.unit.test_battle import packet
    from tests.unit.test_economy import rewards
    from x2server.messages.battle import CHECKOUT, PROFILE_HERO, OUTSIDE_ITEM
    from x2server.player.battle import BattleService

    store, e, ctx, rt, now = runtime
    now[0] = rt.r.bounds(18)[0] + 3600
    e.activity = rt.a
    p = rt.r.at()
    battle = BattleService(store, e)
    player = store.get(1)
    store.save_snapshot(1, dict(player['snapshot'], mobility={'power': 10000}), player['revision'])
    seq = count(200)
    def select(branch):
        with e.transaction():
            return rt.operate(1, 'ActivityMissionSelBranch', {'activityId': 70053, 'branch': branch}, str(next(seq)))
    def fight(sid, *, denied=False, success=True, pickups=(), relics=()):
        row = battle.catalog.sections[sid]
        entry = packet({'missionId': sid, 'chapter': row['ChapterID'], 'sceneId': row['Maps'][0],
                        'selectedRelicList': list(relics),
                        'heros': [PROFILE_HERO.encode({'heroId': 1003, 'leader': 1})]}, next(seq))
        result = asyncio.run(battle.enter(ctx, entry))
        assert result.values['result'] == (13 if denied else 10), (sid, result.values['result'])
        if denied:
            return
        request = packet({'checkout': CHECKOUT.encode({
            'chapterId': row['ChapterID'], 'sectionId': sid, 'success': success,
            'fightTime': next(seq), 'outsideItems': [OUTSIDE_ITEM.encode({'id': i, 'num': n})
                                                   for i,n in pickups]})},
                         next(seq), name='C2L_CheckoutMainMissionSign')
        reply = asyncio.run(battle.checkout(ctx, request))
        assert reply.values['result'] == 10, (sid,reply.values['result'])
        assert asyncio.run(battle.checkout(ctx, request)).values == reply.values
        return rewards(reply.values['rewardData']) if success else {}

    assert select(choice)['branch'] == choice
    for invalid in (0, 3, 17):
        with pytest.raises(UnresolvedEconomy):
            select(invalid)
    first_loot = fight(2161301, pickups=[(1104027, 1), (1290234, 2), (1290235, 1)])
    assert first_loot[1237902] == 30
    assert not set(first_loot).intersection({1104027, 1290234, 1290235})
    assert 1237902 not in fight(2161301)
    fight(2161302)
    left, right = [2161303,2161304,2161305], [2161306,2161307,2161308]
    first, second = (left,right) if choice == 1 else (right,left)
    fight(second[0], denied=True)
    for sid in first + second:
        fight(sid)
        if sid == first[0]:
            with pytest.raises(UnresolvedEconomy):
                select(3-choice)
        if sid == 2161306:
            assert rt.a.claim_task(1,5000506,9,70053)['code'] == 13
        if sid == 2161307:
            assert rt.a.claim_task(1,5000506,9,70053)['code'] == 10
        if sid == first[-1]:
            fight(2161309, denied=True)
    for sid in (2161309,2161310,2161311,*range(2161321,2161329)):
        fight(sid)
    fight(2161332, denied=True)
    loot = fight(2161331, pickups=[(1104027, 7)])
    assert loot[1104027] == 7 and loot[1290234] == 6 and loot[1290235] == 1
    from tests.unit.test_bag_client_fixes import use
    before = store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1237976').fetchone()[0]
    assert use(e, ctx, 1104027, request=next(seq)).values['code'] == 10
    after = store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1237976').fetchone()[0]
    assert after - before in (10, 20, 50, 100)
    assert rt.a.sakura_relic_slots(1) == 6
    fight(2161332, denied=True, relics=range(1004943,1004950))
    loot = fight(2161331, pickups=[(1104027, 6)])
    assert loot[1104027] == 3 and loot[1290234] == 3 and 1290235 not in loot
    assert rt.a.sakura_relic_slots(1) == 9
    fight(2161332, success=False, relics=[1004943])
    assert fight(2161332)[1237976] == 370
    fight(2161332, denied=True)
    now[0] += 86400
    assert fight(2161331)[1290235] == 1
    assert fight(2161332)[1237976] == 370
    assert rt.r.get(1,p,'clear',2161332) == 2


def test_sakura_end_tasks_boxes_and_repair(runtime):
    _, e, _, rt, now = runtime
    now[0] = rt.r.bounds(18)[0] + 3600
    e.activity = a = rt.a
    p = rt.r.at()
    assert len(a.mission_values(1,70053)['missionData']) == 17
    assert 'rewardData' in a.pre_notice(1,3,True)
    assert 'rewardData' not in a.pre_notice(1,3,True)
    with e.transaction():
        rt.r.put(1,p,'tasks',5000506,dict(progress=1,claimed=False))
        rt.r.put(1,p,'clear',2161306,1)
        rt.r.once(1,p,'task-repair-v2')
    assert a.claim_task(1,5000506,9,70053)['code'] == 13
    with pytest.raises(UnresolvedEconomy):
        a.claim_task_box(1,70053,0)
    with e.transaction():
        # Exercise the task event layer independently of the entry/checkout test.
        for sid in p.theme['section_ids']:
            a.event(1, str(sid),3,sid,200,period=p)
        a.battle_kills(1,'monsters',{3068:400,4081:20,5952:20},p)
        a.event(1,'survivors',63,2161324,1,3,p)
        a.obtained(1,p,{1237976:20000},'task-test')
    for tid in sorted(a.task_catalog(p,9,70053)):
        assert a.claim_task(1,tid,9,70053)['code'] == 10
        assert a.claim_task(1,tid,9,70053)['code'] == 13
    for index in range(5):
        assert a.claim_task_box(1,70053,index)
        with pytest.raises(UnresolvedEconomy):
            a.claim_task_box(1,70053,index)
    assert a.completed_task_count(1,p,9,70053) == 30
    now[0] = rt.r.bounds(27)[0]
    assert a.completed_task_count(1,rt.r.at(),9,70053) == 0
