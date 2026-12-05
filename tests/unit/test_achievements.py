import asyncio
import sqlite3
import pytest

from x2server.messages.achievements import ACHV
from x2server.player.economy import EconomyService
from x2server.player.store import PlayerStore
from x2server.network.dispatcher import DispatchContext
from x2server.network.session import SessionState
from tests.unit.test_battle import packet


@pytest.fixture
def env(tmp_path):
    store = PlayerStore(tmp_path / 'achievements.sqlite3')
    player = store.login('achievement-test', 1, 0)
    store.save_snapshot(1, dict(player['snapshot'], level=60,
        heroes=[{'id': 1003, 'state': 2, 'star': 4, 'level': 30},
                {'id': 1004, 'state': 2, 'star': 4, 'level': 30},
                {'id': 1005, 'state': 2, 'star': 4, 'level': 30}]), player['revision'])
    economy = EconomyService(store)
    ctx = DispatchContext('test', 'local', SessionState('test', 'session', player_id=1))
    yield store, economy, ctx
    store.close()


def call(env, name, data, request_id=1):
    _, economy, ctx = env
    return asyncio.run(economy.achievements.handle(ctx, packet(data, name=name, request_id=request_id)))


def test_favor_bindings_use_account_heroes_and_zhuque_alias(env):
    store, economy, _ = env
    service = economy.achievements
    player = store.get(1)
    heroes = [{'id': hero_id, 'level': 1, 'star': 1, 'state': 2}
              for hero_id in service.initial_favor]
    next(h for h in heroes if h['id'] == 1028)['favor'] = {'level': 4, 'exp': 850}
    store.save_snapshot(1, dict(player['snapshot'], heroes=heroes), player['revision'])
    states = service.states(1)
    for achv_id, row in service.rows.items():
        rule = row['rule']
        if rule['kind'] != 'hero_favor':
            continue
        assert rule['hero'] in service.initial_favor
        expected = 4 if rule['hero'] == 1028 else service.initial_favor[rule['hero']]
        assert states[achv_id][0] == min(expected, row['targets'][-1])
    # Canonical UnitBase hero 1034 is named 陵光; achievement calls her 朱雀.
    assert service.rows[660650]['rule'] == {'kind': 'hero_favor', 'hero': 1034}


def test_overview_native_point_status_array_and_paginated_lists(env):
    answer = call(env, 'C2L_AchvOverView', {}).values
    assert answer['code'] == 10 and len(answer['achvOverViewData']) == 4
    assert len(answer['achvPointRewardList']) == 15
    assert answer['achvPointRewardList'][0] == 1
    ids = []
    for start in range(0, 400, 30):
        values = call(env, 'C2L_AchvDetialData', {'achvType': 1, 'startIndex': start, 'endIndex': start+30}).values
        assert values['code'] == (10 if values['achvDataList'] else 97) and len(values['achvDataList']) <= 30
        ids.extend(ACHV.decode(v)['achvId'] for v in values['achvDataList'])
    assert len(ids) == len(set(ids)) and 661000 in ids
    for data in ({'achvType': 0}, {'achvType': 1, 'startIndex': -1, 'endIndex': 30},
                 {'achvType': 1, 'startIndex': 0, 'endIndex': 100000}):
        assert call(env, 'C2L_AchvDetialData', data).values['code'] == 13


def test_stage_claim_retry_does_not_claim_next_stage_and_survives_reopen(env):
    store, economy, ctx = env
    req = {'achvId': 661000}
    first = call(env, 'C2L_AchvReward', req).values
    assert first['code'] == 10
    after = store.get(1)['snapshot']
    assert call(env, 'C2L_AchvReward', req).values == first
    assert store.get(1)['snapshot'] == after
    assert economy.achievements.states(1)[661000] == (60, 1)
    assert call(env, 'C2L_AchvReward', req, 2).values['code'] == 10
    assert economy.achievements.states(1)[661000] == (60, 2)
    with sqlite3.connect(store.path) as reader:
        assert reader.execute("SELECT COUNT(*) FROM economy_grants WHERE source LIKE 'achievement:661000:%'").fetchone()[0] == 2
    path = store.path
    store.close()
    reopened = PlayerStore(path)
    try:
        restored = EconomyService(reopened)
        assert restored.achievements.states(1)[661000] == (60, 2)
        assert not reopened.db.in_transaction
    finally:
        reopened.close()


def test_point_reward_exact_tier_and_duplicate_no_payment(env):
    first = call(env, 'C2L_AchvPointReward', {'achvPointId': 0}).values
    assert first['code'] == 10
    assert call(env, 'C2L_AchvPointReward', {'achvPointId': 0}).values == first
    after = env[0].get(1)['snapshot']
    assert call(env, 'C2L_AchvPointReward', {'achvPointId': 0}, 2).values['code'] == 13
    assert env[0].get(1)['snapshot'] == after
    assert call(env, 'C2L_AchvOverView', {}).values['achvPointRewardList'][0] == 2
    for tier in [-1, 14, 15, 1000000]:
        assert call(env, 'C2L_AchvPointReward', {'achvPointId': tier}, tier+100).values['code'] == 13


def test_owned_jewel_in_socket_tombstone_excluded_and_monotonic(env):
    store, economy, _ = env
    with store.db:
        store.db.execute('INSERT INTO inventory VALUES (1,1250011,0)')
    assert economy.achievements.states(1)[661500][0] == 0
    snapshot = store.get(1)['snapshot']
    snapshot['heroes'][0]['god_equip'] = {'id': 1503, 'star': 1, 'level': 0, 'jewels': {'0': 1250011}}
    economy.save_snapshot(1, snapshot)
    assert economy.achievements.states(1)[661500][0] == 1
    assert call(env, 'C2L_AchvReward', {'achvId': 661500}).values['code'] == 10
    snapshot = store.get(1)['snapshot']; snapshot['heroes'][0]['god_equip']['jewels'] = {}
    economy.save_snapshot(1, snapshot)
    assert economy.achievements.states(1)[661500] == (1, 1)


def test_login_days_unique_and_unknown_conditions_cannot_claim(env):
    economy = env[1]
    economy.clock = lambda: 1790817334
    economy.login_event(1); economy.login_event(1)
    assert economy.achievements.states(1)[662000][0] == 1
    economy.clock = lambda: 1790817334 + 86400
    economy.login_event(1)
    assert economy.achievements.states(1)[662000][0] == 2
    assert call(env, 'C2L_AchvReward', {'achvId': 660010}).values['code'] == 13
    assert call(env, 'C2L_AchvReward', {'achvId': 123}).values['code'] == 13


def test_world_channel_achievement_is_complete_and_claimable(env):
    states = env[1].achievements.states(1)
    # The catalog marks the loopback world-channel row complete, so it reaches
    # full progress without any chat counter or client-supplied progress.
    assert states[660001] == (1, 0)
    answer = call(env, 'C2L_AchvReward', {'achvId': 660001})
    assert answer.values['code'] == 10
    assert env[1].achievements.states(1)[660001] == (1, 1)
    store, economy, ctx = env
    snapshot = store.get(1)['snapshot']
    assert call(env, 'C2L_AchvReward', {'achvId': 660001}).values == answer.values
    assert call(env, 'C2L_AchvReward', {'achvId': 660001}, 2).values['code'] == 13
    reopened = PlayerStore(store.path)
    try:
        restored = EconomyService(reopened)
        assert restored.achievements.states(1)[660001] == (1, 1)
        assert call((reopened, restored, ctx), 'C2L_AchvReward',
                    {'achvId': 660001}, 3).values['code'] == 13
        assert reopened.get(1)['snapshot'] == snapshot
        assert reopened.db.execute(
            "SELECT COUNT(*) FROM economy_grants WHERE source LIKE 'achievement:660001:%'"
        ).fetchone()[0] == 1
    finally:
        reopened.close()


def test_reward_failure_rolls_back_claim_and_receipt(env, monkeypatch):
    from x2server.player.economy import UnresolvedEconomy
    def fail(*args, **kwargs): raise UnresolvedEconomy('test reward failure')
    monkeypatch.setattr(env[1], '_grant', fail)
    assert call(env, 'C2L_AchvReward', {'achvId': 661000}).values['code'] == 13
    assert env[1].achievements.states(1)[661000][1] == 0
    assert env[0].db.execute('SELECT COUNT(*) FROM achievement_receipts').fetchone()[0] == 0


def test_story_final_clear_and_blood_moon_exact_section(env):
    store, economy, _ = env
    with store.db:
        store.db.execute("INSERT INTO economy_clears VALUES (1,2110801,'intermediate')")
        store.db.execute("INSERT INTO economy_clears VALUES (1,2110859,'other-moon')")
    states = economy.achievements.states(1)
    assert states[662050][0] == 0 and states[662900][0] == 0
    with store.db:
        store.db.execute("INSERT INTO economy_clears VALUES (1,2110804,'final')")
        store.db.execute("INSERT INTO economy_clears VALUES (1,2110860,'blood-moon')")
    states = economy.achievements.states(1)
    assert states[662050][0] == 1 and states[662900][0] == 1


def test_named_beast_set_requires_six_distinct_slots(env):
    from x2server.player.equipment import EquipmentService
    store, economy, _ = env
    EquipmentService(store, economy)
    parts = economy.achievements.rows[661211]['rule']['parts']
    assert len(parts) == 6
    ids = list(map(int, parts))
    with store.db:
        for i in range(6):
            store.db.execute('INSERT INTO equipment_instances(player_id,type_id,star,param,marker) VALUES (1,?,6,?,?)',
                             (ids[0], '{}', f'duplicate-{i}'))
    states = economy.achievements.states(1)
    assert states[661210][0] == 1 and states[661211][0] == 0
    with store.db:
        for i, item in enumerate(ids[1:]):
            store.db.execute('INSERT INTO equipment_instances(player_id,type_id,star,param,marker) VALUES (1,?,6,?,?)',
                             (item, '{}', f'other-part-{i}'))
    assert economy.achievements.states(1)[661211][0] == 1


def test_timed_clear_only_accepted_settled_successful_receipts(env):
    from x2server.player.battle import BattleService
    from x2server.messages.battle import CHECKOUT, BATTLE_SCHEMAS
    store, economy, _ = env
    BattleService(store, economy)
    def run(key, settled, success, seconds):
        with store.db:
            store.db.execute('INSERT INTO economy_runs(uuid,player_id,session_id,section_id,settled) VALUES (?,1,?,?,?)', (key, 'session', 2110851, settled))
            store.db.execute('INSERT INTO battle_checkout_wire VALUES (?,?,?)',
                (key, CHECKOUT.encode({'sectionId': 2110851, 'success': success}), '[]'))
            store.db.execute('INSERT INTO battle_receipts VALUES (?,?,?,?)', (key, key, 1,
                BATTLE_SCHEMAS['L2C_CheckoutMainMission'].encode({'result': 10, 'fightTimeLength': seconds})))
    run('unsettled', 0, True, 100); run('failure', 1, False, 100); run('slow', 1, True, 361)
    assert economy.achievements.states(1)[662070][0] == 0
    run('accepted', 1, True, 360)
    assert economy.achievements.states(1)[662070][0] == 1


def test_claim_all_stages_at_high_level_and_last_stage_stays_in_bounds(env):
    store, economy, _ = env
    snapshot = store.get(1)['snapshot']; snapshot['level'] = 80
    economy.save_snapshot(1, snapshot)
    for stage in range(15):
        assert call(env, 'C2L_AchvReward', {'achvId': 661000}, stage+100).values['code'] == 10
    state = economy.achievements.states(1)[661000]
    assert economy.achievements.value(661000, state)['stage'] == 14
    assert economy.achievements.value(661000, state)['status'] == 2
    assert call(env, 'C2L_AchvReward', {'achvId': 661000}, 200).values['code'] == 13


def test_legacy_login_evidence_is_adopted_once(env):
    from x2server.player.task_calendar import task_period
    store, economy, _ = env
    now = 1790817334; economy.clock = lambda: now
    day = task_period(1, now)[0]
    with store.db:
        store.db.execute('INSERT INTO economy_events VALUES (1,?)', (f'challenge:loginday:{day}:58',))
    economy.achievements.login(1)
    assert economy.achievements.states(1)[662000][0] == 1


def test_authoritative_events_are_mirrored_into_achievement_counters(env):
    """kind=event 的成就读 achievement_events；此前只有 record() 写它，662710 等恒为 0。"""
    store, economy, _ = env
    economy.clock = lambda: 1790817334
    mirror = [
        ('kills:u1:type:2', economy.TASK_EVENT_KILL_MONSTER_TYPE, 2, 7),
        ('kills:u1:type:3', economy.TASK_EVENT_KILL_MONSTER_TYPE, 3, 5),
        ('kills:u1:type:4', economy.TASK_EVENT_KILL_MONSTER_TYPE, 4, 2),
        ('college-explore:j1', economy.TASK_EVENT_HERO_ADVENTURE, 0, 1),
        ('college-trade:t1', economy.TASK_EVENT_ALCHEMY_DEAL, 0, 1),
        ('college-trade:t1:quest', economy.TASK_EVENT_ALCHEMY_QUEST, 0, 1),
        ('shop-buy:r1', economy.TASK_EVENT_BUY_GOOD, 1234, 3),
    ]
    for key, condition, value, amount in mirror:
        economy.record_event(1, key, condition, value, amount)
    states = economy.achievements.states(1)
    assert states[662710][0] == 7 and states[662720][0] == 5 and states[662730][0] == 2
    assert states[662310][0] == 1 and states[662330][0] == 1 and states[662340][0] == 1
    assert states[662700][0] == 3
    # 没有事件源的成就仍然读不到任何东西，绝不能被镜像「猜」出来。
    assert states[662320][0] == 0 and states[662600][0] == 0 and states[662300][0] == 0
    # 同一个 key 重复上报在同一天不会重复累加。
    economy.record_event(1, 'kills:u1:type:2', economy.TASK_EVENT_KILL_MONSTER_TYPE, 2, 7)
    assert economy.achievements.states(1)[662710][0] == 7
    # 同一战斗跨日重报仍是同一发生记录；新战斗才增加计数。
    economy.clock = lambda: 1790817334 + 86400
    economy.record_event(1, 'kills:u1:type:2', economy.TASK_EVENT_KILL_MONSTER_TYPE, 2, 1)
    assert economy.achievements.states(1)[662710][0] == 7
    economy.record_event(1, 'kills:u2:type:2', economy.TASK_EVENT_KILL_MONSTER_TYPE, 2, 1)
    assert economy.achievements.states(1)[662710][0] == 8


def test_client_recount_is_only_a_refresh_hint(env):
    from x2server.protocol.protobuf import ProtoField, ProtoSchema, FieldKind
    condition = ProtoSchema('ReCountCondition', tuple(ProtoField(i, n, FieldKind.INT32)
        for i, n in enumerate(('conditionId', 'isLineCondition', 'taskOrAchvId'), 1)))
    answer = call(env, 'C2L_ReCountAchv', {'conditions': [condition.encode(
        {'conditionId': 620001, 'isLineCondition': 1, 'taskOrAchvId': 660001})],
        'extras': [99999999], 'extra': 99999999})
    assert answer.values == {'code': 10}
    assert [p.message_name for p in answer.pushes] == ['L2C_AchvUpdate']
    # 660001 is complete from the catalog alone; the recount neither advances nor
    # claims it.
    assert env[1].achievements.states(1)[660001] == (1, 0)
    assert env[0].db.execute("SELECT COUNT(*) FROM economy_grants WHERE source LIKE 'achievement:%'").fetchone()[0] == 0


def test_achievement_occurrences_deduplicate_across_midnight_and_reopen(env):
    from datetime import datetime
    store, economy, _ = env
    boundary = int(datetime.fromisoformat('2026-10-13T00:00:00+08:00').timestamp())
    events = [
        ('kills:same-run:type:2', 2, 2, 7, 662710, 0),
        ('college-explore:same-job', 16, 0, 1, 662310, 0),
        ('college-train:same-job', 17, 0, 1, 662320, 0),
        ('college-pray:same-job', 48, 0, 1, 662600, 0),
        ('college-trade:same-order:deal', 75, 0, 1, 662330, 0),
        ('college-trade:same-order:quest', 76, 0, 1, 662340, 0),
        ('compat-shop:same-order', 24, 1234, 3, 662700, 801),
    ]
    economy.clock = lambda: boundary - 1
    for key, kind, value, amount, aid, shop in events:
        economy.record_event(1, key, kind, value, amount, shop)
    economy.clock = lambda: boundary + 1
    for key, kind, value, amount, aid, shop in events:
        economy.record_event(1, key, kind, value, amount, shop)
    states = economy.achievements.states(1)
    assert all(states[aid][0] == amount for _, _, _, amount, aid, _ in events)
    reopened = PlayerStore(store.path)
    try:
        again = EconomyService(reopened)
        again.clock = lambda: boundary + 86400
        for key, kind, value, amount, aid, shop in events:
            again.record_event(1, key, kind, value, amount, shop)
        assert all(again.achievements.states(1)[aid][0] == amount
                   for _, _, _, amount, aid, _ in events)
    finally:
        reopened.close()


def test_achievement_sources_keep_supply_tabs_and_exclude_worldboss_search(env):
    _, economy, _ = env
    economy.record_event(1, 'worldboss-search:request', 16, 0, 1)
    economy.record_event(1, 'activity-shop:request', 24, 1234, 4, 860)
    for shop in (801, 804, 809):
        key = ('shop-buy:' if shop == 809 else 'compat-shop:') + str(shop)
        economy.record_event(1, key, 24, 1234, 2, shop)
    economy.record_event(1, 'college-explore:job', 16, 0, 1)
    states = economy.achievements.states(1)
    assert states[662310][0] == 1
    assert states[662700][0] == 6


def test_daily_touch_occurrence_keys_stay_distinct_and_rollback_is_atomic(env):
    store, economy, _ = env
    for day in (1790817334, 1790817334 + 86400):
        economy.clock = lambda day=day: day
        key = f'touch:1003:{day}:1'
        economy.record_event(1, key, 19, 1003)
        economy.record_event(1, key, 19, 1003)
    count = store.db.execute('SELECT SUM(amount) FROM achievement_events WHERE player_id=1 AND event_type=19').fetchone()[0]
    assert count == 2
    with pytest.raises(RuntimeError):
        with economy.transaction():
            economy.record_event(1, 'college-train:rolled-back', 17, 0, 1)
            raise RuntimeError('abort reward transaction')
    assert economy.achievements.states(1)[662320][0] == 0


def test_npc_friendship_compatibility_chain_requires_previous_claim_and_is_once(env):
    store, economy, _ = env
    service = economy.achievements
    states = service.states(1)
    for aid in range(660030, 660040):
        assert states[aid][0] == service.rows[aid]['targets'][-1]
    # Completion does not bypass the original previous-achievement claim gate.
    assert call(env, 'C2L_AchvReward', {'achvId':660031}, 3400).values['code'] == 13
    for offset, aid in enumerate(range(660030,660040)):
        request = {'achvId':aid}
        response = call(env,'C2L_AchvReward',request,3410+offset)
        assert response.values['code'] == 10
        grants = store.db.execute('SELECT COUNT(*) FROM economy_grants').fetchone()[0]
        assert call(env,'C2L_AchvReward',request,3410+offset).values == response.values
        assert call(env,'C2L_AchvReward',request,3510+offset).values['code'] == 13
        assert store.db.execute('SELECT COUNT(*) FROM economy_grants').fetchone()[0] == grants
    assert all(service.value(aid, service.states(1)[aid])['status'] == 2 for aid in range(660030,660040))


def test_update_push_omits_finished_rows_that_relight_cleared_tab_badges(env):
    """L2C_AchvUpdate 不能重发已领完的成就。

    客户端 CheckBadge 对多阶段成就用 stage 直接判断「还有可领取档位」，
    而服务端按兼容口径把 stage 钳在 len-1。已领完的行若再次下发，会被当成
    还有一档可领，导致玩家清掉页签红点后一离开界面又被推送点亮。
    """
    store, economy, _ = env
    service = economy.achievements
    player = store.get(1)
    store.save_snapshot(1, dict(player['snapshot'], level=80), player['revision'])
    target = 661000
    for stage in range(len(service.rows[target]['targets'])):
        assert call(env, 'C2L_AchvReward', {'achvId': target}, stage + 500).values['code'] == 10
    states = service.states(1)
    assert service.value(target, states[target])['status'] == 2
    pushed = [ACHV.decode(x) for x in service.update(1).values['achvDataList']]
    assert target not in {x['achvId'] for x in pushed}
    assert all(x['status'] != 2 for x in pushed)
    # 仍有可领取成就时必须继续推送，红点语义不变。
    assert any(x['status'] == 1 for x in pushed)
