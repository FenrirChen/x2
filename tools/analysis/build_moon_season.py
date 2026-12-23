"""Build online Moon and Leisure data from decoded client tables, from repository root."""
import json
import re
from pathlib import Path

tables = Path('docs/knowledge/season_research_20261012/tables')
dest = Path('src/x2server/data')


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def table(name):
    return read(tables / (name + '.json'))


def save(name, data):
    (dest / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf8')


def achievements(activity):
    lang = {r['Key']: r.get('Chinese') for r in read(Path('../moni/data/raw/Language.json'))}
    previous = {r['description']: r for r in read(dest / 'season_catalog.json')['battlepassachievement']}
    items = {6007461: 1270308, 6007462: 1221603, 6007474: 1290020,
             6007653: 1270311, 6007654: 1222204, 6007666: 1290020}
    for row in table('battlepassachievement'):
        if row['ActivityID'] != activity or row['IsUse']['value'] != 1:
            continue
        aid = row['AchievementID']
        text = lang[row['AchievementDescribe']]
        crystal = re.fullmatch(r'累计净化水晶(\d+)次', text)
        boxes = re.fullmatch(r'累计开启乐园之匣(\d+)次', text)
        if boxes:
            wire = int(boxes[1])
            rule = dict(kind='park_boxes', target=wire)
        elif crystal:
            wire = int(crystal[1])
            rule = dict(kind='purified_crystals', target=wire)
        elif aid in items:
            wire = 1
            rule = dict(kind='items', items=[items[aid]], target=1)
        else:
            normalized = text.replace('暇裕时光', '起源悖论').replace('试炼梦境', '蚀之世')
            old = previous[normalized.replace('月相明暗', '起源悖论').replace('净之刻', '蚀之世')]
            wire, rule = old['wire_target'], old['rule'].copy()
            if '魂器' in text:
                rule['kind'] = 'artifact_star'
        yield dict(row, description=text, rule=rule, wire_target=wire)


def build_shop(key, shop_id, activity, ticket):
    shop = read(dest / 'origin_season_shop.json')
    shop.update(shopId=shop_id, activityId=activity, source=f'Shop {shop_id} slots, previous season offers and prices')
    config = next(r for r in table('shopconfig') if r['ShopID'] == shop_id)
    groups = {r['GroupID']: r for r in table('shopgoodsgroup')}
    slots = {}
    for group, exp in zip(config['GoodsGroupId'], config['ShopParam2'], strict=True):
        row = groups[group]
        assert row['ShopResourceType']['value'] == shop['currencyType']
        slots.setdefault(exp // 1000, []).append(row['GoodsID'])
    # Spare ungated slot for the eleventh level-20 offer. Server enforces its gate.
    slots[20].append(slots[0].pop())
    for offer in shop['goods']:
        offer['goodsId'] = slots[offer['unlockLevel']].pop(0)
        if offer['itemId'] == 1202901:
            offer['itemId'] = ticket
    save(f'{key}_season_shop.json', shop)


def build(key, activity, group, bp, task_start, ticket):
    data = {}
    for name in ('battlepass', 'battlepasslevel'):
        data[name] = [r for r in table(name) if r['BattlepassID'] == bp]
    data['activityreal'] = [r for r in table('activityreal') if r.get('ActivityGroup') == group]
    data['battlepassrank'] = [r for r in table('battlepassrank') if r['ActivityID'] == activity]
    if key == 'leisure':
        for name in ('battlepassaward', 'battlepassunit'):
            data[name] = [r for r in table(name) if r['ActivityID'] == activity]
    data['seasonconfig'] = [r for r in table('seasonconfig') if activity in r['SeasonID']]
    sections = {sid for r in data['seasonconfig'] for sid in r['SectionGroup']}
    data['sectiontable'] = [{k: r[k] for k in ('SectionID', 'NumerChina', 'ChapterID', 'Maps', 'Type')}
                            for r in table('sectiontable') if r['SectionID'] in sections]
    tasks = data['battlepasstask'] = [r for r in table('battlepasstask')
                                     if task_start <= r['BattlepassTaskID'] < task_start + 36]
    ids = {r['TaskConditionID'] for r in tasks}
    data['taskcondition'] = [r for r in table('taskcondition') if r['TaskConditionID'] in ids]
    lines = read(Path('runtime/pr107_109_20261111/TaskConditionLine.json'))
    data['taskconditionline'] = [r for r in lines if r['AchievementConditionID'] in ids]
    data['battlepassachievement'] = list(achievements(activity))
    print({k: len(v) for k, v in data.items()})
    shop = next(r for r in data['activityreal'] if r['ActivityType']['value'] == 56)
    # Shop 875 retains the old ticket in Param4. Use the actual trial cost.
    assert {r['ConsumeItem'] for r in data['seasonconfig'] if 'ConsumeItem' in r} == {ticket}
    shop['ActivityParam4'] = [ticket]
    assert len(data['sectiontable']) == len(sections) and len(data['battlepassachievement']) == 66
    build_shop(key, shop['ActivityParam1'][0], activity, ticket)
    save(f'{key}_season_catalog.json', data)


if __name__ == '__main__':
    build('moon', 74004, 23, 10001, 6007051, 1202902)
    build('leisure', 74007, 34, 10002, 6008001, 1202903)
