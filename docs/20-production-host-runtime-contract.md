# Production-qualified host runtime contract

Evidence from a reviewed December 2026 production host export. This is an additional direct-ingestion variant of the standard, not a replacement for the pinned Collector/Operator reference architecture. No organization identifiers, live endpoints, credentials or raw saved objects are included.

## Confirmed versions and components

OpenSearch and Dashboards 3.6.0, bundled JVM 25.0.2, Data Prepper 2.16.0, Prometheus 3.14.0, node_exporter 1.12.1, Python 3.10.12. Alertmanager, process exporter and blackbox exporter are optional; their presence in the public reference does not prove deployment.

OpenSearch single-node deployment used 8 GiB heap, memory_lock, LimitMEMLOCK=infinity, LimitNOFILE=65536 and vm.max_map_count=262144. Size heap and disk for the actual host, not this example. Security plugin with private CA and explicit admin/node certificate DNs is required. Keep both transport and HTTP TLS, disable demo configuration, and never carry DISABLE_SECURITY_PLUGIN=true into the secured standard. Verify installed launcher behavior and systemd overrides before any restart.

Dashboards uses verified HTTPS for its primary connection and its separate saved data sources, workspace and dataset management, Explore logs/traces/metrics, saved-object permissions, basic auth and secure cookies. Recreate credential-bearing data sources from approved runtime credentials. Do not blindly replace IDs.

## Data Prepper

Direct log receiver is a bounded-blocking HTTP source with 2 workers, buffer 10240 and batch 160; trace receiver fans out to raw and service-map pipelines. Keep receivers private; observed receiver TLS was disabled, so this is not end-to-end TLS. OpenSearch sinks use HTTPS, CA certificate, restricted writer, insecure false. The source record may already have serviceName set; fallback order is Kubernetes observability-service label, app label, container name.

Parser handles 32-hex Trace IDs, 16-hex Span IDs, Java/Spring logs, Kubernetes klog, Fluent Bit and logfmt patterns, normalizes level, and falls back to msg/body/log if message is missing. Preserve timestamp field mapping and do not fabricate a transaction-to-trace link. Never expose business identifiers in public evidence.

Data Prepper experimental plugin enablement includes otel_apm_service_map processor and prometheus sink. Trace raw sink index_type trace-analytics-raw. The service-map pipeline uses a 60s window and durable database path; route SERVICE_MAP to OpenSearch index_type otel-v2-apm-service-map and METRIC to the Prometheus remote-write endpoint. Verify exact installed plugin names and schema before deploying. The live systemd unit has an ExecStartPre renderer; renderer source and its inputs were not exported. The rendered pipeline is not a complete installer.

## Prometheus

Observed global scrape and evaluation intervals 30s; kubelet timeout 20s. Reference retention 90d and 200GB; adjust for storage capacity. Effective systemd flags include enable-remote-write-receiver and enable-otlp-receiver. Restrict lifecycle and receiver endpoints. A drop-in replacing ExecStart must preserve all required original options.

External scrape targets cover both Kubernetes and non-Kubernetes machines. Kubelet cAdvisor and resource endpoints use HTTPS, verified CA and dedicated rotating bearer-token file. Node exporter may use an environment-specific port and systemd/processes collectors; scrape by functional host layer. kube-state-metrics remains cluster-side. Scrape the actual bound Prometheus address rather than assuming loopback works.

Example valid authorization block (template, not raw export):

~~~yaml
authorization:
  type: Bearer
  credentials_file: /etc/prometheus/kubernetes/token
tls_config:
  ca_file: /etc/prometheus/kubernetes/rke2-server-ca.crt
~~~

Validate with promtool check config; never store token contents. Host rules observed: NodeDown 3m; disk available ratio below 15% for 10m or 5% for 5m; clock unsynchronized for 15m; available RAM ratio below 10% for 10m. Audit delivery separately from scrape health: configured Alertmanager target does not establish active Alertmanager.

## Saved objects and backup

Separate dashboard refresh intervals from saved time settings. Five-minute refresh for non-live dashboards is a target policy, not verified completed. Export includes nested Explore objects and credential-bearing data-source objects; never publish raw export. Rebind data source and workspace metadata after secure review and import. Check dashboard titles for stale infrastructure counts.

A repository-s3 plugin was observed in addition to the distribution's built-in plugins. Pin the plugin to the exact OpenSearch version; store S3 credentials in approved secret storage. Verify actual snapshot success, restore and ISM attachment/duration. Repository existence alone is not DR readiness.

## Remaining evidence

The reviewed host export provides configuration facts, not a complete byte-for-byte deployment artifact. Raw saved objects, exact rendered pipelines, renderer/source template, full Kubernetes manifests and token rotation source require separately reviewed transfer. No live configuration was changed by this documentation.
