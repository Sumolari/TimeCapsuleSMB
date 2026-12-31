#include "health.h"
#include "telemetry.h"
#include "errclass.h"
#include "../common/acp.h"
#include "../service/proctable.h"
#if defined(__NetBSD__) && !defined(TC_NATIVE_TEST)
#include <sys/param.h>
#include <sys/sysctl.h>
#include <uvm/uvm_extern.h>
#include <stddef.h>

static void read_kernel(struct tc_health *out) {
    struct uvmexp_sysctl memory;
    int name[6] = {CTL_KERN, KERN_MAXPROC}, value;
    size_t length = sizeof(value);
    if (!sysctl(name, 2, &value, &length, NULL, 0) && length == sizeof(value)) out->max_processes = value;
    /* With no buffer the kernel answers with the length it would copy: every
     * open file plus KERN_FILESLOP spare entries. NetBSD 4 counts a file only
     * while the requested element count is above zero. */
    name[0] = CTL_KERN; name[1] = KERN_FILE2; name[2] = KERN_FILE_BYFILE;
    name[3] = 0; name[4] = (int)sizeof(struct kinfo_file); name[5] = INT_MAX;
    length = 0;
    if (!sysctl(name, 6, NULL, &length, NULL, 0) && length / sizeof(struct kinfo_file) >= KERN_FILESLOP)
        out->open_files = (long long)(length / sizeof(struct kinfo_file)) - KERN_FILESLOP;
    memset(&memory, 0, sizeof(memory));
    name[0] = CTL_VM; name[1] = VM_UVMEXP2;
    length = sizeof(memory);
    if (!sysctl(name, 2, &memory, &length, NULL, 0) &&
        length >= offsetof(struct uvmexp_sysctl, free) + sizeof(memory.free))
        out->free_bytes = (long long)memory.free * memory.pagesize;
}
#elif defined(TC_NATIVE_TEST)
/* Host tests: TC_TEST_HEALTH holds "MAX_PROCESSES OPEN_FILES FREE_BYTES". */
static void read_kernel(struct tc_health *out) {
    const char *text = getenv("TC_TEST_HEALTH");
    if (text) (void)sscanf(text, "%lld %lld %lld", &out->max_processes, &out->open_files, &out->free_bytes);
}
#else
static void read_kernel(struct tc_health *out) { (void)out; }
#endif

void tc_health_read(struct tc_health *out) {
    static struct tc_proctable table; /* large: kept off the stack */
    long long now = acp_monotonic_ms(); /* counts from boot */
    int i;
    out->uptime_seconds = now < 0 ? -1 : now / 1000;
    out->free_bytes = out->open_files = out->max_processes = -1;
    out->processes = tc_proctable_read(&table) ? -1 : (long long)table.count;
    for (i = 0; i < TC_SERVICES; i++) out->answer[i] = TC_ANSWER_UNKNOWN;
    read_kernel(out);
}

/* 1 ready, 0 deadline or stop, -1 error. */
static int wait_ready(int fd, int writing, long long until) {
    while (!telemetry_stop) {
        long long left = acp_ms_left(until);
        struct timeval timeout;
        fd_set set;
        int ready;
        if (left <= 0) return 0;
        if (left > 1000) left = 1000; /* look at the stop flag each second */
        FD_ZERO(&set);
        FD_SET(fd, &set);
        timeout.tv_sec = (time_t)(left / 1000);
        timeout.tv_usec = (suseconds_t)(left % 1000) * 1000;
        ready = select(fd + 1, writing ? NULL : &set, writing ? &set : NULL, NULL, &timeout);
        if (ready > 0) return 1;
        if (ready < 0 && errno != EINTR) return -1;
    }
    return 0;
}

/* The 4-byte session header (length 108), the 64-byte SMB2 header (command
 * 0, one credit), and the request offering 2.0.2, 2.1, 3.0 and 3.0.2, so
 * smbd answers whatever its "min protocol" is. */
static const unsigned char smb2_negotiate[112] = {
    0x00, 0x00, 0x00, 0x6c,
    0xfe, 'S', 'M', 'B', 0x40, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x24, 0x00, 0x04, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    't', 'c', 's', 'm', 'b', '-', 'h', 'e', 'a', 'l', 't', 'h', 'p', 'r', 'o', 'b',
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x02, 0x02, 0x10, 0x02, 0x00, 0x03, 0x02, 0x03,
};

/* The first bytes of the answer: "SSH-", or an SMB2 reply after its 4-byte
 * session header. Reading them is what tells a server that works from one
 * that never accepts: the kernel completes the handshake for both. */
static int read_answer(int fd, int smb, long long until) {
    char reply[8];
    size_t want = smb ? sizeof(reply) : 4, got = 0;
    while (got < want) {
        ssize_t n;
        if (wait_ready(fd, 0, until) != 1) return 0;
        n = recv(fd, reply + got, want - got, 0);
        if (n < 0 && (errno == EINTR || errno == EAGAIN)) continue;
        if (n <= 0) return 0;
        got += (size_t)n;
    }
    return smb ? !memcmp(reply + 4, "\xfeSMB", 4) : !memcmp(reply, "SSH-", 4);
}

/* Ends the connection so that neither side resets it. The line is not an SSH
 * identification on purpose: sshd closes on it before it forks a second
 * child. */
static void drain(int fd, int smb, long long until) {
    static const char line[] = "TimeCapsuleSMB health probe\r\n";
    char scratch[512];
    if (!smb) (void)send(fd, line, sizeof(line) - 1, 0);
    (void)shutdown(fd, SHUT_WR);
    while (wait_ready(fd, 0, until) == 1) {
        ssize_t n = recv(fd, scratch, sizeof(scratch), 0);
        if (n == 0 || (n < 0 && errno != EINTR && errno != EAGAIN)) return;
    }
}

/* The errno of a connect finished by until; ETIMEDOUT when none did. */
static int connect_error(int fd, const struct sockaddr *address, socklen_t size, long long until) {
    int error = 0;
    socklen_t length = sizeof(error);
    if (!connect(fd, address, size)) return 0;
    if (errno != EINPROGRESS) return errno;
    if (wait_ready(fd, 1, until) != 1) return ETIMEDOUT;
    return getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) ? errno : error;
}

static enum tc_answer ask(int family, unsigned port, int smb) {
    struct sockaddr_storage address;
    socklen_t size;
    enum tc_errno_class class;
    enum tc_answer answer = TC_ANSWER_DOWN;
    long long until = acp_monotonic_ms() + TC_HEALTH_PROBE_MS;
    int fd = tc_socket_open(family, SOCK_STREAM, &class), error;
    if (fd < 0) return TC_ANSWER_UNKNOWN;
    memset(&address, 0, sizeof(address));
    if (family == AF_INET) {
        struct sockaddr_in *v4 = (struct sockaddr_in *)&address;
        v4->sin_family = AF_INET;
        v4->sin_port = htons((unsigned short)port);
        v4->sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        size = sizeof(*v4);
    } else {
        struct sockaddr_in6 *v6 = (struct sockaddr_in6 *)&address;
        v6->sin6_family = AF_INET6;
        v6->sin6_port = htons((unsigned short)port);
        v6->sin6_addr = in6addr_loopback;
        size = sizeof(*v6);
    }
    error = connect_error(fd, (struct sockaddr *)&address, size, until);
    if (error == EADDRNOTAVAIL || error == ENETUNREACH || (error && tc_errno_class(TC_OP_IO, error) == TC_ERR_RESOURCE))
        answer = TC_ANSWER_UNKNOWN;
    else if (!error && (!smb || send(fd, smb2_negotiate, sizeof(smb2_negotiate), 0) == (ssize_t)sizeof(smb2_negotiate)) &&
             read_answer(fd, smb, until)) {
        answer = TC_ANSWER_UP;
        drain(fd, smb, until);
    }
    close(fd);
    return telemetry_stop && answer != TC_ANSWER_UP ? TC_ANSWER_UNKNOWN : answer;
}

void tc_health_probe(struct tc_health *health, enum tc_service service) {
    static const struct { int family; unsigned port; int smb; } targets[TC_SERVICES] = {
        {AF_INET, TC_HEALTH_SMB_PORT, 1}, {AF_INET6, TC_HEALTH_SMB_PORT, 1}, {AF_INET, TC_HEALTH_SSH_PORT, 0},
    };
    if (health->processes < 0 || health->max_processes < 0 ||
        health->processes + TC_HEALTH_PROC_MARGIN >= health->max_processes)
        return;
    health->answer[service] = ask(targets[service].family, targets[service].port, targets[service].smb);
}
