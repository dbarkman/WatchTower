"""OnFailure handler — records when a systemd unit gives up.

Invoked by systemd through a template unit when a service exhausts its restart
limit and enters the 'failed' state:

    # /etc/systemd/system/unit-down-alert@.service
    [Service]
    Type=oneshot
    WorkingDirectory=/path/to/WatchTower
    ExecStart=/path/to/WatchTower/.venv/bin/python -m watchtower.unit_down_alert %i

    # in the watched unit
    [Unit]
    OnFailure=unit-down-alert@%n.service

Log-only: it writes to stdout, which systemd captures into the journal
(journalctl -u 'unit-down-alert@*'). Notification belongs to the external
monitor — a failed unit makes /health/liveness return 503 once the restart
grace window has passed.

    python -m watchtower.unit_down_alert <unit-name>
"""
import socket
import sys


def main():
    unit = sys.argv[1] if len(sys.argv) > 1 else "unknown"
    host = socket.gethostname()
    msg = (f"\U0001f534 systemd unit '{unit}' entered FAILED state on {host} "
           f"(exhausted restart attempts). It is DOWN until someone restarts it.")
    print(msg)


if __name__ == "__main__":
    main()
