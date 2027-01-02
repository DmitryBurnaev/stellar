# Stellar

Stellar is a control panel for managing server groups, monitoring availability, and
coordinating updates. It provides the web dashboard, user and API token
administration, server inventory, on-demand checks, and a protected system health endpoint.

The shared application infrastructure and regression tests originate from
[code-agent main at 2a3c50d](https://github.com/DmitryBurnaev/code-agent/tree/2a3c50db63ad0827f5ece322e85a802bbbe9ee66).

## Run locally

Install uv and Python 3.14. For a containerized app and PostgreSQL 17, install
Docker with Compose v2. Run these commands from the repository root.

```sh
make install
make secrets
docker compose up --build -d app worker scheduler
```

`make secrets` creates a private `.env` with a generated database password,
bootstrap admin password, signing key, and provider encryption key. Compose starts
PostgreSQL and Redis. The app container applies the Alembic migrations before
starting Uvicorn. The Taskiq worker and scheduler start once the app and Redis
are healthy. The first
migration creates the active superuser specified by `ADMIN_USERNAME` and
`ADMIN_PASSWORD` (the generated username is `admin`).

Sign in at [the dashboard](http://127.0.0.1:8003/login) and
[SQLAdmin](http://127.0.0.1:8003/sadm/login) with the same initial credentials.
Each interface has its own session. The local template permits HTTP on loopback.
For an HTTPS deployment, set `WEB_SESSION_HTTPS_ONLY=true` and configure
Uvicorn's trusted proxy addresses with `FORWARDED_ALLOW_IPS` if TLS terminates at a proxy.

For a host install, provision an empty PostgreSQL database and a Redis instance. Set
`DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, and `DB_PASSWORD` to match it.
The database role needs to be able to create the application tables.

```sh
make migrate
make run
```

Start Taskiq in separate processes alongside the web app. By default they use
`redis://127.0.0.1:6379/0`. Set `REDIS_URL` in `.env` to use a different instance.
The web app, worker, and scheduler share the Taskiq settings in
`src/settings/tasks.py`. Use the same `TASKIQ_QUEUE_NAME` across all three
processes if you override it.
The Redis read timeout is disabled by default so an idle Taskiq worker can wait
for stream messages. Connection and task dispatch timeouts remain bounded.

```sh
uv run taskiq worker src.modules.tasks:broker --workers 1 --max-async-tasks 2
uv run taskiq scheduler src.modules.tasks:scheduler --skip-first-run
```

For Compose with an external database, clear `COMPOSE_PROFILES` and supply its
reachable hostname in `DB_HOST`. The baseline reads `ADMIN_PASSWORD` once.
Change the stored password with `make change-admin-password` on the host, or run
`docker compose exec app python -m src.modules.cli.management` for the Compose app.
The command prompts for the new password.

## Call the system health endpoint

1. In SQLAdmin, create an active user and select the **System** permission.
2. Create an **API Token** for that user. Set an expiration in UTC if needed.
3. Copy the token from the creation response and save it securely.

```sh
curl -H "Authorization: Bearer ${STELLAR_TOKEN}" http://127.0.0.1:8003/api/system/health/
```

The endpoint returns `200` with the status and UTC timestamp. A missing,
invalid, expired, or disabled token, or a disabled user, returns `401`. An
active user without the System permission receives `403`.
See [feature access control](docs/access-control.md) for the permission model.

## Server inventory and checks

An administrator with the Admin and Manage inventory permissions creates providers,
applications, groups, servers, and server domains in SQLAdmin. Each server uses an
SSH host alias from the OpenSSH configuration available to Stellar. Users with
Inventory can view and search servers. Server checks additionally require Server
checks, and editing favorites requires Manage inventory.

Server names are independent of SSH aliases and can be edited in SQLAdmin.
Local tags are managed in SQLAdmin; server filters also include provider tags,
respecting any manual provider tag override.

`UPDATE_WARNING_DAYS` controls when the last known server update is marked as
overdue. The default is 30 days; an unknown update time is displayed separately.
Stellar uses the newer of the manually entered date and the most recent
completed APT package upgrade found in the accessible APT history, including
rotated gzip logs. Updating only the APT index does not count as a package
upgrade. A missing, inaccessible, or rotated-away history can leave the
automatic update time unknown; updates performed outside APT are not detected.

The Taskiq scheduler runs the lightweight SSH runtime check every 30 minutes
and the package and Docker image inventory daily at 03:00 Moscow time. Configure
`TASKIQ_RUNTIME_CHECK_CRON` and `TASKIQ_INVENTORY_CHECK_CRON` to change the
schedules; set either to an empty string to disable it. The timezone defaults
to `Europe/Moscow` and can be changed with `TASKIQ_SERVER_CHECK_TIMEZONE`.
Restart the scheduler after changing these values. Both checks can also be
started separately from the server details page.

For imported DigitalOcean Droplets, runtime checks also read the Droplet status
and Monitoring API metrics independently of SSH. The provider API token needs
`droplet:read` and `monitoring:read` scopes. Enhanced load, memory and disk
metrics require the DigitalOcean metrics agent (`do-agent`) on the Droplet.
Summary shows SSH connectivity and Droplet status separately. The CPU, RAM,
and root disk gauges use the newest valid measurement for each metric from
SSH or DigitalOcean, with its source and Moscow timestamp. Measurements older
than 90 minutes are marked stale. See the [DigitalOcean Monitoring API](https://docs.digitalocean.com/reference/api/reference/monitoring/)
and [metrics agent installation guide](https://docs.digitalocean.com/products/insights/how-to/install-metrics-agent/).

Provider synchronization supports Selectel VDS and DigitalOcean; Selectel Cloud
is reserved for a future integration. The **Provider sync** permission together
with **Inventory** is required to synchronize. Configure the provider type and
API token in SQLAdmin, then use its Sync button on the Servers page. Tokens are
encrypted using `PROVIDER_ENCRYPTION_KEY`. Run `make secrets` to generate it.
If `.env` already exists, the command adds the missing key and preserves the
existing settings. Restart Stellar after adding the key. Keep a backup of the
key, since changing it makes previously stored tokens unreadable.

Set `PROVIDER_SYNC_CRON="0 */6 * * *"` in `.env` to enqueue a sync for each
configured provider every six hours, in Moscow time. An empty value disables
scheduled sync. Recreate the scheduler container after changing the schedule.
The Servers page shows the current status and last result for each provider.

Synchronization identifies servers by provider and external ID; an unlinked
server with the same IP is linked automatically. Conflicts with servers already
linked to a different resource are reported. Manually edited SSH aliases, IPs,
and provider field overrides remain intact on later syncs. Provider metadata
overrides are supplied as a JSON object in SQLAdmin. A failed fetch leaves the
stored inventory unchanged; servers missing from a response are not deleted.
DigitalOcean requires a token with `droplet:read`; Selectel VDS uses its VDS
API token. Provider management actions such as backups are not implemented yet.
Set a separate external scan address for a server behind NAT. Otherwise Stellar
checks the server's inventory IP address.

Set `SSH_CONFIG_FILE` and `SSH_KNOWN_HOSTS_FILE` to files readable by the Taskiq
worker. Configure the SSH alias, user, port and host name in the SSH configuration
and populate known hosts with verified host keys. The host worker uses the socket
in `SSH_AUTH_SOCK` to authenticate with identities loaded into ssh-agent.
Use `ssh-add -l` to check the agent identities. OpenSSH `IdentityFile` and
`IdentitiesOnly` settings still apply.

For a container deployment, mount the agent socket, configuration and known hosts
in the worker service of your deployment Compose file, and set these paths to their
locations inside the container. The worker's container user needs access to the
socket and files. An SSH configuration that uses `Include`, `IdentityFile`, or
proxy commands must reference files and programs available inside the worker.
On a host installation, the worker can inherit `SSH_AUTH_SOCK` from its environment
or read it from `.env`. Restart the worker if its socket path changes.
For a native macOS worker, use the socket from its shell environment. The
`/run/host-services/ssh-auth.sock` path belongs to Docker Desktop containers.
Environment variables take precedence over `.env`, including for workers launched
from an IDE.
Set `SSH_CONNECT_TIMEOUT` and `SSH_COMMAND_TIMEOUT` in seconds if needed.

### Use Stellar Agent over restricted SSH

Apply Alembic revision `0007` with `make migrate` before restarting the app,
worker and scheduler. Existing and imported servers default to direct SSH.
Migrate one server at a time.

1. Follow the [Stellar Agent installation guide](https://github.com/DmitryBurnaev/stellar-agent#add-a-server)
   to install a verified binary and a dedicated public key on the target.
   Keep the worker's reader identity separate from administrative credentials.
2. Set up the worker files and socket described above. Use a new alias with
   `User stellar`, `IdentitiesOnly yes` and the matching public identity file.
   Pin the verified host key. Test with `stellar-refresh` and `stellar-report`.
   The restricted key rejects direct SSH commands such as `true`.
3. In SQLAdmin → Servers, set **SSH alias** and check **Use Stellar Agent**
   in the same edit. Run **Check runtime** and **Refresh inventory**. Inspect
   Summary and the two check results, then revoke obsolete worker access.

Each check requests a single [JSON v1 report](https://github.com/DmitryBurnaev/stellar-agent/blob/main/docs/protocol.md)
with `stellar-refresh`. The host reuses its snapshot for 600 seconds by default.
Every cache miss collects both groups. Stellar saves the requested group,
kernel details and both maintenance dates. A valid partial response counts as a heartbeat. SSH or
protocol failures retain the previous receipt time and never trigger direct
commands. Summary shows the agent version, last successful receipt, report
age and a **Stale** marker after the TTL. **Overdue** means no successful poll
in 90 minutes. Polls follow the two Taskiq schedules above. There is no push
connection. To return to direct mode, change the alias and clear the checkbox
only after provisioning the intended direct access.

The agent reports the running kernel release, build and architecture.
Stellar lists installed versioned Linux images and available image upgrades
from local APT indexes, including image meta packages. These indexes can be
outdated. A system reboot request can come from any package. The container
marker warns that its packages cannot describe host kernel updates.

Summary keeps the last successful APT package upgrade and the last install
or upgrade of a versioned kernel image separate from manual entries and index
refreshes. APT history includes rotated gzip logs. Previously observed events
survive log rotation in Stellar. No recorded event means unknown, including
on custom kernels and machines updated outside APT. Earlier reports without
kernel fields remain readable. Update Stellar before deploying the new agent.

The check reads OS release information, installed dpkg packages, available APT
updates, the APT update timestamp and the images of running and stopped Docker
containers. It uses the server's existing APT indexes. Configure the SSH account
to read Docker metadata where needed. Stellar retains the last successful data
for each section and shows the collection time and partial failures. Mark a
package or image as a favorite in the server detail page. The recorded last manual
update is entered in SQLAdmin and is separate from a check.
Each SSH check also resolves the alias using the worker's OpenSSH configuration
and saves the host, user and port for display, including when the connection fails.

Start a TCP port scan from the server page. Stellar checks ports 1–65535 in the
background from the worker's network. It groups ports that return service data
into consecutive ranges and reports refused connections, filtered or timed-out
connections, and handshakes without a reply as counts. Services that need a
different request or exceed the response timeout can appear as handshake-only.
The same task checks UDP ports 53, 123, 137, 161, 443, 500, 1194, 1900,
4500 and 51820. UDP responses, ICMP errors and unanswered probes are classified
separately. An unanswered probe may be filtered or ignored by an open service.
Results reflect the worker's network path and do not establish the full firewall policy.
Run a new scan after upgrading from connect-only scanning.
Servers with more than 20 confirmed open ports are highlighted based on their
last successful service scan. Set
`OPEN_PORTS_WARNING_THRESHOLD` to change this threshold (a non-negative integer).
SSH checks, TCP scans and provider syncs share a Redis queue. The worker can run
two jobs at once. Each TCP scan runs up to 256 simultaneous probes. Set
`TASKIQ_PORT_SCAN_CONCURRENCY` to adjust the per-scan limit.
The worker publishes change notifications through Redis. The web interface
receives them over a WebSocket and refreshes server-rendered HTML with htmx.
If a worker disappears mid-job, the job is
shown as failed after its deadline and can be started again.

To exercise the SSH collector against a disposable test host, set
`STELLAR_TEST_SSH_CONFIG`, `STELLAR_TEST_SSH_KNOWN_HOSTS`,
`STELLAR_TEST_SSH_ALIAS` and `STELLAR_TEST_SSH_EXPECTED_OS`, then run
`uv run pytest src/tests/units/test_server_checks.py::test_real_ssh_collection`.
The test reads host metadata and verifies host-key rejection.

## Verify

Run `make lint` and `make test` for the local Python checks.
[PR checks](.github/workflows/checks.yaml) for `main` run on Linux amd64 and
arm64. To reproduce them locally, use Node.js, ShellCheck, Docker Compose
and ssh-keygen.

```sh
node --check src/static/js/inventory.js
shellcheck scripts/verify-containers.sh
bash scripts/verify-containers.sh
```

The script builds the images and runs lint, PostgreSQL migrations, pytest,
loopback TCP/UDP checks and HTTP/WebSocket tests. It provisions PostgreSQL,
Redis and a Debian SSH target with temporary keys in an isolated Compose
project. The SSH collector connects as an unprivileged user. No credentials
for a real server are needed. Skipped tests fail this full check.
Logs are saved under `.local/verification/`.
For host PostgreSQL e2e setup, see the
[HTTP test guide](src/tests/e2e/README.md). See [security scans](docs/security-scanning.md)
for scan coverage and reporting.

## Release

Stellar and Stellar Agent use calendar tags in the form `YYYY.M.N`, where
`YYYY` is the four-digit year, `M` is the month (1–12) and `N` is the release
number within that month. Omit the `v` prefix and leading zeros. For example,
`2026.12.3` and `2027.1.3` are valid tags.

After checks pass on `main`, tag that commit. Replace the example with the
intended release version.

```sh
git tag -a 2026.12.3 -m "Stellar 2026.12.3"
git push origin refs/tags/2026.12.3
```

The Release workflow runs the checks and scans on the tagged commit before GHCR
publication. It builds the native AMD64 and ARM64 images, verifies both platforms
in the versioned index, and then points `latest` to the same index. It creates
the GitHub Release after verification.

Set the GHCR package visibility to public to enable anonymous pulls after the
first publication. For a private package, authenticate to GHCR before pulling.
Use the versioned image with the PostgreSQL configuration above.

```sh
docker pull ghcr.io/dmitryburnaev/stellar:2026.12.3
DOCKER_IMAGE=ghcr.io/dmitryburnaev/stellar:2026.12.3 docker compose up --no-build -d app worker scheduler
```
