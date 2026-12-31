"""The telemetry role: what it sends, and that it sends nothing without the
installer's collector address."""
import http.server
import json
import os
import socket
import subprocess
import threading
import time

import pytest

from tests.native.build import compile_service

SECRETS = ("SERIAL", "aa:bb:cc:dd:ee:ff", "smbd", "secret-process")


@pytest.fixture(scope="module")
def collector():
    state = {"status": 200, "requests": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state["requests"].append((self.path, json.loads(body)))
            self.send_response(state["status"])
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


def answering(reply):
    """A loopback server that sends reply to each client. Its port."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            with client:
                client.sendall(reply)
                client.settimeout(2)
                try:
                    while client.recv(512):
                        pass
                except OSError:
                    pass

    threading.Thread(target=serve, daemon=True).start()
    return server


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    root = tmp_path_factory.mktemp("otlp")
    smb, ssh = answering(b"\0\0\0\x40\xfeSMB"), answering(b"SSH-2.0-test\r\n")
    binary = compile_service(root / "service", flags=[
        f'-DTC_FLASH_CONFIG_PATH="{root}/config"', "-DTC_TELEMETRY_HOLD_SECONDS=0",
        "-DTC_TELEMETRY_METRICS_SECONDS=1", "-DTC_TELEMETRY_RETRY_SECONDS=1", "-DTC_HEALTH_PROBE_MS=1000",
        f"-DTC_HEALTH_SMB_PORT={smb.getsockname()[1]}", f"-DTC_HEALTH_SSH_PORT={ssh.getsockname()[1]}",
    ])
    procs = root / "procs"
    procs.mkdir()
    (procs / "all").write_text("1 0 1 3 0x80 0 0 wait init\n20 1 20 3 0x80 0 0 select secret-process SERIAL\n")
    yield binary, root / "config", {**os.environ, "TC_TEST_PROCS": str(procs), "TC_TEST_HEALTH": "103 210 41943040"}
    smb.close()
    ssh.close()


@pytest.fixture
def daemon(service, collector):
    binary, config, env = service
    collector.update(status=200)
    collector["requests"].clear()
    started = []

    def start(text):
        config.write_text(text)
        ours, theirs = socket.socketpair()
        process = subprocess.Popen([str(binary), "telemetry", "--daemon"], stdin=theirs, env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        theirs.close()
        ours.settimeout(10)
        started.append((process, ours))
        return process, ours

    yield start
    for process, ours in started:
        process.kill()
        process.communicate()
        ours.close()


def wait_for(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = condition()
        if found:
            return found
        time.sleep(0.05)
    pytest.fail("timed out")


def requests_to(collector, path):
    return [body for got, body in list(collector["requests"]) if got == path]


def attributes(items):
    return {item["key"]: item["value"]["stringValue"] for item in items}


@pytest.mark.parametrize("text", ["", "OTLP_ENDPOINT=\n", "TELEMETRY=true\n", "OTLP_ENDPOINT=https://127.0.0.1:1\n",
                                 "OTLP_ENDPOINT=127.0.0.1:1\n"])
def test_without_a_usable_address_the_daemon_exits_and_sends_nothing(daemon, collector, text):
    process, _ = daemon(text)
    assert process.wait(10) == 0
    assert collector["requests"] == []


def test_removing_the_address_stops_a_running_daemon(daemon, service, collector):
    process, _ = daemon(f"OTLP_ENDPOINT={collector['url']}\n")
    wait_for(lambda: requests_to(collector, "/v1/metrics"))
    service[1].write_text("OTLP_ENDPOINT=\n")
    assert process.wait(10) == 0


def test_the_metrics_hold_only_the_documented_data(daemon, collector):
    daemon(f"TC_DEPLOY_RELEASE_TAG=v9\nOTLP_ENDPOINT={collector['url']}/\nOTLP_INSTANCE_ID=random-id\n")
    body = wait_for(lambda: requests_to(collector, "/v1/metrics"))[0]
    [resource] = body["resourceMetrics"]
    named = attributes(resource["resource"]["attributes"])
    assert named == {"service.name": "timecapsulesmb", "service.version": "v9", "service.instance.id": "random-id",
                     "host.name": socket.gethostname()}
    metrics = {metric["name"]: metric["gauge"]["dataPoints"] for metric in resource["scopeMetrics"][0]["metrics"]}
    assert set(metrics) == {"timecapsule.uptime", "timecapsule.memory.free", "timecapsule.files.open",
                            "timecapsule.processes", "timecapsule.service.up"}
    assert metrics["timecapsule.memory.free"][0]["asInt"] == "41943040"
    assert metrics["timecapsule.files.open"][0]["asInt"] == "210"
    assert metrics["timecapsule.processes"][0]["asInt"] == "2"
    assert abs(int(metrics["timecapsule.uptime"][0]["timeUnixNano"]) / 1e9 - time.time()) < 15
    up = {tuple(attributes(point["attributes"]).values()): point["asInt"] for point in metrics["timecapsule.service.up"]}
    assert up[("smb", "ipv4")] == "1" and up[("ssh", "ipv4")] == "1"
    assert not [secret for secret in SECRETS if secret in json.dumps(body)]


def test_a_service_that_does_not_answer_is_down_and_is_not_asked_again_at_once(daemon, collector):
    daemon(f"OTLP_ENDPOINT={collector['url']}\n")
    first, second = wait_for(lambda: requests_to(collector, "/v1/metrics")[:2] if
                             len(requests_to(collector, "/v1/metrics")) > 1 else None)
    assert "timecapsule.service.up" in json.dumps(first)
    assert "timecapsule.service.up" not in json.dumps(second)


def test_a_report_is_sent_as_a_log_without_its_process_name_and_answered(daemon, collector):
    _, manager = daemon(f"OTLP_ENDPOINT={collector['url']}\n")
    manager.sendall(b"report 0123456789abcdef stuck:secret-process:biowait:90\n")
    assert manager.recv(100) == b"delivered 0123456789abcdef\n"
    [body] = requests_to(collector, "/v1/logs")
    [record] = body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    assert record["body"] == {"stringValue": "stuck:biowait:90"}
    assert record["severityNumber"] == 13
    assert attributes(record["attributes"]) == {"timecapsule.report.id": "0123456789abcdef"}


def test_a_report_waits_for_a_collector_that_is_unavailable(daemon, collector):
    collector["status"] = 503
    _, manager = daemon(f"OTLP_ENDPOINT={collector['url']}\n")
    manager.sendall(b"report 0123456789abcdef payload:missing\n")
    wait_for(lambda: len(requests_to(collector, "/v1/logs")) >= 2)
    collector["status"] = 200
    assert manager.recv(100) == b"delivered 0123456789abcdef\n"


def test_a_refused_report_is_not_sent_again(daemon, collector):
    collector["status"] = 400
    _, manager = daemon(f"OTLP_ENDPOINT={collector['url']}\n")
    manager.sendall(b"report 0123456789abcdef payload:missing\n")
    assert manager.recv(100) == b"delivered 0123456789abcdef\n"
    wait_for(lambda: requests_to(collector, "/v1/metrics"))
    assert len(requests_to(collector, "/v1/logs")) == 1


def test_the_daemon_stops_with_its_manager(daemon, collector):
    process, manager = daemon(f"OTLP_ENDPOINT={collector['url']}\n")
    manager.close()
    assert process.wait(10) == 0
