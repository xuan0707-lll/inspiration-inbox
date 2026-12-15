"""Durable jobs for the local Chrome capture service."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from threading import Event, Thread
import time
from uuid import uuid4


def retry_delay(status, attempts):
    """Delay after an attempt, using the persisted (one-based) attempt count."""
    if status == 'retrying':
        return 300 * 2 ** min(max(0, attempts - 1), 2)
    return (60, 300, 1200, 3600, 10800, 21600, 43200, 86400)[min(max(0, attempts - 1), 7)]


class CaptureJobs:
    def __init__(self, database: Path, save):
        self.database = database
        self.save = save
        self.wake = Event()
        self.on_finished = None
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as connection, connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL,
                status TEXT NOT NULL, message TEXT NOT NULL)""")
            columns = {column[1] for column in connection.execute('PRAGMA table_info(jobs)')}
            connection.execute('CREATE TABLE IF NOT EXISTS submissions '
                               '(request_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, digest TEXT NOT NULL)')
            if 'result' not in columns:
                connection.execute('ALTER TABLE jobs ADD COLUMN result TEXT')
            if 'attempts' not in columns:
                connection.execute('ALTER TABLE jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0')
                connection.execute('ALTER TABLE jobs ADD COLUMN retry_at INTEGER NOT NULL DEFAULT 0')
        Thread(target=self.work, daemon=True, name='capture-jobs').start()

    def connect(self):
        return sqlite3.connect(self.database, timeout=5)

    def submit(self, payload, request_id=None, dedup_key=None, *, from_inbox=False, resumed_at=None):
        job = uuid4().hex
        serialized = json.dumps(payload, ensure_ascii=False)
        with closing(self.connect()) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            if request_id:
                digest = sha256(serialized.encode()).hexdigest()
                previous = connection.execute(
                    'SELECT job_id, digest FROM submissions WHERE request_id = ?',
                    (request_id,)).fetchone()
                if previous and previous[1] != digest:
                    raise ValueError('这次保存编号已经对应另一条分享。')
                if not previous and dedup_key:
                    previous = connection.execute(
                        'SELECT job_id FROM submissions WHERE request_id = ?', (dedup_key,)).fetchone()
                if previous:
                    job = previous[0]
                for key in (request_id, dedup_key):
                    if key:
                        connection.execute('INSERT OR IGNORE INTO submissions VALUES (?, ?, ?)',
                                           (key, job, digest))
                if previous:
                    # Only a fresh scan of a still-present original can restore a
                    # terminal failure. HTTP idempotency keys never trigger retries.
                    if from_inbox and self.restore(connection, job, serialized, resumed_at):
                        connection.commit()
                        self.wake.set()
                    return job
            connection.execute('INSERT INTO jobs (id, payload, status, message) VALUES (?, ?, ?, ?)',
                               (job, serialized, 'queued', '已接收，正在后台处理。'))
        self.wake.set()
        return job

    def restore(self, connection, job, payload, resumed_at):
        row = connection.execute(
            "SELECT status, attempts, retry_at FROM jobs WHERE id=? AND "
            "status IN ('failed','needs_media','needs_visual','retrying')", (job,)).fetchone()
        if not row:
            return False
        status, attempts, retry_at = row
        if status == 'retrying' and retry_at <= time.time():
            # Due retries already have a payload and may be in flight.
            return False
        # A wake or login can bring connectivity back long before the next
        # scheduled retry. Ignore rapid service restarts and post-wake failures.
        last_attempt = retry_at - retry_delay(status, attempts)
        if retry_at > time.time() and (not resumed_at or last_attempt > resumed_at - 300):
            return False
        connection.execute(
            "UPDATE jobs SET status='queued', payload=?, retry_at=0, "
            "message='已从手机分享恢复，等待处理。', result=NULL WHERE id=?", (payload, job))
        return True

    def status(self, job):
        with closing(self.connect()) as connection:
            row = connection.execute('SELECT status, message, result FROM jobs WHERE id = ?', (job,)).fetchone()
        if not row:
            return None
        status, message, result = row
        return {'status': status, 'message': message, **(json.loads(result) if result else {})}

    def work(self):
        while True:
            try:
                self.run_queue()
            except Exception as error:
                # A locked database must not leave the server running without a worker.
                print(f'任务队列暂时中断，将重新读取：{type(error).__name__}', file=sys.stderr, flush=True)
                time.sleep(5)

    def run_queue(self):
        while True:
            self.wake.clear()
            with closing(self.connect()) as connection:
                row = connection.execute(
                    "SELECT id, payload, attempts FROM jobs WHERE "
                    "(status = 'queued' OR status = 'retrying') AND retry_at <= ? "
                    "ORDER BY retry_at, rowid LIMIT 1", (int(time.time()),)).fetchone()
                next_retry = connection.execute(
                    "SELECT MIN(retry_at) FROM jobs WHERE status = 'retrying'").fetchone()[0]
            if not row:
                # Timed waits may exclude sleep on macOS. Recheck wall time on wake.
                self.wake.wait(30 if next_retry is None else min(30, max(1, next_retry - time.time())))
                continue
            job, payload, attempts = row
            result = None
            try:
                outcome = self.save(*json.loads(payload))
                status, message = outcome[:2]
                if len(outcome) == 3:
                    result = json.dumps(outcome[2], ensure_ascii=False)
            except Exception as error:
                print(f'任务 {job[:8]} 写入失败：{type(error).__name__}', file=sys.stderr, flush=True)
                message, status = '写入失败，请保留原链接后重试。', 'failed'
            retry_at = 0
            if status in ('needs_media', 'needs_visual') and attempts < 3:
                status = 'retrying'
                retry_at = int(time.time()) + retry_delay(status, attempts + 1)
                message += ' 稍后会自动重试。'
            else:
                payload = '[]'
                if status in ('failed', 'needs_media', 'needs_visual'):
                    # Back off from one minute to once a day. After the initial
                    # attempts only files still present in the inbox can retry.
                    retry_at = int(time.time()) + retry_delay(status, attempts + 1)
            with closing(self.connect()) as connection, connection:
                connection.execute('UPDATE jobs SET status = ?, message = ?, payload = ?, '
                                   'attempts = ?, retry_at = ?, result = ? WHERE id = ?',
                                   (status, message, payload, attempts + 1, retry_at, result, job))
            notify = self.on_finished
            if status == 'finished' and notify:
                notify()
