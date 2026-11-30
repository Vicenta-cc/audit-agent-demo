"""Durable accounting evidence only: never a callback or a launch capability."""
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

WAIT_CAP_MS = 3_600_000  # BudgetPlan's fixed protocol-1 cap.
_FIELDS = {'version', 'run_id', 'claim_token', 'operation_token', 'payload_hash',
           'event_token', 'upper_bound_ms'}
_EVENT = re.compile(r'busy-wait:[0-9a-f]{32}')


class BusyIntentInvalid(RuntimeError):
    pass


def validate_intent(value, run_id):
    if (not isinstance(value, dict) or set(value) != _FIELDS
            or type(value['version']) is not int or value['version'] != 1
            or value['run_id'] != run_id
            or any(not isinstance(value[key], str) or not value[key]
                   for key in ('run_id', 'claim_token', 'operation_token'))
            or not isinstance(value['payload_hash'], str)
            or re.fullmatch(r'[0-9a-f]{64}', value['payload_hash']) is None
            or not isinstance(value['event_token'], str)
            or _EVENT.fullmatch(value['event_token']) is None
            or type(value['upper_bound_ms']) is not int
            or not 1 <= value['upper_bound_ms'] <= WAIT_CAP_MS):
        raise BusyIntentInvalid('invalid BUSY accounting intent')
    return value


def make_intent(run_id, claim_token, operation_token, payload_hash, event_token, upper_bound_ms):
    return validate_intent(dict(version=1, run_id=run_id, claim_token=claim_token,
        operation_token=operation_token, payload_hash=payload_hash,
        event_token=event_token, upper_bound_ms=upper_bound_ms), run_id)


class BusyIntentJournal:
    directory_name = 'busy-intents'
    event_pattern = _EVENT
    invalid = BusyIntentInvalid
    validate = staticmethod(validate_intent)

    def __init__(self, root, run_id):
        self.root, self.run_id = Path(root), run_id

    @classmethod
    def _private(cls, fd, directory):
        info = os.fstat(fd)
        if (not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
                or info.st_uid != os.getuid() or info.st_mode & 0o022
                or (not directory and info.st_nlink != 1)):
            raise cls.invalid('journal evidence must be private and regular')

    def _directory(self, create=False):
        if self.root.resolve() != self.root or self.root.is_symlink():
            raise self.invalid('noncanonical BUSY evidence root')
        root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self._private(root_fd, True)
            if create:
                try:
                    os.mkdir(self.directory_name, 0o700, dir_fd=root_fd)
                except FileExistsError:
                    pass
                os.fsync(root_fd)
            try:
                fd = os.open(self.directory_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                             dir_fd=root_fd)
            except FileNotFoundError:
                return None
            try:
                self._private(fd, True)
            except BaseException:
                os.close(fd)
                raise
            return fd
        finally:
            os.close(root_fd)

    def _read(self, directory, name):
        if not name.endswith('.json') or self.event_pattern.fullmatch(name[:-5]) is None:
            raise self.invalid('partial or unrecognized BUSY accounting evidence')
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            self._private(fd, False)
            data = os.read(fd, 16385)
            if len(data) > 16384:
                raise self.invalid('oversized BUSY accounting intent')
        finally:
            os.close(fd)
        value = self.validate(json.loads(data), self.run_id)
        if value['event_token'] + '.json' != name:
            raise self.invalid('BUSY event filename identity mismatch')
        return value

    def read_all(self):
        directory = self._directory()
        if directory is None:
            return []
        try:
            return [self._read(directory, name) for name in sorted(os.listdir(directory))]
        finally:
            os.close(directory)

    def persist(self, value):
        self.validate(value, self.run_id)
        directory = self._directory(create=True)
        name = value['event_token'] + '.json'
        temporary = '.pending-' + uuid4().hex
        try:
            if name in os.listdir(directory):
                if self._read(directory, name) != value:
                    raise self.invalid('BUSY accounting intent is immutable')
                os.fsync(directory)
                return
            # Failure or a crash leaves the partial evidence in place. Readers
            # fail closed; they never guess whether publication was durable.
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            try:
                data = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
                while data:
                    count = os.write(fd, data)
                    if not count:
                        raise self.invalid('short BUSY intent write')
                    data = data[count:]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory,
                    follow_symlinks=False)
            os.unlink(temporary, dir_fd=directory)
            os.fsync(directory)
        finally:
            os.close(directory)
