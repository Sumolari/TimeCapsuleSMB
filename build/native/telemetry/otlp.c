#include "otlp.h"

/* The OTLP JSON encoding: lowerCamelCase keys, enums as integers, 64-bit
 * integers as decimal strings. */
#define SEVERITY_INFO 9
#define SEVERITY_WARN 13

struct writer {
    char *out;
    size_t cap, used;
    int failed;
};

static void put(struct writer *w, const char *format, ...) {
    va_list args;
    int n;
    if (w->failed) return;
    va_start(args, format);
    n = vsnprintf(w->out + w->used, w->cap - w->used, format, args);
    va_end(args);
    if (n < 0 || (size_t)n >= w->cap - w->used) w->failed = 1;
    else w->used += (size_t)n;
}

static void put_string(struct writer *w, const char *text) {
    put(w, "\"");
    for (; *text; text++) {
        unsigned char c = (unsigned char)*text;
        if (c == '"' || c == '\\') put(w, "\\%c", c);
        else put(w, "%c", c < 0x20 || c > 0x7e ? '?' : c);
    }
    put(w, "\"");
}

static void put_attribute(struct writer *w, const char *separator, const char *key, const char *value) {
    put(w, "%s{\"key\":\"%s\",\"value\":{\"stringValue\":", separator, key);
    put_string(w, value);
    put(w, "}}");
}

static void put_resource(struct writer *w, const struct tc_otlp_resource *resource) {
    put(w, "\"resource\":{\"attributes\":[");
    put_attribute(w, "", "service.name", "timecapsulesmb");
    if (resource->version[0]) put_attribute(w, ",", "service.version", resource->version);
    if (resource->instance[0]) put_attribute(w, ",", "service.instance.id", resource->instance);
    if (resource->host[0]) put_attribute(w, ",", "host.name", resource->host);
    put(w, "]}");
}

static int finish(const struct writer *w) { return w->failed ? -1 : 0; }

static void put_gauge(struct writer *w, int *count, const char *name, const char *unit, long long value,
                      long long unix_seconds) {
    if (value < 0) return;
    put(w,
        "%s{\"name\":\"%s\",\"unit\":\"%s\",\"gauge\":{\"dataPoints\":[{\"timeUnixNano\":\"%lld000000000\","
        "\"asInt\":\"%lld\"}]}}",
        (*count)++ ? "," : "", name, unit, unix_seconds, value);
}

static void put_answers(struct writer *w, int *count, const struct tc_health *health, long long unix_seconds) {
    static const struct { const char *service, *family; } names[TC_SERVICES] = {
        {"smb", "ipv4"}, {"smb", "ipv6"}, {"ssh", "ipv4"},
    };
    int i, points = 0;
    for (i = 0; i < TC_SERVICES; i++) {
        if (health->answer[i] == TC_ANSWER_UNKNOWN) continue;
        if (!points++)
            put(w, "%s{\"name\":\"timecapsule.service.up\",\"unit\":\"1\",\"gauge\":{\"dataPoints\":[",
                (*count)++ ? "," : "");
        else
            put(w, ",");
        put(w, "{\"timeUnixNano\":\"%lld000000000\",\"asInt\":\"%d\",\"attributes\":[", unix_seconds,
            health->answer[i] == TC_ANSWER_UP);
        put_attribute(w, "", "timecapsule.service", names[i].service);
        put_attribute(w, ",", "network.type", names[i].family);
        put(w, "]}");
    }
    if (points) put(w, "]}}");
}

int tc_otlp_metrics(char *json, size_t cap, const struct tc_otlp_resource *resource,
                    const struct tc_health *health, long long unix_seconds) {
    struct writer w = {json, cap, 0, 0};
    int count = 0;
    put(&w, "{\"resourceMetrics\":[{");
    put_resource(&w, resource);
    put(&w, ",\"scopeMetrics\":[{\"scope\":{\"name\":\"timecapsulesmb\"},\"metrics\":[");
    put_gauge(&w, &count, "timecapsule.uptime", "s", health->uptime_seconds, unix_seconds);
    put_gauge(&w, &count, "timecapsule.memory.free", "By", health->free_bytes, unix_seconds);
    put_gauge(&w, &count, "timecapsule.files.open", "{file}", health->open_files, unix_seconds);
    put_gauge(&w, &count, "timecapsule.processes", "{process}", health->processes, unix_seconds);
    put_answers(&w, &count, health, unix_seconds);
    put(&w, "]}]}]}");
    return finish(&w);
}

/* stuck:PROCESS:WAIT:SECONDS and stuck-cleared:... name a process. Drop it. */
static void put_reason(struct writer *w, const char *reason) {
    static const char *const prefixes[] = {"stuck:", "stuck-cleared:"};
    char kept[TC_REPORT_REASON_MAX + 1];
    size_t i;
    for (i = 0; i < sizeof(prefixes) / sizeof(prefixes[0]); i++) {
        size_t length = strlen(prefixes[i]);
        const char *rest;
        if (strncmp(reason, prefixes[i], length)) continue;
        rest = strchr(reason + length, ':');
        snprintf(kept, sizeof(kept), "%s%s", prefixes[i], rest ? rest + 1 : "");
        reason = kept;
        break;
    }
    put_string(w, reason);
}

int tc_otlp_log(char *json, size_t cap, const struct tc_otlp_resource *resource, const char *token,
                const char *reason, long long unix_seconds) {
    struct writer w = {json, cap, 0, 0};
    int cleared = !strncmp(reason, "stuck-cleared:", 14);
    put(&w, "{\"resourceLogs\":[{");
    put_resource(&w, resource);
    put(&w, ",\"scopeLogs\":[{\"scope\":{\"name\":\"timecapsulesmb\"},\"logRecords\":[{\"timeUnixNano\":"
            "\"%lld000000000\",\"observedTimeUnixNano\":\"%lld000000000\",\"severityNumber\":%d,\"severityText\":"
            "\"%s\",\"body\":{\"stringValue\":",
        unix_seconds, unix_seconds, cleared ? SEVERITY_INFO : SEVERITY_WARN, cleared ? "INFO" : "WARN");
    put_reason(&w, reason);
    put(&w, "},\"attributes\":[");
    put_attribute(&w, "", "timecapsule.report.id", token);
    put(&w, "]}]}]}]}");
    return finish(&w);
}
