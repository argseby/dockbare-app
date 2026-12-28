# Dockbare 3 — Design

Dockbare backs up Docker volumes to local storage and mirrors them to one or more
remote servers (S3-compatible storage / SFTP / FTPS / FTP), optionally encrypted with a system-wide key.
It can recover a wiped host by reading the remote structure and restoring volumes
by name.

## Goals of the rewrite

| # | Requirement | Design decision |
|---|-------------|-----------------|
| 1 | Own authentication, "bullet proof" | Admin login (user + password from `.env`, optional TOTP second factor), server-side sessions in SQLite with idle + absolute expiry, scrypt password hashing, per-IP login throttling with lockout, `HttpOnly`/`SameSite=Strict` cookies, CSRF defence through a required custom header, strict CSP with no third-party assets, security headers. |
| 2 | Multiple upload targets | "Remotes": any number of S3/SFTP/FTPS/FTP targets. Each schedule and each manual backup picks the remotes it uploads to. Each backup tracks upload status per remote. |
| 3 | Recovery mode | Recovery page scans a remote, lists every volume/backup found there, compares with local Docker volumes and containers, and restores selected backups (download → verify → stop containers → clear → extract → restart). Missing volumes can be created. Only the volume name has to match. |
| 4 | Security bugs | Volume names are validated against Docker (previously an unvalidated name reached `docker run -v name:/data` and `rm -rf`). Paths are canonicalised and confined to the backup dir. No `docker` CLI, no `BACKUP_HOST_DIR` host-path hack; the Docker Engine archive API streams the data through the app. No CDN assets. Secrets never leave the server; remote credentials are encrypted at rest. Production WSGI server instead of the Flask dev server. |
| 5 | UI | New single-page UI (vanilla JS, no build step): sidebar navigation, light/dark theme, dashboard, volumes & backups, schedules, remotes, recovery, reports, activity, settings. |
| 6 | Encryption | Streaming authenticated encryption (AES-256-GCM, 1 MiB chunks, scrypt-derived master key from `DOCKBARE_ENCRYPTION_KEY`). Files are encrypted locally *before* upload, so remotes only ever see ciphertext. A standalone CLI (`python -m dockbare decrypt`) can decrypt without the app. |
| 7 | Reports | Daily / weekly / monthly reports built from the structured event log and storage samples: backups created/failed, uploads, pruned data, restores, storage usage and delta, per-volume table. Delivered via ntfy, email (SMTP) and/or webhook. History is kept in the UI. |
| 8 | Wrong texts/icons | App is called **Dockbare** everywhere; prune uses a prune icon; version 3. |
| 9 | `.env` | All secrets and deployment settings come from `.env` (`env_file` in compose). See `.env.example`. |

## Architecture

```
dockbare/
  config.py      .env + environment → Settings (paths, auth, encryption, server)
  db.py          SQLite (WAL) store: settings, remotes, schedules, backups index,
                 uploads, events, sessions, login attempts, reports, storage samples
  crypto.py      DKBE streaming file format (AES-256-GCM chunks, scrypt KDF)
  dockerctl.py   Docker Engine client: volumes, containers, archive streams
  archive.py     backup / restore / verify pipelines (tar → gzip → encrypt)
  chunks.py      incremental backups: tar stream as deduplicated chunks in pack files
  dumps.py       PostgreSQL / MySQL / MariaDB dumps, live copies of SQLite files
  retention.py   which backups to keep (pure functions)
  stacks.py      stack schedules, stack backups and restores as one set
  restoretest.py scheduled restore tests
  remotes/       Remote base class + FTP/FTPS, SFTP and S3 implementations
  tasks.py       background task registry with progress + per-task log
  notify.py      ntfy, SMTP email, webhook channels
  muffin.py      signed report to a Muffin client portal, once a minute
  hosting.py     websites from Muffin: fetches jobs, uses Portainer and Nginx Proxy Manager
  reports.py     periodic report generation + delivery
  metrics.py     resource metrics: collector, rollups, forecast, read API
  hostmetrics.py host metrics from /proc and /sys
  alerts.py      alert rules on metrics and container logs
  cleanup.py     removal of unused images, volumes, stopped containers and build cache
  utilities.py   engine health, image updates, report, container actions, volume browser and copy
  recovery.py    remote scan, local comparison, restore plan execution
  manager.py     orchestration: backups, uploads, sync, schedules, prune, restore
  auth.py        login, sessions, throttling, TOTP, CSRF, security headers
  api.py         JSON API (Flask blueprint)
  app.py         Flask app factory
  __main__.py    `python -m dockbare serve|hash-password|totp-setup|decrypt|gen-secret`
  static/        index.html, login.html, app.js, styles.css, icons, logo
```

### Data flow of a backup

1. Resolve containers that mount the volume (one pass over all containers).
2. Stop running ones (optional per schedule).
3. Create a helper container (the Dockbare image itself, never started) with the
   volume mounted read-only, call `GET /containers/{id}/archive?path=/data/.`.
   The daemon streams a tar whose entries are `./…`, identical to the legacy
   `tar -C /volume .` format, so old and new archives are interchangeable.
4. Stream through gzip and, if enabled, the DKBE encryptor, writing
   `/backups/<volume>/<UTC timestamp>.tar.gz[.enc]` and computing SHA-256.
5. Write `<file>.meta.json` (size, hash, encrypted flag, containers, compose
   project/service, key fingerprint).
6. Restart containers, record events, upload file + sidecar to the selected
   remotes, apply retention locally (and on remotes when enabled).

### Restore

Decrypt → gunzip → stream into `PUT /containers/{id}/archive?path=/data` of a
helper container with the target volume mounted read-write, after stopping the
containers and clearing the volume. Ownership and modes are preserved.

Before that, the whole backup is read once (decryption, checksums, tar structure) and the current
content is saved as a backup with `source = "safety"`. Safety copies stay local: they are left out of
sync, retention and counts, and expire after `safety_keep_days`. "Undo restore" restores the safety copy.
Containers that Dockbare stopped are remembered in the database, so after a crash or power loss in the
middle of a backup or restore they are started again, and a half-written volume gets its safety copy back.

### Incremental backups (`chunks.py`)

A backup is an index (`<timestamp>.tar.idx[.enc]`) listing the chunks of the tar stream; the chunks lie in
pack files (`p-<random>.dkbp`, at most 64 MiB) next to it and on the remotes. Chunk boundaries follow the
files in the tar: big files are cut into 1 MiB blocks counted from their own start, small files are grouped.
A new backup refers to the chunks of the newest readable one instead of storing them again. Every index is
complete on its own, so there is no chain, and a pack is deleted when the last index using it is gone.
With encryption each blob is sealed with AES-256-GCM under a per-pack key (blob number as nonce, pack
header as AAD), and every chunk is checked against its SHA-256 when read.

### Database dumps (`dumps.py`)

The engine is recognised by the variables the official images set. `pg_dump` / `mysqldump` / `mariadb-dump`
run inside the database's own container, so versions match and passwords never leave it. The archive holds
`dockbare-dump.json` and one SQL script per database in 32 MiB parts. Restoring feeds the scripts to the
running database and replaces databases of the same name. SQLite mode copies the whole volume while the app
runs, but takes each SQLite database through SQLite's online backup API; the result is an ordinary archive.

### Stacks (`stacks.py`)

A stack schedule follows a compose project (whatever named volumes it has when the backup runs) or a fixed
list. The stack is stopped once in dependency order, each volume is archived under the same timestamp, and
the stack starts again in reverse. Every volume still gets an ordinary backup file; `set` in the sidecar ties
them together, and retention works on whole sets.

### Retention (`retention.py`)

`simple` deletes what is older than N days and/or beyond the newest N. `tiered` keeps the newest N plus the
newest backup of each of the last days, weeks, months and years that have one. Remotes use the same policy or
their own. The newest backup always stays.

### Restore tests (`restoretest.py`)

Each run takes the volumes whose last test is the longest ago, downloads their newest backup from a remote
(from the local copy if it is on no remote) and reads it completely. With depth `restore` it is also unpacked
into a throwaway volume and the files are counted. Live volumes and containers are never involved.

### Retries

A failed scheduled backup or upload is tried again (`retry_attempts`, default 3) after
`retry_delay_minutes` (default 10), multiplied by the number of the try and capped at 6 hours. Only the last
failure raises an alert.

### S3 remotes (`remotes/s3.py`)

Plain HTTPS with AWS Signature V4 and multipart uploads, without an extra SDK. With `lock_days` every object
is written with an Object Lock retention date. Deleting such an object only hides it: the data stays in the
bucket until the date has passed.

### Helper containers

Helpers carry the id of the Dockbare container that created them. Leftovers of a crash are removed at start-up
and by housekeeping, but never a helper that is in use or that belongs to another running instance on the host.

### Encryption format (DKBE v1)

```
magic "DKBE" | version=1 | kdf=1 (scrypt n=2^16 r=8 p=1) | kdf_salt[16] |
file_salt[16] | chunk_size u32 | key_check[16]           ← header (58 bytes), AAD of every chunk
chunk_i: AES-256-GCM(key=HKDF(master, file_salt), nonce=counter_i‖last_flag) → ct‖tag
```

The master key is derived once per `kdf_salt` and cached; the per-file key comes
from HKDF. `key_check = HMAC(master, "dockbare-key-check")[:16]` lets the app
detect a wrong key up front and gives the UI a key fingerprint. The last-chunk
flag prevents truncation; the header AAD prevents header tampering.

### Instances, shared remotes and peers

Every installation has an instance name (`DOCKBARE_INSTANCE_NAME` or generated once). Remotes with
`instance_dir` store under `<base>/<instance>/<volume>/`; the migrated v2 remote keeps the flat
`<base>/<volume>/` layout. `Remote.list_tree()` understands both, so recovery can show every
instance found on a server and restore any of them into any local volume name.

Remotes and notification channels can come from `.env` (`DOCKBARE_REMOTE_<n>_*`, `DOCKBARE_SMTP_*`,
…); those rows are synced at start-up, locked in the UI, and removed again when they disappear
from the environment.

Peers (`peers.py`): `GET /api/peer/status` (bearer `DOCKBARE_PEER_TOKEN`) returns a self-assessment
including a `problems` list. A one-minute scheduler job checks every peer that is due; after
`failure_threshold` consecutive failures it raises `peer.down` (urgent notification), `peer.up` when
it recovers, and `peer.problems` when the reported problem list changes.

### Uptime monitoring (`uptime.py`)

A poll loop (default 15 s, woken immediately by Docker container events) reads
`GET /containers/json?all=1` once per cycle and classifies each container
(`running`/`unhealthy`/`down`/`dead`/`oom`/`restart-loop`/`missing`); failing
containers are inspected for exit code, OOM flag and health log. After the
per-container grace period an incident row is opened (notification), optional
auto-restart runs against a budget, and the incident is closed on recovery.
Uptime percentages are computed from incident overlap with 24 h / 7 d / 30 d
windows. `/api/uptime/public` and `/uptime` (opt-in, unauthenticated) expose
only containers flagged public, plus peers and their public items.

Announcements (manual incidents with a status workflow and severity, and
maintenance windows) live in the `announcements` table. Active maintenance
windows suppress incident creation and downtime accounting for the containers
they cover. The public payload carries per-service 90-day daily availability
(`daily_history`, from incident overlap per UTC day, `None` before the container
was first seen) and the announcements; peers forward their public items and
announcements in `/api/peer/status`.

### Resource metrics (`metrics.py`, `hostmetrics.py`)

A collector thread (default every 30 s, 10–300 configurable) samples three things:

* **Containers:** `GET /containers/{id}/stats?stream=false&one_shot=true` for every running
  container in a small thread pool (`one_shot` answers at once; older daemons fall back to the
  plain call). CPU % is `Δcontainer / Δsystem × online CPUs × 100` (100 = one core, like
  `docker stats`), memory is usage minus `inactive_file` (cgroup v2) or `cache` (v1), network
  (all interfaces) and block I/O are bytes per second, plus PIDs.
* **Host:** `hostmetrics.HostReader` parses `/proc/stat`, `meminfo`, `loadavg` and `diskstats`
  (whole disks only, no partitions or loop devices) and the hottest sensor under
  `/sys/class/hwmon` / `thermal`. Those files are host-wide even inside a container. Network is
  per namespace, so host traffic is read from `<host proc>/1/net/dev` only when the host's `/proc`
  is mounted (`DOCKBARE_HOST_PROC`, default `/host/proc` when present); without it the UI shows
  the containers' sum.
* **Disks:** `statvfs` of the data and backup directories and `DOCKBARE_HOST_DISKS`, one row per
  distinct filesystem; the percentage is computed like `df` (used / (used + available)).

Docker and /proc report cumulative counters, so each sample is the difference to the previous
reading; the first reading after start and readings across a counter reset (restart, recreate,
reboot) are skipped. Tables `container_samples`, `host_samples` and `disk_samples` carry a `res`
column: raw rows (`res = 0`, kept 24 h), 5-minute rollups (`300`, kept 7 days) and hourly rollups
(`3600`, kept 90 days), each with averages plus `*_max` peaks. A rollup pass every minute
aggregates finished buckets (raw → 5 min → 1 h). Reads pick the resolution by range (≤ 24 h raw,
≤ 7 d 5-minute, else hourly), add the raw tail that is not rolled up yet, and downsample in SQL
to ~120 points. The disk forecast is a least-squares line through the last 7 days of used space
("full in N days" once at least 6 hours of samples exist). Backup runs from the event log are
returned as spans for chart markers.

### Alerts (`alerts.py`)

Rules (`alert_rules`, JSON config) compare one metric with a threshold: host CPU / memory / swap /
load / temperature, disk used % / days until full, container CPU / memory (% of its limit, else of
host RAM, or MiB), or the number of log lines matching a regex within a window. They run after every
collection. A condition that holds for `for_minutes` fires: `metrics.alert` event and a
notification on the `metrics` event channel; `repeat_minutes` re-sends while firing; the alert
resolves (`metrics.resolved`, optional message) when the condition stops holding or the target
really disappears. A target without a value (e.g. the first round after a restart) keeps its state.
State lives in `alert_state`, so it survives restarts. Maintenance windows from the uptime page
suppress container rules for the containers they cover; quiet hours (either mode) hold the
notification back until they end. Switching metrics collection off clears all alert state. Log rules only fetch lines since the last evaluation
(`docker logs --since`, at most 5000 lines per round) and keep per-container hit counts in memory.
Three rules are created once on a fresh install (disk > 90 %, disk full within 7 days, host memory
> 95 %). Rules are part of the configuration snapshot.

### Logs and incident context

`GET /api/logs/<container>` returns `docker logs --timestamps` lines (stdout and stderr merged,
ANSI codes removed), `since` for incremental polling (the UI follows by polling every 3 s) and
`download=1` for a text file. When uptime opens an incident it stores the last 30 log lines and the
container's last resource sample in the incident detail. The "down" notification always includes
the sample and, only with the metrics setting `notify_logs` (off by default, since logs can hold
secrets and notifications may go to a third-party server such as ntfy.sh), the last 5 lines.
`/api/uptime` drops the stored lines from all but the 40 newest incidents to keep the payload small.

### Peers, status page, reports

`/api/peer/status` includes a metrics summary (CPU, memory, worst disk, forecast, firing alerts);
firing alerts also count as peer problems. The public status page shows CPU, memory and disk of a
site only when that site enables it (metrics setting `public_host`). Reports get a resources
section: host averages and peaks, disks with forecast, top 3 containers by CPU and memory, and the
alerts fired in the period (which mark the report as having problems).
The System page (`static/system.js`, charts in `static/charts.js`) shows all of it.

### Cleanup (`cleanup.py`)

The Utilities page lists unused images (not referenced by any container, running or stopped),
unused volumes (not mounted by any container, Dockbare's helper containers included), stopped
containers (`exited`, `created`, `dead`; not Dockbare's helpers or its own container) and unused build
cache, plus a disk-usage breakdown from `/system/df`, and deletes exactly the items the user selects.
Containers are removed with `v=False` (their volumes stay and show up in the next scan). Safety layers:

1. The scan never deletes; nothing is pre-selected; the UI asks to type `delete`.
2. Protected, never deleted even when requested: volumes labelled `dev.dockbare.internal` (not even
   listed), volumes with a backup schedule or a running task, Dockbare's own image and the helper
   image, images other images are built on, and stopped containers with an explicit Uptime monitor.
3. The run scans again and only acts on items that are still candidates; volumes must also have the
   same creation time as in the scan (a volume recreated under the same name is skipped).
4. Volumes get a final backup first by default (`_do_backup` with the volume's normal remotes);
   a failed backup or upload keeps the volume. The newest backup of a volume is never pruned.
5. Right before removing a volume its users are checked again; Docker removals are never forced, so
   the daemon refuses anything in use. Multi-tag images are untagged one tag at a time for the same
   reason. Every removal is a `cleanup.*` event; the run is a task with a full log.

### Utilities (`utilities.py`)

* **Engine health**: `/info` and `/version`, Docker's own warnings, and the log configuration of every
  container (`json-file` without `max-size` grows forever and is flagged with the daemon.json fix).
* **Image updates** (task): for each image reference of a running container, the local `RepoDigests`
  are compared with the digest the registry serves now (`/distribution/{name}/json`, asked through the
  daemon so its registry logins apply). Locally built, digest-pinned and id-started images are
  reported as such. Result stored in the `image_updates` setting. It never pulls or recreates.
* **Scheduled report**: off / daily / weekly at a time (APScheduler cron job `utilities-report`); runs
  the cleanup scan and optionally the update check and notifies on the `utilities` event when at least
  `report_min_gb` could be freed or updates exist. It never deletes.
* **Container actions**: start / stop / restart by name, refused for Dockbare's own container
  (except start); `container.action` events; uptime re-polls right after.
* **Volume browser**: folders are listed by a read-only helper container running a POSIX `sh` + `stat`
  loop (works with the Dockbare image and the busybox fallback); `pwd -P` must stay under `/data`, so a
  symlink can never lead out of the volume, and symlinks are never downloaded. Paths are normalised and
  any `..` component is refused. A file is streamed out of the Docker archive API (its single tar member);
  a folder is returned as `.tar`. Backups are browsed by streaming (decrypt → gunzip → tar) once and
  caching the index of the last three backups in memory; single files are streamed out the same way.
* **Volume copy** (task): refuses an existing target (checked again inside the task), optionally stops
  the source's running containers, creates the target and pipes the source's archive stream into it
  (`restore_archive(clear=False)`); the source is never written to.

### Configuration snapshot (`configsync.py`)

Everything outside `.env` is exported as JSON (secrets included), encrypted
with the backup key (DKBE) and uploaded as `<base>/[<instance>/]_dockbare/config.json.enc`
to every enabled remote, debounced after configuration events and daily.
Recovery scans look for snapshots per instance and can import selected
sections; rows that come from `.env` are never overwritten by an import.

### Security model

* Mounting the Docker socket is root on the host. The app is still meant to run
  behind TLS (reverse proxy) — set `DOCKBARE_BEHIND_PROXY=true` so the real
  client IP and scheme are used.
* One admin identity. Password from `DOCKBARE_ADMIN_PASSWORD` (or a hash from
  `DOCKBARE_ADMIN_PASSWORD_HASH`). Optional TOTP via `DOCKBARE_TOTP_SECRET`.
* Sessions: random 256-bit id, signed cookie, stored server-side; idle timeout
  and absolute lifetime; revocation of all sessions from the UI.
* Login throttling: per-IP sliding window and escalating lockout; all attempts
  logged as events.
* Mutating API calls require `X-Requested-With: Dockbare` (browsers never add
  custom headers cross-origin without CORS consent) and a `SameSite=Strict`
  cookie.
* CSP `default-src 'self'`; no inline scripts; no external fonts, icons or CDNs.
* All user-supplied paths are confined to the backup directory; volume names are
  validated against a strict pattern *and* Docker's volume list.
