"""Run FFmpeg only while the supervising Gunicorn worker is alive."""
import ctypes
import os
import signal
import sys


def main():
    parent = int(sys.argv[1])
    if os.getppid() != parent:
        raise SystemExit(1)
    libc = ctypes.CDLL(None, use_errno=True)
    # Linux PR_SET_PDEATHSIG. Check the parent again to close the startup race.
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")
    if os.getppid() != parent:
        raise SystemExit(1)
    os.execvp(sys.argv[2], sys.argv[2:])


if __name__ == "__main__":
    main()
