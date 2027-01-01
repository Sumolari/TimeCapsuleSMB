#!/usr/bin/env python3
"""Build the device programs in a NetBSD virtual machine on this computer.

    tc-vm build                                 the service, for all lanes
    tc-vm build service --lane netbsd4le        one lane
    tc-vm build rsync samba4x --lane netbsd4le  other programs
    tc-vm up | down | status                    control the virtual machine
    tc-vm ssh [command]                         run a command in it, as root

The first build of a lane creates what is missing: the virtual machine, its
packages and the lane's NetBSD toolchain. See build/vm/README.md.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import gzip
import hashlib
import io
import json
import os
import platform
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = Path("src/timecapsulesmb/assets/artifact-manifest.json")
GUEST_SOURCE = "/root/tc-src"
GUEST_PATH = "/usr/pkg/bin:/usr/pkg/sbin:/sbin:/usr/sbin:/bin:/usr/bin"
GUEST_PACKAGES = (
    "gcc7", "python27", "python312", "bison", "flex", "p5-Parse-Yapp", "ccache", "gmake", "git-base",
    "curl", "perl", "rsync", "heimdal", "pkgconf", "ncurses", "mozilla-rootcerts",
)
DISK_SIZE = 20 * 1024**3
MINIMUM_ROOT_KILOBYTES = 15 * 1024**2


class VmError(Exception):
    pass


@dataclass(frozen=True)
class Image:
    url: str
    sha512: str  # Of the uncompressed image.
    package_arch: str


IMAGES = {
    "aarch64": Image(
        "https://cdn.netbsd.org/pub/NetBSD/NetBSD-11.0/evbarm-aarch64/binary/gzimg/arm64mbr.img.gz",
        "ce7f952173412779ed3d990c9de69e36f8440e2a6849cace8c6cd3894c894b1a"
        "48c138b5faf0d500b263f6e7ef3b962dbe52ba7f350575b3acef64fc3fd827f7",
        "aarch64",
    ),
    "x86_64": Image(
        "https://cdn.netbsd.org/pub/NetBSD/images/11.0/NetBSD-11.0-amd64-live.img.gz",
        "a7aef57bd940bfd1e6d6fd34ba7b6f7459b8ed2084fe219314d345d07eb76a4a"
        "c0776b013b34e972c76f431039bf66485bfb94e6260f3ff6d66a811e4c0df55b",
        "x86_64",
    ),
}


@dataclass(frozen=True)
class Lane:
    """One device family. The guest paths are the defaults of build/env.sh."""
    sdk: str
    stage: str
    bin_suffix: str


LANES = {
    "netbsd7": Lane("/root/tc-earmv4-netbsd7", "/root/tc-netbsd7", ""),
    "netbsd4le": Lane("/root/tc-earmv4-netbsd4", "/root/tc-netbsd4le", "-netbsd4le"),
    "netbsd4be": Lane("/root/tc-armeb-netbsd4", "/root/tc-netbsd4be", "-netbsd4be"),
}


@dataclass(frozen=True)
class Output:
    staged: str
    folder: str
    name: str

    def installed(self, lane: str) -> Path:
        return Path("bin") / (self.folder + LANES[lane].bin_suffix) / self.name


# Named as the targets of build/Makefile.
COMPONENTS = {
    "service": (Output("service.stripped", "service", "service"),),
    "rsync": (Output("rsync.stripped", "rsync", "rsync"),),
    "samba4x": (
        Output("sbin/smbd.stripped", "samba4", "smbd"),
        Output("bin/tc_xattr_hfs_migrate.stripped", "xattr-migrate", "xattr-hfs-migrate"),
    ),
}


def sdk_stamps(components: list[str], lanes: list[str]) -> list[tuple[str, str]]:
    """The (lane, bootstrap phase) pairs the builds need. Nettle's assembly
    needs the netbsd7 assembler in every Samba lane (build/_samba4x.sh)."""
    stamps = [("netbsd7", "tools")] if "samba4x" in components else []
    stamps += [(lane, phase) for lane in lanes for phase in ("tools", "distribution")]
    return list(dict.fromkeys(stamps))


def say(text: str) -> None:
    print(f"==> {text}", flush=True)


def host_arch() -> str:
    machine = os.environ.get("TC_VM_ARCH") or platform.machine()
    return {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)


def state_dir() -> Path:
    if configured := os.environ.get("TC_VM_DIR"):
        return Path(configured).expanduser().resolve()
    data = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(data).expanduser() / "timecapsulesmb" / "build-vm"


def accelerator(arch: str) -> str:
    native = {"arm64": "aarch64", "amd64": "x86_64"}.get(platform.machine(), platform.machine())
    if arch == native:
        if sys.platform == "darwin":
            return "hvf"
        if os.access("/dev/kvm", os.R_OK | os.W_OK):
            return "kvm"
    return "tcg"


def qemu_command(arch: str, disk: Path, port: int, serial: str) -> list[str]:
    accel = accelerator(arch)
    machine = {"aarch64": "virt", "x86_64": "q35,graphics=off"}[arch]
    if arch == "aarch64" and accel == "kvm":
        machine += ",gic-version=host"
    command = [
        f"qemu-system-{arch}", "-M", machine, "-accel", accel, "-cpu", "max" if accel == "tcg" else "host",
        "-smp", str(min(4, os.cpu_count() or 1)), "-m", "4096",
        "-drive", f"if=none,id=hd,file={str(disk).replace(',', ',,')},format=raw,discard=unmap",
        "-device", "virtio-blk-pci,drive=hd",
        # Downloads in the guest hang when QEMU offers IPv6 without a route.
        "-netdev", f"user,id=net,ipv6=off,hostfwd=tcp:127.0.0.1:{port}-:22",
        "-device", "virtio-net-pci,netdev=net", "-device", "virtio-rng-pci",
        "-display", "none", "-vga", "none", "-monitor", "none", "-serial", serial,
    ]
    if arch == "aarch64":
        command += ["-bios", "edk2-aarch64-code.fd"]
    return command


class Console:
    """The guest's serial console, for the first boot, before SSH works."""

    def __init__(self, process: subprocess.Popen, log: Path) -> None:
        assert process.stdin and process.stdout
        self.stdin, self.stdout, self.pending = process.stdin, process.stdout, b""
        self.log = log.open("wb")
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.stdout, selectors.EVENT_READ)

    def expect(self, pattern: bytes, timeout: float) -> re.Match[bytes]:
        deadline = time.monotonic() + timeout
        while not (match := re.search(pattern, self.pending)):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise VmError(f"the console did not show {pattern!r} in {timeout:.0f} s; see {self.log.name}")
            if self.selector.select(remaining):
                data = os.read(self.stdout.fileno(), 65536)
                if not data:
                    raise VmError(f"QEMU stopped during the first boot; see {self.log.name}")
                self.log.write(data)
                self.log.flush()
                self.pending += data
        self.pending = self.pending[match.end():]
        return match

    def send(self, text: str) -> None:
        self.stdin.write(text.encode())
        self.stdin.flush()

    def run(self, command: str, timeout: float = 120) -> None:
        # The quotes keep the echo of the typed line from matching.
        self.send(f"{command}; echo 'TC'\"_RC=$?\"\r")
        if self.expect(rb"TC_RC=(\d+)", timeout)[1] != b"0":
            raise VmError(f"first-boot step failed: {command}; see {self.log.name}")
        # The console can lose what is typed before the prompt.
        self.expect(rb"# ", timeout)


def first_boot_commands(public_key: str) -> list[str]:
    return [
        "umask 077; mkdir -p /root/.ssh",
        f"echo {shlex.quote(public_key)} > /root/.ssh/authorized_keys",
        "echo PasswordAuthentication no > /tmp/sshd",
        "echo KbdInteractiveAuthentication no >> /tmp/sshd",
        "echo PermitRootLogin prohibit-password >> /tmp/sshd",
        "cat /etc/ssh/sshd_config >> /tmp/sshd",
        "cat /tmp/sshd > /etc/ssh/sshd_config",
        "test ! -f /boot.cfg || echo consdev=com0 >> /boot.cfg",
    ]


class Vm:
    def __init__(self, directory: Path, arch: str, port: int) -> None:
        if arch not in IMAGES:
            raise VmError(f"no NetBSD image for {arch}; use one of {', '.join(IMAGES)}")
        self.directory, self.arch, self.port = directory, arch, port
        self.disk = directory / "disk.img"
        self.key = directory / "key"
        self.pidfile = directory / "vm.pid"

    def pid(self) -> int | None:
        try:
            pid = int(self.pidfile.read_text())
        except (FileNotFoundError, ValueError):
            return None
        command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
        return pid if "qemu-system-" in command else None

    def ssh_command(self, command: str | None) -> list[str]:
        # No user configuration: this SSH can refuse options of the system's.
        options = {
            "IdentitiesOnly": "yes", "UserKnownHostsFile": f'"{self.directory / "known_hosts"}"',
            "StrictHostKeyChecking": "accept-new", "LogLevel": "ERROR", "ConnectTimeout": "10",
            "ServerAliveInterval": "30", "ServerAliveCountMax": "10",
        }
        argv = ["ssh", "-F", "/dev/null", "-i", str(self.key), "-p", str(self.port)]
        for name, value in options.items():
            argv += ["-o", f"{name}={value}"]
        argv.append("root@127.0.0.1")
        return argv if command is None else [*argv, f"export PATH={GUEST_PATH}; {command}"]

    def run(self, command: str, *, data: bytes = b"") -> bytes:
        done = subprocess.run(self.ssh_command(command), input=data, stdout=subprocess.PIPE)
        if done.returncode:
            raise VmError(f"the command failed in the virtual machine ({done.returncode}): {command}")
        return done.stdout

    def succeeds(self, command: str) -> bool:
        done = subprocess.run(self.ssh_command(command), stdin=subprocess.DEVNULL, capture_output=True)
        if done.returncode == 255:
            raise VmError(f"SSH to the virtual machine failed: {done.stderr.decode(errors='replace').strip()}")
        return done.returncode == 0

    def up(self) -> None:
        if not self.disk.exists():
            self.create()
        if self.pid() is None:
            self.start()
        self.wait_for_ssh()

    def start(self) -> None:
        if accelerator(self.arch) == "tcg":
            say("no hardware virtualization: the virtual machine will be very slow")
        say(f"starting the virtual machine in {self.directory}")
        log = self.directory / "qemu-run.log"
        command = qemu_command(self.arch, self.disk, self.port,
                               f"file:{self.directory / 'console.log'}")
        with log.open("wb") as output:
            process = subprocess.Popen([*command, "-pidfile", str(self.pidfile)], stdin=subprocess.DEVNULL,
                                       stdout=output, stderr=output, start_new_session=True)
        time.sleep(1)
        if process.poll() is not None:
            raise VmError(f"QEMU did not start: {log.read_text(errors='replace').strip()}")

    def wait_for_ssh(self) -> None:
        deadline = time.monotonic() + (1800 if accelerator(self.arch) == "tcg" else 300)
        while time.monotonic() < deadline:
            done = subprocess.run(self.ssh_command("true"), stdin=subprocess.DEVNULL, capture_output=True)
            if done.returncode == 0:
                return
            if self.pid() is None:
                raise VmError(f"the virtual machine stopped; see {self.directory / 'console.log'}")
            time.sleep(3)
        raise VmError(f"the virtual machine does not answer SSH on port {self.port}: "
                      + done.stderr.decode(errors="replace").strip())

    def down(self) -> None:
        pid = self.pid()
        if pid is None:
            say("the virtual machine is not running")
            return
        say("stopping the virtual machine")
        subprocess.run(self.ssh_command("/sbin/shutdown -p now"), stdin=subprocess.DEVNULL, capture_output=True)
        deadline = time.monotonic() + 120
        while self.pid() == pid:
            if time.monotonic() > deadline:
                raise VmError(f"the virtual machine did not stop; its process is {pid}")
            time.sleep(1)

    def create(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        unfinished = self.directory / "disk.img.new"
        self.download_image(unfinished)
        if not self.key.exists():
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "tc-vm", "-f", str(self.key)],
                           check=True)
        say("first boot: setting up SSH")
        self.first_boot(unfinished)
        (self.directory / "known_hosts").unlink(missing_ok=True)
        unfinished.rename(self.disk)

    def download_image(self, disk: Path) -> None:
        image = IMAGES[self.arch]
        archive = self.directory / "image.gz"
        say(f"downloading {image.url}")
        progress = "--progress-bar" if sys.stderr.isatty() else "-sS"
        subprocess.run(["curl", "-fL", "--retry", "3", progress, "-o", str(archive), image.url], check=True)
        digest = hashlib.sha512()
        with gzip.open(archive) as source, disk.open("wb") as target:
            while block := source.read(1024**2):
                digest.update(block)
                target.write(block)
            target.truncate(DISK_SIZE)
        archive.unlink()
        if digest.hexdigest() != image.sha512:
            disk.unlink()
            raise VmError(f"the checksum of {image.url} is not the expected one")

    def first_boot(self, disk: Path) -> None:
        slow = 10 if accelerator(self.arch) == "tcg" else 1
        process = subprocess.Popen(qemu_command(self.arch, disk, self.port, "stdio"), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            console = Console(process, self.directory / "first-boot.log")
            # NetBSD enlarges its disk and restarts before the first login. On
            # x86_64 each start uses the VGA console unless the boot loader
            # names the serial port.
            while console.expect(rb"login: |Choose an option", 300 * slow)[0] != b"login: ":
                console.send("3")
                console.expect(rb"> ", 30 * slow)
                console.send("consdev com0\r")
                console.expect(rb"> ", 30 * slow)
                console.send("boot\r")
            console.send("root\r")
            console.expect(rb"# ", 60 * slow)
            console.send("exec /bin/sh\r")
            console.expect(rb"# ", 60 * slow)
            for command in first_boot_commands(self.key.with_suffix(".pub").read_text().strip()):
                console.run(command, 120 * slow)
            console.send("/sbin/shutdown -p now\r")
            process.wait(120 * slow)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def install_packages(self) -> None:
        missing = [name for name in GUEST_PACKAGES if not self.succeeds(f"pkg_info -q -e {name}")]
        if not missing:
            return
        kilobytes = int(self.run("df -k / | tail -1 | awk '{print $2}'"))
        if kilobytes < MINIMUM_ROOT_KILOBYTES:
            raise VmError(f"the virtual machine's disk did not grow: {kilobytes} KB")
        say(f"installing packages: {' '.join(missing)}")
        url = f"https://cdn.netbsd.org/pub/pkgsrc/packages/NetBSD/{IMAGES[self.arch].package_arch}/11.0/All"
        self.run(f"pkg_info -q -e pkgin || PKG_PATH={url} pkg_add pkgin")
        self.run(f"echo {url} > /usr/pkg/etc/pkgin/repositories.conf")
        self.run(f"pkgin -4 -y update && pkgin -4 -y install {' '.join(missing)}")

    def send_source(self, root: Path) -> None:
        say("copying build/ to the virtual machine")
        self.run(f"rm -rf {GUEST_SOURCE} && mkdir {GUEST_SOURCE} && tar -C {GUEST_SOURCE} -xf -",
                 data=source_archive(root))

    def make(self, target: str, sdk: str) -> None:
        say(f"make {target}")
        started = time.monotonic()
        done = subprocess.run(self.ssh_command(f"cd {GUEST_SOURCE}/build && make {target}"),
                              stdin=subprocess.DEVNULL)
        if done.returncode:
            sys.stdout.buffer.write(self.run(f"for log in $(ls -t {sdk}/*.log | head -1); do echo $log; "
                                             "tail -n 40 $log; done"))
            sys.stdout.flush()
            raise VmError(f"make {target} failed in the virtual machine")
        say(f"make {target} finished in {time.monotonic() - started:.0f} s")

    def prepare_sdks(self, stamps: list[tuple[str, str]]) -> None:
        for lane, phase in stamps:
            sdk = LANES[lane].sdk
            if self.succeeds(f"test -f {sdk}/stamps/{phase}.ok"):
                continue
            if phase == "tools":
                self.make(f"sdk-download-{lane}", sdk)
            self.make(f"sdk-bootstrap-{phase}-{lane}", sdk)


def source_archive(root: Path) -> bytes:
    """The files of build/ that Git tracks or does not ignore, so that no
    private settings (build/.env) leave this computer's checkout."""
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others",
                             "--exclude-standard", "--", "build"], capture_output=True, check=True).stdout
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as archive:
        for name in sorted({os.fsdecode(item) for item in listed.split(b"\0") if item}):
            if (root / name).exists():
                member = archive.gettarinfo(str(root / name), name)
                member.uid = member.gid = 0
                member.uname = member.gname = ""
                if member.isfile():
                    with (root / name).open("rb") as source:
                        archive.addfile(member, source)
                else:
                    archive.addfile(member)
    return buffer.getvalue()


def install_outputs(root: Path, outputs: dict[Path, bytes]) -> list[Path]:
    """Write the programs to bin/ and their checksums to the manifest. Returns
    the programs that changed."""
    manifest = json.loads((root / MANIFEST).read_text())
    entries = {Path(entry["path"]): entry for entry in manifest["artifacts"].values()}
    changed = []
    for path, program in outputs.items():
        digest = hashlib.sha256(program).hexdigest()
        if entries[path]["sha256"] != digest or (root / path).read_bytes() != program:
            (root / path).write_bytes(program)
            entries[path]["sha256"] = digest
            changed.append(path)
    if changed:
        (root / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
    return changed


@contextlib.contextmanager
def exclusive(directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise VmError(f"a different tc-vm uses {directory}") from None
        yield


def build(vm: Vm, root: Path, components: list[str], lanes: list[str], out: Path | None) -> None:
    vm.up()
    vm.install_packages()
    vm.send_source(root)
    vm.prepare_sdks(sdk_stamps(components, lanes))
    outputs = {}
    for component in components:
        for lane in lanes:
            vm.make(f"{component}-{lane}", LANES[lane].sdk)
            for output in COMPONENTS[component]:
                program = vm.run(f"cat {LANES[lane].stage}/{output.staged}")
                if not program.startswith(b"\x7fELF"):
                    raise VmError(f"{output.staged} of {lane} is not a program")
                outputs[output.installed(lane)] = program
    if out:
        for path, program in outputs.items():
            (out / path).parent.mkdir(parents=True, exist_ok=True)
            (out / path).write_bytes(program)
            print(f"{hashlib.sha256(program).hexdigest()}  {out / path}")
        return
    changed = install_outputs(root, outputs)
    for path in outputs:
        say(f"{path}: {'updated' if path in changed else 'not changed'}")
    if changed:
        say("check the programs: .venv/bin/pytest tests/test_artifacts.py tests/test_artifact_resolver.py")


def parse_arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="tc-vm", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("up", help="create the virtual machine if necessary, and start it")
    commands.add_parser("down", help="stop the virtual machine")
    commands.add_parser("status", help="show where the virtual machine is, and if it runs")
    ssh = commands.add_parser("ssh", help="open a shell, or run a command, in the virtual machine")
    ssh.add_argument("arguments", nargs=argparse.REMAINDER)
    builder = commands.add_parser("build", help="build programs and install them in bin/")
    builder.add_argument("components", nargs="*", metavar="program",
                         help=f"{', '.join(COMPONENTS)} (default: service)")
    builder.add_argument("--lane", action="append", choices=LANES, help="default: all lanes")
    builder.add_argument("--out", type=Path, help="write the programs here and do not change the repository")
    args = parser.parse_args(argv)
    if args.command == "build":
        if unknown := set(args.components) - set(COMPONENTS):
            parser.error(f"unknown program: {', '.join(sorted(unknown))}")
        args.components = list(dict.fromkeys(args.components)) or ["service"]
        args.lane = list(dict.fromkeys(args.lane or LANES))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_arguments(argv)
    # A terminated tc-vm must still stop the QEMU of a first boot.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        vm = Vm(state_dir(), host_arch(), int(os.environ.get("TC_VM_PORT") or 2222))
        if args.command == "status":
            state = "running" if vm.pid() else "stopped" if vm.disk.exists() else "not created"
            print(f"{state}: {vm.directory} (NetBSD {vm.arch}, {accelerator(vm.arch)}, SSH port {vm.port})")
            return 0
        if args.command == "ssh":
            if vm.pid() is None:
                raise VmError("the virtual machine is not running; use tc-vm up")
            return subprocess.run(vm.ssh_command(" ".join(args.arguments) or None)).returncode
        with exclusive(vm.directory):
            if args.command == "down":
                vm.down()
            elif args.command == "up":
                vm.up()
            else:
                build(vm, ROOT, args.components, args.lane, args.out)
    except VmError as error:
        print(f"tc-vm: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        print(f"tc-vm: {shlex.join(map(str, error.cmd))} failed ({error.returncode})", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    # shutil.which gives a clear message where subprocess gives a traceback.
    if missing := [tool for tool in ("curl", "git", "ssh", "ssh-keygen") if not shutil.which(tool)]:
        sys.exit(f"tc-vm: missing {', '.join(missing)}; enter the Nix shell first (build/vm/README.md)")
    sys.exit(main())
