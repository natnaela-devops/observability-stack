# Production lessons: secured data sources, log/trace lookup and correlation

**Purpose:** Reusable engineering corrections proven during production troubleshooting. This document deliberately excludes customer identifiers, internal IPs, workspace IDs, private certificate locations, and raw transaction logs. It complements [Developer Search Standardization](12-developer-search-standardization.md) and [Explore Log Datasets](13-explore-log-datasets.md). It is not a copy of a deployed Python application.

## 1. Never infer Dashboards data-source identity from a saved-object ID

After an HTTP-to-HTTPS OpenSearch data-source migration, existing saved objects may **retain IDs prefixed with the old data-source identifier**, while their saved-object **references** point to the current HTTPS data source. That prefix is not evidence of a stale endpoint.

- Create and validate the HTTPS source with the correct CA and reader rights.
- Back up Workspace metadata, searches, data views, dashboards and source references before any migration.
- Compare saved-object \`references[].type\` / \`references[].id\` and any serialized attributes. Do not replace arbitrary prefixes or delete working index patterns on a string-match-only audit.
- Dashboards' **primary** OpenSearch TLS trust and **saved data source** TLS trust are separate settings. Both must verify the appropriate CA and certificate SAN.
- Read-only consumers may need scoped data-source query, PPL, metadata and mapping actions; avoid giving them administrator access.

## 2. Dataset name is not necessarily the backing index name

The browser's OpenSearch Dashboards **Explore Logs** dataset can be a named log dataset/alias, while the Python API searches the underlying time-series index pattern.

Example (illustrative; verify against the actual Workspace):

~~~text
Browser PPL source:          logs-application
Backend OpenSearch pattern:  app-logs-*
APM spans pattern:           otel-v1-apm-span*
~~~

Do not force the Python backend \`LOG_INDEX\` to equal the browser PPL dataset source merely to make a redirected Explore query work. Instead, configure the browser source and backend pattern separately.

When a phone/account identifier exists only in unstructured \`message\`, Explore's PPL may need \`LIKE(message, ...)\`. Before using \`msisdn\`, \`correlation.msisdn\`, \`requestList.msisdn\` or other fields, query \`_field_caps\`/mapping and sample sanitized documents to prove they exist. Treat user-provided values as sensitive, validate/search safely, and prevent search parameters from being leaked in URLs, browser histories and access logs.

## 3. OpenSearch aggregatable Trace ID fields are mapping-specific

Do **not** globally append \`.keyword\`:

| Index class | Observed mapping pattern | Safe query choice |
|---|---|---|
| Structured APM spans | \`traceId\` is keyword | Aggregate/filter on \`traceId\` |
| Application logs | \`traceId\` may be text with keyword multifield | Aggregate/filter on \`traceId.keyword\` **only when the mapping confirms it** |

Inspect the actual field-capabilities response. A terms aggregation on a missing field can return zero buckets rather than a diagnostic error; this can silently break the account/phone lookup even though Trace Search works.

## 4. Three different features must be accepted independently

- **Log Search:** Find authorized application log entries by permitted identifiers or other filters; does not prove transaction attribution.
- **Trace Search:** Given an actual Trace ID, retrieve spans and relationships across services; can work while Log Search lacks trace context.
- **Identifier-to-transaction-to-trace search:** Requires a trustworthy source record linking the searched identifier to a specific transaction/request and its Trace ID. No search-engine query can safely reconstruct a missing correlation key.

For multi-field phone/account searches, combine candidate Trace ID sets conservatively, not by broadening to unrelated matches. Never infer transaction identity using only close timestamps, last-four account digits, or masked attributes. If there is no correlation record, present **no trace context available** instead of an unrelated trace.

## 5. Missing trace IDs in logs does not prove missing traces

An application may emit spans under an OTEL \`service.name\` that differs from its Kubernetes workload name or log \`serviceName\` tag. Verify actual \`OTEL_SERVICE_NAME\` in the live process (redact other environment variables); query spans for that service. If traces exist but console logs have no Trace ID:

1. Sample raw Kubernetes logs **without outputting full customer payloads**; count \`trace_id\`, \`traceId\`, \`span_id\` and 32-hex IDs.
2. If raw logs contain identifiers but indexed documents do not, inspect Fluent Bit/Collector/Data Prepper parsing and schema mapping.
3. If raw logs lack identifiers, inspect the application logging layout/encoder and whether log statements run inside an active span. For compatible Java/Logback stacks, adding MDC fields such as \`%X{trace_id}\` and \`%X{span_id}\` may be appropriate after development-team testing.
4. \`OTEL_LOGS_EXPORTER=none\` disables log export through OTLP, but **does not inherently disable application MDC trace correlation**.
5. Don't add another agent to a JVM that already starts with \`-javaagent:\`; confirm actual process arguments, available agent file, and exporter endpoint.

Only the application team can reliably implement business identifier/transaction correlation where the data does not exist. DevOps can validate collection, mapping, permissions, trace propagation and indexed results.

## 6. Production change and rollback discipline

Before touching Dashboards saved objects, the OpenSearch Security role mapping, Data Prepper, or the custom search application:

1. Capture the correct target, version, object identifiers, mapping, and a narrowly scoped backup.
2. Inspect runtime and file permission boundaries without echoing credentials or raw customer data.
3. Apply only the correction associated with verified evidence.
4. Validate Python syntax or pipeline config, relevant service readiness, authenticated queries and UI behavior.
5. Confirm **both** the source data and the target index increased/returned correct records. A running process alone is insufficient.
6. Preserve rollback material outside public source control, and never commit environment files, key material or production backups.

**Source parity update (2026-12-03):** The exact live application snapshot has been preserved separately in private infrastructure records. A sanitized, environment-neutral copy is committed at [observability-host/developer-search/app.py](../observability-host/developer-search/app.py). Syntax and offline query assertions passed. Production installation still requires live mapping, runtime configuration and security validation.

## 7. Security review for search identifiers

Production payload logs can contain customer identifiers even when PINs or tokens are masked. Keep strict access and retention, avoid raw transaction copies in issues and source control, and use a server-side search workflow that avoids exposing identifiers in browser redirect URLs. A timestamp-only or last-four account match must never return a customer's transaction trace as a confirmed result.
