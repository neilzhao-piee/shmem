#!/usr/bin/env python3
"""Compat shim, same pattern as the other tools/: the code lives in shmem/gitback.py.

Multi-host sync for a memory tree. Read docs/MULTI-HOST.md before wiring a second
machine in — the hub, the restricted key, and the guard hook are a set.
"""
import sys
from pathlib import Path

try:
    import shmem.gitback as _mod
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    try:
        import shmem.gitback as _mod
    except ImportError:
        sys.exit("shmem: the implementation lives in the 'shmem' package. Keep the package "
                 "directory next to tools/ or pip install shmem.")

if __name__ == "__main__":
    sys.exit(_mod.main())
