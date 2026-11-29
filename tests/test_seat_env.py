"""Engine entry points undo only the proxy/CA environment installed by SeatSwap.

The in-place seat proxy (SeatSwap) is gone, but terminals started by an older engine still
carry its environment; every entry point must keep shedding it. ``seat_env`` below is a frozen
copy of the legacy writer, so these tests describe exactly what such a terminal inherits.
"""
import hashlib
import json

import pytest

from acctsw import cli, engine, procenv
from acctsw.procenv import SEAT_ENV_MARKER
from app import menubar

PROXY = "http://acctsw:seat-secret@127.0.0.1:50024"
CA_VARS = ("NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")


API_HOST = "api.anthropic.com"


def _routes_api(entry):
    host = entry.strip().lower()
    if host.startswith("[") or host.count(":") > 1:
        return False
    host = host.split(":", 1)[0].lstrip("*").lstrip(".")
    return bool(host) and (API_HOST == host or API_HOST.endswith("." + host))


def seat_env(base, *, proxy=PROXY):
    """The environment the removed SeatSwap.env() gave a proxied Claude child (frozen copy)."""
    base = dict(base)
    procenv.shed_seat_env(base)
    out = dict(base)
    overrides = {"HTTPS_PROXY": proxy, "https_proxy": proxy}
    overrides.update({key: f"/tmp/acctsw-ca-session/{key}.pem" for key in CA_VARS})
    out.update(overrides)
    parts = []
    for name in ("NO_PROXY", "no_proxy"):
        for item in str(out.get(name) or "").split(","):
            item = item.strip()
            if item and item not in parts and not _routes_api(item):
                parts.append(item)
    parts += [h for h in ("127.0.0.1", "localhost") if h not in parts]
    overrides["NO_PROXY"] = overrides["no_proxy"] = ",".join(parts)
    out.update(overrides)
    out[SEAT_ENV_MARKER] = json.dumps({
        name: {"original": base.get(name), "digest": hashlib.sha256(value.encode()).hexdigest()}
        for name, value in overrides.items()
    })
    return out


@pytest.mark.parametrize("base", [{"PATH": "/bin"}, {
    "PATH": "/bin", "HTTPS_PROXY": "http://user:pw@proxy.corp:8080",
    "https_proxy": "", "NO_PROXY": "api.anthropic.com,internal.corp",
    "no_proxy": "lower.corp", **{key: f"/corp/{key}.pem" for key in CA_VARS},
}])
def test_marker_round_trip_restores_exact_user_environment(base):
    inherited = seat_env(base)
    assert "ACCTSW_SEAT_ENV" in inherited
    assert "seat-secret" not in inherited["ACCTSW_SEAT_ENV"]
    assert procenv.shed_seat_env(inherited) is True
    assert inherited == base
    assert procenv.shed_seat_env(inherited) is False


@pytest.mark.parametrize("key", ["HTTPS_PROXY", "NO_PROXY", *CA_VARS])
def test_changed_current_values_survive_marker_cleanup(key):
    inherited = seat_env({})
    inherited[key] = "/bundle/openssl.ca/cert.pem" if key in CA_VARS else "user-changed"
    procenv.shed_seat_env(inherited)
    assert inherited == {key: "/bundle/openssl.ca/cert.pem" if key in CA_VARS else "user-changed"}


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
def test_legacy_cleanup_is_structural_and_preserves_user_ca_and_no_proxy(host):
    proxy = f"http://acctsw:legacy-secret@{host}:50024"
    inherited = {key: proxy for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")}
    inherited.update({"NO_PROXY": "127.0.0.1,localhost", "SSL_CERT_FILE": "/bundle/openssl.ca/cert.pem",
                      "NODE_EXTRA_CA_CERTS": "/tmp/acctsw-ca-old/node.pem",
                      "REQUESTS_CA_BUNDLE": "/tmp/acctsw-ca-old/full.pem",
                      "CURL_CA_BUNDLE": "/tmp/acctsw-ca-old/full.pem"})
    assert procenv.shed_seat_env(inherited) is True
    assert inherited == {"NO_PROXY": "127.0.0.1,localhost", "SSL_CERT_FILE": "/bundle/openssl.ca/cert.pem"}


@pytest.mark.parametrize("proxy", ["http://proxy.corp:8080", "http://user:pw@10.0.0.5:3128",
    "http://acctsw:pw@proxy.corp:8080", "https://acctsw:pw@127.0.0.1:50024",
    "http://user:pw@127.0.0.1:50024", "http://acctsw:pw@127.0.0.1.evil.test:50024",
    "http://acctsw@[::1", "not a URL"])
def test_legacy_cleanup_keeps_other_proxies_and_user_certificates(proxy):
    original = {"HTTPS_PROXY": proxy, "SSL_CERT_FILE": "/corp/cert.pem"}
    inherited = dict(original)
    assert procenv.shed_seat_env(inherited) is False
    assert inherited == original


def test_legacy_cleanup_keeps_unrelated_all_proxy():
    inherited = {"HTTPS_PROXY": PROXY, "ALL_PROXY": "socks5://user:pw@localhost:9000"}
    procenv.shed_seat_env(inherited)
    assert inherited == {"ALL_PROXY": "socks5://user:pw@localhost:9000"}


@pytest.mark.parametrize("marker", ["{", "null", "[]", json.dumps({"PATH": {"original": None}})])
def test_malformed_marker_never_breaks_startup_or_changes_unrelated_variables(marker):
    inherited = {"ACCTSW_SEAT_ENV": marker, "PATH": "/bin", "HTTPS_PROXY": PROXY}
    procenv.shed_seat_env(inherited)
    assert inherited == {"PATH": "/bin"}


def test_cli_sheds_before_context_creation(ctx, monkeypatch):
    inherited = seat_env({"PATH": "/bin", "HTTPS_PROXY": "http://proxy.corp:8080"})
    monkeypatch.setattr(cli.os, "environ", inherited)

    def default():
        assert inherited == {"PATH": "/bin", "HTTPS_PROXY": "http://proxy.corp:8080"}
        return ctx

    monkeypatch.setattr(cli.Context, "default", default)
    assert cli.main(["list"]) == 0


def test_app_sheds_before_even_checking_native_dependencies(monkeypatch):
    inherited = seat_env({"PATH": "/bin"})
    monkeypatch.setattr(menubar.os, "environ", inherited)
    monkeypatch.setattr(menubar, "objc", None)
    assert menubar.main() == 1
    assert inherited == {"PATH": "/bin"}


def test_update_helper_gets_explicitly_shed_environment(monkeypatch):
    inherited = seat_env({"HTTPS_PROXY": "http://proxy.corp:8080", "PYTHONHOME": "/bundle/python"})
    monkeypatch.setattr(menubar.os, "environ", inherited)
    seen = []
    monkeypatch.setattr(menubar.subprocess, "Popen", lambda argv, **kw: seen.append((argv, kw)))
    log = object()
    menubar.spawn_update_helper(["/bin/sh", "helper.sh"], log)
    (argv, kw), = seen
    assert argv == ["/bin/sh", "helper.sh"]
    assert kw["env"] == {"HTTPS_PROXY": "http://proxy.corp:8080", "DO_NOT_TRACK": "1"}
    assert kw["start_new_session"] is True and kw["close_fds"] is True
    assert kw["stdout"] is kw["stderr"] is log
    assert inherited["HTTPS_PROXY"] == PROXY


def test_nested_child_sheds_back_to_the_users_proxy():
    base = {"PATH": "/bin", "HTTPS_PROXY": "http://proxy.corp:8080",
            "NO_PROXY": "internal.corp", "SSL_CERT_FILE": "/corp/ca.pem"}
    outer = seat_env(base)
    before = dict(outer)
    inner_proxy = "http://acctsw:inner-secret@127.0.0.1:50025"
    child = seat_env(outer, proxy=inner_proxy)
    assert child["HTTPS_PROXY"] == child["https_proxy"] == inner_proxy
    assert procenv.shed_seat_env(child) is True
    assert child == base
    assert outer == before


@pytest.mark.parametrize("environ, expected", [
    ({}, False),
    ({"PATH": "/bin", "HTTPS_PROXY": "http://proxy.corp:8080"}, False),
    ({"ACCTSW_SEAT_ENV": "{}"}, True),
    ({"HTTPS_PROXY": PROXY}, True),
    ({"HTTPS_PROXY": PROXY, "ALL_PROXY": PROXY}, True),
    ({"https_proxy": PROXY, "all_proxy": PROXY}, True),
    *[({key: f"/tmp/acctsw-ca-legacy/{key}.pem"}, True) for key in CA_VARS],
])
def test_shed_return_value_reports_whether_the_environment_changed(environ, expected):
    before = dict(environ)
    assert procenv.shed_seat_env(environ) is expected
    assert (environ != before) is expected
    assert procenv.shed_seat_env(environ) is False


@pytest.mark.parametrize("warning,ids", [
    ({"kind": "sessions", "severity": "soft", "text": "older but safe", "notify_ids": ["codex:7"]}, set()),
    ({"kind": "sessions", "severity": "hard", "text": "started 19:23", "notify_ids": ["codex:9"]},
     {("sessions", "codex:9")}),
    ({"kind": "sessions", "severity": "hard", "text": "no unsafe terminals", "notify_ids": []}, set()),
    ({"kind": "sessions", "text": "no severity from an older bridge"},
     {("sessions", "no severity from an older bridge")}),
    ({"kind": "app", "severity": "hard", "text": "out of date"}, {("app", "out of date")}),
    ({"kind": "wrapper", "severity": "hard", "text": "out of date"}, {("wrapper", "out of date")}),
    ({"kind": "wrapper", "severity": "hard", "text": ""}, set()),
    (None, set()),
])
def test_only_hard_drift_warnings_toast_and_sessions_dedupe_on_their_terminals(warning, ids):
    remembered = set()
    assert menubar.engine_warning_toast(warning, remembered) == (bool(ids), ids)
    assert remembered == set(), "the helper must be pure"
    assert menubar.engine_warning_toast(warning, ids) == (False, set())


def test_a_hopping_session_does_not_retoast_when_its_start_time_moves():
    first = {"kind": "sessions", "severity": "hard", "notify_ids": ["codex:7"], "text": "started 19:23"}
    later = {**first, "text": "started 19:41"}
    should_notify, remembered = menubar.engine_warning_toast(first, set())
    assert should_notify
    assert menubar.engine_warning_toast(later, remembered) == (False, set())


def test_session_notifications_remember_unsafe_terminals_individually():
    safe = {"tool": "claude", "pid": 7, "engine": "1.13.0"}
    unsafe = {"tool": "codex", "pid": 9, "engine": "1.3.0"}
    newcomer = {"tool": "claude", "pid": 10, "engine": None}
    remembered = set()
    for sessions, expected in [
        ([safe, unsafe], {("sessions", "codex:9")}),
        ([unsafe], set()),  # closing a safe terminal is quiet
        ([{**safe, "pid": 8}, unsafe], set()),  # opening a safe terminal is quiet
        ([unsafe, newcomer], {("sessions", "claude:10")}),
        ([newcomer], set()),  # closing an unsafe terminal is also quiet
        ([newcomer, unsafe], set()),  # each identity stays remembered
        ([safe], set()),
        ([{**unsafe, "pid": 11}], {("sessions", "codex:11")}),
        ([{**unsafe, "tool": "claude"}], {("sessions", "claude:9")}),
    ]:
        warning, = engine.drift_warnings(None, sessions)
        assert menubar.engine_warning_toast(warning, remembered) == (bool(expected), expected)
        remembered.update(expected)
