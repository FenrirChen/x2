"""Local load probe. Uses a temporary database and real isolated save workers."""
import asyncio
import gc
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import time

from tests.unit.test_save_manager import env
from x2server.player.save_jobs import SaveJobRunner


async def probe(root):
    fixture = env.__wrapped__(root)
    store, accounts, manager, alpha, beta = next(fixture)
    manager.prepare_indexes()
    runner = SaveJobRunner(store, manager.backup_root)
    runner.prepare_import()
    windows = []
    original = store.import_write

    @contextmanager
    def timed():
        with original():
            start = time.perf_counter()
            try:
                yield
            finally:
                windows.append(round(1000 * (time.perf_counter() - start), 1))

    store.import_write = timed
    with store.db:
        store.db.executemany('INSERT INTO inventory VALUES (?,?,?)',
                             ((alpha, 1900000+i, i+1) for i in range(10000)))
        store.db.executemany('INSERT INTO economy_events VALUES (?,?)',
                             ((alpha, f"probe:{i}") for i in range(30000)))
        store.db.executemany('INSERT INTO economy_grants VALUES (?,?,?,?)',
                             ((alpha, f"probe:{i}", '{"1237901":1}', 1) for i in range(10000)))
        store.db.executemany('INSERT INTO economy_runs(uuid,player_id,session_id,section_id,settled) VALUES (?,?,?,?,1)',
                             ((f"run:{i}", alpha, "probe", 2110801) for i in range(5000)))

    async def run(label, op, *args):
        windows.clear()
        latencies = []
        start = time.perf_counter()
        job = asyncio.create_task(asyncio.to_thread(runner.run, op, alpha, *args, offline_check=lambda: True))
        while not job.done():
            t = time.perf_counter()
            await store.wait_for_import()
            with store.db:
                store.db.execute("UPDATE players SET login_count=login_count+1 WHERE id=?", (beta,))
            latencies.append(1000 * (time.perf_counter() - t))
            await asyncio.sleep(.005)
        result = await job
        print(json.dumps(dict(scenario=label, ms=round(1000*(time.perf_counter()-start), 1),
                              barrier_ms=windows, beta_writes=len(latencies),
                              beta_max_ms=round(max(latencies), 1))), flush=True)
        return result

    try:
        archive = await run('export', 'export')
        for _ in range(3):
            with store.db:
                store.db.execute('UPDATE inventory SET quantity=0 WHERE player_id=? AND item_id>=1900000', (alpha,))
            await run('restore', 'import', archive)
            assert store.db.execute('SELECT quantity FROM inventory WHERE player_id=? AND item_id=1900000', (alpha,)).fetchone()[0] == 1
        assert store.db.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
    finally:
        runner.close()
        fixture.close()
        manager.close()
        accounts.close()
        store.close()
        gc.collect()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as root:
        asyncio.run(probe(Path(root)))
