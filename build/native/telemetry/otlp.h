#ifndef TC_TELEMETRY_OTLP_H
#define TC_TELEMETRY_OTLP_H
#include "../common/config.h"
#include "../common/linechan.h"
#include "health.h"

#define TC_OTLP_JSON_MAX 4096

/* Empty strings are left out of the message. */
struct tc_otlp_resource {
    char version[TC_CONFIG_VALUE_MAX], instance[TC_CONFIG_VALUE_MAX], host[TC_CONFIG_VALUE_MAX];
};

/* Each writes one export request into json: 0, or -1 when it does not fit. */
int tc_otlp_metrics(char *json, size_t cap, const struct tc_otlp_resource *resource,
                    const struct tc_health *health, long long unix_seconds);
/* reason is a manager report (service/manager.c); token identifies it across
 * retries. */
int tc_otlp_log(char *json, size_t cap, const struct tc_otlp_resource *resource, const char *token,
                const char *reason, long long unix_seconds);
#endif
