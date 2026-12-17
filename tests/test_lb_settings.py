import pytest

from lb_settings import _SPEC, RESTART_ONLY, Settings


@pytest.fixture(autouse=True)
def _clear_setting_env(monkeypatch):
    """Resolution reads the real environment, and the Docker image this runs
    in may export some of these. Clear them so each test controls its own
    inputs -- except where it sets one deliberately."""
    for env_var, _, _ in _SPEC.values():
        monkeypatch.delenv(env_var, raising=False)


def test_defaults_when_nothing_is_configured():
    s = Settings()
    s.load({})

    assert s.rate_limit_requests == 100
    assert s.lb_max_attempts == 3
    assert s.lb_upstream_verify_tls is True
    assert s.health_ready_min_backends is None
    assert s.health_ready_backends == frozenset()


def test_file_supplies_values():
    s = Settings()
    s.load({"rate_limit_requests": 7, "lb_upstream_verify_tls": False})

    assert s.rate_limit_requests == 7
    assert s.lb_upstream_verify_tls is False


def test_env_overrides_the_file(monkeypatch):
    """The whole point of the precedence order: a deployment already setting
    env vars keeps its behavior after settings moved into the file."""
    monkeypatch.setenv("RATE_LIMIT_REQUESTS", "999")
    s = Settings()
    s.load({"rate_limit_requests": 7})

    assert s.rate_limit_requests == 999


def test_empty_env_var_does_not_shadow_the_file(monkeypatch):
    """An exported-but-empty variable is a deployment accident, not an
    intentional override -- it must not beat a real file value."""
    monkeypatch.setenv("RATE_LIMIT_REQUESTS", "")
    s = Settings()
    s.load({"rate_limit_requests": 7})

    assert s.rate_limit_requests == 7


@pytest.mark.parametrize(
    "raw,expected",
    [("true", True), ("True", True), ("TRUE", True), ("false", False), ("anything", False)],
)
def test_bool_coercion_from_env_strings(monkeypatch, raw, expected):
    monkeypatch.setenv("LB_UPSTREAM_HTTP2", raw)
    s = Settings()
    s.load({})
    assert s.lb_upstream_http2 is expected


def test_list_setting_from_either_form(monkeypatch):
    from_file = Settings()
    from_file.load({"health_ready_backends": ["canary", "edge"]})
    assert from_file.health_ready_backends == frozenset({"canary", "edge"})

    monkeypatch.setenv("HEALTH_READY_BACKENDS", "canary, edge")
    from_env = Settings()
    from_env.load({})
    assert from_env.health_ready_backends == frozenset({"canary", "edge"})


def test_invalid_value_fails_loud_naming_the_source():
    s = Settings()
    with pytest.raises(ValueError, match="rate_limit_requests"):
        s.load({"rate_limit_requests": "not-a-number"})


def test_unknown_key_is_reported_not_silently_ignored(caplog):
    s = Settings()
    with caplog.at_level("WARNING"):
        s.load({"rate_limti_requests": 7})  # typo

    assert "rate_limti_requests" in caplog.text


# ── restart-only reporting ───────────────────────────────────────────────── #


def test_restart_only_change_is_reported_once(caplog):
    s = Settings()
    s.load({"modsecurity_enabled": True})

    with caplog.at_level("WARNING"):
        reported = s.note_file_reload({"modsecurity_enabled": False})
    assert reported == ["modsecurity_enabled"]
    assert "next restart" in caplog.text

    # Same value again -- already recorded, so no repeat on every poll tick.
    caplog.clear()
    with caplog.at_level("WARNING"):
        assert s.note_file_reload({"modsecurity_enabled": False}) == []
    assert caplog.text == ""


def test_live_key_change_is_not_warned_about():
    s = Settings()
    s.load({"rate_limit_requests": 100})

    assert s.note_file_reload({"rate_limit_requests": 50}) == []


def test_restart_only_names_are_real_settings():
    s = Settings()
    s.load({})
    for key in RESTART_ONLY:
        assert hasattr(s, key), f"{key} in RESTART_ONLY but not a setting"
