"""Capped per-request audit history in a database separate from mail.sqlite."""
import logging
import os
from pathlib import Path
import sqlite3

LOG = logging.getLogger('a2a.audit')
DAY_MS = 86_400_000
BATCH_FRACTION = 10  # each pass deletes the oldest 1/10th of the remaining rows
LEVELS = ('full', 'standard')
COLUMNS = ('at', 'actor', 'credential', 'action', 'target', 'status', 'code', 'duration_ms',
           'req_bytes', 'resp_bytes', 'user_agent', 'idempotency_key', 'replayed', 'cursor_seq',
           'result_id', 'participants', 'items', 'detail', 'body')
SCHEMA = '''
    CREATE TABLE IF NOT EXISTS requests (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        at INTEGER NOT NULL,
        actor TEXT,
        credential TEXT,
        action TEXT NOT NULL,
        target TEXT,
        status INTEGER NOT NULL,
        code TEXT,
        duration_ms INTEGER NOT NULL,
        req_bytes INTEGER NOT NULL,
        resp_bytes INTEGER NOT NULL,
        user_agent TEXT,
        idempotency_key TEXT,
        replayed INTEGER NOT NULL DEFAULT 0,
        cursor_seq INTEGER,
        result_id TEXT,
        participants TEXT,
        items INTEGER,
        detail TEXT,
        body TEXT
    );
    CREATE INDEX IF NOT EXISTS requests_at ON requests(at);
'''


def env_int(name, default):
    return int(os.environ.get(name, default))


class AuditStore:
    def __init__(self, path, *, level=None, max_days=None, max_rows=None, max_bytes=None):
        self.path = Path(path)
        self.level = level if level is not None else os.environ.get('A2A_AUDIT_LEVEL', 'full')
        if self.level not in LEVELS:
            raise ValueError(f'audit level must be one of {LEVELS}')
        self.max_days = max_days if max_days is not None else env_int('A2A_AUDIT_DAYS', 7)
        self.max_rows = max_rows if max_rows is not None else env_int('A2A_AUDIT_MAX_ROWS', 200_000)
        self.max_bytes = max_bytes if max_bytes is not None else env_int('A2A_AUDIT_MAX_BYTES', 268_435_456)

    def connect(self, timeout):
        db = sqlite3.connect(self.path, timeout=timeout, isolation_level=None)
        db.execute(f'PRAGMA busy_timeout = {int(timeout * 1000)}')
        return db

    def install(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = self.connect(5)
        try:
            # auto_vacuum only takes effect before the first table exists.
            db.execute('PRAGMA auto_vacuum = INCREMENTAL')
            db.executescript(SCHEMA)
        finally:
            db.close()
        self.path.chmod(0o600)

    def record(self, row):
        try:
            db = self.connect(0.1)
            try:
                db.execute('BEGIN IMMEDIATE')
                db.execute(f'INSERT INTO requests ({",".join(COLUMNS)}) VALUES ({",".join("?" * len(COLUMNS))})',
                           [row.get(name, 0 if name == 'replayed' else None) for name in COLUMNS])
                db.execute('COMMIT')
            finally:
                db.close()
        except (sqlite3.Error, OSError) as e:
            LOG.error('audit write failed: %s', type(e).__name__)

    def size(self, db):
        pages, = db.execute('PRAGMA page_count').fetchone()
        free, = db.execute('PRAGMA freelist_count').fetchone()
        page_size, = db.execute('PRAGMA page_size').fetchone()
        return pages * page_size, (pages - free) * page_size

    def cleanup(self, now_ms):
        db = self.connect(5)
        try:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM requests WHERE at < ?', (now_ms - self.max_days * DAY_MS,))
            db.execute('''DELETE FROM requests WHERE seq NOT IN
                (SELECT seq FROM requests ORDER BY seq DESC LIMIT ?)''', (self.max_rows,))
            allocated, _ = self.size(db)
            if allocated > self.max_bytes:
                while self.size(db)[1] >= self.max_bytes * 0.8:
                    count, = db.execute('SELECT count(*) FROM requests').fetchone()
                    if not count:
                        break
                    db.execute('''DELETE FROM requests WHERE seq IN
                        (SELECT seq FROM requests ORDER BY seq LIMIT ?)''', (-(-count // BATCH_FRACTION),))
            db.execute('COMMIT')
            db.execute('PRAGMA incremental_vacuum').fetchall()
        finally:
            db.close()
