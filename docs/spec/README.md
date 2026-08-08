# PARKVPS — a local VPS fleet and a FreeBSD distro to run on it

Status: **working end to end, 2026-08-07.** Five instances booted concurrently on
this machine; a custom-assembled FreeBSD distro boots, self-configures and
accepts SSH.

PARKVPS exists to replace the proxied-web "fake browser" behind RAVIO's PARK
scene with real machines: spin up operating systems, tab between them, drive
them from the cockpit. This document is the authoritative description of what
was built and what was measured.

---

## 1. What is here

```
vpsd/vps.py           the instance supervisor (Python stdlib only, no root)
vpsd/fetch_base.sh    download + SHA512-verify + expand a FreeBSD base image
distro/parkbsd.conf   THE DISTRO DEFINITION — package set, services, identity
distro/build-image.sh image assembler; runs inside a FreeBSD builder VM
distro/make.sh        one-command build: push → assemble → stream back → register
var/                  images, per-instance overlays, seeds, sockets, logs (gitignored)
```

Two layers, deliberately separate: **vpsd runs machines**, **distro makes the
thing they run**. Neither imports the other.

---

## 2. Host architecture and why

Measured on this box: 24 cores, AMD-V, `/dev/kvm` mode `0666`, 550 GB free.

**No root anywhere in the normal path.** `/dev/kvm` is world read-write here, so
guests run as the calling user. Three consequences follow and they are the main
design constraints:

- **No bridged/TAP networking** (needs root). Instances use user-mode SLIRP with
  explicit host port forwards, recorded per instance. They are reachable from
  the host and not yet from each other. QEMU's `socket` netdev is present and is
  the unprivileged route to VM-to-VM networking when that is wanted.
- **No libvirt.** It is not installed and installing it needs sudo. One QEMU
  process per instance, supervised by pid + QMP socket, with all state on disk
  as JSON — which is also what makes the RAVIO bridge trivial: reading the fleet
  is reading a directory.
- **UEFI via OVMF.** Firmware code is shared read-only; only the variable store
  is per-instance.

Instances are qcow2 overlays on one shared golden image, so spawning costs
kilobytes rather than gigabytes.

### Commands

```
python3 vpsd/vps.py doctor                    # check host prerequisites
python3 vpsd/vps.py create NAME --start
python3 vpsd/vps.py list
python3 vpsd/vps.py console NAME              # serial console, Ctrl-] detaches
python3 vpsd/vps.py ssh NAME -- uname -a
python3 vpsd/vps.py reimage NAME --start      # reset disk to golden + fresh seed
python3 vpsd/vps.py stop|destroy NAME
```

---

## 3. FreeBSD 15 facts that cost real time

These are the things that were wrong in the obvious approach. All verified on
15.1-RELEASE-p2.

**FreeBSD 15 ships pkgbase.** The base system is ~509 packages in a
`FreeBSD-base` repo. Building a root filesystem is `pkg -r <dir> install` — no
source tree, no buildworld, no release tarballs. This is what makes the distro a
days-long job rather than a months-long one, and it is the single most important
fact in this document.

**`pkg -r` resolves everything against the target root, including trust.** An
empty directory has no signing keys, so pkg fails with "Error opening the
trusted directory", which reads like a network problem and is not. Copy
`/usr/share/keys/pkgbase-15` and `/etc/pkg/*.conf` into the staged root first.

**cloud-init is not installed. nuageinit is.** FreeBSD 15's cloud images are
handled by `/usr/libexec/nuageinit`, a Lua reimplementation in base that
supports a subset of cloud-config. Two traps:

- `runcmd` entries must be **plain strings**. The `["sh", "-c", "..."]` list
  form that real cloud-init accepts kills nuageinit with *"attempt to
  concatenate a table value"*, and **the crash aborts the rest of the
  user-data**. One list-form runcmd silently costs you every key below it, which
  presents as `packages:` being ignored rather than as any error.
- `growpart`, `resize_rootfs`, `final_message` and `disable_root` are not
  implemented.

The only place the crash is reported is `/var/log/nuageinit.log` in the guest.

**nuageinit is `KEYWORD: firstboot`.** It runs exactly once, on the first boot
of a given disk, and has none of cloud-init's "re-run when the instance-id
changes" behaviour. **Regenerating the seed and rebooting is silently a no-op.**
Worse, the rc script *appends* to `nuageinit.log`, so after a reboot you are
reading the first boot's stack trace and diagnosing a crash that is not
happening any more. This is why `reimage` exists and why `reseed` carries a
warning.

**`KEYWORD: firstboot` scripts are gated on `/firstboot` existing.** An
assembled image must create that file. Without it the image boots perfectly and
silently ignores its seed drive, so no SSH key is ever installed and the
instance is unreachable.

**Stock cloud images re-patch themselves on every first boot.**
`/etc/rc.conf` ships `firstboot_pkg_upgrade_enable=YES` with
`firstboot_pkg_upgrade_repos="FreeBSD-base"`. For a fleet this is a ~512 MiB
download per instance, forever. Removing it is most of the size win in §5.

**`rm -rf` cannot delete a staged root.** FreeBSD sets the system-immutable
(`schg`) flag on parts of base including `/sbin/init` and `/var/empty`. Clear it
with `chflags -R noschg` first, or the next build layers on top of a
half-deleted tree.

**Four base packages look optional and are not.** `FreeBSD-runtime` alone gives
you a kernel that mounts root and then fails:

| missing | symptom |
|---|---|
| `FreeBSD-rc` | no `/etc/rc` at all → straight to `Enter full pathname of shell` |
| `FreeBSD-ufs` | `fsck_ufs` not found → `ERROR: ABORTING BOOT`, single-user |
| `FreeBSD-geom` | `gpart` missing → growfs cannot expand the partition |
| `FreeBSD-utilities` | no `awk`, which the rc scripts use constantly |

Plus `FreeBSD-pam`, without which sshd cannot authenticate anyone. Note the ssh
package is `FreeBSD-ssh`, **not** `FreeBSD-openssh`.

---

## 4. The distro

`distro/parkbsd.conf` **is** the distro — package set, enabled services,
identity, image geometry. `build-image.sh` is mechanism and should not need
editing to produce a different flavour. An operator `distro/overlay/` tree is
copied over the staged root last, so local changes never require editing the
script.

The assembler is the NomadBSD approach updated for pkgbase: seed trust → install
base packages → install ports packages → write configuration → `makefs` an ESP
and a UFS root → `mkimg` a GPT image.

Choices worth stating:

- **Root is found by GPT label, never device name.** `vtbd0` under virtio,
  `ada0` under SATA, `nvd0` under NVMe — a device-name fstab makes an image that
  only boots on the hypervisor it was built on.
- **Serial console is primary** (`comconsole,vidconsole` + `boot_multicons`).
  The image is built to be run headless by a supervisor; a guest that only talks
  to a framebuffer cannot be driven or logged.
- **No `resolv.conf` is baked in** — it would pin every instance to the build
  host's nameserver.
- **`firstboot_pkg_upgrade_enable` is deliberately not set.** Patching is a
  build-time job done once, not a per-instance tax paid forever.
- **Absent on purpose:** `FreeBSD-tests` (~200 MB of test suites), all `-dbg`
  packages, all `lib32` packages.

Build it:

```bash
./distro/make.sh builder
```

---

## 5. Measured results

| | stock FreeBSD 15.1 cloud image | PARKBSD 0.1 |
|---|---|---|
| golden image on disk | 2.51 GiB | **363 MiB** |
| packages installed | 504 | **50** |
| per-instance overlay after boot | **2,999 MB** | **51 MB** |
| first-boot network download | ~512 MiB | none |

Five instances ran concurrently (1 × 2560 MB, 2 × 1024 MB, 2 × 768 MB) on a host
with ~5 GB free. `growfs` correctly expanded the 3 GB image to fill a 9.6 GB
overlay with no help from the seed.

The per-instance figure is the one that matters for PARK: at 51 MB and 768 MB of
RAM, a dozen tabs is a disk rounding error and a RAM question only.

---

## 6. Path to the PARK scene

Nothing in RAVIO has been touched. The integration surface, from the existing
code as recorded in RAVIO's spec:

- PARK is already **two layers** — screen `#park` (z-10) and rail `#pchrome`
  (z-4, behind the dash so the shifter stays clickable). The rail already has a
  tab strip, address bar and history. **The tab strip is the fleet list.**
- Today a tab's content is an `<iframe>` pointed at the `/ext/<host>` read-only
  proxy. A tab becomes an instance by changing what that pane shows.

Two console transports, and the image already serves both:

- **Serial → xterm.js.** `var/run/<name>/serial.sock` is a live unix socket and
  `var/log/<name>-console.log` is the full scrollback. A small WebSocket bridge
  in `bridge.py`'s style is all that stands between it and a terminal in the
  pane. This is the cheap, legible, text-first option and it is what the distro
  is tuned for.
- **VNC → framebuffer.** Every instance already exposes `127.0.0.1:590N`. This
  needs `websockify` + noVNC, **neither of which is installed on this host**.

Suggested next steps, in order:

1. A read-only `/api/fleet` route over the instance-record directory — enough to
   render the tab strip against real machines.
2. The serial WebSocket bridge + xterm.js in the PARK pane. First real tab.
3. Lifecycle actions (create/start/stop/destroy) behind the rail's controls.
4. VNC only if a graphical guest is actually wanted; it costs two new host
   dependencies.

---

## 7. Known gaps

- **Instances cannot talk to each other.** SLIRP isolates them. QEMU's `socket`
  netdev is the unprivileged fix and is unimplemented.
- **No PULSE Loop Manifest yet.** Per the repo convention every product declares
  its loop topology in this spec. PARKVPS has no honest one to declare yet — it
  is not a loop, it is a substrate — and writing one before it is true would be
  fabrication.
- **No snapshot/restore.** qcow2 internal snapshots are free and unwired.
- **`vpsd` has no test suite.** Everything above was verified by running it,
  which is not the same thing.
- **The name `PARKBSD` is a placeholder.** Rename it in `parkbsd.conf` and the
  image, hostname, MOTD and artifact name all follow.
- **The golden image is built from `quarterly`**, not `latest`.
