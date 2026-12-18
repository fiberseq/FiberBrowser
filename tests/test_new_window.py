"""Sidebar "New Window" (POST /api/new-window): it answers once the new server listens.

It used to answer at once and the page opened the address 1.5 s later, before a
slow start (the Mac app) had bound the port: the window showed a connection error."""
from __future__ import annotations

import asyncio
import socket
import subprocess

import pytest

from port_list import bind_test_port, free_ports


class _Proc:
    pid = 4242

    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code


def _free_port() -> int:
    ports = free_ports()
    if not ports:
        pytest.skip("no free test port")
    return ports[0]


def test_the_wait_ends_when_the_server_listens():
    import routers.utility as utility
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        bind_test_port(sock)
        sock.listen(1)
        port = sock.getsockname()[1]
        assert asyncio.run(utility.wait_for_new_window_server(_Proc(), port, timeout=5)) == (True, None)


def test_the_wait_ends_when_the_server_exits_or_times_out():
    import routers.utility as utility
    port = _free_port()
    assert asyncio.run(utility.wait_for_new_window_server(_Proc(code=3), port, timeout=5)) == (False, 3)
    assert asyncio.run(utility.wait_for_new_window_server(_Proc(), port, timeout=0.3, interval=0.05)) == (False, None)


def test_new_window_answers_after_the_server_listens(client, monkeypatch):
    import routers.utility as utility
    order = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: (order.append("spawn"), _Proc())[1])
    monkeypatch.setattr(utility, "check_port_in_use", lambda port: None)

    async def wait(proc, port, timeout=None, interval=0.25, token=None):
        order.append(("wait", port))
        return True, None

    monkeypatch.setattr(utility, "wait_for_new_window_server", wait)
    body = client.post("/api/new-window").json()
    assert order == ["spawn", ("wait", body["port"])]
    assert body["ready"] is True and body["url"].startswith(f"http://localhost:{body['port']}/")


def test_new_window_reports_a_server_that_stopped_while_starting(client, monkeypatch):
    import routers.utility as utility
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: _Proc(code=1))
    monkeypatch.setattr(utility, "check_port_in_use", lambda port: None)
    monkeypatch.setattr(utility, "_child_answers", lambda port, token: False)
    body = client.post("/api/new-window").json()
    assert "url" not in body and "exit code 1" in body["error"]


def test_overlapping_launches_get_different_ports(monkeypatch):
    """Two launches at once: the second must not pick the port the first child hasn't bound yet."""
    from types import SimpleNamespace
    import routers.utility as utility
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: _Proc())
    monkeypatch.setattr(utility, "check_port_in_use", lambda port: None)
    state = SimpleNamespace(port=18000, dataset_order=[], gtf_path=None, fasta_path=None)
    dafc = SimpleNamespace(cool_file=None)
    inner, started = [], []

    async def wait(proc, port, timeout=None, interval=0.25, token=None):
        if not started:  # while the first launch waits, a second one starts
            started.append(port)
            inner.append(await utility.launch_new_window(state, dafc))
        return True, None

    monkeypatch.setattr(utility, "wait_for_new_window_server", wait)
    first = asyncio.run(utility.launch_new_window(state, dafc))
    assert first["port"] == 18001 and inner[0]["port"] == 18002
    assert utility._STARTING_PORTS == set()


def test_a_listener_after_the_child_exited_is_not_ready():
    import routers.utility as utility
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        bind_test_port(sock)
        sock.listen(1)
        port = sock.getsockname()[1]
        assert asyncio.run(utility.wait_for_new_window_server(_Proc(code=1), port, timeout=5)) == (False, 1)


def test_another_server_on_the_port_is_not_the_child():
    """Ready means the child answers with its own token, not that something listens."""
    import http.server
    import threading
    import routers.utility as utility

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            ok = self.path == "/api/status" and self.headers.get("X-FiberBrowser-Token") == "CHILD"
            self.send_response(200 if ok else 401)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler, bind_and_activate=False)
    port = bind_test_port(server.socket)
    server.server_address = server.socket.getsockname()
    server.server_activate()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert asyncio.run(utility.wait_for_new_window_server(_Proc(), port, timeout=5, token="CHILD")) == (True, None)
        assert asyncio.run(utility.wait_for_new_window_server(_Proc(), port, timeout=0.5, interval=0.05,
                                                              token="OTHER")) == (False, None)
    finally:
        server.shutdown()
        server.server_close()


def _serve(handler):
    import http.server
    import threading
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler, bind_and_activate=False)
    port = bind_test_port(server.socket)
    server.server_address = server.socket.getsockname()
    server.server_activate()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def test_the_probe_sends_the_token_to_the_port_only(monkeypatch):
    """The child's token goes to the child's port only: not to a proxy, not along a
    redirect; and a listener that doesn't speak HTTP is just not the child (its
    BadStatusLine was a 500)."""
    import http.server
    import threading
    import routers.utility as utility

    elsewhere = []

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            elsewhere.append(self.headers.get("X-FiberBrowser-Token"))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_CONNECT = do_GET

        def log_message(self, *args):
            pass

    other, other_port = _serve(Elsewhere)

    class Redirecting(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{other_port}/steal")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    redirecting, port = _serve(Redirecting)
    try:
        assert not utility._child_answers(port, "CHILD")  # the redirect isn't followed
        # A proxy (for every host, no exemptions) never sees the probe.
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{other_port}")
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{other_port}")
        monkeypatch.setenv("no_proxy", "")
        monkeypatch.setenv("NO_PROXY", "")
        monkeypatch.setattr("urllib.request.proxy_bypass", lambda host: False)
        utility._child_answers(port, "CHILD")
        assert elsewhere == []
    finally:
        for server in (other, redirecting):
            server.shutdown()
            server.server_close()

    # A listener that answers every connection with something that isn't HTTP.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        port = bind_test_port(sock)
        sock.listen(4)
        sock.settimeout(5)

        def garbage():
            for _ in range(2):  # the listening check, then the probe
                try:
                    conn, _ = sock.accept()
                except OSError:
                    return
                with conn:
                    try:
                        conn.recv(1024)
                        conn.sendall(b"NOT HTTP\r\n\r\n")
                    except OSError:
                        pass

        threading.Thread(target=garbage, daemon=True).start()
        assert utility._child_answers(port, "CHILD") is False


def test_new_window_that_never_answers_is_an_error_not_an_address(client, monkeypatch):
    import routers.utility as utility
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: _Proc())
    monkeypatch.setattr(utility, "check_port_in_use", lambda port: None)

    async def wait(proc, port, timeout=None, interval=0.25, token=None):
        return False, None

    monkeypatch.setattr(utility, "wait_for_new_window_server", wait)
    body = client.post("/api/new-window").json()
    assert "url" not in body and body["ready"] is False and "did not answer" in body["error"]


def test_the_child_is_pinned_to_its_port_and_stopped_when_it_never_answers(client, monkeypatch):
    """A child that found its port taken would move to the next one, and the page would open this address on
    another server; one that never answered stayed alive while its port was handed out again (Codex r4 #8, #9)."""
    import routers.utility as utility
    spawned = {}

    class Proc(_Proc):
        stopped = False

        def terminate(self):
            Proc.stopped = True

        def wait(self, timeout=None):
            return 0

    def popen(cmd, **kw):
        spawned.update(env=kw.get("env") or {}, port=cmd[cmd.index("--port") + 1])
        return Proc()

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(utility, "check_port_in_use", lambda port: None)

    async def never(proc, port, timeout=None, interval=0.25, token=None):
        return False, None

    monkeypatch.setattr(utility, "wait_for_new_window_server", never)
    body = client.post("/api/new-window").json()
    assert spawned["env"]["FIBERBROWSER_PORT_MIN"] == spawned["env"]["FIBERBROWSER_PORT_MAX"] == spawned["port"]
    assert "did not answer" in body["error"] and Proc.stopped
