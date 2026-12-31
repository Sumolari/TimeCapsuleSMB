#ifndef TC_TELEMETRY_HEALTH_H
#define TC_TELEMETRY_HEALTH_H
#include "../common/platform.h"

#ifndef TC_HEALTH_SSH_PORT
#define TC_HEALTH_SSH_PORT 22
#endif
#ifndef TC_HEALTH_SMB_PORT
#define TC_HEALTH_SMB_PORT 445
#endif
#ifndef TC_HEALTH_PROBE_MS
#define TC_HEALTH_PROBE_MS 3000
#endif
/* A probe makes the server fork one child. None runs this close to
 * kern.maxproc. */
#define TC_HEALTH_PROC_MARGIN 5

enum tc_service { TC_SERVICE_SMB4, TC_SERVICE_SMB6, TC_SERVICE_SSH, TC_SERVICES };
/* UNKNOWN: not probed, or the probe itself could not run. */
enum tc_answer { TC_ANSWER_UNKNOWN, TC_ANSWER_DOWN, TC_ANSWER_UP };

/* -1 for a value that could not be read. */
struct tc_health {
    long long uptime_seconds, free_bytes, open_files, processes, max_processes;
    enum tc_answer answer[TC_SERVICES];
};

/* Reads the kernel counters. It forks nothing, and clears every answer. */
void tc_health_read(struct tc_health *out);
/* Asks one service over loopback for a protocol answer. */
void tc_health_probe(struct tc_health *health, enum tc_service service);
#endif
