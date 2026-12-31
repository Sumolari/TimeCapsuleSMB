#include "telemetry.h"
#include "health.h"
#include "otlp.h"
#include "../common/acp.h"
#include "../common/linechan.h"
#include "../common/parent.h"

#ifndef TC_TELEMETRY_METRICS_SECONDS
#define TC_TELEMETRY_METRICS_SECONDS 60
#endif
/* Wait at start: smbd and name lookup are often not ready before this. */
#ifndef TC_TELEMETRY_HOLD_SECONDS
#define TC_TELEMETRY_HOLD_SECONDS 60
#endif
#ifndef TC_TELEMETRY_SMB_SECONDS
#define TC_TELEMETRY_SMB_SECONDS 300
#endif
/* sshd writes a line to the RAM disk for each probe, so it is asked rarely. */
#ifndef TC_TELEMETRY_SSH_SECONDS
#define TC_TELEMETRY_SSH_SECONDS 5400
#endif
/* The wait after a failed export: doubled for each one in a row. */
#ifndef TC_TELEMETRY_RETRY_SECONDS
#define TC_TELEMETRY_RETRY_SECONDS 60
#endif
#define TC_TELEMETRY_RETRY_MAX_SECONDS 900
/* A wall clock before 2024-01-01 is one that NTP has not set yet. */
#define TC_CLOCK_SET_AFTER 1704067200LL

volatile sig_atomic_t telemetry_stop = 0;

/* The manager hands one report at a time (linechan.h). It is held until it is
 * delivered or refused for good, and only then answered. */
struct report {
    char token[TC_REPORT_TOKEN_LEN + 1]; /* empty: none held */
    char reason[TC_REPORT_REASON_MAX + 1];
    long long received;
};
struct daemon {
    char endpoint[TC_CONFIG_VALUE_MAX];
    struct tc_otlp_resource resource;
    struct report report;
    struct tc_linebuf lines;
    int parent, parent_gone;
    unsigned failures;
    long long retry_at, metrics_at, smb_at, ssh_at;
};

static void stop(int sig) {
    (void)sig;
    telemetry_stop = 1;
}

static long long monotonic_seconds(void) {
    long long ms = acp_monotonic_ms();
    return ms < 0 ? -1 : ms / 1000;
}

/* 1 when the installer named a collector, with its settings in d. */
static int read_settings(struct daemon *d) {
    struct config_item items[] = {
        {TC_OTLP_ENDPOINT_KEY, "", 0}, {TC_OTLP_INSTANCE_KEY, "", 0}, {TC_RELEASE_TAG_KEY, "", 0}};
    size_t length;
    if (config_read_snapshot(TC_FLASH_CONFIG_PATH, items, sizeof(items) / sizeof(items[0]))) return 0;
    if (strncmp(items[0].value, "http://", 7)) return 0;
    memcpy(d->endpoint, items[0].value, sizeof(d->endpoint));
    for (length = strlen(d->endpoint); length && d->endpoint[length - 1] == '/';) d->endpoint[--length] = 0;
    memcpy(d->resource.instance, items[1].value, sizeof(d->resource.instance));
    memcpy(d->resource.version, items[2].value, sizeof(d->resource.version));
    if (gethostname(d->resource.host, sizeof(d->resource.host))) d->resource.host[0] = 0;
    d->resource.host[sizeof(d->resource.host) - 1] = 0;
    return 1;
}

static void read_parent(struct daemon *d, long long now) {
    char line[TC_LINE_MAX];
    int got;
    if (d->parent < 0) return;
    if (tc_linebuf_read(&d->lines, d->parent) <= 0) d->parent_gone = 1;
    while ((got = tc_linebuf_line(&d->lines, line, sizeof(line))) != 0) {
        struct report handed;
        if (got < 0 || d->report.token[0] || !tc_report_line(line, handed.token, handed.reason)) continue;
        handed.received = now;
        d->report = handed;
    }
}

/* Tells the manager that its report is done. A channel that cannot take the
 * answer stops the daemon: the manager hands the report to the next one. */
static void answer_report(struct daemon *d) {
    char line[TC_LINE_MAX];
    if (d->parent >= 0 && (!tc_delivered_format(line, sizeof(line), d->report.token) ||
                           tc_line_send(d->parent, line) != 1))
        telemetry_stop = 1;
    d->report.token[0] = 0;
}

static enum tc_outcome export(struct daemon *d, const char *path, const char *json) {
    char url[TC_CONFIG_VALUE_MAX + 16];
    enum tc_outcome outcome;
    snprintf(url, sizeof(url), "%s%s", d->endpoint, path);
    (void)telemetry_http(url, json, &outcome);
    if (outcome == TC_OUTCOME_DELIVERED) {
        d->failures = 0;
        d->retry_at = 0;
    } else if (outcome != TC_OUTCOME_CANCELLED) {
        long long wait = TC_TELEMETRY_RETRY_SECONDS;
        unsigned i;
        for (i = 0; i < d->failures && wait < TC_TELEMETRY_RETRY_MAX_SECONDS; i++) wait *= 2;
        if (wait > TC_TELEMETRY_RETRY_MAX_SECONDS) wait = TC_TELEMETRY_RETRY_MAX_SECONDS;
        if (!d->failures++)
            fprintf(stderr, "telemetry: the collector did not accept %s%s\n", path,
                    outcome == TC_OUTCOME_REJECTED ? ": it refused the request" : "; trying again later");
        d->retry_at = monotonic_seconds() + wait;
    }
    return outcome;
}

static void export_report(struct daemon *d, char *json, size_t cap, long long now, long long wall) {
    enum tc_outcome outcome = TC_OUTCOME_REJECTED;
    if (!tc_otlp_log(json, cap, &d->resource, d->report.token, d->report.reason, wall - (now - d->report.received)))
        outcome = export(d, "/v1/logs", json);
    if (outcome == TC_OUTCOME_DELIVERED || outcome == TC_OUTCOME_REJECTED) answer_report(d);
}

/* Metrics that fail are dropped: the next minute has newer ones. */
static void export_metrics(struct daemon *d, char *json, size_t cap, long long now, long long wall) {
    struct tc_health health;
    d->metrics_at = now + TC_TELEMETRY_METRICS_SECONDS;
    tc_health_read(&health);
    if (now >= d->smb_at) {
        tc_health_probe(&health, TC_SERVICE_SMB4);
        tc_health_probe(&health, TC_SERVICE_SMB6);
        d->smb_at = now + TC_TELEMETRY_SMB_SECONDS;
    }
    if (now >= d->ssh_at) {
        tc_health_probe(&health, TC_SERVICE_SSH);
        d->ssh_at = now + TC_TELEMETRY_SSH_SECONDS;
    }
    if (!telemetry_stop && !tc_otlp_metrics(json, cap, &d->resource, &health, wall))
        (void)export(d, "/v1/metrics", json);
}

static int run_daemon(struct daemon *d) {
    static char json[TC_OTLP_JSON_MAX];
    long long hold = monotonic_seconds() + TC_TELEMETRY_HOLD_SECONDS;
    d->parent = tc_parent_pipe();
#if defined(__NetBSD__)
    setproctitle("role=telemetry --daemon");
#endif
    while (!telemetry_stop) {
        long long now = monotonic_seconds(), wall = (long long)time(NULL);
        if (now < 0) return 1;
        read_parent(d, now);
        if (d->parent_gone || !read_settings(d)) return 0;
        if (now >= hold && now >= d->retry_at && wall >= TC_CLOCK_SET_AFTER) {
            if (d->report.token[0]) export_report(d, json, sizeof(json), now, wall);
            else if (now >= d->metrics_at) export_metrics(d, json, sizeof(json), now, wall);
        }
        if (!telemetry_stop) sleep(1);
    }
    return 0;
}

/* Shows the installer the exact metrics message. It sends nothing. */
static int print_metrics(struct daemon *d) {
    static char json[TC_OTLP_JSON_MAX];
    struct tc_health health;
    int service;
    (void)read_settings(d);
    tc_health_read(&health);
    for (service = 0; service < TC_SERVICES; service++) tc_health_probe(&health, (enum tc_service)service);
    if (tc_otlp_metrics(json, sizeof(json), &d->resource, &health, (long long)time(NULL))) return 1;
    puts(json);
    return 0;
}

int tc_telemetry_main(int argc, char **argv) {
    static struct daemon state;
    signal(SIGTERM, stop);
    signal(SIGINT, stop);
    signal(SIGPIPE, SIG_IGN);
    if (argc == 2 && !strcmp(argv[1], "--daemon")) return run_daemon(&state);
    if (argc == 2 && !strcmp(argv[1], "--print-metrics")) return print_metrics(&state);
    fputs("Usage: telemetry --daemon | --print-metrics\n", stderr);
    return 2;
}
