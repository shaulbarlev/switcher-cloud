"""Connection resilience: a fake cloud on localhost that logs the client in,
answers one device-list request, then goes silent (session dead, TCP open).
The client must notice on its own and reconnect, and the new session must
answer requests again. Mirrors the overnight failure of 2026-10-11."""
import socket
import struct
import sys
import threading
import time

from test_devices import api, devices  # noqa: E402  (shared loader)

LOGIN_OK = struct.pack("<ii", 0x1234, 42) + b"\x00" * 32


class FakeCloud(threading.Thread):
    def __init__(self, dead_after_replies: int = 1):
        super().__init__(daemon=True)
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.dead_after = dead_after_replies
        self.logins = 0
        self.business_before_login = 0
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            try:
                self.srv.settimeout(0.5)
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        logged_in = False
        replies = 0
        conn.settimeout(10)
        try:
            while not self.stop.is_set():
                hdr = conn.recv(40)
                if not hdr or len(hdr) < 40:
                    return
                total = struct.unpack_from("<H", hdr, 2)[0]
                body = b""
                while len(hdr) + len(body) < total:
                    body += conn.recv(total - 40 - len(body))
                p = api.parse_packet(hdr + body)
                if p["cmd"] == 0x1102:
                    with self.lock:
                        self.logins += 1
                    logged_in = True
                    conn.sendall(api.build_packet(0x1102, api._aes_enc(LOGIN_OK), p["serial"], 0x1234))
                    continue
                if not logged_in:
                    with self.lock:
                        self.business_before_login += 1
                    return                                   # the real server kicks you
                if p["cmd"] == 0x1104:                       # heartbeat: answered while alive
                    if replies < self.dead_after:
                        conn.sendall(api.build_packet(0x1104, b"", p["serial"], 0x1234))
                    continue
                if replies < self.dead_after:
                    replies += 1
                    conn.sendall(api.build_packet(p["cmd"], b'{"DevList":[]}', p["serial"], 0x1234))
                # else: dead session, say nothing, keep TCP open
        except OSError:
            return


def _client(port) -> "api.SwitcherClient":
    api.HOST, api.PORT = "127.0.0.1", port
    c = api.SwitcherClient("user@example.com", "secret")
    return c


def test_request_never_sent_before_login():
    srv = FakeCloud(dead_after_replies=99); srv.start()
    c = _client(srv.port)
    try:
        # several concurrent requests racing the very first connect
        results = []
        def go():
            try:
                results.append(c.get_devices())
            except Exception as e:  # noqa: BLE001
                results.append(e)
        ts = [threading.Thread(target=go) for _ in range(4)]
        for t in ts: t.start()
        for t in ts: t.join(timeout=20)
        assert all(r == [] for r in results), results
        assert srv.business_before_login == 0
        assert srv.logins == 1
    finally:
        c.stop_listener(); srv.stop.set()


def test_dead_session_is_detected_and_reconnected(monkeypatch):
    monkeypatch.setattr(api, "DEAD_AFTER", 3)
    monkeypatch.setattr(api, "HEARTBEAT_INTERVAL", 1)
    srv = FakeCloud(dead_after_replies=1); srv.start()
    c = _client(srv.port)
    try:
        assert c.get_devices() == []            # first session works once
        # second request: the session is dead, request times out quickly
        try:
            c.request(0x1343, b"", timeout=2)
        except api.SwitcherApiError:
            pass
        # the listener must notice the silence and re-login on its own
        deadline = time.time() + 15
        while time.time() < deadline and srv.logins < 2:
            time.sleep(0.2)
        assert srv.logins >= 2, "client never reconnected after the session went silent"
        assert c.get_devices() == []            # and the new session answers
        assert c.stats["reconnects"] >= 1 and c.stats["last_error"]
    finally:
        c.stop_listener(); srv.stop.set()


def test_repeated_timeouts_force_reconnect(monkeypatch):
    monkeypatch.setattr(api, "RESET_AFTER_TIMEOUTS", 2)
    monkeypatch.setattr(api, "DEAD_AFTER", 10_000)          # disable the idle detector
    srv = FakeCloud(dead_after_replies=1); srv.start()
    c = _client(srv.port)
    try:
        assert c.get_devices() == []
        for _ in range(2):
            try:
                c.request(0x1343, b"", timeout=1.5)
            except api.SwitcherApiError:
                pass
        deadline = time.time() + 15
        while time.time() < deadline and srv.logins < 2:
            time.sleep(0.2)
        assert srv.logins >= 2, "two timeouts in a row did not trigger a reconnect"
        assert c.get_devices() == []
    finally:
        c.stop_listener(); srv.stop.set()


class RefusingCloud(FakeCloud):
    """Answers the first `refuse` logins with errcode 12, then lets the client in."""

    def __init__(self, refuse: int):
        super().__init__(dead_after_replies=10**6)
        self.refuse = refuse
        self.login_times: list[float] = []

    def _serve(self, conn):
        conn.settimeout(10)
        try:
            hdr = conn.recv(40)
            total = struct.unpack_from("<H", hdr, 2)[0]
            body = b""
            while len(hdr) + len(body) < total:
                body += conn.recv(total - 40 - len(body))
            p = api.parse_packet(hdr + body)
            assert p["cmd"] == 0x1102
            with self.lock:
                self.login_times.append(time.monotonic())
                n = len(self.login_times)
            if n <= self.refuse:
                h = bytearray(api.build_packet(0x1102, b"", p["serial"], 0)[:40])
                h[15] = 12                                   # errcode
                hb = bytes(h)
                conn.sendall(hb + api._crc_trailer(hb, b"\x00" * 32))
                conn.close()
                return
            conn.sendall(api.build_packet(0x1102, api._aes_enc(LOGIN_OK), p["serial"], 0x1234))
            while not self.stop.is_set():                    # accepted: stay connected
                if not conn.recv(4096):
                    return
        except OSError:
            return


def test_refused_login_backs_off_and_recovers(monkeypatch):
    monkeypatch.setattr(api, "LOGIN_BACKOFF_FIRST", 0.1)
    monkeypatch.setattr(api, "LOGIN_BACKOFF_MAX", 0.4)
    cloud = RefusingCloud(refuse=5)
    cloud.start()
    c = _client(cloud.port)
    try:
        c.start_listener()
        deadline = time.time() + 10
        while len(cloud.login_times) < 6 and time.time() < deadline:
            if len(cloud.login_times) >= 2:
                assert c.login_rejected is not None and c.login_rejected[0] == 12
            time.sleep(0.02)
        t = cloud.login_times
        assert len(t) >= 6, t
        gaps = [b - a for a, b in zip(t, t[1:6])]
        # 0.1, 0.2, 0.4, 0.4, 0.4 (+ connect overhead): grows, then capped
        assert gaps[0] < gaps[1] < gaps[2], gaps
        assert 0.35 < gaps[3] < 0.8 and 0.35 < gaps[4] < 0.8, gaps
        assert c._ready.wait(5)                              # sixth login accepted
        assert c.login_rejected is None
    finally:
        c.stop_listener()
        cloud.stop.set()


class StaleIdentityCloud(FakeCloud):
    """The real server's rule, measured 2026-10-14: a login signed with the
    previous session's key is refused with errcode 12. The first connection is
    dropped by the server after one reply, as on the 18:58 outage."""

    def __init__(self):
        super().__init__(dead_after_replies=10**6)
        self.logins_ok = 0
        self.refused = 0
        self.connections = 0

    def _serve(self, conn):
        conn.settimeout(10)
        with self.lock:
            self.connections += 1
            first = self.connections == 1
        try:
            while not self.stop.is_set():
                hdr = conn.recv(40)
                if not hdr or len(hdr) < 40:
                    return
                total = struct.unpack_from("<H", hdr, 2)[0]
                body = b""
                while len(hdr) + len(body) < total:
                    body += conn.recv(total - 40 - len(body))
                pkt = hdr + body
                p = api.parse_packet(pkt)
                if p["cmd"] == 0x1102:
                    # measured: a trailer signed with a previous session's key is
                    # refused (session and uid alone did not matter once the key did)
                    if pkt[-4:] != api._crc_trailer(pkt[:-4], b"\x00" * 32):
                        with self.lock:
                            self.refused += 1
                        h = bytearray(api.build_packet(0x1102, b"", p["serial"], 0)[:40])
                        h[15] = 12
                        conn.sendall(bytes(h) + api._crc_trailer(bytes(h), b"\x00" * 32))
                        return
                    with self.lock:
                        self.logins_ok += 1
                    # a real session key, so a stale one is not all zeros
                    reply = struct.pack("<ii", 0x1234, 42) + b"\x11" * 32
                    conn.sendall(api.build_packet(0x1102, api._aes_enc(reply), p["serial"], 0x1234))
                    continue
                conn.sendall(api.build_packet(p["cmd"], b'{"DevList":[]}', p["serial"], 0x1234))
                if first and p["cmd"] != 0x1104:
                    return                                   # server drops the session
        except OSError:
            return
        finally:
            conn.close()


def test_dropped_connection_relogs_in_with_a_clean_identity(monkeypatch):
    monkeypatch.setattr(api, "RETRY_FIRST", 0.05, raising=False)
    cloud = StaleIdentityCloud()
    cloud.start()
    c = _client(cloud.port)
    try:
        c.start_listener()
        assert c.get_devices() == []                         # first session, then dropped
        deadline = time.time() + 5
        while cloud.logins_ok < 2 and time.time() < deadline:
            time.sleep(0.05)
        assert cloud.refused == 0, "re-login was signed with the old session key"
        assert cloud.logins_ok == 2
        assert c.get_devices() == []                         # usable again, no reload
    finally:
        c.stop_listener()
        cloud.stop.set()


def _drop(c):
    with c._send_lock:
        c._sock.shutdown(socket.SHUT_RDWR)       # the server resets us


def _wait_devices(c, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            return c.get_devices(), time.time()
        except api.SwitcherApiError:
            time.sleep(0.1)
    return None, time.time()


def test_connect_timeout_does_not_kill_the_listener(monkeypatch):
    """HA 2026-10-16 12:45: reset by peer, then the TCP connect timed out.
    The timeout was taken for an idle read, a heartbeat went out on no socket
    and the listener thread died: unavailable for four hours."""
    monkeypatch.setattr(api, "RETRY_FIRST", 0.05, raising=False)
    cloud = FakeCloud(dead_after_replies=10**6)
    cloud.start()
    c = _client(cloud.port)
    real = socket.create_connection
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:                      # the first reconnect
            raise socket.timeout("timed out")
        return real(*a, **kw)

    monkeypatch.setattr(api.socket, "create_connection", flaky)
    try:
        c.start_listener()
        assert c.get_devices() == []
        _drop(c)
        devices, _ = _wait_devices(c, 5)
        assert c._listener.is_alive(), "listener thread died"
        assert devices == []
        assert calls["n"] >= 3
    finally:
        c.stop_listener()
        cloud.stop.set()


class SilentLoginCloud(FakeCloud):
    """HA 2026-10-16 12:03: after a reset the second TCP session never got a
    login reply, but the server kept answering heartbeats, so the half-open
    socket looked alive. Recovered only when the server dropped it 20 min later."""

    def __init__(self):
        super().__init__(dead_after_replies=10**6)
        self.connections = 0

    def _serve(self, conn):
        with self.lock:
            self.connections += 1
            silent = self.connections == 2
        if not silent:
            return super()._serve(conn)
        conn.settimeout(None)                    # the real server keeps it open
        try:
            while not self.stop.is_set():
                hdr = conn.recv(40)
                if not hdr or len(hdr) < 40:
                    return
                total = struct.unpack_from("<H", hdr, 2)[0]
                if total > 40:
                    conn.recv(total - 40)
                p = api.parse_packet(hdr + b"\x00" * (total - 40))
                if p["cmd"] == 0x1104:
                    conn.sendall(api.build_packet(0x1104, b"", p["serial"], 0x1234))
        except OSError:
            return
        finally:
            conn.close()


def test_login_that_never_answers_is_abandoned(monkeypatch):
    monkeypatch.setattr(api, "RETRY_FIRST", 0.05, raising=False)
    monkeypatch.setattr(api, "CONNECT_TIMEOUT", 1, raising=False)
    monkeypatch.setattr(api, "HEARTBEAT_INTERVAL", 0.5)
    cloud = SilentLoginCloud()
    cloud.start()
    c = _client(cloud.port)
    try:
        c.start_listener()
        assert c.get_devices() == []
        _drop(c)
        devices, _ = _wait_devices(c, 25)        # v1.0.6 code: stuck for good
        assert devices == [], "stuck on a socket that never logged in"
        assert cloud.connections >= 3
        assert c._listener.is_alive()
    finally:
        c.stop_listener()
        cloud.stop.set()


def test_raw_send_without_socket_raises_oserror():
    # close() racing the heartbeat must surface as an OSError, not an AssertionError
    c = _client(1)
    try:
        c._raw_send(0x1104, b"")
    except OSError:
        pass
    else:
        raise AssertionError("expected ConnectionError")


def test_stopped_client_does_not_restart_listener(monkeypatch):
    # a request already running in an executor when the entry unloads must not
    # bring the listener back (start_listener clears _stopping)
    c = _client(1)
    started = []
    monkeypatch.setattr(c, "start_listener", lambda *a, **k: started.append(1))
    # api.py is loaded standalone; let read_params' `from .devices import ...` resolve
    monkeypatch.setattr(api, "__package__", "_pkg")
    monkeypatch.setitem(sys.modules, "_pkg.devices", devices)
    c.stop_listener()
    for call in (lambda: c.request(0x1343, b"", timeout=1),
                 lambda: c.read_params(b"", timeout=1)):
        try:
            call()
        except api.SwitcherApiError:
            pass
        else:
            raise AssertionError("expected SwitcherApiError")
    assert started == []


def test_session_dropped_by_the_coordinator_logs_in_again(monkeypatch):
    # F1: TCP open, server answers, session useless: drop_session() makes the
    # listener log in again; with no logged-in socket it touches nothing
    monkeypatch.setattr(api, "RETRY_FIRST", 0.05, raising=False)
    srv = FakeCloud(dead_after_replies=10**6); srv.start()
    c = _client(srv.port)
    try:
        c.drop_session()                         # nothing logged in: a no-op
        assert c._listener is None
        assert c.get_devices() == []
        c.drop_session()
        devices_, _ = _wait_devices(c, 5)
        assert devices_ == [] and srv.logins == 2
    finally:
        c.stop_listener(); srv.stop.set()


def test_stop_during_connect_closes_the_late_socket(monkeypatch):
    # F2: stop_listener() while the thread is inside create_connection finds
    # no socket; the one that connect() then logs in on must still be closed
    monkeypatch.setattr(api, "HEARTBEAT_INTERVAL", 0.3)
    srv = FakeCloud(dead_after_replies=10**6); srv.start()
    c = _client(srv.port)
    real = socket.create_connection
    connecting, go = threading.Event(), threading.Event()

    def slow(*a, **kw):
        connecting.set()
        go.wait(5)
        return real(*a, **kw)

    monkeypatch.setattr(api.socket, "create_connection", slow)
    try:
        c.start_listener()
        assert connecting.wait(5)
        c.stop_listener()
        go.set()
        c._listener.join(5)
        assert not c._listener.is_alive()
        assert srv.logins == 1                   # it did log in after the stop
        assert c._sock is None, "logged-in socket left open after stop"
    finally:
        go.set(); c.stop_listener(); srv.stop.set()


class _Alive:
    def is_alive(self):
        return True


class _ReplyingSock:
    """A socket whose reply is in before sendall() returns."""

    def __init__(self, c):
        self.c, self.sent = c, []

    def sendall(self, pkt):
        self.sent.append(pkt)
        p = api.parse_packet(pkt)
        self.c._dispatch(api.parse_packet(
            api.build_packet(p["cmd"], b'{"DevList":[]}', p["serial"], 0x1234)))


def test_read_params_never_sent_before_login(monkeypatch):
    # F3: reconnect still in progress when the wait runs out: no 0x0E02 on
    # the socket that has not logged in
    monkeypatch.setattr(api, "__package__", "_pkg")
    monkeypatch.setitem(sys.modules, "_pkg.devices", devices)
    c = _client(1)
    c._listener = _Alive()
    c._sock = sock = _ReplyingSock(c)
    try:
        c.read_params(b"", timeout=0.2)
    except api.SwitcherApiError:
        pass
    else:
        raise AssertionError("expected SwitcherApiError")
    assert sock.sent == []


def test_reply_faster_than_the_sender_is_not_lost():
    # the reply queue is registered before the packet leaves
    c = _client(1)
    c._listener = _Alive()
    c._sock = _ReplyingSock(c)
    c._ready.set()
    assert c.request(0x1343, b"", timeout=1)["body"] == b'{"DevList":[]}'
    assert c._pending == {}


def test_wall_clock_step_is_not_a_dead_session(monkeypatch):
    # F8: an NTP step forward must not look like DEAD_AFTER seconds of silence
    monkeypatch.setattr(api, "DEAD_AFTER", 3)
    monkeypatch.setattr(api, "HEARTBEAT_INTERVAL", 0.3)
    srv = FakeCloud(dead_after_replies=10**6); srv.start()
    c = _client(srv.port)
    real, skew = time.time, {"s": 0.0}
    monkeypatch.setattr(api.time, "time", lambda: real() + skew["s"])
    try:
        assert c.get_devices() == []
        skew["s"] = 1000.0
        end = time.monotonic() + 1.2             # a few idle heartbeats
        while time.monotonic() < end:
            time.sleep(0.1)
        assert c.get_devices() == []
        assert srv.logins == 1 and c.stats["reconnects"] == 0 and not c.stats["last_error"]
    finally:
        c.stop_listener(); srv.stop.set()
