# Monitoring

Alerts on ERROR logs and on a service that stops answering, independent of the services themselves:

```
log files        -> Alloy -> Loki       -> Grafana Alerting -> Mezon webhook
health endpoints -> Alloy -> Prometheus ->
```

Only the orchestrator is covered so far.

| Alert | Fires when |
|---|---|
| Service logged errors | A module logged ERROR in the last 5 minutes, one alert per module |
| Service not responding | `/health` failed for 2 minutes, or there is no monitoring data at all |
| Service dependency down | `/health/redis` or `/health/postgres` failed for 2 minutes while the service itself answers |

Tested locally with Grafana 12.3.3, Loki 3.5.0, Prometheus 3.5.0 and Alloy 1.8.0. Not deployed to a server yet.

## Files

| Path | Purpose |
|---|---|
| `alloy/config.alloy` | Which logs to read and which endpoints to poll, and their labels |
| `loki/config.yaml` | Log storage, kept for 7 days |
| `grafana/provisioning/datasources/` | Connects Grafana to Loki and Prometheus |
| `grafana/provisioning/alerting/` | Alert rules, Mezon message, where and how often to send |

## Settings

| Variable | Used by | Meaning |
|---|---|---|
| `LOKI_URL` | Alloy, Grafana | Loki address, e.g. `http://localhost:3100` on a server |
| `PROMETHEUS_URL` | Alloy, Grafana | Prometheus address, e.g. `http://localhost:9090` on a server |
| `ORCHESTRATOR_URL` | Alloy | Address whose `/health*` endpoints are polled, e.g. `http://localhost:8002` |
| `DEPLOY_ENV` | Alloy | `env` label: `local`, `dev`, `prod` |
| `ALERT_WEBHOOK_URL` | Grafana | Full webhook URL, contains a token |

- Log text is not included in alerts because it can contain meeting content.
- `policies.yaml` replaces the organisation's whole notification policy tree. On a Grafana that already has policies, merge it by hand.
- The Mezon message needs Grafana 12 or later (custom webhook payload).
- Grafana applies notification changes every 60 seconds. Until then alerts still go to the previous address.

## Before running on a server

- `alloy/config.alloy`: replace `/logs/...` with the real log path.
- `loki/config.yaml`: replace `/loki` with the data directory, and keep port 3100 internal because Loki has no authentication here.
- Prometheus: start it with `--web.enable-remote-write-receiver`, and keep port 9090 internal.
- Deploy the orchestrator version that has `/health` before this config, otherwise "not responding" fires at once.
- Set the variables above in the environment of the Alloy and Grafana services.
