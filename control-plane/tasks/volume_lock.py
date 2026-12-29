"""Process-wide exclusive lock for an L3 data volume directory."""

import fcntl
import os
import threading

LOCK_FILENAME = ".l3-volume.lock"
_registry = {}
_registry_lock = threading.Lock()


class VolumeLockError(RuntimeError):
    pass


def _real_directory(directory):
    return os.path.realpath(os.path.abspath(directory))


def acquire_volume_lock(directory):
    """Take a non-blocking exclusive flock on a lock file in directory.

    Store instances in one process share the process-wide OS lock; a second
    process or container using the same volume fails with VolumeLockError.
    The kernel releases the flock on normal exit and SIGKILL, so a stale lock
    file never blocks a new instance.
    """
    directory = _real_directory(directory)
    with _registry_lock:
        entry = _registry.get(directory)
        if entry is not None:
            entry[1] += 1
            return directory
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, LOCK_FILENAME)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise VolumeLockError(
                f"L3 data volume directory {directory} is already locked by another L3 instance"
            ) from None
        _registry[directory] = [fd, 1]
        return directory


def release_volume_lock(directory):
    directory = _real_directory(directory)
    with _registry_lock:
        entry = _registry.get(directory)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] > 0:
            return
        fd = entry[0]
        del _registry[directory]
        try:
            os.close(fd)
        except OSError:
            pass
