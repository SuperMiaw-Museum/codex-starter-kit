"""Resource coordination and crash fences for cooperating Linux launchers."""
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import tempfile
import time
import uuid
import unicodedata

from duration import format_duration


LOCK_ROOT = Path('/tmp') / f'codex-starter-kit-project-locks-{os.getuid()}'
BUSY_EXIT = 75
UNKNOWN_EXIT = 76
RESERVATION_OPTION = '--reservation-fd'
ADMISSION_TIMEOUT = 15
ADMISSION_RETRY_INTERVAL = 0.05

HOST_CAP = 'CODEX_STARTER_KIT_HOST_MAX_PARALLEL'
LEGACY_HOST_CAP = 'CODEX_STARTER_KIT_BATCH_HOST_MAX_PARALLEL'
HOST_CAP_DOC = Path(__file__).resolve().parents[2] / 'docs' / 'advanced-usage.md'


class ProjectBusy(Exception):
    """A project reservation or execution is already active."""


class AdmissionTimeout(ProjectBusy):
    """The internal resource admission mutex stayed busy past its deadline."""

    def __init__(self):
        super().__init__(f'resource admission timeout after {format_duration(ADMISSION_TIMEOUT)}')


class ProjectUnknown(Exception):
    """A previous execution has not been proved quiescent."""


def require_verified_execution_profile():
    """Reserve batch launches for a future, kernel-enforced isolation profile."""
    raise ValueError('Protected execution unavailable: no verified isolation profile for locks and receipts')


def canonical_project(path):
    try:
        project = Path(path).resolve(strict=True)
    except RuntimeError as error:
        raise ValueError(f'Invalid project symlink: {path}') from error
    if not project.is_dir():
        raise ValueError('Project directory must exist')
    return project


@contextmanager
def lock_directory():
    created = False
    try:
        LOCK_ROOT.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        pass
    fd = os.open(LOCK_ROOT, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Unsafe project lock directory')
        if created:
            os.chmod(f'/proc/self/fd/{fd}', 0o700)
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            raise ValueError('Unsafe project lock directory permissions')
        yield fd
    finally:
        os.close(fd)


def key(project):
    root = LOCK_ROOT.parent.resolve() / LOCK_ROOT.name
    if project == root or project in root.parents or root in project.parents:
        raise ValueError('Project overlaps the private lock directory')
    return hashlib.sha256(os.fsencode(project)).hexdigest()


def check_file(info, *, single_link=True):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or single_link and info.st_nlink != 1):
        raise ValueError('Unsafe project lock file')


@contextmanager
def flock_file(directory, name, mode=fcntl.LOCK_EX, *, resource=None, _deadline=None):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        created = True
    except FileExistsError:
        fd = os.open(name, flags, dir_fd=directory)
        created = False
    try:
        if created:
            os.fchmod(fd, 0o600)
        check_file(os.fstat(fd))
        while True:
            if _deadline is not None and time.monotonic() >= _deadline:
                raise AdmissionTimeout()
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if _deadline is None:
                    raise ProjectBusy(resource or name) from error
                remaining = _deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(ADMISSION_RETRY_INTERVAL, remaining))
            else:
                if _deadline is not None and time.monotonic() >= _deadline:
                    raise AdmissionTimeout()
                break
        yield fd
    finally:
        # LOCK_UN would also release the lock for inherited copies.
        os.close(fd)


exclusive = flock_file


def resource_admission(directory):
    return exclusive(directory, 'resource-admission',
                     _deadline=time.monotonic() + ADMISSION_TIMEOUT)


def host_cap():
    if LEGACY_HOST_CAP in os.environ:
        raise ValueError(f'{LEGACY_HOST_CAP} is retired. Unset it and use {HOST_CAP}. '
                         f'See {HOST_CAP_DOC}')
    value = os.environ.get(HOST_CAP, '8')
    if not re.fullmatch(r'[1-9][0-9]{0,8}', value):
        raise ValueError(f'{HOST_CAP} must be an integer from 1 to 999999999. See {HOST_CAP_DOC}')
    return int(value)


@contextmanager
def host_policy(directory, cap):
    # Share the existing batch policy and slot names.
    policy = f'v2-cap-{cap}'
    with ExitStack() as held:
        with resource_admission(directory):
            for name in sorted(names_in(directory)):
                if name.startswith('v2-cap-') and name != policy:
                    try:
                        with exclusive(directory, name):
                            pass
                    except ProjectBusy as error:
                        active = name.removeprefix('v2-cap-')
                        raise ProjectBusy(
                            f'host parallelism policy conflict ({HOST_CAP} active={active}, '
                            f'requested={cap}). See {HOST_CAP_DOC}') from error
            fd = held.enter_context(flock_file(directory, policy, fcntl.LOCK_SH))
        yield fd


def try_host_slot(directory, cap, held, *, skip=()):
    for index in range(cap):
        if index in skip:
            continue
        try:
            fd = held.enter_context(exclusive(directory, f'v2-slot-{index}'))
        except ProjectBusy:
            continue
        return index, fd
    return None


@contextmanager
def host_execution(cap):
    with lock_directory() as directory, host_policy(directory, cap) as policy_fd, ExitStack() as held:
        slot = try_host_slot(directory, cap, held)
        if slot is None:
            raise ProjectBusy(f'all {cap} host slots occupied ({HOST_CAP}). See {HOST_CAP_DOC}')
        yield policy_fd, slot[1]


def check_reservation(fd, directory, name, *, writable=True):
    received = os.fstat(fd)
    expected = os.stat(name, dir_fd=directory, follow_symlinks=False)
    check_file(received)
    check_file(expected)
    if (received.st_dev, received.st_ino) != (expected.st_dev, expected.st_ino):
        raise ValueError('Reservation belongs to a different project')
    # Linux reports an OFD's flock on its fdinfo, including for inherited FDs.
    # A separate open of the same inode is insufficient evidence of a reservation.
    with open(f'/proc/self/fdinfo/{fd}', encoding='ascii') as info:
        mode = 'WRITE' if writable else 'READ'
        if not any(line.split()[2:5] == ['FLOCK', 'ADVISORY', mode]
                   for line in info if line.startswith('lock:')):
            description = 'an exclusive' if writable else 'a shared'
            raise ValueError(f'Reservation descriptor does not hold {description} lock')


def boot_id():
    raw = Path('/proc/sys/kernel/random/boot_id').read_bytes()
    if not valid_boot_id(raw):
        raise ValueError('Invalid Linux boot ID')
    return raw


def valid_boot_id(raw):
    try:
        return raw == (str(uuid.UUID(raw.decode('ascii').strip())) + '\n').encode('ascii')
    except ValueError:
        return False


def sync_directory(directory):
    fd = os.open('.', os.O_RDONLY | os.O_DIRECTORY, dir_fd=directory)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_fence(directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return
    except OSError as error:
        raise ProjectUnknown from error
    try:
        with os.fdopen(fd, 'rb') as stream:
            check_file(os.fstat(stream.fileno()), single_link=False)
            previous = stream.read(128)
        current = boot_id()
    except (OSError, ValueError) as error:
        raise ProjectUnknown from error
    if previous == current or not valid_boot_id(previous):
        raise ProjectUnknown
    # A complete boot ID from a previous Linux boot cannot have surviving processes.
    try:
        os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        pass
    sync_directory(directory)


def arm_fence(project):
    """Publish a durable fence before launching anything that may write."""
    name = key(project) + '.unknown'
    with lock_directory() as directory:
        fd, path = tempfile.mkstemp(prefix='.fence-', dir=f'/proc/self/fd/{directory}')
        temporary = os.path.basename(path)
        try:
            with os.fdopen(fd, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(boot_id())
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            os.unlink(temporary, dir_fd=directory)
        sync_directory(directory)
    return name


def clear_fence(name):
    """Called under the execution lease only after the process tree is empty."""
    with lock_directory() as directory:
        os.unlink(name, dir_fd=directory)
        sync_directory(directory)


def root_identity(project):
    """Identify the directory and its ancestry, including alternate mount aliases."""
    chain = []
    for path in (project, *project.parents):
        info = path.stat()
        chain.append([info.st_dev, info.st_ino])
    return chain


def check_mount_layout(project, *, scoped=False):
    # A bind mount of a subtree can hide its ancestry from path and inode checks.
    filesystems = {}
    with open('/proc/self/mountinfo', 'rb') as stream:
        for line in stream:
            fields = line.split()
            root, target = fields[3:5]
            mount = Path(os.fsdecode(re.sub(rb'\\([0-7]{3})',
                                           lambda match: bytes((int(match[1], 8),)), target)))
            if project in mount.parents or (root != b'/' and
                                           (mount == project or mount in project.parents)):
                raise ValueError(f'Unsupported mount layout for resource: {project}')
            if scoped and (mount == project or mount in project.parents):
                filesystems.setdefault(mount, []).append(fields[fields.index(b'-') + 1])
    if scoped:
        nearest = max(filesystems, key=lambda mount: len(mount.parts), default=None)
        types = filesystems.get(nearest, [])
        if len(types) != 1 or types[0] not in (
                b'ext2', b'ext3', b'ext4', b'xfs', b'btrfs', b'tmpfs', b'overlay'):
            raise ValueError(f'Unsupported filesystem for directory scopes: {project}')


def checked_root(path, *, home=None):
    project = canonical_project(path)
    if home is not None and home not in project.parents:
        raise ValueError(f'Repository must resolve strictly under HOME: {path.name}')
    key(project)
    check_mount_layout(project)
    # Git indirection may share writable metadata outside this reservation.
    for directory in (project, *project.parents):
        marker = directory / '.git'
        if marker.is_symlink() or marker.exists() and (
                directory != project or not marker.is_dir() or os.path.lexists(marker / 'commondir')):
            raise ValueError(f'Unsupported Git metadata layout: {marker}')
    if any(os.environ.get(name) for name in
           ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE',
            'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES')):
        raise ValueError('Git environment redirects resources outside project coordination')
    return project


def repository_selection(readonly, writable):
    selection = {}
    for field, mode, names in (('repositories_ro', 'ro', readonly),
                               ('repositories_rw', 'rw', writable)):
        if not isinstance(names, list):
            raise ValueError(f'{field} must be an array of repository basenames')
        for name in names:
            if (not isinstance(name, str) or name in ('', '.', '..')
                    or '/' in name or any(ord(char) < 32 or ord(char) == 127 for char in name)):
                raise ValueError(f'{field} must contain repository basenames')
            if name in selection:
                raise ValueError(f'Duplicate or conflicting repository name: {name}')
            selection[name] = mode
    return dict(sorted(selection.items()))


MISSING_DIRECTORY = [-1, -1]


def normalize_scopes(scopes):
    if not isinstance(scopes, list) or not scopes:
        raise ValueError('write_scopes must be a nonempty array of rooted directory paths')
    paths = set()
    for scope in scopes:
        if (not isinstance(scope, str) or not scope.startswith('/')
                or any(ord(char) < 32 or ord(char) == 127 for char in scope)):
            raise ValueError('Invalid write scope')
        parts = scope.split('/')[1:]
        if any(part in ('.', '..') or part.casefold() == '.git' for part in parts):
            raise ValueError(f'Unsupported write scope: {scope}')
        paths.add(Path('/' + '/'.join(filter(None, parts))))
    return sorted(str(path) for path in paths if not any(parent in paths for parent in path.parents))


def scope_identity(project, path):
    """Walk without following links and retain the identity of every existing ancestor."""
    relative = path.relative_to(project)
    identity = root_identity(project)
    fd = os.open(project, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if [info.st_dev, info.st_ino] != identity[0]:
            raise ValueError(f'Scope project changed: {project}')
        missing = False
        for part in relative.parts:
            if not missing:
                try:
                    child = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except FileNotFoundError:
                    missing = True
                else:
                    os.close(fd)
                    fd = child
                    info = os.fstat(fd)
                    identity.insert(0, [info.st_dev, info.st_ino])
                    continue
            identity.insert(0, MISSING_DIRECTORY)
        for component, expected in zip((path, *path.parents), identity):
            try:
                info = component.lstat()
            except FileNotFoundError:
                if expected == MISSING_DIRECTORY:
                    continue
                raise
            if (not stat.S_ISDIR(info.st_mode)
                    or [info.st_dev, info.st_ino] != expected):
                raise ValueError(f'Scope directory changed: {component}')
        check_mount_layout(path, scoped=True)
        # Recheck the project layout after the descriptor-relative walk.
        if checked_root(project) != project or identity[-len(project.parts):] != root_identity(project):
            raise ValueError(f'Scope project changed: {project}')
        return identity
    finally:
        os.close(fd)


def identity_matches(saved, current):
    return len(saved) == len(current) and all(
        old == new or old == MISSING_DIRECTORY for old, new in zip(saved, current))


def scopes_for(project, snapshot):
    return list(snapshot['roots'][str(project)].get('scopes', {'/': None}))


def execution_resources(roots):
    resources = {}
    for project, record in roots.items():
        scopes = record.get('scopes')
        if scopes is None:
            resources[project] = record
            continue
        for scope, identity in scopes.items():
            resources[str(Path(project) / scope[1:])] = dict(
                mode='rw', identity=identity, project=project)
    return resources


def verify_resource(path, info):
    project = Path(info.get('project', path))
    if checked_root(project) != project:
        raise ValueError(f'Resource changed: {project}')
    if 'project' in info:
        current = scope_identity(project, path)
        matches = identity_matches(info['identity'], current)
    else:
        current = root_identity(path)
        matches = current == info['identity']
    if not matches:
        raise ValueError(f'Resource changed: {path}')
    return current


def verify_snapshot(saved, current):
    if saved['bindings'] != current['bindings'] or saved['roots'].keys() != current['roots'].keys():
        return False
    for name, old in saved['roots'].items():
        new = current['roots'][name]
        if old['identity'] != new['identity'] or old['mode'] != new['mode']:
            return False
        before, after = old.get('scopes', {}), new.get('scopes', {})
        if before.keys() != after.keys() or any(
                not identity_matches(identity, after[scope]) for scope, identity in before.items()):
            return False
    return True


def task_snapshot(project, repositories=None, *, write_scopes=None):
    """Resolve selected bindings and capture requested modes and root identities."""
    project = checked_root(project)
    modes = {project: 'rw'}
    bindings = {}
    if repositories:
        home = canonical_project(Path.home())
        for name, mode in repositories.items():
            try:
                root = checked_root(home / name, home=home)
            except FileNotFoundError as error:
                raise ValueError(f'Missing repository under HOME: {name}') from error
            if root in modes:
                raise ValueError(f'Duplicate or conflicting repository root for {name}: {root}')
            modes[root] = mode
            bindings[name] = str(root)

    resources = {str(root): {'mode': mode, 'identity': root_identity(root)}
                 for root, mode in sorted(modes.items())}
    validate_roots(resources)
    if write_scopes is not None:
        scopes = normalize_scopes(write_scopes)
        if scopes != ['/']:
            resources[str(project)]['scopes'] = {
                scope: scope_identity(project, project / scope[1:]) for scope in scopes}
    return {'roots': resources, 'bindings': bindings}


def overlaps(first, first_identity, second, second_identity):
    return (first == second or first in second.parents or second in first.parents
            or anchored_overlap(first, first_identity, second, second_identity)
            or anchored_overlap(second, second_identity, first, first_identity))


def anchored_overlap(first, first_identity, second, second_identity):
    depth = next((index for index, pair in enumerate(first_identity)
                  if pair != MISSING_DIRECTORY), None)
    if depth is None or first_identity[depth] not in second_identity:
        return False
    if depth == 0:
        return True
    suffix = path_components(first)[-depth:]
    second_depth = second_identity.index(first_identity[depth])
    other_suffix = path_components(second)[-second_depth:] if second_depth else ()
    common = min(len(suffix), len(other_suffix))
    return suffix[:common] == other_suffix[:common]


def path_components(path):
    # Treat case and Unicode normalization aliases conservatively, including
    # paths that do not yet have an inode to compare.
    return tuple(unicodedata.normalize('NFKC', part).casefold() for part in path.parts)


def path_relationship(requested, reserved):
    first, second = path_components(requested), path_components(reserved)
    if first == second:
        return 'same directory' if requested == reserved else 'possible path alias'
    if first == second[:len(first)]:
        return 'requested ancestor'
    if second == first[:len(second)]:
        return 'requested descendant'
    return 'identity alias'


def describe_conflict(requested, mode, reserved, reserved_mode):
    return (f'requested scope {str(requested)!r} ({mode}), '
            f'reserved scope {str(reserved)!r} ({reserved_mode}), '
            f'relationship: {path_relationship(requested, reserved)}')


@contextmanager
def resource_lease(directory, name, path, mode, other, *, shared=False):
    with ExitStack() as held:
        try:
            fd = held.enter_context(flock_file(
                directory, name, fcntl.LOCK_SH if shared else fcntl.LOCK_EX))
        except ProjectBusy as error:
            reserved_mode = 'rw'
            if not shared:
                try:
                    with flock_file(directory, name, fcntl.LOCK_SH) as probe_fd:
                        try:
                            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            reserved_mode = 'ro'
                        else:
                            reserved_mode = 'unknown, released during check'
                except ProjectBusy:
                    pass
            raise ProjectBusy(f'{other}: {describe_conflict(path, mode, other, reserved_mode)}') from error
        yield fd


def validate_roots(resources):
    previous = []
    for name, resource in resources.items():
        path = Path(name)
        identity = resource['identity']
        if any(overlaps(path, identity, other, chain) for other, chain in previous):
            raise ValueError(f'Overlapping resource roots: {path}')
        previous.append((path, identity))


def publish(directory, name, payload, *, live=False):
    """Publish an immutable record, optionally keeping its writer lease open."""
    fd, path = tempfile.mkstemp(prefix='.coord-', dir=f'/proc/self/fd/{directory}')
    temporary = os.path.basename(path)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(os.dup(fd), 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if live:
            fcntl.flock(fd, fcntl.LOCK_EX)
        os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        sync_directory(directory)
        return os.dup(fd) if live else None
    finally:
        os.close(fd)
        os.unlink(temporary, dir_fd=directory)


def names_in(directory):
    return os.listdir(f'/proc/self/fd/{directory}')


def open_record(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        check_file(os.fstat(fd), single_link=False)
        return fd
    except BaseException:
        os.close(fd)
        raise


def check_resource_fences(directory, resource_key, names, *, shared=False):
    try:
        check_fence(directory, resource_key + '.unknown')
    except ProjectUnknown as error:
        raise ProjectUnknown('rw fence') from error
    prefix = resource_key + '.reader-'
    for name in names:
        if not name.startswith(prefix):
            continue
        try:
            fd = open_record(directory, name)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            raise ProjectUnknown('ro fence') from error
        try:
            previous = os.read(fd, 128)
            if not valid_boot_id(previous):
                raise ProjectUnknown('ro fence')
            if previous != boot_id():
                # Several readers may concurrently inspect a stale fence.
                try:
                    os.unlink(name, dir_fd=directory)
                except FileNotFoundError:
                    pass
                sync_directory(directory)
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                if shared:
                    continue
            # A concurrent reader may have cleared its fence before closing.
            try:
                os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise ProjectUnknown('ro fence')
        finally:
            os.close(fd)


def valid_identity(identity):
    return (isinstance(identity, list) and bool(identity)
            and all(isinstance(pair, list) and len(pair) == 2
                    and all(type(number) is int for number in pair) for pair in identity))


def registered_roots(directory, names):
    for name in names:
        if not name.endswith('.root'):
            continue
        with os.fdopen(open_record(directory, name), 'rb') as stream:
            data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError('Resource root record exceeds size limit')
        record = json.loads(data)
        if not isinstance(record, list) or len(record) != 2 or not isinstance(record[0], str):
            raise ValueError('Invalid resource root record')
        name_path, identity = record
        path = Path(name_path)
        if not path.is_absolute() or name != key(path) + '.root' or not valid_identity(identity):
            raise ValueError('Invalid resource root record')
        yield path, identity


def validate_reservation(requested):
    previous = {}
    for path, info in requested.items():
        for other, held in previous.items():
            if not overlaps(path, info['identity'], other, held['identity']):
                continue
            if (held['mode'] == 'ro' and info.get('project') == str(other)
                    or info['mode'] == 'ro' and held.get('project') == str(path)):
                # One batch can contain a whole-root reader and scoped writers.
                continue
            raise ValueError(f'Ambiguous overlapping reservation scopes: {path}, {other}')
        previous[path] = info


def check_scoped_fences(directory, path, mode, other, names, *, shared=False):
    try:
        check_resource_fences(directory, key(other), names, shared=shared)
    except ProjectUnknown as error:
        raise ProjectUnknown(describe_conflict(path, mode, other, str(error))) from error


@contextmanager
def reserve_resources(resources, *, covered=()):
    """Acquire the complete set under a short admission lock, or release everything."""
    with lock_directory() as directory, ExitStack() as held:
        with resource_admission(directory):
            names = set(names_in(directory))
            known = dict(registered_roots(directory, names))
            requested = {Path(name): dict(info, identity=verify_resource(Path(name), info))
                         for name, info in resources.items()}
            validate_reservation(requested)
            for path, info in covered:
                verify_resource(Path(path), info)
            identifiable = {key(path) + '.unknown' for path in known.keys() | requested.keys()}
            # Legacy fences contain only the boot ID. An unmapped current fence
            # could cover an ancestor or descendant of a requested root.
            for name in names - identifiable:
                if name.endswith('.unknown'):
                    check_fence(directory, name)
            for path, info in requested.items():
                for other, identity in known.items():
                    if path == other:
                        if not identity_matches(identity, info['identity']):
                            check_scoped_fences(directory, path, info['mode'], other, names)
                            with resource_lease(directory, key(other) + '.lock', path, info['mode'], other):
                                os.unlink(key(other) + '.root', dir_fd=directory)
                            names.remove(key(other) + '.root')
                        continue
                    if overlaps(path, info['identity'], other, identity):
                        with resource_lease(directory, key(other) + '.lock', path, info['mode'], other):
                            check_scoped_fences(directory, path, info['mode'], other, names)
            fds = {}
            for path, info in sorted(requested.items()):
                name = str(path)
                resource_key = key(path)
                shared = info['mode'] == 'ro'
                fds[name] = held.enter_context(resource_lease(
                    directory, resource_key + '.lock', path, info['mode'], path, shared=shared))
                record = resource_key + '.root'
                if record not in names:
                    publish(directory, record, json.dumps([name, info['identity']]).encode())
                if not shared:
                    with exclusive(directory, resource_key + '.active', resource=path):
                        check_scoped_fences(directory, path, info['mode'], path, names)
                else:
                    check_scoped_fences(directory, path, info['mode'], path, names, shared=True)
        yield fds


@contextmanager
def reserve_project(path):
    """Compatibility API for callers that reserve only a primary project."""
    project = checked_root(path)
    name = str(project)
    with reserve_resources({name: {'mode': 'rw', 'identity': root_identity(project)}}) as fds:
        yield fds[name]


@contextmanager
def project_execution(project, reservation_fd=None, *, resources=None, resource_fds=None, reserved_modes=None):
    """Verify a borrowed reservation or acquire a complete direct reservation."""
    name = str(canonical_project(project))
    if resources is None:
        resources = task_snapshot(project)['roots']
    if reservation_fd is None and resource_fds is None:
        with reserve_resources(resources) as fds:
            with project_execution(project, resources=resources, resource_fds=fds) as locks:
                yield locks
        return
    if resource_fds is None:
        if set(resources) != {name}:
            raise ValueError('A single reservation descriptor cannot cover external resources')
        resource_fds = {name: reservation_fd}
    with lock_directory() as directory, ExitStack() as active:
        execution_fds = []
        borrowed = []
        with resource_admission(directory):
            names = set(names_in(directory))
            known = dict(registered_roots(directory, names))
            for resource, info in sorted(resources.items()):
                path = Path(resource)
                verify_resource(path, info)
                resource_key = key(path)
                shared = info['mode'] == 'ro'
                coverage = reserved_modes or resources
                covering = next((name for name in sorted(coverage, key=len, reverse=True)
                                 if (name == resource or Path(name) in path.parents)
                                 and (shared or coverage[name]['mode'] == 'rw')), None)
                if covering is None or covering not in resource_fds:
                    raise ValueError('Task resource lacks a covering reservation')
                reserved = coverage[covering]
                verify_resource(Path(covering), reserved)
                fd = resource_fds[covering]
                check_reservation(fd, directory, key(Path(covering)) + '.lock',
                                  writable=reserved['mode'] == 'rw')
                execution_fds.append(active.enter_context(resource_lease(
                    directory, resource_key + '.active', path, info['mode'], path, shared=shared)))
                record = resource_key + '.root'
                if path in known and not identity_matches(known[path], info['identity']):
                    check_scoped_fences(directory, path, info['mode'], path, names)
                    with resource_lease(directory, resource_key + '.lock', path, info['mode'], path):
                        os.unlink(record, dir_fd=directory)
                    del known[path]
                    names.remove(record)
                if path not in known:
                    publish(directory, record, json.dumps([resource, info['identity']]).encode())
                    known[path] = info['identity']
                # A covered child can have its own crash fence even if it has no reservation lock.
                for other, identity in known.items():
                    if overlaps(path, info['identity'], other, identity):
                        if other != path:
                            with resource_lease(directory, key(other) + '.active',
                                                path, info['mode'], other):
                                pass
                        check_scoped_fences(directory, path, info['mode'], other, names,
                                            shared=shared and other == path)
                borrowed.append(fd)
        yield tuple(dict.fromkeys(borrowed)) + tuple(execution_fds)


class ExecutionFences:
    """Keep shared reader fences live only while their supervisor is alive."""

    def __init__(self):
        self.writers = []
        self.readers = []

    def arm(self, resources):
        for name, info in resources.items():
            if info['mode'] == 'rw':
                self.writers.append(arm_fence(Path(name)))
            else:
                fence = key(Path(name)) + '.reader-' + uuid.uuid4().hex
                with lock_directory() as directory:
                    self.readers.append((fence, publish(directory, fence, boot_id(), live=True)))

    def clear(self):
        for name in [*self.writers, *(name for name, _ in self.readers)]:
            clear_fence(name)

    def close(self):
        for _, fd in self.readers:
            os.close(fd)
