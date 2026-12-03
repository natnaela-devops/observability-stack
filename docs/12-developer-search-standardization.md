# Developer Observability Search standardization

The custom developer search UI is standardized as a reusable observability
component rather than a customer-named host customization.

## Canonical runtime layout

```text
/opt/observability-search/
└── app.py

/etc/observability-search/
├── observability-search.env
├── root-ca.pem
└── credentials/
    └── opensearch-password

/etc/systemd/system/
└── observability-search.service
```

The previous customer/environment-specific names are removed only after the new
service passes syntax, startup and HTTP verification. A rollback copy is retained
under `/root/observability-search-migration-<timestamp>`.

## Runtime identity

The UI must not hard-code a customer name. Runtime configuration supplies:

- `OBSERVABILITY_ENVIRONMENT` — machine-friendly environment value;
- `OBSERVABILITY_ENV_LABEL` — displayed environment label, for example
  `UAT2` or `Production`;
- `DASHBOARDS_BASE` — browser-facing Dashboards base URL;
- listener address/port;
- workspace, dashboard and data-view identifiers;
- the secured OpenSearch endpoint, reader username and CA.

The year in the footer is generated at runtime.

The standard visible identity is:

```text
ENVIRONMENT  [<environment>]

Developer Observability Search

© <year> · <environment> Developer Observability Search · Developed by nhxttx
```

The developer attribution `nhxttx` is intentional.

## Remote-access behavior

For the current VPN + SSH local-forward workflow, `DASHBOARDS_BASE` remains
`http://localhost:5601`. Redirects are executed by the operator's browser and
resolved through the local SSH tunnel. Do not replace it with a private server
address unless the supported access model changes.

## Migration

Preview:

```bash
bash scripts/migrate-developer-search.sh --plan
```

Apply on the intended live host only:

```bash
EXPECTED_HOST=<hostname> \
OBSERVABILITY_ENVIRONMENT=uat2 \
OBSERVABILITY_ENV_LABEL=UAT2 \
bash scripts/migrate-developer-search.sh --apply
```

The migration preserves the existing OpenSearch HTTPS reader identity and
systemd credential, copies the CA and password into standardized paths, validates
the new application, cuts over port 8088, verifies the rendered identity, then
retires the legacy paths/service.


## Live qualification

The standardized cutover was qualified on the operated UAT observability host.

Sanitized closeout evidence:

- `observability-search.service` is active and enabled;
- the Python service is listening on the intended port 8088;
- the root page returns HTTP 200;
- the browser title renders the configured environment label;
- the header renders `ENVIRONMENT` plus the configured environment badge;
- the footer renders the dynamic year, environment label, and
  `Developed by nhxttx`;
- the application, runtime configuration, CA and systemd credential exist only
  at the standardized paths;
- the legacy service and legacy customer-named directories are absent;
- the service journal contains a clean successful startup.

The first cutover attempt also validated the rollback path: an early readiness
check failed before the Python listener was ready, the legacy service was
restored, and no legacy paths were retired. The migration was then corrected to
wait for HTTP readiness and the second cutover passed.


## Production follow-up: configuration, mapping and lookup guardrails

The standardization/migration routine above was qualified for the reference environment. Subsequent production investigations established additional reusable requirements. These findings are *not* a claim that the current public migration script contains the full latest server-side Python code.

- Keep the **browser Explore Logs dataset name** separate from the **backend log index pattern**. The former can be an alias/data-view source; the latter is the actual indexed log collection.
- Read the active Workspace's saved-object **references** to select log and trace datasets. A stale-looking identifier prefix does not prove that the object still uses a retired data source.
- For Trace ID aggregations, inspect index field mappings before choosing \`traceId\` vs \`traceId.keyword\`. Structured span fields and raw log fields can have different types.
- Do not apply phone/account predicates to guessed fields: inspect \`_field_caps\` first. Some source records have identifiers in \`message\` only. Query escaping and sensitive input handling are mandatory.
- A successful **Log Search** and **exact Trace ID search** must not be described as full **account/phone-to-transaction-to-trace correlation**. This requires an actual app-supplied key. Never infer from masked last-four digits or timestamps.
- A trace-producing Java workload can still emit stdout logs without Trace IDs; verify logging MDC formatting separately from exporter health. Avoid double Java agent injection.
- PII, tokens and request payloads must not enter Git or publicly accessible browser redirects. Restrict runtime credential and CA permissions.
- **Source parity**: after an emergency server-side hotfix, obtain the sanitized latest app.py securely, diff it against the known source, run regression tests, and commit it before declaring the standardized application redeployable. The hotfix itself cannot be reconstructed reliably from a troubleshooting document.

See [Production Lessons](17-production-lessons-and-search-correlation.md) for evidence-driven diagnosis and [Dashboard Refresh and Operations](19-dashboard-refresh-and-handover.md) for handover.
