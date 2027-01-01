# Build virtual machine

`tc-vm` builds the device programs in `bin/` from the source in `build/`. It
starts NetBSD 11 in QEMU, because the NetBSD toolchains need a NetBSD computer.
It works on Macs with Apple silicon, and on Linux with ARM or Intel processors.
The Nix packages do not support Intel Macs.

## Set up

1. Install [Nix](https://nixos.org/download/) with flakes enabled.
2. Optional: install [direnv](https://direnv.net/), and run `direnv allow` in
   the repository. This adds `tc-vm` to your shell.

Without direnv, run `nix develop` first, or `nix develop -c tc-vm ...`.

On Linux, your user must have access to `/dev/kvm`. Without it, QEMU emulates
the processor, and a build is very slow.

## Use

```sh
tc-vm build                                 # the service, for all lanes
tc-vm build service --lane netbsd4le        # one lane
tc-vm build rsync samba4x --lane netbsd4le  # other programs
tc-vm build service --out /tmp/programs     # do not change bin/
tc-vm status
tc-vm ssh                                   # a root shell in the virtual machine
tc-vm down
```

| Lane | Devices |
| --- | --- |
| `netbsd7` | NetBSD 6 |
| `netbsd4le` | NetBSD 4, little-endian |
| `netbsd4be` | NetBSD 4, big-endian |

`tc-vm build` does these steps, and skips those that are complete:

1. Download the NetBSD image, compare its checksum, and set up SSH.
2. Install the packages.
3. Build the toolchain of each lane. This is the slow step.
4. Copy the files of `build/` that Git does not ignore.
5. Run the targets of `build/Makefile`.
6. Copy the stripped programs to `bin/`, and update `artifact-manifest.json`.

The virtual machine continues to run after a build. `tc-vm down` stops it.

## Settings

Put your own settings in `.envrc.local`, which Git ignores:

| Variable | Purpose | Default |
| --- | --- | --- |
| `TC_VM_DIR` | Folder of the virtual machine | `~/.local/share/timecapsulesmb/build-vm` |
| `TC_VM_PORT` | SSH port, on this computer only | `2222` |
| `TC_VM_ARCH` | `aarch64` or `x86_64` | The processor of this computer |

```sh
export TC_VM_DIR="/Volumes/Big disk/netbsd-build"
```

The disk of the virtual machine can become 20 GB.

To start again from zero, run `tc-vm down` and delete the folder.

## If a build fails

`tc-vm` shows the end of the newest log. The full logs are in the virtual
machine, in the folder that the message shows. In the folder on this computer,
`first-boot.log`, `console.log` and `qemu-run.log` show why NetBSD or QEMU did
not start.

Nix pins the tools on this computer, and the NetBSD image has a checksum. The
NetBSD packages and the toolchain sources are the newest ones of their release
branch.
