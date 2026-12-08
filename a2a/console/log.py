"""Secret-safe single-line JSON logger for the operator console."""
import json
import sys
import time

ALLOWED_KEYS = frozenset({
    'event', 'operator', 'route', 'method',
    'mailbox_id', 'state', 'action_filter', 'status_class', 'has_query', 'limit',
    'status', 'rows', 'duration_ms', 'slow_sql', 'outcome', 'reason', 'exception',
})
MAX_STR = 200


def _clean(value):
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if isinstance(value, str):
        return value[:MAX_STR]
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {str(k)[:MAX_STR]: _clean(v) for k, v in value.items()}
    return str(type(value).__name__)


class ConsoleLogger:
    """Emits only allowlisted keys; unknown fields (q, token, cookie, body) are dropped."""

    def __init__(self, stream=None, clock=time.time):
        self.stream = stream
        self.clock = clock

    def log(self, event, **fields):
        record = {'ts': round(self.clock(), 3), 'event': event}
        record.update({k: _clean(v) for k, v in fields.items() if k in ALLOWED_KEYS and k != 'event'})
        stream = self.stream or sys.stdout
        stream.write(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n')
        stream.flush()

    def exception(self, exc, **fields):
        """Logs the exception type only, never its message."""
        self.log('exception', exception=type(exc).__name__, **fields)
