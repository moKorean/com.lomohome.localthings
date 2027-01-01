"""Finding the port of a soundbar or TV, over real sockets on this machine."""

import socket
import threading
import types

import pytest
from smartthings_local.protocol.coap import build_coap, parse_coap

from lib.av import search

HOST = "127.0.0.1"
DI = "3f0c1a52-7b1e-4f0a-9a63-0123456789ab"


@pytest.fixture
def listener():
    """A socket that answers `/oic/res` with whatever token `token` makes of the one sent."""
    opened = []

    def start(token=lambda sent: sent):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((HOST, 0))
        opened.append(sock)

        def serve():
            while True:
                try:
                    data, peer = sock.recvfrom(2048)
                except OSError:
                    return
                _kind, _code, number, sent, options, _payload = parse_coap(data)
                assert [value for name, value in options if name == 11] == [b"oic", b"res"]
                sock.sendto(build_coap(1, 0x45, number, token(sent), [], b"\xa0"), peer)

        threading.Thread(target=serve, daemon=True).start()
        return sock.getsockname()[1]

    yield start
    for sock in opened:
        sock.close()


@pytest.fixture
def named(monkeypatch):
    """Who answers on a port, as the library would read it there."""
    found = {}
    monkeypatch.setattr(search, "read_ocf_responder", lambda host, port, **_: (
        types.SimpleNamespace(rt=found[port][0], di=found[port][1], secure_ports=(5684, 42000))))
    monkeypatch.setattr(search, "GRACE_S", 0.3)
    return found


def test_the_appliance_is_found_among_what_else_answers(listener, named):
    helper, neighbour, bar = listener(), listener(), listener()
    named.update({helper: (("oic.wk.d",), "x"),
                  neighbour: (("oic.wk.d", "oic.d.networkaudio"), "another"),
                  bar: (("oic.wk.d", "oic.d.networkaudio"), DI)})
    passes = (([helper, neighbour, bar], 400.0),)
    assert search.find(HOST, DI, passes=passes) == [42000]
    assert search.find(HOST, "nobody", passes=passes) == []
    assert search.find(HOST, None, passes=(([helper], 400.0), ([bar], 400.0))) == [42000]


def test_an_answer_to_somebody_else_does_not_count(listener, named):
    port = listener(token=lambda sent: bytes(len(sent)))
    assert search.find(HOST, passes=(([port], 400.0),)) == []


def test_a_search_can_be_stopped(listener, named):
    stop = threading.Event()
    stop.set()
    assert search.find(HOST, stop=stop) == []


def test_a_closed_port_is_told_from_a_silent_one():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
        search_reply, search.REPLY_S = search.REPLY_S, 0.1
        try:
            assert search.refuses(HOST, port) is False
            sock.close()
            assert search.refuses(HOST, port) is True
        finally:
            search.REPLY_S = search_reply


@pytest.mark.parametrize("answering,advertised,quick,expected", [
    ([49155], [], False, [49155]),
    ([49154, 49155], [], False, []),            # still where it was
    ([], [49154], False, []),
    ([], [41000, 5684], False, [41000]),
    ([49155], [41000], False, [41000, 49155]),  # a helper can answer on a usual port
    ([49155], [41000], True, [49155]),
    ([], [41000], True, [41000]),
])
def test_where_it_may_have_moved_to(monkeypatch, answering, advertised, quick, expected):
    monkeypatch.setattr(search, "_speaking", lambda host: answering)
    monkeypatch.setattr(search.probe, "advertised_ports", lambda host: advertised)
    assert search.moved(HOST, 49154, quick) == expected


def test_a_device_whose_usual_port_answers_is_not_searched(monkeypatch):
    """It was asked there already, and a wrong key is silence too."""
    monkeypatch.setattr(search, "find", lambda host, stop: pytest.fail("searched every port"))
    monkeypatch.setattr(search, "_speaking", lambda host: [49154])
    assert search._anywhere(HOST, None) == []
    monkeypatch.setattr(search, "_speaking", lambda host: [41000, 5684])
    assert search._anywhere(HOST, None) == [41000]


def test_the_port_that_answers_for_every_board_is_asked_and_never_believed(monkeypatch):
    asked = []
    monkeypatch.setattr(search, "probe_dtls_ports", lambda host, ports, **_: (
        asked.extend(ports) or types.SimpleNamespace(responder_ports=(41000,))))
    assert search._speaking(HOST) == [41000]
    assert 5684 in asked and 49152 in asked


def test_a_second_search_of_one_address_waits_and_can_be_stopped(monkeypatch):
    stop = threading.Event()
    with search._LOCKS.setdefault(HOST, threading.Lock()):
        threading.Timer(0.1, stop.set).start()
        assert search.find("localhost", stop=stop, passes=()) == []
