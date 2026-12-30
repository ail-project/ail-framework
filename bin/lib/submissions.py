"""User submissions, durable receipts and analysis results."""

##################################
# Import External packages
##################################
import fcntl
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pymupdf
from redis.exceptions import ConnectionError as RedisConnectionError, RedisError, TimeoutError as RedisTimeoutError, WatchError
from PIL import Image, UnidentifiedImageError

##################################
# Import Project packages
##################################
from lib import ail_audit as audit
from lib import ail_core, dataset_archives, image_similarity, pdfa
from lib.ConfigLoader import ConfigLoader
from lib.ail_queues import UNTRACKED_MODULES, get_processed_obj, submission_progress_ttl, timeout_queue_obj, update_submission_progress
from lib.objects import Datasets, Images, Items, Ocrs, PDFs, ail_objects
from packages import Date


def _archive_limit(config, key, default):
    value = config.get_config_int('SubmissionWorker', key) if config.has_option('SubmissionWorker', key) else default
    if value < 0 or (not value and default):
        raise ValueError(f'Invalid SubmissionWorker setting: {key}')
    return value


config = ConfigLoader()
db = config.get_db_conn('Kvrocks_DB')
cache = config.get_redis_conn('Redis_Cache')
UPLOAD_DIR = Path(os.environ['AIL_FLASK']) / 'submitted'
TEXT_LIMIT = min(config.get_config_int('SubmissionWorker', 'TEXT_MAX_SIZE'), config.get_config_int('SubmissionWorker', 'FILE_MAX_SIZE'))
FILE_LIMIT = config.get_config_int('SubmissionWorker', 'FILE_MAX_SIZE')
PDF_LIMIT = min(FILE_LIMIT, PDFs.PDF_MAX_SIZE) if PDFs.PDF_MAX_SIZE > 0 else FILE_LIMIT
IMAGE_LIMIT = min(FILE_LIMIT, 5_000_000)
IMAGE_FORMATS = {'.png': 'PNG', '.jpg': 'JPEG', '.jpeg': 'JPEG', '.webp': 'WEBP'}
TEXT_FORMATS = {'.' + ext.strip().lower().lstrip('.') for ext in config.get_config_str('SubmissionWorker', 'FILE_ALLOWED_EXTENSIONS').split(',') if ext.strip()}
ARCHIVE_SUFFIXES = dataset_archives.ARCHIVE_SUFFIXES
TEXT_FORMATS.difference_update(IMAGE_FORMATS, {'.pdf', '.tar.gz', '.tar.gzip'}, ARCHIVE_SUFFIXES)
MAX_UPLOADS = 500
ARCHIVE_MAX_ENTRIES = _archive_limit(config, 'ARCHIVE_MAX_ENTRIES', 10_000)
ARCHIVE_MAX_DEPTH = _archive_limit(config, 'ARCHIVE_MAX_DEPTH', 3)
ARCHIVE_MAX_SIZE = _archive_limit(config, 'ARCHIVE_MAX_SIZE', 0)
ARCHIVE_TIMEOUT = _archive_limit(config, 'ARCHIVE_TIMEOUT', 300)
ARCHIVE_MAX_MEMORY = _archive_limit(config, 'ARCHIVE_MAX_MEMORY', 2_147_483_648)
ARCHIVE_PASSWORD_TTL = 3600
PAGE_SIZE = 25
IMPORT_BATCH = 100
MAX_PENDING_STEPS = 1000
FINDINGS_CACHE_TTL = 5
SIMILARITY_CACHE_TTL = 60
SUMMARY = ('owner', 'created', 'kind', 'name', 'status', 'root')
logger = logging.getLogger(__name__)
config = None


def get_pending_ids():
    return db.smembers('submitted:uuid')


def dataset_activity(dataset_ids, owner=None):
    """Summarize pending imports for visible datasets without exposing private receipts."""
    roots = {f'dataset::{uid}': uid for uid in dataset_ids}
    activity = {}
    fields = ('root', 'status', 'new', 'entries', 'owner') if owner else ('root', 'status')
    pending = list(get_pending_ids())
    with db.pipeline(transaction=False) as pipe:
        for start in range(0, len(pending), 500):
            batch = pending[start:start + 500]
            for job_id in batch:
                pipe.hmget(f'submit:job:{job_id}', fields)
            for job_id, (root, status, *details) in zip(batch, pipe.execute()):
                if status not in ('Queued', 'Analyzing'):
                    continue
                uid = roots.get(root)
                if not uid:
                    if not owner:
                        continue
                    # The submitter can follow the private job before a public dataset exists.
                    new, entries, submitter = details
                    if owner != submitter or not new or entries is not None:
                        continue
                    uid = 'new'
                # Another import may already be running while this one waits.
                if status == 'Analyzing' or uid not in activity:
                    activity[uid] = {'status': status}
                    if uid == 'new':
                        activity[uid]['submission'] = job_id
    return activity


def _file_type(name):
    ext = Path(name).suffix.lower()
    if ext == '.pdf':
        return 'pdf', PDF_LIMIT
    if ext in IMAGE_FORMATS:
        return 'image', IMAGE_LIMIT
    if ext in TEXT_FORMATS:
        return 'text', TEXT_LIMIT
    return None, 0


def classify(text, upload):
    if bool(text.strip()) == bool(upload and upload.filename):
        raise ValueError('Paste text or choose a file.')
    if upload and upload.filename:
        name = Path(upload.filename.replace('\\', '/')).name[:255]
        kind, limit = _file_type(name)
        if not kind:
            raise ValueError('Choose a supported file type or include this file in a dataset.')
        content = upload.stream.read(limit + 1)
    else:
        kind, limit = 'text', TEXT_LIMIT
        content = text.encode('utf-8')
        name = ' '.join(text.split())[:80]
    _validate_content(kind, name, content, limit)
    return kind, name, content


def _validate_content(kind, name, content, limit):
    if not content or len(content) > limit:
        raise ValueError(f'The {kind} input must be between 1 and {limit:,} bytes.')
    if kind == 'text':
        try:
            decoded = content.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise ValueError('Choose a UTF-8 text file.') from None
        if not decoded.strip() or '\x00' in decoded:
            raise ValueError('The file must contain readable UTF-8 text.')
    elif kind == 'image':
        try:
            with Image.open(BytesIO(content)) as image:
                if image.format != IMAGE_FORMATS[Path(name).suffix.lower()] or image.width * image.height > 25_000_000 or getattr(image, 'is_animated', False):
                    raise ValueError('Choose a still image up to 25 megapixels matching its file extension.')
                image.verify()
        except (OSError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError):
            raise ValueError('The uploaded image could not be read.') from None
    elif b'%PDF-' not in content[:1024]:
        raise ValueError('The uploaded file does not have a PDF header.')


def create(owner, text, upload):
    kind, name, content = classify(text, upload)
    job_id = ail_core.generate_uuid()
    record = {'owner': owner, 'created': int(time.time()), 'kind': kind, 'name': name, 'status': 'Queued'}
    if kind != 'text':
        record['digest'] = sha256(content).hexdigest()
        obj = Images.Image(record['digest']) if kind == 'image' else PDFs.PDF(record['digest'])
        if obj.exists():
            record['known'] = 1
            record['root'] = obj.get_global_id()
    UPLOAD_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = UPLOAD_DIR / job_id
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as staged:
        staged.write(content)
    return _enqueue(job_id, record)


# ============ Dataset imports ============

def _stage_uploads(path, uploads, limit):
    """The job file doubles as the worker lock. Only generated UUIDs become disk paths."""
    if not 1 <= len(uploads) <= MAX_UPLOADS:
        raise ValueError(f'Choose between 1 and {MAX_UPLOADS} files.')
    folder = path.with_suffix('.files')
    folder.mkdir(mode=0o700)
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as manifest:
            for upload in uploads:
                name = upload.filename.replace('\\', '/').rsplit('/', 1)[-1]
                if not name or name in ('.', '..') or len(name) > 255 or '\x00' in name:
                    raise ValueError('Choose files with valid names of up to 255 characters.')
                eid = ail_core.generate_uuid()
                digest, size = dataset_archives.copy_file(upload.stream, folder / eid, limit)
                limit -= size
                manifest.write(json.dumps([eid, name, digest]) + '\n')
    except Exception:
        _discard_uploads(path)
        raise


def _discard_uploads(path):
    folder = path.with_suffix('.files')
    if folder.exists():
        shutil.rmtree(folder)
    path.unlink(missing_ok=True)


def _prepare_dataset(manifest, parent, limit, password=''):
    """Pass the password through stdin so it stays out of process arguments."""
    settings = {'parent': parent, 'limit': ARCHIVE_MAX_SIZE or limit, 'depth': ARCHIVE_MAX_DEPTH,
                'entries': ARCHIVE_MAX_ENTRIES, 'memory': ARCHIVE_MAX_MEMORY, 'password': password}
    command = [sys.executable, dataset_archives.__file__, manifest.name]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True) as parser:
        try:
            output, _ = parser.communicate(json.dumps(settings).encode(), timeout=ARCHIVE_TIMEOUT)
        except subprocess.TimeoutExpired:
            # Stop the parser and any 7-Zip children still decoding nested archives.
            os.killpg(parser.pid, signal.SIGKILL)
            raise ValueError('Archive preparation exceeded the time limit.') from None
    if parser.returncode:
        raise ValueError('Archive preparation failed or exceeded its resource limits.')
    response = json.loads(output)
    if 'error' in response:
        raise ValueError(response['error'])
    return response['entries']


def destination(owner, dataset_id, parent):
    """Check user-selected targets both on the form and when accepting the upload."""
    if not dataset_id:
        if parent:
            raise ValueError('Choose a dataset before selecting a parent.')
        return None
    dataset = Datasets.Dataset(dataset_id)
    if not dataset.exists() or not dataset.can_add(owner):
        raise ValueError('This dataset is unavailable.')
    target = {'id': dataset.id, 'name': dataset.get_name(), 'parent': parent, 'path': ''}
    if parent:
        entry = dataset.get_entry(parent)
        if not entry or not (entry.get_meta() or {}).get('name'):
            raise ValueError('This parent is unavailable in the selected dataset.')
        target['path'] = entry.get_path()
    return target


def submit(owner, text, uploads, *, dataset_id='', parent='', name='', archive_password=''):
    uploads = [upload for upload in uploads if upload.filename]
    name = name.strip()
    has_archive = any(upload.filename.lower().endswith(ARCHIVE_SUFFIXES) for upload in uploads)
    if archive_password and not has_archive:
        raise ValueError('Choose an archive or clear the archive password.')
    if any(char in archive_password for char in '\x00\r\n') or len(archive_password) > 1024:
        raise ValueError('Use an archive password of up to 1,024 characters without null bytes or line breaks.')
    if not (dataset_id or parent or name):
        if len(uploads) > 1 or has_archive:
            raise ValueError('Name a public dataset for multiple files or an archive, or add them to an existing dataset.')
        return create(owner, text, uploads[0] if uploads else None)
    if text.strip() or not uploads:
        raise ValueError('Choose one or more files for the dataset and clear any pasted text.')
    if len(name) > 200 or (name and dataset_id):
        raise ValueError('Use one new dataset name of up to 200 characters or an existing dataset.')
    target = destination(owner, dataset_id, parent)
    job_id = ail_core.generate_uuid()
    dataset = Datasets.Dataset(dataset_id or ail_core.generate_uuid())
    record = {'owner': owner, 'created': int(time.time()), 'kind': 'dataset', 'status': 'Queued',
              'root': dataset.get_global_id(), 'name': target['name'] if target else name, 'parent': parent or 'root'}
    if not target:
        record['new'] = 1
    UPLOAD_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    _stage_uploads(UPLOAD_DIR / job_id, uploads, FILE_LIMIT)
    try:
        if archive_password:
            cache.set(f'submit:archive:password:{job_id}', archive_password, ex=ARCHIVE_PASSWORD_TTL)
        return _enqueue(job_id, record, upload_count=len(uploads))
    except Exception:
        _discard_uploads(UPLOAD_DIR / job_id)
        if archive_password:
            cache.delete(f'submit:archive:password:{job_id}')
        raise


def _enqueue(job_id, record, *, upload_count=None):
    owner = record['owner']
    created = record['created']
    with db.pipeline() as pipe:
        pipe.hset(f'submit:job:{job_id}', mapping=record)
        pipe.zadd(f'submit:user:{owner}', {job_id: created})
        pipe.zadd('submit:all', {job_id: created})
        pipe.sadd('submitted:uuid', job_id)
        pipe.execute()

    # One accepted job is one user action. The receipt name can contain pasted text.
    if audit.is_enabled('analyst'):
        data = {'type': record['kind']}
        if record.get('root'):
            data['object_gid'] = record['root']
        if record['kind'] == 'dataset':
            data.update(count=upload_count, new_dataset=bool(record.get('new')))
            if record['parent'] != 'root':
                data['parent_uuid'] = record['parent']
        audit.log('analyst', owner, 'submission', 'create', job_id, data=data)
    return job_id


def delete(job_id):
    """Delete a finished private receipt, preserving dataset imports and AIL objects.

    Return False if the receipt is missing or is not Ready or Failed.
    """
    job_id = str(job_id)
    key = f'submit:job:{job_id}'

    def remove(pipe):
        owner, status = pipe.hmget(key, 'owner', 'status')
        if owner is None or status not in {'Ready', 'Failed'}:
            return False
        pipe.multi()
        pipe.zrem(f'submit:user:{owner}', job_id)
        pipe.zrem('submit:all', job_id)
        pipe.srem('submitted:uuid', job_id)
        pipe.delete(key)
        return True

    return db.transaction(remove, key, value_from_callable=True)


def history(owner, page):
    index = f'submit:user:{owner}' if owner is not None else 'submit:all'
    start, end = ail_core.get_pagination_range(page, PAGE_SIZE)
    ids = db.zrevrange(index, start, end + 1)  # Fetch one extra ID to detect the next page.
    with db.pipeline(transaction=False) as pipe:
        for job_id in ids[:PAGE_SIZE]:
            pipe.hmget(f'submit:job:{job_id}', SUMMARY)
        # A receipt can be deleted after reading the index.
        rows = [dict(zip(SUMMARY, fields), uuid=job_id) for job_id, fields in zip(ids, pipe.execute()) if any(fields)]
    return rows, len(ids) > PAGE_SIZE


def _extracted_object(root):
    if root.type == 'image':
        return Ocrs.Ocr(root.id)
    if root.type == 'pdf':
        item_id = root.get_markdown_id()
        if item_id:
            return Items.Item(item_id)
    return None


def _claim_binary(job_id, job):
    """Serialize analysis of identical uploads and reuse a previous successful result."""
    cache_key = f"submit:analysis:{job['kind']}:{job['digest']}"
    # Workers share the staging directory. Hold this lock only while choosing the analysis owner.
    with (UPLOAD_DIR / '.analysis.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = cache.get(cache_key)
        if previous == job_id:
            return None
        if previous:
            prior = db.hgetall(f'submit:job:{previous}')
            if prior.get('status') in {'Queued', 'Analyzing'}:
                return prior
            if prior.get('status') == 'Ready':
                root = ail_objects.get_obj_from_global_id(prior['root'])
                if root.exists():
                    if root.type == 'image' or prior.get('note'):
                        return prior
                    item = _extracted_object(root)
                    if item and item.exists():
                        return prior
        cache.setex(cache_key, timeout_queue_obj, job_id)
        return None


def _store_file(file_uuid, kind, digest, date, staged):
    if kind == 'text':
        obj = Items.Item(f'submitted/{date[:4]}/{date[4:6]}/{date[6:]}/submitted_{file_uuid}.gz')
        obj.create(staged.read())
        obj.add_tag('infoleak:submission="manual"')
        return obj
    if kind == 'image':
        obj = Images.create(staged.read(), size_limit=IMAGE_LIMIT)
    else:
        obj = PDFs.PDF(digest)
        if not obj.exists():
            obj.create(pdfa.convert_to_pdfa(staged.name, PDF_LIMIT))
    obj.add(date, None)
    return obj


def _analyze(obj, queue, date):
    if obj.type == 'pdf':
        with pymupdf.open(obj.get_filepath()) as document:
            if not any(page.get_text().strip() for page in document):
                return 'No embedded text found.'
        item_id = obj.get_markdown_id()
        if not item_id or not Items.Item(item_id).exists():
            item_id = obj.extract_markdown(date)
        obj = Items.Item(item_id)
    queue.send_message(obj.get_global_id(), 'submitted')


def _dispatch(job_id, job, staged, queue, prior):
    key = f'submit:job:{job_id}'
    date = Date.get_utc_date_from_timestamp(job['created'])
    obj = _store_file(job_id, job['kind'], job.get('digest'), date, staged)
    db.hset(key, 'root', obj.get_global_id())
    if prior and obj.type == 'image':
        update_submission_progress(job_id, 'checked:OcrExtractor', 1)
    note = prior.get('note') if prior else _analyze(obj, queue, date)
    if note:
        db.hset(key, 'note', note)


def _import_file(dataset, row, path, date, queue):
    kind, limit = _file_type(row['name'])
    if not kind or path.stat().st_size > limit:
        return 'unlinked'
    digest = row['sha256']
    with path.open('rb') as staged:
        _validate_content(kind, row['name'], staged.read(1024 if kind == 'pdf' else limit + 1), limit)
        staged.seek(0)
        # Coordinate lookup and publication across workers sharing the staging directory.
        # Lock by a digest prefix to avoid serializing unrelated conversions.
        with (UPLOAD_DIR / f'.content-{digest[:2]}.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if kind == 'text':
                item_id = dataset.get_item_id(digest)
                obj = Items.Item(item_id) if item_id else None
            else:
                obj = Images.Image(digest) if kind == 'image' else PDFs.PDF(digest)
            if obj and obj.exists() and dataset.get_object_count(obj.get_global_id()):
                dataset.complete_entry(row['uuid'], obj=obj)
                return 'reused'
            obj = _store_file(row['uuid'], kind, digest, date, staged)
            dataset.complete_entry(row['uuid'], obj=obj)
    _analyze(obj, queue, date)
    return 'linked'


def _dispatch_dataset(job_id, job, staged, queue):
    """Import one bounded batch per worker pass, keeping one receipt for the submission."""
    key = f'submit:job:{job_id}'
    progress_key = f'submit:progress:{job_id}'
    dataset = ail_objects.get_obj_from_global_id(job['root'])
    folder = Path(staged.name).with_suffix('.files')
    if 'entries' not in job:
        # process() holds the exclusive lock on this submission's staged file.
        password_key = f'submit:archive:password:{job_id}'
        password = cache.get(password_key) or ''
        if password:
            cache.delete(password_key)
        job['entries'] = _prepare_dataset(staged, job['parent'], FILE_LIMIT, password)
        if job.get('new'):
            dataset.create(job['name'], job['owner'])
        dataset.add_submission(job_id, total=job['entries'])
        db.hset(key, 'entries', job['entries'])
    if not dataset.exists():
        raise ValueError('The destination dataset has been removed.')
    if cache.hlen(progress_key) > MAX_PENDING_STEPS:
        progress = cache.hgetall(progress_key)
        if 'updated' not in progress:
            raise ValueError('Submission tracking was interrupted.')
        if _unfinished_modules(job_id, progress):
            if time.time() - float(progress.get('last_activity', progress['updated'])) > timeout_queue_obj:
                raise ValueError('Timed out waiting for the analysis queues.')
            return False

    date = Date.get_utc_date_from_timestamp(job['created'])
    counts = {field: int(job.get(field, 0)) for field in ('processed', 'linked', 'reused', 'unlinked', 'failed')}
    deadline = time.monotonic() + 2
    db.hset(key, 'importing', 1)
    with (folder / 'plan').open('rb') as plan:
        plan.seek(int(job.get('offset', 0)))
        for _ in range(IMPORT_BATCH):
            line = plan.readline()
            if not line:
                if counts['processed'] != int(job['entries']):
                    raise ValueError('The staged dataset inventory is incomplete.')
                break
            row = json.loads(line)
            eid = row['uuid']
            dataset.add_entry(job_id, row['name'], row['type'], row['parent'], sha256=row['sha256'], entry_uuid=eid)
            if row['type'] == 'file':
                try:
                    outcome = _import_file(dataset, row, folder / eid, date, queue)
                except (ValueError, OSError, pymupdf.FileDataError) as err:
                    logger.warning('Submission %s could not process entry %s: %s', job_id, eid, err)
                    reason = str(err) if isinstance(err, ValueError) else 'Unable to analyze this file.'
                    db.hsetnx(key, 'error:File', f"{row['name']} — {reason}")
                    outcome = 'failed'
                counts[outcome] += 1
            if row['type'] != 'directory':
                (folder / eid).unlink()
            counts['processed'] += 1
            if time.monotonic() >= deadline:
                break
        db.hset(key, mapping=dict(counts, offset=plan.tell(), importing=0))
    update_submission_progress(job_id)
    return counts['processed'] == int(job['entries'])


def _finish(job_id, error=None):
    key = f'submit:job:{job_id}'
    while True:
        with db.pipeline() as pipe:
            try:
                # Another dispatcher may have closed the receipt, or a worker
                # may have recorded the final error since our progress snapshot.
                pipe.watch(key)
                job = pipe.hgetall(key)
                if job.get('status') not in {'Queued', 'Analyzing'}:
                    return
                failed = any(field.startswith('error:') for field in job)
                if job['kind'] == 'dataset':
                    dataset = ail_objects.get_obj_from_global_id(job['root'])
                    dataset.finish_submission(job_id, bool(failed or error), job.get('failed', 0))
                pipe.multi()
                if error and (error[0] != 'OCR' or not failed):
                    field, message = error
                    pipe.hsetnx(key, f'error:{field}', message)
                pipe.hset(key, 'status', 'Failed' if failed or error else 'Ready')
                pipe.srem('submitted:uuid', job_id)
                pipe.execute()
                break
            except WatchError:
                continue
    cache.delete(f'submit:progress:{job_id}', f'submit:archive:password:{job_id}')
    _discard_uploads(UPLOAD_DIR / job_id)


def _tracked_work(progress):
    for field, value in progress.items():
        if field.startswith('work:'):
            work = json.loads(value)
            if work[1] not in UNTRACKED_MODULES:
                yield field, work


def _unfinished_modules(job_id, progress):
    pending = set()
    for field, (_, module, state, *worker) in _tracked_work(progress):
        if state == 'Running' and worker:
            try:
                os.kill(worker[-1], 0)  # The PID is also last in older cached steps.
            except ProcessLookupError:
                if cache.hget(f'submit:progress:{job_id}', field) == progress[field]:
                    db.hsetnx(f'submit:job:{job_id}', f'error:{module}', 'The worker stopped during analysis.')
                    update_submission_progress(job_id, remove=field)
                # Include any children sent since this snapshot on the next poll.
            except PermissionError:
                pass  # The worker is alive under another account.
        pending.add(module)
    return pending


def _object_activity(job):
    """Best-effort live activity for known objects after per-submission cache loss."""
    if not job.get('root'):
        return set()
    objects = {job['root']}
    extracted = _extracted_object(ail_objects.get_obj_from_global_id(job['root']))
    if extracted:
        objects.add(extracted.get_global_id())
    active = set()
    for gid in objects:
        steps = get_processed_obj(gid)
        for field, state in (('queues', 'Queued'), ('modules', 'Running')):
            for entry in steps[field]:
                module = entry.rsplit(':', 1)[0]
                if module not in UNTRACKED_MODULES:
                    active.add((gid, module, state))
    return active


def _poll_analysis(job_id, job):
    progress = cache.hgetall(f'submit:progress:{job_id}')
    if 'updated' not in progress:
        # Object queues show remaining work but cannot prove which steps succeeded.
        if time.time() - int(job['created']) < timeout_queue_obj and _object_activity(job):
            return
        _finish(job_id, ('Processing', 'Submission tracking was interrupted. The analysis outcome could not be verified.'))
        return
    error = None
    last_activity = float(progress.get('last_activity', progress['updated']))
    if 'dispatched' not in progress:
        if time.time() - last_activity < timeout_queue_obj:
            return  # The dispatcher may still publish more work.
        error = ('Import', 'Timed out preparing the submission.')
    else:
        work = _unfinished_modules(job_id, progress)
        if work:
            if time.time() - last_activity < timeout_queue_obj:
                return
            error = ('Processing', 'Timed out waiting for ' + ', '.join(sorted(work)))
        elif job['kind'] == 'image' and 'checked:OcrExtractor' not in progress:
            error = ('OCR', 'The OCR module did not process this image.')
    _finish(job_id, error)


def process(job_id, queue):
    """Called by SubmissionWorker independently of the browser."""
    key = f'submit:job:{job_id}'
    path = UPLOAD_DIR / job_id
    try:
        staged = path.open('rb')
    except FileNotFoundError:
        job = db.hgetall(key)
        if not job:
            return False  # A pending legacy import
        if job['status'] == 'Analyzing':
            _poll_analysis(job_id, job)
        elif job['status'] == 'Queued':
            _finish(job_id, ('Import', 'The staged upload is unavailable.'))
        return True
    with staged:
        try:
            fcntl.flock(staged, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        job = db.hgetall(key)
        if not job:
            return False
        if not path.exists() or job['status'] in {'Ready', 'Failed'}:
            return True
        progress_key = f'submit:progress:{job_id}'
        prior = None
        if job['status'] == 'Analyzing':
            initialized, dispatched = cache.hmget(progress_key, 'updated', 'dispatched')
            if initialized and dispatched:
                _discard_uploads(path)
                return True
            if not initialized or job.get('importing') != '0':
                # Only a checkpoint between dataset batches is safe to resume.
                db.hset(key, 'error:Import', 'Import was interrupted. Submit the input again to retry.')
                update_submission_progress(job_id, 'dispatched', 1)
                _discard_uploads(path)
                return True
        else:
            prior = _claim_binary(job_id, job) if job.get('digest') else None
            if prior and prior['status'] != 'Ready':
                return True
            cache.hset(progress_key, 'updated', time.time())
            cache.expire(progress_key, submission_progress_ttl)
            db.hset(key, 'status', 'Analyzing')
        queue.submission_id = job_id
        try:
            if job['kind'] == 'dataset':
                if not _dispatch_dataset(job_id, job, staged, queue):
                    return True
            else:
                _dispatch(job_id, job, staged, queue, prior)
        except Exception as err:
            logger.exception('Unable to prepare submission %s', job_id)
            db.hset(key, 'error:Import', str(err) if isinstance(err, ValueError) else 'Unable to analyze the uploaded content.')
        finally:
            queue.submission_id = None
        update_submission_progress(job_id, 'dispatched', 1)
        _discard_uploads(path)
    return True


def _similar_image_ids(obj):
    radius = image_similarity.PHASH_HAMMING_DISTANCE
    key = f'submit:similar:{obj.id}:{radius}'
    try:
        cached = cache.get(key)
    except RedisError:
        cached = None
    if cached is not None:
        return json.loads(cached)

    phash = image_similarity.get_fingerprint(obj.id, image_similarity.PHASH)
    if not phash:
        with Image.open(obj.get_filepath()) as image:
            phash = image_similarity.calculate_phash(image)
    matches = [image_id for image_id in image_similarity.search_phash(phash, radius) if image_id != obj.id]
    try:
        cache.setex(key, SIMILARITY_CACHE_TTL, json.dumps(matches))
    except RedisError:
        pass  # The search results are still available to this request.
    return matches


def _object_findings(obj, live):
    root = obj.get_global_id()
    key = f'submit:findings:{root}'
    if live:
        try:
            cached = cache.get(key)
        except RedisError:
            cached = None
        if cached is not None:
            return json.loads(cached)

    root_exists = obj.exists()
    sources = [obj] if root_exists else []
    related = set()
    tags = set()
    extracted = _extracted_object(obj)
    if extracted and extracted.exists():
        sources.append(extracted)
        related.add(extracted.get_global_id())
    for source in sources:
        tags.update(source.get_tags())
        related.update(source.get_childrens())
        for kind, members in source.get_correlations().items():
            related.update(f'{kind}:{member}' for member in members)
    text = ''
    if sources and sources[-1].type in {'item', 'ocr'}:
        text = (sources[-1].get_content() or '')[:4000]
    findings = {'tags': sorted(tags), 'related': sorted(related - {root}), 'text': text,
                'root_exists': root_exists, 'has_ocr': bool(sources and sources[-1].type == 'ocr')}
    if live:
        try:
            cache.setex(key, FINDINGS_CACHE_TTL, json.dumps(findings))
        except RedisError:
            pass  # The current request can still use the findings.
    return findings


def _receipt(job_id, owner, is_admin):
    job = db.hgetall(f'submit:job:{job_id}')
    if job and (is_admin or (owner and job.get('owner') == owner)):
        return job


def _progress(job_id, job):
    """Only live progress belongs in the status response. Findings are loaded by result()."""
    data = {'status': job['status'], 'activity': [], 'errors': [f'{key[6:]}: {value}' for key, value in job.items() if key.startswith('error:')]}
    is_dataset = job['kind'] == 'dataset'
    if job['status'] == 'Queued':
        data['message'] = 'Waiting for the submission worker.'
    if is_dataset:
        dataset = ail_objects.get_obj_from_global_id(job['root'])
        counts = {field: int(job.get(field, 0)) for field in ('entries', 'processed', 'linked', 'reused', 'unlinked', 'failed')}
        data['counts'] = counts
        if dataset.exists():
            data['dataset_id'] = dataset.id
        if job['status'] == 'Analyzing':
            if not counts['entries']:
                data['message'] = 'Checking the files and archive structure.'
            elif counts['processed'] < counts['entries']:
                data['message'] = 'Importing files into the dataset.'
            else:
                data['message'] = 'Waiting for analysis to finish.'
    else:
        data['note'] = job.get('note')

    if job['status'] != 'Analyzing':
        return data
    try:
        progress = cache.hgetall(f'submit:progress:{job_id}')
    except (RedisConnectionError, RedisTimeoutError):
        progress = {}
    if 'updated' in progress:
        data['activity_scope'] = 'submission'
        data['activity'] = sorted({tuple(work[:3]) for _, work in _tracked_work(progress)})
        if not is_dataset and not data['activity']:
            converting = job['kind'] == 'pdf' and not job.get('root') and not data['errors']
            data['message'] = 'Converting the upload to PDF/A.' if converting else 'Processing the submission.'
    elif not is_dataset:
        # A dataset may contain files from other submissions. Only show work tracked for this import.
        data['activity_scope'] = 'object'
        data['message'] = 'Submission tracking is unavailable. Showing any activity visible for the linked objects.'
        try:
            data['activity'] = sorted(_object_activity(job))
        except (RedisConnectionError, RedisTimeoutError):
            pass  # The receipt and its results are still available.
    return data


def status(job_id, owner, is_admin):
    job = _receipt(job_id, owner, is_admin)
    if not job:
        return None
    data = _progress(job_id, job)
    if job['kind'] != 'dataset' and job.get('root') and job['status'] == 'Analyzing':
        data['root_url'] = ail_objects.get_obj_from_global_id(job['root']).get_link(flask_context=True)
    return data


def result(job_id, owner, is_admin):
    job = _receipt(job_id, owner, is_admin)
    if not job:
        return None
    data = _progress(job_id, job)
    data.update({field: job.get(field) for field in SUMMARY})
    data.update(uuid=job_id, tags=[], objects=[], similar=None, text='', known=bool(job.get('known')))
    if job['kind'] == 'dataset':
        data['target_id'] = job['root'].removeprefix('dataset::')
        return data
    root = job.get('root')
    if not root:
        return data
    obj = ail_objects.get_obj_from_global_id(root)
    findings = _object_findings(obj, live=job['status'] in {'Queued', 'Analyzing'})
    if findings['root_exists']:
        data['root_url'] = obj.get_link(flask_context=True)
        if obj.type == 'image' and data['status'] == 'Ready' and not findings['has_ocr']:
            data['note'] = 'No text detected in the image.'
    else:
        data['note'] = 'The original object is no longer available.'
    data['tags'] = findings['tags']
    data['text'] = findings['text']
    for gid in findings['related']:
        linked = ail_objects.get_obj_from_global_id(gid)
        data['objects'].append({'type': linked.type, 'id': linked.id, 'url': linked.get_link(flask_context=True)})
    if obj.type == 'image' and data.get('root_url') and job['status'] in {'Ready', 'Failed'}:
        try:
            matches = _similar_image_ids(obj)
        except (OSError, ValueError, RedisError, Image.DecompressionBombError):
            logger.exception('Image similarity lookup failed for submission %s', job_id)
            data['errors'].append('Similar images are temporarily unavailable.')
        else:
            data['similar'] = [{'id': image_id, 'url': Images.Image(image_id).get_link(flask_context=True)} for image_id in matches]
    return data
