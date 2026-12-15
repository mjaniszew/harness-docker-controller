"""Integration fixtures live in itlib.py (importable helper module); this
conftest only exposes the session fixture. See itlib.py for the topology."""

from itlib import it_env  # noqa: F401  (session fixture, used only by integration-marked tests)
