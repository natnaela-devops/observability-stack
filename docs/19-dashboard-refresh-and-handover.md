# OpenSearch Dashboards refresh policy and DevOps operations handover

## Dashboard refresh policy

Dashboard refresh controls are separate from the absolute/relative time range. **Target policy** (not a claim that production settings have been changed):

| Dashboard classification | Intended auto-refresh |
|---|---|
| Explicitly real-time dashboard | Keep current short live interval |
| Executive, application, APM, logs, service health, infrastructure and Kubernetes dashboards | 5 minutes (300,000 ms) |
| Dashboard not yet classified | Inventory and classify before changing |

**Avoid global** \`timepicker:refreshIntervalDefaults\` for this purpose: a global setting can unintentionally change live dashboards, private saved-search pages and user defaults. Set and verify the appropriate **per-dashboard** state where supported by the installed OpenSearch Dashboards version.

For saved objects, time range persistence (\`timeRestore\`) and the refresh interval may be represented separately or by the saved search/dashboard state. **Do not assume** adding an arbitrary \`refreshInterval\` JSON field always produces durable behavior in OpenSearch Dashboards 3.x.

Safe production workflow:
1. Export the existing dashboard saved objects and Workspace metadata, preserving current data-source references, index-pattern IDs and panel layout.
2. Inventory every dashboard ID/title and its current refresh/time-state. Identify the **exact** real-time dashboard by ID, not title matching alone.
3. In the UI, set each other dashboard to 5 minutes and enable refresh. Save with time settings where supported.
4. Reopen in a new session and verify that the interval was persisted; verify the explicitly real-time dashboard did not change.
5. For bulk updates, validate the API schema and export/import workflow for the **exact installed version** in a nonproduction Workspace. Use optimistic concurrency/Saved Object version controls, diff the before/after objects and verify rollback.
6. Do not overwrite existing range presets, dashboard references, panel query state, or private time choices merely to change a timer.

**Operational state:** The five-minute interval was **requested**, but no successful write/verification has been captured in the source record. Record the eventual implementation separately after live proof.

## Daily operations

Before making any change, determine which deployed architecture is active. In the reference deployment OpenSearch, Dashboards, Data Prepper and Prometheus run as systemd services on dedicated hosts, while RKE2 contains Fluent Bit/metrics collectors and selected Java agents. Other supported deployments may additionally run the OTel Operator and Collector gateway.

### Host checks

~~~bash
systemctl is-active opensearch opensearch-dashboards data-prepper prometheus observability-search
ss -lnt
df -h
free -h
~~~

Inspect service-specific journals with output redacted. Check HTTPS endpoint certificate validity, actual authenticated API response bodies, OpenSearch shard status, available disk space/heap and fresh index timestamps. A running service can still have failed ingestion or sink errors.

### RKE2 checks

~~~bash
kubectl get nodes -o wide
kubectl get daemonsets -A
kubectl get deployments -A
kubectl auth can-i get nodes --subresource=metrics \
  --as=system:serviceaccount:monitoring:external-prometheus
~~~

Verify Fluent Bit coverage on intended nodes, adequate log buffers and actual output receiver; agent/Collector status where present; known traces and log message mapping; exporter targets and valid bearer-token rotation. For an RKE2 server node, ensure the correct kubeconfig and restricted access.

### Dashboards and search checks

- Confirm the production HTTPS OpenSearch data source remains selected. Saved-object IDs may include a retired data-source prefix; inspect actual references.
- Confirm all expected dashboards and data views are present in the right Workspace; check panel results for a restricted viewer as well as an admin.
- Validate Log Search and exact Trace ID search separately from customer-identifier-to-transaction correlation.
- Validate Prometheus direct-query source and RBAC; a zero-incident panel may be empty because its query filters out zeroes, not because metrics are missing.
- Confirm auto-refresh policy only after an actual saved-and-reopened UI check.

## Common failures and narrow recovery

| Failure | First inspection | Avoid |
|---|---|---|
| OpenSearch unavailable | Disk/heap, service journal, REST TLS, shard health | Restoring files over a running node |
| Dashboards fails / 'No Living connections' | Server CA and separate saved-data-source CA, source engine and RBAC | Disabling TLS verification or mass-replacing saved-object IDs |
| Data Prepper active but no documents | Pipeline listeners, sink 403/connection errors and before/after index counts | Restarting unrelated services or replacing Security config wholesale |
| No application logs | Fluent Bit/Collector tail and buffers, Data Prepper receiver, index freshness | Posting raw customer logs |
| No traces | JVM \`-javaagent\`, OTLP endpoint, service name, sampler and trace pipeline | Double-instrumenting applications |
| Prometheus missing data | Target state, certificate SAN/CA, short-lived token rotation and scrape authorization | Broad nodes/proxy or Secrets permission |
| Developer search fails | Python syntax, systemd, runtime CA/reader, object IDs, mapped fields | Claiming account-to-trace resolution exists without application correlation |

## Changes, backup and security

- Create an authorized change record, identify affected scope, snapshot/export only the relevant config/objects, and check rollback before altering a production service.
- Keep protected environment files, passwords, signing/admin keys, ServiceAccount JWTs, SSH private keys and customer logs **out** of public or private source control when a vault is appropriate.
- OpenSearch full Security, PPL, Observability and other bundled plugins depend on the exact installed distribution. Check before adding offline version-pinned plugin ZIPs.
- Verify backup retention, snapshot repository and **restore** through a real test. A directory named 'backup' is not evidence of recoverability.
- Audit read-only viewer access to the Workspace and cross-Workspace saved objects; any diagnostic \`.kibana\` index grants are security debt until verified/narrowed.
- Do not claim HA for a single-node OpenSearch installation.

## Ownership and unresolved work

| Area | Owner |
|---|---|
| Host/OpenSearch/Data Prepper/Fluent Bit/metrics installation and operations | DevOps |
| Application span context, MDC log layout, business transaction identifier-to-trace correlation | Development team |
| Secret lifecycle, CA rotation, read-only Workspace/role audit | DevOps + security |
| Retention, DR/backup acceptance, audit and operations handover | DevOps + service owner |
| Per-dashboard five-minute refresh except explicit real-time dashboards | DevOps; pending live confirmation |

See [Search and correlation lessons](17-production-lessons-and-search-correlation.md), [RKE2 deployment variants](18-rke2-observability-deployment-variants.md), [version policy](01-version-policy.md), [host bootstrap](06-observability-host-bootstrap.md) and [verification](07-validation-and-evidence.md).

**This standard is a reusable operator guide, not proof of currently deployed versions or settings at any specific customer.**
