# Server with an existing Grafana and Prometheus

Adds Loki, Alloy and the alerts to a CentOS 8 server that already runs Grafana and Prometheus. For a server without them, use [../systemd/README.md](../systemd/README.md).

What changes in the existing programs:

- **Prometheus**: one more flag and one restart.
- **Grafana**: four new files, one systemd drop-in and one restart. Existing dashboards, data sources, contact points and notification policies are not changed.

Tested with Grafana 12.3.3 and Prometheus 3.9.1 as systemd services, in a Rocky Linux 8 container. **Not tested: SELinux in enforcing mode, and a real CentOS 8 server.**

## Before you start

Grafana, Prometheus and the orchestrator must run on this server **as systemd services, not in Docker**. This must print `active` 3 times:

```bash
systemctl is-active grafana-server prometheus mezon-orchestrator-service
```

Then check:

| Check | Command | Needed |
|---|---|---|
| Grafana version | `grafana-server -v` | 12 or later |
| Free memory and disk | `free -h`, `df -h /var` | 1 GB available, 2 GB free |
| Free ports | `ss -ltn \| grep -E ':(3100\|9095\|12345) '` | prints nothing |
| Names not used yet | Grafana, Alerting, Contact points and Connections, Data sources | no contact point `mezon` or `mezon-events`, no data source `Loki` |

**Do not install the new orchestrator version yet.** It no longer sends alerts itself, step 6 says when.

Run everything below in one terminal, from the `monitoring/` folder of the repository on the server.

## 1. Fill in the values of this server

All later commands use these variables. Set them again if you open a new terminal.

```bash
PROMETHEUS_URL=http://127.0.0.1:9090
GRAFANA_URL=http://127.0.0.1:3000
ORCHESTRATOR_URL=http://127.0.0.1:8002
GRAFANA_PROVISIONING=/etc/grafana/provisioning
LOG=/path/to/mezon-call-translation/Architect_MultiClient_Server/orchestrator_service/logs/mezon-orchestrator-service.log
PROMETHEUS_DATASOURCE_UID=
```

For the last one, open Grafana, Connections, Data sources, Prometheus. The uid is the last part of the page address, after `edit/`.

This must print `OK`:

```bash
sudo test -f "$LOG" && sudo test -d "$GRAFANA_PROVISIONING/alerting" && [ -n "$PROMETHEUS_DATASOURCE_UID" ] \
  && curl -sf -o /dev/null "$PROMETHEUS_URL/-/ready" && curl -sf -o /dev/null "$GRAFANA_URL/api/health" && echo OK
```

## 2. Back up

```bash
BACKUP=/root/before-mezon-monitoring
sudo mkdir -p "$BACKUP"
sudo cp -a /etc/grafana "$BACKUP/"
systemctl cat prometheus | sudo tee "$BACKUP/prometheus.service.txt" > /dev/null
```

Contact points and alerts made in the Grafana web page are in its database, by default `/var/lib/grafana/grafana.db`. Back it up the way you normally do.

## 3. Let Prometheus receive metrics

Add this line to the `ExecStart` command, before its last line. Every line of the command except the last one ends with `\`:

```
  --web.enable-remote-write-receiver \
```

```bash
sudo systemctl edit --full prometheus
sudo systemctl restart prometheus
sleep 10
curl -s "$PROMETHEUS_URL/api/v1/status/flags" | grep -o '"web.enable-remote-write-receiver":"[a-z]*"'    # must say true
```

If the flags are in a separate file (`systemctl cat prometheus` shows an `EnvironmentFile`), add the flag there instead.

From now on, everyone who can reach the Prometheus port can also write to it. If this prints `0.0.0.0` or `*`, make sure that the firewall blocks the port from outside:

```bash
ss -ltn | grep ":${PROMETHEUS_URL##*:} "
```

## 4. Copy the configuration

```bash
sudo mkdir -p /etc/mezon-monitoring
sudo cp -r alloy loki /etc/mezon-monitoring/
for name in loki alloy; do
  sudo install -D -m 644 deploy/systemd/$name.conf /etc/systemd/system/$name.service.d/mezon.conf
done
sudo systemctl daemon-reload

sudo install -m 600 deploy/systemd/alloy.env.example /etc/mezon-monitoring/alloy.env
sudo sed -i \
  -e "s|^DEPLOY_ENV=.*|DEPLOY_ENV=prod|" \
  -e "s|^ORCHESTRATOR_LOG_FILE=.*|ORCHESTRATOR_LOG_FILE=$LOG|" \
  -e "s|^ORCHESTRATOR_URL=.*|ORCHESTRATOR_URL=$ORCHESTRATOR_URL|" \
  -e "s|^PROMETHEUS_URL=.*|PROMETHEUS_URL=$PROMETHEUS_URL|" /etc/mezon-monitoring/alloy.env

sudo install -m 600 deploy/existing-grafana/grafana.env.example /etc/mezon-monitoring/grafana.env
sudo sed -i "s|^PROMETHEUS_DATASOURCE_UID=.*|PROMETHEUS_DATASOURCE_UID=$PROMETHEUS_DATASOURCE_UID|" /etc/mezon-monitoring/grafana.env
sudo vi /etc/mezon-monitoring/grafana.env    # fill in ALERT_WEBHOOK_URL
```

`ALERT_WEBHOOK_URL` contains a token. Only root can read the file. Do not paste it into chat or commit it.

## 5. Install Loki and Alloy

The repository stays disabled, so `dnf upgrade` does not change the versions. `--disablerepo='*'` is there because the CentOS 8 repositories no longer exist and can make `dnf` fail.

```bash
sudo tee /etc/yum.repos.d/mezon-monitoring.repo > /dev/null <<'EOF'
[mezon-monitoring]
name=Grafana packages for mezon monitoring
baseurl=https://rpm.grafana.com
gpgcheck=1
gpgkey=https://rpm.grafana.com/gpg.key
enabled=0
EOF
sudo dnf install -y --disablerepo='*' --enablerepo=mezon-monitoring loki-3.5.0 alloy-1.8.0
```

If this prints another file, a Grafana repository is already set up. Add the line `excludepkgs=loki,alloy` to it, otherwise `dnf upgrade` can still change them:

```bash
grep -l 'rpm.grafana.com\|packages.grafana.com' /etc/yum.repos.d/*.repo | grep -v mezon-monitoring
```

Alloy runs as its own user, `alloy`, and must be able to read the log file. This must print `OK`:

```bash
sudo -u alloy ls "$(dirname "$LOG")" > /dev/null && sudo -u alloy head -c 1 "$LOG" > /dev/null && echo OK
```

If it prints an error instead, find the folders that are closed to other users, their permissions end in `---`:

```bash
namei -l "$LOG"
```

Open them for the user `alloy` only, then repeat the check. The `d:` part also covers the new log file that is created every midnight:

```bash
sudo setfacl -m u:alloy:x /path/to/closed/folder    # once for each closed folder above logs/
sudo setfacl -m u:alloy:rx,d:u:alloy:r "$(dirname "$LOG")"
sudo setfacl -m u:alloy:r "$LOG"
```

## 6. Update the orchestrator and start

Install the new orchestrator version now, the way you normally do, and restart it. From here until the end of step 7 nothing reports its errors, so do both steps right after each other.

```bash
curl -i "$ORCHESTRATOR_URL/health"    # must say 200
```

```bash
sudo systemctl enable loki alloy
sudo systemctl restart loki alloy
sleep 30
systemctl is-active loki alloy                    # active, 2 times
ss -ltn | grep -E ':(3100|9095|12345) '           # every line shows 127.0.0.1
```

**Required:** check that the logs arrive. This asks the orchestrator for an address that does not exist, so that it logs a line, and then looks for that line in Loki. It must print `GET /monitoring-check`:

```bash
curl -s -o /dev/null "$ORCHESTRATOR_URL/monitoring-check"
sleep 15
curl -sG http://127.0.0.1:3100/loki/api/v1/query_range --data-urlencode 'query={service="orchestrator"} |= "/monitoring-check"' \
  | grep -o 'GET /monitoring-check' | head -1
```

The line is only written when the orchestrator's `LOG_LEVEL` is `INFO` or `DEBUG`.

Check that the metrics arrive. This must print one line each for `alive`, `redis`, `postgres`, `restarts` and `log_file`:

```bash
curl -sG "$PROMETHEUS_URL/api/v1/query" --data-urlencode 'query={check=~".+"}' | grep -o '"check":"[a-z_]*"' | sort -u
```

If one of the checks fails, look at `journalctl -u alloy -n 50 --no-pager`. If SELinux is on (`getenforce` says `Enforcing`), also look for blocked access, this must print nothing:

```bash
sudo ausearch -m avc -ts recent | grep -E 'loki|alloy|prometheus|grafana'
```

## 7. Add the alerts to Grafana

The file names start with `mezon-`, so they do not replace existing files. Do not copy `policies.yaml` or `datasources/prometheus.yaml`: the first replaces all notification policies, the second can stop Grafana from starting.

```bash
A=grafana/provisioning/alerting
sudo install -m 644 deploy/existing-grafana/rules.yaml "$GRAFANA_PROVISIONING/alerting/mezon-rules.yaml"
sudo install -m 644 $A/contact-points.yaml "$GRAFANA_PROVISIONING/alerting/mezon-contact-points.yaml"
sudo install -m 644 $A/templates.yaml "$GRAFANA_PROVISIONING/alerting/mezon-templates.yaml"
sudo install -m 644 grafana/provisioning/datasources/loki.yaml "$GRAFANA_PROVISIONING/datasources/mezon-loki.yaml"
sudo install -D -m 644 deploy/existing-grafana/grafana-server.conf /etc/systemd/system/grafana-server.service.d/mezon.conf
sudo systemctl daemon-reload
sudo systemctl restart grafana-server
sleep 30
curl -s "$GRAFANA_URL/api/health"    # must say "database": "ok"
```

**If Grafana does not start**, take the files away again and look for the reason in `journalctl -u grafana-server -n 100 --no-pager`:

```bash
sudo rm "$GRAFANA_PROVISIONING"/{alerting,datasources}/mezon-*.yaml
sudo systemctl restart grafana-server
```

## 8. Check the alerts

- Grafana, Alerting, Alert rules, folder Mezon Call: 7 rules, none of them in the state Error.
- Grafana, Alerting, Notification policies: the same as before.
- When Loki is down, two messages come: "Loki not answering" and "Service logged errors". Only the first one is followed by RESOLVED.
- Stop the orchestrator when nobody is in a call. After about 3 minutes Mezon gets "Not responding for 2 minutes", and after the start "Responding again":
  ```bash
  sudo systemctl stop mezon-orchestrator-service
  sleep 240
  sudo systemctl start mezon-orchestrator-service
  ```

## Update the configuration later

After a change in the repository, repeat the copy commands of step 4 (only the first block) or step 7, then:

```bash
sudo systemctl restart loki alloy grafana-server
```

## Uninstall

The new orchestrator has no alerts without this monitoring.

Grafana keeps alerts and data sources when their files are deleted, so it has to be told to remove them:

```bash
sudo rm "$GRAFANA_PROVISIONING"/{alerting,datasources}/mezon-*.yaml
sudo install -m 644 deploy/existing-grafana/remove/alerting.yaml "$GRAFANA_PROVISIONING/alerting/mezon-remove.yaml"
sudo install -m 644 deploy/existing-grafana/remove/datasource.yaml "$GRAFANA_PROVISIONING/datasources/mezon-remove.yaml"
sudo systemctl restart grafana-server
sleep 30
curl -s "$GRAFANA_URL/api/health"
```

When Grafana is up again:

```bash
sudo rm "$GRAFANA_PROVISIONING"/{alerting,datasources}/mezon-remove.yaml
sudo systemctl disable --now loki alloy
sudo dnf remove -y --disablerepo='*' loki alloy
sudo rm -rf /etc/systemd/system/{loki,alloy,grafana-server}.service.d/mezon.conf /etc/mezon-monitoring
sudo rm -rf /var/lib/loki /var/lib/alloy /etc/loki /etc/alloy /etc/yum.repos.d/mezon-monitoring.repo
sudo systemctl daemon-reload
sudo systemctl restart grafana-server
```

Remove the flag from step 3 with `sudo systemctl edit --full prometheus` and restart Prometheus, unless something else uses it by now.
