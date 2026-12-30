# Dockbare

Dockbare backs up my Docker volumes, encrypts them, pushes them to a couple of S3/SFTP/FTP servers
and gets everything back when a box dies. I built it for my own servers; it's free for anyone to
use, no account, no license key, no telemetry. Along the way it grew into a small companion for the
whole Docker host: uptime, resource monitoring with alerts, logs and a few safe cleanup tools. It is a
personal project, not a product: no support promises, no roadmap, use it at your own risk. Issues and
PRs are welcome anyway: <https://github.com/sbkiunke/dockbare-app>.

![Dockbare dashboard](image.png)

## What it does

- **Backups** of any Docker volume as `tar.gz` (containers using the volume are stopped for a consistent
  snapshot and started again), integrity check, upload of existing archives.
- **Safe restore**: the backup is read completely before anything is touched, the current content is saved
  first, and *Undo restore* puts it back. Safety copies stay on this server and expire (7 days by default).
- **Stacks**: back up all volumes of a compose project (or any list of volumes) at the same moment. The stack
  stops once and starts again in dependency order, and is restored as one set.
- **Database dumps**: PostgreSQL and MySQL/MariaDB are dumped while they keep running, with the tools inside
  the database's own container. SQLite files are copied through SQLite's backup API, also without downtime.
- **Incremental backups** (optional per schedule): only changed data is stored and uploaded again. There is no
  chain; every backup can be restored or deleted on its own.
- **Restore tests**: on a schedule, Dockbare fetches backups from the remotes and reads them completely, or
  unpacks them into a throwaway volume. Live volumes and containers are never involved.
- **Unprotected data**: the dashboard lists volumes in use that have no schedule. Protect or ignore each one with a click.
- **Encryption** with one system-wide key from `.env`. Archives are encrypted before they leave the host,
  so the remote only ever sees ciphertext. Old plain backups still restore, and
  `python -m dockbare decrypt` works without the app if you ever need it.
- **Any number of remotes** (S3-compatible storage, SFTP, FTPS, FTP), each schedule and manual backup picks its targets, upload
  status per remote, a sync job that catches up after outages. Remotes can be configured in the UI or in `.env`.
  S3 remotes can lock uploads against deletion for N days (the bucket needs Object Lock).
- **Retries**: scheduled backups and uploads that fail are tried again (3 times by default, with growing waits);
  you are only alerted when the last try fails.
- **Several instances, one server**: every installation has an instance name and stores under
  `<base>/<instance>/<volume>/`, so three Dockbare boxes can share the same remote without stepping on each other.
- **Schedules & retention**: "daily at 03:00 on weekdays" or "every 12 h". Keep by age and count, or the last N plus
  one per day, week, month and year. Remotes can follow the same rules or have their own. The newest backup is never deleted.
- **Recovery mode**: fresh server, same `.env`, scan a remote → see every instance, volume and backup that
  is up there → pick → Dockbare downloads, verifies, creates missing volumes and restores.
- **Peers**: instances watch each other. If a peer stops answering, you get an urgent notification;
  when it's back, another one. Works even though they back up completely different things.
- **Uptime**: every container's state, health check, exit code and OOM flag straight from the Docker
  socket, with incidents, per-container rules (notify, auto-restart with a budget, require healthy,
  grace period) and an optional public status page at `/` (the app itself lives under `/admin`) that also shows your peers.
- **System**: host CPU, load, memory, disk I/O, temperature and disk space (with a "full in N days"
  forecast), plus CPU, memory, network, disk I/O and processes of every container, straight from
  `/proc` and the Docker socket. History for 90 days (raw for 24 h, then 5-minute and hourly averages),
  backup runs marked on the charts, and a live log viewer per container with filter, follow and download.
  No agent needed; mount the host's `/proc` at `/host/proc` (read-only) if you also want host network traffic.
- **Alerts**: rules like "disk used > 90 % for 15 min", "disk full within 7 days", "container memory
  > 90 % of its limit" or "more than 5 log lines matching `panic|fatal` in 5 minutes", sent through the
  same notification channels, with repeat, resolve messages, maintenance windows and quiet hours.
  When a container goes down, its last log lines and last memory reading are kept with the incident;
  the log lines go into the notification only if you switch that on (logs can contain secrets). Peers show each other's load, and the public status page can
  show CPU, memory and disk if you turn it on.
- **Utilities** (nothing here deletes anything unless you tick it and type `delete`):
  - *Cleanup*: images and volumes no container uses (running or stopped), stopped containers and unused
    build cache, with a Docker disk-usage bar that shows how much could be freed. Dockbare's own data
    and images, volumes with a backup schedule, monitored containers and images other images need are
    protected; volumes get a final backup (local and remotes) first and are only deleted when it
    succeeded; everything is checked again right before removal, nothing is forced, and every deletion
    is in the activity log.
  - *Image updates*: which running containers have a newer image in their registry. Report only; it
    never pulls or recreates anything.
  - *Volumes*: browse a live volume or any backup read-only and download single files (folders as
    `.tar`), and copy a volume to a new name (Docker cannot rename volumes; the source stays untouched
    and an existing volume is never overwritten).
  - *Docker engine*: version, drivers, Docker's own warnings and containers whose logs are not size
    limited, with the fix.
  - *Report*: an optional daily or weekly notification with what could be freed and which images have
    updates.
  - Start, stop and restart a container from its page under System (Dockbare won't stop itself).
- **Config snapshot**: everything that isn't in `.env` (schedules, stacks, restore tests, remotes, channels, peers, monitors,
  report/uptime/metrics/utilities settings, alert rules) is encrypted with the backup key and pushed to every remote whenever it changes.
  Recovery imports it with one click.
- **Reports** (daily / weekly / monthly) by email, ntfy or webhook: what was backed up, what failed,
  what got pruned, how much space is used, which schedules are overdue.
- **Login** with password (plus optional TOTP), lockout after failed attempts, sessions you can revoke,
  no third-party assets at all. Light and dark UI, works on a phone.

## Running it

```bash
mkdir dockbare && cd dockbare
curl -fsSLO https://raw.githubusercontent.com/sbkiunke/dockbare-app/main/docker-compose.yml
curl -fsSL https://raw.githubusercontent.com/sbkiunke/dockbare-app/main/.env.example -o .env
docker run --rm ghcr.io/sbkiunke/dockbare python -m dockbare gen-secret
nano .env               # admin password, secret key, encryption key (paste the generated values)
docker compose up -d
```

This runs the published image, nothing is built. **To update**, run `docker compose up -d` again: it takes the
newest release, or the one set as `IMAGE_TAG` in `.env`. An installation from before 3.7.1 needs the new
`docker-compose.yml` first (`git pull` in a checkout); the volumes and `.env` stay.

To build from a checkout of this repository instead:
`docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build`.

Open http://127.0.0.1:5000/admin and sign in with the user/password from `.env`. The root URL `/` is the
public status page (once enabled under Uptime → Settings); until then it shows a short note.

The compose file binds to localhost on purpose. Dockbare has the Docker socket, which is root on the
host, so put a TLS reverse proxy (Traefik, Caddy, nginx) in front for remote access and set
`DOCKBARE_BEHIND_PROXY=true`. Turn on TOTP if the UI is reachable from the internet.
And **keep `DOCKBARE_ENCRYPTION_KEY` somewhere safe**; without it the encrypted backups are just noise.

Optional: uncomment `- /proc:/host/proc:ro` in the compose file so the System page also shows the
host's network traffic (everything else there works without it).

### Portainer

Create a git stack pointing at <https://github.com/sbkiunke/dockbare-app> and put the settings from `.env.example` into the
stack's *Environment variables* (Portainer writes them to `stack.env`, which both compose files read).
Set `PROXY_NETWORK` to your reverse-proxy network and `DOCKBARE_PORT` if 5000 is taken.
[docker-compose.yml](docker-compose.yml) publishes the port for a reverse proxy such as Nginx Proxy
Manager; [docker-compose.portainer.yml](docker-compose.portainer.yml) carries Traefik labels instead.

Both keep the database and the archives in the Docker volumes `dockbare_data` and `dockbare_backups`,
which survive every stack update. Never point `DOCKBARE_DATA_PATH` at a relative `./data` in a git
stack: Portainer checks each update out into a new directory and the database would start empty
(remotes, schedules, 2FA gone; the dashboard warns when that happens). Absolute host paths are fine.
Portainer runs the published image `ghcr.io/sbkiunke/dockbare` and builds nothing. Set `IMAGE_TAG` to a
release such as `v3.7.1`, and to update, change it and redeploy the stack. Without it, every redeploy
takes the newest release. `/api/health` shows the version and the `build` fingerprint that are actually running.

### Releases

Raise the version in `dockbare/__init__.py` and `pyproject.toml` and push to `main`. The workflow
`.github/workflows/release.yml` runs the tests, publishes the image for amd64 and arm64 and creates the
tag and the GitHub release. A push without a new version is only tested. Do not push tags by hand.

## `.env`

Everything that matters for a reinstall lives in `.env`, so disaster recovery is: restore `.env`,
`docker compose up -d`, open Recovery, import the configuration snapshot, restore the volumes.

| Variable | Description |
|---|---|
| `DOCKBARE_ADMIN_USER` / `DOCKBARE_ADMIN_PASSWORD` | Login. Required; everything is blocked without it. `DOCKBARE_ADMIN_PASSWORD_HASH` works too (`python -m dockbare hash-password`). |
| `DOCKBARE_TOTP_SECRET` | Optional second factor (`python -m dockbare totp-setup`). Base32, at least 112 bits (23 characters; `totp-setup` makes 32). Shorter secrets block login with an explanation. |
| `DOCKBARE_SECRET_KEY` | Signs sessions, encrypts stored passwords. Generated into `/data` if missing, but set it. |
| `DOCKBARE_ENCRYPTION_KEY` | The backup encryption key. |
| `DOCKBARE_INSTANCE_NAME` | Name of this installation, used as folder on shared remotes and shown to peers. |
| `DOCKBARE_REMOTE_1_HOST`, `_TYPE`, `_PORT`, `_USER`, `_PASSWORD`, `_PATH`, `_TLS`, `_PASSIVE`, `_NAT_FIX`, `_VERIFY_TLS`, `_PRIVATE_KEY[_FILE]`, `_KEY_PASSPHRASE`, `_HOST_KEY`, `_INSTANCE_DIR`, `_ENABLED`; for S3 also `_BUCKET`, `_REGION`, `_PATH_STYLE`, `_LOCK_DAYS`, `_LOCK_MODE`, `_STORAGE_CLASS` | Remotes 1–9. Shown as locked in the UI. |
| `DOCKBARE_SMTP_*`, `DOCKBARE_NTFY_*`, `DOCKBARE_WEBHOOK_*` | Notification channels (also configurable in the UI; `.env` wins). |
| `DOCKBARE_MUFFIN_URL`, `DOCKBARE_MUFFIN_SECRET` | Optional: report services and planned maintenance to a Muffin client portal, see [Muffin](#muffin). |
| `DOCKBARE_HOSTING_*`, `DOCKBARE_PORTAINER_*`, `DOCKBARE_NPM_*`, `DOCKBARE_GIT_*` | Optional: let Muffin put websites on this server, see [Websites from Muffin](#websites-from-muffin). |
| `DOCKBARE_PEER_TOKEN` | Token other instances use to read this one's status. Generated if missing. |
| `DOCKBARE_PEER_1_URL`, `_TOKEN`, `_NAME`, `_DISPLAY_NAME`, `_INTERVAL`, `_THRESHOLD`, `_ALERT_ON_PROBLEMS`, `_VERIFY_TLS`, `_ENABLED` | Peers 1–9 to watch. Shown as locked in the UI. `_DISPLAY_NAME` is the heading of that peer's group on the public status page. |
| `DOCKBARE_BEHIND_PROXY`, `DOCKBARE_SECURE_COOKIES` | `true` behind a reverse proxy; cookie flag `auto`/`true`/`false`. |
| `DOCKBARE_SESSION_*`, `DOCKBARE_LOGIN_*` | Session lifetime and login throttling. |
| `DOCKBARE_HELPER_IMAGE` | Image for the helper containers (default: the Dockbare image itself). |
| `DOCKBARE_HOST_PROC`, `DOCKBARE_HOST_DISKS` | System page: host `/proc` location (default `/host/proc` when mounted, else `/proc`) and extra paths whose filesystems are listed under Disks. |
| `DOCKBARE_PORT`, `DOCKBARE_LISTEN` | Port and bind address inside the container (5000 / 0.0.0.0). `DOCKBARE_HOST` is the public host name used only by the compose/Traefik labels. |
| `TZ` | Time zone for schedules and reports. |

See [.env.example](.env.example) for all of them with comments; only the admin password is required,
everything else has a default or is optional. What is *not* in `.env` (schedules, stacks, retention, channels
set up in the UI, peers, monitors, alert rules, report/uptime/metrics/utilities settings) lives in `/data/dockbare.db`, with passwords
encrypted by the secret key, and is what the configuration snapshot contains. Anything that comes from
`.env` is left out of the snapshot on purpose, so the two never overlap: `.env` + snapshot = full setup.

## How a backup works

A helper container (never started) mounts the volume read-only; the Docker Engine archive API
streams a tar through Dockbare, which gzips, encrypts and hashes it on the fly and writes
`/backups/<volume>/<UTC timestamp>.tar.gz[.enc]` plus a `.meta.json` sidecar (size, SHA-256,
containers, compose project, instance, key fingerprint). Then the containers are started again, the
file and sidecar go to the selected remotes and retention runs. Restore is the same pipeline backwards
into a helper container with the volume mounted read-write, after the backup was checked and the current
content was saved. There is no host path mapping any more
(`BACKUP_HOST_DIR` is gone) and no `docker` CLI inside the image.

An **incremental** backup is a small index (`<timestamp>.tar.idx[.enc]`) plus data files (`p-*.dkbp`) that several
backups share. Keep them together if you copy a folder by hand; the UI downloads any of them as a normal `.tar.gz`.
A **database dump** is a normal archive with SQL files cut into parts, so `cat db-01.sql.* | psql` works without Dockbare.
Restoring one replaces the databases of the same name in the running container.

### Recovery on a new host

1. Install with the same `.env` (same encryption key, remotes in `.env` if you like).
2. Recovery → remote → *Scan*. If a configuration snapshot is up there, *Import* it: schedules,
   remotes, channels, peers and monitors are back.
3. `docker compose up -d` your stacks so the volumes exist with their names, or let Dockbare create them.
4. Pick instance/volumes → *Restore selected*.

Only the volume name has to match. The sidecar tells you which host and containers a backup came from
and whether your key fits before anything is downloaded.

### Upgrading from the old "Docker Volume Backup" (v2)

Mount the same `./backups` directory. On first start the old `backup_config.json` (schedules, FTP server,
ntfy topic) and the FTP sync state are imported and renamed to `*.migrated`. Existing archives keep
working; the migrated FTP remote keeps the flat `<base>/<volume>` layout so nothing moves on the server.
New: a `./data` volume and the `.env` with an admin password.

### Muffin

With `DOCKBARE_MUFFIN_URL` and `DOCKBARE_MUFFIN_SECRET` set, Dockbare tells a Muffin client portal once a
minute how things are, so clients see the state of their project there. It sends:

- every **service** and every external check that is in no service: up, partly down, down or unknown, the
  availability of the last 30 days and when its volumes were last backed up. Single containers are not sent.
  Put them into a service first, even if it is only one.
- **maintenance windows** with "public" switched on, with the services they affect. Muffin announces them to
  the clients of those services. A window without any containers or checks chosen affects **all** services.

Each report is signed (`X-Dockbare-Signature: t=<unix time>,v1=<HMAC-SHA256 of "t.body">`). Dockbare only sends;
Muffin never connects to it. A container that was stopped cleanly is reported as unknown, not as up. If reports
fail for five minutes, there is a warning under Logs. The names of services are only shown to you in Muffin,
not to clients. Titles and messages of maintenance windows are shown to clients as you write them.

#### Websites from Muffin

Muffin can put the websites of clients on this server. That is off until all of these are set (`.env.example`
explains each one):

| Setting | |
|---|---|
| `DOCKBARE_HOSTING_DOMAIN` | Test addresses are `<name>.<this>`. A DNS entry `*.<this>` has to lead to this server. |
| `DOCKBARE_HOSTING_NETWORK` | The Docker network Nginx Proxy Manager is in. |
| `DOCKBARE_PORTAINER_URL`, `DOCKBARE_PORTAINER_TOKEN` | Portainer runs the containers. `DOCKBARE_PORTAINER_ENDPOINT` only with several local environments. |
| `DOCKBARE_NPM_URL`, `DOCKBARE_NPM_USER`, `DOCKBARE_NPM_PASSWORD` | Nginx Proxy Manager has the addresses and gets the certificates. An account of its own without a second factor, which only sees its own hosts, is best. |
| `DOCKBARE_HOSTING_GIT` | Optional: the beginnings of the repository addresses that are allowed. `DOCKBARE_GIT_USER` and `DOCKBARE_GIT_TOKEN` for private ones. |

Dockbare asks Muffin for jobs every 20 seconds (every 4 while someone works on a website) and does one after the
other. Nothing is opened up for this, and the logins above never leave the server. The answer has to be signed
with `DOCKBARE_MUFFIN_SECRET`, and only these jobs exist: publish, go live, change the
address of the draft, set the domain, switch the check and the backup, start, stop, restart, read the
last 300 log lines, remove. There is no way to send a command. **Whoever has the secret or a studio login in
Muffin can use them, so treat both like access to this server.**

- **Files** come as a ZIP from Muffin and go into the volume `muffin_<name>`. The stack `muffin-<name>` serves them
  with Caddy, read-only and with no other right than to listen on port 80. A new release is switched over in one step, without a new container.
- **Drafts and the website** are apart: the container shows the website on port 80 and the draft on port 81, which is
  never for search engines. A new draft does not change the website. The draft can have another name below the test
  domain or a domain of its own, and an earlier name can go on working. Switched off, its proxy host is only disabled.
  A website from before 3.7.0 changes over with its next job. A repository has only one version for both.
- **A repository** is deployed by Portainer with its own Compose file. The service that answers is connected with the
  proxy network, so the file does not have to name it, and `ports:` is not needed. Environment variables are entered
  in Portainer and stay. Compose files can do anything on the server, so allow only your own account.
- **A domain** is only set up when it already leads to this server, because Let's Encrypt allows few failures. Behind
  Cloudflare or similar, set `DOCKBARE_HOSTING_CHECK_DNS=false`. An external check for it is added under Uptime,
  and a schedule `muffin-<name>` that backs the website up daily at 03:00 to all enabled remotes. It runs once right
  away. For a repository it covers the volumes of the stack, databases with a dump. Change or delete it under
  Schedules as you like, it is not put back. Muffin can leave out the check or the backup. A website with only its test address has neither.
- **Visitor numbers**: if Muffin asks for it, its script is put into the pages of a website from files while they are
  unpacked. Only a script from Muffin's own address is accepted. Repositories are not changed.
- **Removing** deletes the stack, its addresses and certificates and the volume with the files. Volumes of a stack from
  a repository stay. Removing the website or its domain also ends the schedule. Backups that exist are kept.

A website counts as published once its container has stayed up for a few seconds. If a job fails, Muffin shows why:

| Message | What to do |
|---|---|
| The name in … is not known here | Dockbare is not in the network of Nginx Proxy Manager, or `DOCKBARE_NPM_URL` has another name than the container. The message says where both of them are. |
| Nothing listens at … | The port in `DOCKBARE_NPM_URL` is the one of the admin page inside the container, normally 81, whatever `ports:` says. |
| The container “web” does not stay up | The last lines of its log follow. `operation not permitted` and `exec format error` mean that Docker could not start the program at all. |

Only stacks called `muffin-…` and proxy hosts that lead to them are ever changed. Everything is written under Logs.
Tested with Portainer 2.45 and Nginx Proxy Manager 2.17.

### Uptime and the public status page

Dockbare polls the Docker socket (and listens to its event stream) and classifies every container:
running, unhealthy, exited with an error, OOM-killed, stuck restarting, or gone. A clean stop
(exit code 0) is not an outage unless you say so. Per container you choose whether to notify,
whether to restart it automatically (with a budget, e.g. 3 per 30 min, after which Dockbare gives up
and tells you), and whether it appears on the public page. Enable the page under Uptime → Settings;
it is served at `/` (and `/uptime`), needs no login, shows only the containers you marked public (with
display names) with an availability graph and figure per service over a switchable window (hourly bars for the
last 24 h, daily bars for 7, 30 or 365 days; days before monitoring began show as "no data" unless you switch on
"Treat days before monitoring began as up"), plus your peers and *their* public services, so
pinned instances give one global view. A peer's group is headed by the "Name on the status page" you give it
under Peers → Edit, else by the name the peer reports for itself (its own "Name of this site" setting or its
instance name), else by the peer's name. You can also declare incidents yourself (investigating →
identified → monitoring → resolved, minor or major) and schedule maintenance windows; both appear on
the page, and during a maintenance window the affected containers neither alert nor count as downtime.

Beyond containers: **external checks** (Uptime → External checks) ping any `https://…` URL (up while it answers
below HTTP 400) or `tcp://host:port` (up while the port accepts connections), e.g. a domain, an API or a managed
database, with their own interval, timeout and grace period; they notify like containers and can be shown on the
public page. **Services** group several containers and/or checks into one entry on the page (say `Shop` = app +
database + payment API); either any member being down marks the service as down, or it shows a partial outage
until all members are down, and each member can be renamed for the page. Containers, checks and services can carry
an icon (image URL or emoji), a website link and a one-line description for the page. Peers' services get their own
section per site, or one flat list with a small site tag when "Show peers' services in the same list" is on; while
the page shows peers, their reports are refreshed every minute independently of the alerting interval, so a change
on a peer appears within about two minutes. An unreachable peer counts as a partial outage and is named on the page. With the page enabled, `/badge.svg` is a live **status badge** in the look of the page ("All systems
operational", "Partial outage", "Major outage", "Maintenance"; `?theme=light`, `?label=…`, or `?style=flat` for the
classic shields look) to embed anywhere, and `/badge.json` serves the same in the shields.io endpoint format; Uptime → Settings has copy-ready HTML and
Markdown snippets that link the badge to the page.

## Command line

```bash
python -m dockbare serve            # run the server (default)
python -m dockbare check            # validate .env and Docker access
python -m dockbare gen-secret       # print random DOCKBARE_SECRET_KEY / DOCKBARE_ENCRYPTION_KEY
python -m dockbare hash-password    # print DOCKBARE_ADMIN_PASSWORD_HASH
python -m dockbare totp-setup       # print a TOTP secret and otpauth:// URI
python -m dockbare decrypt backup.tar.gz.enc   # decrypt without the app (asks for the key); also takes .tar.idx[.enc]
```

Inside the container: `docker exec -it dockbare python -m dockbare check`.

## Hacking on it
 
```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt     # Python 3.11+
cp .env.example .env.dev            # point DOCKBARE_DATA_DIR / DOCKBARE_BACKUP_DIR at local folders
DOCKBARE_ENV_FILE=.env.dev python -m dockbare serve
pytest
```

No local Python? `docker run --rm -v "$PWD":/app -w /app python:3.12-slim sh -c "pip -q install -r requirements-dev.txt && python -m pytest -q"`.

Architecture, the encryption format and the security model are in [docs/DESIGN.md](docs/DESIGN.md).
