#!/usr/bin/env python3
"""PARKVPS — an unprivileged QEMU/KVM instance supervisor.

Design constraints that shaped every choice here:

  * No root. /dev/kvm is 0666 on this host, so guests run as the calling user.
    That rules out bridged/TAP networking, so instances use user-mode (SLIRP)
    networking with explicit host port forwards. Instances are reachable from
    the host, and (for now) not from each other.
  * No libvirt. One process per instance, supervised by pid + QMP socket, with
    all state on disk as JSON. Anything that can read a directory can report on
    the fleet -- which is what the RAVIO bridge will do.
  * Instances are cheap. Each disk is a qcow2 overlay on one shared golden
    image, so spawning costs kilobytes, not gigabytes.

State layout, all under <root>/var:

  images/<golden>.qcow2       the shared, read-only backing image
  disks/<name>.qcow2          per-instance copy-on-write overlay
  seeds/<name>.iso            per-instance cloud-init NoCloud seed
  run/<name>/instance.json    the instance record (the source of truth)
  run/<name>/{qmp,serial}.sock  control + console sockets
  run/<name>/OVMF_VARS.fd     per-instance UEFI variable store
  log/<name>.log              QEMU stderr
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VAR = ROOT / "var"
IMAGES, DISKS, SEEDS, RUN, LOG = (
    VAR / "images", VAR / "disks", VAR / "seeds", VAR / "run", VAR / "log",
)
FLEET_KEY = VAR / "parkvps_ed25519"

# Ports are allocated from these bases upward, and the winning value is recorded
# in instance.json. Never recompute a port from an index at call time -- an
# instance that was allocated around a conflict would then be addressed wrongly.
SSH_PORT_BASE = 2222
VNC_DISPLAY_BASE = 1          # display N == TCP port 5900 + N

OVMF_CODE_CANDIDATES = [
    "/usr/share/edk2/x64/OVMF_CODE.4m.fd",
    "/usr/share/edk2-ovmf/x64/OVMF_CODE.4m.fd",
    "/usr/share/ovmf/x64/OVMF_CODE.4m.fd",
    "/usr/share/OVMF/OVMF_CODE.fd",
]
OVMF_VARS_CANDIDATES = [
    "/usr/share/edk2/x64/OVMF_VARS.4m.fd",
    "/usr/share/edk2-ovmf/x64/OVMF_VARS.4m.fd",
    "/usr/share/ovmf/x64/OVMF_VARS.4m.fd",
    "/usr/share/OVMF/OVMF_VARS.fd",
]


class VpsError(Exception):
    pass


def _first_existing(candidates: list[str], what: str) -> Path:
    for c in candidates:
        if Path(c).is_file():
            return Path(c)
    raise VpsError(f"could not find {what}; looked in: {', '.join(candidates)}")


def _ensure_dirs() -> None:
    for d in (IMAGES, DISKS, SEEDS, RUN, LOG):
        d.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------
# instance records
# --------------------------------------------------------------------------

def _rundir(name: str) -> Path:
    return RUN / name


def _record_path(name: str) -> Path:
    return _rundir(name) / "instance.json"


def load(name: str) -> dict:
    p = _record_path(name)
    if not p.is_file():
        raise VpsError(f"no such instance: {name}")
    return json.loads(p.read_text())


def save(rec: dict) -> None:
    """Write the record atomically -- a half-written record is an instance we
    can neither start nor destroy."""
    p = _record_path(rec["name"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, p)


def all_names() -> list[str]:
    if not RUN.is_dir():
        return []
    return sorted(d.name for d in RUN.iterdir() if (d / "instance.json").is_file())


# --------------------------------------------------------------------------
# liveness
# --------------------------------------------------------------------------

def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError as e:
        return e.errno == errno.EPERM
    return True


def is_running(rec: dict) -> bool:
    """A recorded pid is a claim, not a fact. Confirm the pid is alive *and*
    that it is still QEMU -- pids are recycled, and killing a stranger because
    a stale record said so is the failure mode worth spending a syscall on."""
    pid = rec.get("pid") or 0
    if not _pid_alive(pid):
        return False
    try:
        comm = Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return False
    return comm.startswith("qemu-")


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _ssh_answers(port: int, timeout: float = 1.0) -> bool:
    """Read the SSH identification banner, don't just connect.

    QEMU's SLIRP hostfwd accepts the host-side TCP connection before it knows
    whether anything inside the guest is listening -- so a successful connect()
    reports "ready" for a guest that is still in the boot loader. Only bytes
    from sshd itself prove the OS is up.
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout) as s:
            s.settimeout(timeout)
            return s.recv(4).startswith(b"SSH-")
    except OSError:
        return False


# name -> (pid, ready, checked_at). Guarded because api.py serves concurrently.
_ready_cache: dict[str, tuple[int, bool, float]] = {}
_ready_lock = threading.Lock()
_READY_TTL = 3.0


def _ssh_ready(name: str, pid: int, port: int) -> bool:
    """Cached readiness, because the probe is NOT free to the guest.

    Reading sshd's banner and closing without completing a key exchange makes
    sshd log `kex_exchange_identification: read: Connection reset by peer` at
    error level, and FreeBSD's default syslog.conf sends *.err to /dev/console.
    Polling /api/fleet every 3s therefore wrote two error lines per poll onto
    the serial console of every running guest -- which was visible as the
    console being unusable under a flood of our own making, at exactly the poll
    rate.

    So: once an instance has answered, it is not probed again for the life of
    that pid (a guest whose sshd has come up does not un-come-up), and a guest
    still booting is probed at most once per TTL.
    """
    with _ready_lock:
        ent = _ready_cache.get(name)
        if ent and ent[0] == pid:
            if ent[1] or (time.time() - ent[2]) < _READY_TTL:
                return ent[1]
    ready = _ssh_answers(port)
    with _ready_lock:
        _ready_cache[name] = (pid, ready, time.time())
    return ready


def _claimed_ports() -> set[int]:
    taken: set[int] = set()
    for n in all_names():
        with contextlib.suppress(Exception):
            r = load(n)
            taken.add(r.get("ssh_port", 0))
            taken.add(5900 + r.get("vnc_display", 0))
    return taken


def _alloc_port(base: int, taken: set[int]) -> int:
    for port in range(base, base + 500):
        if port not in taken and _port_free(port):
            return port
    raise VpsError(f"no free port in range {base}..{base + 500}")


# --------------------------------------------------------------------------
# QMP
# --------------------------------------------------------------------------

def qmp(name: str, command: str, timeout: float = 10.0, **args):
    """Issue one QMP command. Opens, negotiates, sends, closes -- instances are
    long-lived but this control channel is not, and a held socket is a way to
    wedge a guest we cannot then shut down."""
    sock_path = _rundir(name) / "qmp.sock"
    if not sock_path.exists():
        raise VpsError(f"{name}: no QMP socket (not running?)")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_path))
        f = s.makefile("rwb")

        def _send(obj):
            f.write((json.dumps(obj) + "\n").encode())
            f.flush()

        def _recv_reply():
            # QEMU interleaves asynchronous events with replies; skip events.
            while True:
                line = f.readline()
                if not line:
                    raise VpsError(f"{name}: QMP closed unexpectedly")
                msg = json.loads(line)
                if "event" in msg:
                    continue
                return msg

        f.readline()                       # greeting
        _send({"execute": "qmp_capabilities"})
        _recv_reply()
        _send({"execute": command, **({"arguments": args} if args else {})})
        reply = _recv_reply()
        if "error" in reply:
            raise VpsError(f"{name}: QMP {command}: {reply['error'].get('desc')}")
        return reply.get("return")


# --------------------------------------------------------------------------
# cloud-init seed
# --------------------------------------------------------------------------

def _ensure_fleet_key() -> str:
    """One keypair for the whole fleet, generated here rather than reusing the
    operator's personal key -- these guests are disposable and should never be
    able to authenticate as the human anywhere."""
    if not FLEET_KEY.is_file():
        FLEET_KEY.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "parkvps-fleet",
             "-f", str(FLEET_KEY)],
            check=True, capture_output=True,
        )
        FLEET_KEY.chmod(0o600)
    return Path(f"{FLEET_KEY}.pub").read_text().strip()


def build_seed(rec: dict) -> Path:
    """Build a NoCloud seed ISO. cloud-init finds it by the volume label
    'cidata' -- the label is the contract, not the filename.

    FreeBSD 15 images are NOT handled by cloud-init. They use nuageinit, the
    native Lua reimplementation in base (/usr/libexec/nuageinit), which
    implements a subset of cloud-config. Two consequences that cost real time:

      * runcmd entries MUST be plain strings. The list form that real
        cloud-init accepts -- ["sh", "-c", "..."] -- makes nuageinit die with
        "attempt to concatenate a table value", and the crash ABORTS the rest
        of the user-data. A single list-form runcmd silently costs you every
        key below it, which presents as `packages:` being ignored rather than
        as any kind of error.
      * growpart/resize_rootfs/final_message/disable_root are not implemented.
        They are omitted rather than left in as decoration, so this file says
        only things that actually take effect. Root has no password in the
        stock image, so dropping disable_root loses nothing.

    Verify changes here against /var/log/nuageinit.log in the guest, which is
    the only place the crash is reported.
    """
    name = rec["name"]
    pubkey = _ensure_fleet_key()
    stage = _rundir(name) / "seed"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    (stage / "meta-data").write_text(
        f"instance-id: {rec['instance_id']}\n"
        f"local-hostname: {name}\n"
    )
    (stage / "user-data").write_text(f"""#cloud-config
hostname: {name}
users:
  - name: {rec['user']}
    groups: wheel
    shell: /bin/sh
    lock_passwd: true
    sudo: ["ALL=(ALL) NOPASSWD:ALL"]
    ssh_authorized_keys:
      - {pubkey}
ssh_pwauth: false
# FreeBSD ships neither sudo nor doas in base, and the image has no root
# password -- so without this the instance boots perfectly and cannot be
# administered at all.
packages:
  - sudo
# Each instance is a fresh overlay on the golden image, so leaving these on
# means every guest re-downloads the same ~512 MiB of base updates. Patching
# belongs in the golden image, once. See distro/ for how that is baked.
package_update: false
package_upgrade: false
runcmd:
  # No disk-growing command here on purpose. FreeBSD's own firstboot growfs
  # service already expands both a UFS root and a ZFS pool to fill the larger
  # overlay -- measured: a 6 GB image on a 40 GB overlay came up with a 38.5 GB
  # zroot with nothing of ours involved. An added `zpool online -e` only ever
  # guessed the vdev name wrong and logged a failure that looked like a bug.
  - "install -d -m 0755 /var/db/parkvps"
  - "date > /var/db/parkvps/ready"
""")
    (stage / "vendor-data").write_text("")

    iso = SEEDS / f"{name}.iso"
    subprocess.run(
        ["genisoimage", "-quiet", "-output", str(iso),
         "-volid", "cidata", "-joliet", "-rock", str(stage)],
        check=True, capture_output=True,
    )
    return iso


# --------------------------------------------------------------------------
# lifecycle
# --------------------------------------------------------------------------

def create(name: str, golden: str, memory: int = 2048, vcpus: int = 2,
           disk: str = "20G", user: str = "park", graphics: str = "none") -> dict:
    _ensure_dirs()
    if _record_path(name).exists():
        raise VpsError(f"instance already exists: {name}")
    gold = IMAGES / golden
    if not gold.is_file():
        raise VpsError(f"no such golden image: {gold}")

    taken = _claimed_ports()
    ssh_port = _alloc_port(SSH_PORT_BASE, taken)
    taken.add(ssh_port)
    vnc_display = _alloc_port(5900 + VNC_DISPLAY_BASE, taken) - 5900

    overlay = DISKS / f"{name}.qcow2"
    subprocess.run(
        ["qemu-img", "create", "-q", "-f", "qcow2",
         "-F", "qcow2", "-b", str(gold.resolve()), str(overlay), disk],
        check=True,
    )

    rec = {
        "name": name,
        "instance_id": f"{name}-{uuid.uuid4()}",
        "golden": golden,
        "disk": str(overlay),
        "disk_size": disk,
        "graphics": graphics,
        "audio": True,
        "memory_mb": memory,
        "vcpus": vcpus,
        "user": user,
        "ssh_port": ssh_port,
        "vnc_display": vnc_display,
        "created": time.time(),
        "pid": 0,
    }
    save(rec)
    build_seed(rec)
    return rec


_AUDIO_PREF = ("pipewire", "pa", "alsa", "sdl", "oss")
_audio_backend_cache: list[str | None] = []


def audio_backend() -> str | None:
    """Pick a host audio backend QEMU can actually use, or None.

    QEMU's audio drivers are SEPARATE PACKAGES on Arch (qemu-audio-pipewire,
    -pa, -alsa, ...). A stock qemu-base offers only `none`, `spice` and `wav`,
    and naming a driver that is not installed makes QEMU refuse to start -- so
    an unconditional `-audiodev pipewire` would turn "no sound" into "no VM".

    Probed once per process from `-audiodev help`, so installing the package
    and restarting an instance is all it takes; nothing here needs editing.
    """
    if _audio_backend_cache:
        return _audio_backend_cache[0]
    have: set[str] = set()
    with contextlib.suppress(Exception):
        out = subprocess.run(["qemu-system-x86_64", "-audiodev", "help"],
                             capture_output=True, text=True, timeout=10)
        have = {ln.strip() for ln in out.stdout.splitlines() if ln.strip()}
    pick = next((d for d in _AUDIO_PREF if d in have), None)
    _audio_backend_cache.append(pick)
    return pick


def _audio_argv(rec: dict) -> list[str]:
    """An HDA codec wired to the host, when the host can take it.

    Note this puts guest audio on the HOST's speakers, not into the browser:
    VNC has no audio channel at all, and neither does the serial console. A
    machine's sound arrives the way a machine on your desk would.
    """
    if not rec.get("audio", True):
        return []
    dev = audio_backend()
    if dev is None:
        return []
    return ["-audiodev", f"{dev},id=snd0",
            "-device", "intel-hda",
            "-device", "hda-duplex,audiodev=snd0"]


def _graphics_argv(rec: dict) -> list[str]:
    """The VGA device, or none.

    `-nodefaults` means no display adapter is added unless one is asked for --
    so an instance without this has a VNC port that accepts connections and
    shows nothing at all, which reads as a broken viewer rather than as a
    machine with no screen. A server guest genuinely wants none: it costs
    memory and gives FreeBSD a second console to split its attention over.

    `VGA` (bochs-compatible std VGA) rather than virtio-vga on purpose. It is
    what FreeBSD's EFI framebuffer and Xorg's scfb driver both understand
    without loading a DRM kernel module, which is the difference between a
    desktop that comes up and one that needs drm-kmod to match the kernel.
    """
    mode = rec.get("graphics", "none")
    if mode == "none":
        return []

    # A USB TABLET IS NOT OPTIONAL FOR A USABLE DESKTOP.
    #
    # VNC speaks ABSOLUTE pointer positions. With only the default PS/2 mouse,
    # QEMU has to convert those into relative motion deltas, and the guest's
    # idea of where the cursor is drifts away from where you actually clicked.
    # Clicks still land somewhere, so it looks like it works -- but press,
    # move, release arrives at three inconsistent places and every DRAG fails:
    # no moving a window, no resizing, no text selection, no menu drag.
    #
    # A usb-tablet is absolute, so VNC coordinates map through 1:1 and the
    # guest pointer is exactly where the browser pointer is.
    dev = ["-device", "qemu-xhci,id=usb",
           "-device", "usb-tablet,bus=usb.0"]
    if mode == "virtio":
        return ["-device", "virtio-vga"] + dev
    return ["-device", "VGA,vgamem_mb=32"] + dev


def _qemu_argv(rec: dict) -> list[str]:
    name = rec["name"]
    rd = _rundir(name)
    code = _first_existing(OVMF_CODE_CANDIDATES, "OVMF_CODE firmware")
    vars_tpl = _first_existing(OVMF_VARS_CANDIDATES, "OVMF_VARS template")
    nvram = rd / "OVMF_VARS.fd"
    if not nvram.is_file():
        shutil.copy2(vars_tpl, nvram)
        nvram.chmod(0o600)

    return [
        "qemu-system-x86_64",
        "-name", f"parkvps-{name}",
        "-machine", "q35,accel=kvm",
        "-cpu", "host",
        "-smp", str(rec["vcpus"]),
        "-m", str(rec["memory_mb"]),
        "-nodefaults", "-display", "none",
        # UEFI. The firmware code is shared read-only; only the variable store
        # is per-instance, or two guests would fight over one boot order.
        "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
        "-drive", f"if=pflash,format=raw,unit=1,file={nvram}",
        "-drive", f"file={rec['disk']},if=none,id=hd0,format=qcow2,"
                  f"cache=writeback,discard=unmap",
        "-device", "virtio-blk-pci,drive=hd0,bootindex=0",
        "-drive", f"file={SEEDS / (name + '.iso')},if=none,id=seed,"
                  f"format=raw,readonly=on",
        "-device", "ide-cd,drive=seed,bus=ide.0",
        "-netdev", f"user,id=n0,hostfwd=tcp:127.0.0.1:{rec['ssh_port']}-:22",
        "-device", "virtio-net-pci,netdev=n0",
        "-device", "virtio-rng-pci",
        "-device", "virtio-balloon-pci",
    ] + _graphics_argv(rec) + _audio_argv(rec) + [
        # Two consoles on purpose: the serial socket is what an agent drives and
        # what RAVIO will stream as text; VNC is the framebuffer a human tabs to.
        # logfile= records the console to disk as well as offering the socket.
        # Without it the only copy of the boot output is whatever a client
        # happened to be attached for, so any boot failure that happens before
        # you connect is simply invisible -- and boot failures are exactly the
        # ones you cannot connect during.
        "-chardev", f"socket,id=ser0,path={rd / 'serial.sock'},server=on,wait=off,"
                    f"logfile={LOG / (name + '-console.log')},logappend=on",
        "-serial", "chardev:ser0",
        "-qmp", f"unix:{rd / 'qmp.sock'},server=on,wait=off",
        "-vnc", f"127.0.0.1:{rec['vnc_display']}",
        "-rtc", "base=utc",
    ]


def start(name: str) -> dict:
    rec = load(name)
    if is_running(rec):
        raise VpsError(f"{name}: already running (pid {rec['pid']})")

    rd = _rundir(name)
    rd.mkdir(parents=True, exist_ok=True)
    # Stale unix sockets from an unclean exit make QEMU refuse to bind.
    for s in ("qmp.sock", "serial.sock"):
        with contextlib.suppress(FileNotFoundError):
            (rd / s).unlink()

    logf = LOG / f"{name}.log"
    with open(logf, "ab") as lf:
        lf.write(f"\n=== start {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n".encode())
        lf.flush()
        proc = subprocess.Popen(
            _qemu_argv(rec),
            stdin=subprocess.DEVNULL, stdout=lf, stderr=lf,
            start_new_session=True,     # outlives this CLI; that is the point
        )

    # QEMU exits early on a bad argument, and a recorded pid for a dead process
    # is worse than no pid at all.
    time.sleep(0.6)
    if proc.poll() is not None:
        tail = logf.read_text(errors="replace").splitlines()[-15:]
        raise VpsError(f"{name}: QEMU exited immediately:\n  " + "\n  ".join(tail))

    rec["pid"] = proc.pid
    rec["started"] = time.time()
    save(rec)
    return rec


def stop(name: str, timeout: float = 60.0, force: bool = False) -> str:
    rec = load(name)
    if not is_running(rec):
        rec["pid"] = 0
        save(rec)
        return "already stopped"

    if force:
        os.kill(rec["pid"], signal.SIGKILL)
    else:
        with contextlib.suppress(VpsError):
            qmp(name, "system_powerdown")

    deadline = time.time() + timeout
    while time.time() < deadline:
        if not is_running(rec):
            rec["pid"] = 0
            save(rec)
            return "stopped"
        time.sleep(0.3)

    os.kill(rec["pid"], signal.SIGKILL)
    time.sleep(0.5)
    rec["pid"] = 0
    save(rec)
    return "killed after timeout"


def destroy(name: str, keep_disk: bool = False) -> None:
    rec = load(name)
    if is_running(rec):
        stop(name, timeout=20)
    if not keep_disk:
        with contextlib.suppress(FileNotFoundError):
            Path(rec["disk"]).unlink()
    with contextlib.suppress(FileNotFoundError):
        (SEEDS / f"{name}.iso").unlink()
    shutil.rmtree(_rundir(name), ignore_errors=True)


def reseed(name: str) -> dict:
    """Regenerate the seed ISO under a fresh instance-id.

    WARNING -- on FreeBSD guests this does NOT reconfigure an already-booted
    instance. /etc/rc.d/nuageinit is marked `KEYWORD: firstboot`, so it runs
    exactly once, on the first boot of a given disk, and has none of
    cloud-init's "re-run when the instance-id changes" behaviour. Reseeding and
    rebooting is silently a no-op: the guest keeps its original config and
    /var/log/nuageinit.log keeps showing the FIRST boot's messages, because the
    rc script appends to it.

    Use this only for an instance that has not been started yet. To apply a
    corrected seed to an existing instance, use reimage().
    """
    rec = load(name)
    rec["instance_id"] = f"{name}-{uuid.uuid4()}"
    save(rec)
    build_seed(rec)
    return rec


def reimage(name: str) -> dict:
    """Reset an instance to a pristine overlay + fresh seed, keeping identity.

    Name, ports, memory and vcpus survive; the disk does not. This is the only
    way to apply a changed seed template to an existing instance, because the
    guest-side agent is firstboot-only (see reseed).
    """
    rec = load(name)
    if is_running(rec):
        stop(name, timeout=30)

    gold = IMAGES / rec["golden"]
    if not gold.is_file():
        raise VpsError(f"no such golden image: {gold}")
    overlay = Path(rec["disk"])
    size = rec.get("disk_size", "20G")
    with contextlib.suppress(FileNotFoundError):
        overlay.unlink()
    subprocess.run(
        ["qemu-img", "create", "-q", "-f", "qcow2",
         "-F", "qcow2", "-b", str(gold.resolve()), str(overlay), size],
        check=True,
    )
    # A stale UEFI variable store remembers boot entries for a disk that no
    # longer exists, which shows up as a firmware shell prompt instead of a boot.
    with contextlib.suppress(FileNotFoundError):
        (_rundir(name) / "OVMF_VARS.fd").unlink()

    rec["instance_id"] = f"{name}-{uuid.uuid4()}"
    rec["created"] = time.time()
    save(rec)
    build_seed(rec)
    return rec


def status(name: str) -> dict:
    rec = load(name)
    running = is_running(rec)
    out = {
        "name": name,
        "running": running,
        "pid": rec["pid"] if running else 0,
        "ssh_port": rec["ssh_port"],
        "vnc": f"127.0.0.1:{5900 + rec['vnc_display']}",
        "memory_mb": rec["memory_mb"],
        "vcpus": rec["vcpus"],
        "golden": rec["golden"],
        "graphics": rec.get("graphics", "none"),
        "audio": audio_backend() if rec.get("audio", True) else None,
        "uptime_s": round(time.time() - rec["started"]) if running and rec.get("started") else 0,
    }
    if running:
        with contextlib.suppress(VpsError, OSError):
            out["qemu_status"] = qmp(name, "query-status").get("status")
        out["ssh_ready"] = _ssh_ready(name, rec["pid"], rec["ssh_port"])
    return out


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def cmd_doctor(_args) -> int:
    ok = True
    print(f"{'kvm':<22} ", end="")
    if os.access("/dev/kvm", os.R_OK | os.W_OK):
        print("OK  /dev/kvm read-write without root")
    else:
        print("FAIL  /dev/kvm not accessible"); ok = False
    for tool in ("qemu-system-x86_64", "qemu-img", "genisoimage", "ssh-keygen", "socat"):
        path = shutil.which(tool)
        print(f"{tool:<22} {'OK  ' + path if path else 'FAIL  missing'}")
        ok = ok and bool(path)
    for label, cands in (("OVMF_CODE", OVMF_CODE_CANDIDATES),
                         ("OVMF_VARS", OVMF_VARS_CANDIDATES)):
        try:
            print(f"{label:<22} OK  {_first_existing(cands, label)}")
        except VpsError as e:
            print(f"{label:<22} FAIL  {e}"); ok = False
    snd = audio_backend()
    if snd:
        print(f"{'audio':<22} OK  {snd}")
    else:
        # Not a failure: a headless fleet does not need sound. But it is the
        # single most confusing absence, because the guest sees a working sound
        # card either way and only the host end is missing.
        print(f"{'audio':<22} none — guests get no sound on the host speakers.")
        print(f"{'':<22} QEMU's audio drivers are separate packages; install one:")
        print(f"{'':<22}   sudo pacman -S qemu-audio-pipewire")
    golds = sorted(p.name for p in IMAGES.glob("*.qcow2")) if IMAGES.is_dir() else []
    print(f"{'golden images':<22} {', '.join(golds) if golds else 'none yet'}")
    return 0 if ok else 1


def cmd_list(_args) -> int:
    names = all_names()
    if not names:
        print("no instances")
        return 0
    print(f"{'NAME':<16}{'STATE':<10}{'SSH':<8}{'VNC':<8}{'MEM':<8}{'CPU':<5}UPTIME")
    for n in names:
        s = status(n)
        state = "running" if s["running"] else "stopped"
        if s["running"] and not s.get("ssh_ready"):
            state = "booting"
        print(f"{n:<16}{state:<10}{s['ssh_port']:<8}"
              f"{5900 + load(n)['vnc_display']:<8}{s['memory_mb']:<8}"
              f"{s['vcpus']:<5}{s['uptime_s']}s")
    return 0


def cmd_create(a) -> int:
    rec = create(a.name, a.golden, a.memory, a.vcpus, a.disk, a.user, a.graphics)
    print(f"created {rec['name']}  ssh=127.0.0.1:{rec['ssh_port']}  "
          f"vnc=127.0.0.1:{5900 + rec['vnc_display']}")
    if a.start:
        start(a.name)
        print(f"started {a.name}")
    return 0


def cmd_start(a) -> int:
    rec = start(a.name)
    print(f"started {a.name} (pid {rec['pid']})")
    return 0


def cmd_stop(a) -> int:
    print(f"{a.name}: {stop(a.name, a.timeout, a.force)}")
    return 0


def cmd_destroy(a) -> int:
    destroy(a.name, a.keep_disk)
    print(f"destroyed {a.name}")
    return 0


def cmd_reseed(a) -> int:
    rec = reseed(a.name)
    print(f"reseeded {a.name} as {rec['instance_id']} (restart to apply)")
    return 0


def cmd_reimage(a) -> int:
    reimage(a.name)
    print(f"reimaged {a.name} (disk reset to golden)")
    if a.start:
        start(a.name)
        print(f"started {a.name}")
    return 0


def cmd_status(a) -> int:
    print(json.dumps(status(a.name), indent=2))
    return 0


def cmd_console(a) -> int:
    """Attach a terminal to the guest serial console. Ctrl-] detaches."""
    sock = _rundir(a.name) / "serial.sock"
    if not sock.exists():
        raise VpsError(f"{a.name}: no serial socket (not running?)")
    print(f"[attaching to {a.name} serial console -- Ctrl-] to detach]",
          file=sys.stderr)
    return subprocess.call(
        ["socat", "-,raw,echo=0,escape=0x1d", f"unix-connect:{sock}"])


def cmd_screenshot(a) -> int:
    """Write the guest's framebuffer to a file, through QEMU rather than through
    anything running inside the guest.

    This is the honest way to see a graphical guest. ssh shows you what a shell
    says is true; this shows you the screen -- the greeter before anyone has
    logged in, a session that failed to start, an X server that came up on the
    wrong VT. All of those are invisible to `ssh` and obvious here.

    QEMU writes PPM. Convert if you want something a viewer will open:

        vps.py screenshot tr4 /tmp/g.ppm && magick /tmp/g.ppm /tmp/g.png

    The path is resolved by the QEMU PROCESS, not by this one -- an instance on
    another machine writes there, not here."""
    out = Path(a.out).expanduser()
    qmp(a.name, "screendump", filename=str(out.resolve()))
    print(out)
    return 0


# US-layout qcodes, because QEMU sends KEYS and not characters. Anything not
# here is refused by name rather than silently dropped: a login typed with a
# character missing looks exactly like a wrong password.
_QCODE_NAMED = {
    " ": "spc", "\t": "tab", "\n": "ret", "-": "minus", "=": "equal",
    ".": "dot", "/": "slash", ",": "comma", ";": "semicolon",
    "'": "apostrophe", "[": "bracket_left", "]": "bracket_right",
    "\\": "backslash", "`": "grave_accent",
}
_QCODE_SHIFTED = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7",
    "*": "8", "(": "9", ")": "0", "_": "minus", "+": "equal", ":": "semicolon",
    '"': "apostrophe", "<": "comma", ">": "dot", "?": "slash", "~": "grave_accent",
    "{": "bracket_left", "}": "bracket_right", "|": "backslash",
}


def _qcodes_for(ch: str) -> list[str]:
    if ch.isupper():
        return ["shift", ch.lower()]
    if ch in _QCODE_SHIFTED:
        return ["shift", _QCODE_SHIFTED[ch]]
    if ch in _QCODE_NAMED:
        return [_QCODE_NAMED[ch]]
    if ch.isalnum():
        return [ch]
    raise VpsError(f"no qcode for {ch!r} -- add it to _QCODE_NAMED/_QCODE_SHIFTED")


def cmd_type(a) -> int:
    """Type at the guest's virtual keyboard, through QEMU.

    The counterpart to `screenshot`, and it reaches the same places ssh cannot:
    a display-manager greeter, a boot menu, a single-user prompt. A bare word is
    typed; a word beginning with `@` is one key by name, so a login is:

        vps.py type tr4 driver @tab driver @ret

    Keys are US-layout qcodes (`@ret`, `@tab`, `@esc`, `@f2`, `@up`).
    Combinations use `+`: `@ctrl+alt+f2`."""
    for token in a.keys:
        if token.startswith("@"):
            combo = token[1:].split("+")
            qmp(a.name, "send-key", keys=[{"type": "qcode", "data": k} for k in combo])
            time.sleep(a.delay)
            continue
        for ch in token:
            qmp(a.name, "send-key",
                keys=[{"type": "qcode", "data": k} for k in _qcodes_for(ch)])
            time.sleep(a.delay)
    return 0


def _framebuffer_size(name: str) -> tuple[int, int]:
    """Ask the guest how big its screen is, by taking a picture of it.

    QMP has no "what resolution is the display" for the plain VGA path, and
    guessing is worse than a throwaway capture: a click sent against the wrong
    size lands somewhere else entirely and looks like the guest ignoring it."""
    tmp = Path(tempfile.gettempdir()) / f"parkvps-{name}-size.ppm"
    qmp(name, "screendump", filename=str(tmp))
    with open(tmp, "rb") as f:
        head = f.read(64).split()
    with contextlib.suppress(OSError):
        tmp.unlink()
    if len(head) < 3 or head[0] != b"P6":
        raise VpsError(f"{name}: unreadable framebuffer header")
    return int(head[1]), int(head[2])


def cmd_click(a) -> int:
    """Click at a pixel, through the guest's virtual tablet.

    The tablet is ABSOLUTE (`usb-tablet`, see the graphics devices), so a pixel
    on the screenshot is a pixel here -- no pointer warping, no accumulated
    relative drift. Take a `screenshot`, read the coordinate off it, click it.

    QEMU's axis range is 0..32767 across the screen whatever the resolution is,
    which is why the size has to be known before the scale can be right."""
    w, h = (a.size and tuple(int(v) for v in a.size.split("x"))) or _framebuffer_size(a.name)
    ax = round(a.x / max(1, w - 1) * 32767)
    ay = round(a.y / max(1, h - 1) * 32767)
    move = [{"type": "abs", "data": {"axis": "x", "value": ax}},
            {"type": "abs", "data": {"axis": "y", "value": ay}}]
    qmp(a.name, "input-send-event", events=move)
    time.sleep(a.settle)
    qmp(a.name, "input-send-event",
        events=[{"type": "btn", "data": {"down": True, "button": a.button}}])
    time.sleep(0.05)
    qmp(a.name, "input-send-event",
        events=[{"type": "btn", "data": {"down": False, "button": a.button}}])
    return 0


def cmd_ssh(a) -> int:
    rec = load(a.name)
    argv = [
        "ssh", "-p", str(rec["ssh_port"]),
        "-i", str(FLEET_KEY),
        "-o", "StrictHostKeyChecking=no",
        # These guests are recreated constantly on a fixed set of ports, so a
        # known_hosts entry is guaranteed to go stale and block login.
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        f"{rec['user']}@127.0.0.1",
    ] + a.rest
    return subprocess.call(argv)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="vps", description="PARKVPS instance supervisor")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="check host prerequisites").set_defaults(fn=cmd_doctor)
    sub.add_parser("list", help="list instances").set_defaults(fn=cmd_list)

    c = sub.add_parser("create", help="create an instance from a golden image")
    c.add_argument("name")
    c.add_argument("--golden", default="FreeBSD-15.1-RELEASE-amd64-BASIC-CLOUDINIT-zfs.qcow2")
    c.add_argument("--memory", type=int, default=2048)
    c.add_argument("--vcpus", type=int, default=2)
    c.add_argument("--disk", default="20G")
    c.add_argument("--user", default="park")
    c.add_argument("--graphics", default="none", choices=["none", "std", "virtio"],
                   help="add a VGA device so VNC has something to show")
    c.add_argument("--start", action="store_true")
    c.set_defaults(fn=cmd_create)

    s = sub.add_parser("start"); s.add_argument("name"); s.set_defaults(fn=cmd_start)

    s = sub.add_parser("stop")
    s.add_argument("name")
    s.add_argument("--timeout", type=float, default=60.0)
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_stop)

    s = sub.add_parser("destroy")
    s.add_argument("name")
    s.add_argument("--keep-disk", action="store_true")
    s.set_defaults(fn=cmd_destroy)

    s = sub.add_parser("reseed", help="rebuild the seed (only affects a never-started instance)")
    s.add_argument("name")
    s.set_defaults(fn=cmd_reseed)

    s = sub.add_parser("reimage", help="reset disk to a pristine overlay + fresh seed")
    s.add_argument("name")
    s.add_argument("--start", action="store_true")
    s.set_defaults(fn=cmd_reimage)

    s = sub.add_parser("status"); s.add_argument("name"); s.set_defaults(fn=cmd_status)
    s = sub.add_parser("console"); s.add_argument("name"); s.set_defaults(fn=cmd_console)

    s = sub.add_parser("screenshot", help="write the guest framebuffer to a PPM")
    s.add_argument("name")
    s.add_argument("out", help="destination path, resolved by the QEMU process")
    s.set_defaults(fn=cmd_screenshot)

    s = sub.add_parser("type", help="type at the guest's virtual keyboard")
    s.add_argument("name")
    s.add_argument("keys", nargs="+", help="words to type; @name for one key, @a+b for a combo")
    s.add_argument("--delay", type=float, default=0.06, help="seconds between keys")
    s.set_defaults(fn=cmd_type)

    s = sub.add_parser("click", help="click a pixel via the guest's absolute tablet")
    s.add_argument("name")
    s.add_argument("x", type=int)
    s.add_argument("y", type=int)
    s.add_argument("--button", default="left", choices=("left", "right", "middle"))
    s.add_argument("--size", help="WxH of the guest screen; measured if omitted")
    s.add_argument("--settle", type=float, default=0.15,
                   help="seconds between the move and the press, for hover states")
    s.set_defaults(fn=cmd_click)

    s = sub.add_parser("ssh")
    s.add_argument("name")
    s.add_argument("rest", nargs=argparse.REMAINDER)
    s.set_defaults(fn=cmd_ssh)

    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except VpsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
