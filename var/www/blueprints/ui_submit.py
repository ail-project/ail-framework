#!/usr/bin/env python3
# -*-coding:UTF-8 -*

"""Submit text, images and PDFs and browse personal or administrative history."""
##################################
# Import External packages
##################################
import os
from datetime import datetime, timezone

# Flask
from flask import Blueprint, Request, abort, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from werkzeug.wsgi import get_input_stream

##################################
# Import Project packages
##################################
from Role_Manager import form_csrf_token, login_read_only, login_user_no_api, no_cache, validate_form_csrf
from blueprints.dashboard import ITEM_ICON
from lib import ail_audit as audit
from lib import ail_core, submissions
from lib.objects import Datasets, ail_objects

# ============ VARIABLES ============
submit = Blueprint('submit', __name__, template_folder=os.path.join(os.environ['AIL_FLASK'], 'templates/submit'))


# ============ Validators ============
def _set_upload_limits():
    # Allow for multipart headers and UTF-8 form encoding before parsing the form.
    text_form_limit = submissions.TEXT_LIMIT * (3 if request.mimetype == 'application/x-www-form-urlencoded' else 1)
    limit = max(text_form_limit, submissions.FILE_LIMIT) + 65536
    if request.content_length is not None and request.content_length > limit:
        abort(413)
    request.max_form_memory_size = text_form_limit + 65536
    if Request.max_content_length.fset:
        request.max_content_length = limit
    else:  # Flask 2.3 and 3.0 have a read-only max_content_length.
        request.environ['wsgi.input'] = get_input_stream(request.environ, max_content_length=limit)


# ============ FUNCTIONS ============

def _create_submission(owner):
    allowed = {'paste_content', 'csrf_token', 'dataset', 'parent', 'dataset_name', 'archive_password'}
    if set(request.form) - allowed or set(request.files) - {'file'} or any(len(request.form.getlist(field)) > 1 for field in allowed):
        raise ValueError('Unexpected or repeated submission fields.')
    return submissions.submit(owner, request.form.get('paste_content', ''), request.files.getlist('file'),
                              archive_password=request.form.get('archive_password', ''),
                              dataset_id=request.form.get('dataset', ''), parent=request.form.get('parent', ''), name=request.form.get('dataset_name', ''))


def _submission_form(error=None):
    fields = request.form if request.method == 'POST' else request.args
    try:
        target = submissions.destination(current_user.get_user_id(), fields.get('dataset'), fields.get('parent'))
    except ValueError:
        if not error:
            abort(404)
        target = None
    return render_template('submit_items.html', error=error, csrf=form_csrf_token('submit'), target=target,
                           max_uploads=submissions.MAX_UPLOADS, max_entries=submissions.ARCHIVE_MAX_ENTRIES,
                           max_depth=submissions.ARCHIVE_MAX_DEPTH, batch_limit=submissions.FILE_LIMIT,
                           archive_suffixes=submissions.ARCHIVE_SUFFIXES, expanded_limit=submissions.ARCHIVE_MAX_SIZE or submissions.FILE_LIMIT,
                           text_formats=sorted(submissions.TEXT_FORMATS), text_limit=submissions.TEXT_LIMIT,
                           image_limit=submissions.IMAGE_LIMIT, pdf_limit=submissions.PDF_LIMIT)


def _history(all_users=False):
    if all_users and not current_user.is_admin():
        audit.log('authentication', current_user.get_user_id(), 'endpoint', 'access_denied', request.endpoint, data={'required_role': 'admin'})
        abort(403)
    page = max(1, request.args.get('page', 1, type=int))
    rows, more = submissions.history(None if all_users else current_user.get_user_id(), page)
    icons = {kind: ail_objects.get_objs_class(kind)().get_icon() for kind in ('image', 'pdf', 'dataset')}
    icons['text'] = ITEM_ICON
    return render_template('submission_history.html', rows=rows, more=more, page=page, all_users=all_users, icons=icons)


@submit.app_template_filter('submission_time')
def submission_time(timestamp):
    return datetime.fromtimestamp(int(timestamp), timezone.utc).strftime('%Y-%m-%d %H:%M UTC')


# ============= ROUTES ==============

@submit.get('/submit/')
@login_required
@login_user_no_api
@no_cache
def index():
    if 'page' in request.args:
        return redirect(url_for('.my_submissions', page=request.args.get('page', 1, type=int)))
    return _submission_form()


@submit.get('/submit/history')
@login_required
@login_user_no_api
@no_cache
def my_submissions():
    return _history()


@submit.get('/submit/all')
@login_required
@login_user_no_api
@no_cache
def all_submissions():
    return _history(all_users=True)


@submit.post('/submit/submit')
@login_required
@login_user_no_api
def create():
    _set_upload_limits()
    validate_form_csrf('submit')
    try:
        job_id = _create_submission(current_user.get_user_id())
    except ValueError as err:
        return _submission_form(error=str(err)), 400
    return redirect(url_for('.result', job_id=job_id), code=303)


@submit.get('/submit/result/<uuid:job_id>')
@login_required
@login_user_no_api
@no_cache
def result(job_id):
    data = submissions.result(str(job_id), current_user.get_user_id(), current_user.is_admin())
    if data is None:
        abort(404)
    return render_template('submission_result.html', audit_target=('submission', str(job_id)), job=data)


@submit.get('/submit/status')
@login_required
@login_read_only
@no_cache
def status():
    """Poll exactly one private submission or one public dataset."""
    if len(request.args) != 1:
        abort(400)
    kind = next(iter(request.args))
    if kind not in ('submission', 'dataset') or len(request.args.getlist(kind)) != 1:
        abort(400)
    uid = request.args[kind]
    if not ail_core.is_valid_uuid_v4(uid, canonical=True):
        abort(400)
    if kind == 'submission':
        if not current_user.is_in_role('user_no_api'):
            abort(403)
        data = submissions.status(uid, current_user.get_user_id(), current_user.is_admin())
        if data is None:
            abort(404)
        return jsonify(data)

    dataset = Datasets.Dataset(uid)
    if not dataset.exists():
        abort(404)
    activity = submissions.dataset_activity([dataset.id])
    return jsonify(activity.get(dataset.id, {'status': 'Idle'}))
