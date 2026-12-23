"""Regression checks for SQLite save import scheduling and staging."""
from contextlib import closing
import sqlite3
import zipfile

import pytest

from tests.unit.test_save_manager import env
from x2server.player.save_jobs import SaveJobRunner
from x2server.player.save_manager import AccountOnlineError, SaveBusyError


def test_compression_after_read_snapshot(env, monkeypatch):
    store, accounts, manager, alpha, beta = env
    original = zipfile.ZipFile.open
    seen = []

    def checked(self, name, mode='r', *args, **kwargs):
        if mode == 'w':
            assert not manager.db.in_transaction
            seen.append(name.filename)
        return original(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, 'open', checked)
    manager.parse_save(manager.export_save(alpha))
    assert 'save.json' in seen


def test_bulk_stage_is_private_and_skips_only_identical_ledgers(env, monkeypatch):
    store, accounts, manager, alpha, beta = env
    with store.db:
        store.db.executemany('INSERT INTO inventory VALUES (?,?,?)',
                             ((alpha, 1900000+i, i+1) for i in range(300)))
        store.db.executemany('INSERT INTO economy_events VALUES (?,?)',
                             ((alpha, f'event:{i}') for i in range(300)))
    archive = manager.export_save(alpha)
    expected = manager.canonical_state(alpha)
    original = manager._write_backup
    calls = []

    def check(*args):
        path = original(*args)
        assert not store.importing.is_set()
        assert manager.db.execute('SELECT count(*) FROM temp.incoming_inventory').fetchone()[0] >= 300
        with store.db:
            store.db.execute('UPDATE players SET login_count=login_count+1 WHERE id=?', (beta,))
            # Same row count, but another commit changed the target after backup.
            store.db.execute('UPDATE inventory SET quantity=999 WHERE player_id=? AND item_id=1900000', (alpha,))
        calls.append(True)
        return path

    monkeypatch.setattr(manager, '_write_backup', check)
    trace = []
    manager.db.set_trace_callback(trace.append)
    try:
        manager.import_save(alpha, archive)
    finally:
        manager.db.set_trace_callback(None)
    assert calls == [True]
    assert manager.canonical_state(alpha) == expected
    assert not any('DELETE FROM economy_events ' in sql for sql in trace)
    assert any('INSERT INTO main.inventory ' in sql for sql in trace)
    assert not manager.db.execute("SELECT name FROM sqlite_temp_master WHERE name LIKE 'incoming_%'").fetchall()


def test_child_retries_with_a_fresh_online_check(env):
    store, accounts, manager, alpha, beta = env
    archive = manager.export_save(alpha)
    runner = SaveJobRunner(store, manager.backup_root)
    calls = []
    with closing(sqlite3.connect(store.path)) as blocker:
        blocker.execute('BEGIN IMMEDIATE')

        def check():
            assert store.importing.is_set()
            calls.append(True)
            if len(calls) == 2:
                blocker.rollback()
            return True
        try:
            runner.run('import', beta, archive, offline_check=check)
        finally:
            runner.close()
    assert len(calls) == 2 and not store.importing.is_set()
    assert manager.canonical_state(beta) == manager.canonical_state(alpha)


def test_busy_backoff_releases_game_and_refuses_new_login(env, monkeypatch):
    store, accounts, manager, alpha, beta = env
    from x2server.player import save_manager
    archive = manager.export_save(alpha)
    before = manager.canonical_state(beta)
    prior = manager.db.execute('PRAGMA busy_timeout').fetchone()[0]
    with closing(sqlite3.connect(store.path)) as blocker:
        blocker.execute('BEGIN IMMEDIATE')
        online = []

        def backoff(seconds):
            assert not store.importing.is_set() and not manager.db.in_transaction
            blocker.rollback()
            with store.db:
                store.db.execute('UPDATE players SET login_count=login_count+1 WHERE id=?', (alpha,))
            online.append(True)

        monkeypatch.setattr(save_manager.time, 'sleep', backoff)
        with pytest.raises(AccountOnlineError):
            manager.import_save(beta, archive, offline_check=lambda: not online)
        assert online and not store.importing.is_set()
        assert manager.db.execute('PRAGMA busy_timeout').fetchone()[0] == prior
        assert manager.canonical_state(beta) == before


def test_timeout_never_replaces_save(env):
    store, accounts, manager, alpha, beta = env
    before = manager.canonical_state(beta)
    with closing(sqlite3.connect(store.path)) as blocker:
        blocker.execute('BEGIN IMMEDIATE')
        with pytest.raises(SaveBusyError):
            manager.import_save(beta, manager.export_save(alpha))
        blocker.rollback()
    assert not store.importing.is_set() and not manager.db.in_transaction
    assert manager.canonical_state(beta) == before


def test_bulk_failure_is_atomic_and_staging_can_be_reused(env):
    store, accounts, manager, alpha, beta = env
    with store.db:
        store.db.executemany('INSERT INTO inventory VALUES (?,?,?)',
                             ((alpha, 1900000+i, i+1) for i in range(300)))
    before = manager.canonical_state(beta)
    archive = manager.export_save(alpha)
    manager.db.execute("""CREATE TEMP TRIGGER reject_test_row BEFORE INSERT ON main.inventory
        WHEN NEW.item_id=1900200 BEGIN SELECT RAISE(ABORT, 'test abort'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        manager.import_save(beta, archive)
    assert not store.importing.is_set() and manager.canonical_state(beta) == before
    manager.db.execute('DROP TRIGGER reject_test_row')
    manager.import_save(beta, archive)
    assert manager.canonical_state(beta) == manager.canonical_state(alpha)


def test_bulk_cross_player_run_remap_preserves_joins(env):
    store, accounts, manager, alpha, beta = env
    manager.prepare_indexes()
    with store.db:
        store.db.executemany(
            'INSERT INTO economy_runs(uuid,player_id,session_id,section_id,settled) VALUES (?,?,?,?,0)',
            ((f'cross:{i}', alpha, 'probe', 2110801) for i in range(300)))
        store.db.executemany('INSERT INTO economy_checkouts(player_id,digest,uuid) VALUES (?,?,?)',
                             ((alpha, f'digest:{i}', f'cross:{i}') for i in range(300)))
    original = manager.canonical_state(alpha)
    manager.import_save(beta, manager.export_save(alpha))
    assert manager.canonical_state(alpha) == original == manager.canonical_state(beta)
    rows = store.db.execute("""SELECT c.player_id,r.player_id FROM economy_checkouts c
        JOIN economy_runs r ON r.uuid=c.uuid WHERE c.digest LIKE 'digest:%'""").fetchall()
    assert len(rows) == 600 and all(owner == runner for owner, runner in rows)


def test_one_shot_standby_is_replaced_and_closed(env):
    store, accounts, manager, alpha, beta = env
    runner = SaveJobRunner(store, manager.backup_root)
    try:
        runner.prepare_import()
        first = runner._standby
        assert first is not None
        runner.run('import', beta, manager.export_save(alpha), offline_check=lambda: True)
        replacement = runner._standby
        assert first.poll() == 0 and replacement is not None and replacement is not first
    finally:
        runner.close()
    assert replacement.poll() is not None and runner._standby is None


def test_battle_history_skip_checks_bytes_and_foreign_run_ids(env):
    store, accounts, manager, alpha, beta = env
    with store.db:
        store.db.executemany(
            'INSERT INTO battle_entries(player_id,request_key,uuid,created_at,response) VALUES (?,?,?,?,?)',
            ((alpha, f'hist-{i}', f'key-{i}', 1, b"original") for i in range(160)))
        store.db.execute("INSERT INTO battle_receipts VALUES ('key-1','hash',1,?)", (b"reward",))
    archive = manager.export_save(alpha)
    trace = []
    manager.db.set_trace_callback(trace.append)
    try:
        manager.import_save(alpha, archive)
    finally:
        manager.db.set_trace_callback(None)
    assert not any('DELETE FROM battle_entries ' in q for q in trace)
    with store.db:
        store.db.execute("UPDATE battle_entries SET response=? WHERE uuid='key-1'", (b"modified",))
    manager.import_save(alpha, archive)
    assert store.db.execute("SELECT response FROM battle_entries WHERE uuid='key-1'").fetchone()[0] == b"original"
    with store.db:
        store.db.execute("INSERT INTO economy_runs(uuid,player_id,session_id,section_id,settled) "
                         "VALUES ('key-1',?,'other',2110801,1)", (beta,))
    manager.import_save(alpha, archive)
    saved = store.db.execute(
        "SELECT b.uuid,r.response FROM battle_entries b JOIN battle_receipts r ON b.uuid=r.uuid "
        "WHERE b.player_id=? AND b.request_key='hist-1'", (alpha,)).fetchone()
    assert saved[0] != 'key-1' and saved[1] == b"reward"
    assert store.db.execute("SELECT player_id FROM economy_runs WHERE uuid='key-1'").fetchone()[0] == beta


def test_online_snapshot_runs_on_loop_and_propagates_failure():
    import asyncio
    import threading
    from tools.local_game_server import _online_player_ids

    class Connections:
        def authenticated_player_ids(self):
            assert threading.get_ident() == owner
            return {17, 29}

    class Broken:
        def authenticated_player_ids(self):
            raise RuntimeError('unavailable')

    async def run():
        loop = asyncio.get_running_loop()
        assert await asyncio.to_thread(_online_player_ids, loop, Connections()) == {17, 29}
        with pytest.raises(RuntimeError, match='unavailable'):
            await asyncio.to_thread(_online_player_ids, loop, Broken())

    owner = threading.get_ident()
    asyncio.run(run())


def test_binary_spool_rollover_preserves_offsets_and_backup(env):
    store, accounts, manager, alpha, beta = env
    with store.db:
        store.db.executemany(
            'INSERT INTO battle_entries(player_id,request_key,uuid,created_at,response) VALUES (?,?,?,?,?)',
            ((alpha, f'spool-{i}', f'spool-{i}', 1, bytes([i]) * (4 * 1024 * 1024 + i)) for i in range(3)))
    archive = manager.export_save(alpha)
    result = manager.import_save(alpha, archive)
    from pathlib import Path
    saved = manager.parse_save(Path(result['backup']).read_bytes())
    for i in range(3):
        row = next(r for r in saved.rows['battle_entries'] if r['uuid'] == f'spool-{i}')
        assert saved.blobs[row['response']['$blob']] == bytes([i]) * (4 * 1024 * 1024 + i)


def test_cross_account_season_equipment_and_history(env):
    import json
    from tests.unit.test_save_manager import apply_snapshot
    store, accounts, manager, alpha, beta = env
    snapshot = store.get(alpha)['snapshot']
    snapshot['heroes'][0]['season_equips'] = [{'position': 2, 'equip_id': 39}]
    apply_snapshot(store, alpha, snapshot)
    state = {'equip_obtained': {'39': 3, '41': 2}, 'equip_growth': {'39': 5},
             'artifact_erosion': {'1003': {'artifact_id': 1503, 'saved': {}, 'pending': {}}}}
    with store.db:
        store.db.execute('INSERT INTO season_state VALUES (?,?,?)', (alpha, 'old-test', json.dumps(state)))
    before = manager.canonical_state(alpha)
    manager.import_save(beta, manager.export_save(alpha))
    assert before == manager.canonical_state(alpha) == manager.canonical_state(beta)
    equipped = store.get(beta)['snapshot']['heroes'][0]['season_equips'][0]['equip_id']
    assert equipped not in (39, 40, 41)
    assert store.db.execute('SELECT player_id FROM equipment_instances WHERE id=?', (equipped,)).fetchone()[0] == beta
    restored = json.loads(store.db.execute(
        "SELECT state_json FROM season_state WHERE player_id=? AND instance_id='old-test'", (beta,)).fetchone()[0])
    assert restored['equip_obtained'] == {str(equipped): 3, '41': 2}
    assert restored['equip_growth'] == {str(equipped): 5}
    assert restored['artifact_erosion'] == state['artifact_erosion']
