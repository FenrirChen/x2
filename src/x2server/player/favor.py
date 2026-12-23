"""Official-table favor state; uncertain interactions fail without consuming items."""
from importlib.resources import files
from functools import lru_cache
from datetime import datetime, timedelta, timezone
import json
import hashlib
import logging
import time
from collections import Counter

from x2server.messages.favor import FAVOR_SCHEMAS, FAVOR_CHANGE_INFO
from x2server.network.dispatcher import OutboundMessage
from x2server.protocol.errors import ProtocolError
from x2server.protocol.registry import CORE_MESSAGE_REGISTRY

LOGGER = logging.getLogger("x2.favor")

# GlobalParamString FavorabilityDailyLimit=15 / FavorabilityHeroDailyLimit=5:
# the client caps the daily tap at 15 per account and 5 per god. The previous
# three-a-day limit came from the external helper package, not an official rule.
TOUCH_DAILY_LIMIT = 15
TOUCH_HERO_DAILY_LIMIT = 5

_INTERACTION_DATA = None


@lru_cache(maxsize=1)
def catalog():
    return json.loads(files("x2server").joinpath("data/favor_catalog.json").read_text(encoding="utf-8"))


def interaction_data():
    """ExpressionAnimStatus InteractiveID maps used by the daily tap."""
    global _INTERACTION_DATA
    if _INTERACTION_DATA is None:
        _INTERACTION_DATA = json.loads(files("x2server").joinpath(
            "data/interaction_hero.json").read_text(encoding="utf-8"))
    return _INTERACTION_DATA


def interaction_map():
    """ExpressionAnimStatus InteractiveID -> HeroID for the daily tap."""
    return interaction_data().get("by_interaction", {})


def touch_gain(interaction=None):
    """ExpressionAnimStatus FavorableNum: favour granted by a single tap."""
    if interaction is not None:
        return interaction_data().get("favorable_by_interaction", {}).get(str(interaction), 0)
    return interaction_data().get("favorable_num", 0)


def favor_state(hero, initial_level=1):
    return hero.get("favor", {"level": initial_level, "exp": 0})


def _load_catalog(name):
    return json.loads(files("x2server").joinpath(f"data/{name}").read_text(encoding="utf-8"))


def hero_meta(hero_id):
    """The hero's ``(InitialLevel, LevelLimit)`` from the official table."""
    entry = next((row for row in catalog().get("favorabilityhero", ())
                  if int(row.get("HeroID", 0)) == int(hero_id)), None)
    if entry is None:
        return 1, 10
    return int(entry.get("InitialLevel", 1)), int(entry.get("LevelLimit", 10))


_DATE_CATALOG = None


def date_catalog():
    """favor_date_catalog.json: the 约会 rows (IsUse=1) and the 契约 rules.

    A hero with no row here has no 约会 page at all. An unreadable file yields
    empty structures rather than an exception: the 约会 page is optional, login
    is not.
    """
    global _DATE_CATALOG
    if _DATE_CATALOG is None:
        try:
            _DATE_CATALOG = _load_catalog("favor_date_catalog.json")
        except Exception as exc:  # noqa: BLE001 - 约会/契约 stay off on a bad catalog
            LOGGER.error("favor_date_catalog.json unavailable (%s); 约会/契约 stay off", exc)
            _DATE_CATALOG = {}
    return _DATE_CATALOG


def date_rows(hero_id):
    """The hero's 约会 rows, ascending by id: id / level / drawing / position / chips."""
    rows = date_catalog().get("by_hero", {}).get(str(int(hero_id)), ())
    return [row for row in rows if int(row.get("id", 0)) > 0]


def covenant_rules():
    """The 契约 gates: need_level / need_exp / item_id / item_num / level_cap."""
    return date_catalog().get("covenant", {})


def level_cap(hero_id):
    """``FavorabilityHero.LevelLimit``, raised to the 契约 ceiling for its heroes."""
    _initial, limit = hero_meta(hero_id)
    rules = covenant_rules()
    if date_rows(hero_id) and rules:
        limit = max(limit, int(rules.get("level_cap", limit)))
    return limit


def ensure_schema(store):
    """Create the 约会/契约 tables; safe to call on every start."""
    with store.db:
        # One row per (date, option) the player has touched. ``value`` is the count
        # the client reads: chips are 0 (locked) or 1 (owned), date options are 1
        # once chosen. "no row" and "row with 0" are the same state.
        store.db.execute("""CREATE TABLE IF NOT EXISTS hero_date_options (
            player_id INTEGER NOT NULL, hero_id INTEGER NOT NULL, date_id INTEGER NOT NULL,
            option_id INTEGER NOT NULL, value INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY(player_id, hero_id, date_id, option_id))""")
        # The 契约 itself (the client's HeroDate.skin == 1). One per hero, forever:
        # the date page has no un-marry flow, and re-granting the appearance would
        # be a second 契约.
        store.db.execute("""CREATE TABLE IF NOT EXISTS hero_contracts (
            player_id INTEGER NOT NULL, hero_id INTEGER NOT NULL, created_at INTEGER NOT NULL,
            PRIMARY KEY(player_id, hero_id))""")


def hero_level(store, player_id, hero_id):
    """The save's (level, exp) for one hero, floored at the official InitialLevel."""
    snapshot = store.get(player_id)["snapshot"]
    hero = next((h for h in snapshot.get("heroes", ())
                 if int(h.get("id", 0)) == int(hero_id)), None)
    initial = hero_meta(hero_id)[0]
    state = favor_state(hero, initial) if hero else {"level": initial, "exp": 0}
    return int(state.get("level", initial)), int(state.get("exp", 0))


def hero_journal_ids(hero_id, level, completed_dates=()):
    """The 手账 ids unlocked at 好感 ``level``; 约会完成 rows use ``completed_dates``."""
    ids = []
    completed = {int(date_id) for date_id in completed_dates}
    for row in catalog().get("favorabilitydairy", ()):
        if int(row.get("HeroID", 0)) != int(hero_id):
            continue
        trigger = int(row.get("TriggerType", {}).get("value", 0))
        need = int(row.get("TypeNumber", 0))
        if trigger == 3 or trigger == 1 and level >= need or trigger == 2 and need in completed:
            ids.append(int(row["DairyID"]))
    return ids


class FavorService:
    def __init__(self, store, economy, clock=time.time):
        self.store, self.economy, self.clock = store, economy, clock
        ensure_schema(store)
        data = catalog()
        self.heroes = {r["HeroID"]: r for r in data["favorabilityhero"]}
        self.levels = {r["FavorLevel"]: r for r in data["favorabilitylevel"]}
        self.gifts = {r["ItemID"]: r for r in data["gifts"]}
        self.favorites = {r["HeroID"]: set(r["FavoriteGoodID"])
                          for r in data["sendgiftcontrol"]}
        self.files = {r["FilesID"]: r for r in data["favorabilityfiles"]}
        self.dairy = data["favorabilitydairy"]
        self.battle_sections = json.loads(files("x2server").joinpath("data/battle_favor.json").read_text(encoding="utf-8"))["sections"]
        step_fields = ("Level", "FavorabilityLevel", "StarLevel", "HeroLevel", "CurrencyNum")
        candidates = Counter(tuple(tuple(r[key]) for key in step_fields)
            for r in data["favorabilityfetters"] if r.get("CurrencyID") == 901
            and all(len(r.get(key, [])) == 10 and all(type(v) is int and v > 0 for v in r[key]) for key in step_fields))
        self.fetter_steps = dict(zip(step_fields, candidates.most_common(1)[0][0])) if candidates else {}
        self.fetter_steps["CurrencyID"] = 901
        with store.db:
            store.db.execute("""CREATE TABLE IF NOT EXISTS favor_touch_log (
                player_id INTEGER NOT NULL, hero_id INTEGER NOT NULL, day TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(player_id, hero_id, day))""")

    def handlers(self):
        return {"C2L_" + name: self.handle for name in
            ("AddFavor", "UpgradeFetters", "UnlockHeroArchives", "QueryHeroArchives",
             "FavorBreak", "QueryHeroJournal")}

    def _owned(self, player_id, hero_id):
        return next((h for h in self.store.get(player_id)["snapshot"].get("heroes", [])
                     if h["id"] == hero_id and h["state"] == 2 and hero_id in self.heroes), None)

    def _interaction_target(self, player_id, interaction_id):
        try:
            hero_id = interaction_map().get(str(int(interaction_id or 0)))
        except (TypeError, ValueError):
            return None
        return self._owned(player_id, int(hero_id)) if hero_id else None

    def _showcase_hero(self, player_id):
        """Last resort for unmapped taps: the shown god, else any owned god."""
        snapshot = self.store.get(player_id)["snapshot"]
        hero = self._owned(player_id, snapshot.get("show", 0)) if snapshot.get("show") else None
        if hero:
            return hero
        for owned in sorted(h["id"] for h in snapshot.get("heroes", [])
                            if h.get("state") == 2 and h["id"] in self.heroes):
            return self._owned(player_id, owned)
        return None

    async def handle(self, context, packet):
        player_id = context.session.player_id
        if player_id is None:
            raise ProtocolError("favor requested before login")
        name = CORE_MESSAGE_REGISTRY.name_for(packet.message_id)
        req = FAVOR_SCHEMAS[name].decode(packet.body)
        reply = name.replace("C2L_", "L2C_", 1)
        hero_id = req.get("heroId", req.get("heroID", req.get("mainHeroId", 0)))
        hero = self._owned(player_id, hero_id)
        if name == "C2L_AddFavor":
            if req.get('opt') != 1:
                return self._add(player_id, req, hero)
            key = hashlib.sha256(f'{player_id}:{context.session.session_id}:{packet.header.request_id}:favor-touch:'.encode()
                                 + packet.body).hexdigest()
            with self.economy.transaction():
                cached = self.store.db.execute('SELECT response FROM item_opt_receipts WHERE request_key=? AND player_id=?',
                                               (key, player_id)).fetchone()
                if cached:
                    return OutboundMessage(reply, FAVOR_SCHEMAS[reply].decode(cached[0]),
                                           pushes=self.economy.pushes(player_id))
                result = self._add(player_id, req, hero)
                if result.values.get('code') == 10:
                    self.store.db.execute('INSERT INTO item_opt_receipts VALUES (?,?,?)',
                                          (key, player_id, FAVOR_SCHEMAS[reply].encode(result.values)))
                return result
        if name == "C2L_FavorBreak":
            return self._break(player_id, hero_id, hero)
        if name == "C2L_UpgradeFetters":
            return self._upgrade_fetters(player_id, hero_id, req.get("positionId", 0))
        if name == "C2L_QueryHeroArchives":
            from .hero import encode_hero_data
            return OutboundMessage(reply, {"code": 10 if hero else 13, "needRefresh": bool(hero)},
                pushes=(OutboundMessage("L2C_HeroUpdate", {"code": 10,
                    "heros": [encode_hero_data(hero, season=self.economy.season, player_id=player_id)]}),) if hero else ())
        if name == "C2L_QueryHeroJournal":
            journal = []
            if hero:
                level = favor_state(hero, self.heroes[hero_id]["InitialLevel"])["level"]
                from .date import completed_dates
                journal = hero_journal_ids(hero_id, level,
                    completed_dates(self.store, player_id, hero_id))
            return OutboundMessage(reply, {"code": 10 if hero else 13,
                "heroId": hero_id, "journal": journal})
        if name == "C2L_UnlockHeroArchives":
            file_id = req.get("archivesID", 0)
            entry = self.files.get(file_id)
            if not hero or not entry or entry["HeroID"] != hero_id:
                return OutboundMessage(reply, {"code": 13, "heroID": hero_id, "archivesID": file_id})
            level = favor_state(hero, self.heroes[hero_id]["InitialLevel"])["level"]
            if entry["TriggerType"]["value"] != 1 or level < entry["TypeNumber"]:
                return OutboundMessage(reply, {"code": 13, "heroID": hero_id, "archivesID": file_id})
            with self.economy.transaction():
                snapshot = self.store.get(player_id)["snapshot"]
                target = next(h for h in snapshot["heroes"] if h["id"] == hero_id)
                claimed = target.setdefault("favor_archives", [])
                if file_id not in claimed:
                    claimed.append(file_id)
                    self.economy.save_snapshot(player_id, snapshot)
            from .hero import encode_hero_data
            return OutboundMessage(reply, {"code": 10, "heroID": hero_id, "archivesID": file_id},
                pushes=(OutboundMessage("L2C_HeroUpdate", {"code": 10,
                    "heros": [encode_hero_data(target, season=self.economy.season, player_id=player_id)]}),))
        return OutboundMessage(reply, {"code": 13,
            "mainHeroId": hero_id, "positionId": req.get("positionId", 0)})

    def _upgrade_fetters(self, player_id, hero_id, position):
        values = {"code": 13, "mainHeroId": hero_id, "positionId": position}
        row = next((r for r in catalog()["favorabilityfetters"]
                    if r["HeroID"] == hero_id and r["FettersID"] == position
                    and r.get("IsOpen") == 1), None)
        with self.economy.transaction():
            snapshot = self.store.get(player_id)["snapshot"]
            hero = next((h for h in snapshot.get("heroes", [])
                         if h["id"] == hero_id and h.get("state") == 2), None)
            level = hero.get("favor_fetters", {}).get(str(position), 0) if hero else -1
            if not row or not hero or not 0 <= level < 10 or "Level" not in self.fetter_steps:
                return OutboundMessage("L2C_UpgradeFetters", values)
            # The shared ten-step table is the canonical consensus. Individual
            # damaged exports do not make an otherwise valid position unusable.
            row = self.fetter_steps
            favor = favor_state(hero, self.heroes[hero_id]["InitialLevel"])["level"]
            if (favor < row["FavorabilityLevel"][level]
                    or hero["star"] < row["StarLevel"][level]
                    or hero["level"] < row["HeroLevel"][level]
                    or row["CurrencyID"] != 901
                    or snapshot.get("gold", 0) < row["CurrencyNum"][level]):
                return OutboundMessage("L2C_UpgradeFetters", values)
            snapshot["gold"] -= row["CurrencyNum"][level]
            hero.setdefault("favor_fetters", {})[str(position)] = level + 1
            self.economy.save_snapshot(player_id, snapshot)
        from .hero import encode_hero_data
        values["code"] = 10
        return OutboundMessage("L2C_UpgradeFetters", values, pushes=(
            OutboundMessage("L2C_HeroUpdate", {"code": 10, "heros": [encode_hero_data(hero, season=self.economy.season, player_id=player_id)]}),
            *self.economy.pushes(player_id)))

    def _advance(self, hero_id, state, breaks):
        cap = level_cap(hero_id)
        while state["level"] < cap:
            current = state["level"]
            if self.levels[current].get("IsBreak") and current not in breaks:
                break
            if state["exp"] < self.levels[current + 1]["Exp"]:
                break
            state["level"] += 1
        return state

    def battle(self, player_id, run_uuid, section):
        """Within settlement receipt transaction: award the bound owned combat team."""
        config = self.battle_sections.get(str(section), {})
        gain = config.get("gain", 0)
        if type(gain) is not int or gain <= 0:
            return {}
        team_row = self.store.db.execute("SELECT team_json FROM battle_entries WHERE uuid=? AND player_id=?",
                                         (run_uuid, player_id)).fetchone()
        team = set(json.loads(team_row[0])) if team_row else set()
        # Story trial units never alter the account hero they temporarily replace.
        if (self.economy.entry_catalog.sections.get(section, {}).get("Type") == 5
                or config.get("trial", False)
                or section == 2110607 and len(team) == 1 and bool(team & {1003, 1303})):
            return {}
        snapshot = self.store.get(player_id)["snapshot"]
        changes = {}
        for hero in snapshot.get("heroes", []):
            hid = hero["id"]
            if hid not in team or hid not in self.heroes or hero.get("state") != 2:
                continue
            before = favor_state(hero, self.heroes[hid]["InitialLevel"]).copy()
            state = before.copy()
            maximum = self.levels[level_cap(hid)]["Exp"]
            added = min(gain, max(0, maximum - state["exp"]))
            state["exp"] += added
            hero["favor"] = self._advance(hid, state, hero.get("favor_breaks", []))
            changes[hid] = added
        if changes:
            self.economy.save_snapshot(player_id, snapshot)
            self.economy._event(player_id, f"battle-favor:{run_uuid}", 73, 0, 1)
            LOGGER.info("battle favor run=%s player=%s section=%s added=%s", run_uuid, player_id, section, changes)
        return changes

    def _break(self, player_id, hero_id, hero):
        failure = OutboundMessage("L2C_FavorBreak", {"code": 13, "heroId": hero_id})
        if not hero:
            return failure
        current = favor_state(hero, self.heroes[hero_id]["InitialLevel"])["level"]
        row = self.levels[current]
        if current >= level_cap(hero_id):
            return failure
        if current == int(covenant_rules().get("need_level", 99)):
            # Only heroes with covenant art can reach the client's puzzle page.
            # Fail closed if the appearance catalog could not be read.
            from .date import covenant_skins
            skins = covenant_skins()
            if not skins or hero_id in skins:
                return failure
            if favor_state(hero)["exp"] < self.levels[current + 1]["Exp"]:
                return failure
        if not row.get("IsBreak") or current in hero.get("favor_breaks", []):
            return failure
        costs = list(zip(row.get("BreakItem", []), row.get("BreakItemNum", []), strict=True))
        if not costs:
            return failure
        with self.economy.transaction():
            for item_id, quantity in costs:
                available = self.store.db.execute("SELECT quantity FROM inventory WHERE player_id=? AND item_id=?",
                                                  (player_id, item_id)).fetchone()
                if not available or available[0] < quantity:
                    return failure
            for item_id, quantity in costs:
                charged = self.store.db.execute("""UPDATE inventory SET quantity=quantity-?
                    WHERE player_id=? AND item_id=? AND quantity>=?""",
                    (quantity, player_id, item_id, quantity))
                if charged.rowcount != 1:
                    raise RuntimeError("favor break inventory changed during transaction")
            snapshot = self.store.get(player_id)["snapshot"]
            target = next(h for h in snapshot["heroes"] if h["id"] == hero_id and h["state"] == 2)
            breaks = target.setdefault("favor_breaks", [])
            breaks.append(current)
            state = favor_state(target, self.heroes[hero_id]["InitialLevel"]).copy()
            target["favor"] = self._advance(hero_id, state, breaks)
            self.economy.save_snapshot(player_id, snapshot)
        from .hero import encode_hero_data
        return OutboundMessage("L2C_FavorBreak", {"code": 10, "heroId": hero_id}, pushes=(
            OutboundMessage("L2C_HeroUpdate", {"code": 10, "heros": [encode_hero_data(target, season=self.economy.season, player_id=player_id)]}),
            *self.economy.pushes(player_id)))

    def _add(self, player_id, req, hero):
        hero_id, item_id, num, opt = (req.get("heroId", 0), req.get("optionId", 0),
                                     req.get("num", 0), req.get("opt", -1))
        if opt != 2:
            # The client's daily tap animation arrives as opt=1 with heroId=0
            # and the interaction id in optionId. ExpressionAnimStatus maps
            # InteractiveID -> HeroID (data/interaction_hero.json, 36 live
            # requests all carried heroId=0); without that lookup the touch is
            # booked against no god and the daily interactive task never moves.
            gain = touch_gain(item_id)
            mapped = interaction_map().get(str(item_id))
            target = self._interaction_target(player_id, item_id) if mapped else None
            if (opt != 1 or gain <= 0 or target is None
                    or hero_id and hero_id != target['id']):
                return OutboundMessage('L2C_AddFavor', {'code': 13, 'opt': opt,
                    'optionId': item_id, 'heroId': hero_id})
            target_id = target["id"] if target else 0
            LOGGER.info("hero interaction player=%s opt=%s optionId=%s heroId=%s num=%s target=%s",
                        player_id, opt, item_id, hero_id, num, target_id)
            if target is None:
                return OutboundMessage("L2C_AddFavor", {"code": 13, "opt": opt,
                    "optionId": item_id, "heroId": hero_id})
            day = datetime.fromtimestamp(int(self.clock()), timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
            row = self.store.db.execute("SELECT count FROM favor_touch_log WHERE player_id=? AND hero_id=? AND day=?",
                                        (player_id, target_id, day)).fetchone()
            used = row[0] if row else 0
            total = self.store.db.execute("SELECT COALESCE(SUM(count), 0) FROM favor_touch_log "
                                          "WHERE player_id=? AND day=?", (player_id, day)).fetchone()[0]
            if used >= TOUCH_HERO_DAILY_LIMIT or total >= TOUCH_DAILY_LIMIT:
                # E_LIMIT_DAILY_FAVOR. Still push state so an open task page
                # re-renders, but never count a rejected tap towards the task.
                return OutboundMessage("L2C_AddFavor", {"code": 72, "opt": opt,
                    "optionId": item_id, "heroId": target_id}, pushes=self.economy.pushes(player_id))
            with self.economy.transaction():
                self.store.db.execute("INSERT INTO favor_touch_log VALUES (?,?,?,1) "
                                      "ON CONFLICT(player_id,hero_id,day) DO UPDATE SET count=count+1",
                                      (player_id, target_id, day))
                self.economy.record_event(player_id, f"touch:{target_id}:{day}:{used + 1}", 19, target_id)
                snapshot = self.store.get(player_id)["snapshot"]
                target = next(h for h in snapshot["heroes"] if h["id"] == target_id and h["state"] == 2)
                before = favor_state(target, self.heroes[target_id]["InitialLevel"]).copy()
                state = before.copy()
                maximum = self.levels[level_cap(target_id)]['Exp']
                state['exp'] += min(gain, max(0, maximum - state['exp']))
                target["favor"] = self._advance(target_id, state, target.get("favor_breaks", []))
                self.economy.save_snapshot(player_id, snapshot)
            change = FAVOR_CHANGE_INFO.encode({"beforeLevel": before["level"], "beforeExp": before["exp"],
                "afterLevel": target["favor"]["level"], "afterExp": target["favor"]["exp"],
                "heroID": target_id, "type": 6})
            from .hero import encode_hero_data
            return OutboundMessage("L2C_AddFavor", {"code": 10, "opt": opt, "optionId": item_id,
                "heroId": target_id, "exp": before["exp"], "level": before["level"],
                "newExp": target["favor"]["exp"], "newLevel": target["favor"]["level"]}, pushes=(
                OutboundMessage("L2C_FavorChangeInfo", {"data": [change]}),
                OutboundMessage("L2C_HeroUpdate", {"code": 10,
                    "heros": [encode_hero_data(target, season=self.economy.season, player_id=player_id)]}),
                *self.economy.pushes(player_id)))
        before = favor_state(hero, self.heroes[hero_id]["InitialLevel"]) if hero else {"level": 0, "exp": 0}
        values = {"code": 13, "opt": opt, "optionId": item_id, "heroId": hero_id,
            "exp": before["exp"], "level": before["level"],
            "newExp": before["exp"], "newLevel": before["level"]}
        day = datetime.fromtimestamp(int(self.clock()), timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        values["giftsTimes"] = hero.get("favor_gifts", {}).get("count", 0) if hero and hero.get("favor_gifts", {}).get("day") == day else 0
        gift = self.gifts.get(item_id)
        # SendGiftControl.FavoriteGoodID is the official hero preference list.
        if (not hero or opt != 2 or type(num) is not int or not 1 <= num <= 999 or
                not gift or not gift.get("EffData")):
            return OutboundMessage("L2C_AddFavor", values)
        gain = gift["EffData"][0] * num * (2 if item_id in self.favorites.get(hero_id, ()) else 1)
        if gain <= 0:
            return OutboundMessage("L2C_AddFavor", values)
        with self.economy.transaction():
            charged = self.store.db.execute("""UPDATE inventory SET quantity=quantity-?
                WHERE player_id=? AND item_id=? AND quantity>=?""", (num, player_id, item_id, num))
            if charged.rowcount != 1:
                return OutboundMessage("L2C_AddFavor", values)
            snapshot = self.store.get(player_id)["snapshot"]
            target = next(h for h in snapshot["heroes"] if h["id"] == hero_id and h["state"] == 2)
            state = favor_state(target, self.heroes[hero_id]["InitialLevel"]).copy()
            state["exp"] += gain
            self._advance(hero_id, state, target.get("favor_breaks", []))
            target["favor"] = state
            previous = target.get("favor_gifts", {})
            count = (previous.get("count", 0) if previous.get("day") == day else 0) + num
            target["favor_gifts"] = {"day": day, "count": count}
            if item_id in self.favorites.get(hero_id, ()):
                target['favor_liked_gift'] = True
            self.economy.save_snapshot(player_id, snapshot)
            self.economy.achievements.record(player_id, f'gift:{hero_id}:{day}:{count}', 18, num)
            self.economy._event(player_id, f'gift:{hero_id}:{day}:{count}', 68, hero_id, num, item_id)
            self.economy._event(player_id, f'gift:{hero_id}:{day}:{count}:send-gift', 20, hero_id, num, item_id)
        values.update(code=10, newExp=state["exp"], newLevel=state["level"], giftsTimes=count)
        change = FAVOR_CHANGE_INFO.encode({"beforeLevel": before["level"], "beforeExp": before["exp"],
            "afterLevel": state["level"], "afterExp": state["exp"], "heroID": hero_id, "type": 7})
        from .hero import encode_hero_data
        return OutboundMessage("L2C_AddFavor", values, pushes=(OutboundMessage(
            "L2C_FavorChangeInfo", {"data": [change]}), OutboundMessage("L2C_HeroUpdate",
            {"code": 10, "heros": [encode_hero_data(target, season=self.economy.season, player_id=player_id)]}), *self.economy.pushes(player_id)))
