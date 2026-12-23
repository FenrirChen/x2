"""Date choices, covenant settlement and archive boundaries share real services."""
import asyncio
import copy

import pytest

from tests.unit.test_battle import packet
from tests.unit.test_economy import env
from x2server.messages.date import KEY_VALUE, NPC_DATE
from x2server.player.date import DateService, option_values, write_option
from x2server.player.favor import date_rows, FavorService


def call(service, context, name, **values):
    handler = service.handlers()['C2L_' + name]
    return asyncio.run(handler(context, packet(values, name='C2L_' + name)))


def prepare(env, hero_id=1010):
    store, economy, ctx = env
    from x2server.player.appearance import AppearanceService
    economy.appearance = AppearanceService(store, economy)
    service = DateService(store, economy, clock=lambda: 1800000000)
    with economy.transaction():
        snapshot = store.get(1)['snapshot']
        hero = next((h for h in snapshot['heroes'] if h['id'] == hero_id), None)
        if hero is None:
            hero = copy.deepcopy(snapshot['heroes'][0])
            hero['id'] = hero_id
            snapshot['heroes'].append(hero)
        hero.update(state=2, favor={'level': 19, 'exp': 8100}, favor_breaks=[4, 9, 14])
        economy.save_snapshot(1, snapshot)
        store.db.execute('INSERT INTO inventory VALUES (1,1204011,2) '
                         'ON CONFLICT(player_id,item_id) DO UPDATE SET quantity=2')
        for row in date_rows(hero_id):
            for chip in row['chips']:
                write_option(store, 1, hero_id, row['id'], chip, 1, 1800000000)
    return service, ctx


def test_query_refuses_unowned_hero_and_initializes_locked_chip_list(env):
    store, economy, ctx = env
    service = DateService(store, economy)
    assert call(service, ctx, 'QueryHeroDate', heroId=9999).values['code'] == 13
    answer = call(service, ctx, 'QueryHeroDate', heroId=1003)
    assert answer.values['code'] == 10
    for encoded in answer.values['date']:
        row = NPC_DATE.decode(encoded)
        assert row['option']
        assert all(KEY_VALUE.decode(p)['Value'] == 1 for p in row['option'])


def test_cached_dates_refresh_on_gifts_without_requery(env):
    from x2server.network.dispatcher import Dispatcher
    store, economy, ctx = env
    date = DateService(store, economy)
    favor = date.favor
    dispatcher = Dispatcher({**date.handlers(), **favor.handlers()},
                            refresh_response=date.refresh_after_update)

    def send(name, **values):
        req = packet(dict(heroId=1003, **values), name="C2L_" + name)
        return asyncio.run(dispatcher.dispatch(ctx, req)).response

    def statuses(msg):
        return [NPC_DATE.decode(row)["status"] for row in msg.values["date"]]

    with economy.transaction():
        snapshot = store.get(1)["snapshot"]
        hero = snapshot["heroes"][0]
        hero.update(favor={"level": 11, "exp": favor.levels[12]["Exp"] - 1}, favor_breaks=[4, 9])
        economy.save_snapshot(1, snapshot)
        store.db.execute("INSERT INTO inventory VALUES (1,1204000,999)")
    assert statuses(send("QueryHeroDate")) == [2, 2]
    first = send("AddFavor", opt=2, optionId=1204000, num=1)
    assert first.pushes[-1].message_name == "L2C_QueryHeroDate"
    assert statuses(first.pushes[-1]) == [3, 2]
    assert not any(m.message_name == "L2C_QueryHeroDate" for m in
                   send("AddFavor", opt=2, optionId=1204000, num=1).pushes)
    row = date_rows(1003)[0]
    chip = row["chips"][0]
    assert send("UnLockDateOption", dateId=row["id"], optionId=chip).values["code"] == 10
    last = send("AddFavor", opt=2, optionId=1204000, num=997)
    assert statuses(last.pushes[-1]) == [3, 3]
    assert ctx.session.date_watch is None
    assert last.pushes[-1].values == send("QueryHeroDate").values
    assert any(KEY_VALUE.decode(pair) == {"Key": chip, "Value": 1}
               for pair in NPC_DATE.decode(last.pushes[-1].values["date"][0])["option"])


def test_break_with_banked_experience_unlocks_both_dates_in_one_push(env):
    from x2server.network.dispatcher import Dispatcher
    store, economy, ctx = env
    date = DateService(store, economy)
    favor = date.favor
    with economy.transaction():
        snapshot = store.get(1)["snapshot"]
        snapshot["heroes"][0].update(favor={"level": 9, "exp": favor.levels[14]["Exp"]},
                                    favor_breaks=[4])
        economy.save_snapshot(1, snapshot)
        row = favor.levels[9]
        for item, qty in zip(row["BreakItem"], row["BreakItemNum"], strict=True):
            store.db.execute("INSERT OR REPLACE INTO inventory VALUES (1,?,?)", (item, qty))
    call(date, ctx, "QueryHeroDate", heroId=1003)
    dispatcher = Dispatcher(favor.handlers(), refresh_response=date.refresh_after_update)
    req = packet({"heroId": 1003}, name="C2L_FavorBreak")
    reply = asyncio.run(dispatcher.dispatch(ctx, req)).response
    updates = [m for m in reply.pushes if m.message_name == "L2C_QueryHeroDate"]
    assert len(updates) == 1
    assert [NPC_DATE.decode(d)["status"] for d in updates[0].values["date"]] == [3, 3]
    assert ctx.session.date_watch is None


def test_choices_must_belong_to_the_requested_date(env):
    service, ctx = prepare(env, 1003)
    row, other = date_rows(1003)
    for option in (999999, other['options'][0], row['chips'][0]):
        answer = call(service, ctx, 'SelcetDateOption', heroId=1003,
                      dateId=row['id'], optionEffectId=option)
        assert answer.values['code'] == 13
    answer = call(service, ctx, 'SelcetDateOption', heroId=1003,
                  dateId=row['id'], optionEffectId=row['options'][0])
    assert answer.values['code'] == 10
    assert len(answer.values['option']) == len(row['chips'])


def test_contract_spends_once_grants_skin_and_advances_to_twenty(env):
    store, economy, _ = env
    service, ctx = prepare(env)
    answer = call(service, ctx, 'OpenContract', heroId=1010)
    assert answer.values['code'] == 10
    from x2server.messages.economy import REWARD, REWARD_ITEM
    from x2server.player.wish import WishService
    view = REWARD.decode(answer.values["rewardData"])
    assert [REWARD_ITEM.decode(i)["itemId"] for i in view["rewardItem"]] == [1221004, 1271004]
    skin, = view["transformHero"]
    assert WishService.TRANSFORM_HERO.decode(skin) == {"heroId": 1221004, "transform": False}
    assert store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1204011').fetchone()[0] == 1
    assert dict(store.db.execute('SELECT item_id,quantity FROM inventory WHERE player_id=1 '
                                'AND item_id IN (1221004,1271004)')) == {1221004: 1, 1271004: 1}
    hero = next(h for h in store.get(1)['snapshot']['heroes'] if h['id'] == 1010)
    assert hero['favor']['level'] == 20 and 19 in hero['favor_breaks']
    assert 'L2C_HeroSkinAll' in [p.message_name for p in answer.pushes]
    assert 'L2C_HeroUpdate' in [p.message_name for p in answer.pushes]
    assert call(service, ctx, 'OpenContract', heroId=1010).values['code'] == 13
    assert store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1204011').fetchone()[0] == 1
    assert call(service, ctx, 'QueryHeroDate', heroId=1010).values['skin'] == 1


def test_date_catalog_all_heroes_use_their_own_dates_and_contract_display(env):
    from x2server.messages.economy import REWARD
    from x2server.player.date import covenant_skins
    from x2server.player.favor import date_catalog
    from x2server.player.wish import WishService
    skins = covenant_skins()
    for hero_id in map(int, date_catalog()["by_hero"]):
        service, ctx = prepare(env, hero_id)
        query = call(service, ctx, "QueryHeroDate", heroId=hero_id)
        rows = [NPC_DATE.decode(d) for d in query.values["date"]]
        assert [r["id"] for r in rows] == [d["id"] for d in date_rows(hero_id)]
        assert all(r["status"] == 3 for r in rows)
        response = call(service, ctx, "OpenContract", heroId=hero_id)
        assert response.values["code"] == 10
        reward = REWARD.decode(response.values["rewardData"])
        displayed = [WishService.TRANSFORM_HERO.decode(v)["heroId"]
                     for v in reward.get("transformHero", [])]
        assert displayed == ([skins[hero_id][0]] if hero_id in skins else [])
        assert call(service, ctx, "QueryHeroDate", heroId=hero_id).values["skin"] == 1


@pytest.mark.parametrize('missing', ['item', 'chip', 'experience'])
def test_contract_checks_every_gate_without_spending(env, missing):
    store, economy, _ = env
    service, ctx = prepare(env)
    with economy.transaction():
        if missing == 'item':
            store.db.execute('UPDATE inventory SET quantity=0 WHERE player_id=1 AND item_id=1204011')
        elif missing == 'chip':
            row = date_rows(1010)[0]
            store.db.execute('DELETE FROM hero_date_options WHERE player_id=1 AND hero_id=1010 '
                             'AND date_id=? AND option_id=?', (row['id'], row['chips'][0]))
        else:
            snapshot = store.get(1)['snapshot']
            next(h for h in snapshot['heroes'] if h['id'] == 1010)['favor']['exp'] = 8099
            economy.save_snapshot(1, snapshot)
    held = store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1204011').fetchone()[0]
    assert call(service, ctx, 'OpenContract', heroId=1010).values['code'] == 13
    assert store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1204011').fetchone()[0] == held
    assert not store.db.execute('SELECT 1 FROM hero_contracts WHERE player_id=1').fetchone()


def test_contract_reward_failure_rolls_back_cost_and_state(env, monkeypatch):
    store, economy, _ = env
    service, ctx = prepare(env)
    def fail(*args, **kwargs):
        raise RuntimeError('reward failure')
    monkeypatch.setattr(economy, '_grant', fail)
    with pytest.raises(RuntimeError, match='reward failure'):
        call(service, ctx, 'OpenContract', heroId=1010)
    assert not store.db.execute('SELECT 1 FROM hero_contracts WHERE player_id=1').fetchone()
    assert store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1204011').fetchone()[0] == 2
    assert next(h for h in store.get(1)['snapshot']['heroes'] if h['id'] == 1010)['favor']['level'] == 19


def test_ordinary_final_break_for_every_hero_without_covenant_art(env):
    from x2server.player.date import covenant_skins, is_married
    from x2server.player.favor import date_catalog
    store, economy, ctx = env
    for hid in sorted(set(map(int, date_catalog()["by_hero"])) - covenant_skins().keys()):
        service, ctx = prepare(env, hid)
        favor = service.favor
        def attempt():
            return call(favor, ctx, "FavorBreak", heroId=hid).values["code"]
        def quantity(item):
            return store.db.execute("SELECT quantity FROM inventory WHERE player_id=1 AND item_id=?",
                                    (item,)).fetchone()[0]
        with store.db:
            store.db.execute("INSERT OR REPLACE INTO inventory VALUES (1,1283003,14)")
        assert attempt() == 13 and quantity(1283003) == 14
        with store.db:
            store.db.execute("UPDATE inventory SET quantity=16 WHERE player_id=1 AND item_id=1283003")
        assert attempt() == 10
        hero = next(h for h in store.get(1)["snapshot"]["heroes"] if h["id"] == hid)
        assert hero["favor"]["level"] == 20 and hero["favor_breaks"].count(19) == 1
        assert attempt() == 13 and quantity(1283003) == 1
        assert call(service, ctx, "OpenContract", heroId=hid).values["code"] == 13
        assert quantity(1204011) == 2 and not is_married(store, 1, hid)


def test_genji_break_needs_full_exp_but_no_contract_items_or_date_progress(env):
    store, economy, ctx = env
    service, ctx = prepare(env, 1022)
    with economy.transaction():
        store.db.execute("DELETE FROM hero_date_options WHERE player_id=1 AND hero_id=1022")
        store.db.execute("DELETE FROM inventory WHERE player_id=1 AND item_id=1204011")
        store.db.execute("INSERT OR REPLACE INTO inventory VALUES (1,1283003,15)")
        snapshot = store.get(1)["snapshot"]
        hero = next(h for h in snapshot["heroes"] if h["id"] == 1022)
        hero["favor"]["exp"] = 8099
        economy.save_snapshot(1, snapshot)
    assert call(service.favor, ctx, "FavorBreak", heroId=1022).values["code"] == 13
    assert store.db.execute("SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1283003").fetchone()[0] == 15
    with economy.transaction():
        hero["favor"]["exp"] = 8100
        economy.save_snapshot(1, snapshot)
    assert call(service.favor, ctx, "FavorBreak", heroId=1022).values["code"] == 10
    assert store.db.execute("SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1283003").fetchone()[0] == 0


def test_ordinary_break_cannot_bypass_the_covenant(env):
    service, ctx = prepare(env)
    favor = FavorService(service.store, service.economy)
    hero = next(h for h in service.store.get(1)['snapshot']['heroes'] if h['id'] == 1010)
    assert favor._break(1, 1010, hero).values['code'] == 13
    assert option_values(service.store, 1, 1010)
