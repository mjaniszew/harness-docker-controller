"""Host-side helpers re-exports: flock single-writer + confirm helper glue.

The confirm helper (repo-root confirm_helper.py) and the watchdog script both
need the SS8.7 single-writer primitive; dockerctl.helper is the import path.
"""

from .gate import try_lock  # noqa: F401
