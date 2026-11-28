# Server deployment

System files that every server in the fleet installs from this repo. The
repo is the source of truth: change a file here, commit, push, `git pull` on the
server, then re-copy it into place. Never edit the installed copy.

Per-server values stay on the server and are not in the repo:
`config/checks.yaml`, `config/targets.yaml`, `/etc/mariadb-backup.conf`,
`/etc/mariadb-backup.key`, and the `watchtower-health.service.d/` drop-ins.

## What goes where

| Repo file | Installed at | Owner / mode |
|---|---|---|
| `scripts/wt-stamp` | `/usr/local/bin/wt-stamp` | root 0755 |
| `scripts/mariadb-backup` | `/usr/local/sbin/mariadb-backup` | root 0700 |
| `deploy/cron.d/mariadb-backup` | `/etc/cron.d/mariadb-backup` | root 0644 |
| `deploy/cron.d/watchtower-vuln` | `/etc/cron.d/watchtower-vuln` | root 0644 |
| `scripts/backup-offsite` | `/usr/local/sbin/backup-offsite` | root 0700 |
| `deploy/cron.d/backup-offsite` | `/etc/cron.d/backup-offsite` | root 0644 |
| `deploy/fail2ban/filter.d/apache-ratelimit.conf` | `/etc/fail2ban/filter.d/` | root 0644 |
| `deploy/fail2ban/jail.d/apache-ratelimit.local` | `/etc/fail2ban/jail.d/` | root 0644 |
| `scripts/overflow_sampler.sh` | runs in place from root's crontab: `* * * * * /var/www/html/WatchTower/scripts/overflow_sampler.sh` | — |

## Install or update

```bash
cd /var/www/html/WatchTower && sudo -u apache git pull
sudo install -o root -g root -m 0755 scripts/wt-stamp /usr/local/bin/wt-stamp
sudo install -o root -g root -m 0700 scripts/mariadb-backup /usr/local/sbin/mariadb-backup
sudo install -o root -g root -m 0700 scripts/backup-offsite /usr/local/sbin/backup-offsite
sudo install -o root -g root -m 0644 deploy/cron.d/mariadb-backup deploy/cron.d/watchtower-vuln deploy/cron.d/backup-offsite /etc/cron.d/
sudo install -o root -g root -m 0644 deploy/fail2ban/filter.d/apache-ratelimit.conf /etc/fail2ban/filter.d/
sudo install -o root -g root -m 0644 deploy/fail2ban/jail.d/apache-ratelimit.local /etc/fail2ban/jail.d/
sudo fail2ban-client reload
```

## First-time setup on a new server

- `sudo dnf install -y lynis rsync`
- `/usr/local/bin/uv` and `/usr/local/bin/uvx`, and `/var/cache/uv` owned by
  apache, so `dep_audit_scan` can run uv as apache.
- Backup key: `sudo sh -c 'umask 077; openssl rand -base64 32 > /etc/mariadb-backup.key'`.
  Store a copy in your password manager; without it the dumps cannot be restored, and the
  peer server only holds ciphertext.
- `/etc/mariadb-backup.conf` from `deploy/mariadb-backup.conf.example`, root 0600.
- `config/checks.yaml`: enable `job_stamps`, `cve_advisories`, `dep_audit`,
  `eol` and `lynis` (see `config/checks.yaml.example`).

## Off-site copy between servers

Each server pushes its encrypted dumps to a peer: with two servers, each to the other.
The two servers must be able to reach each other over SSH.

On the **sending** server:

```bash
sudo ssh-keygen -t ed25519 -N '' -C "backup-offsite@$(hostname -s)" -f /root/.ssh/backup-offsite
# Pin the peer's host key, read from the peer itself, never from ssh-keyscan alone:
echo "<peer-ip> $(ssh <peer> cat /etc/ssh/ssh_host_ed25519_key.pub | cut -d' ' -f1,2)" \
  | sudo tee /root/.ssh/backup-offsite.known_hosts
```

On the **receiving** server:

```bash
sudo install -m 0755 /usr/share/doc/rsync/support/rrsync /usr/local/bin/rrsync
sudo useradd --system --home-dir /var/backups/offsite --create-home --shell /bin/bash backupsync
sudo install -d -o backupsync -g backupsync -m 0700 /var/backups/offsite/<sender-name> /var/backups/offsite/.ssh
# One line per sender; rrsync -wo = write-only, confined to that one directory:
echo 'restrict,from="<sender-ip>",command="/usr/local/bin/rrsync -wo /var/backups/offsite/<sender-name>" <sender public key>' \
  | sudo -u backupsync tee -a /var/backups/offsite/.ssh/authorized_keys
sudo chmod 600 /var/backups/offsite/.ssh/authorized_keys
```

The account is locked (no password), so it is reachable only through that key.
File trees in `OFFSITE_FILES` land unencrypted in
`/var/backups/offsite/<sender-name>/files-<name>/`, mirrored nightly.
Restore from the peer by copying `/var/backups/offsite/<sender-name>/<date>/`
back with root on the peer, then decrypting with the sender's key (see the
restore line in `scripts/mariadb-backup`).
