"""Service liveness — units come from config, and a restart must not flap."""
import importlib
import os
import time

import pytest
from fastapi.testclient import TestClient

from watchtower.checks import CRITICAL, OK, WARNING, service_liveness


@pytest.fixture
def active(monkeypatch):
    """Control which services `systemctl is-active` reports as running."""
    running = set()
    monkeypatch.setattr(service_liveness, "_is_active", lambda service: service in running)
    return running


def _write_config(tmp_path, body):
    path = tmp_path / "checks.yaml"
    path.write_text(body)
    return str(path)


UNITS_YAML = """
checks:
  service_liveness:
    units:
      - name: "Queue worker"
        service: "myapp-worker"
      - name: "Web app"
        service: "myapp-web"
"""


# --- run -----------------------------------------------------------------

def test_no_units_configured_reports_nothing(active):
    assert service_liveness.run({}) == []
    assert service_liveness.run({"units": []}) == []


def test_inactive_unit_is_critical(active):
    results = service_liveness.run({"units": [{"name": "Worker", "service": "myapp-worker"}]})
    assert [r.status for r in results] == [CRITICAL]
    assert "myapp-worker.service NOT active" in results[0].summary


def test_active_unit_without_log_is_ok(active):
    active.add("myapp-worker")
    results = service_liveness.run({"units": [{"name": "Worker", "service": "myapp-worker"}]})
    assert [(r.status, r.summary) for r in results] == [(OK, "up")]


def test_fresh_log_is_ok_and_stale_log_is_critical(active, tmp_path):
    active.add("myapp-worker")
    log = tmp_path / "worker.log"
    log.write_text("heartbeat\n")
    unit = {"name": "Worker", "service": "myapp-worker",
            "log_path": str(log), "max_log_age_min": 5}

    assert service_liveness.run({"units": [unit]})[0].status == OK

    old = time.time() - 20 * 60
    os.utime(log, (old, old))
    stale = service_liveness.run({"units": [unit]})[0]
    assert stale.status == CRITICAL
    assert "possibly wedged" in stale.summary


def test_unreadable_log_is_a_warning(active, tmp_path):
    active.add("myapp-worker")
    unit = {"name": "Worker", "service": "myapp-worker",
            "log_path": str(tmp_path / "missing.log"), "max_log_age_min": 5}
    assert service_liveness.run({"units": [unit]})[0].status == WARNING


# --- config loading ------------------------------------------------------

def test_load_units_reads_the_checks_file(tmp_path):
    units = service_liveness.load_units(_write_config(tmp_path, UNITS_YAML))
    assert [u["service"] for u in units] == ["myapp-worker", "myapp-web"]


def test_load_units_is_empty_without_a_file_or_section(tmp_path):
    assert service_liveness.load_units("") == []
    assert service_liveness.load_units(str(tmp_path / "nope.yaml")) == []
    assert service_liveness.load_units(_write_config(tmp_path, "checks:\n  disk: {}\n")) == []


# --- restart grace -------------------------------------------------------

def test_grace_holds_a_new_outage_then_reports_it(active, tmp_path):
    state = str(tmp_path / "grace.json")
    config = {"units": [{"name": "Worker", "service": "myapp-worker"}]}

    first = service_liveness.run_with_grace(config, grace_sec=150, state_path=state)
    assert first[0].status == OK
    assert first[0].summary.startswith("restarting")

    # The same outage, seen with no grace left, is reported as down.
    later = service_liveness.run_with_grace(config, grace_sec=0, state_path=state)
    assert later[0].status == CRITICAL


def test_recovery_clears_the_grace_timer(active, tmp_path):
    state = str(tmp_path / "grace.json")
    config = {"units": [{"name": "Worker", "service": "myapp-worker"}]}

    service_liveness.run_with_grace(config, grace_sec=150, state_path=state)
    active.add("myapp-worker")
    assert service_liveness.run_with_grace(config, grace_sec=150, state_path=state)[0].status == OK
    assert service_liveness._load_state(state) == {}


# --- /health/liveness ----------------------------------------------------

def _client(monkeypatch, tmp_path, config_path):
    monkeypatch.setenv("WATCHTOWER_LIVENESS_CONFIG", config_path)
    import watchtower.health as health
    importlib.reload(health)
    monkeypatch.setattr(service_liveness, "DEFAULT_GRACE_STATE_ENDPOINT",
                        str(tmp_path / "grace_ep.json"))
    return TestClient(health.app)


def test_endpoint_is_not_configured_without_units(monkeypatch, tmp_path, active):
    resp = _client(monkeypatch, tmp_path, "").get("/health/liveness")
    assert resp.status_code == 200
    assert resp.json() == {"status": "not-configured"}


def test_endpoint_is_healthy_when_every_unit_is_up(monkeypatch, tmp_path, active):
    active.update({"myapp-worker", "myapp-web"})
    resp = _client(monkeypatch, tmp_path, _write_config(tmp_path, UNITS_YAML)).get("/health/liveness")
    assert resp.status_code == 200
    assert resp.json() == {"status": "healthy",
                           "units": {"Queue worker": "up", "Web app": "up"}}


def test_endpoint_reports_503_once_the_grace_window_has_passed(monkeypatch, tmp_path, active):
    active.add("myapp-web")
    monkeypatch.setenv("WATCHTOWER_LIVENESS_GRACE_SEC", "0")
    resp = _client(monkeypatch, tmp_path, _write_config(tmp_path, UNITS_YAML)).get("/health/liveness")
    assert resp.status_code == 503
    assert resp.json()["status"] == "unhealthy"
    assert "NOT active" in resp.json()["units"]["Queue worker"]


# --- /health/marker ------------------------------------------------------

def _marker_client(monkeypatch, marker, max_age="5"):
    monkeypatch.setenv("WATCHTOWER_MARKER", marker)
    monkeypatch.setenv("WATCHTOWER_MARKER_MAX_AGE_MIN", max_age)
    import watchtower.health as health
    importlib.reload(health)
    return TestClient(health.app)


def test_marker_not_configured(monkeypatch):
    resp = _marker_client(monkeypatch, "").get("/health/marker")
    assert resp.status_code == 200
    assert resp.json() == {"status": "not-configured"}


def test_marker_fresh_stale_and_missing(monkeypatch, tmp_path):
    marker = tmp_path / "last-success"
    marker.write_text("")
    assert _marker_client(monkeypatch, str(marker)).get("/health/marker").status_code == 200

    old = time.time() - 30 * 60
    os.utime(marker, (old, old))
    stale = _marker_client(monkeypatch, str(marker)).get("/health/marker")
    assert stale.status_code == 503
    assert stale.json()["status"] == "critical"

    missing = _marker_client(monkeypatch, str(tmp_path / "gone")).get("/health/marker")
    assert missing.status_code == 503
    assert missing.json()["reason"] == "marker missing"
