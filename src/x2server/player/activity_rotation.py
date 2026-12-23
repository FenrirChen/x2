"""User-defined event calendar and period-scoped persistence.

Old periods stay in the database for audit and retries. A fresh namespace, rather
than deleting rows, resets gameplay without touching the account or inventory.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib.resources import files
import json
import os


@dataclass(frozen=True)
class ActivityPeriod:
    index: int
    start: int
    end: int
    theme: dict


class ActivityRotation:
    SECONDS = 7 * 86400
    ANCHOR = int(datetime(2026, 10, 10, tzinfo=timezone(timedelta(hours=8))).timestamp())

    FIRST_END = int(datetime(2026,10,19,tzinfo=timezone(timedelta(hours=8))).timestamp())

    # Historical order for the first two eight-event cycles.
    # Catalog/state slots remain unchanged so existing rewards keep their owner.
    # E Feng, Sakura, YueXi, Winter, Panorama, ZhuQue, ZhenXun, Treasure.
    # Append Treasure so every already scheduled first-cycle week stays put.
    CYCLE_ORDER = (0, 1, 6, 4, 3, 5, 2, 7)

    # Two original rotations precede the first new Sakura week in February.
    EXTENDED_ORDER = (0, 1, 8, 6, 4, 3, 5, 2, 7)
    EXTENDED_START = 16
    SAKURA_END_BASE = 2_000_000

    def cycle_slot(self, week):
        if week < self.EXTENDED_START:
            cycle, position = divmod(week, len(self.CYCLE_ORDER))
            return cycle, self.CYCLE_ORDER[position]
        cycle, position = divmod(week - self.EXTENDED_START, len(self.EXTENDED_ORDER))
        return cycle + 2, self.EXTENDED_ORDER[position]

    def theme_slot(self, calendar_index):
        return self.cycle_slot(calendar_index)[1]

    def __init__(self, store, clock):
        self.store, self.clock = store, clock
        # Local acceptance can advance the event calendar without changing the
        # game clock, daily resets, or the production calendar default.
        self.anchor = int(os.environ.get('X2_ACTIVITY_ANCHOR', self.ANCHOR))
        self.first_duration = self.FIRST_END - self.ANCHOR if self.anchor == self.ANCHOR else self.SECONDS
        self.catalog = json.loads(files('x2server').joinpath(
            'data/activity_rotation_catalog.json').read_text(encoding='utf-8'))
        self.themes = self.catalog['themes']
        if sorted(self.CYCLE_ORDER) != list(range(len(self.themes))):
            raise ValueError('activity order must contain each active theme once')
        # Preserve historical state IDs when a theme is retired from the calendar.
        self.state_cycle_size = self.catalog.get('state_cycle_size', len(self.themes))
        # Restore permanent POV rows without overwriting generated activity data
        # or altering the approved calendar and historical state slots.
        extra = self._supplement()
        if extra:
            if set(extra.get('tables', {})) - {'POVChapterInfo'} or extra.get('themes') or 'state_cycle_size' in extra:
                raise ValueError('POV supplement must not alter other tables or calendar')
            rows = {row['ChapterID']: row for row in self.catalog['tables'].get('POVChapterInfo', [])}
            for row in extra.get('tables', {}).get('POVChapterInfo', []):
                key = row['ChapterID']
                if key in rows and rows[key] != row:
                    raise ValueError(f'conflicting POV chapter {key}')
                rows[key] = row
            self.catalog['tables']['POVChapterInfo'] = sorted(rows.values(), key=lambda row: row['ChapterID'])
        end = json.loads(files('x2server').joinpath('data/sakura_end.json').read_text('utf8'))
        self.sakura_shops = end['shops']
        self.themes.append(end['theme'])
        self.catalog['tables']['ActivityReal'].extend(end['theme']['activities'])
        self.catalog['tables']['SectionTable'].extend(end['sections'])
        self.catalog['closed_section_ids'] = sorted(set(self.catalog.get('closed_section_ids', ()))
                                                    - set(end['theme']['section_ids']))
        self.state_slots = {t.get('state_slot', i): i for i, t in enumerate(self.themes)}
        self.section_groups = {sid: t['group'] for t in self.themes for sid in t['section_ids']}
        if len(self.section_groups) != sum(len(t['section_ids']) for t in self.themes):
            raise ValueError('activity sections belong to multiple themes')
        self.section_groups.update({sid: -1 for sid in self.catalog.get('closed_section_ids', [])})
        with store.db:
            store.db.execute('''CREATE TABLE IF NOT EXISTS server_activity_limits (
                player_id INTEGER NOT NULL, period INTEGER NOT NULL,
                day INTEGER NOT NULL, section_id INTEGER NOT NULL,
                used INTEGER NOT NULL CHECK(used>=0),
                PRIMARY KEY(player_id,period,day,section_id))''')
            store.db.execute('''CREATE TABLE IF NOT EXISTS activity_state (
                player_id INTEGER NOT NULL, period INTEGER NOT NULL,
                namespace TEXT NOT NULL, state_key TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY(player_id,period,namespace,state_key))''')
            store.db.execute('''CREATE TABLE IF NOT EXISTS activity_events (
                player_id INTEGER NOT NULL, period INTEGER NOT NULL, event_key TEXT NOT NULL,
                PRIMARY KEY(player_id,period,event_key))''')
            store.db.execute('''CREATE TABLE IF NOT EXISTS activity_runs (
                uuid TEXT PRIMARY KEY, player_id INTEGER NOT NULL, period INTEGER NOT NULL,
                section_id INTEGER NOT NULL, created_at INTEGER NOT NULL,
                settled INTEGER NOT NULL DEFAULT 0)''')
            store.db.execute('''CREATE TABLE IF NOT EXISTS activity_receipts (
                player_id INTEGER NOT NULL, request_key TEXT NOT NULL, period INTEGER NOT NULL,
                message TEXT NOT NULL, response BLOB NOT NULL,
                PRIMARY KEY(player_id,request_key))''')

    @staticmethod
    def _supplement():
        """Load the hand-maintained permanent POV chapter supplement.

        Kept next to the generated catalog so a regeneration never loses it.
        Missing file = no supplement, which is what a fresh checkout of an older
        revision has.
        """
        try:
            raw = files('x2server').joinpath(
                'data/activity_rotation_extra.json').read_text(encoding='utf-8')
        except (FileNotFoundError, ModuleNotFoundError):
            return None
        return json.loads(raw)

    @property
    def first_end(self):
        return self.anchor + self.first_duration

    def at(self, now=None):
        now = int(self.clock() if now is None else now)
        if now < self.anchor:
            return None
        calendar_index = 0 if now < self.first_end else 1 + (now - self.first_end) // self.SECONDS
        cycle, slot = self.cycle_slot(calendar_index)
        theme = self.themes[slot]
        index = cycle * self.state_cycle_size + theme.get('state_slot', slot)
        if slot == 8:
            index = self.SAKURA_END_BASE + cycle
        elif calendar_index > 0:
            index += 1_000_000  # New weekly periods cannot reuse old five-day rewards.
        start, end = self.bounds(calendar_index)
        return ActivityPeriod(index, start, end, theme)

    def bounds(self, calendar_index):
        if calendar_index == 0:
            return self.anchor, self.first_end
        start = self.first_end + (calendar_index - 1) * self.SECONDS
        return start, start + self.SECONDS

    def get(self, player, period, namespace, key, default=None):
        row = self.store.db.execute('''SELECT value FROM activity_state
            WHERE player_id=? AND period=? AND namespace=? AND state_key=?''',
            (player, period.index, namespace, str(key))).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, player, period, namespace, key, value):
        self.store.db.execute('''INSERT INTO activity_state VALUES (?,?,?,?,?)
            ON CONFLICT(player_id,period,namespace,state_key) DO UPDATE SET value=excluded.value''',
            (player, period.index, namespace, str(key), json.dumps(value, separators=(',', ':'))))

    def once(self, player, period, key):
        return bool(self.store.db.execute('INSERT OR IGNORE INTO activity_events VALUES (?,?,?)',
            (player, period.index, key)).rowcount)

    def activity(self, activity_id, period=None):
        period = period or self.at()
        return next((a for a in period.theme['activities'] if a['ActivityID'] == activity_id), None) if period else None

    def of_type(self, kind, period=None):
        period = period or self.at()
        return next((a for a in period.theme['activities'] if a['ActivityType']['value'] == kind), None) if period else None

    def bind_run(self, player, section, uuid):
        if section not in self.section_groups:
            return
        period = self.at()
        if period is None or self.section_groups[section] != period.theme['group']:
            raise ValueError('activity is closed')
        self.store.db.execute('INSERT INTO activity_runs VALUES (?,?,?,?,?,0)',
            (uuid, player, period.index, section, int(self.clock())))

    def run_period(self, player, uuid):
        row = self.store.db.execute('SELECT * FROM activity_runs WHERE uuid=? AND player_id=?',
                                    (uuid, player)).fetchone()
        if row is None:
            return None
        # A fight opened before the boundary can finish in its original period.
        if not 0 <= int(self.clock()) - row['created_at'] <= 3600:
            raise ValueError('expired activity run')
        state_index = row['period'] - 1_000_000 if row['period'] >= 1_000_000 else row['period']
        cycle, state_slot = divmod(state_index, self.state_cycle_size)
        if state_slot not in self.state_slots:
            raise ValueError('activity is closed')
        slot = self.state_slots[state_slot]
        if row['period'] >= self.SAKURA_END_BASE:
            cycle, slot = row['period'] - self.SAKURA_END_BASE, 8
        if cycle < 2:
            calendar_index = cycle * len(self.CYCLE_ORDER) + self.CYCLE_ORDER.index(slot)
        else:
            calendar_index = (self.EXTENDED_START + (cycle - 2) * len(self.EXTENDED_ORDER)
                              + self.EXTENDED_ORDER.index(slot))
        start, end = self.bounds(calendar_index)
        return ActivityPeriod(row['period'], start, end, self.themes[slot])
