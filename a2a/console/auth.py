"""Operator tokens, session cookies, origin/Tailscale checks and login rate limits."""
import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from .log import ConsoleLogger  # noqa: F401  (re-exported)

COOKIE_NAME = 'a2a_console_session'
COOKIE_TTL_S = 12 * 3600
DIGEST_PREFIX_LEN = 16
SLOW_SQL_MS = 25


class CookieError(Exception):
    """Raised with a short, non-sensitive reason."""


def _digest(token):
    return hashlib.sha256(token.encode('ascii')).hexdigest()


def _write_new(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        Path(path).unlink()
        raise


def _operators_path(console_dir):
    return Path(console_dir) / 'operators.json'


def load_operators(console_dir):
    path = _operators_path(console_dir)
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding='utf-8'))


def _save_operators(console_dir, operators):
    path = _operators_path(console_dir)
    tmp = path.with_name(path.name + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(operators, stream, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def ensure_session_key(console_dir):
    path = Path(console_dir) / 'session.key'
    if not path.exists():
        try:
            _write_new(path, secrets.token_bytes(32))
        except FileExistsError:
            pass
    return path.read_bytes()


def issue_operator(console_dir, token_file, label=None):
    console_dir = Path(console_dir)
    console_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    _write_new(token_file, (token + '\n').encode('ascii'))
    operators = load_operators(console_dir)
    operators.append({
        'digest': _digest(token),
        'label': label or '',
        'created': datetime.now(timezone.utc).isoformat(timespec='seconds'),
    })
    _save_operators(console_dir, operators)
    ensure_session_key(console_dir)


def revoke_operator(console_dir, token_file):
    token = Path(token_file).read_text(encoding='ascii').strip()
    digest = _digest(token)
    operators = load_operators(console_dir)
    kept = [op for op in operators if not hmac.compare_digest(op['digest'], digest)]
    if len(kept) == len(operators):
        raise ValueError('operator token not found')
    _save_operators(console_dir, kept)


def verify_token(console_dir, token):
    """Returns the matching operator record, or None. Compares every digest."""
    candidate = _digest(token.strip())
    match = None
    for op in load_operators(console_dir):
        if hmac.compare_digest(op['digest'], candidate):
            match = op
    return match


def _sign(key, payload):
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def make_cookie(console_dir, operator, now=None):
    """Returns the signed cookie value for an operator record."""
    now = time.time() if now is None else now
    body = json.dumps({'op': operator['digest'][:DIGEST_PREFIX_LEN], 'exp': int(now) + COOKIE_TTL_S},
                      separators=(',', ':')).encode()
    payload = base64.urlsafe_b64encode(body).rstrip(b'=')
    return payload.decode('ascii') + '.' + _sign(ensure_session_key(console_dir), payload)


def verify_cookie(console_dir, value, now=None):
    """Returns the live operator record or raises CookieError(reason)."""
    now = time.time() if now is None else now
    try:
        payload_s, sig = value.rsplit('.', 1)
    except (ValueError, AttributeError):
        raise CookieError('malformed')
    payload = payload_s.encode('ascii', 'ignore')
    if not hmac.compare_digest(_sign(ensure_session_key(console_dir), payload), sig):
        raise CookieError('bad_signature')
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + b'=' * (-len(payload) % 4)))
        prefix, exp = data['op'], int(data['exp'])
    except (ValueError, KeyError, TypeError):
        raise CookieError('malformed')
    if now >= exp:
        raise CookieError('expired')
    for op in load_operators(console_dir):
        if hmac.compare_digest(op['digest'][:DIGEST_PREFIX_LEN], prefix):
            return op
    raise CookieError('revoked')


def set_cookie_header(value):
    return f'{COOKIE_NAME}={value}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age={COOKIE_TTL_S}'


def clear_cookie():
    return f'{COOKIE_NAME}=; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=0'


def check_origin(env, expected_origin):
    origin = env.get('HTTP_ORIGIN')
    return bool(expected_origin) and origin is not None and hmac.compare_digest(origin, expected_origin)


def check_tailscale_login(env, allowed_logins):
    """allowed_logins: iterable of logins, or None/empty when unrestricted."""
    if not allowed_logins:
        return True
    return env.get('HTTP_TAILSCALE_USER_LOGIN') in set(allowed_logins)


def parse_logins(value):
    return [item.strip() for item in (value or '').split(',') if item.strip()]


class LoginRateLimiter:
    """Sliding window: per-client plus global cap. Client-rejected attempts do not consume global budget."""

    def __init__(self, per_client=5, global_limit=20, window_s=60,
                 trust_tailscale_headers=False, clock=time.monotonic):
        self.per_client = per_client
        self.global_limit = global_limit
        self.window_s = window_s
        self.trust_tailscale_headers = trust_tailscale_headers
        self.clock = clock
        self._clients = {}
        self._global = deque()
        self._lock = threading.Lock()

    def client_key(self, env):
        if self.trust_tailscale_headers and env.get('HTTP_TAILSCALE_USER_LOGIN'):
            return 'ts:' + env['HTTP_TAILSCALE_USER_LOGIN']
        return 'ip:' + env.get('REMOTE_ADDR', '')

    def allow(self, env):
        now = self.clock()
        cutoff = now - self.window_s
        key = self.client_key(env)
        with self._lock:
            while self._global and self._global[0] <= cutoff:
                self._global.popleft()
            hits = self._clients.setdefault(key, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.per_client or len(self._global) >= self.global_limit:
                return False
            hits.append(now)
            self._global.append(now)
            for k in [k for k, v in self._clients.items() if not v]:
                del self._clients[k]
            return True
