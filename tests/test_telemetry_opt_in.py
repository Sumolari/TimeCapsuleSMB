"""Telemetry is off until the installer names a collector, and there is no
default one: an upstream merge must not bring one back."""
from __future__ import annotations

import re
from pathlib import Path
from unittest import mock

import pytest

from tests.native.build import compile_service
from timecapsulesmb.cli import configure, deploy
from timecapsulesmb.core.config import AppConfig, DEFAULTS, validate_otlp_endpoint
from timecapsulesmb.services.configure import build_managed_config_env_values
from timecapsulesmb.services.deploy import render_flash_runtime_config, telemetry_notice
from timecapsulesmb.telemetry import TelemetryClient


ROOT = Path(__file__).resolve().parent.parent
TELEMETRY_HOST = "timecapsulesmb.jamesyc.com"
SOURCE_SUFFIXES = {".c", ".h", ".py", ".sh", ".patch", ".sources", ".json", ".toml"}
COLLECTOR = "http://192.0.2.10:4318"


def flash_config(values=None, **settings):
    return render_flash_runtime_config(AppConfig.from_values(values or {}), None, payload={}, **settings)


@pytest.mark.parametrize("folder", ["build", "src"])
def test_the_source_does_not_name_the_original_telemetry_server(folder):
    named = [
        str(path.relative_to(ROOT))
        for path in (ROOT / folder).rglob("*")
        if path.suffix in SOURCE_SUFFIXES and path.is_file() and TELEMETRY_HOST in path.read_text(errors="replace")
    ]
    assert named == []


def test_the_production_service_holds_no_web_address(tmp_path):
    binary = compile_service(tmp_path / "service", flags=["-UTC_NATIVE_TEST"])
    assert re.findall(rb"https?://[A-Za-z0-9\[]+", binary.read_bytes()) == []


def test_the_default_is_off():
    assert DEFAULTS["TC_OTLP_ENDPOINT"] == ""
    assert "OTLP" not in flash_config()


def test_the_installer_turns_it_on_and_off():
    saved = {"TC_OTLP_ENDPOINT": COLLECTOR, "TC_CONFIGURE_ID": "random-id"}
    assert f"OTLP_ENDPOINT={COLLECTOR}\nOTLP_INSTANCE_ID=random-id\n" in flash_config(saved)
    assert "OTLP_ENDPOINT=http://other:4318\n" in flash_config(saved, otlp_endpoint="http://other:4318")
    assert "OTLP" not in flash_config(saved, otlp_endpoint="")


def test_configure_keeps_replaces_and_clears_the_saved_address():
    saved = {"TC_OTLP_ENDPOINT": COLLECTOR}
    assert build_managed_config_env_values({})["TC_OTLP_ENDPOINT"] == ""
    assert build_managed_config_env_values(saved)["TC_OTLP_ENDPOINT"] == COLLECTOR
    assert build_managed_config_env_values({}, otlp_endpoint=COLLECTOR)["TC_OTLP_ENDPOINT"] == COLLECTOR
    assert build_managed_config_env_values(saved, otlp_endpoint="")["TC_OTLP_ENDPOINT"] == ""


@pytest.mark.parametrize("value", ["", COLLECTOR, "http://otel.home.arpa", "http://[fd00::1]:4318/base"])
def test_valid_addresses(value):
    assert validate_otlp_endpoint(value, "X") is None


@pytest.mark.parametrize("value", [
    "192.0.2.10:4318", "https://192.0.2.10:4318", "http://", "http://:4318", "http://host:99999", "http://host:0",
    "http://user@host", "http://host/?a=b", "http://host/#x", "http://ho st", "http://host\nX", "http://[::1",
    "http://" + "a" * 200,
])
def test_invalid_addresses_are_refused(value):
    assert validate_otlp_endpoint(value, "X")
    with pytest.raises(ValueError):
        flash_config(otlp_endpoint=value)


@pytest.mark.parametrize("command", [configure, deploy])
@pytest.mark.parametrize("arguments", [["--otlp-endpoint", "https://host"], ["--otlp-endpoint", ""], ["--otlp-endpoint"],
                                       ["--otlp-endpoint", COLLECTOR, "--no-otlp"]])
def test_the_commands_refuse_a_bad_choice(command, arguments, capsys):
    with pytest.raises(SystemExit) as stopped:
        command.main(arguments)
    assert stopped.value.code == 2
    assert "--otlp-endpoint" in capsys.readouterr().err


def test_deploy_says_what_leaves_the_device():
    assert "off" in telemetry_notice("")
    assert COLLECTOR in telemetry_notice(COLLECTOR) and "without encryption" in telemetry_notice(COLLECTOR)


def test_the_mac_client_discards_events_without_a_request():
    with mock.patch("socket.socket", side_effect=AssertionError("telemetry must not open a socket")):
        client = TelemetryClient.from_config(AppConfig.from_values({}))
        client.emit("deploy_started", operation="deploy")
        client.emit("deploy_finished", synchronous=True, result="success")
