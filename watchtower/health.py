#!/usr/bin/env python3
"""
Health Endpoint
===============
Lightweight HTTP health endpoint that any server can expose.
Checks whether a configured process is running and its log is fresh.

Usage:
  uvicorn watchtower.health:app --host 127.0.0.1 --port 8100

Configure via environment variables:
  WATCHTOWER_PROCESS_NAME  — process name to check via pgrep (optional)
  WATCHTOWER_LOG_PATH      — log file to check freshness (optional)
  WATCHTOWER_STALE_SECONDS — max log age before "stale" (default: 300)
"""
import hmac
import json
import logging
import os
import subprocess
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from watchtower import stats as _stats

logger = logging.getLogger(__name__)

app = FastAPI()

PROCESS_NAME = os.getenv('WATCHTOWER_PROCESS_NAME', '')
LOG_PATH = os.getenv('WATCHTOWER_LOG_PATH', '')
STALE_THRESHOLD = int(os.getenv('WATCHTOWER_STALE_SECONDS', '300'))


def _process_running(name: str) -> bool | None:
    """Check if a process is running. Returns None if no process configured."""
    if not name:
        return None
    try:
        result = subprocess.run(['pgrep', '-f', name], capture_output=True, timeout=5)
        return result.returncode == 0
    except Exception:
        return False


def _log_age_seconds(path: str) -> float | None:
    """Get the age of a log file in seconds. Returns None if no log configured."""
    if not path:
        return None
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return None


@app.api_route('/health', methods=['GET', 'HEAD'])
def health():
    running = _process_running(PROCESS_NAME)
    age = _log_age_seconds(LOG_PATH)
    stale = age is not None and age > STALE_THRESHOLD

    # Healthy if: process check passes (or not configured) AND log is fresh (or not configured)
    process_ok = running is None or running is True
    log_ok = not stale
    healthy = process_ok and log_ok

    response = {'status': 'healthy' if healthy else 'unhealthy'}

    if running is not None:
        response['daemon_running'] = running
    if age is not None:
        response['log_age_seconds'] = round(age, 1)
        response['log_stale'] = stale

    return JSONResponse(
        status_code=200 if healthy else 503,
        content=response,
    )


@app.api_route('/health/daemon', methods=['GET', 'HEAD'])
def health_daemon():
    """Alias with age_seconds for compatibility with heartbeat-style monitors."""
    running = _process_running(PROCESS_NAME)
    age = _log_age_seconds(LOG_PATH)
    stale = age is not None and age > STALE_THRESHOLD

    process_ok = running is None or running is True
    log_ok = not stale
    healthy = process_ok and log_ok

    response = {'status': 'healthy' if healthy else 'unhealthy'}

    if age is not None:
        response['age_seconds'] = round(age, 1)
    if running is not None:
        response['daemon_running'] = running

    return JSONResponse(
        status_code=200 if healthy else 503,
        content=response,
    )


# --- Service liveness (systemd unit active + log fresh) ---------------------

LIVENESS_CONFIG = os.getenv('WATCHTOWER_LIVENESS_CONFIG', '')


@app.api_route('/health/liveness', methods=['GET', 'HEAD'])
def health_liveness():
    """Daemon liveness for external monitors (e.g. UptimeRobot).

    Reads the units under `checks.service_liveness.units` in the checks.yaml
    named by WATCHTOWER_LIVENESS_CONFIG. Returns 200 when every unit is up with
    a fresh log, 503 if any is down or wedged, and 200 'not-configured' when
    there are no units. The body carries only unit names and up/down summaries.

    Uses run_with_grace so a brief restart doesn't flap this endpoint — a unit
    must stay down past the grace window before we report 503. Its own
    grace-state file keeps this independent of the cron's grace state, which
    usually belongs to a different user.
    """
    from watchtower.checks import service_liveness, OK as _OK
    units = service_liveness.load_units(LIVENESS_CONFIG)
    if not units:
        return JSONResponse(status_code=200, content={'status': 'not-configured'})
    results = service_liveness.run_with_grace(
        {'units': units},
        state_path=service_liveness.DEFAULT_GRACE_STATE_ENDPOINT)
    healthy = all(r.status == _OK for r in results)
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            'status': 'healthy' if healthy else 'unhealthy',
            'units': {r.name: r.summary for r in results},
        },
    )


# --- Resource-exhaustion check (intraday runaway / pre-crash detection) -----

DISK_CRIT_PCT = float(os.getenv('WATCHTOWER_DISK_CRIT_PCT', '90'))
INODE_CRIT_PCT = float(os.getenv('WATCHTOWER_INODE_CRIT_PCT', '90'))
SWAP_CRIT_PCT = float(os.getenv('WATCHTOWER_SWAP_CRIT_PCT', '85'))
MEM_AVAIL_MIN_PCT = float(os.getenv('WATCHTOWER_MEM_AVAIL_MIN_PCT', '3'))


def _disk_pct(path: str = '/') -> float:
    import shutil
    try:
        u = shutil.disk_usage(path)
        return round(u.used / u.total * 100, 1)
    except Exception:
        return 0.0


def _inode_pct(path: str = '/') -> float:
    try:
        s = os.statvfs(path)
        if not s.f_files:
            return 0.0
        return round((s.f_files - s.f_ffree) / s.f_files * 100, 1)
    except Exception:
        return 0.0


def _mem_swap_pct():
    """Return (swap_used_pct, mem_available_pct) from /proc/meminfo."""
    try:
        info = {}
        with open('/proc/meminfo') as f:
            for line in f:
                k, _, v = line.partition(':')
                info[k] = int(v.strip().split()[0])  # kB
        mt, ma = info.get('MemTotal', 0), info.get('MemAvailable', 0)
        st, sf = info.get('SwapTotal', 0), info.get('SwapFree', 0)
        swap_used_pct = round((st - sf) / st * 100, 1) if st else 0.0
        mem_avail_pct = round(ma / mt * 100, 1) if mt else 100.0
        return swap_used_pct, mem_avail_pct
    except Exception:
        return 0.0, 100.0


def _root_readonly() -> bool:
    """True if / is mounted read-only (kernel remounts ro on serious FS/disk errors)."""
    try:
        with open('/proc/mounts') as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[1] == '/':
                    return 'ro' in parts[3].split(',')
    except Exception:
        pass
    return False


_REAL_FS = {'ext4', 'ext3', 'ext2', 'xfs', 'btrfs'}


def _real_mounts() -> list[str]:
    """Mount points backed by a real block-device filesystem (e.g. /, /var).
    Auto-adapts per server: one box may have separate / and /var disks, another just /."""
    mounts = []
    try:
        with open('/proc/mounts') as f:
            for line in f:
                dev, mp, fstype = line.split()[:3]
                if dev.startswith('/dev/') and fstype in _REAL_FS and mp not in mounts:
                    mounts.append(mp)
    except Exception:
        pass
    return mounts or ['/']


@app.api_route('/health/resources', methods=['GET', 'HEAD'])
def health_resources():
    """Intraday resource-exhaustion / pre-crash check for external monitors.

    Returns 503 the moment a runaway process pushes the box toward a crash —
    BETWEEN the daily WatchTower reports. Checks EVERY mounted disk (for example
    separate / and /var), plus swap saturation, severe memory pressure, and
    root filesystem remounted read-only. If the box is so far gone the endpoint
    can't respond, the monitor sees it down — also an alert. Body is only
    resource metrics (no other data).
    """
    swap_pct, mem_avail_pct = _mem_swap_pct()
    root_ro = _root_readonly()

    reasons = []
    disks = {}
    for mp in _real_mounts():
        d, i = _disk_pct(mp), _inode_pct(mp)
        disks[mp] = {'disk_pct': d, 'inode_pct': i}
        if d >= DISK_CRIT_PCT:
            reasons.append(f'disk {mp} {d}%>={DISK_CRIT_PCT}%')
        if i >= INODE_CRIT_PCT:
            reasons.append(f'inodes {mp} {i}%>={INODE_CRIT_PCT}%')
    if swap_pct >= SWAP_CRIT_PCT:
        reasons.append(f'swap {swap_pct}%>={SWAP_CRIT_PCT}%')
    if mem_avail_pct <= MEM_AVAIL_MIN_PCT:
        reasons.append(f'mem_avail {mem_avail_pct}%<={MEM_AVAIL_MIN_PCT}%')
    if root_ro:
        reasons.append('root filesystem READ-ONLY')

    critical = bool(reasons)
    return JSONResponse(
        status_code=503 if critical else 200,
        content={
            'status': 'critical' if critical else 'ok',
            'reasons': reasons,
            'disks': disks,
            'swap_pct': swap_pct,
            'mem_avail_pct': mem_avail_pct,
            'root_readonly': root_ro,
        },
    )


# --- Scheduled-job freshness (success marker) -------------------------------

MARKER = os.getenv('WATCHTOWER_MARKER', '')
MARKER_MAX_AGE_MIN = float(os.getenv('WATCHTOWER_MARKER_MAX_AGE_MIN', '5'))


@app.api_route('/health/marker', methods=['GET', 'HEAD'])
def health_marker():
    """Freshness of a frequent scheduled job, for external monitors.

    The job touches WATCHTOWER_MARKER on each SUCCESSFUL run (for a systemd
    unit, an ExecStartPost that only fires on exit 0). This returns 503 when
    that marker is older than WATCHTOWER_MARKER_MAX_AGE_MIN — i.e. the job has
    been failing, or its timer has stopped, for that long. 200 if fresh.
    Returns 200 'not-configured' where the marker isn't set.
    """
    if not MARKER:
        return JSONResponse(status_code=200, content={'status': 'not-configured'})
    try:
        age_min = (time.time() - os.stat(MARKER).st_mtime) / 60.0
    except OSError:
        return JSONResponse(
            status_code=503,
            content={'status': 'critical', 'reason': 'marker missing'})
    stale = age_min > MARKER_MAX_AGE_MIN
    return JSONResponse(
        status_code=503 if stale else 200,
        content={
            'status': 'critical' if stale else 'ok',
            'last_success_min_ago': round(age_min, 1),
            'max_age_min': MARKER_MAX_AGE_MIN,
        },
    )


# --- host + daemon vitals for a server-status dashboard ---------------------
# Unlike every other endpoint here, this one is often reachable from off-box
# (proxied by the web server), so it takes a shared secret. Where no token is
# configured the endpoint stays open — fine for a loopback-only host.
STATS_TOKEN = os.getenv('WATCHTOWER_STATS_TOKEN', '')


def _stats_authorized(request: Request) -> bool:
    if not STATS_TOKEN:
        return True
    sent = request.headers.get('x-watchtower-token', '')
    auth = request.headers.get('authorization', '')
    if not sent and auth.lower().startswith('bearer '):
        sent = auth[7:]
    # Constant-time compare: a naive == leaks the token a character at a time to
    # anyone who can measure the response.
    return hmac.compare_digest(sent, STATS_TOKEN)


@app.get('/stats')
def stats(request: Request):
    """Full host vitals for the dashboard. See :mod:`watchtower.stats`.

    Reuses this module's already-deployed mount/disk helpers rather than forking a
    second copy of that logic.
    """
    if not _stats_authorized(request):
        # 404, not 401: an unauthenticated caller should not learn the endpoint
        # exists.
        return JSONResponse(status_code=404, content={'detail': 'Not Found'})
    return _stats.collect_stats(_real_mounts, _disk_pct, _inode_pct)


# --- Workstation posture intake (macOS) -----------------------------------
# The laptop holds the SSH key to production, so its posture has to be asserted rather than
# assumed. It cannot be pulled (roaming, NAT, and the server must never hold
# workstation credentials), and SSH push is awkward now that the key carries a
# passphrase a launchd job cannot supply. So the laptop PUSHES here.
#
# Deliberately minimal attack surface: bearer token, fixed schema, size cap,
# and the only side effect possible is replacing one state file. No shell, no
# path from the payload to the filesystem.

WORKSTATION_TOKEN = os.getenv('WATCHTOWER_WORKSTATION_TOKEN', '')
WORKSTATION_STATE = os.getenv(
    'WATCHTOWER_WORKSTATION_STATE',
    '/var/www/html/WatchTower/state/workstation.json')
_MAX_BODY = 4096


class WorkstationPosture(BaseModel):
    """Strict schema — unknown fields are rejected, not stored."""
    model_config = ConfigDict(extra='forbid')

    hostname: str = Field(max_length=128)
    os_version: str = Field(max_length=64)
    filevault: bool
    firewall: bool
    screen_lock: bool
    updates_pending: int = Field(ge=0, le=9999)
    security_updates_pending: int = Field(ge=0, le=9999)


@app.post('/health/workstation')
async def workstation_intake(payload: WorkstationPosture, request: Request):
    if not WORKSTATION_TOKEN:
        return JSONResponse(status_code=503,
                            content={'status': 'intake not configured'})

    supplied = (request.headers.get('authorization') or '')
    if not supplied.startswith('Bearer '):
        return JSONResponse(status_code=401, content={'status': 'unauthorized'})
    if not hmac.compare_digest(supplied[7:], WORKSTATION_TOKEN):
        return JSONResponse(status_code=401, content={'status': 'unauthorized'})

    cl = request.headers.get('content-length')
    if cl and cl.isdigit() and int(cl) > _MAX_BODY:
        return JSONResponse(status_code=413, content={'status': 'payload too large'})

    # received_at is stamped SERVER-side: a laptop with a wrong clock must not be
    # able to make a stale report look fresh.
    record = payload.model_dump()
    record['received_at'] = time.time()
    try:
        os.makedirs(os.path.dirname(WORKSTATION_STATE), exist_ok=True)
        tmp = WORKSTATION_STATE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(record, f)
        os.replace(tmp, WORKSTATION_STATE)
    except OSError as e:
        logger.warning(f'workstation intake write failed: {e}')
        return JSONResponse(status_code=500, content={'status': 'write failed'})

    return JSONResponse(status_code=200, content={'status': 'recorded'})
