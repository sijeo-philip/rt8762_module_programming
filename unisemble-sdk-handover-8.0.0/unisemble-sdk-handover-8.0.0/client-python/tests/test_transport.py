"""UrllibTransport against a real local socket: every way an answer can go missing
(time-out, cut off mid-body, garbled, connection dropped) is a TransportError, on
every supported Python, so the client retries it with the same id."""
import json
import socket
import threading
from unittest import mock

import pytest

from unisemble_client import BoxUnreachable, UnisembleClient, errors
from unisemble_client import client as client_mod
from unisemble_client.transport import UrllibTransport

KEY = "stn_test_key"


class Box:
    """A one-thread TCP server. Each accepted connection gets the next behaviour:
    a function (conn, request_bytes) that writes (or doesn't) and returns."""

    def __init__(self, *behaviours):
        self.behaviours = list(behaviours)
        self.requests = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.held = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        for behave in self.behaviours:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            req = _read_request(conn)
            self.requests.append(req)
            if behave(conn, req) == "hold":
                self.held.append(conn)
            else:
                conn.close()

    def close(self):
        for c in self.held:
            c.close()
        self.sock.close()


def _read_request(conn):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return data
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        if k.strip().lower() == b"content-length":
            length = int(v.strip())
    while len(body) < length:
        body += conn.recv(65536)
    return body


def never_answer(conn, req):
    return "hold"


def truncated(conn, req):
    conn.sendall(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: 200\r\n\r\n{\"block_id\":")


def truncated_503(conn, req):
    conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: 200\r\n\r\n{\"type\":")


def garbled(conn, req):
    conn.sendall(b"NOT-HTTP garbage\r\n\r\n")


def hang_up(conn, req):
    pass  # read the request, close without a byte


def block_201(conn, req):
    body = json.dumps({"block_id": 7, "range_start": "000000000000", "range_end": "000000000009", "size": 10}).encode()
    conn.sendall(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))


def send(box, timeout=0.5):
    return UrllibTransport().request("POST", box.url + "/api/v1/x", {"Content-Type": "application/json"}, {"a": 1}, timeout)


@pytest.mark.parametrize("behave", [never_answer, truncated, truncated_503, garbled, hang_up],
                         ids=["timeout", "truncated", "truncated-error-body", "garbled", "hang-up"])
def test_a_missing_answer_is_a_transport_error(behave):
    box = Box(behave)
    try:
        with pytest.raises(errors.TransportError):
            send(box)
    finally:
        box.close()


def test_socket_timeout_is_a_transport_error_even_where_it_is_not_TimeoutError():
    # Python 3.9: socket.timeout is not a TimeoutError. Raise it exactly as urlopen does.
    with mock.patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")):
        with pytest.raises(errors.TransportError):
            UrllibTransport().request("POST", "http://127.0.0.1:9/x", {}, {}, 0.5)


def test_a_cut_off_answer_is_retried_with_the_same_id(monkeypatch):
    monkeypatch.setattr(client_mod, "_sleep", lambda _w: None)
    box = Box(truncated, block_201)
    try:
        block = UnisembleClient(box.url, KEY).request_block(10, "M")
    finally:
        box.close()
    assert block.block_id == 7
    ids = [json.loads(r)["request_id"] for r in box.requests]
    assert len(ids) == 2 and ids[0] == ids[1]


def test_a_box_that_never_answers_ends_in_box_unreachable(monkeypatch):
    monkeypatch.setattr(client_mod, "_sleep", lambda _w: None)
    monkeypatch.setattr(client_mod, "REQUEST_TIMEOUT_SECONDS", 0.3)
    box = Box(never_answer, never_answer, never_answer, never_answer)
    try:
        with pytest.raises(BoxUnreachable):
            UnisembleClient(box.url, KEY).request_block(10, "M")
    finally:
        box.close()
    assert len(box.requests) == 4


@pytest.mark.parametrize("url", ["http://192.168.1.20:37a1", "box.local:3731", "ftp://box:3001", "http://", "http://box:99999"])
def test_a_malformed_box_url_is_refused_at_construction(url):
    with pytest.raises(ValueError):
        UnisembleClient(url, KEY)


@pytest.mark.parametrize("url", ["http://box.test:3001", "https://box.local", "http://127.0.0.1:3001/"])
def test_a_good_box_url_is_accepted(url):
    UnisembleClient(url, KEY)
