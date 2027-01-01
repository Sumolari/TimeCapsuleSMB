"""build/vm/tc_vm.py: what goes to the build VM, and what comes back."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("tc_vm", ROOT / "build/vm/tc_vm.py")
tc_vm = importlib.util.module_from_spec(SPEC)
sys.modules["tc_vm"] = tc_vm
SPEC.loader.exec_module(tc_vm)


def test_the_outputs_are_the_programs_of_the_manifest():
    listed = {Path(entry["path"]) for entry in json.loads((ROOT / tc_vm.MANIFEST).read_text())["artifacts"].values()}
    outputs = {output.installed(lane) for lane in tc_vm.LANES
               for component in tc_vm.COMPONENTS.values() for output in component}
    assert outputs == listed


def test_the_makefile_has_each_target():
    makefile = (ROOT / "build/Makefile").read_text()
    targets = [f"{component}-{lane}" for component in tc_vm.COMPONENTS for lane in tc_vm.LANES]
    targets += [f"sdk-{step}-{lane}" for step in ("download", "bootstrap-tools", "bootstrap-distribution")
                for lane in tc_vm.LANES]
    assert [target for target in targets if f"\n{target}:" not in makefile] == []


@pytest.mark.parametrize("lane,family,abi", [
    ("netbsd7", "netbsd7", "le"), ("netbsd4le", "netbsd4", "le"), ("netbsd4be", "netbsd4", "be")])
def test_the_guest_folders_are_those_of_the_build_settings(lane, family, abi):
    shown = subprocess.run(
        ["/bin/sh", "-c", 'set -eu; . "$1/env.sh"; echo "$OUT $SERVICE_STAGE"', "sh", str(ROOT / "build")],
        env={"PATH": "/usr/bin:/bin", "SDK_FAMILY": family, "NETBSD4_ABI": abi, "TC_ENV_FILE": "/nonexistent"},
        cwd=ROOT / "build", capture_output=True, text=True)
    assert shown.stdout.split() == [tc_vm.LANES[lane].sdk, tc_vm.LANES[lane].stage], shown.stderr


def test_samba_needs_the_netbsd7_assembler_but_the_service_does_not():
    assert tc_vm.sdk_stamps(["service"], ["netbsd4le"]) == [("netbsd4le", "tools"), ("netbsd4le", "distribution")]
    assert tc_vm.sdk_stamps(["samba4x"], ["netbsd4le"])[0] == ("netbsd7", "tools")
    both = tc_vm.sdk_stamps(["samba4x"], ["netbsd7"])
    assert both == [("netbsd7", "tools"), ("netbsd7", "distribution")]


def test_the_archive_has_new_files_but_no_ignored_ones(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "build").mkdir()
    (tmp_path / ".gitignore").write_text(".env\n")
    (tmp_path / "build/new.sh").write_text("#!/bin/sh\n")
    (tmp_path / "build/new.sh").chmod(0o755)
    (tmp_path / "build/.env").write_text("TC_NETBSD7_PASSWORD=secret\n")
    (tmp_path / "other.txt").write_text("not sent\n")
    with tarfile.open(fileobj=io.BytesIO(tc_vm.source_archive(tmp_path))) as archive:
        assert archive.getnames() == ["build/new.sh"]
        assert archive.getmember("build/new.sh").mode & 0o111


def checkout(tmp_path):
    path = Path("bin/service/service")
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_bytes(b"old")
    manifest = tmp_path / tc_vm.MANIFEST
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"artifacts": {"service": {
        "path": str(path), "sha256": hashlib.sha256(b"old").hexdigest()}}}, indent=2) + "\n")
    return path, manifest


def test_an_install_updates_the_program_and_its_checksum(tmp_path):
    path, manifest = checkout(tmp_path)
    assert tc_vm.install_outputs(tmp_path, {path: b"new"}) == [path]
    assert (tmp_path / path).read_bytes() == b"new"
    assert json.loads(manifest.read_text())["artifacts"]["service"]["sha256"] == hashlib.sha256(b"new").hexdigest()


def test_an_install_of_the_same_program_changes_nothing(tmp_path):
    path, manifest = checkout(tmp_path)
    before = manifest.read_text()
    assert tc_vm.install_outputs(tmp_path, {path: b"old"}) == []
    assert manifest.read_text() == before


def test_the_manifest_keeps_its_format(tmp_path):
    text = (ROOT / tc_vm.MANIFEST).read_text()
    assert json.dumps(json.loads(text), indent=2) + "\n" == text


@pytest.mark.parametrize("system,machine,guest,kvm,expected", [
    ("darwin", "arm64", "aarch64", False, "hvf"), ("darwin", "x86_64", "x86_64", False, "hvf"),
    ("linux", "x86_64", "x86_64", True, "kvm"), ("linux", "aarch64", "aarch64", True, "kvm"),
    ("linux", "x86_64", "x86_64", False, "tcg"), ("darwin", "arm64", "x86_64", False, "tcg")])
def test_virtualization_is_used_only_for_the_same_processor(monkeypatch, system, machine, guest, kvm, expected):
    monkeypatch.setattr(tc_vm.sys, "platform", system)
    monkeypatch.setattr(tc_vm.platform, "machine", lambda: machine)
    monkeypatch.setattr(tc_vm.os, "access", lambda *_: kvm)
    command = tc_vm.qemu_command(guest, Path("/vm/disk.img"), 2222, "stdio")
    assert command[command.index("-accel") + 1] == expected
    assert command[command.index("-cpu") + 1] == ("max" if expected == "tcg" else "host")
    assert "hostfwd=tcp:127.0.0.1:2222-:22" in " ".join(command)


def test_build_arguments():
    args = tc_vm.parse_arguments(["build"])
    assert (args.components, args.lane) == (["service"], list(tc_vm.LANES))
    args = tc_vm.parse_arguments(["build", "rsync", "service", "--lane", "netbsd4le"])
    assert (args.components, args.lane) == (["rsync", "service"], ["netbsd4le"])
    with pytest.raises(SystemExit):
        tc_vm.parse_arguments(["build", "smbd"])
