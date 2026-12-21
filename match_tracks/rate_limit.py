"""In-memory, per-device (else per-API-key, else per-IP) token bucket rate limiting for Flask views.

NOTE: This limiter keeps all bucket state in a single process's memory. It
does NOT coordinate across multiple app instances/workers/dynos - if the app
is scaled out horizontally, each instance enforces its own independent
limits. Sharing limits across instances would require a shared store such as
Redis.
"""

import threading
import time
from functools import wraps

from flask import current_app, g, jsonify, request

DEFAULT_WRITE_LIMIT_PER_MINUTE = 60
DEFAULT_READ_LIMIT_PER_MINUTE = 120
DEFAULT_LIVE_LIMIT_PER_MINUTE = 30  # ~1 update per 2 s per device
DEFAULT_COMMENT_LIMIT_PER_MINUTE = 10
# App Store Server Notifications arrive from a few Apple IPs in bursts.
DEFAULT_APPSTORE_LIMIT_PER_MINUTE = 600

# Unauthenticated device bootstrap (challenge, secret issuance), per client IP.
DEFAULT_BOOTSTRAP_LIMIT_PER_MINUTE = 20

# Failed authentication (bad device secret, bad operator key), per client IP.
DEFAULT_AUTH_FAILURE_LIMIT_PER_MINUTE = 30

# A bucket idle this long (and refilled to capacity) is indistinguishable from a
# fresh one, so it can be dropped without changing limiting behavior.
BUCKET_IDLE_SECONDS = 600
DEFAULT_MAX_BUCKETS = 50000
_EVICTION_INTERVAL_SECONDS = 60

_lock = threading.Lock()
_last_eviction = None  # monotonic time of the last sweep; None = never swept
_buckets = {}


class _TokenBucket:
    def __init__(self, capacity):
        self.capacity = capacity
        self.tokens = capacity
        self.last_refill = time.monotonic()

    def _refill(self, refill_rate_per_second):
        now = time.monotonic()
        elapsed = now - self.last_refill
        if elapsed > 0:
            self.tokens = min(self.capacity, self.tokens + elapsed * refill_rate_per_second)
            self.last_refill = now

    def consume(self, refill_rate_per_second):
        self._refill(refill_rate_per_second)
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False


def _evict_buckets(max_buckets, now=None):
    """Bound `_buckets`. Caller must hold `_lock`.

    Idle buckets (full tokens after refill, untouched for BUCKET_IDLE_SECONDS)
    are dropped at most once per interval; if the table still exceeds
    `max_buckets`, the least recently used entries are dropped until it fits.
    """
    global _last_eviction
    now = time.monotonic() if now is None else now
    over_limit = len(_buckets) > max_buckets
    if (not over_limit and _last_eviction is not None
            and now - _last_eviction < _EVICTION_INTERVAL_SECONDS):
        return
    _last_eviction = now

    for key in [key for key, bucket in _buckets.items()
                if now - bucket.last_refill > BUCKET_IDLE_SECONDS
                and bucket.tokens + (now - bucket.last_refill)
                * _limit_for_scope(key[0]) / 60.0 >= bucket.capacity]:
        del _buckets[key]

    if len(_buckets) > max_buckets:
        by_age = sorted(_buckets, key=lambda key: _buckets[key].last_refill)
        for key in by_age[:len(_buckets) - max_buckets]:
            del _buckets[key]


def _bucket_key(scope):
    """Authenticated device id, else a *valid* operator API key, else the client IP.

    An ``Authorization`` value is only trusted as a bucket identity when it is a
    configured operator key; anything else (random or guessed tokens) falls
    through to the IP, so a caller cannot mint unlimited buckets.
    """
    device_principal = g.get('device_principal')
    if device_principal and device_principal.get('device_id'):
        return (scope, 'device:%s' % device_principal['device_id'])
    auth_header = request.headers.get('Authorization', '')
    parts = auth_header.split(None, 1)
    token = parts[1] if len(parts) == 2 and parts[0] == 'APIKey' else None
    if token and token in (current_app.config.get('API_TOKENS') or {}):
        return (scope, token)
    return (scope, request.remote_addr)


def _unauthenticated_bucket_keys(scope):
    """Unauthenticated routes (bootstrap, App Store notifications) are limited
    per client IP only. Never per claimed device id: that value is attacker
    supplied, so a per-id bucket would let anyone lock a victim out."""
    return [(scope, 'ip:%s' % request.remote_addr)]


def _limit_for_scope(scope):
    if scope == 'write':
        return current_app.config.get(
            'RATE_LIMIT_WRITE_PER_MINUTE', DEFAULT_WRITE_LIMIT_PER_MINUTE)
    if scope == 'live':
        return current_app.config.get(
            'RATE_LIMIT_LIVE_PER_MINUTE', DEFAULT_LIVE_LIMIT_PER_MINUTE)
    if scope == 'comment':
        return current_app.config.get(
            'RATE_LIMIT_COMMENT_PER_MINUTE', DEFAULT_COMMENT_LIMIT_PER_MINUTE)
    if scope == 'bootstrap':
        return current_app.config.get(
            'RATE_LIMIT_BOOTSTRAP_PER_MINUTE', DEFAULT_BOOTSTRAP_LIMIT_PER_MINUTE)
    if scope == 'auth_failure':
        return current_app.config.get(
            'RATE_LIMIT_AUTH_FAILURES_PER_MINUTE', DEFAULT_AUTH_FAILURE_LIMIT_PER_MINUTE)
    if scope == 'appstore':
        return current_app.config.get(
            'RATE_LIMIT_APPSTORE_PER_MINUTE', DEFAULT_APPSTORE_LIMIT_PER_MINUTE)
    return current_app.config.get(
        'RATE_LIMIT_READ_PER_MINUTE', DEFAULT_READ_LIMIT_PER_MINUTE)


def _auth_failure_key():
    return ('auth_failure', 'ip:%s' % request.remote_addr)


def auth_failures_exhausted():
    """True when this client IP has used up its failed-authentication budget.

    Read-only (consumes nothing), so a successful authentication never costs a
    token. Callers answer 429 before touching credentials or the database.
    Per IP by design: the claimed device id is attacker-supplied, so keying on
    it would let anyone lock a victim out. Trade-off: a legitimate client behind
    the same IP is refused too while the bucket is empty, until it refills.
    """
    if not current_app.config.get('RATE_LIMIT_ENABLED', True):
        return False
    refill_rate_per_second = _limit_for_scope('auth_failure') / 60.0
    with _lock:
        bucket = _buckets.get(_auth_failure_key())
        if bucket is None:
            return False
        bucket._refill(refill_rate_per_second)
        return bucket.tokens < 1


def record_auth_failure():
    """Spend one token of this IP's failed-authentication budget."""
    if not current_app.config.get('RATE_LIMIT_ENABLED', True):
        return
    per_minute_limit = _limit_for_scope('auth_failure')
    key = _auth_failure_key()
    with _lock:
        bucket = _buckets.get(key)
        if bucket is None:
            bucket = _TokenBucket(per_minute_limit)
            _buckets[key] = bucket
        bucket.consume(per_minute_limit / 60.0)
        _evict_buckets(current_app.config.get('RATE_LIMIT_MAX_BUCKETS', DEFAULT_MAX_BUCKETS))


def auth_failure_response():
    return jsonify({'message': 'rate limit exceeded'}), 429


def rate_limited(scope, unauthenticated=False):
    """Decorator factory enforcing a per-minute request budget for `scope`.

    `scope` is e.g. 'write', 'read' or 'bootstrap'; each scope/key combination has its
    own independent bucket. With `unauthenticated=True` (bootstrap and webhook
    routes) the bucket is keyed on the client IP alone.
    """

    def decorator(view_function):
        @wraps(view_function)
        def wrapped(*args, **kwargs):
            if not current_app.config.get('RATE_LIMIT_ENABLED', True):
                return view_function(*args, **kwargs)

            per_minute_limit = _limit_for_scope(scope)
            refill_rate_per_second = per_minute_limit / 60.0
            keys = (_unauthenticated_bucket_keys(scope) if unauthenticated
                    else [_bucket_key(scope)])

            with _lock:
                allowed = True
                for key in keys:
                    bucket = _buckets.get(key)
                    if bucket is None:
                        bucket = _TokenBucket(per_minute_limit)
                        _buckets[key] = bucket
                    if not bucket.consume(refill_rate_per_second):
                        allowed = False
                _evict_buckets(
                    current_app.config.get('RATE_LIMIT_MAX_BUCKETS', DEFAULT_MAX_BUCKETS))

            if not allowed:
                return jsonify({'message': 'rate limit exceeded'}), 429

            return view_function(*args, **kwargs)

        return wrapped

    return decorator


def reset_rate_limiter():
    """Clear all bucket state. Intended for use between tests."""
    global _last_eviction
    with _lock:
        _buckets.clear()
        _last_eviction = None
