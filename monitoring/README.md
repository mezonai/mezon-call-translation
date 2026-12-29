# Monitoring

Alerts on ERROR logs, independent of the services themselves:

```
log files -> Alloy -> Loki -> Grafana Alerting -> Mezon webhook
```

Tested locally with Grafana 12.3.3, Loki 3.5.0 and Alloy 1.8.0. Not deployed to a server yet.

## Files

| Path | Purpose |
|---|---|
| `alloy/config.alloy` | Which logs to read, and their labels |
| `loki/config.yaml` | Log storage, kept for 7 days |
| `grafana/provisioning/datasources/` | Connects Grafana to Loki |
| `grafana/provisioning/alerting/` | Alert rule, Mezon message, where and how often to send |

## Settings

| Variable | Used by | Meaning |
|---|---|---|
| `LOKI_URL` | Alloy, Grafana | Loki address, e.g. `http://localhost:3100` on a server |
| `DEPLOY_ENV` | Alloy | `env` label: `local`, `dev`, `prod` |
| `ALERT_WEBHOOK_URL` | Grafana | Full webhook URL, contains a token |

- Log text is not included in alerts because it can contain meeting content.
- `policies.yaml` replaces the organisation's whole notification policy tree. On a Grafana that already has policies, merge it by hand.
- The Mezon message needs Grafana 12 or later (custom webhook payload).
- Grafana applies notification changes every 60 seconds. Until then alerts still go to the previous address.

## Before running on a server

- `alloy/config.alloy`: replace `/logs/...` with the real log path. Only the orchestrator is read so far.
- `loki/config.yaml`: replace `/loki` with the data directory, and keep port 3100 internal because Loki has no authentication here.
- Set the variables above in the environment of the Alloy and Grafana services.
