# systemd deployment

Installs Grafana, Loki, Prometheus and Alloy next to the orchestrator on one Ubuntu server, without Docker. Tested on Ubuntu 22.04 (x86_64).

For a server that has **no Grafana yet**. If it has one, use [../existing-grafana/README.md](../existing-grafana/README.md) instead. Do not copy these files into a Grafana that is already in use:

- `datasources/prometheus.yaml` stops Grafana from starting if it already has a data source named "Prometheus" with another uid.
- `policies.yaml` replaces all existing notification policies.

## Before you start

- Ports 3300, 3100, 9090, 9095 and 12345 must be free. This must print nothing:
  ```bash
  ss -ltn | grep -E ':(3300|3100|9090|9095|12345) '
  ```
  If 3300 is taken, set another `GF_SERVER_HTTP_PORT` in step 2.
- About 2 GB of free disk space and 1 GB of available memory: `df -h /` and `free -h`. The programs take 1.2 GB on disk and about 700 MB of memory together.

Run everything below from the `monitoring/` folder of the repository, on the server.

## 1. Copy the configuration

```bash
sudo mkdir -p /etc/mezon-monitoring
sudo cp -r alloy loki prometheus grafana /etc/mezon-monitoring/
```

## 2. Fill in the settings

```bash
sudo install -m 600 deploy/systemd/alloy.env.example /etc/mezon-monitoring/alloy.env
sudo install -m 600 deploy/systemd/grafana.env.example /etc/mezon-monitoring/grafana.env
sudo nano /etc/mezon-monitoring/alloy.env      # set DEPLOY_ENV and the log path
sudo nano /etc/mezon-monitoring/grafana.env    # fill in ALERT_WEBHOOK_URL and GF_SECURITY_ADMIN_PASSWORD
```

`openssl rand -hex 16` generates a password. Only root can read these files. Do not paste them into chat or commit them.

## 3. Install the systemd files

Do this before step 5: the packages start Loki and Alloy as soon as they are installed.

```bash
sudo install -m 644 deploy/systemd/prometheus.service /etc/systemd/system/prometheus.service
for name in loki alloy grafana-server; do
  sudo install -D -m 644 deploy/systemd/$name.conf /etc/systemd/system/$name.service.d/mezon.conf
done
sudo systemctl daemon-reload
```

## 4. Install Prometheus

It is not in the Grafana package repository, so it comes from GitHub. `sha256sum` must print `OK`.

```bash
cd "$(mktemp -d)"
curl -fLO https://github.com/prometheus/prometheus/releases/download/v3.5.0/prometheus-3.5.0.linux-amd64.tar.gz
echo "e811827af26d822afb09a4f28314f61b618b12cff5369835a67f674d8b46f39a  prometheus-3.5.0.linux-amd64.tar.gz" | sha256sum -c
```

```bash
tar xzf prometheus-3.5.0.linux-amd64.tar.gz
sudo install -m 755 prometheus-3.5.0.linux-amd64/prometheus /usr/local/bin/prometheus
sudo useradd --system --no-create-home --shell /usr/sbin/nologin prometheus
rm -r prometheus-3.5.0.linux-amd64*
cd -
```

## 5. Install Grafana, Loki and Alloy

`NEEDRESTART_MODE=l` stops apt from restarting other services on the server. `apt-mark hold` keeps `apt upgrade` from changing the versions.

```bash
sudo mkdir -p /etc/apt/keyrings
sudo curl -fsSL https://apt.grafana.com/gpg.key -o /etc/apt/keyrings/grafana.asc
echo "deb [signed-by=/etc/apt/keyrings/grafana.asc] https://apt.grafana.com stable main" | sudo tee /etc/apt/sources.list.d/grafana.list
sudo apt-get update
sudo NEEDRESTART_MODE=l apt-get install -y grafana=12.3.3 loki=3.5.0 alloy=1.8.0-1
sudo apt-mark hold grafana loki alloy
sudo apt-get clean
```

## 6. Start

This version of the orchestrator has the `/health` endpoints that the monitoring polls, and no longer sends alerts itself. So restart it now, not earlier, to keep the time without alerts short:

```bash
sudo systemctl restart mezon-orchestrator-service
sleep 15
curl -i http://127.0.0.1:8002/health    # must say 200
```

Alloy runs as its own user, `alloy`, and must be able to read the log file. This must print `OK`:

```bash
LOG=$(sudo sed -n 's/^ORCHESTRATOR_LOG_FILE=//p' /etc/mezon-monitoring/alloy.env)
sudo -u alloy ls "$(dirname "$LOG")" > /dev/null && sudo -u alloy head -c 1 "$LOG" > /dev/null && echo OK
```

If it prints an error instead, see [No permission to read the log](#no-permission-to-read-the-log).

Then start the monitoring:

```bash
sudo systemctl enable prometheus loki alloy grafana-server
sudo systemctl restart prometheus loki alloy grafana-server
```

## 7. Check

The first start of Grafana creates its database and can take a few minutes. Wait until this prints `"database": "ok"`:

```bash
curl -s http://127.0.0.1:3300/api/health
```

```bash
systemctl is-active prometheus loki alloy grafana-server    # active, 4 times
ss -ltn | grep -E ':(3300|3100|9090|9095|12345) '           # every line shows 127.0.0.1
```

This must print one line each for `alive`, `redis`, `postgres` and `restarts`:

```bash
curl -sG http://127.0.0.1:9090/api/v1/query --data-urlencode 'query={__name__=~"probe_success|node_systemd_service_restart_total"}' \
  | grep -o '"check":"[a-z]*"'
```

**Required:** check that the logs arrive. Without them everything looks fine, but no error is ever reported. This asks the orchestrator for an address that does not exist, so that it logs a line, and then looks for that line in Loki. It must print `GET /monitoring-check`:

```bash
curl -s -o /dev/null http://127.0.0.1:8002/monitoring-check
sleep 15
curl -sG http://127.0.0.1:3100/loki/api/v1/query_range --data-urlencode 'query={service="orchestrator"} |= "/monitoring-check"' \
  | grep -o 'GET /monitoring-check' | head -1
```

If it prints nothing, look at `journalctl -u alloy -n 50 --no-pager`, and check `ORCHESTRATOR_LOG_FILE` in `/etc/mezon-monitoring/alloy.env`. The line is only written when the orchestrator's `LOG_LEVEL` is `INFO` or `DEBUG`.

Errors that were already in the log file before the first start are not reported.

Grafana only listens on the server itself. Open a tunnel **from your own computer**, keep it running, then go to http://localhost:3300 (user `admin`):

```bash
ssh -L 3300:127.0.0.1:3300 <user>@<server>
```

- **Logs**: Explore, data source Loki, query `{service="orchestrator"}`. Add `source="journal"` for the output of a failed start.
- **Alerts**: Alerting, Alert rules, folder Mezon Call.

If the monitoring was off for a long time, one "No data" message followed by RESOLVED can arrive when it starts again. That is normal.

## No permission to read the log

Only needed when the check in step 6 does not print `OK`. Find the folders that are closed to other users, their permissions end in `---`:

```bash
namei -l "$LOG"
```

Open them for the user `alloy` only. The `d:` part also covers the new log file that is created every midnight:

```bash
sudo apt-get install -y acl
sudo setfacl -m u:alloy:x /path/to/closed/folder    # once for each closed folder above logs/
sudo setfacl -m u:alloy:rx,d:u:alloy:r "$(dirname "$LOG")"
sudo setfacl -m u:alloy:r "$LOG"
```

Then repeat the check in step 6.

## Daily use

| Task | Command |
|---|---|
| See why one of the four does not work | `journalctl -u loki -n 50 --no-pager` |
| Apply a changed config from the repository | Step 1, then `sudo systemctl restart loki prometheus alloy grafana-server` |
| Apply a changed file from `deploy/systemd/` | Step 3, then the same restart |
| Stop all alerts, e.g. during maintenance | `sudo systemctl stop grafana-server` |
| Change the admin password | `sudo grafana-cli admin reset-admin-password '<new>'` |

## Uninstall

Deletes the stored logs, metrics and Grafana data too. The orchestrator is not affected.

```bash
sudo systemctl disable --now grafana-server alloy loki prometheus
sudo apt-mark unhold grafana loki alloy
sudo NEEDRESTART_MODE=l apt-get purge -y grafana loki alloy
sudo rm -rf /etc/systemd/system/{loki,alloy,grafana-server}.service.d /etc/systemd/system/prometheus.service
sudo rm -rf /etc/mezon-monitoring /etc/grafana /var/log/grafana
sudo rm -rf /var/lib/{prometheus,loki,alloy,grafana} /usr/local/bin/prometheus
sudo rm -f /etc/apt/sources.list.d/grafana.list /etc/apt/keyrings/grafana.asc
sudo userdel prometheus
sudo systemctl daemon-reload
```
