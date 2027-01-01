"""Keep the suite off the network."""

import pytest

from lib import probe


@pytest.fixture(autouse=True)
def no_plaintext_reads(monkeypatch):
    """`probe.probe` asks the host for its port before anything else. Against the
    documentation addresses these tests use, that is several seconds of real waiting
    per test for silence. Tests about the question itself install their own answer."""
    monkeypatch.setattr(probe, "advertised_ports", lambda host: [])
    monkeypatch.setattr(probe, "needs_owner_key", lambda host: False)
