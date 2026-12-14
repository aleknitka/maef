"""Unattended hardening (6.4): token expiry, rate limits, SSE re-check, strict Bearer parsing, bind guard."""

import time
from datetime import UTC, datetime, timedelta

import pytest

from maef_api import cli, main
from maef_api.auth import (
    SCOPE_READ,
    AuthError,
    WindowLimiter,
    bearer,
    check_bind,
    env_positive_int,
    is_loopback_bind,
    issue_api_token,
    issue_worker_credential,
    parse_ttl,
    verify_api_token,
    verify_worker_token,
)
from maef_api.ledger import Ledger
from maef_api.runs import Runs
from test_auth import anon, audit_rows, with_auth
from test_auth import bearer as client_for


@pytest.fixture
def store(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "hardening.db")
    ledger.ensure_account("default", 1_000_000)
    monkeypatch.setattr(main, "ledger", ledger)
    return ledger


# --- strict Bearer parsing ---------------------------------------------------------------------------

TOKEN = "maef_AbC-123_xyz"


def test_bearer_accepts_exactly_one_form():
    assert bearer(f"Bearer {TOKEN}") == TOKEN
    assert bearer("Bearer " + "a" * 200) == "a" * 200


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        f"Bearer  {TOKEN}",  # two spaces
        f"Bearer   {TOKEN}",
        f" Bearer {TOKEN}",  # leading space
        f"Bearer {TOKEN} ",  # trailing space
        f"Bearer {TOKEN}\n",
        f"Bearer {TOKEN}\t",
        f"Bearer\t{TOKEN}",
        f"Bearer {TOKEN} {TOKEN}",  # two tokens
        f"Bearer {TOKEN} extra",
        f"bearer {TOKEN}",  # case-sensitive scheme
        f"BEARER {TOKEN}",
        f"Basic {TOKEN}",
        f"Bearer{TOKEN}",
        TOKEN,
        "Bearer maef_a.b",  # charset
        "Bearer maef_a=b",
        "Bearer maef_a/b",
        "Bearer maef_é",
        "Bearer " + "a" * 201,
    ],
)
def test_bearer_rejects_everything_else(value):
    assert bearer(value) is None


@pytest.mark.parametrize("value", [" ", "Bearer  x", "bearer x", "Bearer x y", "Bearer x\t", "Bearer ", "Bearer"])
def test_malformed_headers_get_the_same_401_as_an_unknown_token(store, value):
    unknown = client_for("maef_never-issued").get("/api/v1/agents")
    response = with_auth(value).get("/api/v1/agents")
    assert response.status_code == 401
    assert response.json() == unknown.json()
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_valid_token_with_wrong_framing_is_rejected(store):
    _, token = issue_api_token(store, "ok", (SCOPE_READ,))
    assert client_for(token).get("/api/v1/agents").status_code == 200
    for value in (f"bearer {token}", f"Bearer  {token}", f"Bearer {token} ", f"Bearer\t{token}", token):
        assert with_auth(value).get("/api/v1/agents").status_code == 401, value


def test_worker_routes_use_the_same_parser(store):
    token = issue_worker_credential(store, "w1")
    assert verify_worker_token(store, bearer(f"Bearer {token}")) == "w1"
    assert verify_worker_token(store, bearer(f"bearer {token}")) is None
    assert verify_worker_token(store, bearer(f"Bearer  {token}")) is None
    assert verify_worker_token(store, None) is None
    assert verify_worker_token(store, "maef_not-a-worker-token") is None


def test_client_sends_exactly_the_accepted_format(monkeypatch):
    from maef_api.client import _bearer

    assert _bearer("maef_abc") == {"Authorization": "Bearer maef_abc"}
    assert _bearer(" maef_abc\n") == {"Authorization": "Bearer maef_abc"}
    monkeypatch.setenv("MAEF_API_TOKEN", "maef_env\n")
    assert _bearer(None) == {"Authorization": "Bearer maef_env"}
    assert _bearer("") == {}


# --- expiry --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("90m", 5400), ("12h", 43200), ("30d", 2592000), (" 1d ", 86400), ("1m", 60), ("3650d", 3650 * 86400)],
)
def test_parse_ttl(text, seconds):
    assert parse_ttl(text) == timedelta(seconds=seconds)


@pytest.mark.parametrize(
    "text", ["", "0m", "0d", "30", "d", "-1d", "1.5h", "30s", "1w", "30D", "3651d", "1 d", "999999d", "x30d", "30dx"]
)
def test_parse_ttl_rejects(text):
    with pytest.raises(AuthError):
        parse_ttl(text)


def _set_expiry(store, token_id, value):
    with store._transaction() as conn:
        conn.execute("UPDATE api_tokens SET expires_at=? WHERE id=?", (value, token_id))


def test_token_without_expiry_keeps_working(store):
    token_id, token = issue_api_token(store, "forever", (SCOPE_READ,))
    assert store.api_token_by_hash(__import__("maef_api.auth").auth.hash_token(token))["expires_at"] is None
    assert client_for(token).get("/api/v1/agents").status_code == 200
    assert [t["expires_at"] for t in store.list_api_tokens() if t["id"] == token_id] == [None]


def test_token_expires_with_the_same_401_body(store):
    token_id, token = issue_api_token(store, "short", (SCOPE_READ,), timedelta(hours=1))
    assert client_for(token).get("/api/v1/agents").status_code == 200
    assert verify_api_token(store, token) is not None
    expires = next(t["expires_at"] for t in store.list_api_tokens() if t["id"] == token_id)
    assert abs(datetime.fromisoformat(expires) - (datetime.now(UTC) + timedelta(hours=1))).total_seconds() < 30

    _set_expiry(store, token_id, (datetime.now(UTC) - timedelta(seconds=1)).isoformat())
    expired = client_for(token).get("/api/v1/agents")
    unknown = client_for("maef_never-issued").get("/api/v1/agents")
    revoked_id, revoked = issue_api_token(store, "gone", (SCOPE_READ,))
    store.revoke_api_token(revoked_id)
    assert expired.status_code == 401 and verify_api_token(store, token) is None
    assert expired.json() == unknown.json() == client_for(revoked).get("/api/v1/agents").json()
    assert expired.headers["WWW-Authenticate"] == "Bearer"


def test_expiry_boundary_and_bad_values_fail_closed(store):
    token_id, token = issue_api_token(store, "edge", (SCOPE_READ,))
    for value, ok in [
        ((datetime.now(UTC) + timedelta(minutes=5)).isoformat(), True),
        ((datetime.now(UTC) - timedelta(minutes=5)).isoformat(), False),
        ((datetime.now(UTC) + timedelta(minutes=5)).replace(tzinfo=None).isoformat(), False),  # naive
        ("not a date", False),
        ("", False),
    ]:
        _set_expiry(store, token_id, value)
        assert (verify_api_token(store, token) is not None) is ok, value


def test_cli_token_create_with_ttl(store, monkeypatch, capsys):
    monkeypatch.setenv("MAEF_DB", store.url)
    assert cli.main(["admin", "token", "create", "--name", "t", "--scopes", "read", "--ttl", "30d"]) == 0
    token = capsys.readouterr().out.strip()
    (row,) = [t for t in store.list_api_tokens() if t["name"] == "t"]
    delta = datetime.fromisoformat(row["expires_at"]) - datetime.now(UTC)
    assert timedelta(days=29, hours=23) < delta <= timedelta(days=30)
    assert client_for(token).get("/api/v1/agents").status_code == 200
    assert cli.main(["admin", "token", "list"]) == 0
    assert "expires " in capsys.readouterr().out
    assert cli.main(["admin", "token", "create", "--name", "bad", "--scopes", "read", "--ttl", "soon"]) != 0
    assert cli.main(["admin", "token", "create", "--name", "bad", "--scopes", "read", "--ttl", ""]) != 0
    assert not any(t["name"] == "bad" for t in store.list_api_tokens())


# --- rate limiter ---------------------------------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_window_limiter_counts_and_rolls_over():
    clock = Clock()
    limiter = WindowLimiter(3, window=60, clock=clock)
    assert [limiter.hit("a") for _ in range(3)] == [None, None, None]
    assert limiter.hit("a") == 60
    clock.now += 10.2
    assert limiter.hit("a") == 50  # whole seconds, rounded up
    assert limiter.hit("b") is None  # keys are independent
    clock.now += 49.7
    assert limiter.hit("a") == 1  # never 0
    clock.now += 0.3
    assert limiter.hit("a") is None  # new window
    assert limiter.hit("a") is None and limiter.hit("a") is None and limiter.hit("a") == 60


def test_window_limiter_aggregates_rejections_once():
    clock = Clock()
    limiter = WindowLimiter(1, window=60, clock=clock)
    limiter.hit("a")
    for _ in range(5):
        limiter.hit("a")
    limiter.hit("quiet")
    assert limiter.drain() == []  # window still open
    clock.now += 61
    assert limiter.drain() == [("a", 5)]  # only keys that were rejected, once
    assert limiter.drain() == []
    limiter.hit("a")
    clock.now += 61
    assert limiter.drain() == []  # a window without rejections leaves nothing


def test_window_limiter_rollover_on_hit_reports_previous_window():
    clock = Clock()
    limiter = WindowLimiter(1, window=10, clock=clock)
    limiter.hit("a")
    limiter.hit("a")
    limiter.hit("a")
    clock.now += 10
    assert limiter.hit("a") is None
    assert limiter.drain() == [("a", 2)]


def test_window_limiter_blocked_does_not_count_a_hit():
    clock = Clock()
    limiter = WindowLimiter(2, window=60, clock=clock)
    assert limiter.blocked("ip") is None
    limiter.hit("ip")
    assert limiter.blocked("ip") is None
    limiter.hit("ip")
    assert limiter.blocked("ip") == 60
    assert limiter.blocked("ip") == 60
    clock.now += 30
    assert limiter.blocked("ip") == 30
    clock.now += 30
    assert limiter.blocked("ip") is None
    assert limiter.drain() == [("ip", 3)]


def test_window_limiter_bounds_its_keys():
    clock = Clock()
    limiter = WindowLimiter(1, window=60, max_keys=3, clock=clock)
    for key in "abc":
        limiter.hit(key)
    limiter.hit("a")  # a has a rejection
    limiter.hit("d")  # full: the oldest window (a) is evicted, its rejection kept
    assert len(limiter._entries) == 3 and "a" not in limiter._entries
    assert limiter.drain() == [("a", 1)]
    clock.now += 61
    limiter.hit("e")  # expired windows are swept first
    assert list(limiter._entries) == ["e"]


def test_window_limiter_drain_is_bounded():
    limiter = WindowLimiter(1, window=60, max_keys=2, clock=Clock())
    limiter._done = [(str(i), 1) for i in range(5)]
    assert len(limiter.drain()) == 2 and len(limiter._done) == 3


def test_window_limiter_sweeps_at_most_once_a_second():
    clock = Clock()
    limiter = WindowLimiter(1, window=60, clock=clock)
    limiter.hit("x")
    limiter.hit("x")
    clock.now += 60
    assert limiter.drain() == [("x", 1)]  # swept now
    limiter.hit("y")
    limiter.hit("y")
    clock.now += 60  # y's window is over, but the last sweep was under a second ago in sweep time
    limiter._next_sweep = clock.now + 1.0
    assert limiter.drain() == [] and "y" in limiter._entries
    clock.now += 1.0
    assert limiter.drain() == [("y", 1)]


def test_window_limiter_reset():
    limiter = WindowLimiter(1)
    limiter.hit("a")
    limiter.hit("a")
    limiter.reset()
    assert limiter.hit("a") is None and limiter.drain() == []


def test_window_limiter_is_thread_safe():
    import threading

    limiter = WindowLimiter(100, window=3600)
    allowed = []

    def work():
        allowed.extend(limiter.hit("k") is None for _ in range(100))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(allowed) == 100


def test_env_positive_int(monkeypatch):
    for value, expected in [("5", 5), (" 7 ", 7), ("0", 9), ("-3", 9), ("x", 9), ("", 9), ("1.5", 9)]:
        monkeypatch.setenv("MAEF_T", value)
        assert env_positive_int("MAEF_T", 9) == expected
    monkeypatch.delenv("MAEF_T")
    assert env_positive_int("MAEF_T", 9) == 9


# --- rate limits over HTTP ----------------------------------------------------------------------------------


def test_per_token_limit_gives_429_with_integer_retry_after(store, monkeypatch):
    monkeypatch.setattr(main.token_limiter, "limit", 3)
    _, token = issue_api_token(store, "busy", (SCOPE_READ,))
    _, other = issue_api_token(store, "calm", (SCOPE_READ,))
    client = client_for(token)
    assert [client.get("/api/v1/agents").status_code for _ in range(3)] == [200, 200, 200]
    response = client.get("/api/v1/agents")
    assert response.status_code == 429
    assert response.headers["Retry-After"].isdigit() and 1 <= int(response.headers["Retry-After"]) <= 60
    assert client_for(other).get("/api/v1/agents").status_code == 200  # limits are per token


def test_flood_audit_is_one_aggregated_row_per_token_per_window(store, monkeypatch):
    monkeypatch.setattr(main.token_limiter, "limit", 2)
    token_id, token = issue_api_token(store, "flood", (SCOPE_READ,))
    client = client_for(token)
    before = len(audit_rows(store))
    statuses = [client.get("/api/v1/agents").status_code for _ in range(60)]
    assert statuses.count(429) == 58
    assert len(audit_rows(store)) == before  # nothing per rejected request, nothing mid-window
    monkeypatch.setattr(main.token_limiter, "_clock", lambda: time.monotonic() + 120)  # the window ends
    main.token_limiter._next_sweep = 0.0
    client.get("/api/v1/agents")
    rows = [r for r in audit_rows(store) if r["action"] == "rate_limited"]
    assert [(r["principal"], r["outcome"]) for r in rows] == [(f"token:{token_id}", "rate_limited:58")]
    assert len(audit_rows(store)) == before + 1


def test_bad_token_flood_is_bounded_per_ip_with_aggregated_audit(store, monkeypatch):
    monkeypatch.setattr(main.auth_fail_limiter, "limit", 5)
    _, good = issue_api_token(store, "legit", (SCOPE_READ,))
    bad = client_for("maef_wrong")
    statuses = [bad.get("/api/v1/agents").status_code for _ in range(200)]
    assert statuses[:5] == [401] * 5 and set(statuses[5:]) == {429}
    blocked = bad.get("/api/v1/agents")
    assert blocked.headers["Retry-After"].isdigit()
    assert len([r for r in audit_rows(store) if r["outcome"] == "denied:401"]) == 5
    # A blocked address still serves requests whose token verifies.
    assert client_for(good).get("/api/v1/agents").status_code == 200
    assert anon().get("/health").status_code == 200  # open routes are untouched
    monkeypatch.setattr(main.auth_fail_limiter, "_clock", lambda: time.monotonic() + 120)
    main.auth_fail_limiter._next_sweep = 0.0
    assert client_for(good).get("/api/v1/agents").status_code == 200
    rows = [r for r in audit_rows(store) if r["action"] == "auth_failures_rate_limited"]
    assert len(rows) == 1 and rows[0]["outcome"] == "rate_limited:196" and rows[0]["principal"] == "anonymous"
    assert len(audit_rows(store)) <= 7


def test_failed_worker_auth_shares_the_ip_limit(store, monkeypatch):
    monkeypatch.setattr(main.auth_fail_limiter, "limit", 2)
    client = client_for("maefw_wrong")
    assert [client.post("/api/v1/worker/claim", json={}).status_code for _ in range(4)] == [401, 401, 429, 429]


def test_successful_requests_do_not_consume_the_failure_budget(store, monkeypatch):
    monkeypatch.setattr(main.auth_fail_limiter, "limit", 2)
    _, token = issue_api_token(store, "fine", (SCOPE_READ,))
    client = client_for(token)
    assert all(client.get("/api/v1/agents").status_code == 200 for _ in range(10))


def test_defaults_are_documented_values():
    assert main.SseSettings.reauth_seconds == 30.0
    assert env_positive_int("MAEF_RATE_LIMIT_PER_MINUTE_UNSET", 600) == 600


# --- SSE re-auth ------------------------------------------------------------------------------------------------


def _open_run(store):
    from test_auth import admit

    return admit(store)


def test_stream_closes_when_token_is_revoked_or_expires(store, monkeypatch):
    import threading

    monkeypatch.setattr(main.sse, "reauth_seconds", 0.05)
    monkeypatch.setattr(main.sse, "poll_seconds", 0.02)
    monkeypatch.setattr(main.sse, "max_seconds", 30.0)
    monkeypatch.setattr(main.sse, "keepalive_seconds", 0.05)
    monkeypatch.setattr(
        main, "runs", Runs(main.runs.definitions, store, execution_enabled=lambda: True, allow_dirty=lambda: True)
    )
    run_id = _open_run(store)
    for how in ("revoke", "expire"):
        token_id, token = issue_api_token(store, how, (SCOPE_READ,), timedelta(hours=1))
        client = client_for(token)
        lines: list[str] = []
        done = threading.Event()

        def read(client=client, lines=lines, done=done):
            with client.stream("GET", f"/api/v1/runs/{run_id}/events") as response:
                for line in response.iter_lines():
                    lines.append(line)
            done.set()

        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while not lines and time.monotonic() < deadline:
            time.sleep(0.02)
        assert lines and not done.is_set()  # open, and alive while the token is valid
        if how == "revoke":
            store.revoke_api_token(token_id)
        else:
            _set_expiry(store, token_id, (datetime.now(UTC) - timedelta(seconds=1)).isoformat())
        assert done.wait(5), f"stream stayed open after {how}"
        thread.join(2)


def test_stream_with_valid_token_stays_open_across_rechecks(store, monkeypatch):
    import threading

    monkeypatch.setattr(main.sse, "reauth_seconds", 0.02)
    monkeypatch.setattr(main.sse, "poll_seconds", 0.01)
    monkeypatch.setattr(main.sse, "keepalive_seconds", 0.02)
    monkeypatch.setattr(
        main, "runs", Runs(main.runs.definitions, store, execution_enabled=lambda: True, allow_dirty=lambda: True)
    )
    run_id = _open_run(store)
    _, token = issue_api_token(store, "steady", (SCOPE_READ,))
    lines: list[str] = []
    done = threading.Event()

    def read():
        with client_for(token).stream("GET", f"/api/v1/runs/{run_id}/events") as response:
            for line in response.iter_lines():
                lines.append(line)
        done.set()

    threading.Thread(target=read, daemon=True).start()
    time.sleep(0.5)
    assert not done.is_set() and len(lines) > 3  # many re-checks passed, keepalives kept flowing
    monkeypatch.setattr(main.sse, "max_seconds", 0.0)  # let the reader finish
    assert done.wait(5)


# --- bind guard --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "127.1.2.3", "::1", "localhost", "[::1]", "::ffff:127.0.0.1", " 127.0.0.1 "]
)
def test_loopback_binds_are_always_allowed(host):
    assert is_loopback_bind(host)
    check_bind(host, tls=False, environ={})


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "192.168.1.5", "10.0.0.1", "example.com", "", "128.0.0.1", "localhost.evil.com"]
)
def test_non_loopback_without_tls_is_refused(host):
    assert not is_loopback_bind(host)
    with pytest.raises(AuthError, match="MAEF_ALLOW_INSECURE_BIND=1"):
        check_bind(host, tls=False, environ={})


def test_bind_guard_overrides():
    check_bind("0.0.0.0", tls=True, environ={})
    check_bind("0.0.0.0", tls=False, environ={"MAEF_ALLOW_INSECURE_BIND": "1"})
    for value in ("0", "true", "yes", "", "1 "):
        with pytest.raises(AuthError):
            check_bind("0.0.0.0", tls=False, environ={"MAEF_ALLOW_INSECURE_BIND": value})


def test_bind_guard_reads_the_process_environment(monkeypatch):
    monkeypatch.delenv("MAEF_ALLOW_INSECURE_BIND", raising=False)
    with pytest.raises(AuthError):
        check_bind("0.0.0.0", tls=False)
    monkeypatch.setenv("MAEF_ALLOW_INSECURE_BIND", "1")
    check_bind("0.0.0.0", tls=False)


def test_api_command_refuses_insecure_bind_and_passes_tls_through(monkeypatch, capsys):
    import uvicorn

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append((a, k)))
    monkeypatch.delenv("MAEF_ALLOW_INSECURE_BIND", raising=False)
    assert cli.main(["api", "--host", "0.0.0.0"]) != 0
    assert "MAEF_ALLOW_INSECURE_BIND=1" in capsys.readouterr().err and calls == []

    assert cli.main(["api", "--host", "127.0.0.1", "--port", "9"]) == 0
    assert calls[-1][1]["host"] == "127.0.0.1" and calls[-1][1]["ssl_certfile"] is None

    assert cli.main(["api", "--host", "0.0.0.0", "--ssl-certfile", "c.pem", "--ssl-keyfile", "k.pem"]) == 0
    assert calls[-1][1]["ssl_certfile"] == "c.pem" and calls[-1][1]["ssl_keyfile"] == "k.pem"

    monkeypatch.setenv("MAEF_ALLOW_INSECURE_BIND", "1")
    assert cli.main(["api", "--host", "0.0.0.0"]) == 0


@pytest.fixture
def worker_api(store, monkeypatch):
    monkeypatch.setattr(
        main, "runs", Runs(main.runs.definitions, store, execution_enabled=lambda: True, allow_dirty=lambda: True)
    )
    return store


def test_blocked_ip_with_valid_credentials_still_works(worker_api, monkeypatch):
    from test_auth import HEARTBEAT, admit

    store = worker_api
    monkeypatch.setattr(main.auth_fail_limiter, "limit", 2)
    monkeypatch.setattr(main.token_limiter, "limit", 5)
    _, token = issue_api_token(store, "ok", (SCOPE_READ,))
    worker_token = issue_worker_credential(store, "wblock")
    admit(store)
    claim = client_for(worker_token).post("/api/v1/worker/claim", json={})
    assert claim.status_code == 200
    run_id, fencing = claim.json()["run_id"], claim.json()["fencing_token"]
    bad = client_for("maef_wrong")
    assert [bad.get("/api/v1/agents").status_code for _ in range(4)] == [401, 401, 429, 429]
    assert client_for("maefw_wrong").post("/api/v1/worker/claim", json={}).status_code == 429
    assert client_for(token).get("/api/v1/agents").status_code == 200
    heartbeat = client_for(worker_token).post(
        f"/api/v1/worker/runs/{run_id}/heartbeat", json={**HEARTBEAT, "fencing_token": fencing}
    )
    assert heartbeat.status_code == 200
    # Valid tokens keep their own per-token limit.
    statuses = [client_for(token).get("/api/v1/agents").status_code for _ in range(6)]
    assert statuses.count(429) >= 1 and statuses[0] == 200
