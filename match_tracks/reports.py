"""Content reports (App Review guideline 1.2): devices flag user-generated
content; an operator (admin key) lists and reviews the reports.
"""

import uuid as uuid_module
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request

from match_tracks import payload_limits
from match_tracks.auth import auth, current_principal
from match_tracks.memberships import actor_denial
from match_tracks.models import ContentReport
from match_tracks.rate_limit import rate_limited

reports_blueprint = Blueprint('reports', __name__)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
ALLOWED_TARGET_TYPES = {'match_event', 'coach_annotation', 'team_name',
                        'team_member', 'other'}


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


def _admin_denial():
    principal = current_principal()
    if not (principal and principal.get('admin')):
        return jsonify({'reason': 'admin_required'}), 403
    return None


# SUBMIT a report (device-authenticated)
@reports_blueprint.route('/devices/<identifier>/reports', methods=['POST'])
@auth.login_required
@rate_limited('write')
def submit_report(identifier):
    denial = actor_denial(identifier)
    if denial:
        return denial

    json_data = request.get_json(silent=True) or {}
    if json_data.get('target_type') not in ALLOWED_TARGET_TYPES:
        return jsonify({'reason': 'invalid_target_type'}), 400
    reason = json_data.get('reason')
    if not isinstance(reason, str) or not reason.strip():
        return jsonify({'reason': 'reason_required'}), 400
    limit_denial = payload_limits.check_strings(
        json_data, ('reason', 'note', 'target_id', 'team_code'))
    if limit_denial:
        return limit_denial

    report = ContentReport(report_id=str(uuid_module.uuid4()),
                           reporter_device_id=str(identifier).lower(),
                           team_code=json_data.get('team_code'),
                           target_type=json_data['target_type'],
                           target_id=json_data.get('target_id'),
                           reason=reason,
                           note=json_data.get('note'),
                           status='open')
    report.save()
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
    reports = ContentReport.objects(**filters).order_by('-created_at')
    return jsonify({'reports': [_report_json(report) for report in reports]})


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

    admin_key = current_principal().get('key')
    report.status = 'reviewed'
    report.reviewed_at = datetime.utcnow()
    report.reviewed_by = (current_app.config.get('API_TOKENS') or {}).get(admin_key, 'admin')
    report.save()
    return jsonify(_report_json(report))
