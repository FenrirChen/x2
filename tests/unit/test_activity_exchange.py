from tests.activity_calendar_helpers import activity_start, next_activity_cycle
"""All supplied exchange rows must deliver, charge and cap atomically."""
import pytest
import asyncio
import json
from importlib.resources import files

from tests.unit.test_economy import env, rewards
from tests.unit.test_activity_rotation import activity
from x2server.player.activity_exchange import ActivityExchange
from x2server.player.activity_rotation import ActivityRotation
from x2server.player.appearance import AppearanceService
from x2server.player.economy import UnresolvedEconomy
from x2server.network.dispatcher import DispatchContext
from x2server.network.session import SessionState
from x2server.messages.activity import ACTIVITY_SCHEMAS
from x2server.messages.economy import ECONOMY_SCHEMAS, TASK
from tests.unit.test_battle import packet


def open_shop(service, economy, shop, period):
    rule = shop['unlock']
    with economy.transaction():
        if rule['kind'] == 'period_item':
            service.obtained(1, period, {i: 1 for i in rule['items']}, f'test:unlock:{shop["shopId"]}')
        elif rule['kind'] == 'item_count':
            economy._grant(1, f'test:souls:{shop["shopId"]}',
                           {i: 1 for i in rule['items'][:rule['count']]})
        elif rule['kind'] == 'memory_count':
            service.obtained(1, period, {1290100 + i: 1 for i in range(1, rule['count'] + 1)}, f'test:unlock:{shop["shopId"]}')
        elif rule['kind'] == 'chapter_pass':
            for sid in service.chapters[rule['chapter']]['SectionID']:
                service.rotation.put(1, period, 'clear', sid, 1)


def test_yuexi_client_shop_rows_match_purchase_unlock_rules(activity):
    _, _, service, _ = activity
    exchange = ActivityExchange(service)
    import json
    from pathlib import Path
    catalog = json.loads((Path(__file__).resolve().parents[2] /
        'src/x2server/data/activity_rotation_catalog.json').read_text(encoding='utf-8'))
    rows = {r['ShopID']: r for r in catalog['tables']['ShopConfig']}
    for shop_id, count in zip(range(887, 891), (0, 1, 2, 4)):
        assert rows[shop_id]['ShopParam1'] == 70011
        assert rows[shop_id]['ShopParam2'] == [count]
        assert rows[shop_id]['ShopIcon']
        assert exchange.shops[shop_id]['unlock'] == {'kind': 'item_count', 'items': list(range(1290189, 1290193)), 'count': count}


@pytest.mark.parametrize('group', [7, 33, 13, 99])
def test_all_stages_visible_before_unlock_but_purchase_gates_remain(activity, group):
    _, economy, service, now = activity
    exchange = ActivityExchange(service)
    index = next(i for i, theme in enumerate(service.rotation.themes) if theme['group'] == group)
    now[0] = activity_start(index)
    period = service.period(1)
    family = 2 if group == 7 else 1 if group == 99 else 3
    result = exchange.activity_listing(1, family)
    ACTIVITY_SCHEMAS['L2C_ActivityShop'].encode(result)
    stages = sorted((s for s in exchange.shops.values() if s['group'] == group), key=lambda s: s['stage'])
    rows = [ACTIVITY_SCHEMAS['ActivityShopGoods'].decode(wire) for wire in result['goodsList']]
    assert [row['shopId'] for row in rows] == [s['shopId'] for s in stages]
    assert all(row['goods'] for row in rows)
    for shop in stages:
        if not exchange.unlocked(1, period, shop):
            with pytest.raises(UnresolvedEconomy, match='locked'):
                exchange.listing(1, shop['shopId'])
            offer = shop['goods'][0]
            with pytest.raises(UnresolvedEconomy, match='locked'):
                exchange.buy(1, shop['shopId'], offer['goodsId'], 1, f'locked:{shop["shopId"]}')
        open_shop(service, economy, shop, period)
        assert exchange.listing(1, shop['shopId'])['code'] == 10


@pytest.mark.parametrize('group', [7, 33, 13, 99])
def test_wrong_activity_family_still_lists_current_theme(activity, group):
    """客户端 family 与当前主题不一致时不能整包失败。

    失败会让客户端一直停在上一个主题缓存的店铺里, 玩家看到的每个商品点下去都
    只会得到「操作失败」。服务端仍应按当前主题下发, 保持 UI 与状态一致。
    """
    _, _, service, now = activity
    exchange = ActivityExchange(service)
    index = next(i for i, theme in enumerate(service.rotation.themes) if theme['group'] == group)
    now[0] = activity_start(index)
    family = 2 if group == 7 else 1 if group == 99 else 3
    result = exchange.activity_listing(1, family + 1)
    rows = [ACTIVITY_SCHEMAS['ActivityShopGoods'].decode(wire) for wire in result['goodsList']]
    expected = {s['shopId'] for s in exchange.shops.values() if s['group'] == group}
    assert {row['shopId'] for row in rows} == expected


@pytest.mark.parametrize('shop_id', [860, 861, 862, 871, 872, 873, 874, 876, 877, 878, 879, 887, 888, 889, 890])
def test_purchase_details_use_exact_wire_contract(activity, shop_id):
    _, economy, service, now = activity
    exchange = ActivityExchange(service)
    shop = exchange.shops[shop_id]
    index = next(i for i, theme in enumerate(service.rotation.themes) if theme['group'] == shop['group'])
    now[0] = activity_start(index)
    period = service.period(1)
    open_shop(service, economy, shop, period)
    from x2server.network.dispatcher import DispatchContext
    from x2server.network.session import SessionState
    ctx = DispatchContext('shop-test', 'local', SessionState('shop-test', 'session', player_id=1))
    for offer in shop['goods']:
        request = {'goodsId': offer['goodsId']}
        result = asyncio.run(exchange.handle(ctx, packet(request, name='C2L_QueryGoodsInfo'),
                                             'C2L_QueryGoodsInfo', request))
        values = ECONOMY_SCHEMAS[result.message_name].decode(ECONOMY_SCHEMAS[result.message_name].encode(result.values))
        assert values['code'] == 10 and values['goodsId'] == offer['goodsId']
        assert values['shopId'] == shop_id and values['itemNum'] == offer['num']
        assert values['price'] == offer['price'] and values['currencyType'] == offer['currencyType']


@pytest.mark.parametrize('shop_id', [860, 861, 862, 863, 864, 865, 866, 871, 872, 873, 874, 876, 877, 878, 879, 887, 888, 889, 890])
def test_every_supplied_offer_delivers_and_period_stock_resets(activity, shop_id):
    store, economy, service, now = activity
    exchange = ActivityExchange(service)
    shop = exchange.shops[shop_id]
    index = next(i for i, t in enumerate(service.rotation.themes) if t['group'] == shop['group'])
    weeks = [i for i in range(36) if service.rotation.theme_slot(i) == index]
    now[0] = service.rotation.bounds(weeks[0])[0]
    period = service.period(1)
    open_shop(service, economy, shop, period)
    assert exchange.listing(1, shop_id)['code'] == 10
    currency = shop['goods'][0]['currencyItemId']
    with economy.transaction():
        economy._grant(1, 'test:currency', {currency: 10000000})
    for offer in shop['goods']:
        gid, item = offer['goodsId'], offer['itemId']
        before = store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=?', (currency,)).fetchone()[0]
        result = exchange.buy(1, shop_id, gid, 1, f'test:{gid}')
        assert result['code'] == 10
        assert rewards(result['rewardData']) == {item: offer['num']}
        assert exchange.count(1, period, gid) == 1
        assert store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=?', (currency,)).fetchone()[0] == before - offer['price']
        assert exchange.buy(1, shop_id, gid, 1, f'test:{gid}') == result
        assert exchange.count(1, period, gid) == 1
        if item in ActivityExchange.UNLIMITED_ITEM_IDS:
            # 不限购的货品没有上限, 买过原 canBuyTimes 之后仍然成交。
            assert exchange.buy(1, shop_id, gid, offer['canBuyTimes'], f'unlimited:{gid}')['code'] == 10
            assert exchange.count(1, period, gid) == 1 + offer['canBuyTimes']
            continue
        with pytest.raises(UnresolvedEconomy, match='stock exhausted'):
            exchange.buy(1, shop_id, gid, offer['canBuyTimes'], f'over:{gid}')
    now[0] = service.rotation.bounds(weeks[1])[0]
    assert all(exchange.count(1, service.period(1), g['goodsId']) == 0 for g in shop['goods'])


def test_sakura_derived_stages_match_osiris_amount_and_stock(activity):
    _, _, service, _ = activity
    exchange = ActivityExchange(service)
    raw = json.loads(files('x2server').joinpath('data/activity_exchange_catalog.json').read_text(encoding='utf8'))
    original = {g['goodsId']: g['price'] for shop in raw['shops'] for g in shop['goods']}
    for stage in range(2, 5):
        sakura = exchange.shops[870 + stage]['goods']
        osiris = exchange.shops[875 + stage]['goods']
        assert len(sakura) == len(osiris)
        for actual, reference in zip(sakura, osiris):
            assert actual['num'] == reference['num']
            assert actual['canBuyTimes'] == reference['canBuyTimes']
            # Derivation uses original prices, before either shop is discounted.
            assert actual['price'] == max(1, original[reference['goodsId']] * 5 // 9) // 2
            assert actual['itemId'] == (1251170 if reference['itemId'] == 1251140 else reference['itemId'])


def test_insufficient_currency_and_failure_leave_no_purchase(activity, monkeypatch):
    store, economy, service, now = activity
    exchange = ActivityExchange(service)
    now[0] = activity_start(1)
    offer = exchange.shops[871]['goods'][0]
    period = service.period(1)
    gid = offer['goodsId']
    with pytest.raises(UnresolvedEconomy, match='not enough'):
        exchange.buy(1, 871, gid, 1, 'no-money')
    assert exchange.count(1, period, gid) == 0
    with economy.transaction():
        economy._grant(1, 'test:currency', {1237978: 1000})
    def fail(*args, **kwargs):
        raise UnresolvedEconomy('test delivery failure')
    monkeypatch.setattr(economy, '_grant', fail)
    with pytest.raises(UnresolvedEconomy, match='delivery failure'):
        exchange.buy(1, 871, gid, 1, 'fail')
    assert exchange.count(1, period, gid) == 0
    assert store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1237978').fetchone()[0] == 1000
    assert not store.db.execute("SELECT 1 FROM activity_receipts WHERE request_key='fail'").fetchone()


def test_wrong_theme_and_mismatched_goods_rejected(activity):
    _, economy, service, now = activity
    exchange = ActivityExchange(service)
    now[0] = next_activity_cycle(activity_start(1))
    # 樱之岛复刻期同样会补齐开店线索 (见 shop_unlock_override), 872 不应再锁死。
    assert exchange.listing(1, 872)['code'] == 10
    with pytest.raises(UnresolvedEconomy, match='closed'):
        exchange.listing(1, 860)
    offer = exchange.shops[871]['goods'][0]
    with pytest.raises(UnresolvedEconomy, match='mismatched'):
        exchange.buy(1, 999999, offer['goodsId'], 1, 'wrong-shop')


def group_slot(service, group, first=0):
    """找到主题 group 对应的活动周期起点。"""
    for index in range(first, first + 14):
        start = activity_start(index)
        period = service.rotation.at(start)
        if period is not None and period.theme['group'] == group:
            return start, period, index
    raise AssertionError(f'group {group} not scheduled')


def test_buy_tolerates_sibling_stage_shop_id_inside_same_theme(activity):
    """客户端对恢复出来的店没有本地表, 回传的 shopId 可能落到同主题的另一阶段。"""
    _, economy, service, now = activity
    exchange = ActivityExchange(service)
    start, period, _ = group_slot(service, 13)
    now[0] = start
    economy._grant(1, 'test:shop-currency', {1237982: 100000})
    offer = exchange.shops[876]['goods'][0]
    result = exchange.buy(1, 877, offer['goodsId'], 1, 'sibling-stage')
    assert result['code'] == 10 and result['shopId'] == 876


def test_buy_rejects_shop_id_from_another_theme(activity):
    _, economy, service, now = activity
    exchange = ActivityExchange(service)
    start, period, _ = group_slot(service, 13)
    now[0] = start
    economy._grant(1, 'test:shop-currency', {1237982: 100000})
    offer = exchange.shops[876]['goods'][0]
    with pytest.raises(UnresolvedEconomy, match='mismatched'):
        exchange.buy(1, 860, offer['goodsId'], 1, 'other-theme')


def test_chapter_pass_shop_resets_unlock_after_period_rotation(activity):
    """每期重置商店门槛，不使用历史周期的通关记录。"""
    _, economy, service, now = activity
    exchange = ActivityExchange(service)
    start, period, index = group_slot(service, 13)
    now[0] = start
    shop = exchange.shops[877]
    assert shop['group'] == period.theme['group']
    assert not exchange.unlocked(1, period, shop)
    open_shop(service, economy, shop, period)
    assert exchange.unlocked(1, period, shop)
    later_start, later, _ = group_slot(service, 13, index + 1)
    now[0] = later_start
    assert later.index != period.index
    assert not exchange.unlocked(1, later, shop)


def test_buy_goods_is_owned_even_when_client_shop_id_is_unknown(activity):
    _, _, service, _ = activity
    exchange = ActivityExchange(service)
    goods = next(iter(exchange.goods))
    assert exchange.owns('C2L_BuyGoods', {'shopId': 0, 'goodsId': goods})
    assert not exchange.owns('C2L_BuyGoods', {'shopId': 0, 'goodsId': 1})
    assert exchange.owns('C2L_ShopGoods', {'shopId': 876})
    assert not exchange.owns('C2L_ShopGoods', {'shopId': 0})


def test_winter_fallback_cost_and_moon_typo_use_unit_price(activity):
    _, _, service, _ = activity
    exchange = ActivityExchange(service)
    for sid in (860, 861, 862):
        row = exchange.shops[sid]['goods'][-1]
        assert (row['itemId'], row['num'], row['price'], row['currencyItemId']) == (1237901, 1000, 5, 1237985)
    mini = next(g for g in exchange.shops[890]['goods'] if g['itemId'] == 1203001)
    assert mini['price'] == 30 and mini['canBuyTimes'] == 10
    refresh = next(g for g in exchange.shops[862]['goods'] if g['itemId'] == 1202085)
    assert refresh['price'] == 25


def test_sakura_clue_shops_unlock_in_every_sakura_period(activity):
    """樱之岛每一轮复刻都要补齐三个开店线索。

    复刻期没有岛内探索节奏, 线索 1104011/1104021/1104031 拿不到, 872-874 会一直锁着。
    线索每期各补一次 (换期重补), 同一期重复查询不会重复发放。
    """
    store,e,a,now=activity
    now[0]=a.rotation.FIRST_END
    period=a.period(1)
    assert period.index==1_000_001
    a.query_activity(1)
    x=ActivityExchange(a)
    assert all(x.unlocked(1,period,s) for s in x.shops.values() if s['group']==33)
    clues=(1104011,1104021,1104031)
    def held():
        return [store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=?',(i,)).fetchone()[0] for i in clues]
    assert held()==[1,1,1]
    a.query_activity(1)
    assert held()==[1,1,1]
    now[0]=next_activity_cycle(now[0])
    later=a.period(1)
    assert later.theme['group']==33
    assert a.shop_unlock_override(later)
    a.query_activity(1)
    assert all(x.unlocked(1,later,s) for s in x.shops.values() if s['group']==33)
    assert held()==[1,1,1]
    a.query_activity(1)
    assert held()==[1,1,1]


def test_all_activity_prices_halved_once_with_floor(activity):
    _, _, service, _ = activity
    original = json.loads(files('x2server').joinpath('data/activity_exchange_catalog.json').read_text(encoding='utf8'))
    extra = json.loads(files('x2server').joinpath('data/sakura_end.json').read_text(encoding='utf8'))
    raw = {g['goodsId']: g for shop in original['shops'] + extra['shops'] for g in shop['goods']}
    for exchange in (ActivityExchange(service), ActivityExchange(service)):
        for gid, (_, offer) in exchange.goods.items():
            assert offer['price'] == raw[gid]['price'] // 2
            assert offer['num'] == raw[gid]['num']
            assert offer['canBuyTimes'] == raw[gid]['canBuyTimes']
    assert any(g['price'] % 2 for g in raw.values())
    for box in service.tables['ActivityBox']:
        assert service.boxes[box['BoxID']]['CostNum'] == box['CostNum'] // 2


def test_yuexi_soul_gates_count_owned_kinds_not_copies_or_fragments(activity):
    store, economy, service, now = activity
    now[0] = activity_start(6)
    exchange = ActivityExchange(service)
    period = service.period(1)
    def gates():
        return [exchange.unlocked(1, service.period(1), exchange.shops[sid]) for sid in range(887,891)]
    assert gates() == [True, False, False, False]
    with economy.transaction():
        economy._grant(1, 'test:all-old-fragments', {i:1 for i in range(1290101,1290125)})
        for i in range(1290101,1290125):
            service.rotation.put(1, period, 'obtained-item', i, 1)
    assert gates() == [True, False, False, False]
    for index, item in enumerate(range(1290189,1290193)):
        with economy.transaction():
            economy._grant(1, f'test:soul:{item}', {item:3})
        assert gates() == [[True,True,False,False],[True,True,True,False],
                           [True,True,True,False],[True,True,True,True]][index]
    now[0] = next_activity_cycle(now[0])
    assert gates() == [True, True, True, True]  # Inventory survives rotations.


def test_yuexi_complete_pov_chapters_unlock_successive_shop_stages(activity):
    _, economy, service, now = activity
    now[0] = activity_start(6)
    exchange = ActivityExchange(service)
    chapters = {c['ChapterID']: c for c in service.tables['POVChapterInfo']}
    for index, cid in enumerate((2021511,2022811,2021023,2022711)):
        chapter = chapters[cid]
        for stage, sid in enumerate(chapter['StageID']):
            with economy.transaction():
                granted = service.pov_chapter_rewards(1, sid)
                economy._grant(1, f'test:pov:{sid}', granted)
            assert bool(granted) == (stage == len(chapter['StageID'])-1)
        period = service.period(1)
        gates = [exchange.unlocked(1, period, exchange.shops[sid]) for sid in range(887,891)]
        assert gates == [[True,True,False,False],[True,True,True,False],
                         [True,True,True,False],[True,True,True,True]][index]
        with economy.transaction():
            assert service.pov_chapter_rewards(1, chapter['StageID'][-1]) == {}


@pytest.mark.parametrize('shared', [False, True])
def test_skin_good_delivers_and_pushes_hero_appearance(activity, shared):
    """买下皮肤类货品后必须回 L2C_HeroSkinAll / L2C_HeroSkinUpdate。

    客户端的外观页只按这两条推送重读某神格的已拥有形象, 只回 L2C_BuyGoods 时货
    已经进了背包, 但外观页会一直显示「未获得」 (同 appearance_shop 售出后的推送)。
    """
    store, economy, service, now = activity
    snapshot = store.get(1)['snapshot']
    snapshot['heroes'].append({'id': 1010, 'state': 2, 'level': 1, 'star': 1})
    store.save_snapshot(1, snapshot, store.get(1)['revision'])
    exchange = ActivityExchange(service, AppearanceService(store, economy))
    if shared:
        economy.appearance = exchange.appearance
    index = next(i for i, theme in enumerate(service.rotation.themes) if theme['group'] == 99)
    now[0] = activity_start(index) + 3600
    period = service.period(1)
    shop = exchange.shops[889]
    open_shop(service, economy, shop, period)
    offer = next(g for g in shop['goods'] if g['itemId'] == 1221003)
    with economy.transaction():
        economy._grant(1, 'test:skin-push', {offer['currencyItemId']: 100000})
    request = {'shopId': 889, 'goodsId': offer['goodsId'], 'buyNum': 1}
    ctx = DispatchContext('test', 'local', SessionState('test', 'skin-push', player_id=1))
    response = asyncio.run(exchange.handle(ctx, packet(request, 993, 'C2L_BuyGoods'),
                           'C2L_BuyGoods', request))
    assert response.values['code'] == 10
    assert store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1221003').fetchone()[0] == 1
    pushed = [p.message_name for p in response.before_response + response.pushes]
    assert pushed.count('L2C_HeroSkinAll') == pushed.count('L2C_HeroSkinUpdate') == 1

    from x2server.messages.appearance import HERO_SKIN
    skin_push=next(p for p in response.before_response + response.pushes if p.message_name=='L2C_HeroSkinUpdate')
    assert 1221003 in HERO_SKIN.decode(skin_push.values['skin'])['skinIds']
    replay=asyncio.run(exchange.handle(ctx,packet(request,993,'C2L_BuyGoods'),'C2L_BuyGoods',request))
    assert replay.values==response.values
    assert store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1221003').fetchone()[0]==1


@pytest.mark.parametrize('first,second', [(9088921, 1950701), (1950701, 9088921)])
def test_yuexi_card_and_cached_skin_offer_share_stock(activity, first, second):
    store, economy, service, now = activity
    now[0] = service.rotation.bounds(10)[0] + 3600
    period = service.period(1)
    exchange = ActivityExchange(service)
    open_shop(service, economy, exchange.shops[889], period)
    with economy.transaction():
        economy._grant(1, 'skin-budget', {1237989: 2400})
    from x2server.messages.economy import GOODS
    def listing():
        goods = map(GOODS.decode, exchange.listing(1, 889)['goods'])
        return next(g for g in goods if g['itemId'] == 1221003)
    card = next(a for a in period.theme['activities'] if a['ActivityID'] == 70011)
    assert listing()['goodsId'] == card['ActivityParam4'][0] == 1950701
    assert listing()['price'] == 1200
    assert exchange.owns('C2L_BuyGoods', {'goodsId': first})
    assert exchange.buy(1, 889, first, 1, 'first')['code'] == 10
    assert listing()['hasBuyTimes'] == 1
    assert service.rotation.get(1, period, 'shop-count', 9088921, 0) == 1
    with pytest.raises(UnresolvedEconomy, match='stock exhausted'):
        exchange.buy(1, 889, second, 1, 'second')
    assert store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=1237989').fetchone()[0] == 1200


def test_unlimited_gift_reports_large_stock_and_keeps_cumulative_count(activity):
    """影域礼包 (1203010) 不限购: 下发大库存, 但购买次数照常累加, 其它货品不变。

    客户端的 CommonShopView_GoodsItem_SetData 用 canBuyTimes 当总库存、剩余 =
    canBuyTimes - hasBuyTimes; 剩余 <= 0 就画售罄, 所以这里必须是大正数而不是 0。
    """
    store, economy, service, now = activity
    exchange = ActivityExchange(service)
    shop = exchange.shops[890]
    index = next(i for i, t in enumerate(service.rotation.themes) if t['group'] == shop['group'])
    now[0] = activity_start(index)
    period = service.period(1)
    open_shop(service, economy, shop, period)
    offer = next(g for g in shop['goods'] if g['itemId'] == 1203010)
    assert offer['canBuyTimes'] == 999
    assert exchange.stock(offer) == ActivityExchange.UNLIMITED_STOCK
    assert exchange.goods_values(1, period, offer)['canBuyTimes'] == ActivityExchange.UNLIMITED_STOCK
    with economy.transaction():
        economy._grant(1, 'test:unlimited', {offer['currencyItemId']: offer['price'] * 2500})
    assert exchange.buy(1, 890, offer['goodsId'], 999, 'unlimited:1')['code'] == 10
    assert exchange.buy(1, 890, offer['goodsId'], 999, 'unlimited:2')['code'] == 10
    assert exchange.count(1, period, offer['goodsId']) == 1998   # 超过原来的 999 上限
    other = next(g for g in shop['goods'] if g['itemId'] != 1203010)
    assert exchange.stock(other) == other['canBuyTimes']


def test_unlimited_gift_has_no_cumulative_ceiling_and_replay_is_free(activity):
    store, economy, service, now = activity
    exchange = ActivityExchange(service)
    shop = exchange.shops[890]
    now[0] = activity_start(next(i for i,t in enumerate(service.rotation.themes)
                                 if t['group'] == shop['group']))
    period = service.period(1)
    open_shop(service, economy, shop, period)
    offer = next(g for g in shop['goods'] if g['itemId'] == 1203010)
    gid = offer['goodsId']
    old = exchange.UNLIMITED_STOCK
    with economy.transaction():
        service.rotation.put(1, period, 'shop-count', gid, old)
        economy._grant(1, 'unlimited-boundary-funds', {offer['currencyItemId']: offer['price'] * 2})
    before = store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=?',
                              (offer['currencyItemId'],)).fetchone()[0]
    values = exchange.goods_values(1, period, offer)
    assert values['canBuyTimes'] - values['hasBuyTimes'] == old
    result = exchange.buy(1, 890, gid, 2, 'unlimited-boundary')
    assert result['code'] == 10 and result['hasBuyTimes'] == old + 2
    assert exchange.buy(1, 890, gid, 2, 'unlimited-boundary') == result
    after = store.db.execute('SELECT quantity FROM inventory WHERE player_id=1 AND item_id=?',
                             (offer['currencyItemId'],)).fetchone()[0]
    assert before - after == offer['price'] * 2
    assert exchange.goods_values(1, period, offer)['canBuyTimes'] > old + 2
    with pytest.raises(UnresolvedEconomy):
        exchange.buy(1, 890, gid, 1, 'unfunded-unlimited')
    assert exchange.count(1, period, gid) == old + 2


def test_buy_does_not_push_whole_activity_shop(activity):
    """购买后不能再补推整包 L2C_ActivityShop, 否则商店列表会被滚回当前页顶部。

    客户端 ShopModule.ReceiveActivityShop (@0x17A7B10) 收到整包后 FireEvent(0xb9);
    CommonShopView 给 0xb9 注册的处理器是 RefreshShopData (@0x01844014), 它重建
    LoopListView2 并 MovePanelToItemIndex(GetCurrentShopIndex(), 0), 表现为「每次
    兑换后列表位置重置」。L2C_BuyGoods 回执已带回 hasBuyTimes 并触发 0x29 单格刷新,
    所以回执足够; 只有皮肤类货品需要额外的 L2C_HeroSkinAll / L2C_HeroSkinUpdate。
    """
    store, economy, service, now = activity
    exchange = ActivityExchange(service)
    shop = exchange.shops[887]
    now[0] = activity_start(next(i for i, t in enumerate(service.rotation.themes)
                                 if t['group'] == shop['group'])) + 3600
    period = service.period(1)
    open_shop(service, economy, shop, period)
    offer = next(g for g in shop['goods'] if g['itemId'] != 1203010)
    with economy.transaction():
        economy._grant(1, 'test:no-whole-push', {offer['currencyItemId']: 100000})
    request = {'shopId': 887, 'goodsId': offer['goodsId'], 'buyNum': 1}
    ctx = DispatchContext('test', 'local', SessionState('test', 'no-whole-push', player_id=1))
    response = asyncio.run(exchange.handle(ctx, packet(request, 994, 'C2L_BuyGoods'),
                                            'C2L_BuyGoods', request))
    assert response.values['code'] == 10 and response.values['hasBuyTimes'] == 1
    assert exchange.count(1, period, offer['goodsId']) == 1
    pushed = [p.message_name for p in response.pushes]
    assert 'L2C_ActivityShop' not in pushed, pushed


def test_sakura_hidden_branch_clues_unlock_and_complete_tasks_in_every_sakura_period(activity):
    """樱之岛两个隐藏支线 (食粮补充/钥匙) 的解锁线索要由服务端补发。

    章节 2060721/2060724 是 E_ItemUnlock, 分别需要 1104006 (石灯·六) /
    1104017 (神龛·七); 复刻期没有岛内探索节奏, 拿不到线索就进不了支线,
    任务 5000278/5000281 永远停在 0/1。补发后章节可进、通关能推进并领取任务。
    """
    store, economy, service, now = activity
    chapters = {r['ID']: r for r in service.tables['ActivityDungeon']}
    assert chapters[2060721]['SectionID'] == [2161012]
    assert chapters[2060721]['GameplayParam02'] == 1104006
    assert chapters[2060724]['SectionID'] == [2161015]
    assert chapters[2060724]['GameplayParam02'] == 1104017

    # 非樱之岛主题不补线索。
    now[0] = activity_start(0)
    assert service.period(1).theme['group'] == 37
    service.query_activity(1)
    assert not store.db.execute(
        'SELECT 1 FROM inventory WHERE player_id=1 AND item_id IN (1104006,1104017)').fetchall()

    # 樱之岛首期: 即使已经记过商店线索标记, 隐藏支线线索仍独立补发且幂等。
    now[0] = service.rotation.FIRST_END
    period = service.period(1)
    assert period.theme['group'] == 33
    with economy.transaction():
        service.rotation.put(1, period, 'shop-unlock', 'all', True)
    def held():
        return dict(store.db.execute(
            'SELECT item_id,quantity FROM inventory WHERE player_id=1 AND item_id IN (1104006,1104017)'))
    service.query_activity(1)
    assert held() == {1104006: 1, 1104017: 1}
    service.query_activity(1)
    assert held() == {1104006: 1, 1104017: 1}

    # 两个隐藏支线可入场、通关，并推进对应任务到可领取。
    for sid, tid in ((2161012, 5000278), (2161015, 5000281)):
        with economy.transaction():
            assert service.admission(1, sid).theme['group'] == 33
            service.rotation.bind_run(1, sid, f'hidden-{sid}')
            service.complete(1, f'hidden-{sid}', sid, True)
        state = next(r for r in map(TASK.decode, service.task_values(1, 9, 72035)['taskList'])
                     if r['taskId'] == tid)
        assert state['taskProgress'] == 1 and state['taskStatus'] == 3
        assert service.claim_task(1, tid, 9, 72035)['code'] == 10

    # 复刻期同样补发 (独立按 period 记账, 不会重复增加已有线索)。
    now[0] = next_activity_cycle(now[0])
    later = service.period(1)
    assert later.theme['group'] == 33
    service.query_activity(1)
    assert held() == {1104006: 1, 1104017: 1}
