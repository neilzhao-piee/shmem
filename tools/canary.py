#!/usr/bin/env python3
"""Compat shim: code lives in shmem/audit.py. Runs the summariser canary."""
import sys
from pathlib import Path

try:
    import shmem.audit as _mod
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    try:
        import shmem.audit as _mod
    except ImportError:
        sys.exit("shmem: the implementation lives in the 'shmem' package.")

if __name__ == "__main__":
    sys.exit(_mod.main(["canary"] + sys.argv[1:]))
