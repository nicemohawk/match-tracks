"""Request IDs, structured request logs and the optional Sentry seam.

Every response carries ``X-Request-ID`` (echoing a safe incoming one, else a
fresh uuid4 hex) and one JSON line is logged per request on the
``match_tracks.request`` logger. Headers, bodies, query strings, API keys,
secrets and client IPs are never logged; the path is logged as its route
template (``/teams/<code>/stats``), so team join codes stay out of the logs
and out of Sentry events.

Optional dependency (NOT in the Pipfile): ``sentry-sdk[flask]``. Install it and
set ``SENTRY_DSN`` to turn error reporting on; without a DSN nothing happens.
"""

import json
import logging
import re
import sys
import time
import uuid

from flask import g, has_request_context, request

from match_tracks.auth import effective_device_id

REQUEST_ID_HEADER = 'X-Request-ID'
REQUEST_ID_PATTERN = re.compile(r'^[A-Za-z0-9._-]{1,128}$')
SENSITIVE_HEADER_NAMES = {'authorization', 'x-device-secret', 'cookie', 'set-cookie'}

request_logger = logging.getLogger('match_tracks.request')


def _assign_request_id():
    incoming = request.headers.get(REQUEST_ID_HEADER, '')
    g.request_id = incoming if REQUEST_ID_PATTERN.match(incoming) else uuid.uuid4().hex
    g.request_started_at = time.monotonic()


def _log_and_echo_request_id(response):
    request_id = g.get('request_id')
    if request_id is None:  # before_request never ran (e.g. another hook aborted first)
        return response
    response.headers[REQUEST_ID_HEADER] = request_id
    try:
        device_id = effective_device_id()
    except Exception:
        device_id = None
    duration_ms = round((time.monotonic() - g.request_started_at) * 1000, 2)
    request_logger.info(json.dumps({
        'request_id': request_id,
        'method': request.method,
        'route': request.url_rule.rule if request.url_rule is not None else None,
        'status': response.status_code,
        'duration_ms': duration_ms,
        'device_id': device_id,
    }))
    return response


def current_request_id():
    """The id of the in-flight request, or None outside a request."""
    return g.get('request_id')


def init_request_logging(app):
    """Register the request-id hooks and, outside tests, a bare-JSON handler.

    Call BEFORE other ``before_request`` hooks so early rejections also get an id.
    """
    app.before_request(_assign_request_id)
    app.after_request(_log_and_echo_request_id)
    if not app.config.get('TESTING') and not request_logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter('%(message)s'))  # message is already JSON
        request_logger.addHandler(handler)
        request_logger.setLevel(logging.INFO)
        request_logger.propagate = False


def _scrub_sentry_event(event, hint):
    request_data = event.get('request') or {}
    headers = request_data.get('headers')
    if isinstance(headers, dict):
        request_data['headers'] = {name: value for name, value in headers.items()
                                   if name.lower() not in SENSITIVE_HEADER_NAMES}
    elif isinstance(headers, list):
        request_data['headers'] = [pair for pair in headers
                                   if str(pair[0]).lower() not in SENSITIVE_HEADER_NAMES]
    for sensitive_key in ('cookies', 'data', 'query_string'):
        request_data.pop(sensitive_key, None)
    # The concrete URL holds join codes and device ids: send the route template
    # (as the request log does), or nothing outside a matched request.
    request_data.pop('url', None)
    if has_request_context() and request.url_rule is not None:
        request_data['url'] = request.url_rule.rule
    return event


def init_error_reporting(app):
    """Enable Sentry when ``SENTRY_DSN`` is set; otherwise do nothing."""
    dsn = app.config.get('SENTRY_DSN')
    if not dsn:
        return False
    try:
        import sentry_sdk
        from sentry_sdk.integrations.flask import FlaskIntegration
    except ImportError:
        app.logger.warning('SENTRY_DSN is set but sentry_sdk is not installed; '
                           'error reporting disabled')
        return False
    import os
    # No frame locals (they can hold a freshly minted device secret) and no
    # request bodies (attestations, names) ever leave the server.
    sentry_sdk.init(dsn=dsn, integrations=[FlaskIntegration()],
                    send_default_pii=False, environment=os.environ.get('ENV'),
                    include_local_variables=False, max_request_body_size='never',
                    before_send=_scrub_sentry_event)
    return True
