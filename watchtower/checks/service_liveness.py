"""Service liveness check.

Watches whether long-running daemons are actually up and still doing work:

  * `systemctl is-active` for each unit, and
  * log-file mtime freshness — a daemon that writes continuously (a heartbeat
    line every few minutes is enough) is caught when it is wedged but still
    running.

Units come from config, under `checks.service_liveness.units`:

    service_liveness:
      units:
        - name: "Queue worker"
          service: "myapp-worker"          # myapp-worker.service
          log_path: "/var/log/myapp/worker.log"
          max_log_age_min: 5
        - name: "Web app"
          service: "myapp-web"             # no log check: active is enough

Used three ways:
  * Daily report — one line per unit (up/down + log age).
  * The /health/liveness endpoint (health.py), for an external monitor to poll.
    This is the notification path.
  * Standalone cron (python -m watchtower.checks.service_liveness --config
    config/checks.yaml) — log-only. It records state changes for forensic
    history but sends no notifications; state is persisted so the log does not
    repeat on every tick.
"""
import argparse
import json
import os
import socket
import subprocess
import time

import yaml

from watchtower.checks import CheckResult, OK, WARNING, CRITICAL

_STATE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "state")
DEFAULT_STATE = os.path.join(_STATE_DIR, "service_liveness.json")
DEFAULT_REALERT_MIN = 30

# Restart grace: a daemon that drains before it restarts can read as DOWN for a
# minute or more, and without grace that flaps /health/liveness and whatever
# monitor polls it on every deploy. run_with_grace() suppresses a down state
# until it has persisted >= WATCHTOWER_LIVENESS_GRACE_SEC. The cron and the
# health endpoint usually run as different users, so each passes its OWN
# grace-state path and neither writes the other's.
DEFAULT_GRACE_SEC = 150
DEFAULT_GRACE_STATE = os.path.join(_STATE_DIR, "service_liveness_grace.json")              # cron
DEFAULT_GRACE_STATE_ENDPOINT = os.path.join(_STATE_DIR, "service_liveness_grace_ep.json")  # endpoint


def load_units(config_path: str | None) -> list[dict]:
    """Units from a checks.yaml file. Empty when there is no file or no units."""
    if not config_path:
        return []
    try:
        with open(config_path) as f:
            config = yaml.safe_load(f) or {}
    except OSError:
        return []
    section = (config.get("checks") or {}).get("service_liveness") or {}
    return section.get("units") or []


def _is_active(service: str) -> bool:
    try:
        out = subprocess.run(
            ["systemctl", "is-active", f"{service}.service"],
            capture_output=True, text=True, timeout=5,
        )
        return out.stdout.strip() == "active"
    except Exception:
        return False


def _log_age_min(log_path: str):
    try:
        return (time.time() - os.stat(log_path).st_mtime) / 60.0
    except Exception:
        return None


def _check_unit(unit: dict) -> CheckResult:
    name = unit["name"]
    service = unit["service"]
    if not _is_active(service):
        return CheckResult(name, CRITICAL, f"{service}.service NOT active — DOWN")

    log_path = unit.get("log_path")
    max_age = unit.get("max_log_age_min")
    if log_path and max_age:
        age = _log_age_min(log_path)
        if age is None:
            return CheckResult(name, WARNING, f"active, but log unreadable ({log_path})")
        if age > max_age:
            return CheckResult(
                name, CRITICAL,
                f"active but log stale {age:.0f}m (>{max_age}m) — possibly wedged")
        return CheckResult(name, OK, f"up, log {age:.1f}m fresh")
    return CheckResult(name, OK, "up")


def run(config: dict) -> list[CheckResult]:
    units = (config or {}).get("units") or []
    return [_check_unit(u) for u in units]


# --- state ---------------------------------------------------------------

def _load_state(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(path: str, state: dict):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(state, f)
    except Exception:
        pass


def run_with_grace(config: dict | None = None, grace_sec: float | None = None,
                   state_path: str | None = None) -> list[CheckResult]:
    """run(), but hold a newly-down unit as OK ('restarting Ns') until it has
    been continuously down >= grace_sec — then report the real down/wedged status.

    A recovery clears the timer immediately, so two restarts with an up-tick
    between them are two short events, not one long one. Each caller passes its
    own state_path (cron vs health endpoint) so there is no cross-user write
    conflict. A genuine outage still surfaces once it outlasts the grace window.
    """
    config = config or {}
    if grace_sec is None:
        grace_sec = float(os.getenv("WATCHTOWER_LIVENESS_GRACE_SEC", DEFAULT_GRACE_SEC))
    state_path = state_path or os.getenv("WATCHTOWER_LIVENESS_GRACE_STATE", DEFAULT_GRACE_STATE)

    results = run(config)
    state = _load_state(state_path)
    now = time.time()
    new_state = {}
    graced = []
    for r in results:
        if r.status == OK:
            graced.append(r)  # healthy -> drop down_since (not carried forward)
            continue
        down_since = state.get(r.name, {}).get("down_since") or now
        new_state[r.name] = {"down_since": down_since}
        down_for = now - down_since
        if down_for < grace_sec:
            graced.append(CheckResult(
                r.name, OK,
                f"restarting {down_for:.0f}s (<{grace_sec:.0f}s grace) — {r.summary}"))
        else:
            graced.append(r)
    _save_state(state_path, new_state)
    return graced


# --- cron entrypoint: state-change logging ---------------------------------

def _cron_main():
    from dotenv import load_dotenv
    load_dotenv()

    parser = argparse.ArgumentParser(description="WatchTower — service liveness (log-only)")
    parser.add_argument("--config", required=True, help="Path to checks.yaml")
    args = parser.parse_args()

    units = load_units(args.config)
    if not units:
        print("no units configured under checks.service_liveness.units")
        return

    state_path = os.getenv("WATCHTOWER_LIVENESS_STATE", DEFAULT_STATE)
    realert_min = float(os.getenv("WATCHTOWER_LIVENESS_REALERT_MIN", DEFAULT_REALERT_MIN))
    host = socket.gethostname()

    results = run_with_grace({"units": units})
    state = _load_state(state_path)
    now = time.time()
    new_state = {}

    for r in results:
        key = r.name
        healthy = r.status == OK
        prev = state.get(key, {})
        prev_healthy = prev.get("healthy", True)
        last_alert = prev.get("last_alert", 0)

        fire = None
        if healthy and not prev_healthy:
            fire = "recovered"
        elif not healthy and prev_healthy:
            fire = "down"
        elif not healthy and (now - last_alert) >= realert_min * 60:
            fire = "still-down"

        # Log-only: state transitions are printed for the cron's log file.
        # Notification belongs to whatever polls /health/liveness.
        if fire == "recovered":
            print(f"STATE-CHANGE recovered — {host} {r.name}: {r.summary}")
            last_alert = 0
        elif fire in ("down", "still-down"):
            print(f"STATE-CHANGE {fire} — {host} {r.name}: {r.summary}")
            last_alert = now

        new_state[key] = {"healthy": healthy, "last_alert": (last_alert if not healthy else 0)}
        print(f"{r.icon} {r.name}: {r.summary}")

    _save_state(state_path, new_state)


if __name__ == "__main__":
    _cron_main()
