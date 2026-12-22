"""Build the private inventory plan. No archive member name is used as a disk path."""

##################################
# Import External packages
##################################
import gzip
import hashlib
import io
import json
import os
import re
import resource
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import uuid
import zipfile
from contextlib import contextmanager, suppress
from pathlib import Path

ARCHIVE_SUFFIXES = ('.zip', '.tar', '.tgz', '.gz', '.gzip', '.7z')
CHUNK = 128 * 1024
MAX_DIRECTORY_BYTES = 4 * 1024 * 1024
ZIP_AES = 99

# zipfile defines the method constants even when an optional codec is missing.
NATIVE_ZIP_METHODS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
if zipfile.bz2 is not None:
    NATIVE_ZIP_METHODS.add(zipfile.ZIP_BZIP2)
if zipfile.lzma is not None:
    NATIVE_ZIP_METHODS.add(zipfile.ZIP_LZMA)
if getattr(zipfile, 'zstd', None) is not None:
    NATIVE_ZIP_METHODS.add(zipfile.ZIP_ZSTANDARD)

SIZE_ERROR = 'The upload or its expanded archive contents exceed the submission size limit.'
PASSWORD_ERROR = 'The archive is encrypted. Check the archive password and submit again.'
ARCHIVE_ERROR = 'The archive is damaged or uses an unsupported format.'
LINK_ERROR = 'Archive links and special files are not supported.'


class ArchiveError(ValueError):
    """Only these controlled messages may be returned to a submission receipt."""


def copy_file(source, target, remaining):
    digest = hashlib.sha256()
    size = 0
    with target.open('xb') as output:
        while chunk := source.read(min(CHUNK, remaining - size + 1)):
            size += len(chunk)
            if size > remaining:
                raise ArchiveError(SIZE_ERROR)
            output.write(chunk)
            digest.update(chunk)
    return digest.hexdigest(), size


def _parts(path):
    """Validate an archive member's relative path and split it into dataset entry names.

    For example, 'docs/report.pdf' becomes ['docs', 'report.pdf']. The importer
    uses these names to build the dataset hierarchy. Files on disk use UUIDs.
    """
    if '\x00' in path or '\\' in path or re.match(r'^[A-Za-z]:', path) or len(path) > 4096:
        raise ArchiveError('The archive contains an unsafe path.')
    # TAR can return surrogate-escaped bytes that cannot be published to Kvrocks.
    path.encode('utf-8')
    # A trailing slash marks a directory. Reject empty, '.' or '..' components
    # elsewhere so each name maps unambiguously to one level of the hierarchy.
    parts = path.removesuffix('/').split('/')
    if len(parts) > 32 or any(part in ('', '.', '..') or len(part) > 255 for part in parts):
        raise ArchiveError('The archive contains an unsafe or excessively deep path.')
    return parts


class _ZipReader(io.BufferedReader):
    # Bound the central directory allocation, including ZIP64 and forged entry counts.
    def read(self, size=-1):
        if size < 0:
            size = os.fstat(self.fileno()).st_size - self.tell()
        if size > MAX_DIRECTORY_BYTES:
            raise ArchiveError('The ZIP directory is too large.')
        return super().read(size)


def _validate_zip_aes(member):
    # WinZip AES puts the actual compression method in extra field 0x9901.
    offset = 0
    while offset + 4 <= len(member.extra):
        tag, length = struct.unpack_from('<HH', member.extra, offset)
        offset += 4
        if tag == 0x9901:
            if length != 7 or offset + length > len(member.extra):
                break
            version, vendor, strength, method = struct.unpack_from('<H2sBH', member.extra, offset)
            if version in (1, 2) and vendor == b'AE' and strength in (1, 2, 3) and member.flag_bits & 1 and method != ZIP_AES:
                return
            break
        offset += length
    raise ArchiveError('Invalid AES ZIP metadata.')


def _zip_members(path, inventory):
    with _ZipReader(path.open('rb', buffering=0)) as source, zipfile.ZipFile(source) as archive:
        members = archive.infolist()
        if len(members) > inventory.max_entries - inventory.members:
            raise ArchiveError('The archive contains too many members.')
        if sum(member.file_size for member in members) > inventory.remaining:
            raise ArchiveError(SIZE_ERROR)
        for member in members:
            mode = stat.S_IFMT(member.external_attr >> 16)
            if member.external_attr & 0x400 or (mode and mode != (stat.S_IFDIR if member.is_dir() else stat.S_IFREG)):
                raise ArchiveError(LINK_ERROR)
            if member.compress_type == ZIP_AES:
                _validate_zip_aes(member)
            if member.flag_bits & 1 and not inventory.password:
                raise ArchiveError(PASSWORD_ERROR)
        # A single ordered stream preserves duplicate names in mixed ZIPs.
        if any(member.compress_type not in NATIVE_ZIP_METHODS for member in members):
            yield from _seven_members(path, inventory, members)
            return
        if inventory.password:
            archive.setpassword(inventory.password.encode())
        for member in members:
            parts = _parts(member.orig_filename)
            if member.is_dir():
                yield parts, 0, None
                continue
            try:
                with archive.open(member) as stream:
                    yield parts, member.file_size, stream
            except NotImplementedError:
                raise ArchiveError('Unsupported ZIP encryption or compression method.') from None
            except RuntimeError:
                raise ArchiveError(PASSWORD_ERROR) from None


class _TarReader:
    """Bound decompressed TAR padding and extended headers as well as payloads."""

    def __init__(self, source, remaining):
        self.source = source
        self.remaining = remaining

    def read(self, size):
        data = self.source.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ArchiveError(SIZE_ERROR)
        return data


def _tar_members(path, compressed, budget):
    with (gzip.open(path, 'rb') if compressed else path.open('rb')) as source:
        reader = _TarReader(source, budget)
        with tarfile.open(fileobj=reader, mode='r|') as archive:
            for member in archive:
                if not (member.isdir() or member.isreg()) or member.issparse():
                    raise ArchiveError(LINK_ERROR)
                # GNU tar commonly starts a tree with the directory "./".
                name = member.name.removeprefix('./')
                if member.isdir() and member.name in ('.', './'):
                    continue
                parts = _parts(name)
                if member.isdir():
                    yield parts, 0, None
                else:
                    with archive.extractfile(member) as stream:
                        yield parts, member.size, stream
        # The TAR end marker can precede the gzip trailer. Check its CRC too.
        while reader.read(CHUNK):
            pass


@contextmanager
def _seven_process(path, fmt, password, *args):
    """Only pass the generated staging path to 7-Zip. Its diagnostics may contain private names."""
    executable = shutil.which('7z') or shutil.which('7zz')
    if not executable:
        raise ArchiveError('Install 7-Zip on the submission worker to read this archive.')
    command = [executable, *args, f'-t{fmt}', '-sccUTF-8', '-bsp0', '-bse0', '-mmt=1', '--', str(path)]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            # 7-Zip prompts on stdin when necessary. Close it even for unencrypted archives.
            with suppress(BrokenPipeError), process.stdin:
                if password:
                    process.stdin.write(password.encode() + b'\n')
            yield process
        finally:
            # A limit or nested archive error may leave the writer blocked on stdout.
            if process.poll() is None:
                process.kill()


def _seven_listing(path, fmt, password):
    with _seven_process(path, fmt, password, 'l', '-slt', '-ba') as process:
        listing = process.stdout.read(MAX_DIRECTORY_BYTES + 1)
        if len(listing) > MAX_DIRECTORY_BYTES:
            raise ArchiveError('The 7-Zip directory is too large.')
        status = process.wait()
        # Encrypted 7z headers prompt before even the first listing record.
        if listing.startswith(b'\nEnter password'):
            if not password or status:
                raise ArchiveError(PASSWORD_ERROR)
            listing = listing.split(b'\n', 2)[-1]
        if status:
            raise ArchiveError(ARCHIVE_ERROR)
    for record in listing.decode('utf-8').split('\n\n'):
        if not record:
            continue
        fields = {}
        for line in record.split('\n'):
            key, sep, value = line.partition(' = ')
            if not sep or key in fields:
                raise ArchiveError('Invalid 7-Zip directory.')
            fields[key] = value
        yield fields


class _MemberReader:
    """Expose exactly one file from the concatenated output of 7z x -so."""

    def __init__(self, source, size, error):
        self.source = source
        self.remaining = size
        self.error = error

    def read(self, size):
        if not self.remaining:
            return b''
        chunk = self.source.read(min(size, self.remaining))
        if not chunk:
            raise ArchiveError(self.error)
        self.remaining -= len(chunk)
        return chunk


def _seven_members(path, inventory, zip_members=None):
    fmt = 'zip' if zip_members is not None else '7z'
    members = []
    remaining = inventory.remaining
    encrypted = False
    for index, item in enumerate(_seven_listing(path, fmt, inventory.password)):
        if index >= inventory.max_entries - inventory.members:
            raise ArchiveError('The archive contains too many members.')
        parts = _parts(item['Path'])
        size = int(item['Size'])
        if not 0 <= size <= remaining:
            raise ArchiveError(SIZE_ERROR)
        remaining -= size
        attrs, _, mode = item.get('Attributes', '').partition(' ')
        directory = item.get('Folder') == '+' or 'D' in attrs
        # ZIP file types were checked using the binary attributes in the central directory.
        if 'L' in attrs or (zip_members is None and mode and mode[0] != ('d' if directory else '-')):
            raise ArchiveError(LINK_ERROR)
        if any(item.get(prop) for prop in ('Symbolic Link', 'Hard Link', 'Copy Link')) or item.get('Anti') == '+':
            raise ArchiveError(LINK_ERROR)
        if directory and size:
            raise ArchiveError(ARCHIVE_ERROR)
        is_encrypted = item.get('Encrypted') == '+'
        if is_encrypted:
            encrypted = True
            if not inventory.password:
                raise ArchiveError(PASSWORD_ERROR)
        if zip_members is not None:
            if index >= len(zip_members) or item.get('Volume Index', '0') != '0':
                raise ArchiveError('Inconsistent or split ZIP directory.')
            member = zip_members[index]
            if parts != _parts(member.orig_filename) or size != member.file_size or directory != member.is_dir():
                raise ArchiveError('Inconsistent ZIP member.')
            if is_encrypted != bool(member.flag_bits & 1) or int(item['Offset']) != member.header_offset:
                raise ArchiveError('Inconsistent ZIP member.')
        members.append((parts, size, directory))
    if zip_members is not None and len(members) != len(zip_members):
        raise ArchiveError('Inconsistent ZIP directory.')

    # One pass over a solid archive. Never select by member name, which can repeat.
    error = PASSWORD_ERROR if encrypted else ARCHIVE_ERROR
    with _seven_process(path, fmt, inventory.password, 'x', '-so', '-bso0') as process:
        for parts, size, directory in members:
            yield parts, size, None if directory else _MemberReader(process.stdout, size, error)
        if process.stdout.read(1) or process.wait():
            raise ArchiveError(error)


class _Inventory:
    def __init__(self, folder, plan, options):
        self.folder = folder
        self.plan = plan
        self.remaining = options['limit']
        self.max_depth = options['depth']
        self.max_entries = options['entries']
        self.password = options['password']
        self.count = 0
        self.members = 0

    def append(self, eid, name, kind, parent, digest=None):
        self.count += 1
        if self.count > self.max_entries:
            raise ArchiveError(f'An import can contain at most {self.max_entries:,} entries.')
        row = dict(uuid=eid, name=name, type=kind, parent=parent, sha256=digest)
        self.plan.write(json.dumps(row).encode() + b'\n')

    def read_members(self, path, name):
        lower = name.lower()
        if lower.endswith('.zip'):
            yield from _zip_members(path, self)
        elif lower.endswith(('.tar', '.tar.gz', '.tar.gzip', '.tgz')):
            budget = self.remaining + MAX_DIRECTORY_BYTES + self.max_entries * 1024
            yield from _tar_members(path, not lower.endswith('.tar'), budget)
        elif lower.endswith(('.gz', '.gzip')):
            # Ignore the optional embedded filename. A gzip stream has one child.
            if not path.stat().st_size:
                raise ArchiveError('The GZIP archive is empty or damaged.')
            with gzip.open(path, 'rb') as stream:
                yield _parts(name.rsplit('.', 1)[0]), None, stream
        else:
            yield from _seven_members(path, self)

    def visit(self, eid, name, digest, parent, depth=0):
        if not name.lower().endswith(ARCHIVE_SUFFIXES):
            self.append(eid, name, 'file', parent, digest)
            return
        if depth >= self.max_depth:
            raise ArchiveError(f'An import can contain at most {self.max_depth} archive levels.')
        self.append(eid, name, 'archive', parent, digest)
        directories = {(): eid}
        for parts, size, stream in self.read_members(self.folder / eid, name):
            self.members += 1
            if self.members > self.max_entries:
                raise ArchiveError(f'An import can contain at most {self.max_entries:,} archive members.')
            folder = ()
            for component in parts if stream is None else parts[:-1]:
                child = (*folder, component)
                if child not in directories:
                    directories[child] = str(uuid.uuid4())
                    self.append(directories[child], component, 'directory', directories[folder])
                folder = child
            if stream is None:
                continue
            if size is not None and not 0 <= size <= self.remaining:
                raise ArchiveError(SIZE_ERROR)
            child_id = str(uuid.uuid4())
            checksum, actual = copy_file(stream, self.folder / child_id, self.remaining)
            if size is not None and size != actual:
                raise ArchiveError('Incomplete archive member.')
            self.remaining -= actual
            self.visit(child_id, parts[-1], checksum, directories[folder], depth + 1)


def prepare(path, options):
    folder = path.with_suffix('.files')
    with path.open('rb') as manifest, (folder / 'plan').open('xb') as plan:
        inventory = _Inventory(folder, plan, options)
        for line in manifest:
            inventory.visit(*json.loads(line), options['parent'])
        return inventory.count


if __name__ == '__main__':
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    settings = json.load(sys.stdin)
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    memory = settings['memory'] if hard == resource.RLIM_INFINITY else min(hard, settings['memory'])
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    try:
        result = {'entries': prepare(Path(sys.argv[1]), settings)}
    except ArchiveError as error:
        result = {'error': str(error)}
    except MemoryError:
        result = {'error': 'Archive preparation exceeded the memory limit.'}
    except Exception:
        # Library errors can contain private names and credentials.
        result = {'error': ARCHIVE_ERROR}
    print(json.dumps(result))
