#!/usr/bin/env python3
"""Run deterministic, non-GUI application, OCR, and HDR Studio integration tests.

The project ships alternate headless controllers for synthetic capture tests.
If the real PyQt6 package is importable, accidentally selecting QWidget-based
controllers without a QApplication can trigger a native Qt fail-fast rather
than a Python exception (Windows 0xC0000409). These tests MUST select the
headless controllers. Actual Qt window construction is smoke-tested separately.
"""
from __future__ import annotations

import importlib.abc
import importlib.util
import os
from pathlib import Path
import sys
import unittest

sys.dont_write_bytecode = True
os.environ.setdefault("OMP_THREAD_LIMIT", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))


class _DirectStatMetaFinder(importlib.abc.MetaPathFinder):
    """Fallback MetaPathFinder resolving local packages via os.stat when 9p readdir caches are stale."""

    def find_spec(self, fullname: str, path: object = None, target: object = None) -> object:
        mod_name = fullname.rpartition(".")[2]
        search_dirs = path if path is not None else [str(ROOT), str(ROOT / "tests")] + list(sys.path)
        for d in search_dirs:
            base = str(d) if d else str(ROOT)
            pkg_init = os.path.join(base, mod_name, "__init__.py")
            try:
                if os.path.isfile(pkg_init):
                    return importlib.util.spec_from_file_location(
                        fullname,
                        pkg_init,
                        submodule_search_locations=[os.path.join(base, mod_name)],
                    )
            except OSError:
                pass
            mod_file = os.path.join(base, mod_name + ".py")
            try:
                if os.path.isfile(mod_file):
                    return importlib.util.spec_from_file_location(fullname, mod_file)
            except OSError:
                pass
        return None


if not any(type(f).__name__ == "_DirectStatMetaFinder" for f in sys.meta_path):
    sys.meta_path.append(_DirectStatMetaFinder())

# This process tests the documented pure Python/headless code paths. Do not
# change or remove the actual app's production imports or its GUI behavior.
if any(key == "PyQt6" or key.startswith("PyQt6.") for key in sys.modules):
    raise RuntimeError("PyQt6 was loaded before headless test initialization")
sys.modules["PyQt6"] = None

if __name__ == "__main__":
    print("Testing headless controllers (GUI integration is tested in a separate process)", flush=True)
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite()
    for test_file in ("test_prismwake_v020.py", "test_prismwake_v030.py"):
        candidate = ROOT / "tests" / test_file
        if not candidate.is_file():
            raise FileNotFoundError(f"Required headless test suite missing: {candidate}")
        mod_name = candidate.stem
        suite.addTests(loader.loadTestsFromName(f"tests.{mod_name}"))
    if suite.countTestCases() == 0:
        raise RuntimeError("Headless test discovery found 0 tests.")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
