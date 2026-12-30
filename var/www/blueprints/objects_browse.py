"""Browse dated objects that have no subtype."""

from datetime import date, timedelta
from hashlib import sha256

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

# Import Role_Manager
from Role_Manager import form_csrf_token, login_read_only, no_cache, validate_form_csrf

##################################
# Import Project packages
##################################
from blueprints.dashboard import ITEM_ICON, OBJECT_DIRECTORY_GROUPS
from lib import Investigations, Tag, submissions
from lib import ail_audit as audit
from lib.objects import ail_objects
from lib.objects.Datasets import INVENTORY_TYPES
from packages import Date


# ============ BLUEPRINT ============
objects_browse = Blueprint('objects_browse', __name__)

# ============ VARIABLES ============
DATASET_PAGE_SIZE = 50
BROWSE_ITEMS = {
    'mail': ('email address', 'email addresses'),
    'author': ('author', 'authors'),
    'file-name': ('file name', 'file names'),
    'pdf': ('PDF', 'PDFs'),
    'image': ('image', 'images'),
    'ocr': ('OCR text', 'OCR texts'),
    'qrcode': ('QR code', 'QR codes'),
    'barcode': ('barcode', 'barcodes'),
    'ip': ('IP address', 'IP addresses'),
    'title': ('page title', 'page titles'),
    'favicon': ('favicon', 'favicons'),
    'cookie-name': ('cookie name', 'cookie names'),
    'dom-hash': ('DOM hash', 'DOM hashes'),
    'etag': ('ETag', 'ETags'),
    'hhhash': ('HHHash', 'HHHashes'),
    'gtracker': ('Google tracking ID', 'Google tracking IDs'),
    'cve': ('CVE', 'CVEs'),
    'ssh-key': ('SSH key', 'SSH keys'),
}
BROWSE_DIRECTORY = {
    obj_type: (name, description)
    for _, _, _, _, entries in OBJECT_DIRECTORY_GROUPS
    for obj_type, name, _, description in entries
    if obj_type in BROWSE_ITEMS
}
CONTENT_LABELS = {'author', 'barcode', 'cookie-name', 'etag', 'hhhash', 'mail', 'qrcode', 'title'}
DOMAIN_COUNTS = {'cookie-name', 'dom-hash', 'etag', 'gtracker', 'hhhash', 'ssh-key'}
ADVANCED_SEARCH_ENDPOINTS = {
    'mail': 'objects_mail.objects_mail_search',
    'gtracker': 'objects_gtracker.objects_gtracker_search',
}
BROWSE_SERIES = {'all': {'color': '#527bc4'}}
DEFAULT_SORT = 'last_seen:desc'
SORT_ORDERS = {f'{field}:{direction}' for field in ('name', 'last_seen', 'first_seen', 'sightings') for direction in ('asc', 'desc')}


# ============ FUNCTIONS ============
def _date_range(first, last):
    dates = Date.sanitise_date_range(first, last)
    return Date.convert_date_str_to_datetime(dates['date_from']), Date.convert_date_str_to_datetime(dates['date_to'])


def _request_dates():
    first = request.args.get('from') or request.args.get('date_from')
    last = request.args.get('to') or request.args.get('date_to')
    if not first and not last:
        today = date.today()
        return today - timedelta(days=6), today
    return _date_range(first, last)


def _collection(obj_type):
    if obj_type not in BROWSE_DIRECTORY:
        abort(404)
    return ail_objects.get_objs_class(obj_type)()


def _activity(collection, start, end):
    days = (end - start).days + 1
    interval = (days + 59) // 60
    buckets = []
    for offset in range(0, days, interval):
        first = start + timedelta(days=offset)
        last = start + timedelta(days=min(offset + interval, days) - 1)
        count = sum(collection.get_nb_by_date(day) for day in Date.get_daterange(first.strftime('%Y%m%d'), last.strftime('%Y%m%d')))
        buckets.append({'from': first.isoformat(), 'to': last.isoformat(), 'counts': {'all': count}})
    return {'interval': interval, 'buckets': buckets}


def browse_objects(obj_type):
    collection = _collection(obj_type)
    start, end = _request_dates()
    selection = None
    if request.args.get('day'):
        selected_start, selected_end = _date_range(request.args.get('day'), request.args.get('through'))
        if start <= selected_start <= selected_end <= end:
            selection = [selected_start.isoformat(), selected_end.isoformat()]
    sort = request.args.get('sort')
    state = {
        'from': start.isoformat(),
        'to': end.isoformat(),
        'today': date.today().isoformat(),
        'subtype': '',
        'selection': selection,
        'show_objects': bool(selection or request.args.get('show_objects') not in (None, '', '0', 'false', 'False')),
        'sort': sort if sort in SORT_ORDERS else DEFAULT_SORT,
    }
    name, description = BROWSE_DIRECTORY[obj_type]
    item, plural = BROWSE_ITEMS[obj_type]
    counts = ('Domains', 'domains') if obj_type in DOMAIN_COUNTS else ('Total sightings', 'sightings')
    if obj_type == 'author':
        counts = ('PDFs', 'PDFs')
    elif obj_type == 'ip':
        counts = ('SSH keys', 'SSH keys')
    labels = {'title': name, 'name': name, 'description': description, 'item': item, 'plural': plural,
              'count': counts[0], 'count_unit': counts[1]}
    urls = {key: url_for(f'objects_browse.{key}', obj_type=obj_type) for key in ('activity', 'results', 'details')}
    if obj_type == 'cookie-name':
        urls['lookup'] = url_for('objects_browse.cookie_lookup')
    elif obj_type == 'cve':
        urls['search'] = url_for('objects_cve.objects_cve_search')
    elif obj_type in {'file-name', 'title'}:
        urls['advanced_search'] = url_for('search_b.search_dashboard')
    elif obj_type in ADVANCED_SEARCH_ENDPOINTS and current_user.is_in_role('user'):
        urls['advanced_search'] = url_for(ADVANCED_SEARCH_ENDPOINTS[obj_type])
    return render_template('objects/subtype_dashboard.html', grouped=False, state=state, subtypes=BROWSE_SERIES, labels=labels,
                           icon=collection.get_icon(), activity=_activity(collection, start, end), urls=urls, obj_type=obj_type)


def _dataset_or_404(dataset_id, *, allow_deleting=False):
    obj = ail_objects.get_object('dataset', '', str(dataset_id))
    if not obj.exists() and not (allow_deleting and obj.is_deleting()):
        abort(404)
    return obj


def _inventory_navigation():
    filters = {field: request.args.get(field, '').strip() for field in ('q', 'kind', 'duplicates')}
    if filters['kind'] and filters['kind'] not in INVENTORY_TYPES:
        abort(400)
    if filters['duplicates'] not in ('', '1'):
        abort(400)
    filters = {key: value for key, value in filters.items() if value}
    cursors = {key: request.args[key] for key in ('after', 'before') if request.args.get(key)}
    if cursors and (not filters or len(cursors) > 1):
        abort(400)
    if filters:
        return filters, cursors
    return {}, {'page': max(1, request.args.get('page', 1, type=int))}


def _check_dataset_form(permission, fields):
    if not current_user.is_in_role('user_no_api') or not permission(current_user.get_user_id()):
        abort(403)
    if request.method == 'POST':
        validate_form_csrf('dataset')
        if request.files or set(request.form) != (fields | {'csrf_token'}) or any(len(request.form.getlist(k)) != 1 for k in fields):
            abort(400)


# ============= ROUTES ==============
@objects_browse.get('/objects/datasets', strict_slashes=False)
@login_required
@login_read_only
@no_cache
def datasets():
    collection = ail_objects.get_objs_class('dataset')()
    page = max(1, request.args.get('page', 1, type=int))
    ids = collection.get_ids(page, DATASET_PAGE_SIZE)
    owner = current_user.get_user_id() if current_user.is_in_role('user_no_api') else None
    activity = submissions.dataset_activity(ids, owner)
    rows = [collection.obj_class(uid).get_meta(options={'tags', 'stats'}) for uid in ids]
    return render_template('objects/dataset/list.html', rows=rows, icon=collection.get_icon(), activity=activity,
                           page=page, more=collection.get_nb() > page * DATASET_PAGE_SIZE)


@objects_browse.get('/objects/dataset/<uuid:dataset_id>', strict_slashes=False)
@login_required
@login_read_only
@no_cache
def dataset(dataset_id):
    obj = _dataset_or_404(dataset_id)
    parent = request.args.get('parent') or None
    submission = request.args.get('submission') or None
    history = request.args.get('view') == 'submissions'
    filters, position = _inventory_navigation()
    if (parent and filters) or (history and (parent or submission or filters)):
        abort(400)
    meta = obj.get_meta(options={'stats'} if history else {'tags', 'stats'})
    if history:
        page = position['page']
        rows = obj.get_submissions(page, 25)
        return render_template('objects/dataset/submissions.html', audit_target=('object', obj.get_global_id()),
                               meta=meta, rows=rows, page=page, more=meta['stats']['submissions'] > page * 25)
    activity = submissions.dataset_activity([obj.id])
    previous_url = next_url = None
    try:
        entry = obj.get_entry(parent) if parent else None
        breadcrumbs = entry.get_breadcrumbs(submission=submission) if entry else []
        if parent and not breadcrumbs:
            abort(404)
        if filters:
            rows, previous, more = obj.search_inventory(query=filters.get('q', ''), kind=filters.get('kind', ''), duplicates='duplicates' in filters,
                                                         submission=submission, nb=DATASET_PAGE_SIZE, **position)
            if not rows and position:
                return redirect(url_for('.dataset', dataset_id=obj.id, submission=submission, **filters))
            if previous:
                previous_url = url_for('.dataset', dataset_id=obj.id, submission=submission, before=rows[0]['uuid'], **filters)
            if more:
                next_url = url_for('.dataset', dataset_id=obj.id, submission=submission, after=rows[-1]['uuid'], **filters)
            total = None if previous or more else len(rows)
        else:
            page = position['page']
            rows, total = obj.get_inventory(parent, submission, page, DATASET_PAGE_SIZE)
            last_page = max(1, (total + DATASET_PAGE_SIZE - 1) // DATASET_PAGE_SIZE)
            if page > last_page:
                return redirect(url_for('.dataset', dataset_id=obj.id, parent=parent, submission=submission, page=last_page))
            if page > 1:
                previous_url = url_for('.dataset', dataset_id=obj.id, parent=parent, submission=submission, page=page - 1)
            if page < last_page:
                next_url = url_for('.dataset', dataset_id=obj.id, parent=parent, submission=submission, page=page + 1)
    except ValueError:
        abort(404)
    icons = {'item': ITEM_ICON}
    for row in rows:
        if row.get('object'):
            linked = ail_objects.get_obj_from_global_id(row['object'])
            if linked.type not in icons:
                icons[linked.type] = ail_objects.get_objs_class(linked.type)().get_icon()
            row.update(link=linked.get_link(flask_context=True), kind=linked.type, icon=icons[linked.type])
    user_id = current_user.get_user_id() if current_user.is_in_role('user_no_api') else None
    can_edit = obj.can_edit(user_id)
    meta['investigations'] = Investigations.get_obj_investigations_meta(obj.id, obj.type, current_user.get_org())
    modal_add_tags = Tag.get_modal_add_tags(obj.id, 'dataset') if can_edit else None
    if filters.get('q') and not position:
        audit.search(current_user.get_user_id(), 'dataset', filters['q'], count=total, object_gid=obj.get_global_id(),
                     filters={key: value for key, value in filters.items() if key != 'q'})
    return render_template('objects/dataset/inventory.html', audit_target=('object', obj.get_global_id()),
                           meta=meta, activity=activity, rows=rows, total=total, previous_url=previous_url, next_url=next_url,
                           breadcrumbs=breadcrumbs, filters=filters, types=INVENTORY_TYPES, position={**filters, **position}, modal_add_tags=modal_add_tags,
                           entry=entry, submission=submission, can_add=obj.can_add(user_id), can_edit=can_edit, can_remove=obj.can_remove(user_id))


@objects_browse.get('/objects/datasets/<uuid:dataset_id>/finding-counts')
@login_required
@login_read_only
def dataset_finding_counts(dataset_id):
    return jsonify(_dataset_or_404(dataset_id).get_finding_counts())


@objects_browse.route('/objects/datasets/<uuid:dataset_id>/edit', methods=['GET', 'POST'])
@login_required
@no_cache
def edit_dataset(dataset_id):
    obj = _dataset_or_404(dataset_id)
    _check_dataset_form(obj.can_edit, {'name', 'description'})
    error = None
    if request.method == 'POST':
        try:
            with audit.change('analyst', current_user.get_user_id(), 'object', 'edit', obj.get_global_id(), obj.get_audit_state):
                obj.edit(request.form['name'], request.form['description'].strip())
        except ValueError as err:
            error = str(err)
        else:
            flash('Dataset updated.', 'dataset-success')
            return redirect(url_for('.dataset', dataset_id=obj.id), code=303)
    return render_template('objects/dataset/edit.html', audit_target=('object', obj.get_global_id()), meta=obj.get_meta(), csrf=form_csrf_token('dataset'), error=error,
                           can_delete=obj.can_delete(current_user.get_user_id())), 400 if error else 200


@objects_browse.route('/objects/datasets/<uuid:dataset_id>/entries/<uuid:entry_id>/remove', methods=['GET', 'POST'])
@login_required
@no_cache
def remove_dataset_entry(dataset_id, entry_id):
    obj = _dataset_or_404(dataset_id)
    _check_dataset_form(obj.can_remove, {'confirm'})
    entry = obj.get_entry(str(entry_id))
    fields = entry.get_meta() if entry else None
    if not fields or not fields['name']:
        abort(404)
    submission = request.args.get('submission') or None
    filters, position = _inventory_navigation()
    try:
        if submission and not obj.has_submission_entry(submission, entry.uuid):
            abort(404)
    except ValueError:
        abort(404)
    parent = fields['parent'] if not filters and fields['parent'] != 'root' else None
    if parent and submission and not obj.has_submission_entry(submission, parent):
        parent = None
    back = url_for('.dataset', dataset_id=obj.id, parent=parent, submission=submission, **filters, **position)
    if request.method == 'POST':
        if request.form['confirm'] != entry.uuid:
            abort(400)
        if not obj.remove_entry(entry.uuid):
            abort(404)
        audit.log('analyst', current_user.get_user_id(), 'object', 'remove_entry', obj.get_global_id(), data={'entry_uuid': entry.uuid})
        flash('Entry removed.', 'dataset-success')
        if parent and not obj.get_entry(parent):
            # The last child of a removed ancestor also clears its placeholder.
            back = url_for('.dataset', dataset_id=obj.id, submission=submission)
        return redirect(back, code=303)
    return render_template('objects/dataset/confirm.html', audit_target=('object', obj.get_global_id()),
                           meta=obj.get_meta(), entry=entry, cancel=back, csrf=form_csrf_token('dataset'))


@objects_browse.route('/objects/datasets/<uuid:dataset_id>/delete', methods=['GET', 'POST'])
@login_required
@no_cache
def delete_dataset(dataset_id):
    obj = _dataset_or_404(dataset_id, allow_deleting=True)
    _check_dataset_form(obj.can_delete, {'confirm'})
    if request.method == 'POST':
        if request.form['confirm'] != obj.id:
            abort(400)
        if not obj.delete():
            abort(404)
        audit.log('administration', current_user.get_user_id(), 'object', 'delete', obj.get_global_id())
        flash('Dataset deleted.', 'dataset-success')
        return redirect(url_for('.datasets'), code=303)
    deleting = obj.is_deleting()
    cancel = url_for('.datasets') if deleting else url_for('.edit_dataset', dataset_id=obj.id)
    return render_template('objects/dataset/confirm.html', audit_target=('object', obj.get_global_id()),
                           meta=obj.get_meta(options={'stats'}), entry=None, deleting=deleting,
                           cancel=cancel, csrf=form_csrf_token('dataset'))


@objects_browse.route('/objects/authors', defaults={'obj_type': 'author'})
@objects_browse.route('/objects/barcodes', defaults={'obj_type': 'barcode'})
@objects_browse.route('/objects/cookie-names', defaults={'obj_type': 'cookie-name'})
@objects_browse.route('/objects/dom-hashs', defaults={'obj_type': 'dom-hash'})
@objects_browse.route('/objects/etags', defaults={'obj_type': 'etag'})
@objects_browse.route('/objects/file-names', defaults={'obj_type': 'file-name'})
@objects_browse.route('/objects/hhhashs', defaults={'obj_type': 'hhhash'})
@objects_browse.route('/objects/ips', defaults={'obj_type': 'ip'})
@objects_browse.route('/objects/qrcodes', defaults={'obj_type': 'qrcode'})
@objects_browse.route('/objects/ssh_keys', defaults={'obj_type': 'ssh-key'})
@objects_browse.route('/objects/titles', defaults={'obj_type': 'title'})
@login_required
@login_read_only
def browse(obj_type):
    return browse_objects(obj_type)


@objects_browse.route('/objects/browse/<obj_type>/activity')
@login_required
@login_read_only
def activity(obj_type):
    collection = _collection(obj_type)
    start, end = _request_dates()
    return jsonify(_activity(collection, start, end))


@objects_browse.route('/objects/browse/<obj_type>/results')
@login_required
@login_read_only
def results(obj_type):
    collection = _collection(obj_type)
    start, end = _request_dates()
    rows = []
    for obj_id in sorted(collection.get_by_daterange(start.strftime('%Y%m%d'), end.strftime('%Y%m%d'))):
        obj = collection.obj_class(obj_id)
        display = obj.get_content() if obj_type in CONTENT_LABELS else obj_id
        row = {'id': obj_id, 'display': display or obj_id, 'url': obj.get_link(flask_context=True),
               'first_seen': obj.get_first_seen(), 'last_seen': obj.get_last_seen(), 'sightings': obj.get_nb_seen()}
        if obj_type == 'favicon':
            row['image'] = url_for('objects_favicon.favicon', filename=obj_id)
        rows.append(row)
    return jsonify(results=rows, total=len(rows))


@objects_browse.route('/objects/browse/<obj_type>/details')
@login_required
@login_read_only
def details(obj_type):
    collection = _collection(obj_type)
    obj_id = request.args.get('id')
    if not obj_id:
        return jsonify(error='Choose an object to view its activity.'), 400
    obj = collection.obj_class(obj_id)
    if not obj.exists():
        return jsonify(error='This object could not be found.'), 404
    return jsonify(today=date.today().isoformat(), sightings=obj.get_sparkline())


@objects_browse.route('/objects/browse/cookie-name/lookup', methods=['POST'])
@login_required
@login_read_only
def cookie_lookup():
    name = request.form.get('id', '')
    if not name:
        return jsonify(error='Enter a full cookie name.'), 400
    obj = _collection('cookie-name').obj_class(sha256(name.encode()).hexdigest())
    if not obj.exists():
        return jsonify(error='No cookie name matched exactly.'), 404
    audit.search(current_user.get_user_id(), 'cookie-name', name, count=1)
    return jsonify(url=obj.get_link(flask_context=True))
