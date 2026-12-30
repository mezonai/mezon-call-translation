# Monitoring

Alerts on ERROR logs and on a service that stops answering, independent of the services themselves:

```
log files        -> Alloy -> Loki       -> Grafana Alerting -> Mezon webhook
health endpoints -> Alloy -> Prometheus ->
systemd restarts -> Alloy -> Prometheus ->
```

Only the orchestrator is covered so far.

| Alert | Fires when |
|---|---|
| Service logged errors | The service logged ERROR in the last 5 minutes. One message per module, with the line of code, and the room if the log has it. Every new combination of line and room sends a new message, an error that goes on is repeated after 1 hour |
| Recording problem | A recording failed or lost audio, or the room audio mix failed. One alert per room |
| Service not responding | `/health` failed for 2 minutes, or there is no monitoring data at all |
| Service dependency down | `/health/redis` or `/health/postgres` failed for 2 minutes while the service itself answers |
| Service keeps restarting | systemd restarted it 3 or more times in 10 minutes after a crash. Servers only |
| Log file not readable | Alloy could not read the log file for 5 minutes: missing file, wrong path or no permission |

The first two never send RESOLVED: no new error does not mean that the problem is repaired. The others send it when the check passes again.

Tested with Grafana 12.3.3, Loki 3.5.0, Prometheus 3.5.0 and Alloy 1.8.0, under systemd on Ubuntu 22.04. Not deployed to a server yet.

## Files

| Path | Purpose |
|---|---|
| `alloy/config.alloy` | Which logs to read and which endpoints to poll, and their labels |
| `alloy/systemd.alloy` | Servers only: systemd restarts and journal |
| `loki/config.yaml` | Log storage, kept for 7 days |
| `prometheus/prometheus.yml` | Empty on purpose, Alloy sends the metrics |
| `grafana/provisioning/datasources/` | Connects Grafana to Loki and Prometheus |
| `grafana/provisioning/alerting/` | Alert rules, Mezon message, where and how often to send |
| `deploy/systemd/` | [Guide for a server without Grafana](deploy/systemd/README.md) (Ubuntu) and systemd files |
| `deploy/existing-grafana/` | [Guide for a server that already runs Grafana and Prometheus](deploy/existing-grafana/README.md) (CentOS 8), with its own copy of the alert rules |

## Settings

| Variable | Used by | Meaning |
|---|---|---|
| `LOKI_URL` | Alloy, Grafana | Loki address, e.g. `http://localhost:3100` on a server |
| `PROMETHEUS_URL` | Alloy, Grafana | Prometheus address, e.g. `http://localhost:9090` on a server |
| `ORCHESTRATOR_URL` | Alloy | Address whose `/health*` endpoints are polled, e.g. `http://localhost:8002` |
| `ORCHESTRATOR_LOG_FILE` | Alloy | Full path of the orchestrator's log file |
| `DEPLOY_ENV` | Alloy | `env` label: `local`, `dev`, `prod` |
| `ALERT_WEBHOOK_URL` | Grafana | Full webhook URL, contains a token |

- The orchestrator sends no alerts itself. A server that runs it without this monitoring gets no error messages.
- Log text is not included in alerts because it can contain meeting content. Read it in Grafana, Explore.
- `policies.yaml` replaces the organisation's whole notification policy tree. On a Grafana that is already in use, follow `deploy/existing-grafana/` instead, it does not need this file.
- The line number in an alert belongs to the version that runs on the server, which can be older than the code you have open.
- The Mezon message needs Grafana 12 or later (custom webhook payload).
- Grafana applies notification changes every 60 seconds. Until then alerts still go to the previous address.

## Install on a server

- Without Grafana: [deploy/systemd/README.md](deploy/systemd/README.md)
- With Grafana and Prometheus already running: [deploy/existing-grafana/README.md](deploy/existing-grafana/README.md)
