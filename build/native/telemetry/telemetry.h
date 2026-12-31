#ifndef TC_TELEMETRY_H
#define TC_TELEMETRY_H
#include "../common/platform.h"
#include "../common/config.h"
#include <limits.h>

/* Opt-in telemetry, exported as OTLP/HTTP with JSON bodies to the collector
 * the installer names. This header is the one place that states the rules.
 *
 * Consent: /mnt/Flash/tcapsulesmb.conf holds OTLP_ENDPOINT only when the
 * installer gave an address. There is no default. Without it the manager
 * never starts this role, and a running daemon exits within a second.
 *
 * Endpoint: a base URL, to which /v1/metrics and /v1/logs are appended (the
 * OTLP exporter rule for OTEL_EXPORTER_OTLP_ENDPOINT). http:// only: the
 * device has no TLS.
 *
 * Data: otlp.c writes every byte that leaves the device. It holds no serial
 * number, MAC address, IP address, share name or process name.
 *
 * Direction: only the status line of an answer is used. Nothing a server
 * sends is stored or run. */
#define TC_OTLP_ENDPOINT_KEY "OTLP_ENDPOINT"
#define TC_OTLP_INSTANCE_KEY "OTLP_INSTANCE_ID"
#define TC_RELEASE_TAG_KEY "TC_DEPLOY_RELEASE_TAG"

extern volatile sig_atomic_t telemetry_stop;

/* SERVER: an incomplete answer, or a status OTLP says to retry. REJECTED: any
 * other status, which OTLP says not to retry. */
enum tc_outcome {
    TC_OUTCOME_DELIVERED, TC_OUTCOME_CANCELLED, TC_OUTCOME_LOCAL_RESOURCE,
    TC_OUTCOME_NETWORK, TC_OUTCOME_SERVER, TC_OUTCOME_REJECTED
};

/* The whole request, name lookup included (http.c). */
#ifndef TC_HTTP_DEADLINE_MS
#define TC_HTTP_DEADLINE_MS 70000
#endif
/* The longest response head (status line, headers and blank line) http.c
 * reads; the body is never read. */
#define TC_HTTP_HEADER_MAX 4096
/* POST payload to url. 0 once the server answered with a 2xx head, or -1;
 * *outcome says which (http.c). */
int telemetry_http(const char *url, const char *payload, enum tc_outcome *outcome);
#endif
