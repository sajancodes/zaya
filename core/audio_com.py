"""Balance COM initialization on each Windows audio worker."""
from functools import wraps
import sys


def com_audio(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        if sys.platform != "win32":
            return fn(*args, **kwargs)
        import comtypes
        try:
            comtypes.CoInitialize()
        except OSError as error:
            if error.winerror != -2147417850:  # RPC_E_CHANGED_MODE: already initialized
                raise
            return fn(*args, **kwargs)
        try:
            return fn(*args, **kwargs)
        finally:
            comtypes.CoUninitialize()
    return run
