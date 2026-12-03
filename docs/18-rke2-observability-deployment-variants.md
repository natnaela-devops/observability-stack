# RKE2 observability: standard and direct-to-Data-Prepper deployment variants

**Scope:** Sanitized deployment choices and field-validated operational procedures; no customer-specific addresses, credentials or raw production YAML. This page supplements the [standard Collector/Operator onboarding](05-kubernetes-telemetry-onboarding.md), not replaces it.

## Choose one verified signal path

| Signal | Standard reference architecture | Alternative previously deployed/verified |
|---|---|---|
| Kubernetes stdout | Fluent Bit -> OpenTelemetry Collector -> Data Prepper | Fluent Bit DaemonSet -> Data Prepper HTTP log receiver |
| Application traces | Java agent -> in-cluster Collector -> Data Prepper | Java agent -> approved external OTLP trace receiver in Data Prepper |
| Kubernetes kubelet metrics | Collector / Prometheus integrations | External Prometheus HTTPS-scrapes kubelet/cAdvisor/resource endpoints |
| Kubernetes object metrics | kube-state-metrics / Prometheus | External Prometheus scrapes an internally exposed kube-state-metrics Service |
| Host metrics | node_exporter and process exporter | Per-host node_exporter, with actual target/port verified |
| Search/UI | OpenSearch + Dashboards outside RKE2 | Same: dedicated Linux/systemd hosts, not a second cluster installation |

**Do not install an Operator or Collector merely because it exists in the standardized lab reference.** Determine the deployed pipeline and its authentication, TLS, cardinality, buffering and retry behavior first; avoid adding a second sender that duplicates logs and traces.

## RKE2 prerequisites (common)

- Existing healthy RKE2 cluster and cluster-admin **for installation only**; workloads use least privilege. Use the right \`KUBECONFIG\` on server nodes (e.g., the RKE2 system config), not a \`sudo bash\` shell that loses the kubeconfig and falls back to localhost:8080.
- RKE2 uses containerd/CRI; Fluent Bit normally tails \`/var/log/containers\` links backed by \`/var/log/pods\`, not Docker JSON directory assumptions. Set correct multiline parser, offsets/DB, log rotation, filesystem buffers and retry/backoff limits.
- Pin Helm chart versions and image digests; preflight node tolerations, ServiceAccount permissions, requests/limits, chart values and internal registry availability.
- Verify private network egress from workloads/collectors to the authorized receiver, plus external metrics access to selected internal targets. Scheme, certificates, SAS/auth and security policies must match the real receiver.
- Do not deploy OpenSearch, Data Prepper, Dashboards or Prometheus into RKE2 when those functions already run on isolated observability hosts.

## Fluent Bit direct-to-Data-Prepper option

~~~text
Pods -> containerd CRI -> /var/log/containers -> Fluent Bit (DaemonSet)
     -> Data Prepper HTTP source (/log/ingest on configured listener)
     -> restricted OpenSearch writer -> logs indexes -> Dashboards
~~~

Before any change inspect: Fluent Bit namespace/DaemonSet and ready-vs-desired nodes, ServiceAccount/RBAC, image digest, chart release, enabled inputs/outputs, buffer volumes, receiver's actual HTTP/TLS/auth settings, index freshness and backpressure. Use approved routes and auth; never place OpenSearch admin credentials in Fluent Bit configuration.

Production logs may carry personal data, so do not print raw samples into public tickets or diagnostics. Inspect field existence/mappings and sanitized metadata only.

## External Prometheus / secure kubelet scraping option

A verified production implementation used:
- A dedicated namespaced ServiceAccount (e.g., \`monitoring/external-prometheus\`) for the external Prometheus scraper.
- \`get\` permission only on core Kubernetes \`nodes/metrics\`; do not grant \`nodes/proxy\` or Secret access. Use a minimal ClusterRole and ClusterRoleBinding for that ServiceAccount.
- HTTPS kubelet endpoints \`:10250/metrics/cadvisor\` and \`:10250/metrics/resource\` with kubelet **server CA verification and SAN matching**; unauthorized GET should return 401/403, not expose metrics.
- TokenRequest-based **short-lived tokens** rotated through a locked-down delivery/receiver mechanism, with explicit secret-file permissions. An incorrectly unrestricted SSH key once exposed an ephemeral token and required replacing the account/token.
- Separately scraped node exporter and kube-state-metrics endpoints, restricted to the approved Prometheus source IPs and internal network. Do not assume node_exporter uses its default :9100 port.

RBAC reference (template only; compare to already-installed objects before apply):

~~~yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: observability-kubelet-metrics
rules:
  - apiGroups: [""]
    resources: ["nodes/metrics"]
    verbs: ["get"]
~~~

Correct impersonated check:

~~~bash
kubectl auth can-i get nodes --subresource=metrics \
  --as=system:serviceaccount:monitoring:external-prometheus
kubectl auth can-i get nodes --subresource=proxy \
  --as=system:serviceaccount:monitoring:external-prometheus
kubectl auth can-i list secrets -A \
  --as=system:serviceaccount:monitoring:external-prometheus
~~~

The test is security-sensitive: ensure only \`nodes/metrics\` reports yes. The \`external-prometheus\` name is an **illustrative operator naming choice**, not a universal required name.

Do not store bearer tokens, kubeconfigs, SSH private keys or protected CA key material in Git. Alert on timer failure, token expiry, CA expiry and unavailable scrape targets.

## Java tracing and development-team boundary

Check each deployed Java image **before** applying the public standard's opt-in injection annotations: a JVM already running an embedded Java agent must not receive a second injected agent. Set accurate service name, exporter target/protocol/TLS, sampling policy and resource labels; validate propagated Trace IDs across instrumented downstream services.

Zero trace IDs in stdout logs may be a logging/MDC formatting problem even when application traces exist. A full account or phone number may not appear in spans because identifiers are masked or omitted. Do not construct a correlation using the last four digits or approximate timestamps. Application teams own the reliable transaction-to-trace identifier contract.

## Validation and rollback checklist

1. \`kubectl get nodes -o wide\`; confirm all expected nodes ready and version compatibility.
2. Verify collector/Fluent Bit desired vs ready and runtime chart/image versions; confirm no duplicate receivers.
3. Verify HTTPS/protected receiver ports, CA and data source credentials, recent Data Prepper pipeline health, and increasing log and APM document counts.
4. Verify Prometheus target status, kubelet \`nodes/metrics\` scope, node/kube-state-metrics series and exporter reachability.
5. Validate sampled multi-service traces with exact Trace IDs and log-to-trace context where populated.
6. Record explicit tested rollback to the prior pinned chart/image/config, with narrowly scoped changes and snapshots before disruptive work.

The [production lessons](17-production-lessons-and-search-correlation.md) explain search, mapping and logging evidence. Installation of a complete alternative telemetry path should be staged and justified, not silently combined with the current Operator/Collector stack.
