"""WSGI application for the A2A mailbox operator console.

Read-only except the admin writes (POST /api/invites, /api/sessions/{id}/prune,
/api/sessions/prune-dead and /api/flush), which proxy to the mailbox admin API with console/mailbox.token."""
import http.client
import json
import os
import re
import secrets
import stat
import time
import urllib.error
import urllib.request
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, unquote

from . import auth, db as console_db, queries
from .log import ConsoleLogger

PUBLIC_DIR = Path(__file__).resolve().parent / 'public'

SECURITY_HEADERS = [
    (
        'Content-Security-Policy',
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        "media-src 'self' blob:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    ),
    ('X-Content-Type-Options', 'nosniff'),
    ('Referrer-Policy', 'no-referrer'),
    ('Cache-Control', 'no-store'),
    ('Cross-Origin-Opener-Policy', 'same-origin'),
]

CONTENT_TYPES = {
    '.html': 'text/html; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.js': 'application/javascript; charset=utf-8',
    '.ttf': 'font/ttf',
    '.woff2': 'font/woff2',
    '.txt': 'text/plain; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
}

STATUS_TEXT = {
    200: '200 OK',
    201: '201 Created',
    400: '400 Bad Request',
    401: '401 Unauthorized',
    403: '403 Forbidden',
    404: '404 Not Found',
    405: '405 Method Not Allowed',
    409: '409 Conflict',
    413: '413 Payload Too Large',
    415: '415 Unsupported Media Type',
    429: '429 Too Many Requests',
    500: '500 Internal Server Error',
    502: '502 Bad Gateway',
    503: '503 Service Unavailable',
}

MAX_LOGIN_BODY = 4096
DEFAULT_UI_PREFS = {
    'density': 'comfortable',
    'poll_s': 10,
    'effects': True,
    'music': False,
}

MAILBOX_ITEM_RE = re.compile(r'^/api/mailboxes/([^/]+)$')
MAILBOX_MSGS_RE = re.compile(r'^/api/mailboxes/([^/]+)/messages$')
MAILBOX_EXPORT_RE = re.compile(r'^/api/mailboxes/([^/]+)/export$')
SESSION_PRUNE_RE = re.compile(r'^/api/sessions/([^/]+)/prune$')
PRUNE_DEAD_PATH = '/api/sessions/prune-dead'
SAFE_FILENAME_RE = re.compile(r'[^A-Za-z0-9._-]+')
LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1'}
DEFAULT_MAILBOX_URL = 'http://mailbox:8091'
MAILBOX_TIMEOUT_S = 5
FLUSH_TIMEOUT_S = 30
MAX_INVITE_BODY = 4096
ID_RE = re.compile(r'[A-Za-z0-9_-]{1,128}', re.ASCII)
TOKEN_RE = re.compile(r'[A-Za-z0-9_-]+', re.ASCII)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would replay the Authorization header on a redirect; refuse instead."""

    def redirect_request(self, *args, **kwargs):
        return None


# No proxy env, no redirects: the bearer token only ever goes to the configured URL.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _read_mailbox_token(console_dir):
    """console/mailbox.token, or None unless it is a regular 0600-or-tighter file holding one token."""
    path = Path(console_dir) / 'mailbox.token'
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            return None
        token = path.read_text(encoding='ascii').strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token if TOKEN_RE.fullmatch(token) else None


def _read_invite_body(env):
    """{name, label} with identifier values, or None. Anything else (admin included) is refused.
    A missing label becomes the name, so invited machines don't all inherit the console's agent label."""
    try:
        length = int(env.get('CONTENT_LENGTH') or 0)
    except ValueError:
        return None
    ctype = (env.get('CONTENT_TYPE') or '').split(';', 1)[0].strip().lower()
    if length <= 0 or length > MAX_INVITE_BODY or ctype != 'application/json':
        return None
    try:
        data = json.loads(env['wsgi.input'].read(length).decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or 'name' not in data or set(data) - {'name', 'label'}:
        return None
    if not all(isinstance(v, str) and ID_RE.fullmatch(v) for v in data.values()):
        return None
    return {'name': data['name'], 'label': data.get('label', data['name'])}


def _read_empty_body(env):
    """True for an application/json body that is exactly the empty object."""
    try:
        length = int(env.get('CONTENT_LENGTH') or 0)
    except ValueError:
        return False
    ctype = (env.get('CONTENT_TYPE') or '').split(';', 1)[0].strip().lower()
    if length <= 0 or length > MAX_INVITE_BODY or ctype != 'application/json':
        return False
    try:
        return json.loads(env['wsgi.input'].read(length).decode('utf-8')) == {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False


def _read_flush_body(env):
    """{'confirm': 'FLUSH'} for exactly that application/json body, else None."""
    try:
        length = int(env.get('CONTENT_LENGTH') or 0)
    except ValueError:
        return None
    ctype = (env.get('CONTENT_TYPE') or '').split(';', 1)[0].strip().lower()
    if length <= 0 or length > MAX_INVITE_BODY or ctype != 'application/json':
        return None
    try:
        data = json.loads(env['wsgi.input'].read(length).decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return {'confirm': 'FLUSH'} if data == {'confirm': 'FLUSH'} else None


def _call_mailbox(mailbox_url, token, method, path, body=None, *, idempotent=False, timeout=MAILBOX_TIMEOUT_S):
    """Returns (status, json_dict) from the mailbox, or (502, mailbox_unreachable). Never logs.
    A 204 comes back as (204, {}). idempotent=True sends a fresh Idempotency-Key."""
    headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}
    data = None
    if body is not None:
        data = json.dumps(body, separators=(',', ':')).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    if idempotent:
        headers['Idempotency-Key'] = secrets.token_urlsafe(16)[:128]
    req = urllib.request.Request(mailbox_url.rstrip('/') + path, data=data, method=method, headers=headers)
    try:
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as err:
            status, raw = err.code, err.read()
        if status == 204:
            return 204, {}
        payload = json.loads(raw.decode('utf-8'))
    except (OSError, http.client.HTTPException, ValueError):
        return 502, {'code': 'mailbox_unreachable'}
    if status not in STATUS_TEXT or not isinstance(payload, dict):
        return 502, {'code': 'mailbox_unreachable'}
    return status, payload


def _post_invite(mailbox_url, token, body, timeout=MAILBOX_TIMEOUT_S):
    return _call_mailbox(mailbox_url, token, 'POST', '/v1/invites', body, idempotent=True, timeout=timeout)


def _parse_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _parse_int(value, default, *, low=None, high=None):
    if value is None or value == '':
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError('expected integer')
    if low is not None and parsed < low:
        parsed = low
    if high is not None and parsed > high:
        parsed = high
    return parsed


def _parse_defaults(raw):
    prefs = dict(DEFAULT_UI_PREFS)
    if not raw:
        return prefs
    data = raw if isinstance(raw, dict) else json.loads(raw)
    if isinstance(data, dict):
        for key in DEFAULT_UI_PREFS:
            if key in data:
                prefs[key] = data[key]
    return prefs


def _read_config(config):
    cfg = dict(config or {})
    env = os.environ
    defaults_raw = cfg.get('defaults', env.get('A2A_CONSOLE_DEFAULTS'))
    origin = cfg.get('origin', env.get('A2A_CONSOLE_ORIGIN'))
    tailscale_logins = cfg.get('tailscale_logins', env.get('A2A_CONSOLE_TAILSCALE_LOGINS'))
    if isinstance(tailscale_logins, str):
        tailscale_logins = auth.parse_logins(tailscale_logins)
    trust_ts = _parse_bool(
        cfg.get('trust_tailscale_headers', env.get('A2A_CONSOLE_TRUST_TAILSCALE_HEADERS')),
        False,
    )
    search_window = _parse_int(
        cfg.get('search_window', env.get('A2A_CONSOLE_SEARCH_WINDOW')),
        5000,
        low=1,
        high=100000,
    )
    timeout_ms = _parse_int(
        cfg.get('query_timeout_ms', env.get('A2A_CONSOLE_QUERY_TIMEOUT_MS')),
        150,
        low=10,
        high=30000,
    )
    build = cfg.get('build', env.get('A2A_BUILD', 'dev'))
    audit_level = cfg.get('audit_level', env.get('A2A_AUDIT_LEVEL', 'full'))
    dev = _parse_bool(cfg.get('dev', env.get('A2A_CONSOLE_DEV')), False)
    mailbox_url = cfg.get('mailbox_url') or env.get('A2A_CONSOLE_MAILBOX_URL') or DEFAULT_MAILBOX_URL
    return {
        'mailbox_url': mailbox_url,
        'defaults': _parse_defaults(defaults_raw),
        'origin': origin,
        'tailscale_logins': list(tailscale_logins) if tailscale_logins else [],
        'trust_tailscale_headers': trust_ts,
        'search_window': search_window,
        'query_timeout_ms': timeout_ms,
        'build': str(build),
        'audit_level': str(audit_level),
        'dev': dev,
    }


def _expected_origin(env, configured_origin):
    if configured_origin:
        return configured_origin
    host = env.get('HTTP_HOST')
    if not host:
        return None
    scheme = env.get('wsgi.url_scheme') or 'http'
    return f'{scheme}://{host}'


def _is_local_host(env):
    host = (env.get('HTTP_HOST') or '').strip().lower()
    if host.startswith('['):
        host = host[1:].split(']', 1)[0]
    else:
        host = host.split(':', 1)[0]
    return host in LOCAL_HOSTS


def _extract_cookie(env):
    raw = env.get('HTTP_COOKIE')
    if not raw:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:
        return None
    morsel = jar.get(auth.COOKIE_NAME)
    return morsel.value if morsel is not None else None


def _read_login_token(env):
    try:
        length = int(env.get('CONTENT_LENGTH') or 0)
    except ValueError:
        return ''
    if length <= 0 or length > MAX_LOGIN_BODY:
        return ''
    body = env['wsgi.input'].read(length)
    ctype = (env.get('CONTENT_TYPE') or '').split(';', 1)[0].strip().lower()
    if ctype == 'application/json':
        try:
            data = json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ''
        token = data.get('token', '') if isinstance(data, dict) else ''
        return token if isinstance(token, str) else ''
    try:
        parsed = parse_qs(body.decode('utf-8'), keep_blank_values=False)
    except UnicodeDecodeError:
        return ''
    values = parsed.get('token')
    return values[0] if values else ''


def _first(qs, name, default=None):
    vals = qs.get(name)
    if not vals:
        return default
    val = vals[0].strip()
    return val if val != '' else default


def _split_csv(qs, name, allowed):
    vals = qs.get(name)
    if not vals:
        return allowed
    out = []
    for raw in vals:
        for part in raw.split(','):
            item = part.strip()
            if item:
                if item not in allowed:
                    raise ValueError(f'invalid {name}')
                if item not in out:
                    out.append(item)
    return tuple(out) if out else allowed


def _safe_filters(route_name, qs):
    """Return only whitelisted non-sensitive filter flags for request logs."""
    flags = {}
    if route_name == 'search':
        flags['has_q'] = bool(_first(qs, 'q'))
        flags['has_sender'] = bool(_first(qs, 'sender'))
        flags['has_mailbox'] = bool(_first(qs, 'mailbox'))
        flags['has_data_type'] = bool(_first(qs, 'data_type'))
    elif route_name == 'mailboxes':
        state = _first(qs, 'state')
        if state:
            flags['state'] = state
        flags['has_owner'] = bool(_first(qs, 'owner'))
    elif route_name == 'activity':
        kind = _first(qs, 'kind') or _first(qs, 'kinds')
        if kind:
            flags['kind'] = kind
        flags['has_session'] = bool(_first(qs, 'session'))
        flags['has_mailbox'] = bool(_first(qs, 'mailbox'))
    elif route_name == 'requests':
        action = _first(qs, 'action')
        status_class = _first(qs, 'status_class')
        if action:
            flags['action'] = action
        if status_class:
            flags['status_class'] = status_class
        flags['has_session'] = bool(_first(qs, 'session'))
        flags['has_credential'] = bool(_first(qs, 'credential'))
    if _first(qs, 'after') or _first(qs, 'before'):
        flags['has_cursor'] = True
    if _first(qs, 'since') or _first(qs, 'until'):
        flags['has_time_range'] = True
    return flags


def _resolve_static(path_info):
    rel = 'index.html' if path_info == '/' else path_info.lstrip('/')
    if not rel or '\\' in rel or '\x00' in rel:
        return None
    root = PUBLIC_DIR.resolve()
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    return candidate


def application(*, state_dir, console_dir, config=None, logger=None):
    """Build the read-only operator console WSGI application."""
    state_path = Path(state_dir)
    console_path = Path(console_dir)
    cfg = _read_config(config)
    log = logger if logger is not None else ConsoleLogger()
    limiter = auth.LoginRateLimiter(
        trust_tailscale_headers=cfg['trust_tailscale_headers'],
    )
    settings = queries.Settings(search_window=cfg['search_window'])
    timeout_ms = cfg['query_timeout_ms']

    def _respond_json(start_response, status, payload, extra_headers=None):
        body = json.dumps(payload, separators=(',', ':')).encode('utf-8')
        headers = list(SECURITY_HEADERS) + [
            ('Content-Type', 'application/json; charset=utf-8'),
            ('Content-Length', str(len(body))),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        start_response(STATUS_TEXT[status], headers)
        return [body]

    def _respond_bytes(start_response, status, content_type, body):
        headers = list(SECURITY_HEADERS) + [
            ('Content-Type', content_type),
            ('Content-Length', str(len(body))),
        ]
        start_response(STATUS_TEXT[status], headers)
        return [body]

    def _require_tailscale(env):
        return auth.check_tailscale_login(env, cfg['tailscale_logins'])

    def _require_session(env):
        cookie_val = _extract_cookie(env)
        if not cookie_val:
            return None
        try:
            return auth.verify_cookie(console_path, cookie_val)
        except auth.CookieError:
            return None

    def _admin_write(env, start_response, validate, call, unavailable):
        """Shared gate for the admin write routes: Tailscale, cookie, origin, body, then token.
        Returns (status, op_label, response)."""
        if (env.get('REQUEST_METHOD') or 'GET').upper() != 'POST':
            return 405, '', _respond_json(start_response, 405, {'code': 'method_not_allowed'})
        if not _require_tailscale(env):
            return 403, '', _respond_json(start_response, 403, {'code': 'forbidden'})
        operator = _require_session(env)
        if operator is None:
            return 401, '', _respond_json(start_response, 401, {'code': 'unauthorized'})
        label = operator.get('label', '')
        if not auth.check_origin(env, _expected_origin(env, cfg['origin'])):
            return 403, label, _respond_json(start_response, 403, {'code': 'forbidden'})
        body = validate(env)
        if body is None:
            return 400, label, _respond_json(start_response, 400, {'code': 'bad_request'})
        token = _read_mailbox_token(console_path)
        if token is None:
            return 503, label, _respond_json(start_response, 503, {'code': unavailable})
        status, payload = call(token, body)
        if status in (401, 403):  # revoked or non-admin console token: as if there were none
            status, payload = 503, {'code': unavailable}
        return status, label, _respond_json(start_response, status, payload)

    def _dispatch_api(path_info, qs, operator):
        now = int(time.time() * 1000)

        if path_info == '/api/overview':
            with console_db.open_readonly(state_path / 'mail.sqlite', timeout_ms=timeout_ms) as mail_db:
                audit_ctx = console_db.open_audit_readonly(state_path / 'audit.sqlite', timeout_ms=timeout_ms)
                with audit_ctx as audit_db:
                    data = queries.get_overview(mail_db, now, settings, audit_db)
                    data['defaults'] = cfg['defaults']
                    data['operator'] = operator.get('label', '')
                    slow = list(mail_db.slow) + (list(audit_db.slow) if audit_db else [])
                    return 'overview', 200, data, slow

        if path_info == '/api/mailboxes':
            states = _split_csv(qs, 'state', queries.STATES)
            owner = _first(qs, 'owner')
            after = _first(qs, 'after')
            limit = _parse_int(_first(qs, 'limit'), queries.PAGE, low=1, high=queries.PAGE)
            with console_db.open_readonly(state_path / 'mail.sqlite', timeout_ms=timeout_ms) as mail_db:
                data = queries.list_mailboxes(
                    mail_db, now, settings, states=states, owner=owner, after=after, limit=limit,
                )
                return 'mailboxes', 200, data, list(mail_db.slow)

        m_item = MAILBOX_ITEM_RE.match(path_info)
        if m_item:
            mailbox_id = unquote(m_item.group(1))
            with console_db.open_readonly(state_path / 'mail.sqlite', timeout_ms=timeout_ms) as mail_db:
                data = queries.get_mailbox(mail_db, now, settings, mailbox_id)
                return 'mailbox_detail', 200, data, list(mail_db.slow)

        m_msgs = MAILBOX_MSGS_RE.match(path_info)
        if m_msgs:
            mailbox_id = unquote(m_msgs.group(1))
            after = _first(qs, 'after')
            before = _first(qs, 'before')
            tail = _parse_bool(_first(qs, 'tail'))
            limit = _parse_int(_first(qs, 'limit'), queries.PAGE, low=1, high=queries.PAGE)
            with console_db.open_readonly(state_path / 'mail.sqlite', timeout_ms=timeout_ms) as mail_db:
                data = queries.list_messages(
                    mail_db, now, settings, mailbox_id, after=after, before=before, tail=tail, limit=limit,
                )
                return 'mailbox_messages', 200, data, list(mail_db.slow)

        if path_info == '/api/sessions':
            after = _first(qs, 'after')
            limit = _parse_int(_first(qs, 'limit'), queries.PAGE, low=1, high=queries.PAGE)
            with console_db.open_readonly(state_path / 'mail.sqlite', timeout_ms=timeout_ms) as mail_db:
                with console_db.open_audit_readonly(state_path / 'audit.sqlite', timeout_ms=timeout_ms) as audit_db:
                    data = queries.list_sessions(
                        mail_db, now, settings, audit_db, after=after, limit=limit,
                    )
                    slow = list(mail_db.slow) + (list(audit_db.slow) if audit_db else [])
                    return 'sessions', 200, data, slow

        if path_info == '/api/grants':
            with console_db.open_readonly(state_path / 'mail.sqlite', timeout_ms=timeout_ms) as mail_db:
                data = queries.get_grants(mail_db, now)
                return 'grants', 200, data, list(mail_db.slow)

        if path_info == '/api/activity':
            kinds = _split_csv(qs, 'kind', queries.KINDS)
            if 'kinds' in qs:
                kinds = _split_csv(qs, 'kinds', queries.KINDS)
            cursor = _first(qs, 'before') or _first(qs, 'after')
            since = _parse_int(_first(qs, 'since'), None)
            until = _parse_int(_first(qs, 'until'), None)
            limit = _parse_int(_first(qs, 'limit'), queries.PAGE, low=1, high=queries.PAGE)
            with console_db.open_readonly(state_path / 'mail.sqlite', timeout_ms=timeout_ms) as mail_db:
                data = queries.list_activity(
                    mail_db,
                    settings,
                    session=_first(qs, 'session'),
                    mailbox=_first(qs, 'mailbox'),
                    kinds=kinds,
                    since=since,
                    until=until,
                    after=cursor,
                    limit=limit,
                )
                return 'activity', 200, data, list(mail_db.slow)

        if path_info == '/api/search':
            q = _first(qs, 'q') or ''
            since = _parse_int(_first(qs, 'since'), None)
            until = _parse_int(_first(qs, 'until'), None)
            limit = _parse_int(_first(qs, 'limit'), queries.PAGE, low=1, high=queries.PAGE)
            with console_db.open_readonly(state_path / 'mail.sqlite', timeout_ms=timeout_ms) as mail_db:
                data = queries.search_messages(
                    mail_db,
                    settings,
                    q,
                    sender=_first(qs, 'sender'),
                    mailbox=_first(qs, 'mailbox'),
                    data_type=_first(qs, 'data_type'),
                    since=since,
                    until=until,
                    limit=limit,
                )
                return 'search', 200, data, list(mail_db.slow)

        if path_info == '/api/requests':
            cursor = _first(qs, 'before') or _first(qs, 'after')
            since = _parse_int(_first(qs, 'since'), None)
            until = _parse_int(_first(qs, 'until'), None)
            limit = _parse_int(_first(qs, 'limit'), queries.PAGE, low=1, high=queries.PAGE)
            bucket_minutes = _parse_int(_first(qs, 'bucket_minutes'), 60, low=1, high=1440)
            include_body = _parse_bool(_first(qs, 'include_body'), False)
            with console_db.open_audit_readonly(state_path / 'audit.sqlite', timeout_ms=timeout_ms) as audit_db:
                data = queries.list_requests(
                    audit_db,
                    now,
                    session=_first(qs, 'session'),
                    credential=_first(qs, 'credential'),
                    action=_first(qs, 'action'),
                    status_class=_first(qs, 'status_class'),
                    since=since,
                    until=until,
                    after=cursor,
                    limit=limit,
                    bucket_minutes=bucket_minutes,
                    include_body=include_body,
                )
                slow = list(audit_db.slow) if audit_db else []
                return 'requests', 200, data, slow

        if path_info == '/api/system':
            with console_db.open_readonly(state_path / 'mail.sqlite', timeout_ms=timeout_ms) as mail_db:
                with console_db.open_audit_readonly(state_path / 'audit.sqlite', timeout_ms=timeout_ms) as audit_db:
                    data = queries.get_system(mail_db, audit_db, now=now)
                    data['build'] = cfg['build']
                    data['audit_level'] = cfg['audit_level']
                    data['defaults'] = cfg['defaults']
                    data['operator'] = operator.get('label', '')
                    slow = list(mail_db.slow) + (list(audit_db.slow) if audit_db else [])
                    return 'system', 200, data, slow

        return 'not_found', 404, {'code': 'not_found'}, []

    def wsgi_app(env, start_response):
        started = time.monotonic()
        method = (env.get('REQUEST_METHOD') or 'GET').upper()
        path_info = env.get('PATH_INFO') or '/'
        qs = parse_qs(env.get('QUERY_STRING') or '', keep_blank_values=False)
        route_name = 'other'
        status = 500
        op_label = ''
        slow_sql = []

        try:
            # Dev-only SSE reload endpoint
            if path_info == '/__reload':
                route_name = 'dev_reload'
                if not (cfg['dev'] and _is_local_host(env)):
                    status = 404
                    return _respond_json(start_response, 404, {'code': 'not_found'})
                if method != 'GET':
                    status = 405
                    return _respond_json(start_response, 405, {'code': 'method_not_allowed'})
                status = 200
                payload = b'retry: 2000\ndata: ok\n\n'
                return _respond_bytes(start_response, 200, 'text/event-stream; charset=utf-8', payload)

            # POST /login
            if path_info == '/login':
                route_name = 'login'
                if method != 'POST':
                    status = 405
                    return _respond_json(start_response, 405, {'code': 'method_not_allowed'})
                if not _require_tailscale(env):
                    status = 403
                    return _respond_json(start_response, 403, {'code': 'forbidden'})
                if not auth.check_origin(env, _expected_origin(env, cfg['origin'])):
                    status = 403
                    return _respond_json(start_response, 403, {'code': 'forbidden'})
                if not limiter.allow(env):
                    status = 429
                    return _respond_json(start_response, 429, {'code': 'rate_limited'})
                token = _read_login_token(env)
                op = auth.verify_token(console_path, token) if token else None
                if op is None:
                    status = 401
                    return _respond_json(start_response, 401, {'code': 'unauthorized'})
                op_label = op.get('label', '')
                cookie = auth.make_cookie(console_path, op)
                status = 200
                return _respond_json(
                    start_response,
                    200,
                    {'ok': True, 'operator': op_label},
                    extra_headers=[('Set-Cookie', auth.set_cookie_header(cookie))],
                )

            # POST /logout
            if path_info == '/logout':
                route_name = 'logout'
                if method != 'POST':
                    status = 405
                    return _respond_json(start_response, 405, {'code': 'method_not_allowed'})
                if not auth.check_origin(env, _expected_origin(env, cfg['origin'])):
                    status = 403
                    return _respond_json(start_response, 403, {'code': 'forbidden'})
                status = 200
                return _respond_json(
                    start_response,
                    200,
                    {'ok': True},
                    extra_headers=[('Set-Cookie', auth.clear_cookie())],
                )

            # Admin writes, proxied to the mailbox API. Tailscale, cookie, origin, body, then token.
            if path_info == '/api/invites':
                route_name = 'invite'
                # The 201 body holds a one-time invite code: returned, never logged.
                status, op_label, resp = _admin_write(
                    env, start_response, _read_invite_body,
                    lambda token, body: _post_invite(cfg['mailbox_url'], token, body), 'invites_unavailable')
                return resp

            if path_info == '/api/flush':
                route_name = 'flush'
                status, op_label, resp = _admin_write(
                    env, start_response, _read_flush_body,
                    # A big database can take longer than the usual 5 s to delete and commit.
                    lambda token, body: _call_mailbox(cfg['mailbox_url'], token, 'POST', '/v1/admin/flush', body,
                                                      timeout=FLUSH_TIMEOUT_S),
                    'admin_unavailable')
                return resp

            if path_info == PRUNE_DEAD_PATH:
                route_name = 'prune_dead'
                status, op_label, resp = _admin_write(
                    env, start_response, lambda e: {} if _read_empty_body(e) else None,
                    lambda token, body: _call_mailbox(cfg['mailbox_url'], token, 'POST', '/v1/sessions/prune', {}),
                    'admin_unavailable')
                return resp

            m_prune = SESSION_PRUNE_RE.match(path_info)
            if m_prune:
                route_name = 'prune_session'
                session_id = m_prune.group(1)  # raw path segment: only a bare identifier is forwarded

                def prune_one(token, body):
                    st, payload = _call_mailbox(cfg['mailbox_url'], token, 'DELETE', '/v1/sessions/' + session_id)
                    return (200, {'pruned': [session_id]}) if st == 204 else (st, payload)

                status, op_label, resp = _admin_write(
                    env, start_response,
                    lambda e: {} if ID_RE.fullmatch(session_id) and _read_empty_body(e) else None,
                    prune_one, 'admin_unavailable')
                return resp

            # All other /api/* routes require GET + Tailscale (if configured) + valid session cookie
            if path_info.startswith('/api/'):
                route_name = 'api'
                if method != 'GET':
                    status = 405
                    return _respond_json(start_response, 405, {'code': 'method_not_allowed'})
                if not _require_tailscale(env):
                    status = 403
                    return _respond_json(start_response, 403, {'code': 'forbidden'})
                operator = _require_session(env)
                if operator is None:
                    status = 401
                    return _respond_json(start_response, 401, {'code': 'unauthorized'})
                op_label = operator.get('label', '')

                # Streaming NDJSON export
                m_export = MAILBOX_EXPORT_RE.match(path_info)
                if m_export:
                    route_name = 'mailbox_export'
                    mailbox_id = unquote(m_export.group(1))
                    now = int(time.time() * 1000)
                    gen = queries.iter_mailbox_export(
                        state_path / 'mail.sqlite',
                        mailbox_id,
                        now,
                        settings,
                        timeout_ms=timeout_ms,
                        slow=slow_sql,
                    )
                    first_rec = next(gen)  # raises NotFound / ConsoleBusyError before headers
                    safe_name = SAFE_FILENAME_RE.sub('_', mailbox_id)[:80] or 'mailbox'
                    headers = list(SECURITY_HEADERS) + [
                        ('Content-Type', 'application/x-ndjson; charset=utf-8'),
                        ('Content-Disposition', f'attachment; filename="mailbox-{safe_name}.ndjson"'),
                    ]
                    status = 200
                    start_response(STATUS_TEXT[200], headers)

                    def _stream():
                        yield (json.dumps(first_rec, separators=(',', ':')) + '\n').encode('utf-8')
                        for rec in gen:
                            yield (json.dumps(rec, separators=(',', ':')) + '\n').encode('utf-8')

                    return _stream()

                route_name, status, payload, slow_sql = _dispatch_api(path_info, qs, operator)
                return _respond_json(start_response, status, payload)

            # Static assets (GET only)
            if method != 'GET':
                route_name = 'static'
                status = 405
                return _respond_json(start_response, 405, {'code': 'method_not_allowed'})

            static_file = _resolve_static(path_info)
            if static_file is None:
                route_name = 'not_found'
                status = 404
                return _respond_json(start_response, 404, {'code': 'not_found'})

            route_name = 'static'
            ctype = CONTENT_TYPES.get(static_file.suffix.lower(), 'application/octet-stream')
            data = static_file.read_bytes()
            status = 200
            return _respond_bytes(start_response, 200, ctype, data)

        except console_db.ConsoleBusyError:
            status = 503
            return _respond_json(start_response, 503, {'code': 'unavailable'})
        except queries.NotFound:
            status = 404
            return _respond_json(start_response, 404, {'code': 'not_found'})
        except (queries.InvalidCursor, ValueError):
            status = 400
            return _respond_json(start_response, 400, {'code': 'bad_request'})
        except Exception as exc:
            status = 500
            log.exception(exc, route=route_name)
            return _respond_json(start_response, 500, {'code': 'internal_error'})
        finally:
            elapsed_ms = round((time.monotonic() - started) * 1000, 2)
            entry = {
                'method': method,
                'route': route_name,
                'status': status,
                'ms': elapsed_ms,
            }
            if op_label:
                entry['operator'] = op_label
            filters = _safe_filters(route_name, qs)
            if filters:
                entry['filters'] = filters
            if slow_sql:
                entry['slow_sql'] = slow_sql
            log.log('request', **entry)

    return wsgi_app


_lazy_app = None


def app(env, start_response):
    """Lazy gunicorn entrypoint: a2a.console.app:app."""
    global _lazy_app
    if _lazy_app is None:
        _lazy_app = application(
            state_dir=os.environ.get('A2A_STATE_DIR', '/state'),
            console_dir=os.environ.get('A2A_CONSOLE_DIR', '/console'),
        )
    return _lazy_app(env, start_response)
