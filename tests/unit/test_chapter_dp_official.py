import asyncio
from tests.unit.test_economy import env
from tests.unit.test_battle import packet
from x2server.messages.battle import BATTLE_SCHEMAS, DROP_REPORT_ITEM, DROP_REPORT_NPC, DROP_DATA
from x2server.player.battle import BattleService
from x2server.messages.economy import REWARD, REWARD_ITEM


def test_catalog_and_all_50_boxes_deliver_current_factory(env):
    store, economy, _ = env
    assert len(economy.dp.chapters) == 12
    assert sum(len(c["tasks"]) for c in economy.dp.chapters.values()) == 260
    boxes = {int(k): v for k, v in economy.dp.boxes.items() if v.get("supported")}
    assert len(boxes) == 50
    with economy.transaction():
        for index, (item, box) in enumerate(boxes.items()):
            raw = economy.dp.grant_box(1, box["chapterId"], index, item)
            reward = REWARD.decode(raw)
            assert {r["itemId"]: r["itemNum"] for r in map(REWARD_ITEM.decode, reward["rewardItem"])} == {r["itemId"]: r["num"] for r in box["contents"]}
            assert len(reward.get("rewardEquip", [])) == (6 if box.get("equib") else 0)


def test_dp_cumulative_reports_and_restart(env):
    store, economy, _ = env
    task = next(t for t in economy.dp.chapters["2010100"]["tasks"] if t.get("completeType") == "E_KillMonster")
    with economy.transaction():
        for amount in (150, 50, 150, 200):
            economy.dp.observe(1, 2010100, "run1", "kill", task["completeValue1"], amount, 1003)
    assert economy.chapter_dp(1, 2010100) == task["dp"]
    assert store.db.execute("SELECT amount FROM chapter_signals WHERE source='run1'").fetchone()[0] == 200
    from x2server.player.economy import EconomyService
    assert EconomyService(store).chapter_dp(1, 2010100) == task["dp"]


def test_per_run_prism_counts_gained_not_balance(env):
    """650110 (E_GetMoneyPer, 4500 棱镜) counts prism *gained* during the run, the
    same figure the client's CheckGetMoney reads. Spending prism in the in-stage
    shop lowers currentNum, so reading only the balance left the objective
    incomplete after a run the client showed as done."""
    store, economy, _ = env
    from x2server.messages.economy import TASK
    from x2server.player.endless import PROFILE_CURRENCY
    with economy.transaction():
        economy.dp.report(1, 2010100, "run-prism", {"currency": [
            PROFILE_CURRENCY.encode({"pickupNum": 4500, "currentNum": 3500, "consumeNum": 1000, "typeId": 903})]})
    progress = dict(store.db.execute(
        "SELECT task_id,progress FROM chapter_objectives WHERE player_id=1 AND chapter_id=2010100"))
    assert progress[650110] == 4500
    assert economy.chapter_dp(1, 2010100) == 2
    task = next(t for t in map(TASK.decode, economy.dp.task_list(1, 2010100)) if t['taskId'] == 650110)
    assert (task['taskProgress'], task['taskStatus']) == (4500, 3)


def test_per_run_prism_counts_buff_granted_prism(env):
    """特大彩蛋 (item 1004932, action 41008) tops the in-stage prism up directly.
    That grant lands in currentNum but is not necessarily a pickup, so 3500
    ground pickups + a 1000 grant minus 1000 spent must still clear the 4500
    objective in one run."""
    store, economy, _ = env
    from x2server.player.endless import PROFILE_CURRENCY
    with economy.transaction():
        economy.dp.report(1, 2010100, "run-buff", {"currency": [
            PROFILE_CURRENCY.encode({"pickupNum": 3500, "currentNum": 3500, "consumeNum": 1000, "typeId": 903})]})
    progress = dict(store.db.execute(
        "SELECT task_id,progress FROM chapter_objectives WHERE player_id=1 AND chapter_id=2010100"))
    assert progress[650110] == 4500
    assert economy.chapter_dp(1, 2010100) == 2


def test_final_money_events_all_chapters_keep_runs_separate_and_survive_restart(env):
    from x2server.messages.battle import CHAPTER_TASK_EVENT
    from x2server.player.economy import EconomyService
    store, economy, _ = env
    def event(amount):
        return CHAPTER_TASK_EVENT.encode(dict(completeType=39, param1=903, param2=0, num=amount))
    with economy.transaction():
        for change in ({'completeType': 38}, {'param1': 902}, {'param2': 1}, {'num': -1}, {'num': 10**7 + 1}):
            assert not economy.dp.report_task_events(1, 2010100, 'invalid', [CHAPTER_TASK_EVENT.encode(
                dict({'completeType': 39, 'param1': 903, 'param2': 0, 'num': 4500}, **change))])
    assert economy.chapter_dp(1, 2010100) == 0
    for chapter in map(int, economy.dp.chapters):
        task = next(t for t in economy.dp.chapters[str(chapter)]['tasks']
                    if t.get('completeType') == 'E_GetMoneyPer')
        with economy.transaction():
            economy.dp.report_task_events(1, chapter, 'a', [event(2500)])
            economy.dp.report_task_events(1, chapter, 'b', [event(2000)])
        assert economy.chapter_dp(1, chapter) == 0  # Separate games do not sum to 4500.
        with economy.transaction():
            for amount in (4500, 1000, 4500):
                economy.dp.report_task_events(1, chapter, 'a', [event(amount)])
        assert economy.chapter_dp(1, chapter) == sum(task['dpPoints'])
    restored = EconomyService(store)
    assert restored.chapter_dp(1, 2010100) == 2


def test_first_chapter_final_prism_event_without_kill_list_requires_successful_run(env):
    from tests.unit.test_battle import request
    from x2server.messages.battle import CHAPTER_TASK_EVENT
    store, economy, context = env
    battle = BattleService(store, economy)
    entered = asyncio.run(battle.enter(context, packet(request())))
    assert entered.values['result'] == 10
    uuid = entered.values['uuid']
    report = packet({'sectionId': 2110801, 'chapterTaskEvent': [CHAPTER_TASK_EVENT.encode(
        {'completeType': 39, 'param1': 903, 'param2': 0, 'num': 4500})]}, 2, 'C2L_FightKillInfo')
    assert not asyncio.run(battle.kill_info(context, report)).pushes
    assert economy.chapter_dp(1, 2010100) == 0
    with store.db:
        store.db.execute('INSERT INTO battle_receipts VALUES (?,?,?,?)', (uuid, 'test', 0,
            BATTLE_SCHEMAS['L2C_CheckoutMainMission'].encode({'result': 10, 'success': False})))
    assert not asyncio.run(battle.kill_info(context, report)).pushes
    assert economy.chapter_dp(1, 2010100) == 0
    with store.db:
        store.db.execute('UPDATE battle_receipts SET response=? WHERE uuid=?', (
            BATTLE_SCHEMAS['L2C_CheckoutMainMission'].encode({'result': 10, 'success': True}), uuid))
    assert asyncio.run(battle.kill_info(context, report)).pushes
    assert economy.chapter_dp(1, 2010100) == 2
    asyncio.run(battle.kill_info(context, report))
    assert economy.chapter_dp(1, 2010100) == 2


def test_claim_atomic_and_duplicate_does_not_pay(env):
    store, economy, _ = env
    with economy.transaction():
        for task in economy.dp.chapters["2010200"]["tasks"]:
            store.db.execute("INSERT INTO chapter_objectives VALUES (1,2010200,?,?)", (task["taskId"], task["completeNums"][-1]))
    request = {"type": 7, "param": 2010200, "boxId": 0}
    assert economy.pick_chapter_dp_box(1, request).values["code"] == 10
    before = store.get(1)
    assert economy.pick_chapter_dp_box(1, request).values["code"] == 13
    assert store.get(1) == before


def test_old_floor_archived_not_added(env):
    store, economy, _ = env
    with store.db:
        store.db.execute("INSERT INTO chapter_dp_floors VALUES (1,2010200,10,'operator skip')")
        store.db.execute("INSERT INTO task_boxes VALUES (1,7,2010200,0)")
    assert economy.chapter_dp(1, 2010200) == 0
    assert '2010200' in store.db.execute("SELECT legacy_floors FROM chapter_dp_migrations").fetchone()[0]
    assert economy.pick_chapter_dp_box(1, {"type": 7, "param": 2010200, "boxId": 0}).values["code"] == 13


def test_dp_box_instances_and_client_fragment_reward(env):
    store, economy, _ = env
    for chapter in (2010200, 2010900):
        with store.db:
            for task in economy.dp.chapters[str(chapter)]["tasks"]:
                store.db.execute("INSERT INTO chapter_objectives VALUES (?,?,?,?)", (1, chapter, task["taskId"], task["completeNums"][-1]))
    equips = economy.pick_chapter_dp_box(1, {"type": 7, "param": 2010200, "boxId": 1})
    assert equips.values["code"] == 10
    assert len(next(p for p in equips.pushes if p.message_name == "L2C_EquipUpdate").values["equip"]) == 6
    assert any(p.message_name == "L2C_TreasureBoxUpdate" for p in equips.pushes)
    hero = economy.pick_chapter_dp_box(1, {"type": 7, "param": 2010900, "boxId": 0})
    assert hero.values["code"] == 10
    assert not any(p.message_name == "L2C_HeroUpdate" for p in hero.pushes)
    assert not any(h["id"] == 1013 and h.get("state") == 2 for h in store.get(1)["snapshot"]["heroes"])
    assert store.db.execute("SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1201013").fetchone()[0] == 10
    rewards = {r['itemId']: r['itemNum'] for r in map(REWARD_ITEM.decode, REWARD.decode(hero.values['rewardData'])['rewardItem'])}
    assert rewards == {1201013: 10, 1251090: 10, 1237901: 20000}


def test_client_stages_alternative_ids_and_relog(env):
    from x2server.messages.economy import TASK
    from x2server.player.economy import EconomyService
    store, economy, _ = env
    chapter = 2010100
    assert economy.chapter_dp_capacity(chapter) == 100
    # Client 650101: any of 3031/3622/3628; 150/250/500 earn +1/+1/+2.
    with store.db:
        economy.dp.observe(1, chapter, 'a', 'kill', 3031, 100)
        economy.dp.observe(1, chapter, 'b', 'kill', 3622, 50)
    assert economy.chapter_dp(1, chapter) == 1
    task = next(t for t in map(TASK.decode, economy.dp.task_list(1, chapter)) if t['taskId'] == 650101)
    assert (task['stage'], task['taskProgress'], task['taskStatus']) == (1, 150, 2)
    with store.db:
        economy.dp.observe(1, chapter, 'b', 'kill', 3622, 150)
        economy.dp.observe(1, chapter, 'b', 'kill', 3622, 50)
    assert EconomyService(store).chapter_dp(1, chapter) == 2
    with store.db:
        economy.dp.observe(1, chapter, 'b', 'kill', 3622, 400)
    assert economy.chapter_dp(1, chapter) == 4
    task = next(t for t in map(TASK.decode, economy.dp.task_list(1, chapter)) if t['taskId'] == 650101)
    assert (task['stage'], task['taskProgress'], task['taskStatus']) == (2, 500, 3)


def test_exact_star_tasks_and_all_equipment_parts(env):
    store, economy, _ = env
    chapter = 2010200
    with store.db:
        economy.dp.equipment(1, chapter, 'a', [{'star': 6, 'item_id': 1240016}] * 5)
    economy.chapter_dp(1, chapter)
    # 650223 requires exactly five stars; 650224 accepts four/five/six.
    progress = dict(store.db.execute('SELECT task_id,progress FROM chapter_objectives WHERE player_id=1 AND chapter_id=?', (chapter,)))
    assert progress[650223] == 0 and progress[650224] == 2
    with store.db:
        economy.dp.equipment(1, chapter, 'b', [{'star': 5, 'item_id': 1240015}] * 5)
    economy.chapter_dp(1, chapter)
    progress = dict(store.db.execute('SELECT task_id,progress FROM chapter_objectives WHERE player_id=1 AND chapter_id=?', (chapter,)))
    assert progress[650223] == 2 and progress[650222] == 10


def test_hundred_point_box_is_reachable_without_percent_conversion(env):
    store, economy, _ = env
    chapter = 2010200
    with store.db:
        for task in economy.dp.chapters[str(chapter)]['tasks']:
            store.db.execute('INSERT INTO chapter_objectives VALUES (?,?,?,?)', (1, chapter, task['taskId'], task['completeNums'][-1]))
    assert economy.chapter_dp(1, chapter) == 100
    request = {'type': 7, 'param': chapter, 'boxId': 4}
    assert economy.pick_chapter_dp_box(1, request).values['code'] == 10
    assert economy.pick_chapter_dp_box(1, request).values['code'] == 13


def test_client_prologue_has_zero_marker_and_no_reward_box(env):
    _, economy, _ = env
    assert economy.chapter_dp_catalog['2010000']['dpThresholds'] == [0]
    assert economy.chapter_dp_boxes(1, 2010000) == []
    assert economy.pick_chapter_dp_box(1, {'type': 7, 'param': 2010000, 'boxId': 0}).values['code'] == 13


def test_arcade_big_coin_pickups_accumulate_once_per_successful_run(env):
    from x2server.messages.battle import CHAPTER_TASK_EVENT, FIGHT_DATA
    from x2server.messages.economy import TASK
    from x2server.player.economy import EconomyService
    store, economy, context = env
    battle = BattleService(store, economy)
    # Bind the authentic chapter-7 entry to the handler, without replaying all
    # prerequisite story battles (entry gates have their own tests).
    values = BATTLE_SCHEMAS['L2C_FightData'].encode({'result': 10,
        'data': FIGHT_DATA.encode({'missionId': 2110601})})
    assert battle.catalog.sections[2110601]['ChapterID'] == 2010700
    import time
    with store.db:
        store.db.execute('INSERT INTO battle_entries (player_id,request_key,uuid,created_at,response) '
            'VALUES (1,?,?,?,?)', ('arcade-a','arcade-a',int(time.time()),values))
    def report(amount, **changes):
        event = dict(completeType=35,param1=1107003,param2=0,num=amount)
        event.update(changes)
        return packet({'sectionId': 2110601,'chapterTaskEvent':[CHAPTER_TASK_EVENT.encode(event)]},
                      2,'C2L_FightKillInfo')
    def progress():
        return next(t for t in map(TASK.decode,economy.dp.task_list(1,2010700)) if t['taskId']==650727)
    # Neither an unsettled nor a failed run can contribute final pickup events.
    assert not asyncio.run(battle.kill_info(context,report(233))).pushes
    assert progress()['taskProgress']==0
    with store.db:
        store.db.execute('INSERT INTO battle_receipts VALUES (?,?,?,?)', ('arcade-a','test',0,
            BATTLE_SCHEMAS['L2C_CheckoutMainMission'].encode({'result':10,'success':False})))
    assert not asyncio.run(battle.kill_info(context,report(233))).pushes
    with store.db:
        store.db.execute('UPDATE battle_receipts SET response=? WHERE uuid=?', (
            BATTLE_SCHEMAS['L2C_CheckoutMainMission'].encode({'result':10,'success':True}), 'arcade-a'))
    for change in ({'param1':1107002},{'param2':1},{'completeType':38},{'num':-1},{'num':10**7+1}):
        assert not asyncio.run(battle.kill_info(context,report(233,**change))).pushes
    assert progress()['taskProgress']==0
    for amount in (120,80,120):
        assert asyncio.run(battle.kill_info(context,report(amount))).pushes
    assert progress()['taskProgress']==120
    # Another successful run adds to the cumulative task, unlike per-run prism.
    with store.db:
        store.db.execute('INSERT INTO battle_entries (player_id,request_key,uuid,created_at,response) '
            'VALUES (1,?,?,?,?)', ('arcade-b','arcade-b',int(time.time()),values))
        store.db.execute('INSERT INTO battle_receipts VALUES (?,?,?,?)', ('arcade-b','test',0,
            BATTLE_SCHEMAS['L2C_CheckoutMainMission'].encode({'result':10,'success':True})))
    for amount in (113,113,50):
        asyncio.run(battle.kill_info(context,report(amount)))
    task=progress()
    assert (task['taskProgress'],task['taskStatus'])==(233,3)
    assert economy.chapter_dp(1,2010700)==2
    assert EconomyService(store).chapter_dp(1,2010700)==2
    assert store.db.execute('SELECT quantity FROM inventory WHERE item_id=1107003').fetchone() is None


def test_sanity_kill_events_feed_both_state_tasks(env):
    """愚人船 (2010900) 650918/650919 count kills per 理智/疯狂 state.

    Tester report 2026-11-01: the in-battle DP page showed 83/100 while the same
    objective stayed at 0 on the chapter page, because the type-95 rows from
    ChapterAchievement.GetDPDatas were dropped by the money/item whitelist.
    """
    from x2server.messages.battle import CHAPTER_TASK_EVENT
    from x2server.player.economy import EconomyService
    store, economy, _ = env
    chapter = 2010900
    def event(count, **fields):
        row = dict(completeType=95, param1=1, param2=3150, num=count)  # 理智, section 3150
        row.update(fields)
        return CHAPTER_TASK_EVENT.encode(row)
    def progress():
        return dict(store.db.execute(
            'SELECT task_id,progress FROM chapter_objectives WHERE player_id=1 AND chapter_id=?',
            (chapter,)))
    with economy.transaction():
        economy.dp.report_task_events(1, chapter, 'san-a', [event(83)])
    assert progress()[650918] == 83
    # 疯狂 kills (state 4) land on 650919; the section/state order resolves either way.
    with economy.transaction():
        economy.dp.report_task_events(1, chapter, 'fan-a', [event(40, param1=3155, param2=4)])
    assert progress()[650919] == 40
    # Unknown state/section/type rows are ignored, and a smaller retry cannot lower
    # the per-run mark.
    with economy.transaction():
        for change in ({'param1': 999}, {'param2': 999}, {'completeType': 38}, {'num': 0}):
            assert not economy.dp.report_task_events(1, chapter, 'bad', [event(83, **change)])
        economy.dp.report_task_events(1, chapter, 'san-a', [event(60)])
    assert progress()[650918] == 83
    assert not economy.dp.report_task_events(1, 2010100, 'other', [event(83)])
    with economy.transaction():
        economy.dp.report_task_events(1, chapter, 'san-b', [event(250, param2=3155)])
        economy.dp.report_task_events(1, chapter, 'fan-b', [event(250, param1=4055, param2=4)])
    assert (progress()[650918], progress()[650919]) == (100, 100)
    assert EconomyService(store).chapter_dp(1, chapter) == 6  # 3 DP per state task


def test_sanity_wire_rejects_cross_task_state_section_combinations(env):
    from x2server.messages.battle import CHAPTER_TASK_EVENT
    _,economy,_=env
    dp=economy.dp
    # Independent unions would accidentally accept (state=1, section=4055),
    # although no configured objective permits that pair.
    dp.chapters={**dp.chapters,'2010900':{'tasks':[
        {'completeType':'E_KillMonsterInSan','completeValues1':[1],'completeValues2':[3150]},
        {'completeType':'E_KillMonsterInSan','completeValues1':[4],'completeValues2':[4055]}]}}
    raw=CHAPTER_TASK_EVENT.encode({'completeType':95,'param1':1,'param2':4055,'num':20})
    assert not dp.report_task_events(1,2010900,'bad-combination',[raw])


def test_npc_interaction_events_feed_crystal_task_without_double_count(env):
    """月之暗面 651106 净化控制水晶 64475: 316 (type 27) and 264 npcData share the
    run uuid, so the task must take the per-run high-water instead of summing both."""
    from x2server.messages.battle import CHAPTER_TASK_EVENT
    store, economy, _ = env
    chapter = 2011100

    def event(num, p1=64475, p2=0):
        return CHAPTER_TASK_EVENT.encode(
            {'completeType': 27, 'param1': p1, 'param2': p2, 'num': num})

    def progress():
        return dict(store.db.execute(
            'SELECT task_id,progress FROM chapter_objectives '
            'WHERE player_id=1 AND chapter_id=?', (chapter,))).get(651106, 0)

    assert progress() == 0
    assert economy.dp.report_task_events(1, chapter, 'crystal-a', [event(20)])
    assert progress() == 20
    economy.dp.report(1, chapter, 'crystal-a', {
        'npcData': [DROP_REPORT_NPC.encode({'id': 64475, 'count': 35})]})
    assert progress() == 35
    economy.dp.report_task_events(1, chapter, 'crystal-a', [event(12)])
    assert progress() == 35
    economy.dp.report_task_events(1, chapter, 'crystal-b', [event(10, p1=0, p2=64475)])
    assert progress() == 45
    assert not economy.dp.report_task_events(1, 2010100, 'crystal-b', [event(99)])


def test_crystal_npc_events_credit_before_settlement_receipt(env):
    """月之暗面探索关的 316 在结算回执之前发出, 且没有 OnEnterNextLater 的二次上报。
    净化控制水晶(27)只推进章节 DP、不发奖, 回执未到也要计入; 依赖成功结算的 35
    仍必须等回执, 回执明确失败时 27 也不会被补记。"""
    from x2server.messages.battle import CHAPTER_TASK_EVENT, FIGHT_DATA
    from x2server.messages.economy import TASK
    store, economy, context = env
    battle = BattleService(store, economy)
    assert battle.catalog.sections[2111101]['ChapterID'] == 2011100
    values = BATTLE_SCHEMAS['L2C_FightData'].encode({'result': 10,
        'data': FIGHT_DATA.encode({'missionId': 2111101})})
    import time
    with store.db:
        store.db.execute('INSERT INTO battle_entries (player_id,request_key,uuid,created_at,response) '
            'VALUES (1,?,?,?,?)', ('crystal-early','crystal-early',int(time.time()),values))
    def report(kind, subject, num):
        return packet({'sectionId': 2111101,'chapterTaskEvent':[CHAPTER_TASK_EVENT.encode(
            {'completeType': kind,'param1': subject,'num': num})]}, 2, 'C2L_FightKillInfo')
    def progress(task_id):
        return next(t for t in map(TASK.decode, economy.dp.task_list(1, 2011100))
                    if t['taskId'] == task_id)['taskProgress']
    # 结算回执还没入库 (GameSettlement 先发 316): 净化次数照样计入。
    assert asyncio.run(battle.kill_info(context, report(27, 64475, 12))).pushes
    assert progress(651106) == 12
    # 发奖类事件仍要求成功结算, 未结算的 35 不能计入。
    assert not asyncio.run(battle.kill_info(context, report(35, 1107003, 20))).pushes
    # 回执已存在但结算失败时, 27 也不能靠这一包补记。
    with store.db:
        store.db.execute('INSERT INTO battle_receipts VALUES (?,?,?,?)', ('crystal-early','test',0,
            BATTLE_SCHEMAS['L2C_CheckoutMainMission'].encode({'result':10,'success':False})))
    assert not asyncio.run(battle.kill_info(context, report(27, 64475, 40))).pushes
    assert progress(651106) == 12
