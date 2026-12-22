"""Content reports (App Review guideline 1.2): devices flag user-generated
content; an operator (admin key) lists and reviews the reports.
"""

import uuid as uuid_module
from datetime import datetime, timedelta

from flask import Blueprint, current_app, jsonify, request
from mongoengine.queryset.visitor import Q

from match_tracks import payload_limits
from match_tracks.auth import auth, current_principal, device_auth_required
from match_tracks.json_body import json_object
from match_tracks.memberships import (active_membership, actor_denial, canonical_team_code,
                                      live_join_requests, log_audit, membership_by_member_id)
from match_tracks.models import ContentReport, MatchComment, MatchEvent
from match_tracks.rate_limit import rate_limited

reports_blueprint = Blueprint('reports', __name__)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
ALLOWED_TARGET_TYPES = {'match_event', 'match_comment', 'coach_annotation',
                        'team_name', 'team_member', 'captain_recovery', 'other'}
REVIEW_ACTIONS = {'hide', 'dismiss'}
# Per reporting device, counted from stored reports so the cap holds across workers.
MAX_REPORTS_PER_DEVICE_PER_DAY = 20
REPORT_CAP_WINDOW = timedelta(days=1)


def _report_json(report):
    return {
        'report_id': report.report_id,
        'reporter_device_id': report.reporter_device_id,
        'team_code': report.team_code,
        'target_type': report.target_type,
        'target_id': report.target_id,
        'reason': report.reason,
        'note': report.note,
        'status': report.status,
        'created_at': report.created_at.strftime(TIMESTAMP_FORMAT),
        'reviewed_at': (report.reviewed_at.strftime(TIMESTAMP_FORMAT)
                        if report.reviewed_at else None),
        'reviewed_by': report.reviewed_by,
    }


def _report_cap_denial(reporter_device_id, new_report=None):
    """429 once the device filed MAX_REPORTS_PER_DEVICE_PER_DAY in the last 24 h.

    Checked before the insert (the cheap common refusal) and again after it
    with ``new_report``: then only a report whose position in the window,
    ordered by ``(created_at, report_id)``, is at or past the cap is refused,
    and its caller rolls it back. Racing submissions therefore lose exactly the
    excess, not all of them. (A racer whose timestamp is earlier but whose
    insert lands after another's recount can still slip in: a sub-millisecond
    window, accepted for an anti-spam cap.)
    ``Retry-After`` is the time until the oldest report in the window ages out.
    """
    window_start = datetime.utcnow() - REPORT_CAP_WINDOW
    recent_reports = ContentReport.objects(reporter_device_id=reporter_device_id,
                                           created_at__gt=window_start)
    if new_report is None:
        reports_ahead = recent_reports.count()
    else:
        reports_ahead = recent_reports.filter(
            Q(created_at__lt=new_report.created_at)
            | Q(created_at=new_report.created_at, report_id__lt=new_report.report_id)).count()
    if reports_ahead < MAX_REPORTS_PER_DEVICE_PER_DAY:
        return None
    oldest_in_window = recent_reports.order_by('created_at').first()
    retry_after = int((oldest_in_window.created_at - window_start).total_seconds()) + 1
    response = jsonify({'message': 'rate limit exceeded', 'reason': 'report_limit_reached'})
    response.headers['Retry-After'] = str(retry_after)
    return response, 429


def _admin_denial():
    principal = current_principal()
    if not (principal and principal.get('admin')):
        return jsonify({'reason': 'admin_required'}), 403
    return None


def _captain_recovery_denial(reporter_device_id, team_code, member_id):
    """None when the reporter is an active member of the team and names another
    active member or live join request on it; else (response, 4xx).

    A non-member gets the same 403 whether or not the team exists.
    """
    reporter = active_membership(reporter_device_id, team_code)
    if reporter is None:
        return jsonify({'reason': 'not_a_member'}), 403
    if member_id and member_id == reporter.member_id:
        return jsonify({'reason': 'cannot_confirm_yourself'}), 403
    member = membership_by_member_id(team_code, member_id)
    if (member is None or member.removed_at is not None) and live_join_requests(
            team_code=team_code, member_id=member_id).first() is None:
        return jsonify({'reason': 'unknown_member'}), 404
    return None


# SUBMIT a report (device-authenticated)
@reports_blueprint.route('/devices/<identifier>/reports', methods=['POST'])
@device_auth_required
@rate_limited('write')
def submit_report(identifier):
    denial = actor_denial(identifier)
    if denial:
        return denial
    cap_denial = _report_cap_denial(str(identifier).lower())
    if cap_denial:
        return cap_denial

    json_data = request.get_json(silent=True)
    if not isinstance(json_data, dict):
        json_data = {}
    target_type = json_data.get('target_type')
    if not isinstance(target_type, str) or target_type not in ALLOWED_TARGET_TYPES:
        return jsonify({'reason': 'invalid_target_type'}), 400
    reason = json_data.get('reason')
    if not isinstance(reason, str) or not reason.strip():
        return jsonify({'reason': 'reason_required'}), 400
    for optional_field in ('note', 'target_id', 'team_code'):
        value = json_data.get(optional_field)
        if value is not None and not isinstance(value, str):
            return jsonify({'reason': 'invalid_field', 'field': optional_field}), 400
    limit_denial = payload_limits.check_strings(
        json_data, ('reason', 'note', 'target_id', 'team_code'))
    if limit_denial:
        return limit_denial

    presented_team_code = json_data.get('team_code')
    team_code = canonical_team_code(presented_team_code) or presented_team_code
    if target_type == 'captain_recovery':
        recovery_denial = _captain_recovery_denial(
            str(identifier).lower(), team_code, json_data.get('target_id'))
        if recovery_denial:
            return recovery_denial
    report = ContentReport(report_id=str(uuid_module.uuid4()),
                           reporter_device_id=str(identifier).lower(),
                           team_code=team_code,
                           target_type=json_data['target_type'],
                           target_id=json_data.get('target_id'),
                           reason=reason,
                           note=json_data.get('note'),
                           status='open')
    report.save()
    report.reload('created_at')  # as stored (millisecond precision), for the ranking
    cap_denial = _report_cap_denial(report.reporter_device_id, new_report=report)
    if cap_denial:
        report.delete()
        return cap_denial
    return jsonify({'report_id': report.report_id}), 201


# LIST reports (operator)
@reports_blueprint.route('/reports', methods=['GET'])
@auth.login_required
@rate_limited('read')
def list_reports():
    denial = _admin_denial()
    if denial:
        return denial

    filters = {}
    for field_name in ('status', 'team_code'):
        if request.args.get(field_name):
            filters[field_name] = request.args[field_name]
    if 'team_code' in filters:
        filters['team_code'] = canonical_team_code(filters['team_code']) or filters['team_code']
    reports = ContentReport.objects(**filters).order_by('-created_at')
    return jsonify({'reports': [_report_json(report) for report in reports]})


def _hide_reported_content(report, reviewer, now):
    """Hide what the report points at; None on success, else (response, 4xx).

    ``match_comment`` hides the comment; ``match_event`` hides the whole event
    (including its note); ``coach_annotation`` blanks only the event's
    ``coach_label``. Other target types have nothing hideable.
    """
    if report.target_type == 'match_comment':
        content = MatchComment.objects(uuid=report.target_id).first() if report.target_id else None
        if content is None:
            return jsonify({'reason': 'content_not_found'}), 404
        content.hidden_at, content.hidden_by = now, reviewer
    elif report.target_type in ('match_event', 'coach_annotation'):
        content = (MatchEvent.objects(event_uuid=str(report.target_id).lower()).first()
                   if report.target_id else None)
        if content is None:
            return jsonify({'reason': 'content_not_found'}), 404
        if report.target_type == 'match_event':
            content.hidden_at, content.hidden_by = now, reviewer
        else:
            content.coach_label_hidden_at, content.coach_label_hidden_by = now, reviewer
    else:
        return jsonify({'reason': 'hide_not_supported'}), 400
    content.save()
    return None


# REVIEW a report (operator)
@reports_blueprint.route('/reports/<report_id>/review', methods=['POST'])
@auth.login_required
@rate_limited('write')
def review_report(report_id):
    denial = _admin_denial()
    if denial:
        return denial

    report = ContentReport.objects(report_id=report_id).first()
    if report is None:
        return jsonify({'reason': 'report_not_found'}), 404

    action = json_object().get('action', 'dismiss')
    if action not in REVIEW_ACTIONS:
        return jsonify({'reason': 'invalid_action'}), 400

    admin_key = current_principal().get('key')
    reviewer = (current_app.config.get('API_TOKENS') or {}).get(admin_key, 'admin')
    now = datetime.utcnow()

    if action == 'hide':
        hide_denial = _hide_reported_content(report, reviewer, now)
        if hide_denial:
            return hide_denial
    report.status = 'actioned' if action == 'hide' else 'reviewed'
    report.reviewed_at = now
    report.reviewed_by = reviewer
    report.save()
    log_audit(report.team_code, 'report_reviewed',
              detail='action=%s report_id=%s reviewer=%s' % (action, report.report_id, reviewer))
    return jsonify(_report_json(report))
