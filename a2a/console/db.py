"""Read-only SQLite connections for the operator console.

Every connection is opened ``mode=ro`` with ``PRAGMA query_only=1`` and a short busy timeout.
``busy_timeout`` limits lock *wait*, not lock *hold*, so each query also runs under a wall-clock
deadline, measured from when it starts executing, enforced by a progress handler; a query over its
deadline is aborted.
"""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from time import monotonic
from urllib.parse import quote

BUSY_TIMEOUT_MS = 250
DEFAULT_TIMEOUT_MS = 150
PROGRESS_OPS = 500
SLOW_MS = 25

# SQLITE_BUSY, SQLITE_LOCKED, SQLITE_INTERRUPT
BUSY_CODES = {5, 6, 9}
BUSY_MESSAGES = ('database is locked', 'database table is locked', 'interrupted')


class ConsoleBusyError(Exception):
    """The database was locked or a query exceeded its deadline; callers should answer 503."""


def is_busy(error):
    code = getattr(error, 'sqlite_errorcode', None)
    if code is not None:
        return code & 0xFF in BUSY_CODES
    return str(error) in BUSY_MESSAGES


class ReadDb:
    """One read transaction with per-query deadlines and slow-query timings."""

    def __init__(self, conn, path, timeout_ms):
        self.conn = conn
        self.path = Path(path)
        self.timeout = timeout_ms / 1000
        self.slow = []  # [(label, milliseconds)] for queries over SLOW_MS
        self._deadline = None
        self._armed = False
        conn.row_factory = sqlite3.Row
        conn.set_progress_handler(self._expired, PROGRESS_OPS)

    def _expired(self):
        # The first callback comes after the read lock is held, so time spent waiting on a
        # writer (bounded by busy_timeout) does not count against the query's deadline.
        if not self._armed:
            return 0
        now = monotonic()
        if self._deadline is None:
            self._deadline = now + self.timeout
        return int(now > self._deadline)

    def query(self, label, sql, params=()):
        start = monotonic()
        self._deadline, self._armed = None, True
        try:
            return self.conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as error:
            if is_busy(error):
                raise ConsoleBusyError(label) from error
            raise
        finally:
            self._armed = False
            elapsed = (monotonic() - start) * 1000
            if elapsed > SLOW_MS:
                self.slow.append((label, round(elapsed, 1)))

    def one(self, label, sql, params=()):
        rows = self.query(label, sql, params)
        return rows[0] if rows else None

    def scalar(self, label, sql, params=()):
        return self.query(label, sql, params)[0][0]


@contextmanager
def open_readonly(path, *, timeout_ms=DEFAULT_TIMEOUT_MS):
    """Yield a ReadDb inside one deferred read transaction; closed on exit."""
    conn = sqlite3.connect(f'file:{quote(str(path))}?mode=ro', uri=True, isolation_level=None,
                           check_same_thread=False)
    try:
        conn.execute('PRAGMA query_only=1')
        conn.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
        db = ReadDb(conn, path, timeout_ms)
        conn.execute('BEGIN')
        try:
            yield db
        finally:
            conn.set_progress_handler(None, 0)
            if conn.in_transaction:
                conn.execute('ROLLBACK')
    finally:
        conn.close()


@contextmanager
def open_audit_readonly(path, *, timeout_ms=DEFAULT_TIMEOUT_MS):
    """Like open_readonly, but yield None when audit.sqlite does not exist yet."""
    if not Path(path).exists():
        yield None
        return
    with open_readonly(path, timeout_ms=timeout_ms) as db:
        yield db
