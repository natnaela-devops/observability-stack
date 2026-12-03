# Direct ingestion host reference

Source-derived configuration examples for the optional direct-to-Data-Prepper RKE2 topology (OpenSearch/Dashboards 3.6.0, Data Prepper 2.16.0, Prometheus 3.14.0, node_exporter 1.12.1). Do not mix with the standard Collector path for the same log stream.

- `data-prepper/pipelines.example.yaml` preserves log grok patterns, trace fan-out, service-map and metrics routing; install the compatible experimental plugins. The sample uses `app-logs-*`; configure `LOG_INDEX` and the Explore dataset separately.
- `opensearch/` preserves HTTPS security configuration, JVM/system limits and plugin inventory. Generate deployment-specific certificates and replace DNs; install repository-s3 only with the matching release. The contradictory security-disabling environment flag from the captured service unit is deliberately not in the example.
- `dashboards/` preserves workspace/Explore and separate primary and saved-data-source TLS trust. Replace placeholder credential via a protected file/secret mechanism.
- `prometheus/` includes corrected file-based bearer authentication, reference scrape jobs and host rules; remove unused targets, configure actual node addresses and verified CA. Do not expose lifecycle or remote-write endpoints publicly.
- `systemd/` contains split unit/drop-in examples. The Data Prepper renderer referenced by ExecStartPre was not exported: supply your own reviewed secret-to-pipeline rendering implementation before enabling that unit.
- `token-rotation/` contains the observed sender flow and timer, with an example SSH destination. Provide a dedicated restricted forced-command receiver that atomically replaces the protected token file; never commit its key, kubeconfig or token. Verify actual receiver before scheduling.
- Kubernetes collector manifest: `../../kubernetes/fluent-bit/direct-ingestion.example.yaml`. kube-state-metrics 2.17.0 / Helm chart 6.3.0 and Metrics Server 0.8.0 were observed as separate cluster components; exact Helm values were not exported.

These files are examples, not a one-command installer. Replace reserved example endpoints, secret placeholders, permissions, and mounts. Check YAML, `promtool check config`, `promtool check rules`, compatible Data Prepper configuration, systemd unit syntax and actual TLS, ingestion and target health in staging. The public standard deliberately excludes bank-specific dashboard definitions, raw role mappings and host inventory.
