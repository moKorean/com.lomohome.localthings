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


@pytest.fixture(autouse=True)
def no_subnet_of_our_own(monkeypatch):
    """The source port depends on whether an appliance is on the Homey's subnet, and
    must not depend on the network of whoever runs the tests."""
    monkeypatch.setattr("lib.discovery.local_subnet", lambda *_: ("192.168.1", ""))
