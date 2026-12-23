"""Persisted hero read model for login and HeroAll query."""

from x2server.messages.core import HERO_ALL, HERO_DATA, HERO_GOD_EQUIP, INT_PAIR, GOD_SLOT_LOCK_INFO
from x2server.messages.favor import HERO_FETTER, HERO_ARCHIVE
from .favor import catalog, favor_state
from functools import lru_cache
from x2server.network.dispatcher import DispatchContext, OutboundMessage
from x2server.protocol.errors import ProtocolError
from x2server.protocol.types import DecodedPacket

from .store import PlayerStore
from x2server.messages.season import encode as season_encode


@lru_cache(maxsize=128)
def _favor_rows(hero_id):
    data = favor_catalog()
    initial = next((r['InitialLevel'] for r in data['favorabilityhero'] if r['HeroID']==hero_id),1)
    archives = tuple(r for r in data['favorabilityfiles'] if r['HeroID']==hero_id)
    fetters = tuple(r for r in data['favorabilityfetters'] if r['HeroID']==hero_id and r.get('IsOpen')==1)
    return initial, archives, fetters


def encode_hero_data(hero: dict, *, season=None, player_id=None) -> bytes:
    if season is not None and player_id is not None:
        hero = season.artifact.view(player_id, hero)
    # TEMPORARY_COMPAT: the client initializes GoldEquipAttr for every owned hero.
    # An empty nested object represents no equipped god item; omitting it throws.
    from .progression import hero_skills
    from x2server.messages.battle import HERO_SKILL
    values = {k:v for k,v in hero.items() if k in ("id", "state", "level", "star", "exp")}
    artifact = hero.get("god_equip")
    god_equip = HERO_GOD_EQUIP.encode({"id": artifact["id"], "level": artifact["level"],
        "star": artifact["star"], "godEquipAttr": b"",
        "artifactProperties": [season_encode('BattlepassArtifactProperty', p)
                               for p in artifact.get('artifact_properties', [])],
        "lastRandomartifactProperty": [season_encode('BattlepassArtifactProperty', p)
                               for p in artifact.get('random_artifact_properties', [])],
        "godSlotLockInfo": [GOD_SLOT_LOCK_INFO.encode({"slot": int(slot), "state": 1})
                            for slot in sorted(artifact.get("god_slot_lock", []))],
        "jewel": [INT_PAIR.encode({"Key": int(slot), "Value": int(item)})
                  for slot, item in sorted(artifact.get("jewels", {}).items(), key=lambda pair: int(pair[0]))]}) if artifact else b""
    initial, archive_rows, fetter_rows = _favor_rows(hero['id'])
    level = favor_state(hero, initial)['level']
    archives = [HERO_ARCHIVE.encode({"fileId": row["FilesID"],
        "status": (2 if row["FilesID"] in hero.get("favor_archives", []) or
                   row["TriggerType"]["value"] == 1 and level >= row["TypeNumber"] else 0)})
        for row in archive_rows]
    fetters = [HERO_FETTER.encode({"posId": row["FettersID"],
        "level": hero.get("favor_fetters", {}).get(str(row["FettersID"]), 0)})
        for row in fetter_rows]
    return HERO_DATA.encode({**values, "Status": hero.get('college_status', 0), "godEquip": god_equip,
        # HeroData.Enjoy 是「喜爱的神格」标记 (C2L_Account opt 5/6)，不是好感等级：
        # 列表项的置顶标记与列表排序都读它，必须随快照下发，缺省 0 = 未设置。
        "Enjoy": int(hero.get("enjoy", 0)),
        "equips": [INT_PAIR.encode({"Key": e["position"], "Value": e["equip_id"]})
                   for e in hero.get("equips", [])],
        "seasonEquips": [INT_PAIR.encode({"Key": e["position"], "Value": e["equip_id"]})
                         for e in hero.get("season_equips", [])
                         if "season_instance" not in e or (season is not None and
                             e["season_instance"] == season.instance and season.active(player_id))],
        "heroSkills": [HERO_SKILL.encode(s) for s in hero_skills(hero)],
        "fetters": fetters, "archives": archives})


@lru_cache(maxsize=1)
def favor_catalog():
    return catalog()


def encode_hero_all(snapshot: dict, *, season=None, player_id=None) -> bytes:
    return HERO_ALL.encode({"heros": [encode_hero_data(hero, season=season, player_id=player_id) for hero in snapshot.get("heroes", [])]})


class HeroService:
    def __init__(self, store: PlayerStore, economy=None) -> None:
        self.store, self.economy = store, economy

    async def query_all(self, context: DispatchContext, packet: DecodedPacket) -> OutboundMessage:
        if context.session.player_id is None:
            raise ProtocolError("hero query requested before login")
        snapshot = self.store.get(context.session.player_id)["snapshot"]
        return OutboundMessage("L2C_HeroAll", {"heros": [encode_hero_data(hero, season=self.economy.season if self.economy else None, player_id=context.session.player_id)
            for hero in snapshot.get("heroes", [])]})
