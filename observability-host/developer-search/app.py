#!/usr/bin/env python3

import base64
import html
import os
import ssl
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BIND = os.environ.get("OBSERVABILITY_BIND", "127.0.0.1").strip()
PORT = int(os.environ.get("OBSERVABILITY_PORT", "8088"))
ENVIRONMENT = os.environ.get("OBSERVABILITY_ENVIRONMENT", "uat").strip()
ENVIRONMENT_LABEL = os.environ.get(
    "OBSERVABILITY_ENV_LABEL",
    ENVIRONMENT.upper()
).strip()
CURRENT_YEAR = __import__("datetime").datetime.now().year

OPENSEARCH = os.environ.get("OPENSEARCH_URL", "http://127.0.0.1:9200").rstrip("/")
OPENSEARCH_USERNAME = os.environ.get("OPENSEARCH_USERNAME", "")
OPENSEARCH_PASSWORD = os.environ.get("OPENSEARCH_PASSWORD", "")
OPENSEARCH_CA = os.environ.get("OPENSEARCH_CA", "")

# Prefer a systemd credential over an environment variable for the password.
if not OPENSEARCH_PASSWORD:
    credentials_dir = os.environ.get("CREDENTIALS_DIRECTORY", "")
    credential_path = os.path.join(credentials_dir, "opensearch-password")

    if credentials_dir and os.path.isfile(credential_path):
        with open(credential_path, "r", encoding="utf-8") as f:
            OPENSEARCH_PASSWORD = f.read().strip()
TRACE_INDEX = os.environ.get("TRACE_INDEX", "otel-v1-apm-span*")
LOG_INDEX = os.environ.get("LOG_INDEX", "logs-v2-*")
LOG_EXPLORE_SOURCE = os.environ.get(
    "LOG_EXPLORE_SOURCE", "logs-application"
).strip()

DASHBOARDS_BASE = os.environ.get("DASHBOARDS_BASE", "http://localhost:5601").rstrip("/")
WORKSPACE = os.environ.get("DASHBOARDS_WORKSPACE", "").strip()
workspace_prefix = f"/w/{WORKSPACE}" if WORKSPACE else ""
DASHBOARD_ID = os.environ.get("DASHBOARDS_DEVELOPER_DASHBOARD_ID", "").strip()

TRACE_DV = os.environ.get("TRACE_DATA_VIEW_ID", "").strip()
LOG_DV = os.environ.get("LOG_DATA_VIEW_ID", "").strip()

ROUTE_FIELD = "span.attributes.http@route"
METHOD_FIELD = "span.attributes.http@request@method"
STATUS_FIELD = "span.attributes.http@response@status_code"
DURATION_FIELD = "durationInNanos"

TRACE_RE = re.compile(r"^[0-9a-fA-F]{32}$")


# ---------------------------------------------------------
# OpenSearch
# ---------------------------------------------------------

def _os_headers():
    headers = {"Content-Type": "application/json"}

    if OPENSEARCH_USERNAME:
        raw = f"{OPENSEARCH_USERNAME}:{OPENSEARCH_PASSWORD}".encode("utf-8")
        token = base64.b64encode(raw).decode("ascii")
        headers["Authorization"] = f"Basic {token}"

    return headers


def _os_ssl_context():
    if not OPENSEARCH.startswith("https://"):
        return None

    if OPENSEARCH_CA:
        return ssl.create_default_context(cafile=OPENSEARCH_CA)

    return ssl.create_default_context()


def os_search_index(index, body):
    req = urllib.request.Request(
        f"{OPENSEARCH}/{index}/_search",
        data=json.dumps(body).encode("utf-8"),
        headers=_os_headers(),
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=10, context=_os_ssl_context()) as r:
            return json.loads(r.read().decode("utf-8"))

    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise RuntimeError(
            f"OpenSearch HTTP {e.code}: {detail}"
        )

    except Exception as e:
        raise RuntimeError(
            f"OpenSearch query failed: {e}"
        )


def os_search(body):
    return os_search_index(TRACE_INDEX, body)


def resolve_trace(trace_id):
    data = os_search({
        "size": 1,
        "_source": [
            "traceId",
            "spanId",
            "serviceName",
            "name",
            "startTime",
            "endTime"
        ],
        "sort": [
            {"startTime": {"order": "asc"}}
        ],
        "query": {
            "term": {
                "traceId": trace_id
            }
        }
    })

    hits = data.get("hits", {}).get("hits", [])

    if not hits:
        return None

    return hits[0].get("_source", {})



# ---------------------------------------------------------
# Time helpers
# ---------------------------------------------------------

def parse_trace_time(value):
    if value is None:
        return None

    try:
        if isinstance(value, (int, float)):
            n = float(value)

            if n > 1e17:
                n /= 1_000_000_000
            elif n > 1e14:
                n /= 1_000_000
            elif n > 1e11:
                n /= 1_000

            return datetime.fromtimestamp(
                n,
                tz=timezone.utc
            )

        s = str(value).strip()

        if s.endswith("Z"):
            s = s[:-1] + "+00:00"

        dt = datetime.fromisoformat(s)

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        return dt.astimezone(timezone.utc)

    except Exception:
        return None


def iso_z(dt):
    return (
        dt.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def parse_custom_time(value):
    """
    Convert HTML datetime-local in EAT/UTC+03
    to an ISO UTC timestamp for OpenSearch.
    """
    if not value:
        return None

    try:
        dt = datetime.fromisoformat(value)

        eat = timezone(
            timedelta(hours=3)
        )

        if dt.tzinfo is None:
            dt = dt.replace(
                tzinfo=eat
            )

        return iso_z(
            dt.astimezone(
                timezone.utc
            )
        )

    except Exception:
        return None


def normalize_msisdn(phone):
    """
    Normalize an MSISDN to 251XXXXXXXXX (12 digits).

    Accepts: 2519XXXXXXXX, 09XXXXXXXXX, 9XXXXXXXX, +2519XXXXXXXX,
    or any formatting with spaces/dashes.
    """

    digits = "".join(c for c in phone if c.isdigit())

    if digits.startswith("251") and len(digits) == 12:
        return digits

    digits = digits.lstrip("0")

    if len(digits) == 9:
        return "251" + digits

    return digits


def trace_window(span):
    dt = parse_trace_time(
        span.get("startTime")
    )

    if not dt:
        return "now-7d", "now"

    # Give developers enough context before/after transaction.
    return (
        iso_z(dt - timedelta(minutes=15)),
        iso_z(dt + timedelta(minutes=15))
    )


# ---------------------------------------------------------
# OpenSearch URL helpers
# ---------------------------------------------------------

def rq(value):
    value = str(value)
    value = value.replace("!", "!!")
    value = value.replace("'", "!'")
    return "'" + value + "'"



def ppl_string(value):
    """
    Quote a value as a PPL string literal.
    Single quotes are escaped by doubling them.
    """
    value = str(value)
    return "'" + value.replace("'", "''") + "'"


def traces_url(
    query,
    time_from="now-2h",
    time_to="now"
):
    """
    Build a native OpenSearch Discover -> Traces URL.

    _g = global time range
    _q = trace dataset + native PPL query
    _a = native Traces display state
    """

    global_state = (
        "("
        "filters:!(),"
        "refreshInterval:(pause:!t,value:0),"
        f"time:(from:{rq(time_from)},to:{rq(time_to)})"
        ")"
    )

    # The native Traces app stores the PPL text URI-encoded
    # inside the Rison _q state.
    encoded_query = urllib.parse.quote(
        query,
        safe="*'@"
    )

    # Escape apostrophes for Rison while preserving the
    # percent-encoded PPL query.
    encoded_query = (
        encoded_query
        .replace("!", "!!")
        .replace("'", "!'")
    )

    query_state = (
        "("
        "dataset:("
        f"id:{rq(TRACE_DV)},"
        "timeFieldName:endTime,"
        f"title:{rq(TRACE_INDEX)},"
        "type:INDEX_PATTERN"
        "),"
        "language:PPL,"
        f"query:'{encoded_query}'"
        ")"
    )

    app_state = (
        "("
        "legacy:("
        "columns:!("
        "traceId,"
        "spanId,"
        "status.code,"
        "attributes.http.status_code,"
        "resource.attributes.service.name,"
        "kind,"
        "name,"
        "durationNano,"
        "durationInNanos,"
        "serviceName,"
        "'span.attributes.account',"
        "'span.attributes.account@from',"
        "'span.attributes.account@to'"
        "),"
        "interval:auto,"
        "isDirty:!f,"
        "sort:!()"
        "),"
        "tab:("
        "logs:(),"
        "patterns:(usingRegexPatterns:!f)"
        "),"
        "ui:("
        "activeTabId:logs,"
        "showHistogram:!t"
        ")"
        ")"
    )

    safe = "()!,:$'"

    g = urllib.parse.quote(
        global_state,
        safe=safe
    )

    return (
        f"{DASHBOARDS_BASE}{workspace_prefix}/"
        "app/explore/traces/#"
        f"?_g={g}"
        f"&_q={query_state}"
        f"&_a={app_state}"
    )


def find_trace_ids_for_phone(
    phone,
    time_from="now-2h",
    time_to="now",
    limit=200
):
    """
    Find genuine OTEL trace IDs associated with an MSISDN.

    Primary correlation:
      correlation.msisdn -> traceId

    Legacy structured MSISDN fields remain as fallbacks.
    Only log records containing a real traceId are used.
    """

    if not phone:
        return []

    data = os_search_index(
        LOG_INDEX,
        {
            "size": 0,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "time": {
                                    "gte": time_from,
                                    "lte": time_to
                                }
                            }
                        },
                        {
                            "bool": {
                                "should": [
                                    {
                                        "term": {
                                            "correlation.msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "correlation.msisdn": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "requestList.msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "wildcard": {
                                            "message": {
                                                "value": f"*{phone}*"
                                            }
                                        }
                                    }
                                ],
                                "minimum_should_match": 1
                            }
                        },
                        {
                            "exists": {
                                "field": "traceId"
                            }
                        }
                    ]
                }
            },
            "aggs": {
                "trace_ids": {
                    "terms": {
                        "field": "traceId.keyword",
                        "size": limit
                    }
                }
            }
        }
    )

    buckets = (
        data.get("aggregations", {})
        .get("trace_ids", {})
        .get("buckets", [])
    )

    return [
        str(item["key"])
        for item in buckets
        if item.get("key") and str(item["key"]) != "-"
    ]



def find_phone_log_count(
    phone,
    time_from="now-2h",
    time_to="now"
):
    """
    Count structured log records associated with an MSISDN,
    regardless of whether trace context is available.
    """

    if not phone:
        return 0

    data = os_search_index(
        LOG_INDEX,
        {
            "size": 0,
            "track_total_hits": True,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "time": {
                                    "gte": time_from,
                                    "lte": time_to
                                }
                            }
                        },
                        {
                            "bool": {
                                "should": [
                                    {
                                        "term": {
                                            "correlation.msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "correlation.msisdn": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "requestList.msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "wildcard": {
                                            "message": {
                                                "value": f"*{phone}*"
                                            }
                                        }
                                    }
                                ],
                                "minimum_should_match": 1
                            }
                        }
                    ]
                }
            }
        }
    )

    total = (
        data.get("hits", {})
        .get("total", 0)
    )

    if isinstance(total, dict):
        return int(total.get("value", 0))

    return int(total or 0)




def find_trace_ids_for_account(
    account,
    time_from="now-2h",
    time_to="now",
    limit=200
):
    """
    Find genuine OTEL trace IDs associated with an account.
    """

    if not account:
        return []

    data = os_search_index(
        TRACE_INDEX,
        {
            "size": 0,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "endTime": {
                                    "gte": time_from,
                                    "lte": time_to
                                }
                            }
                        },
                        {
                            "bool": {
                                "should": [
                                    {
                                        "term": {
                                            "span.attributes.account": account
                                        }
                                    },
                                    {
                                        "term": {
                                            "span.attributes.account@from": account
                                        }
                                    },
                                    {
                                        "term": {
                                            "span.attributes.account@to": account
                                        }
                                    }
                                ],
                                "minimum_should_match": 1
                            }
                        },
                        {
                            "exists": {
                                "field": "traceId"
                            }
                        }
                    ]
                }
            },
            "aggs": {
                "trace_ids": {
                    "terms": {
                        "field": "traceId",
                        "size": limit
                    }
                }
            }
        }
    )

    buckets = (
        data.get("aggregations", {})
        .get("trace_ids", {})
        .get("buckets", [])
    )

    return [
        str(item["key"])
        for item in buckets
        if item.get("key") and str(item["key"]) != "-"
    ]


def find_account_log_count(
    account,
    time_from="now-2h",
    time_to="now"
):
    """
    Count log records containing the account identifier.
    """

    if not account:
        return 0

    data = os_search_index(
        LOG_INDEX,
        {
            "size": 0,
            "track_total_hits": True,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "time": {
                                    "gte": time_from,
                                    "lte": time_to
                                }
                            }
                        },
                        {
                            "wildcard": {
                                "message": {
                                    "value": f"*{account}*"
                                }
                            }
                        }
                    ]
                }
            }
        }
    )

    total = (
        data.get("hits", {})
        .get("total", 0)
    )

    if isinstance(total, dict):
        return int(total.get("value", 0))

    return int(total or 0)



# ---------------------------------------------------------
# Endpoint search
# ---------------------------------------------------------

def find_routes(
    endpoint,
    service="",
    method="",
    status="",
    time_from="now-2h",
    min_duration_ns=0
):
    filters = [
        {
            "term": {
                "kind": "SPAN_KIND_SERVER"
            }
        },
        {
            "range": {
                "endTime": {
                    "gte": time_from,
                    "lte": "now"
                }
            }
        }
    ]

    if endpoint:
        filters.append({
            "wildcard": {
                ROUTE_FIELD: {
                    "value": f"*{endpoint}*",
                    "case_insensitive": True
                }
            }
        })

    if service:
        filters.append({
            "term": {
                "serviceName": service
            }
        })

    if method:
        filters.append({
            "term": {
                METHOD_FIELD: method
            }
        })

    if status:
        try:
            v = int(status)
        except ValueError:
            v = status

        filters.append({
            "term": {
                STATUS_FIELD: v
            }
        })

    if min_duration_ns:
        filters.append({
            "range": {
                DURATION_FIELD: {
                    "gte": int(min_duration_ns)
                }
            }
        })

    data = os_search({
        "size": 0,
        "query": {
            "bool": {
                "filter": filters
            }
        },
        "aggs": {
            "routes": {
                "terms": {
                    "field": ROUTE_FIELD,
                    "size": 500,
                    "order": {
                        "_count": "desc"
                    }
                }
            }
        }
    })

    return (
        data.get("aggregations", {})
        .get("routes", {})
        .get("buckets", [])
    )


def find_log_services(
    prefix="",
    time_from="now-7d"
):
    filters = [
        {
            "range": {
                "time": {
                    "gte": time_from,
                    "lte": "now"
                }
            }
        },
        {
            "exists": {
                "field": "serviceName"
            }
        }
    ]

    if prefix:
        filters.append({
            "wildcard": {
                "serviceName": {
                    "value": f"*{prefix}*",
                    "case_insensitive": True
                }
            }
        })

    data = os_search_index(
        LOG_INDEX,
        {
            "size": 0,
            "query": {
                "bool": {
                    "filter": filters
                }
            },
            "aggs": {
                "services": {
                    "terms": {
                        "field": "serviceName",
                        "size": 200,
                        "order": {
                            "_count": "desc"
                        }
                    }
                }
            }
        }
    )

    return [
        row
        for row in (
            data.get("aggregations", {})
            .get("services", {})
            .get("buckets", [])
        )
        if row.get("key")
        and str(row.get("key")).strip() != "-"
    ]


def find_http_statuses(
    time_from="now-7d"
):
    filters = [
        {
            "term": {
                "kind": "SPAN_KIND_SERVER"
            }
        },
        {
            "range": {
                "endTime": {
                    "gte": time_from,
                    "lte": "now"
                }
            }
        },
        {
            "exists": {
                "field": STATUS_FIELD
            }
        }
    ]

    data = os_search({
        "size": 0,
        "query": {
            "bool": {
                "filter": filters
            }
        },
        "aggs": {
            "statuses": {
                "terms": {
                    "field": STATUS_FIELD,
                    "size": 50,
                    "order": {
                        "_key": "asc"
                    }
                }
            }
        }
    })

    return (
        data.get("aggregations", {})
        .get("statuses", {})
        .get("buckets", [])
    )


def find_services(
    prefix="",
    time_from="now-2h"
):
    filters = [
        {
            "term": {
                "kind": "SPAN_KIND_SERVER"
            }
        },
        {
            "range": {
                "endTime": {
                    "gte": time_from,
                    "lte": "now"
                }
            }
        }
    ]

    if prefix:
        filters.append({
            "wildcard": {
                "serviceName": {
                    "value": f"*{prefix}*",
                    "case_insensitive": True
                }
            }
        })

    data = os_search({
        "size": 0,
        "query": {
            "bool": {
                "filter": filters
            }
        },
        "aggs": {
            "services": {
                "terms": {
                    "field": "serviceName",
                    "size": 200,
                    "order": {
                        "_count": "desc"
                    }
                }
            }
        }
    })

    return (
        data.get("aggregations", {})
        .get("services", {})
        .get("buckets", [])
    )


def endpoint_filters(
    route="",
    service="",
    method="",
    status="",
    min_duration_ns=0,
    account="",
    trace_ids=None
):
    """
    Build native PPL for Discover -> Traces.

    Log level is intentionally not included because it belongs
    to the centralized log dataset, not the trace dataset.
    """

    lines = [
        f"source = {TRACE_INDEX}"
    ]

    if route:
        lines.append(
            f"| where `{ROUTE_FIELD}` = {ppl_string(route)}"
        )

    if service:
        lines.append(
            f"| where serviceName = {ppl_string(service)}"
        )

    if method:
        lines.append(
            f"| where `{METHOD_FIELD}` = {ppl_string(method)}"
        )

    if status:
        try:
            status_value = str(int(status))
        except (TypeError, ValueError):
            status_value = ppl_string(status)

        lines.append(
            f"| where `{STATUS_FIELD}` = {status_value}"
        )

    if min_duration_ns:
        lines.append(
            f"| where {DURATION_FIELD} >= {int(min_duration_ns)}"
        )

    if account and not trace_ids:
        value = ppl_string(account)
        lines.append(
            "| where ("
            f"`span.attributes.account` = {value} "
            f"OR `span.attributes.account@from` = {value} "
            f"OR `span.attributes.account@to` = {value}"
            ")"
        )

    if trace_ids:
        expressions = [
            f"traceId = {ppl_string(trace_id)}"
            for trace_id in trace_ids
        ]
        lines.append(
            "| where (" + " OR ".join(expressions) + ")"
        )

    return "\n".join(lines)


def trace_filters(trace_id):
    """Build native PPL for one complete trace."""

    return "\n".join([
        f"source = {TRACE_INDEX}",
        f"| where traceId = {ppl_string(trace_id)}"
    ])


def log_query(
    service="",
    level="",
    trace_id="",
    message="",
    phone="",
    account=""
):
    """
    Build native PPL for Discover -> Logs.
    """

    lines = [
        f"source = {LOG_EXPLORE_SOURCE}"
    ]

    if service:
        lines.append(
            f"| where serviceName = {ppl_string(service)}"
        )

    if level:
        lines.append(
            f"| where level = {ppl_string(level)}"
        )

    if trace_id:
        lines.append(
            f"| where traceId = {ppl_string(trace_id)}"
        )

    if phone:
        message_value = str(phone).replace("'", "''")
        lines.append(
            f"| where LIKE(message, '%{message_value}%')"
        )

    if account:
        value = str(account).replace("'", "''")
        lines.append(
            f"| where LIKE(message, '%{value}%')"
        )

    if message:
        value = str(message).replace("'", "''")
        lines.append(
            f"| where LIKE(message, '%{value}%')"
        )

    return "\n".join(lines)


def logs_url(
    query,
    time_from="now-2h",
    time_to="now"
):
    """
    Build the native OpenSearch Discover -> Logs URL.
    """

    global_state = (
        "("
        "filters:!(),"
        "refreshInterval:(pause:!t,value:0),"
        f"time:(from:{rq(time_from)},to:{rq(time_to)})"
        ")"
    )

    encoded_query = urllib.parse.quote(
        query,
        safe="*'@"
    )

    encoded_query = (
        encoded_query
        .replace("!", "!!")
        .replace("'", "!'")
    )

    query_state = (
        "("
        "dataset:("
        f"id:{rq(LOG_DV)},"
        "timeFieldName:time,"
        f"title:{rq(LOG_EXPLORE_SOURCE)},"
        "type:INDEX_PATTERN"
        "),"
        "language:PPL,"
        f"query:'{encoded_query}'"
        ")"
    )

    app_state = (
        "("
        "legacy:("
        "columns:!("
        "serviceName,"
        "level,"
        "message,"
        "traceId,"
        "kubernetes.pod_name,"
        "kubernetes.namespace_name"
        "),"
        "interval:auto,"
        "isDirty:!f,"
        "sort:!()"
        "),"
        "tab:("
        "logs:(),"
        "patterns:(usingRegexPatterns:!f)"
        "),"
        "ui:("
        "activeTabId:logs,"
        "showHistogram:!t"
        ")"
        ")"
    )

    safe = "()!,:$'"

    g = urllib.parse.quote(
        global_state,
        safe=safe
    )

    return (
        f"{DASHBOARDS_BASE}{workspace_prefix}/"
        "app/explore/logs/#/"
        f"?_g={g}"
        f"&_q={query_state}"
        f"&_a={app_state}"
    )


# ---------------------------------------------------------
# HTML
# ---------------------------------------------------------

def page(content="", values=None):
    values = values or {}

    def v(name, default=""):
        return html.escape(
            str(values.get(name, default)),
            quote=True
        )

    mode = values.get("mode", "endpoint")
    selected_time = values.get(
        "time",
        "now-2h"
    )
    selected_duration = str(
        values.get("duration", "0")
    )
    # ------------------------------------------------------
    # Live suggestions
    #
    # These are NOT hard-coded. Every page load reads the
    # current trace data from OpenSearch.
    # ------------------------------------------------------

    try:
        live_services = find_services(
            "",
            "now-7d"
        )
    except Exception:
        live_services = []

    try:
        live_routes = find_routes(
            "",
            "",
            "",
            "",
            "now-7d",
            0
        )
    except Exception:
        live_routes = []

    try:
        live_log_services = find_log_services(
            "",
            "now-7d"
        )
    except Exception:
        live_log_services = []

    try:
        live_http_statuses = find_http_statuses(
            "now-7d"
        )
    except Exception:
        live_http_statuses = []

    service_options_html = "".join(
        '<button type="button" class="suggestion-item" '
        'data-value="'
        + html.escape(str(row.get("key", "")), quote=True)
        + '">'
        '<span class="suggestion-value">'
        + html.escape(str(row.get("key", "")))
        + '</span>'
        '<span class="suggestion-count">'
        + format(int(row.get("doc_count", 0)), ",")
        + ' requests</span>'
        '</button>'
        for row in live_services
        if row.get("key")
    )

    log_service_options_html = "".join(
        '<button type="button" class="suggestion-item" '
        'data-value="'
        + html.escape(str(row.get("key", "")), quote=True)
        + '">'
        '<span class="suggestion-value">'
        + html.escape(str(row.get("key", "")))
        + '</span>'
        '<span class="suggestion-count">'
        + format(int(row.get("doc_count", 0)), ",")
        + ' logs</span>'
        '</button>'
        for row in live_log_services
        if row.get("key")
    )

    status_options_html = "".join(
        '<button type="button" class="suggestion-item" '
        'data-value="'
        + html.escape(str(row.get("key", "")), quote=True)
        + '">'
        '<span class="suggestion-value">'
        + html.escape(str(row.get("key", "")))
        + '</span>'
        '<span class="suggestion-count">'
        + format(int(row.get("doc_count", 0)), ",")
        + ' requests</span>'
        '</button>'
        for row in live_http_statuses
        if row.get("key") is not None
    )

    endpoint_options_html = "".join(
        '<button type="button" class="suggestion-item" '
        'data-value="'
        + html.escape(str(row.get("key", "")), quote=True)
        + '">'
        '<span class="suggestion-value">'
        + html.escape(str(row.get("key", "")))
        + '</span>'
        '<span class="suggestion-count">'
        + format(int(row.get("doc_count", 0)), ",")
        + ' requests</span>'
        '</button>'
        for row in live_routes
        if row.get("key")
    )

    def opt(current, value, text):
        sel = (
            " selected"
            if str(current) == str(value)
            else ""
        )

        return (
            f'<option value="{value}"{sel}>'
            f'{text}</option>'
        )

    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>{html.escape(ENVIRONMENT_LABEL)} Developer Observability Search</title>
<meta name="viewport" content="width=device-width,initial-scale=1">

<style>
:root {{
    --bg:#f3f5f7;
    --surface:#ffffff;
    --surface-soft:#f8f9fb;
    --border:#d7dde4;
    --border-strong:#bbc4ce;
    --text:#202a35;
    --muted:#687584;
    --label:#374554;
    --primary:#1f5f9f;
    --primary-hover:#194e82;
    --focus:rgba(31,95,159,.15);
    --danger-bg:#fff5f5;
    --danger-border:#dcb9b9;
    --danger-text:#842828;
}}

* {{
    box-sizing:border-box;
}}

html {{
    background:var(--bg);
}}

body {{
    margin:0;
    min-height:100vh;
    background:var(--bg);
    color:var(--text);
    font-family:"Segoe UI",Arial,Helvetica,sans-serif;
    font-size:14px;
    line-height:1.45;
}}

.wrap {{
    width:min(1180px,calc(100% - 40px));
    margin:0 auto;
    padding:32px 0;
}}

.card {{
    background:var(--surface);
    border:1px solid var(--border);
}}

.topbar {{
    display:flex;
    justify-content:space-between;
    align-items:flex-start;
    gap:28px;
    padding:24px 28px 21px;
    border-bottom:1px solid var(--border);
}}

.identity {{
    min-width:0;
}}

.eyebrow {{
    display:flex;
    align-items:center;
    gap:10px;
    margin-bottom:7px;
    font-size:11px;
    font-weight:700;
    letter-spacing:.09em;
}}

.brand {{
    color:var(--muted);
}}

.env {{
    display:inline-flex;
    align-items:center;
    justify-content:center;
    height:21px;
    padding:0 7px;
    border:1px solid #b99c36;
    background:#fff9df;
    color:#6f5908;
    font-size:10px;
    font-weight:700;
    letter-spacing:.06em;
}}

h1 {{
    margin:0;
    font-size:23px;
    line-height:1.25;
    font-weight:650;
    letter-spacing:-.02em;
}}

.subtitle {{
    max-width:760px;
    margin-top:6px;
    color:var(--muted);
    font-size:13px;
}}

.top-actions {{
    display:flex;
    align-items:center;
    gap:8px;
}}

.refreshIcon {{
    display:inline-flex;
    align-items:center;
    justify-content:center;
    width:36px;
    height:36px;
    padding:0;
    border:1px solid var(--border-strong);
    border-radius:3px;
    background:var(--surface);
    color:var(--text);
    cursor:pointer;
}}

.refreshIcon:hover {{
    background:var(--surface-soft);
    color:var(--primary);
}}

.refreshIcon:active svg {{
    transform:rotate(45deg);
}}

.refreshIcon svg {{
    transition:transform .12s ease;
}}

.theme {{
    flex:none;
    min-height:36px;
    padding:7px 12px;
    border:1px solid var(--border-strong);
    border-radius:3px;
    background:var(--surface);
    color:var(--text);
    font:inherit;
    font-weight:600;
    cursor:pointer;
}}

.theme:hover {{
    background:var(--surface-soft);
}}

.modebar {{
    display:flex;
    align-items:flex-end;
    gap:2px;
    padding:0 28px;
    border-bottom:1px solid var(--border);
    background:var(--surface-soft);
}}

.modebtn {{
    appearance:none;
    min-width:145px;
    margin-bottom:-1px;
    padding:14px 16px 12px;
    border:0;
    border-bottom:2px solid transparent;
    border-radius:0;
    background:transparent;
    color:var(--muted);
    font:inherit;
    font-weight:600;
    cursor:pointer;
}}

.modebtn:hover {{
    background:transparent;
    color:var(--text);
}}

.modebtn.active {{
    background:transparent;
    color:var(--primary);
    border-bottom-color:var(--primary);
}}

form {{
    padding:27px 28px 28px;
}}

label {{
    display:block;
    margin-bottom:6px;
    color:var(--label);
    font-size:12px;
    font-weight:650;
}}

input,
select {{
    width:100%;
    height:40px;
    padding:8px 10px;
    border:1px solid var(--border-strong);
    border-radius:3px;
    background:var(--surface);
    color:var(--text);
    font:inherit;
    outline:none;
}}

input:hover,
select:hover {{
    border-color:#a7b2bd;
}}

input:focus,
select:focus {{
    border-color:var(--primary);
    box-shadow:0 0 0 3px var(--focus);
}}

input::placeholder {{
    color:#929da8;
}}

.input-shell {{
    position:relative;
    width:100%;
    min-width:0;
}}

.phone-input .input-shell {{
    flex:1;
}}

.input-shell input {{
    padding-right:32px;
}}

.field-clear {{
    position:absolute;
    top:50%;
    right:7px;
    transform:translateY(-50%);
    display:none;
    align-items:center;
    justify-content:center;
    width:23px;
    height:23px;
    padding:0;
    border:0;
    border-radius:50%;
    background:transparent;
    color:var(--muted);
    font-family:Arial,sans-serif;
    font-size:18px;
    line-height:1;
    cursor:pointer;
}}

.field-clear.visible {{
    display:flex;
}}

.field-clear:hover {{
    background:var(--surface-soft);
    color:var(--text);
}}

.phone-input {{
    display:flex;
    width:100%;
}}

.phone-prefix {{
    display:flex;
    align-items:center;
    justify-content:center;
    min-width:54px;
    height:40px;
    padding:0 10px;
    border:1px solid var(--border-strong);
    border-right:0;
    border-radius:3px 0 0 3px;
    background:var(--surface-soft);
    color:var(--muted);
    font-weight:650;
}}

.phone-input input {{
    border-radius:0 3px 3px 0;
}}

.phone-input input:focus {{
    position:relative;
    z-index:1;
}}

.endpoint-input {{
    height:43px;
    font-family:Consolas,"Liberation Mono",monospace;
    font-size:13px;
}}

.grid {{
    display:grid;
    grid-template-columns:repeat(3,minmax(0,1fr));
    gap:18px 20px;
    margin-top:20px;
}}

.simple {{
    max-width:none;
}}

.simple > label,
.simple > input {{
    max-width:760px;
}}

.simple input {{
    font-family:inherit;
    font-size:14px;
}}

.levelrow {{
    max-width:none;
    margin-top:20px;
}}

.custom-time {{
    grid-template-columns:repeat(2,minmax(0,1fr));
    gap:18px 20px;
    margin-top:20px;
    padding:16px;
    border:1px solid var(--border);
    background:var(--surface-soft);
}}

.custom-time input {{
    font-variant-numeric:tabular-nums;
}}

.hint {{
    margin-top:6px;
    color:var(--muted);
    font-size:12px;
}}

.actions {{
    display:flex;
    justify-content:flex-end;
    gap:9px;
    margin-top:28px;
    padding-top:20px;
    border-top:1px solid var(--border);
}}

.actions button {{
    min-width:104px;
    min-height:40px;
    padding:8px 17px;
    border-radius:3px;
    font:inherit;
    font-weight:650;
    cursor:pointer;
}}

.actions button[type="submit"] {{
    border:1px solid var(--primary);
    background:var(--primary);
    color:#fff;
}}

.actions button[type="submit"]:hover {{
    background:var(--primary-hover);
    border-color:var(--primary-hover);
}}

.resetButton {{
    border:1px solid var(--border-strong);
    background:var(--surface);
    color:var(--text);
}}

.resetButton:hover {{
    background:var(--surface-soft);
}}

.suggest-wrap {{
    position:relative;
}}

.suggestion-panel {{
    position:absolute;
    top:calc(100% + 4px);
    left:0;
    right:0;
    z-index:5000;
    max-height:280px;
    overflow-y:auto;
    overflow-x:hidden;
    border:1px solid var(--border-strong);
    background:var(--surface);
    box-shadow:0 5px 14px rgba(24,33,43,.12);
}}

.suggestion-item {{
    width:100%;
    display:flex;
    align-items:center;
    justify-content:space-between;
    gap:16px;
    padding:9px 11px;
    border:0;
    border-bottom:1px solid var(--border);
    border-radius:0;
    background:var(--surface);
    color:var(--text);
    text-align:left;
    cursor:pointer;
}}

.suggestion-item:last-child {{
    border-bottom:0;
}}

.suggestion-item:hover {{
    background:var(--surface-soft);
}}

.suggestion-value {{
    min-width:0;
    overflow:hidden;
    text-overflow:ellipsis;
    white-space:nowrap;
    font-family:Consolas,"Liberation Mono",monospace;
    font-size:12px;
}}

.suggestion-count {{
    flex:none;
    color:var(--muted);
    font-size:11px;
}}

.result {{
    margin:0 28px 28px;
    padding-top:20px;
    border-top:1px solid var(--border);
}}

.route {{
    display:grid;
    grid-template-columns:minmax(0,1fr) auto auto;
    gap:14px;
    align-items:center;
    margin-top:8px;
    padding:10px 12px;
    border:1px solid var(--border);
}}

.route code {{
    min-width:0;
    overflow:hidden;
    text-overflow:ellipsis;
    white-space:nowrap;
}}

.route .button {{
    display:inline-flex;
    align-items:center;
    justify-content:center;
    min-height:34px;
    padding:6px 12px;
    border:1px solid var(--primary);
    border-radius:3px;
    background:var(--primary);
    color:#fff;
    font-size:13px;
    font-weight:600;
    text-decoration:none;
}}

.error {{
    margin:0 28px 28px;
    padding:11px 13px;
    border:1px solid var(--danger-border);
    border-radius:3px;
    background:var(--danger-bg);
    color:var(--danger-text);
}}

.hidden {{
    display:none !important;
}}

.footer {{
    padding:14px 0 4px;
    color:var(--muted);
    font-size:11px;
    text-align:center;
    letter-spacing:.01em;
}}


/* Dark mode */

body.dark {{
    --bg:#11161c;
    --surface:#181e25;
    --surface-soft:#141a20;
    --border:#303944;
    --border-strong:#46515e;
    --text:#e3e8ee;
    --muted:#9ca7b3;
    --label:#cbd3dc;
    --primary:#72aef0;
    --primary-hover:#5e9bdf;
    --focus:rgba(114,174,240,.15);
    --danger-bg:#29191b;
    --danger-border:#704046;
    --danger-text:#efb8bd;
}}

body.dark .env {{
    border-color:#756c36;
    background:#2b291b;
    color:#dfd078;
}}

body.dark .actions button[type="submit"] {{
    color:#0e1822;
}}


@media(max-width:850px) {{
    .wrap {{
        width:min(100% - 20px,1180px);
        margin:0 auto;
        padding:10px 0;
    }}

    .topbar {{
        flex-direction:column;
        gap:15px;
        padding:20px;
    }}

    .modebar {{
        padding:0 10px;
        overflow-x:auto;
    }}

    .modebtn {{
        min-width:max-content;
        white-space:nowrap;
    }}

    form {{
        padding:20px;
    }}

    .grid {{
        grid-template-columns:1fr;
    }}

    .actions {{
        flex-direction:column-reverse;
    }}

    .actions button {{
        width:100%;
    }}

    .route {{
        grid-template-columns:1fr;
    }}

    .result,
    .error {{
        margin-left:20px;
        margin-right:20px;
    }}
}}

/* ---- visual polish 2026-11-30 ---- 
.card {{
    box-shadow:0 1px 2px rgba(16,24,32,.05),0 8px 28px rgba(16,24,32,.06);
    border-radius:6px;
    overflow:hidden;
}}

.wrap {{
    padding:36px 0 48px;
}}

.topbar {{
    padding:26px 30px 22px;
}}

h1 {{
    letter-spacing:-.01em;
}}

.subtitle {{
    margin-top:5px;
}}

.modebtn {{
    transition:color .15s ease, background .15s ease;
}}

.modebtn.active {{
    font-weight:700;
}}

input,
select {{
    transition:border-color .15s ease, box-shadow .15s ease;
}}

.actions button {{
    transition:background .15s ease, border-color .15s ease, box-shadow .15s ease, transform .05s ease;
}}

.actions button[type="submit"] {{
    box-shadow:0 1px 2px rgba(16,24,32,.18);
}}

.actions button[type="submit"]:hover {{
    box-shadow:0 2px 6px rgba(16,24,32,.22);
}}

.actions button[type="submit"]:active {{
    transform:translateY(1px);
    box-shadow:none;
}}

.resetButton:hover {{
    border-color:var(--border-strong);
}}

.footer {{
    padding:18px 0 10px;
}}

/* dark-mode shadow softening 
body.dark .card {{
    box-shadow:0 1px 2px rgba(0,0,0,.3),0 8px 28px rgba(0,0,0,.35);
}}

body.dark .actions button[type="submit"] {{
    box-shadow:0 1px 2px rgba(0,0,0,.4);
}}

</style>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'><circle cx='10.5' cy='10.5' r='6.5' fill='none' stroke='%231f5f9f' stroke-width='2'/><line x1='15.5' y1='15.5' x2='21' y2='21' stroke='%231f5f9f' stroke-width='2' stroke-linecap='round'/></svg>">
</head>

<body>

<div class="wrap">
<div class="card">

<div class="topbar">

<div class="identity">
<div class="eyebrow">
<span class="brand">ENVIRONMENT</span>
<span class="env">{html.escape(ENVIRONMENT_LABEL)}</span>
</div>

<h1>Developer Observability Search</h1>

<div class="subtitle">
Search application traces and centralized logs using
operational and transaction identifiers.
</div>
</div>

<div class="top-actions">

<button
    type="button"
    class="refreshIcon"
    id="pageRefresh"
    title="Refresh live data"
    aria-label="Refresh live data">
<svg
    viewBox="0 0 24 24"
    width="17"
    height="17"
    aria-hidden="true">
<path
    d="M20 6v5h-5M4 18v-5h5M6.1 9A7 7 0 0 1 18 6.5L20 11M4 13l2 4.5A7 7 0 0 0 17.9 15"
    fill="none"
    stroke="currentColor"
    stroke-width="1.8"
    stroke-linecap="round"
    stroke-linejoin="round"/>
</svg>
</button>

<button
    type="button"
    class="theme"
    id="themeToggle">
Dark mode
</button>

</div>

</div>

<div class="modebar">

<button
    type="button"
    class="modebtn"
    data-mode="endpoint">
Endpoint Search
</button>

<button
    type="button"
    class="modebtn"
    data-mode="trace">
Trace Search
</button>

<button
    type="button"
    class="modebtn"
    data-mode="log">
Log Search
</button>

</div>

<form
    method="GET"
    action="/search"
    id="searchForm">

<input
    type="hidden"
    name="mode"
    id="modeInput"
    value="{html.escape(mode)}">

<div id="endpointMode">

<label>Endpoint / Route</label>

<div class="suggest-wrap">

<input
    id="endpointInput"
    class="endpoint-input"
    name="endpoint"
    value="{v("endpoint")}"
    placeholder="/api/v1/transferhub/internal"
    autocomplete="off"
    spellcheck="false">

<div
    id="endpointSuggestions"
    class="suggestion-panel hidden">
{endpoint_options_html}
</div>

</div>

<div class="hint">
Start typing a partial route such as /internal.
Suggestions come from real {html.escape(ENVIRONMENT_LABEL)} trace data.
</div>

<div class="grid">

<div>
<label>Service</label>

<div class="suggest-wrap">

<input
    id="serviceInput"
    name="service"
    value="{v("service")}"
    placeholder="Any service"
    autocomplete="off">

<div
    id="serviceSuggestions"
    class="suggestion-panel hidden">
{service_options_html}
</div>

</div>

</div>

<div>
<label>Method</label>
<select
    id="methodInput"
    name="method">

{opt(values.get("method",""), "", "Any")}
{opt(values.get("method",""), "GET", "GET")}
{opt(values.get("method",""), "POST", "POST")}
{opt(values.get("method",""), "PUT", "PUT")}
{opt(values.get("method",""), "PATCH", "PATCH")}
{opt(values.get("method",""), "DELETE", "DELETE")}

</select>
</div>

<div>
<label>HTTP Status</label>

<div class="suggest-wrap">

<input
    id="statusInput"
    name="status"
    value="{v("status")}"
    placeholder="Any"
    inputmode="numeric"
    maxlength="3"
    pattern="[0-9]{{3}}"
    autocomplete="off">

<div
    id="statusSuggestions"
    class="suggestion-panel hidden">
{status_options_html}
</div>

</div>

</div>

<div>
<label>Time Range</label>
<select
    id="timeInput"
    name="time">

{opt(selected_time,"now-15m","Last 15 minutes")}
{opt(selected_time,"now-30m","Last 30 minutes")}
{opt(selected_time,"now-1h","Last 1 hour")}
{opt(selected_time,"now-2h","Last 2 hours")}
{opt(selected_time,"now-6h","Last 6 hours")}
{opt(selected_time,"now-12h","Last 12 hours")}
{opt(selected_time,"now-24h","Last 24 hours")}
{opt(selected_time,"now-2d","Last 2 days")}
{opt(selected_time,"now-3d","Last 3 days")}
{opt(selected_time,"now-5d","Last 5 days")}
{opt(selected_time,"now-7d","Last 7 days")}
{opt(selected_time,"custom","Custom range")}

</select>
</div>

<div>
<label>Minimum Duration</label>
<select
    id="durationInput"
    name="duration">

{opt(selected_duration,"0","Any")}
{opt(selected_duration,"500000000","> 500 ms")}
{opt(selected_duration,"1000000000","> 1 s")}
{opt(selected_duration,"3000000000","> 3 s")}
{opt(selected_duration,"5000000000","> 5 s")}
{opt(selected_duration,"10000000000","> 10 s")}
{opt(selected_duration,"30000000000","> 30 s")}

</select>
</div>

<div>
<label>Account Number</label>
<input
    name="account"
    value="{v("account")}"
    placeholder="Account number"
    inputmode="numeric"
    pattern="[0-9]*"
    autocomplete="off"
    spellcheck="false">
</div>

<div>
<label>Phone Number / MSISDN</label>
<div class="phone-input">
<span class="phone-prefix">251</span>
<input
    name="phone"
    value="{v("phone")}"
    placeholder="9XXXXXXXX or 2519XXXXXXXX"
    inputmode="numeric"
    maxlength="15"
    pattern="[0-9+]{{9,15}}"
    autocomplete="off"
    spellcheck="false">
</div>
</div>

</div>

<div
    id="endpointCustomTime"
    class="custom-time"
    style="display:none;">

<div>
<label>From</label>
<input
    type="datetime-local"
    name="time_custom_from"
    value="{v("time_custom_from")}"
    step="60">
</div>

<div>
<label>To</label>
<input
    type="datetime-local"
    name="time_custom_to"
    value="{v("time_custom_to")}"
    step="60">
</div>

</div>

</div>


<div
    id="traceMode"
    class="hidden simple">

<label>Trace ID</label>

<input
    name="trace"
    value="{v("trace")}"
    maxlength="32"
    pattern="[0-9a-fA-F]{{32}}"
    placeholder="32-character Trace ID"
    autocomplete="off"
    spellcheck="false">

<div class="hint">
The trace time window is selected automatically
from the trace timestamp.
</div>

</div>


<div
    id="logMode"
    class="hidden simple">

<div class="grid">

<div>
<label>Service</label>

<div class="suggest-wrap">

<input
    id="logServiceInput"
    name="log_service"
    value="{v("log_service")}"
    placeholder="Any service"
    autocomplete="off">

<div
    id="logServiceSuggestions"
    class="suggestion-panel hidden">
{log_service_options_html}
</div>

</div>

</div>

<div>
<label>Log Level</label>
<select name="log_level">

{opt(values.get("log_level",""),"","Any")}
{opt(values.get("log_level",""),"ERROR","ERROR")}
{opt(values.get("log_level",""),"WARN","WARN")}
{opt(values.get("log_level",""),"INFO","INFO")}
{opt(values.get("log_level",""),"DEBUG","DEBUG")}
{opt(values.get("log_level",""),"TRACE","TRACE")}

</select>
</div>

<div>
<label>Trace ID</label>
<input
    name="log_trace"
    value="{v("log_trace")}"
    maxlength="32"
    pattern="[0-9a-fA-F]{{32}}"
    placeholder="Optional Trace ID"
    autocomplete="off"
    spellcheck="false">
</div>

<div>
<label>Phone Number / MSISDN</label>
<div class="phone-input">
<span class="phone-prefix">251</span>
<input
    name="log_phone"
    value="{v("log_phone")}"
    placeholder="9XXXXXXXX or 2519XXXXXXXX"
    inputmode="numeric"
    maxlength="15"
    pattern="[0-9+]{{9,15}}"
    autocomplete="off"
    spellcheck="false">
</div>
</div>

<div>
<label>Account Number</label>
<input
    name="log_account"
    value="{v("log_account")}"
    placeholder="Account number"
    inputmode="numeric"
    pattern="[0-9]*"
    autocomplete="off"
    spellcheck="false">
</div>

<div>
<label>Time Range</label>
<select
    id="logTimeInput"
    name="log_time">

{opt(values.get("log_time","now-2h"),"now-15m","Last 15 minutes")}
{opt(values.get("log_time","now-2h"),"now-30m","Last 30 minutes")}
{opt(values.get("log_time","now-2h"),"now-1h","Last 1 hour")}
{opt(values.get("log_time","now-2h"),"now-2h","Last 2 hours")}
{opt(values.get("log_time","now-2h"),"now-6h","Last 6 hours")}
{opt(values.get("log_time","now-2h"),"now-12h","Last 12 hours")}
{opt(values.get("log_time","now-2h"),"now-24h","Last 24 hours")}
{opt(values.get("log_time","now-2h"),"now-2d","Last 2 days")}
{opt(values.get("log_time","now-2h"),"now-3d","Last 3 days")}
{opt(values.get("log_time","now-2h"),"now-5d","Last 5 days")}
{opt(values.get("log_time","now-2h"),"now-7d","Last 7 days")}
{opt(values.get("log_time","now-2h"),"custom","Custom range")}

</select>
</div>

</div>

<div
    id="logCustomTime"
    class="custom-time"
    style="display:none;">

<div>
<label>From</label>
<input
    type="datetime-local"
    name="log_time_custom_from"
    value="{v("log_time_custom_from")}"
    step="60">
</div>

<div>
<label>To</label>
<input
    type="datetime-local"
    name="log_time_custom_to"
    value="{v("log_time_custom_to")}"
    step="60">
</div>

</div>

<div class="levelrow">
<label>Message contains</label>
<input
    name="log_message"
    value="{v("log_message")}"
    placeholder="timeout, exception, connection refused...">
</div>

<div class="hint">
All fields are optional. Search opens native Discover → Logs.
</div>

</div>


<div class="actions">

<button type="submit">
Search
</button>

<button
    type="button"
    id="resetButton"
    class="resetButton">
Reset
</button>

</div>

</form>

<div id="searchMessage">
{content}
</div>

</div>

<div class="footer">
© {CURRENT_YEAR} · {html.escape(ENVIRONMENT_LABEL)} Developer Observability Search · Developed by nhxttx
</div>

</div>


<script>
(function() {{

    const modeInput =
        document.getElementById("modeInput");

    const sections = {{
        endpoint:
            document.getElementById("endpointMode"),
        trace:
            document.getElementById("traceMode"),
        log:
            document.getElementById("logMode")
    }};

    const buttons =
        document.querySelectorAll(".modebtn");

    function setMode(mode) {{

        if (!sections[mode]) {{
            mode = "endpoint";
        }}

        modeInput.value = mode;

        Object.keys(sections).forEach(function(k) {{

            const inactive =
                k !== mode;

            sections[k].classList.toggle(
                "hidden",
                inactive
            );

            sections[k]
                .querySelectorAll(
                    "input, select, textarea"
                )
                .forEach(function(field) {{
                    field.disabled =
                        inactive;
                }});

        }});

        buttons.forEach(function(btn) {{
            btn.classList.toggle(
                "active",
                btn.dataset.mode === mode
            );
        }});
    }}

    buttons.forEach(function(btn) {{
        btn.addEventListener(
            "click",
            function() {{
                setMode(btn.dataset.mode);
            }}
        );
    }});

    setMode(modeInput.value);

    const resetButton =
        document.getElementById("resetButton");

    if (resetButton) {{
        resetButton.addEventListener(
            "click",
            function() {{

                const form =
                    document.getElementById("searchForm");

                if (!form) return;

                /*
                 * Clear text inputs without reloading.
                 * Keep the currently selected search tab.
                 */
                form
                    .querySelectorAll(
                        'input:not([type="hidden"])'
                    )
                    .forEach(function(input) {{
                        input.value = "";

                        input.dispatchEvent(
                            new Event(
                                "input",
                                {{ bubbles:true }}
                            )
                        );
                    }});

                /*
                 * Restore useful defaults.
                 */
                const defaults = {{
                    method:"",
                    status:"",
                    time:"now-2h",
                    duration:"0",
                    log_level:"",
                    log_time:"now-2h"
                }};

                Object.keys(defaults)
                    .forEach(function(name) {{

                        const field =
                            form.elements[name];

                        if (field) {{
                            field.value =
                                defaults[name];
                        }}
                    }});

                /*
                 * Close all open suggestion panels.
                 */
                document
                    .querySelectorAll(
                        ".suggestion-panel"
                    )
                    .forEach(function(panel) {{
                        panel.classList.add(
                            "hidden"
                        );
                    }});

                /*
                 * Remove any inline error/result message.
                 */
                const message =
                    document.getElementById(
                        "searchMessage"
                    );

                if (message) {{
                    message.innerHTML = "";
                }}

                /*
                 * Return focus to the most relevant field
                 * for the active search mode.
                 */
                const currentMode =
                    modeInput.value;

                const focusTargets = {{
                    endpoint:"endpointInput",
                    trace:null,
                    log:"logServiceInput"
                }};

                const targetId =
                    focusTargets[currentMode];

                if (targetId) {{
                    const target =
                        document.getElementById(
                            targetId
                        );

                    if (target) {{
                        target.focus();
                    }}
                }}
            }}
        );
    }}


    /*
     * Header refresh:
     * actually reload the page so the live endpoint,
     * service and HTTP-status suggestions are refreshed
     * from OpenSearch.
     */
    const pageRefresh =
        document.getElementById("pageRefresh");

    if (pageRefresh) {{
        pageRefresh.addEventListener(
            "click",
            function() {{
                window.location.reload();
            }}
        );
    }}


    /*
     * Add an individual clear button to every editable
     * text input. No HTML duplication is needed.
     */
    const form =
        document.getElementById("searchForm");

    if (form) {{

        form
            .querySelectorAll(
                'input:not([type="hidden"])'
            )
            .forEach(function(input) {{

                /*
                 * Avoid wrapping anything twice.
                 */
                if (
                    input.parentElement
                    && input.parentElement
                        .classList
                        .contains("input-shell")
                ) {{
                    return;
                }}

                const shell =
                    document.createElement("div");

                shell.className =
                    "input-shell";

                input.parentNode.insertBefore(
                    shell,
                    input
                );

                shell.appendChild(input);

                const clear =
                    document.createElement(
                        "button"
                    );

                clear.type = "button";
                clear.className = "field-clear";
                clear.title = "Clear field";
                clear.setAttribute(
                    "aria-label",
                    "Clear field"
                );
                clear.textContent = "×";

                shell.appendChild(clear);

                function syncClear() {{
                    clear.classList.toggle(
                        "visible",
                        input.value.length > 0
                    );
                }}

                clear.addEventListener(
                    "click",
                    function() {{
                        input.value = "";

                        input.dispatchEvent(
                            new Event(
                                "input",
                                {{ bubbles:true }}
                            )
                        );

                        input.focus();
                        syncClear();
                    }}
                );

                input.addEventListener(
                    "input",
                    syncClear
                );

                syncClear();
            }});
    }}

}})();
</script>


<script>
(function() {{

    const endpoint =
        document.getElementById("endpointInput");

    const service =
        document.getElementById("serviceInput");

    const endpointPanel =
        document.getElementById("endpointSuggestions");

    const servicePanel =
        document.getElementById("serviceSuggestions");


    function filterPanel(input, panel, minChars) {{

        const text =
            input.value
            .trim()
            .toLowerCase();

        if (text.length < minChars) {{
            panel.classList.add("hidden");
            return;
        }}

        let visible = 0;

        panel
            .querySelectorAll(".suggestion-item")
            .forEach(function(item) {{

                const value =
                    item.dataset.value
                    .toLowerCase();

                const match =
                    value.includes(text);

                item.style.display =
                    match && visible < 12
                    ? "flex"
                    : "none";

                if (match) {{
                    visible++;
                }}

            }});

        panel.classList.toggle(
            "hidden",
            visible === 0
        );
    }}


    function choose(panel, input) {{

        panel.addEventListener(
            "click",
            function(e) {{

                const item =
                    e.target.closest(
                        ".suggestion-item"
                    );

                if (!item) return;

                input.value =
                    item.dataset.value;

                panel.classList.add(
                    "hidden"
                );

            }}
        );

    }}


    endpoint.addEventListener(
        "input",
        function() {{
            filterPanel(
                endpoint,
                endpointPanel,
                2
            );
        }}
    );


    endpoint.addEventListener(
        "focus",
        function() {{
            filterPanel(
                endpoint,
                endpointPanel,
                2
            );
        }}
    );


    service.addEventListener(
        "input",
        function() {{
            filterPanel(
                service,
                servicePanel,
                1
            );
        }}
    );


    service.addEventListener(
        "focus",
        function() {{

            /*
             * Empty service field shows the first
             * few current services.
             */
            if (
                service.value.trim().length === 0
            ) {{

                let shown = 0;

                servicePanel
                    .querySelectorAll(
                        ".suggestion-item"
                    )
                    .forEach(function(item) {{

                        item.style.display =
                            shown < 12
                            ? "flex"
                            : "none";

                        shown++;

                    }});

                servicePanel.classList.remove(
                    "hidden"
                );

            }} else {{

                filterPanel(
                    service,
                    servicePanel,
                    1
                );

            }}

        }}
    );


    choose(
        endpointPanel,
        endpoint
    );

    choose(
        servicePanel,
        service
    );


    document.addEventListener(
        "click",
        function(e) {{

            if (
                e.target !== endpoint
                &&
                !endpointPanel.contains(e.target)
            ) {{
                endpointPanel.classList.add(
                    "hidden"
                );
            }}

            if (
                e.target !== service
                &&
                !servicePanel.contains(e.target)
            ) {{
                servicePanel.classList.add(
                    "hidden"
                );
            }}

        }}
    );


    document.addEventListener(
        "keydown",
        function(e) {{

            if (e.key === "Escape") {{
                endpointPanel.classList.add(
                    "hidden"
                );

                servicePanel.classList.add(
                    "hidden"
                );
            }}

        }}
    );

}})();
</script>


<script>
(function() {{

    const form =
        document.getElementById("searchForm");

    const messageBox =
        document.getElementById("searchMessage");

    if (!form || !messageBox) return;

    let errorTimer = null;


    function clearMessage() {{

        if (errorTimer) {{
            clearTimeout(errorTimer);
            errorTimer = null;
        }}

        messageBox.innerHTML = "";

    }}


    function showError(message) {{

        clearMessage();

        const box =
            document.createElement("div");

        box.className = "error";
        box.textContent = message;

        messageBox.appendChild(box);

        /*
         * Do not leave stale errors sitting on the page.
         */
        errorTimer =
            setTimeout(
                clearMessage,
                5000
            );

    }}


    /*
     * Any change means the user has started a new search.
     * Remove the previous error immediately.
     */
    form.querySelectorAll(
        "input, select"
    ).forEach(function(field) {{

        field.addEventListener(
            "input",
            clearMessage
        );

        field.addEventListener(
            "change",
            clearMessage
        );

    }});


    document.querySelectorAll(
        ".modebtn"
    ).forEach(function(button) {{

        button.addEventListener(
            "click",
            clearMessage
        );

    }});


    form.addEventListener(
        "submit",
        async function(e) {{

            e.preventDefault();

            clearMessage();

            const submitButton =
                form.querySelector(
                    'button[type="submit"]'
                );

            const originalText =
                submitButton.textContent;

            /*
             * Open/reuse the result tab while we are still
             * inside the actual user click event.
             *
             * This avoids browser popup blocking after await().
             *
             * The fixed name means repeated searches reuse
             * ONE result tab instead of creating endless tabs.
             */
            const resultWindow =
                window.open(
                    "about:blank",
                    "observabilityDeveloperSearchResult"
                );

            if (!resultWindow) {{

                showError(
                    "The browser blocked the OpenSearch tab. "
                    + "Allow pop-ups for localhost:8088."
                );

                return;

            }}

            try {{

                resultWindow.document.title =
                    "Searching...";

                resultWindow.document.body.innerHTML =
                    '<div style="font-family:Arial,sans-serif;'
                    + 'padding:40px">'
                    + '<h3>Searching...</h3>'
                    + '<p>Preparing OpenSearch investigation view.</p>'
                    + '</div>';

            }} catch (ignore) {{
            }}


            submitButton.disabled = true;
            submitButton.textContent =
                "Searching...";


            try {{

                const params =
                    new URLSearchParams(
                        new FormData(form)
                    );

                const response =
                    await fetch(
                        "/search?"
                        + params.toString(),
                        {{
                            method: "GET",
                            headers: {{
                                "X-Requested-With":
                                    "DeveloperSearch"
                            }},
                            cache: "no-store"
                        }}
                    );

                let data;

                try {{

                    data =
                        await response.json();

                }} catch (err) {{

                    throw new Error(
                        "Invalid response from search service."
                    );

                }}


                if (
                    response.ok
                    && data.ok
                    && data.url
                ) {{

                    /*
                     * Successful search:
                     * send the reusable tab to Dashboards.
                     */
                    resultWindow.location.replace(
                        data.url
                    );

                    clearMessage();

                }} else {{

                    /*
                     * Search error:
                     * do NOT leave another tab behind.
                     */
                    try {{
                        resultWindow.close();
                    }} catch (ignore) {{
                    }}

                    showError(
                        data.error
                        || "No matching results were found."
                    );

                }}


            }} catch (err) {{

                try {{
                    resultWindow.close();
                }} catch (ignore) {{
                }}

                showError(
                    err.message
                    || "Search failed."
                );


            }} finally {{

                submitButton.disabled = false;
                submitButton.textContent =
                    originalText;

            }}

        }}
    );

}})();
</script>


<script>
(function() {{

    const key =
        "observability-dev-search-theme";

    const btn =
        document.getElementById(
            "themeToggle"
        );

    function apply(theme) {{

        const dark =
            theme === "dark";

        document.body.classList.toggle(
            "dark",
            dark
        );

        btn.textContent =
            dark
            ? "Light mode"
            : "Dark mode";
    }}

    let theme =
        localStorage.getItem(key);

    if (!theme) {{

        theme =
            window.matchMedia(
                "(prefers-color-scheme: dark)"
            ).matches
            ? "dark"
            : "light";

    }}

    apply(theme);

    btn.addEventListener(
        "click",
        function() {{

            theme =
                document.body.classList
                .contains("dark")
                ? "light"
                : "dark";

            localStorage.setItem(
                key,
                theme
            );

            apply(theme);

        }}
    );

}})();
</script>


<script>
(function() {{

    const input =
        document.getElementById("logServiceInput");

    const panel =
        document.getElementById("logServiceSuggestions");

    if (!input || !panel) {{
        return;
    }}


    function filterLogServices(showEmpty) {{

        const text =
            input.value
            .trim()
            .toLowerCase();

        if (!showEmpty && text.length < 1) {{
            panel.classList.add("hidden");
            return;
        }}

        let visible = 0;

        panel
            .querySelectorAll(".suggestion-item")
            .forEach(function(item) {{

                const value =
                    item.dataset.value
                    .toLowerCase();

                const match =
                    text.length === 0
                    || value.includes(text);

                const show =
                    match && visible < 12;

                item.style.display =
                    show ? "flex" : "none";

                if (show) {{
                    visible++;
                }}
            }});

        panel.classList.toggle(
            "hidden",
            visible === 0
        );
    }}


    input.addEventListener(
        "input",
        function() {{
            filterLogServices(false);
        }}
    );


    input.addEventListener(
        "focus",
        function() {{
            filterLogServices(true);
        }}
    );


    panel.addEventListener(
        "click",
        function(e) {{

            const item =
                e.target.closest(
                    ".suggestion-item"
                );

            if (!item) {{
                return;
            }}

            input.value =
                item.dataset.value;

            panel.classList.add(
                "hidden"
            );
        }}
    );


    document.addEventListener(
        "click",
        function(e) {{

            if (
                e.target !== input
                && !panel.contains(e.target)
            ) {{
                panel.classList.add(
                    "hidden"
                );
            }}
        }}
    );

}})();
</script>


<script>
(function() {{

    const input =
        document.getElementById("statusInput");

    const panel =
        document.getElementById("statusSuggestions");

    if (!input || !panel) {{
        return;
    }}


    function filterStatuses(showEmpty) {{

        const text =
            input.value
            .trim();

        if (!showEmpty && text.length < 1) {{
            panel.classList.add("hidden");
            return;
        }}

        let visible = 0;

        panel
            .querySelectorAll(".suggestion-item")
            .forEach(function(item) {{

                const value =
                    item.dataset.value;

                const match =
                    text.length === 0
                    || value.startsWith(text);

                const show =
                    match && visible < 12;

                item.style.display =
                    show ? "flex" : "none";

                if (show) {{
                    visible++;
                }}
            }});

        panel.classList.toggle(
            "hidden",
            visible === 0
        );
    }}


    input.addEventListener(
        "input",
        function() {{
            filterStatuses(false);
        }}
    );


    input.addEventListener(
        "focus",
        function() {{
            filterStatuses(true);
        }}
    );


    panel.addEventListener(
        "click",
        function(e) {{

            const item =
                e.target.closest(
                    ".suggestion-item"
                );

            if (!item) {{
                return;
            }}

            input.value =
                item.dataset.value;

            panel.classList.add(
                "hidden"
            );
        }}
    );


    document.addEventListener(
        "click",
        function(e) {{

            if (
                e.target !== input
                && !panel.contains(e.target)
            ) {{
                panel.classList.add(
                    "hidden"
                );
            }}
        }}
    );

}})();
</script>


<script>
(function() {{

    const form =
        document.getElementById("searchForm");

    if (!form) {{
        return;
    }}


    function digitsOnly(field) {{

        if (!field) {{
            return;
        }}

        field.addEventListener(
            "input",
            function() {{

                const cleaned =
                    field.value.replace(/\\D/g, "");

                if (field.value !== cleaned) {{
                    field.value = cleaned;

                    field.dispatchEvent(
                        new Event(
                            "input",
                            {{ bubbles:false }}
                        )
                    );
                }}
            }}
        );
    }}


    function hexOnly(field) {{

        if (!field) {{
            return;
        }}

        field.addEventListener(
            "input",
            function() {{

                const cleaned =
                    field.value
                    .replace(/[^0-9a-fA-F]/g, "")
                    .slice(0, 32);

                if (field.value !== cleaned) {{
                    field.value = cleaned;
                }}
            }}
        );
    }}


    const numericFields = [
        form.elements["status"],
        form.elements["account"],
        form.elements["phone"],
        form.elements["log_account"],
        form.elements["log_phone"]
    ];

    numericFields.forEach(digitsOnly);

    hexOnly(
        form.elements["trace"]
    );

    hexOnly(
        form.elements["log_trace"]
    );


    function validationError(field, message) {{

        field.focus();

        field.setCustomValidity(
            message
        );

        field.reportValidity();

        setTimeout(
            function() {{
                field.setCustomValidity("");
            }},
            100
        );

        return false;
    }}


    form.addEventListener(
        "submit",
        function(event) {{

            const status =
                form.elements["status"];

            if (
                status
                && status.value
            ) {{

                const code =
                    Number(status.value);

                if (
                    !/^\\d{{3}}$/.test(status.value)
                    || code < 100
                    || code > 599
                ) {{
                    event.preventDefault();

                    validationError(
                        status,
                        "Enter a valid HTTP status code between 100 and 599."
                    );

                    return;
                }}
            }}


            const phone =
                form.elements["phone"];

            if (
                phone
                && !phone.disabled
                && phone.value
                && !/^\\+?\\d{{9,15}}$/.test(phone.value)
            ) {{
                event.preventDefault();

                validationError(
                    phone,
                    "Enter MSISDN: 9 digits, or with 0 / 251 / +251 prefix."
                );

                return;
            }}


            const logPhone =
                form.elements["log_phone"];

            if (
                logPhone
                && !logPhone.disabled
                && logPhone.value
                && !/^\\+?\\d{{9,15}}$/.test(logPhone.value)
            ) {{
                event.preventDefault();

                validationError(
                    logPhone,
                    "Enter MSISDN: 9 digits, or with 0 / 251 / +251 prefix."
                );

                return;
            }}


            const trace =
                form.elements["trace"];

            if (
                trace
                && !trace.disabled
                && trace.value
                && !/^[0-9a-fA-F]{{32}}$/.test(trace.value)
            ) {{
                event.preventDefault();

                validationError(
                    trace,
                    "Trace ID must contain exactly 32 hexadecimal characters."
                );

                return;
            }}


            const logTrace =
                form.elements["log_trace"];

            if (
                logTrace
                && !logTrace.disabled
                && logTrace.value
                && !/^[0-9a-fA-F]{{32}}$/.test(logTrace.value)
            ) {{
                event.preventDefault();

                validationError(
                    logTrace,
                    "Trace ID must contain exactly 32 hexadecimal characters."
                );

                return;
            }}
        }}
    );

}})();
</script>


<script>
(function() {{

    const endpointSelect =
        document.getElementById("timeInput");

    const endpointPanel =
        document.getElementById("endpointCustomTime");

    const logSelect =
        document.getElementById("logTimeInput");

    const logPanel =
        document.getElementById("logCustomTime");


    function syncCustomRanges() {{

        if (endpointSelect && endpointPanel) {{

            const show =
                endpointSelect.value === "custom";

            endpointPanel.style.display =
                show ? "grid" : "none";

            endpointPanel
                .querySelectorAll("input")
                .forEach(function(input) {{
                    input.disabled = !show;
                }});
        }}


        if (logSelect && logPanel) {{

            const show =
                logSelect.value === "custom";

            logPanel.style.display =
                show ? "grid" : "none";

            logPanel
                .querySelectorAll("input")
                .forEach(function(input) {{
                    input.disabled = !show;
                }});
        }}
    }}


    if (endpointSelect) {{
        endpointSelect.addEventListener(
            "change",
            syncCustomRanges
        );
    }}


    if (logSelect) {{
        logSelect.addEventListener(
            "change",
            syncCustomRanges
        );
    }}


    const resetButton =
        document.getElementById("resetButton");

    if (resetButton) {{
        resetButton.addEventListener(
            "click",
            function() {{
                setTimeout(
                    syncCustomRanges,
                    0
                );
            }}
        );
    }}


    syncCustomRanges();

}})();
</script>

</body>
</html>"""


# ---------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------

class Handler(BaseHTTPRequestHandler):

    def send_html(
        self,
        text,
        status=200
    ):
        if self.headers.get("X-Requested-With") == "DeveloperSearch":
            # Extract a concise error from our known error block.
            import re as _re

            m = _re.search(
                r'<div class="error">(.*?)</div>',
                text,
                _re.S
            )

            message = (
                _re.sub(r"<[^>]+>", "", m.group(1)).strip()
                if m
                else "Search failed."
            )

            self.send_json(
                {
                    "ok": False,
                    "error": html.unescape(message)
                },
                status
            )
            return

        raw = text.encode("utf-8")

        self.send_response(status)
        self.send_header(
            "Content-Type",
            "text/html; charset=utf-8"
        )
        self.send_header(
            "Content-Length",
            str(len(raw))
        )
        self.send_header(
            "Cache-Control",
            "no-store"
        )
        self.end_headers()

        self.wfile.write(raw)


    def send_json(
        self,
        obj,
        status=200
    ):
        raw = json.dumps(
            obj
        ).encode("utf-8")

        self.send_response(status)
        self.send_header(
            "Content-Type",
            "application/json; charset=utf-8"
        )
        self.send_header(
            "Content-Length",
            str(len(raw))
        )
        self.send_header(
            "Cache-Control",
            "no-store"
        )
        self.end_headers()

        self.wfile.write(raw)


    def redirect(
        self,
        location
    ):
        if self.headers.get("X-Requested-With") == "DeveloperSearch":
            self.send_json({
                "ok": True,
                "url": location
            })
            return

        self.send_response(302)
        self.send_header(
            "Location",
            location
        )
        self.send_header(
            "Cache-Control",
            "no-store"
        )
        self.end_headers()


    def do_GET(self):

        parsed = urllib.parse.urlparse(
            self.path
        )

        if parsed.path == "/health":

            raw = b"OK\n"

            self.send_response(200)
            self.send_header(
                "Content-Type",
                "text/plain"
            )
            self.send_header(
                "Content-Length",
                str(len(raw))
            )
            self.end_headers()

            self.wfile.write(raw)
            return


        if parsed.path == "/":

            self.send_html(
                page()
            )
            return


        if parsed.path == "/suggest-service":

            q = urllib.parse.parse_qs(
                parsed.query
            )

            prefix = (
                q.get("q", [""])[0]
                .strip()[:100]
            )

            time_from = (
                q.get(
                    "time",
                    ["now-2h"]
                )[0]
                .strip()
            )

            try:

                services = find_services(
                    prefix,
                    time_from
                )

                self.send_json([
                    {
                        "service":
                            str(
                                row.get(
                                    "key",
                                    ""
                                )
                            ),
                        "count":
                            int(
                                row.get(
                                    "doc_count",
                                    0
                                )
                            )
                    }
                    for row in services[:12]
                    if row.get("key")
                ])

            except Exception as e:

                self.send_json(
                    {
                        "error":
                            str(e)
                    },
                    500
                )

            return


        if parsed.path == "/suggest":

            q = urllib.parse.parse_qs(
                parsed.query
            )

            endpoint = (
                q.get("q", [""])[0]
                .strip()[:200]
            )

            service = (
                q.get(
                    "service",
                    [""]
                )[0]
                .strip()[:100]
            )

            method = (
                q.get(
                    "method",
                    [""]
                )[0]
                .strip()
                .upper()[:20]
            )

            status = (
                q.get(
                    "status",
                    [""]
                )[0]
                .strip()[:10]
            )

            time_from = (
                q.get(
                    "time",
                    ["now-2h"]
                )[0]
                .strip()
            )

            try:
                duration = int(
                    q.get(
                        "duration",
                        ["0"]
                    )[0]
                    or "0"
                )
            except ValueError:
                duration = 0

            if len(endpoint) < 2:

                self.send_json([])
                return

            try:

                routes = find_routes(
                    endpoint,
                    service,
                    method,
                    status,
                    time_from,
                    duration
                )

                self.send_json([
                    {
                        "route":
                            str(
                                r.get(
                                    "key",
                                    ""
                                )
                            ),
                        "count":
                            int(
                                r.get(
                                    "doc_count",
                                    0
                                )
                            )
                    }
                    for r in routes[:12]
                    if r.get("key")
                ])

            except Exception as e:

                self.send_json(
                    {
                        "error":
                            str(e)
                    },
                    500
                )

            return


        if parsed.path != "/search":

            self.send_html(
                page(
                    '<div class="error">'
                    'Page not found.'
                    '</div>'
                ),
                404
            )
            return


        q = urllib.parse.parse_qs(
            parsed.query
        )

        mode = (
            q.get(
                "mode",
                ["endpoint"]
            )[0]
            .strip()
        )

        values = {
            "mode":
                mode,
            "endpoint":
                q.get(
                    "endpoint",
                    [""]
                )[0].strip(),
            "service":
                q.get(
                    "service",
                    [""]
                )[0].strip(),
            "method":
                q.get(
                    "method",
                    [""]
                )[0].strip().upper(),
            "status":
                q.get(
                    "status",
                    [""]
                )[0].strip(),
            "time":
                q.get(
                    "time",
                    ["now-2h"]
                )[0].strip(),
            "duration":
                q.get(
                    "duration",
                    ["0"]
                )[0].strip(),
            "time_custom_from":
                q.get(
                    "time_custom_from",
                    [""]
                )[0].strip(),
            "time_custom_to":
                q.get(
                    "time_custom_to",
                    [""]
                )[0].strip(),
            "account":
                q.get(
                    "account",
                    [""]
                )[0].strip(),
            "phone":
                q.get(
                    "phone",
                    [""]
                )[0].strip(),
            "trace":
                q.get(
                    "trace",
                    [""]
                )[0].strip().lower(),
            "log_service":
                q.get(
                    "log_service",
                    [""]
                )[0].strip(),
            "log_level":
                q.get(
                    "log_level",
                    [""]
                )[0].strip().upper(),
            "log_trace":
                q.get(
                    "log_trace",
                    [""]
                )[0].strip().lower(),
            "log_message":
                q.get(
                    "log_message",
                    [""]
                )[0].strip(),
            "log_phone":
                q.get(
                    "log_phone",
                    [""]
                )[0].strip(),
            "log_account":
                q.get(
                    "log_account",
                    [""]
                )[0].strip(),
            "log_time":
                q.get(
                    "log_time",
                    ["now-2h"]
                )[0].strip(),
            "log_time_custom_from":
                q.get(
                    "log_time_custom_from",
                    [""]
                )[0].strip(),
            "log_time_custom_to":
                q.get(
                    "log_time_custom_to",
                    [""]
                )[0].strip(),
        }

        try:

            # =====================================
            # ENDPOINT SEARCH
            # =====================================

            if mode == "endpoint":

                endpoint = values[
                    "endpoint"
                ]

                service = values[
                    "service"
                ]

                method = values[
                    "method"
                ]

                status = values[
                    "status"
                ]

                time_from = values[
                    "time"
                ]

                time_to = "now"

                if time_from == "custom":

                    time_from = parse_custom_time(
                        values["time_custom_from"]
                    )

                    time_to = parse_custom_time(
                        values["time_custom_to"]
                    )

                    if not time_from or not time_to:
                        self.send_html(
                            page(
                                '<div class="error">'
                                'Select both From and To '
                                'for the custom time range.'
                                '</div>',
                                values
                            ),
                            400
                        )
                        return

                    if time_from >= time_to:
                        self.send_html(
                            page(
                                '<div class="error">'
                                'From must be earlier than To.'
                                '</div>',
                                values
                            ),
                            400
                        )
                        return

                account = values[
                    "account"
                ]

                phone = values[
                    "phone"
                ]

                if account:
                    account_trace_ids = find_trace_ids_for_account(
                        account,
                        time_from,
                        time_to
                    )

                    if not account_trace_ids:
                        account_log_count = find_account_log_count(
                            account,
                            time_from,
                            time_to
                        )

                        if account_log_count > 0:
                            message = (
                                'Logs were found for that account number, '
                                'but no trace context is available. '
                                'Use Log Search to view those records.'
                            )
                        else:
                            message = (
                                'No trace correlation was found for '
                                'that account number in the selected '
                                'time range.'
                            )

                        self.send_html(
                            page(
                                '<div class="error">'
                                + message +
                                '</div>',
                                values
                            ),
                            404
                        )
                        return


                if phone:
                    phone = normalize_msisdn(phone)

                trace_ids = list(account_trace_ids) if account else []

                if phone:
                    phone_trace_ids = find_trace_ids_for_phone(
                        phone,
                        time_from,
                        time_to
                    )

                    if not phone_trace_ids:
                        phone_log_count = find_phone_log_count(
                            phone,
                            time_from,
                            time_to
                        )

                        if phone_log_count > 0:
                            message = (
                                'Logs were found for that phone number, '
                                'but no trace context is available. '
                                'Use Log Search to view those records.'
                            )
                        else:
                            message = (
                                'No trace correlation was found for '
                                'that phone number in the selected '
                                'time range.'
                            )

                        self.send_html(
                            page(
                                '<div class="error">'
                                + message +
                                '</div>',
                                values
                            ),
                            404
                        )
                        return


                if phone:
                    if account:
                        trace_ids = sorted(
                            set(trace_ids).intersection(phone_trace_ids)
                        )

                        if not trace_ids:
                            self.send_html(
                                page(
                                    '<div class="error">'
                                    'No transaction trace matches both '
                                    'the account and phone number in the '
                                    'selected time range.'
                                    '</div>',
                                    values
                                ),
                                404
                            )
                            return
                    else:
                        trace_ids = phone_trace_ids

                try:
                    duration = int(
                        values[
                            "duration"
                        ]
                        or "0"
                    )
                except ValueError:
                    duration = 0

                if not endpoint:
                    query = endpoint_filters(
                        "",
                        service,
                        method,
                        status,
                        duration,
                        account,
                        trace_ids
                    )

                    self.redirect(
                        traces_url(
                            query,
                            time_from,
                            time_to
                        )
                    )
                    return

                routes = find_routes(
                    endpoint,
                    service,
                    method,
                    status,
                    time_from,
                    duration
                )

                if not routes:

                    self.send_html(
                        page(
                            '<div class="error">'
                            'No matching endpoint '
                            'was found.'
                            '</div>',
                            values
                        ),
                        404
                    )
                    return


                if len(routes) == 1:

                    route = routes[0][
                        "key"
                    ]

                    filters = (
                        endpoint_filters(
                            route,
                            service,
                            method,
                            status,
                            duration,
                            account,
                            trace_ids
                        )
                    )

                    self.redirect(
                        traces_url(
                            filters,
                            time_from,
                            time_to
                        )
                    )
                    return


                rows = []

                for item in routes:

                    route = str(
                        item["key"]
                    )

                    count = int(
                        item.get(
                            "doc_count",
                            0
                        )
                    )

                    filters = (
                        endpoint_filters(
                            route,
                            service,
                            method,
                            status,
                            duration,
                            account,
                            trace_ids
                        )
                    )

                    url = traces_url(
                        filters,
                        time_from,
                        time_to
                    )

                    rows.append(
                        '<div class="route">'
                        f'<code>{html.escape(route)}</code>'
                        f'<span>{count:,} requests</span>'
                        f'<a class="button" target="_blank" '
                        f'href="{html.escape(url, quote=True)}">'
                        'Open'
                        '</a>'
                        '</div>'
                    )

                result = (
                    '<div class="result">'
                    f'<strong>{len(routes)} matching endpoints</strong>'
                    '<div class="hint">'
                    'Choose the endpoint to investigate.'
                    '</div>'
                    + "".join(rows)
                    + '</div>'
                )

                self.send_html(
                    page(
                        result,
                        values
                    )
                )

                return


            # =====================================
            # TRACE SEARCH
            # =====================================

            if mode == "trace":

                trace_id = values[
                    "trace"
                ]

                if not TRACE_RE.fullmatch(
                    trace_id
                ):

                    self.send_html(
                        page(
                            '<div class="error">'
                            'Trace ID must be exactly '
                            '32 hexadecimal characters.'
                            '</div>',
                            values
                        ),
                        400
                    )
                    return

                span = resolve_trace(
                    trace_id
                )

                if not span:

                    self.send_html(
                        page(
                            '<div class="error">'
                            'Trace was not found.'
                            '</div>',
                            values
                        ),
                        404
                    )
                    return

                time_from, time_to = (
                    trace_window(span)
                )

                self.redirect(
                    traces_url(
                        trace_filters(
                            trace_id
                        ),
                        time_from,
                        time_to
                    )
                )

                return


            # =====================================
            # LOG SEARCH
            # =====================================

            if mode == "log":

                log_service = values["log_service"]
                log_level = values["log_level"]
                log_trace = values["log_trace"]
                log_message = values["log_message"]
                log_phone = values["log_phone"]

                if log_phone:
                    log_phone = normalize_msisdn(log_phone)

                log_account = values["log_account"]
                log_time = values["log_time"]
                log_time_to = "now"

                if log_time == "custom":

                    log_time = parse_custom_time(
                        values["log_time_custom_from"]
                    )

                    log_time_to = parse_custom_time(
                        values["log_time_custom_to"]
                    )

                    if not log_time or not log_time_to:
                        self.send_html(
                            page(
                                '<div class="error">'
                                'Select both From and To '
                                'for the custom time range.'
                                '</div>',
                                values
                            ),
                            400
                        )
                        return

                    if log_time >= log_time_to:
                        self.send_html(
                            page(
                                '<div class="error">'
                                'From must be earlier than To.'
                                '</div>',
                                values
                            ),
                            400
                        )
                        return

                if log_trace and not TRACE_RE.fullmatch(
                    log_trace
                ):
                    self.send_html(
                        page(
                            '<div class="error">'
                            'Log Trace ID must be exactly '
                            '32 hexadecimal characters.'
                            '</div>',
                            values
                        ),
                        400
                    )
                    return

                query = log_query(
                    service=log_service,
                    level=log_level,
                    trace_id=log_trace,
                    message=log_message,
                    phone=log_phone,
                    account=log_account
                )

                self.redirect(
                    logs_url(
                        query,
                        log_time,
                        log_time_to
                    )
                )
                return



        except Exception as e:

            self.send_html(
                page(
                    '<div class="error">'
                    + html.escape(
                        str(e)
                    )
                    + '</div>',
                    values
                ),
                500
            )


    def log_message(
        self,
        fmt,
        *args
    ):
        print(
            f"{self.address_string()} - "
            f"{fmt % args}"
        )


if __name__ == "__main__":

    print(
        "Developer Observability Search listening on "
        f"http://{BIND}:{PORT}"
    )

    ThreadingHTTPServer(
        (BIND, PORT),
        Handler
    ).serve_forever()
