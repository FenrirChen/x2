"""Recovered activity gameplay; mutations share the economy transaction."""
from collections import Counter
import json
import logging
import secrets

from x2server.messages.activity import encode
from x2server.messages.economy import TASK, TREASURE_BOX
from .activity_rotation import ActivityPeriod, ActivityRotation
from .economy import UnresolvedEconomy


# 永久 POV 章节 (没有 UnlockActiviyID, 共 17 个) 不属于任何主题档期。它们的通关
# 进度放进这个固定哨兵 period, 否则每周轮换 period.index 一变, 已经真打过的章节
# 会变回未通关、整章奖励也能重复领。rotation.get/put/once 只用 period.index,
# 所以哨兵 period 的其余字段留空即可。
STATE_PERIOD = -1


def enum(value):
    return value.get('value', 0) if isinstance(value, dict) else value or 0


class ActivityService:
    def __init__(self, economy, lobby=None):
        self.economy, self.store = economy, economy.store
        # 可选注入的 LobbyService: 生产环境里 C2L_QueryActivity 由 ActivityRuntime
        # 应答, 会盖掉 LobbyService 的空态分支, 因此扫荡入口行需要在重建目录时由
        # 这里补回 (见 query_activity)。lobby 为 None 时行为不变。
        self.lobby = lobby
        self.rotation = ActivityRotation(self.store, economy.clock)
        self.tables = self.rotation.catalog['tables']
        self.conditions = {r['TaskConditionID']: r for r in self.tables['TaskCondition']}
        self.tasks = {r['ChallengeTaskID']: r for r in self.tables['ActivityTask']}
        # The source duplicates 真名's condition on 谎言. Keep the raw catalog intact.
        if self.tasks[5000506]['TaskConditionID'] == 650406:
            self.tasks[5000506] = dict(self.tasks[5000506], TaskConditionID=650407)
        self.food_tasks = {r['ChallengeTaskID']: r for r in self.tables['NewYearFoodTask']}
        # Keep recovered source prices intact; apply the event discount once.
        self.boxes = {r['BoxID']: {**r, 'CostNum': r['CostNum'] // 2}
                      for r in self.tables['ActivityBox']}
        self.box_goods = {r['GoodsGroupID']: r for r in self.tables['ActivityBoxGoods']}
        self.chapters = {r['ID']: r for r in self.tables['ActivityDungeon'] + self.tables['DailyDungeon']}
        self.sections = {r['SectionID']: r for r in self.tables['SectionTable']}
        self.daily_limits = {sid: c['Limit'] for c in self.chapters.values()
                             if c.get('Limit', -1) > 0
                             for sid in set(c.get('SectionID', []) + c.get('ChallengeLevel', [])) if sid}
        # USER_DECISION: YueXi's master tier (not story chapter ordinal 5).
        self.daily_limits[2160115] = 1
        self.daily_limit_aliases = {}
        # Limit each theme's final repeatable main battle node. Story clears
        # must not consume the challenge quota before it is unlocked.
        # Side modes (food, tower, defence) are not the main chapter frontier.
        for theme in self.rotation.themes:
            for activity in theme['activities']:
                if enum(activity['ActivityType']) not in (2, 13, 25):
                    continue
                chapter = self.chapters[activity['ActivityParam1'][-1]]
                story = chapter.get('SectionID') or []
                challenge = chapter.get('ChallengeLevel') or []
                aliases = set(challenge[-1:] or story[-1:]) - {0}
                canonical = (challenge[-1] if challenge and challenge[-1] else story[-1])
                for section in aliases:
                    self.daily_limits[section] = 1
                    self.daily_limit_aliases[section] = canonical
        # 琼岛危境 uses StartLevelByItem. Only the flag drop is daily-limited.
        self.daily_limits.pop(2161332, None)
        self.daily_limit_aliases.pop(2161332, None)
        # E Feng's final challenge is repeatable within the same day.
        self.daily_limits.pop(2161125, None)
        self.daily_limit_aliases.pop(2161125, None)



    def period(self, player):
        period = self.rotation.at()
        if period is None or self.store.get(player)['snapshot']['level'] < 17:
            raise UnresolvedEconomy('activity is closed or level is too low')
        return period

    def require(self, player, activity, kind=None):
        period = self.period(player)
        row = self.rotation.activity(activity, period)
        if row is None or kind is not None and enum(row['ActivityType']) != kind:
            raise UnresolvedEconomy('activity is not in the current period')
        return period, row

    def source(self, period, category, key):
        return f'activity:{period.index}:{category}:{key}'

    def obtained(self, player, period, rewards, key):
        if not self.rotation.once(player, period, f'obtained:{key}'):
            return
        for item, count in rewards.items():
            if count > 0:
                previous = self.rotation.get(player, period, 'obtained-item', item, 0)
                self.rotation.put(player, period, 'obtained-item', item, previous + count)
                kind = next((enum(c['CompleteType']) for c in self.conditions.values()
                             if c['CompleteType'].get('enum') == 'E_GetMoney'), None)
                if kind is not None:
                    item_row = next((r for r in self.tables['Item'] if r['ItemID'] == item), {})
                    currency = item_row.get('EffData', []) if enum(item_row.get('ItemType')) == 16 else []
                    if len(currency) == 1:
                        self.event(player, f'get:{key}:{item}', kind, currency[0], count, period=period)

    def grant(self, player, period, category, key, groups):
        rewards = self.economy.gifts(groups, allow_daily_random=True)
        source = self.source(period, category, key)
        rewards = self.economy._grant(player, source, rewards)
        self.obtained(player, period, rewards, source)
        return rewards

    def yuexi_preview_end(self, period):
        row = self.rotation.of_type(1, period) if period.theme['group'] == 99 else None
        # The client checks the next Beijing day refresh after a claim. A
        # developer review may start mid-day; do not replay that same plot at
        # midnight when only one recovered story exists.
        return min(period.end, ((period.start + 8 * 3600) // 86400
                   + len(row['ActivityParam1'])) * 86400 - 8 * 3600) if row else period.end

    def shop_unlock_override(self, period):
        return bool(period and period.theme['group'] == 33)

    def ensure_sakura_clues(self, player, period):
        if not self.shop_unlock_override(period):
            return set()
        # Keep independent receipts for accounts that got only the shop clues.
        groups = {
            'shop-unlock': (1104011, 1104021, 1104031),
            'branch-unlock': (1104006, 1104017),  # 食粮补充、钥匙
        }
        added = set()
        with self.economy.transaction():
            for category, items in groups.items():
                if self.rotation.get(player, period, category, 'all', False):
                    continue
                source = self.source(period, category, 'all')
                marks = ','.join('?' for _ in items)
                held = {row[0] for row in self.store.db.execute(
                    f'SELECT item_id FROM inventory WHERE player_id=? AND quantity>0 AND item_id IN ({marks})',
                    (player, *items))}
                missing = set(items) - held
                if missing:
                    self.economy._grant(player, source, dict.fromkeys(missing, 1))
                    added.update(missing)
                # Carried clues count this period without adding a second copy.
                self.obtained(player, period, dict.fromkeys(items, 1), source)
                self.rotation.put(player, period, category, 'all', True)
        return added

    def query_activity(self, player):
        period = self.rotation.at()
        self.ensure_sakura_clues(player, period)
        # 扫荡入口是活动中心自己的目录行, 必须排在最前; 因为本查询由 ActivityRuntime
        # 应答, 这里显式补回, 不能再依赖 LobbyService 中被覆盖的 C2L_QueryActivity 分支。
        sweep_row = self.lobby.sweep_activity_row(player) if self.lobby else None
        head = [sweep_row] if sweep_row is not None else []
        season_rows = (self.economy.season.activity_values()
                       + self.economy.extra_drop.activity_values(player))
        if period is None:
            return {"code": 10, "activityData": head + season_rows}
        rows = []
        current = [(row, True) for row in period.theme['activities']]
        # The native activity cache merges by ID; absence does not close an old
        # module. In particular Osiris keeps ShopEnable/mShopActivityId and its
        # global pass-record subscriber can then dereference stale shop config.
        # Explicit closed rows reset those subscribers on rotation/reconnect.
        closed = [(row, False) for theme in self.rotation.themes
                  if theme['group'] != period.theme['group']
                  for row in theme['activities']]
        for row, active in current + closed:
            end = (self.yuexi_preview_end(period) if period.theme['group'] == 99
                   and enum(row['ActivityType']) == 1 else period.end) if active else period.start - 1
            values = {'actId': row['ActivityID'], 'state': 1,
                      'activityParentType': enum(row['ActivityParentType']),
                      'actType': enum(row['ActivityType']),
                      'startTime': period.start if active else end - 1,
                      'endTime': end, 'openLever': row['OpenLever'],
                      'activityShow': row.get('ActivityShow', 0),
                      'activityGroup': row['ActivityGroup'], 'activityName': row.get('ActivityName', 0),
                      'activityDescription': row.get('ActivityDescription', ''),
                      'activityTaps': row.get('ActivityTaps', ''),
                      'openType': enum(row.get('OpenType')), 'openParam': row.get('OpenParam', []) or [0],
                      'activityDataItems': [encode('ActivityDataItem', {'index': 0,
                          'itemParams': [encode('ItemData', {'id': 0, 'num': 0})]})]}
            values['state'] = int(active and self.economy.clock() < end)
            for index in range(1, 5):
                values[f'param{index}'] = row.get(f'ActivityParam{index}', []) or [0]
            values['activityReward'] = row.get('ActivityReward', []) or [0]
            rows.append(encode('ActivityData', values))
        return {'code': 10, 'activityData': head + rows + season_rows}

    def task_catalog(self, period, kind, activity=0):
        catalog = self.food_tasks if kind == 20 else self.tasks if kind == 9 else {}
        owned = {a['ActivityID'] for a in period.theme['activities']}
        return {tid: r for tid, r in catalog.items() if r['ActivityID'] in owned
                and (not activity or r['ActivityID'] == activity) and enum(r['IsUse']) == 1}

    def task_namespace(self, task):
        # Food tasks explicitly distinguish once-only and daily tasks.
        if enum(task.get('TaskType')) == 2:
            return f'tasks:day:{(int(self.economy.clock()) + 8 * 3600) // 86400}'
        return 'tasks'

    def event(self, player, key, condition_type, value=0, amount=1, value2=0, period=None):
        if amount <= 0:
            return
        period = period or self.rotation.at()
        if period is None:
            return
        if not self.rotation.once(player, period, f'task:{key}'):
            return
        for kind in (9, 20):
            for tid, task in self.task_catalog(period, kind).items():
                condition = self.conditions[task['TaskConditionID']]
                if enum(condition['CompleteType']) != condition_type:
                    continue
                for column, observed in (('CompleteValue1', value), ('CompleteValue2', value2)):
                    choices = condition.get(column, [])
                    if choices and choices != [0] and observed not in choices:
                        break
                else:
                    namespace = self.task_namespace(task)
                    state = self.rotation.get(player, period, namespace, tid, {'progress': 0, 'claimed': False})
                    state['progress'] = min(condition['CompleteNum'], state['progress'] + amount)
                    self.rotation.put(player, period, namespace, tid, state)

    def battle_kills(self, player, run, units, period=None):
        period = period or self.rotation.run_period(player, run) or self.rotation.at()
        if period is None:
            return
        for unit, count in units.items():
            key = f'kill-unit:{run}:{unit}'
            old = self.rotation.get(player, period, 'event-progress', key, 0)
            if count > old:
                self.event(player, f'{key}:{count}', 1, unit, count - old, period=period)
                self.rotation.put(player, period, 'event-progress', key, count)

    def task_values(self, player, kind, activity=0, *, new_clues=None):
        period = self.period(player)
        added = self.ensure_sakura_clues(player, period)
        if new_clues is not None:
            new_clues.update(added)
        self.repair_tasks(player, period)
        tasks = []
        for tid, task in self.task_catalog(period, kind, activity).items():
            namespace = self.task_namespace(task)
            state = self.rotation.get(player, period, namespace, tid, {'progress': 0, 'claimed': False})
            predecessor = task.get('LastTask')
            unlocked = not predecessor or self.rotation.get(player, period, namespace, predecessor, {}).get('claimed', False)
            status = 4 if state['claimed'] else 3 if unlocked and state['progress'] >= self.conditions[task['TaskConditionID']]['CompleteNum'] else 2 if unlocked else 1
            tasks.append(TASK.encode({'taskId': tid, 'taskStatus': status,
                'taskProgress': state['progress'], 'taskRefreshTime': period.end,
                'activityId': task['ActivityID'], 'stage': task.get('TaskGroupID', 0),
                'finishTimes': int(state['claimed'])}))
        boxes = []
        completed = {}
        for box in self.tables['ActivityTaskBox']:
            if self.rotation.activity(box['ActivityID'], period) is None or activity and box['ActivityID'] != activity:
                continue
            aid = box['ActivityID']
            if not self.task_catalog(period, kind, aid):
                continue
            completed.setdefault(aid, self.completed_task_count(player, period, kind, aid))
            key = f"{box['ActivityID']}:{box['BoxID']}"
            boxes.append(TREASURE_BOX.encode({'boxId': box['BoxID'], 'activityId': box['ActivityID'],
                # RefreshData looks up the static BoxID; claiming instead sends
                # the zero-based index within this activity's box list.
                'pickStatus': 2 if self.rotation.get(player, period, 'task-box', key, False)
                    else int(completed[aid] >= box['ActivityParam1'])}))
        return {'code': 10, 'type': kind, 'activityId': activity,
                'taskList': tasks, 'boxList': boxes}

    def repair_tasks(self, player, period):
        """Recover provable missed currency/kill/survival/clear progress in this period."""
        from x2server.messages.battle import BATTLE_SCHEMAS, CHECKOUT, PROFILE_HERO
        from x2server.messages.core import INT_PAIR
        from .endless import KILLS
        with self.economy.transaction():
            if period.theme['group'] == 95 and self.rotation.once(player, period, 'sakura-lies-v1'):
                # Reconcile unclaimed progress from the durable ledger, never repay a claim.
                state = self.rotation.get(player, period, 'tasks', 5000506, {})
                if not state.get('claimed'):
                    cleared = self.rotation.get(player, period, 'clear', 2161307, 0)
                    self.rotation.put(player, period, 'tasks', 5000506,
                                      {'progress': int(bool(cleared)), 'claimed': False})
            if self.rotation.once(player, period, 'bag-obtained-repair-v1'):
                # The old bag path paid currencies but never notified activity
                # progress. Receipt + committed grant prove a successful use.
                for key, raw in self.store.db.execute('''SELECT r.request_key,g.rewards
                    FROM item_opt_receipts r JOIN economy_grants g
                    ON g.player_id=r.player_id AND g.source='item-opt:' || r.request_key
                    WHERE r.player_id=? AND g.created_at>=? AND g.created_at<?''',
                    (player, period.start, period.end)).fetchall():
                    rewards = {int(i): n for i, n in json.loads(raw).items()
                               if n > 0 and enum(self.economy.items.get(int(i), {}).get('ItemType')) == 16}
                    self.obtained(player, period, rewards, f'bag-use:{key}')
            # v2: clear-class recovery needs a fresh marker because players who
            # already ran v1 this period would otherwise never get it.
            if not self.rotation.once(player, period, 'task-repair-v2'):
                return
            currencies = Counter()
            for row in self.tables['Item']:
                eff = row.get('EffData', [])
                if enum(row.get('ItemType')) == 16 and len(eff) == 1:
                    currencies[eff[0]] += self.rotation.get(player, period, 'obtained-item', row['ItemID'], 0)
            for tid, task in self.task_catalog(period, 9).items():
                condition = self.conditions[task['TaskConditionID']]
                if enum(condition['CompleteType']) != 38:
                    continue
                value = sum(currencies[c] for c in condition.get('CompleteValue1', []))
                state = self.rotation.get(player, period, 'tasks', tid, {'progress': 0, 'claimed': False})
                state['progress'] = max(state['progress'], min(value, condition['CompleteNum']))
                self.rotation.put(player, period, 'tasks', tid, state)
            if self.store.db.execute("SELECT 1 FROM sqlite_master WHERE name='fight_drop_observations'").fetchone():
                for run, raw in self.store.db.execute('''SELECT o.uuid,o.body FROM fight_drop_observations o
                    JOIN activity_runs a ON a.uuid=o.uuid AND a.player_id=o.player_id
                    WHERE a.player_id=? AND a.period=?''', (player, period.index)).fetchall():
                    report = BATTLE_SCHEMAS['C2L_FightDropData'].decode(raw)
                    units = Counter()
                    for raw_detail in KILLS.decode(report.get('killMonster', b'')).get('killDetail', [])[:512]:
                        detail = INT_PAIR.decode(raw_detail)
                        if 0 < detail.get('Value', 0) <= 10000:
                            units[detail.get('Key', 0)] += detail['Value']
                    if sum(units.values()) <= 100000:
                        self.battle_kills(player, run, units, period)
            if self.store.db.execute("SELECT 1 FROM sqlite_master WHERE name='battle_checkout_wire'").fetchone():
                for run, section, team, raw, reply in self.store.db.execute('''
                    SELECT a.uuid,a.section_id,e.team_json,w.checkout,r.response FROM activity_runs a
                    JOIN battle_entries e ON e.uuid=a.uuid JOIN battle_checkout_wire w ON w.uuid=a.uuid
                    JOIN battle_receipts r ON r.uuid=a.uuid WHERE a.player_id=? AND a.period=?''',
                    (player, period.index)).fetchall():
                    result = BATTLE_SCHEMAS['L2C_CheckoutMainMission'].decode(reply)
                    if result.get('result') == 10:
                        request = CHECKOUT.decode(raw)
                        units = Counter()
                        for raw_detail in KILLS.decode(request.get('killMonster', b'')).get('killDetail', [])[:512]:
                            detail = INT_PAIR.decode(raw_detail)
                            if 0 < detail.get('Value', 0) <= 10000:
                                units[detail.get('Key', 0)] += detail['Value']
                        if sum(units.values()) <= 100000:
                            self.battle_kills(player, run, units, period)
                        if result.get('success'):
                            alive = {h.get('heroId') for h in map(PROFILE_HERO.decode, request.get('heros', []))
                                     if h.get('state', 0) == 0} & set(json.loads(team))
                            self.event(player, f'three-hero:{run}', 63, section, 1, len(alive), period)
            # CompleteType 3 tasks only advance from complete()'s clear event.
            # An activity data bug could record the clear but skip the event, so
            # replay the durable clear ledger; one-time hidden stages then stay
            # unreachable while their tasks are stuck at zero.
            cleared = {int(row['state_key']): json.loads(row['value']) for row in self.store.db.execute(
                "SELECT state_key,value FROM activity_state WHERE player_id=? AND period=? "
                "AND namespace='clear'", (player, period.index)).fetchall()}
            for tid, task in self.task_catalog(period, 9).items():
                condition = self.conditions[task['TaskConditionID']]
                if enum(condition['CompleteType']) != 3 or enum(task.get('TaskType')) == 2:
                    continue
                # Clear counts alone cannot prove additional conditions.
                if condition.get('CompleteValue2') and 0 not in condition['CompleteValue2']:
                    continue
                sections = set(condition.get('CompleteValue1', []))
                value = sum(cleared.values()) if not sections or sections == {0} else sum(cleared.get(sid, 0) for sid in sections)
                namespace = self.task_namespace(task)
                state = self.rotation.get(player, period, namespace, tid, {'progress': 0, 'claimed': False})
                state['progress'] = max(state['progress'], min(value, condition['CompleteNum']))
                self.rotation.put(player, period, namespace, tid, state)

    def claim_task(self, player, task_id, kind, activity=0):
        period = self.period(player)
        self.repair_tasks(player, period)
        result = {'code': 13, 'taskId': task_id, 'type': kind, 'activityId': activity}
        task = self.task_catalog(period, kind, activity).get(task_id)
        if task is None:
            return result
        namespace = self.task_namespace(task)
        with self.economy.transaction():
            state = self.rotation.get(player, period, namespace, task_id, {'progress': 0, 'claimed': False})
            if state['claimed'] or state['progress'] < self.conditions[task['TaskConditionID']]['CompleteNum']:
                return result
            predecessor = task.get('LastTask')
            if predecessor and not self.rotation.get(player, period, namespace, predecessor, {}).get('claimed'):
                return result
            rewards = self.grant(player, period, 'task', f'{namespace}:{task_id}', [task['GiftGroup']])
            state['claimed'] = True
            self.rotation.put(player, period, namespace, task_id, state)
            result.update(code=10, activityId=task['ActivityID'], rewardData=self.economy.reward_bytes(rewards))
        return result

    def completed_task_count(self, player, period, kind, activity):
        # Native NewYear2TaskView.Refresh counts TaskStatus == 4, i.e. tasks
        # whose rewards have been claimed, not hidden successor progress.
        return sum(bool(self.rotation.get(player, period, self.task_namespace(task), tid, {}).get('claimed'))
                   for tid, task in self.task_catalog(period, kind, activity).items())

    def claim_task_box(self, player, activity, box_id, kind=9):
        period, _ = self.require(player, activity)
        boxes = [r for r in self.tables['ActivityTaskBox'] if r['ActivityID'] == activity]
        if (kind not in (9, 20) or not self.task_catalog(period, kind, activity)
                or not 0 <= box_id < len(boxes)):
            raise UnresolvedEconomy('unknown activity task box')
        box = boxes[box_id]
        if enum(box['CompeteType']) != 1:
            raise UnresolvedEconomy('unknown activity task box condition')
        with self.economy.transaction():
            self.repair_tasks(player, period)
            # Preserve the historical durable key so already-paid boxes cannot
            # be paid again after changing the wire index interpretation.
            key = f"{activity}:{box['BoxID']}"
            if self.rotation.get(player, period, 'task-box', key, False):
                raise UnresolvedEconomy('task box already claimed')
            completed = self.completed_task_count(player, period, kind, activity)
            if completed < box['ActivityParam1']:
                raise UnresolvedEconomy('not enough completed tasks')
            rewards = self.grant(player, period, 'task-box', key, [box['GiftID']])
            self.rotation.put(player, period, 'task-box', key, True)
            return rewards

    def daily_uses(self, player, period, section, *, exclude_uuid=""):
        section = self.daily_limit_aliases.get(section, section)
        aliases = [s for s,c in self.daily_limit_aliases.items() if c == section] or [section]
        day = (int(self.economy.clock()) + 28800) // 86400
        row = self.store.db.execute('SELECT used FROM server_activity_limits WHERE '
            'player_id=? AND period=? AND day=? AND section_id=?',
            (player, period.index, day, section)).fetchone()
        if row is not None:
            return row[0]
        # Upgrade backfill: successful settlements today already consume the
        # quota. Read only this player's matching runs, never reset on import.
        from x2server.messages.battle import CHECKOUT
        has_wire = self.store.db.execute("SELECT 1 FROM sqlite_master WHERE name='battle_checkout_wire'").fetchone()
        used = 0
        if has_wire:
            rows = self.store.db.execute('''SELECT w.checkout FROM activity_runs r
                JOIN battle_checkout_wire w ON w.uuid=r.uuid
                JOIN reward_settlement_audit a ON a.run_id=r.uuid
                WHERE r.player_id=? AND r.period=? AND r.section_id IN (''' + ','.join('?' for _ in aliases) + ''') AND r.settled=1
                  AND a.created_at>=? AND a.created_at<? AND r.uuid!=?''',
                (player, period.index, *aliases, day*86400-28800, (day+1)*86400-28800, exclude_uuid))
            used = sum(bool(CHECKOUT.decode(r[0]).get('success')) for r in rows)
        return used

    def sakura_chapter_done(self, player, period, chapter):
        return all(self.rotation.get(player, period, 'clear', sid, 0)
                   for sid in self.chapters[chapter]['SectionID'])

    def sakura_relic_slots(self, player):
        row = self.store.db.execute('SELECT quantity FROM inventory WHERE player_id=? AND item_id=1290234',
                                    (player,)).fetchone()
        return min(9, row[0]) if row else 0

    def admission(self, player, section):
        if section not in self.rotation.section_groups:
            return None
        period = self.period(player)
        if self.rotation.section_groups[section] != period.theme['group']:
            raise UnresolvedEconomy('activity is not open')
        if section in self.daily_limits and self.daily_uses(player, period, section) >= self.daily_limits[section]:
            raise UnresolvedEconomy('activity daily challenge limit reached')
        row = self.sections[section]
        chapter = self.chapters.get(row.get('ChapterID'), {})
        if period.theme['group'] == 95:
            unlock = enum(chapter.get('UnlockType'))
            if unlock == 2 and not self.rotation.get(player, period, 'clear', chapter['GameplayParam02'], 0):
                raise UnresolvedEconomy('Sakura End challenge requires the story clear')
            # CheckBranchSectionOpen / CheckBranchBackSectionOpen. The other
            # route opens after the selected terminal, and both precede the join.
            if unlock == 5:
                choice = self.rotation.get(player, period, 'branch', chapter['GameplayParam01'], 1)
                if choice != chapter['GameplayParam02'] and not self.sakura_chapter_done(
                        player, period, chapter['GameplayParam03']):
                    raise UnresolvedEconomy('complete the selected Sakura End branch first')
            if unlock == 6 and not all(self.sakura_chapter_done(player, period, cid)
                                       for cid in (chapter['GameplayParam02'], chapter['GameplayParam03'])):
                raise UnresolvedEconomy('Sakura End requires both branches')
            if section == 2161332 and not self.store.db.execute(
                    'SELECT 1 FROM inventory WHERE player_id=? AND item_id=1290235 AND quantity>0',
                    (player,)).fetchone():
                raise UnresolvedEconomy('Sakura End requires a purification flag')
        previous = self.chapters.get(chapter.get('PreChapter'))
        if previous and not all(self.rotation.get(player, period, 'clear', sid, 0)
                                for sid in previous.get('SectionID', [])):
            raise UnresolvedEconomy('previous activity chapter is not cleared this period')
        if enum(row.get('OpenType')) == 2 and row.get('OpenParam') in self.sections:
            if not self.rotation.get(player, period, 'clear', row['OpenParam'], 0):
                raise UnresolvedEconomy('previous activity section is not cleared this period')
        return period

    def frost_values(self, player):
        period = self.period(player)
        row = self.rotation.of_type(13, period)
        if row is None:
            raise UnresolvedEconomy('winter activity is not open')
        chapters = []
        for cid in row['ActivityParam1']:
            stages = self.chapters[cid].get('SectionID', [])
            passed = [sid for sid in stages if self.rotation.get(player, period, 'clear', sid, 0)]
            chapters.append(encode('ActivityShuangHan', {'chapterId': cid,
                'storyPlayState': bool(self.rotation.get(player, period, 'pv', cid, False)),
                'lastPassMissionId': passed[-1] if passed else 0}))
        return {'code': 10, 'activityInfo': chapters}

    def play_frost_story(self, player, chapter):
        period = self.period(player)
        row = self.rotation.of_type(13, period)
        if row is None or chapter not in row['ActivityParam1']:
            raise UnresolvedEconomy('winter chapter is not open')
        previous = self.chapters.get(self.chapters[chapter].get('PreChapter'))
        if previous and not all(self.rotation.get(player, period, 'clear', sid, 0)
                                for sid in previous.get('SectionID', [])):
            raise UnresolvedEconomy('previous activity chapter is not cleared this period')
        self.rotation.put(player, period, 'pv', chapter, True)
        stages = self.chapters[chapter].get('SectionID', [])
        passed = [sid for sid in stages if self.rotation.get(player, period, 'clear', sid, 0)]
        return {'code': 10, 'activityInfo': encode('ActivityShuangHan', {'chapterId': chapter,
                'storyPlayState': True, 'lastPassMissionId': passed[-1] if passed else 0})}

    def complete(self, player, uuid, section, success):
        period = self.rotation.run_period(player, uuid)
        if period is None:
            return
        row = self.store.db.execute('SELECT section_id,settled FROM activity_runs WHERE uuid=?', (uuid,)).fetchone()
        if row['section_id'] != section or row['settled']:
            raise UnresolvedEconomy('activity run mismatch or replay')
        if success:
            if section == 2161332:
                # Charge only a successful checkout, like the refundable stamina
                # cost. The surrounding transaction includes rewards and receipt.
                self.spend(player, period, 1290235, 1, 'sakura-flag:' + uuid)
            if section in self.daily_limits:
                used = self.daily_uses(player, period, section, exclude_uuid=uuid)
                if used >= self.daily_limits[section]:
                    raise UnresolvedEconomy('activity daily challenge limit reached')
                day = (int(self.economy.clock()) + 28800) // 86400
                self.store.db.execute('INSERT INTO server_activity_limits VALUES (?,?,?,?,?) '
                    'ON CONFLICT(player_id,period,day,section_id) DO UPDATE SET used=excluded.used',
                    (player, period.index, day, self.daily_limit_aliases.get(section,section), used + 1))
            count = self.rotation.get(player, period, 'clear', section, 0)
            self.rotation.put(player, period, 'clear', section, count + 1)
            self.event(player, f'clear:{uuid}', 3, section, 1, period=period)
        self.store.db.execute('UPDATE activity_runs SET settled=1 WHERE uuid=?', (uuid,))
        # Entry-only building snapshots are no longer needed after the receipt commits.
        self.store.db.execute("DELETE FROM activity_state WHERE player_id=? AND period=? "
                              "AND namespace='run-buildings' AND state_key=?",
                              (player, period.index, uuid))

    def gameplay_day_counts(self, player, period=None):
        period = period or self.rotation.at()
        if period is None:
            return {}
        day = (int(self.economy.clock()) + 8 * 3600) // 86400
        return {item: self.rotation.get(player, period, f'gameplay-day:{day}', item, 0)
                for row in period.theme['activities'] if enum(row['ActivityType']) == 28
                for item in row.get('ActivityParam4', [])}

    def gameplay_rewards(self, player, period, section, extra_data):
        """ActivityGamePlay1 converts reported maze currency even on defeat.

        Its activity row owns the currency, exchange ratio, output and daily cap;
        these rewards do not mark a failed ordinary battle as cleared.
        """
        from x2server.messages.lobby import MISSION_PAIR
        config = self.sections.get(section, {})
        row = next((r for r in period.theme['activities'] if enum(r['ActivityType']) == 28
                    and config.get('ChapterID') in r.get('ActivityParam1', [])), None)
        if row is None:
            return {}
        currencies, ratios, items = (row.get('ActivityParam2', []), row.get('ActivityParam3', []),
                                    row.get('ActivityParam4', []))
        if not len(currencies) == len(ratios) == len(items) or any(r <= 0 for r in ratios):
            raise UnresolvedEconomy('invalid gameplay exchange configuration')
        if len(extra_data) > 64:
            raise UnresolvedEconomy('too many gameplay currency entries')
        reported = {}
        for raw in extra_data:
            pair = MISSION_PAIR.decode(raw)
            currency, amount = pair.get('Key', 0), pair.get('Value', 0)
            if currency not in currencies:
                continue
            if currency in reported or not 0 <= amount <= 10**7:
                raise UnresolvedEconomy('invalid/duplicate gameplay currency')
            reported[currency] = amount
        day = (int(self.economy.clock()) + 8 * 3600) // 86400
        rewards = {}
        limits = row.get('ActivityReward', [])
        if limits and (len(limits) != len(items) or any(limit < 0 for limit in limits)):
            raise UnresolvedEconomy('invalid gameplay daily limit')
        for index, (currency, ratio, item) in enumerate(zip(currencies, ratios, items, strict=True)):
            quantity = reported.get(currency, 0) // ratio
            previous = self.rotation.get(player, period, f'gameplay-day:{day}', item, 0)
            if limits:
                quantity = min(quantity, max(0, limits[index] - previous))
            if quantity:
                rewards[item] = quantity
                self.rotation.put(player, period, f'gameplay-day:{day}', item, previous + quantity)
        return rewards

    def pov_namespace(self, chapter, period=None):
        """POV 章节进度所在的命名空间 period。

        活动章节 (UnlockActiviyID != 0) 只在对应主题档期内开放, 进度跟着当期走;
        对应活动不在当前档期时返回 None, 由调用方跳过。永久章节 (17 个, 没有
        UnlockActiviyID) 不属于任何档期, 进度放进固定哨兵 period (STATE_PERIOD)。
        ``rotation.get/put/once`` 只用 period.index, 所以哨兵 period 的其余字段
        留空即可。
        """
        if not enum(chapter.get('UnlockActiviyID')):
            return ActivityPeriod(STATE_PERIOD, 0, 0, {})
        period = period or self.rotation.at()
        return period if self.rotation.activity(enum(chapter['UnlockActiviyID']), period) else None

    def pov_chapter_rewards(self, player, section, period=None):
        """Called only by successful, validated battle settlement in its transaction.

        Whole-chapter ClearReward. 只认本命名空间里的 ``pov-clear`` (真实通关),
        不看 economy_clears: 开发解锁工具把 212xxxx 整批预置成 first_uuid='unlock',
        那些行只代表「已解锁」, 不能替玩家把 ClearReward 领掉。
        """
        period = period or self.rotation.at()
        for chapter in self.tables.get('POVChapterInfo', []):
            if section not in (chapter.get('StageID') or []):
                continue
            chapter_period = self.pov_namespace(chapter, period)
            if chapter_period is None:
                # 活动章节在当前档期没有开放; 永久章节的哨兵 period 永远不是 None。
                continue
            self.rotation.put(player, chapter_period, 'pov-clear', section, True)
            if (all(self.rotation.get(player, chapter_period, 'pov-clear', sid, False)
                    for sid in chapter.get('StageID') or [])
                    and self.rotation.once(player, chapter_period,
                                           f"pov-chapter:{chapter['ChapterID']}")):
                rewards = self.economy.gifts([chapter['ClearReward']], allow_daily_random=True)
                self.obtained(player, chapter_period, rewards,
                              f"pov-chapter:{chapter['ChapterID']}")
                return rewards
        return {}

    def mission_values(self, player, activity):
        period, row = self.require(player, activity)
        missions = []
        for chapter in row.get('ActivityParam1', []):
            config = self.chapters.get(chapter)
            if config is None:
                continue
            stages = config.get('SectionID', [])
            passed = [s for s in stages if self.rotation.get(player, period, 'clear', s, 0)]
            challenges = [s for s in config.get('ChallengeLevel', []) if self.rotation.get(player, period, 'clear', s, 0)]
            missions.append(encode('ActivityMissionData', {'chapterId': chapter,
                'lastPastMissionId': passed[-1] if passed else 0, 'pastChallengeId': challenges or [0],
                'playPv': bool(self.rotation.get(player, period, 'pv', chapter, False)), 'passTime': 0}))
        return {'code': 10, 'activityId': activity, 'missionData': missions,
                  # Native OnHandleActivityMissionData sends branch=1 when
                  # branch=0; the wire uses one-based chapter choices.
                  'branch': self.rotation.get(player, period, 'branch', activity,
                      1 if len(row.get('ActivityParam1', [])) == 1 else 0)}

    def unlocked_pools(self, player, period, row):
        """The native pool list contains unlocked stages, not the full catalog."""
        unlocked = []
        for bid in row['ActivityParam1']:
            predecessor = next((self.boxes[previous] for previous in row['ActivityParam1']
                                if self.boxes[previous].get('NextBox') == bid), None)
            if predecessor:
                if predecessor['BoxID'] not in unlocked:
                    continue
                counts = self.rotation.get(player, period, 'pool', predecessor['BoxID'], {})
                if any(counts.get(str(gid), 0) < required for gid, required in
                       zip(predecessor['UnlockGroupID'], predecessor['UnlockGroupTimes'])):
                    continue
            unlocked.append(bid)
        return unlocked

    def pool_values(self, player, activity):
        period, row = self.require(player, activity, 26)
        infos = []
        # RefreshRewardPool populates the client's unlocked-ID list from this
        # response; GetDefalutSelectId selects its last nonempty stage.
        for bid in self.unlocked_pools(player, period, row):
            box = self.boxes[bid]
            counts = self.rotation.get(player, period, 'pool', bid, {})
            pairs = [encode('KeyValuePair_Int32_Int32', {'Key': gid, 'Value': counts.get(str(gid), 0)})
                     for gid in box['GoodsGroupId']]
            infos.append(encode('RewardPoolInfo', {'rewardPoolId': bid, 'goodsIdCountPair': pairs}))
        return {'code': 10, 'activityId': activity, 'rewardPoolInfos': infos}

    def spend(self, player, period, item, amount, key):
        if type(amount) is not int or amount <= 0:
            raise UnresolvedEconomy('invalid activity cost')
        if item in self.economy.CURRENCIES:
            state = self.store.get(player)
            field = self.economy.CURRENCIES[item]
            if state['snapshot'].get(field, 0) < amount:
                raise UnresolvedEconomy('not enough currency')
            state['snapshot'][field] -= amount
            self._save_balance(player, state)
        elif item == 1237900:
            state = self.store.get(player)
            if state['snapshot'].get('mobility', {}).get('power', 0) < amount:
                raise UnresolvedEconomy('not enough power')
            state['snapshot']['mobility']['power'] -= amount
            self._save_balance(player, state)
        else:
            changed = self.store.db.execute('''UPDATE inventory SET quantity=quantity-?
                WHERE player_id=? AND item_id=? AND quantity>=?''', (amount, player, item, amount))
            if not changed.rowcount:
                raise UnresolvedEconomy('not enough activity items')
        # E_ConsumeMaterial is defined in TaskCondition, never a guessed enum.
        condition_type = next((enum(c['CompleteType']) for c in self.conditions.values()
                               if c['CompleteType'].get('enum') == 'E_ConsumeMaterial'), None)
        if condition_type is not None:
            self.event(player, key, condition_type, item, amount, period=period)

    def _save_balance(self, player, state):
        # PlayerStore.save_snapshot commits; never call it inside a purchase.
        from .store import validate_snapshot
        validate_snapshot(state['snapshot'])
        changed = self.store.db.execute('''UPDATE players SET snapshot=?,revision=revision+1
            WHERE id=? AND revision=?''',
            (json.dumps(state['snapshot'], ensure_ascii=False, allow_nan=False), player, state['revision']))
        if not changed.rowcount:
            raise UnresolvedEconomy('player revision conflict')

    def draw_pool(self, player, activity, pool_id, count, key):
        period, row = self.require(player, activity, 26)
        # AncientBoxView.StartDrawOnce/TenTimes 先把请求数钳到自己算出的剩余库存
        # (min(GetRemainNumber(pool), 请求数)) 再发 C2L_ActivityRewardPoolDraw。奖池
        # 信息缺项或阶段刚换期时它会算成 0, 仍然照发请求; 以前这里直接判非法、回 13,
        # 客户端只弹「操作失败」。点抽一次就是抽一次, 库存/解锁/扣费下面都会再校验,
        # 所以把 0 兜底成一次单抽。
        if type(count) is int and count == 0:
            count = 1
        try:
            return self._draw_pool(player, activity, period, row, pool_id, count, key)
        except UnresolvedEconomy as exc:
            # 客户端失败时只显示「操作失败」(code 13), 原因只有服务端知道; 一条日志把
            # 现场打全, 远端服(老大那边)复现一次就能定因。
            logging.getLogger('x2.activity').info(
                'pool draw refused player=%s activity=%s period=%s pool=%s count=%s reason=%s detail=%s',
                player, activity, period.index, pool_id, count, exc,
                self.pool_draw_detail(player, period, row, pool_id))
            raise

    def pool_draw_detail(self, player, period, row, pool_id):
        """抽奖被拒时的现场快照: 报价/余额/已解锁阶段/各档剩余库存(无限档略)。"""
        try:
            box = self.boxes.get(pool_id)
            if box is None:
                return f'pool not in this theme pools={list(row["ActivityParam1"])}'
            counts = self.rotation.get(player, period, 'pool', pool_id, {})
            stock = {gid: self.box_goods[gid]['BuyTimes'] - counts.get(str(gid), 0)
                     for gid in box['GoodsGroupId'] if self.box_goods[gid]['BuyTimes'] < 1000}
            field = self.economy.CURRENCIES.get(box['CostID'])
            if field:
                held = self.store.get(player)['snapshot'].get(field, 0)
            else:
                bag = self.store.db.execute('SELECT quantity FROM inventory WHERE player_id=? AND item_id=?',
                                            (player, box['CostID'])).fetchone()
                held = bag[0] if bag else 0
            return (f'cost={box["CostID"]}x{box["CostNum"]} held={held} '
                    f'unlocked={self.unlocked_pools(player, period, row)} stock={stock}')
        except Exception as exc:  # 诊断失败不能盖掉原始拒绝原因
            return f'<detail unavailable: {exc!r}>'

    def _draw_pool(self, player, activity, period, row, pool_id, count, key):
        if type(count) is not int or not 1 <= count <= 100 or pool_id not in row['ActivityParam1']:
            raise UnresolvedEconomy('invalid draw count or pool')
        box = self.boxes[pool_id]
        with self.economy.transaction():
            if not self.rotation.once(player, period, f'pool-draw:{key}'):
                raise UnresolvedEconomy('duplicate pool draw')
            if pool_id not in self.unlocked_pools(player, period, row):
                raise UnresolvedEconomy('reward pool is locked')
            counts = self.rotation.get(player, period, 'pool', pool_id, {})
            rewards = Counter()
            for _ in range(count):
                eligible = [(gid, weight) for gid, weight in zip(box['GoodsGroupId'], box['GroupProbability'])
                            if counts.get(str(gid), 0) < self.box_goods[gid]['BuyTimes'] and weight > 0]
                if not eligible:
                    raise UnresolvedEconomy('reward pool exhausted')
                ticket = secrets.randbelow(sum(weight for _, weight in eligible))
                for gid, weight in eligible:
                    ticket -= weight
                    if ticket < 0:
                        break
                counts[str(gid)] = counts.get(str(gid), 0) + 1
                goods = self.box_goods[gid]
                rewards[goods['ItemID']] += goods['ItemNum']
            self.spend(player, period, box['CostID'], box['CostNum'] * count, f'pool-cost:{key}')
            source = self.source(period, 'draw', key)
            # 无限池的高星兽主是 E_AutoUsed 凭据 (ItemType 13, FunctionEff 7): 凭据本身
            # 没有 Item.Used, 客户端永远打不开, 直接进背包就是「抽到了却没给」。它的
            # Gift 只写部位 type_id (ItemType 10), 必须按凭据星级落地成实例再经
            # rewardData.rewardEquip 下发, 和活动中心/社团商店同一条路。
            receipts, plain = Counter(), Counter()
            for item, amount in rewards.items():
                (receipts if item in self.economy.auto_used_items else plain)[item] += amount
            granted = Counter()
            equips = []
            if plain:
                granted.update(self.economy._grant(player, source, dict(plain)))
            unverified = {item: amount for item, amount in receipts.items()
                          if type(self.economy.receipt_stars.get(item)) is not int}
            if unverified:
                # 没有星级证据的凭据原样保留, 交给登录补开, 不猜星级。
                granted.update(self.economy._grant(player, f'{source}:receipt-unverified', unverified))
            for star in sorted({self.economy.receipt_stars[item] for item in receipts
                                if item not in unverified}):
                opened, opened_equips = self.economy.grant_auto_used_receipt(
                    player, f'{source}:receipt:{star}',
                    {item: amount for item, amount in receipts.items()
                     if item not in unverified and self.economy.receipt_stars[item] == star}, star)
                granted.update(opened)
                equips.extend(opened_equips)
            self.obtained(player, period, granted, source)
            self.rotation.put(player, period, 'pool', pool_id, counts)
            return {**self.pool_values(player, activity), 'rewardPoolId': pool_id,
                    'rewardData': self.economy.reward_bytes(granted, tuple(equips))}

    def pre_notice(self, player, activity_type, claim=False):
        period = self.period(player)
        expected = 2 if period.theme['group'] == 7 else 1 if period.theme['group'] == 99 else 3
        if activity_type != expected:
            raise UnresolvedEconomy('incorrect activity family')
        row = next(a for a in period.theme['activities'] if enum(a['ActivityType']) in (1, 15, 24))
        state = self.rotation.get(player, period, 'pre-notice', row['ActivityID'], 0)
        if activity_type == 1:
            state = self.rotation.get(player, period, 'dialogue', 0, state)
        # Native ServerTime.GetRefreshTime (0x3e5227c) returns the next
        # 05:00 UTC boundary (13:00 Beijing) after this timestamp. A completed
        # single intro must remain complete across that boundary throughout
        # its period; acknowledging an old timestamp otherwise replays it.
        now = int(self.economy.clock())
        refresh_start = ((now - 5 * 3600) // 86400) * 86400 + 5 * 3600
        completed_floor = max(period.start, refresh_start)
        if state and state < completed_floor:
            state = completed_floor
            self.rotation.put(player, period, 'pre-notice', row['ActivityID'], state)
            if activity_type == 1:
                self.rotation.put(player, period, 'dialogue', 0, state)
        result = {'code': 10, 'activityType': activity_type, 'lastPreNoticSec': state}
        if claim:
            with self.economy.transaction():
                # This is a completion acknowledgement as well as a reward
                # claim. A repeated acknowledgement must unblock the client.
                if state:
                    return result
                if activity_type == 1 and self.economy.clock() >= self.yuexi_preview_end(period):
                    raise UnresolvedEconomy('preview already claimed')
                groups = row.get('ActivityReward') if activity_type in (1, 2) else row.get('ActivityParam2')
                if not groups:
                    raise UnresolvedEconomy('missing preview gift')
                rewards = self.grant(player, period, 'pre-notice', row['ActivityID'], groups)
                state = int(self.economy.clock())
                self.rotation.put(player, period, 'pre-notice', row['ActivityID'], state)
                if activity_type == 1:
                    self.rotation.put(player, period, 'dialogue', 0, state)
                result.update(lastPreNoticSec=state, rewardData=self.economy.reward_bytes(rewards))
        return result
