"""Retry-hardened file IO (transient Windows handle errors: cloud sync, AV, dialogs)."""
import os
import time

# transient Windows handle states (cloud-sync placeholders, AV scans, dialog locks)
RETRYABLE_WINERRORS = {6, 22, 32, 121, 1237}


def _read_bytes_with(opener, path, tries=5, base_delay=0.15):
    """Read a file, retrying transient Windows handle errors (WinError 6/32/...)."""
    last = None
    for i in range(tries):
        try:
            with opener(path, 'rb') as f:
                return f.read()
        except OSError as e:
            if getattr(e, 'winerror', None) not in RETRYABLE_WINERRORS:
                raise
            last = e
            time.sleep(base_delay * (2 ** i))
    raise last


def read_bytes_robust(path, **kw):
    return _read_bytes_with(open, path, **kw)


def write_bytes_robust(path, data, tries=5, base_delay=0.15):
    """Write a file, retrying transient Windows handle errors. The old content stays
    until the new one is complete, so an interrupted write cannot destroy it."""
    tmp = f'{path}.{os.getpid()}.tmp'
    last = None
    try:
        for i in range(tries):
            try:
                with open(tmp, 'wb') as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
                return
            except OSError as e:
                # 5: somebody else has the old file open while it is replaced
                if getattr(e, 'winerror', None) not in RETRYABLE_WINERRORS | {5}:
                    raise
                last = e
                time.sleep(base_delay * (2 ** i))
        raise last
    finally:
        try:
            os.remove(tmp)                 # only left over after a failure
        except OSError:
            pass
