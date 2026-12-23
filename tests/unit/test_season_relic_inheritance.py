import json

import pytest

from tests.unit.test_origin_season import env
from x2server.messages.season import SEASON_SCHEMAS
from x2server.player.economy import UnresolvedEconomy
from x2server.player.login import relic_item_ids
from x2server.player.season_schedule import MOON_START, LEISURE_START, LEISURE_END


def test_existing_moon_collection_merges_once_and_rewards_stay_local(env):
    store, e, s = env
    ids = sorted(relic_item_ids())
    with e.transaction():
        old = s.state(1)
        old.update(relics=ids[:9] + [ids[0], -1], achievements_claimed=[6007117])
        s.write(1, old)
        store.db.execute('INSERT OR REPLACE INTO inventory VALUES (?,?,?)', (1, ids[10], 1))
    origin = s.instance
    e.clock = lambda: MOON_START
    with e.transaction():
        existing = s.initial(1)
        existing.update(relics=ids[8:10], erosion_inherited=True)
        s.write(1, existing)
    assert s.state(1)['relics'] == ids[:10]
    assert ids[10] in s.owned_relics(1)
    assert s.state(1)['achievements_claimed'] == []
    with e.transaction():
        history = s.operate(1, 'BattlePassHistoryInfo', {}, 'history')
        assert SEASON_SCHEMAS['BattlePassHistoryInfo'].decode(history['historyInfo'][0])['relicCount'] == 10
        row = next(r for r in s.achievement_values(1) if r['achvId'] == 6007418)
        assert row['achvProgress'] == 10 and row['status'] == 1
        assert s.operate(1, 'SeasonAchvReward', {'achvId': 6007418}, 'first')['status'] == 2
    with pytest.raises(UnresolvedEconomy), e.transaction():
        s.operate(1, 'SeasonAchvReward', {'achvId': 6007418}, 'duplicate')
    assert s.state(1)['achievements_claimed'] == [6007418]
    saved = store.db.execute('SELECT state_json FROM season_state WHERE player_id=1 AND instance_id=?',
                             (origin,)).fetchone()
    assert json.loads(saved[0]) == old
    e.clock = lambda: LEISURE_START
    assert s.state(1)['relics'] == ids[:10]
    assert s.state(1)['achievements_claimed'] == []
    assert next(r for r in s.achievement_values(1) if r['achvId'] == 6007616)['status'] == 1
    e.clock = lambda: LEISURE_END
    assert s.state(1)['relics'] == ids[:10]


def test_skip_season_and_exclude_future_other_players_and_instances(env):
    store, e, s = env
    ids = sorted(relic_item_ids())
    with e.transaction():
        state = s.state(1)
        state['relics'] = ids[:3]
        s.write(1, state)
        for pid, instance in [(1, s.origin_instance(1)), (1, 'another-calendar'), (2, s.instance)]:
            store.db.execute('INSERT INTO season_state VALUES (?,?,?)',
                             (pid, instance, json.dumps({'relics': ids[3:6]})))
    e.clock = lambda: LEISURE_START
    assert s.state(1)['relics'] == ids[:3]
    assert s.state(1)['relics'] == ids[:3]
