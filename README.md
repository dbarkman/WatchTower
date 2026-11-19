# WatchTower

Lightweight health monitoring for a small fleet of Linux servers. It answers three
questions with cron, flat files and one small web service:

- **Is this server healthy right now?** Health endpoints that an external monitor polls.
- **How is this server doing overall?** A daily report of local checks, sent to Discord.
- **Can this server reach its peers?** A remote monitor that logs consecutive failures.

There is no database, no agent and no message queue.

WatchTower is built for Rocky Linux and RHEL-family servers running systemd. Most checks
work on any modern Linux.

## Quick start

```bash
git clone https://github.com/dbarkman/WatchTower.git
cd WatchTower
uv sync

cp .env.example .env
cp config/checks.yaml.example config/checks.yaml
cp config/targets.yaml.example config/targets.yaml
```

Edit the three files for your server, then:

```bash
# The daily report, once
uv run python -m watchtower.report --config config/checks.yaml

# The health endpoints
uv run uvicorn watchtower.health:app --host 127.0.0.1 --port 8100
```

Run the tests with `uv run --extra dev pytest`.

## Health endpoints

`watchtower.health` is a FastAPI app. Every `/health` endpoint accepts `GET` and `HEAD` and
returns **200 when healthy and 503 on trouble**, so each one is a drop-in target for an
external monitor such as UptimeRobot. That monitor is the notification path: WatchTower's
intraday checks are log-only.

| Endpoint | What it reports |
|---|---|
| `/health` | One process is running (by `pgrep`) and one log file is fresh. With neither configured it is a basic liveness check. |
| `/health/daemon` | The same data with an `age_seconds` field, for heartbeat-style monitors. |
| `/health/liveness` | Every configured systemd unit is active and, where a log path is given, still writing its log. A unit must stay down past a grace window (150 seconds by default) before this reports 503, so a restart does not flap the monitor. |
| `/health/resources` | Resource exhaustion before a crash: disk and inode use on every block-device mount, swap saturation, low available memory, and a read-only root filesystem. |
| `/health/marker` | A frequent scheduled job is still succeeding: 503 when its success marker file is older than the allowed age. |
| `/stats` | Host and daemon vitals as JSON for a status dashboard. Requires a token when one is set, and answers 404 without it. |
| `POST /health/workstation` | Intake for a Mac's security posture, pushed weekly by `scripts/workstation-posture.sh`. See `scripts/README-workstation.md`. |

Keep the service on `127.0.0.1` and publish only the paths you need through your web
server:

```apache
<Location /health>
    ProxyPass http://127.0.0.1:8100/health
    ProxyPassReverse http://127.0.0.1:8100/health
    Require all granted
</Location>
```

### Environment variables

| Variable | Description | Default |
|---|---|---|
| `WATCHTOWER_PROCESS_NAME` | Process name for `/health`, matched with `pgrep -f` | *(skip check)* |
| `WATCHTOWER_LOG_PATH` | Log file whose freshness `/health` checks | *(skip check)* |
| `WATCHTOWER_STALE_SECONDS` | Max log age before `/health` reports stale | `300` |
| `WATCHTOWER_LIVENESS_CONFIG` | Path to the `checks.yaml` whose `service_liveness.units` feed `/health/liveness` | *(not configured)* |
| `WATCHTOWER_LIVENESS_GRACE_SEC` | How long a unit may be down before it counts | `150` |
| `WATCHTOWER_DISK_CRIT_PCT` | `/health/resources` disk threshold | `90` |
| `WATCHTOWER_INODE_CRIT_PCT` | `/health/resources` inode threshold | `90` |
| `WATCHTOWER_SWAP_CRIT_PCT` | `/health/resources` swap threshold | `85` |
| `WATCHTOWER_MEM_AVAIL_MIN_PCT` | `/health/resources` minimum available memory | `3` |
| `WATCHTOWER_MARKER` | Success-marker file for `/health/marker` | *(not configured)* |
| `WATCHTOWER_MARKER_MAX_AGE_MIN` | Max marker age in minutes | `5` |
| `WATCHTOWER_STATS_NAME` | Host label in `/stats` | hostname |
| `WATCHTOWER_STATS_UNITS` | Units `/stats` reports, as `unit=Label`, comma separated. Prefix a unit with `!` when it is expected to be stopped. | *(none)* |
| `WATCHTOWER_STATS_TOKEN` | Shared secret for `/stats`. Set one wherever the endpoint is reachable from the internet. | *(open)* |
| `WATCHTOWER_WORKSTATION_TOKEN` | Bearer token for the workstation intake | *(intake off)* |

### systemd service

```ini
[Unit]
Description=WatchTower Health Endpoint
After=network.target

[Service]
Type=simple
User=apache
WorkingDirectory=/var/www/html/WatchTower
ExecStart=/var/www/html/WatchTower/.venv/bin/uvicorn watchtower.health:app --host 127.0.0.1 --port 8100
Restart=always
RestartSec=5
Environment=WATCHTOWER_LIVENESS_CONFIG=/var/www/html/WatchTower/config/checks.yaml

[Install]
WantedBy=multi-user.target
```

Tokens belong in a root-only drop-in under `watchtower-health.service.d/`, not in the unit
file.

## Daily report

`watchtower.report` runs every check listed in `config/checks.yaml` and sends one digest
to Discord, sorted with the worst news first. Leave a check out of the file to skip it.

```bash
# 0 12 * * * cd /var/www/html/WatchTower && .venv/bin/python -m watchtower.report --config config/checks.yaml >> logs/report.log 2>&1
```

```
Server Health — app1 (2026-04-11)

🔴 OOM: 3 OOM kills in last 24h — victims: python3, python3
🔴 Services: 3/4 running — DOWN: myapp-worker

⚠️  Memory: RAM 430/3800 MB available | Swap 59% (298/512 MB)

✅ Disk: / 27%
✅ Auth: 8 failed SSH attempts (3 IPs)
✅ fail2ban: 3 jails active, 1 IPs currently banned
✅ SSL: example.com expires in 40d
✅ Process: my_daemon.py: 262 MB RSS

2 critical, 1 warnings, 5 OK
```

### Checks

| Check | What it does |
|---|---|
| `disk` | Partitions past a warning or critical percentage |
| `memory` | High swap use |
| `oom` | Out-of-memory kills in the last 24 hours |
| `services` | Expected systemd services are running, and no unit has failed |
| `service_liveness` | Units are active and their logs are fresh, to catch a wedged daemon |
| `process_rss` | Memory of named processes, to catch a leak before it causes an OOM kill |
| `auth` | Failed SSH attempts in `/var/log/secure` |
| `fail2ban` | Jail status and active bans |
| `ssl` | Certificates close to expiry, found under `/etc/letsencrypt/live/` |
| `uptime` | A server overdue for a reboot |
| `needs_restart` | Services still running code that has since been patched on disk |
| `job_stamps` | Scheduled jobs that have stopped succeeding (see below) |
| `cve_advisories` | Security advisories from `dnf` that stay pending past a set time |
| `dep_audit` | Results of the weekly `pip-audit` and `npm audit` scan of every project on the box |
| `eol` | Platform components approaching end of life |
| `lynis` | A drop in the lynis hardening index, or a new warning |
| `workstation` | The pushed Mac posture: disk encryption, firewall, screen lock, pending updates |
| `wallets` | On-chain balances on any EVM chain falling below a threshold |

`config/checks.yaml.example` documents every option.

### Job stamps

A cron job nobody checks the success of can fail silently for weeks. `scripts/wt-stamp`
wraps a command and touches a stamp file only when it exits 0:

```bash
20 8 * * * root /usr/local/bin/wt-stamp nightly-backup /usr/local/sbin/nightly-backup
```

The `job_stamps` check reads those stamps and reports any that are stale or missing.

## Remote monitor

`watchtower.monitor` checks health endpoints on other servers and logs when one fails
several times in a row. It keeps a failure counter per target under `state/`.

```bash
# One target
uv run python -m watchtower.monitor --url https://example.com/health --name "Web server"

# Every target in the config
uv run python -m watchtower.monitor --config config/targets.yaml

# * * * * * cd /var/www/html/WatchTower && .venv/bin/python -m watchtower.monitor --config config/targets.yaml >> logs/monitor.log 2>&1
```

```yaml
targets:
  - name: "Web server"
    url: "https://example.com/health"
    failure_threshold: 2    # consecutive failures before it is logged as down
    timeout: 10             # seconds
```

## Backups and hardening

`deploy/` and `scripts/` hold the system files that go with the checks: encrypted nightly
MariaDB dumps with an off-site copy to a peer server, a fail2ban jail that bans on request
volume, and the cron entries for the weekly vulnerability and lynis scans.
[deploy/README.md](deploy/README.md) says what installs where.

## Layout

```
WatchTower/
├── watchtower/
│   ├── health.py           # Health endpoints (FastAPI)
│   ├── report.py           # Daily report
│   ├── monitor.py          # Remote monitor
│   ├── stats.py            # Host vitals for /stats
│   ├── dep_audit_scan.py   # Weekly dependency scan
│   ├── unit_down_alert.py  # systemd OnFailure handler
│   ├── alerts.py           # Discord
│   └── checks/             # One module per check
├── config/                 # Example configs; your own stay untracked
├── deploy/                 # cron, fail2ban and backup config
├── scripts/                # Backup, stamp and workstation scripts
├── state/                  # Counters and scan results (created as needed)
└── logs/                   # Cron output (created as needed)
```

## License

MIT. See [LICENSE](LICENSE).
