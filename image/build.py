#!/usr/bin/env python3
"""Build the cabletest-live USB stick image without root.

Usage:  python3 image/build.py [stage ...]

Stages, run in this order by default (`all`):
  fetch    download .debs for the live system and the Secure Boot chain
           (host apt-get with private dirs; nothing touches the host's apt)
  rootfs   bootstrap a Debian trixie root filesystem (user namespace + chroot +
           fakeroot), install packages, configure services
  app      copy the tester app and overlay files into the rootfs
           (fast; rerun this plus squash+image after editing app code)
  squash   make live/filesystem.squashfs and assemble the stick files
  image    write dist/cabletest-live.img (MBR + FAT32 "CABLETEST") and
           dist/cabletest-live-files.zip (copy onto any FAT32 stick)

Needs only: python3, apt-get, dpkg-deb, tar, unshare (util-linux) and network.
Work files go to $CABLETEST_WORK (default ~/.cache/cabletest-live-build), which
must be on a Linux filesystem (not a Windows/SMB share).
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
IMAGE_DIR = REPO / "image"
APP_DIR = REPO / "app"
OUT = Path(os.environ.get("CABLETEST_OUT", REPO / "dist"))
WORK = Path(os.environ.get("CABLETEST_WORK", Path.home() / ".cache" / "cabletest-live-build"))
MIRROR = os.environ.get("CABLETEST_MIRROR", "http://deb.debian.org/debian")
SECURITY = "http://security.debian.org/debian-security"
KEYRING = "/usr/share/keyrings/debian-archive-keyring.gpg"
LABEL = "CABLETEST"

APT = WORK / "apt"
ROOTFS = WORK / "rootfs"
STAGE = WORK / "stage"          # files that go on the FAT32 stick
BOOTCHAIN = WORK / "bootchain"  # extracted shim/grub packages
BUILD = WORK / "build"          # bind-mounted at /build inside the chroot

SOURCES = f"""\
deb [signed-by={KEYRING}] {MIRROR} trixie main non-free-firmware
deb [signed-by={KEYRING}] {MIRROR} trixie-updates main non-free-firmware
deb [signed-by={KEYRING}] {SECURITY} trixie-security main non-free-firmware
deb [signed-by={KEYRING}] {MIRROR} trixie-backports main non-free-firmware
"""

# Packages taken from trixie-backports when backports has them (newer kernel
# and firmware support newer laptops). Everything else comes from trixie.
PREFER_BACKPORTS = re.compile(r"^(linux-image-amd64|firmware-.*)$")

BOOT_CHAIN_PKGS = ["shim-signed", "shim-helpers-amd64-signed", "grub-efi-amd64-signed"]


def log(msg: str) -> None:
    print(f"[build {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def run(cmd, **kw):
    log("$ " + " ".join(str(c) for c in cmd)[:400])
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


# --------------------------------------------------------------------------- apt
def apt_opts() -> list[str]:
    return [
        "-o", f"Dir::Etc={APT}/etc",
        "-o", "Dir::Etc::sourcelist=sources.list",
        "-o", "Dir::Etc::preferences=preferences",
        # the *.d folders point at an empty folder (made in stage_fetch)
        "-o", "Dir::Etc::sourceparts=empty",
        "-o", "Dir::Etc::preferencesparts=empty",
        "-o", "Dir::Etc::parts=empty",
        "-o", f"Dir::State={APT}/lib",
        "-o", f"Dir::State::status={APT}/dpkg-status",
        "-o", f"Dir::Cache={APT}/cache",
        "-o", "Debug::NoLocking=1",
        "-o", "APT::Architecture=amd64",
        "-o", "APT::Architectures::=amd64",
        "-o", "Acquire::Languages=none",
        "-o", "Acquire::GzipIndexes=false",
        "-o", "APT::Install-Recommends=false",
        "-o", "APT::Get::List-Cleanup=false",
    ]


def apt_get(*args, **kw):
    return run(["apt-get", *apt_opts(), *args], **kw)


def read_package_lists(suite_filter: str) -> dict[str, dict[str, str]]:
    """Parse apt list files whose name contains suite_filter -> {pkg: fields}."""
    pkgs: dict[str, dict[str, str]] = {}
    for f in sorted((APT / "lib" / "lists").glob("*_Packages")):
        if f"_dists_{suite_filter}_" not in f.name:
            continue
        for stanza in f.read_text(errors="replace").split("\n\n"):
            fields: dict[str, str] = {}
            for line in stanza.splitlines():
                if line[:1] in (" ", "\t") or ":" not in line:
                    continue
                k, v = line.split(":", 1)
                fields[k] = v.strip()
            if "Package" in fields:
                pkgs[fields["Package"]] = fields
    return pkgs


def wanted_packages() -> list[str]:
    names = []
    for line in (IMAGE_DIR / "packages.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        names.extend(line.split())
    return names


def stage_fetch() -> None:
    (APT / "etc" / "empty").mkdir(parents=True, exist_ok=True)
    (APT / "lib" / "lists" / "partial").mkdir(parents=True, exist_ok=True)
    (APT / "cache" / "archives" / "partial").mkdir(parents=True, exist_ok=True)
    (APT / "etc" / "sources.list").write_text(SOURCES)
    (APT / "etc" / "preferences").write_text("")
    (APT / "dpkg-status").write_text("")
    apt_get("update")

    main = read_package_lists("trixie_main")
    required = sorted(p for p, f in main.items()
                      if f.get("Priority") == "required" or f.get("Essential") == "yes")
    bpo = read_package_lists("trixie-backports")
    extras = []
    for name in wanted_packages():
        if PREFER_BACKPORTS.match(name) and name in bpo:
            extras.append(f"{name}/trixie-backports")
        else:
            extras.append(name)
    (WORK / "required.txt").write_text("\n".join(required) + "\n")
    (WORK / "extras.txt").write_text("\n".join(extras) + "\n")
    log(f"{len(required)} required packages, {len(extras)} extra packages requested")

    # Resolve and download the whole set (empty dpkg status = nothing installed).
    apt_get("install", "--download-only", "-y", "--allow-downgrades", *required, *extras)
    # The required set alone, for the first bootstrap stage.
    sim = subprocess.run(["apt-get", *apt_opts(), "install", "-s", "-y", *required],
                         check=True, capture_output=True, text=True).stdout
    req_closure = sorted({m.group(1) for m in re.finditer(r"^Inst (\S+) ", sim, re.M)})
    (WORK / "required-closure.txt").write_text("\n".join(req_closure) + "\n")
    sim = subprocess.run(["apt-get", *apt_opts(), "install", "-s", "-y", *required, *extras],
                         check=True, capture_output=True, text=True).stdout
    full = sorted(f"{m.group(1)} {m.group(2)}" for m in re.finditer(r"^Inst (\S+) \((\S+)", sim, re.M))
    (WORK / "manifest.txt").write_text("\n".join(full) + "\n")
    log(f"full install set: {len(full)} packages")

    # Secure Boot chain: just the packages themselves, unpacked for their .efi files.
    dl = WORK / "bootchain-debs"
    dl.mkdir(parents=True, exist_ok=True)
    for old in dl.glob("*.deb"):
        old.unlink()
    run(["apt-get", *apt_opts(), "download", *BOOT_CHAIN_PKGS], cwd=dl)
    if BOOTCHAIN.exists():
        shutil.rmtree(BOOTCHAIN)
    BOOTCHAIN.mkdir(parents=True)
    for deb in sorted(dl.glob("*.deb")):
        run(["dpkg-deb", "-x", deb, BOOTCHAIN])


def debs_by_name() -> dict[str, Path]:
    out: dict[str, Path] = {}
    for deb in (APT / "cache" / "archives").glob("*.deb"):
        name = deb.name.split("_", 1)[0]
        # keep the newest file if several versions were downloaded
        if name not in out or deb.stat().st_mtime > out[name].stat().st_mtime:
            out[name] = deb
    return out


# --------------------------------------------------------------- user namespace
def in_chroot(script: str, fakeroot: bool = True, extra_binds: dict[str, str] | None = None) -> None:
    """Run a bash script inside ROOTFS as (namespaced) root.

    unshare gives us uid 0 mapped to our own uid plus private mount/pid/net
    namespaces. Only one uid is mapped, so chown to other ids fails; fakeroot
    inside the chroot records those ownerships in /root/.fakeroot.state and
    replays them for mksquashfs.
    """
    BUILD.mkdir(parents=True, exist_ok=True)
    binds = {str(BUILD): "build"}
    binds.update(extra_binds or {})
    mounts = [
        'set -e',
        'R="$1"',
        'mount -t proc proc "$R/proc"',
        'mount -t sysfs sysfs "$R/sys"',
        'mount --rbind /dev "$R/dev"',
        'mount -t tmpfs -o mode=1777 tmpfs "$R/tmp"',
        'mount -t tmpfs -o mode=755 tmpfs "$R/run"',
    ]
    for src, dst in binds.items():
        mounts.append(f'mkdir -p "$R/{dst}" && mount --bind "{src}" "$R/{dst}"')
    inner = (
        "set -eo pipefail\n"
        "export DEBIAN_FRONTEND=noninteractive DEBCONF_NONINTERACTIVE_SEEN=true\n"
        "export LC_ALL=C.UTF-8 LANG=C.UTF-8 PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root\n"
        + script
    )
    (BUILD / "step.sh").write_text(inner)
    if fakeroot:
        st = "/root/.fakeroot.state"
        load = f"-i {st} " if (ROOTFS / st.lstrip("/")).exists() else ""
        # Only record ownership. A real chown to an unmapped id fails with EINVAL
        # (not EPERM, which fakeroot would ignore) and breaks postinst scripts.
        chroot_cmd = (f'FAKEROOTDONTTRYCHOWN=1 chroot "$R" /usr/bin/fakeroot-sysv {load}-s {st} '
                      f'-- /bin/bash /build/step.sh')
    else:
        chroot_cmd = 'chroot "$R" /bin/bash /build/step.sh'
    outer = "\n".join(mounts) + "\n" + chroot_cmd + "\n"
    run(["unshare", "--user", "--map-root-user", "--mount", "--pid", "--net", "--fork",
         "--kill-child", "--", "bash", "-c", outer, "bash", str(ROOTFS)])


def rm_tree(path: Path) -> None:
    if path.exists():
        # Files made inside the namespace can be unwritable to us; remove as ns-root.
        run(["unshare", "--user", "--map-root-user", "rm", "-rf", "--one-file-system", str(path)])


# ---------------------------------------------------------------------- rootfs
def stage_rootfs() -> None:
    debs = debs_by_name()
    required = (WORK / "required-closure.txt").read_text().split()
    extras = [e.split("/", 1)[0] for e in (WORK / "extras.txt").read_text().split()]
    extras_spec = (WORK / "extras.txt").read_text().split()
    missing = [p for p in required + ["fakeroot", "libfakeroot"] if p not in debs]
    if missing:
        sys.exit(f"missing downloaded packages: {missing} (run the fetch stage)")

    rm_tree(ROOTFS)
    ROOTFS.mkdir(parents=True)
    for d in ("usr/bin", "usr/sbin", "usr/lib", "usr/lib64", "etc/apt/apt.conf.d",
              "var/lib/dpkg/info", "var/lib/dpkg/updates", "var/lib/apt/lists/partial",
              "var/cache/apt/archives/partial", "proc", "sys", "dev", "tmp", "run", "root", "build"):
        (ROOTFS / d).mkdir(parents=True, exist_ok=True)
    for link in ("bin", "sbin", "lib", "lib64"):
        (ROOTFS / link).symlink_to(f"usr/{link}")
    (ROOTFS / "var/lib/dpkg/status").write_text("")
    (ROOTFS / "var/lib/dpkg/available").write_text("")
    (ROOTFS / "var/lib/dpkg/arch").write_text("amd64\n")

    # Unpack the required set + fakeroot by hand so the chroot has a shell, dpkg
    # and fakeroot; dpkg then installs the same packages properly.
    first = sorted(set(required) | {"fakeroot", "libfakeroot"})
    log(f"extracting {len(first)} packages")
    for name in first:
        p1 = subprocess.Popen(["dpkg-deb", "--fsys-tarfile", str(debs[name])], stdout=subprocess.PIPE)
        subprocess.run(["tar", "-x", "-p", "--keep-directory-symlink", "-C", str(ROOTFS)],
                       stdin=p1.stdout, check=True)
        p1.stdout.close()
        if p1.wait() != 0:
            sys.exit(f"dpkg-deb failed for {name}")

    archives = ROOTFS / "var/cache/apt/archives"
    for deb in (APT / "cache" / "archives").glob("*.deb"):
        os.link(deb, archives / deb.name)
    for lst in (APT / "lib" / "lists").iterdir():
        if lst.is_file() and lst.name != "lock":
            shutil.copy2(lst, ROOTFS / "var/lib/apt/lists" / lst.name)
    (ROOTFS / "etc/apt/sources.list").write_text(SOURCES)
    (ROOTFS / "etc/apt/apt.conf.d/90cabletest-build").write_text(
        'APT::Install-Recommends "false";\nAPT::Sandbox::User "root";\n'
        'Acquire::Languages "none";\nDpkg::Use-Pty "false";\n')
    (ROOTFS / "etc/hostname").write_text("cabletest\n")
    (ROOTFS / "etc/hosts").write_text("127.0.0.1\tlocalhost\n127.0.1.1\tcabletest\n::1\tlocalhost ip6-localhost ip6-loopback\n")
    (ROOTFS / "etc/fstab").write_text("# live system: no fstab entries\n")
    (ROOTFS / "etc/machine-id").write_text("")

    def deb_paths(names):
        return " ".join(f"/var/cache/apt/archives/{debs[n].name}" for n in names if n in debs)

    core = ["base-passwd", "base-files", "dpkg"]
    libc = [n for n in ("libc6", "libc-bin") if n in debs]
    rest = [n for n in first if n not in core + libc]
    script = f"""
dpkg_i() {{ dpkg --force-depends --force-confdef --force-confold --install "$@"; }}
ln -sf mawk /usr/bin/awk 2>/dev/null || true
dpkg_i {deb_paths(['base-passwd'])}
dpkg_i {deb_paths(['base-files'])}
dpkg_i {deb_paths(['dpkg'])}
[ -e /etc/localtime ] || ln -sf /usr/share/zoneinfo/Etc/UTC /etc/localtime
dpkg_i {deb_paths(libc)}
printf '#!/bin/sh\\nexit 101\\n' > /usr/sbin/policy-rc.d; chmod 755 /usr/sbin/policy-rc.d
for i in 1 2 3 4 5; do
  dpkg --force-depends --force-confdef --force-confold --unpack {deb_paths(rest)} && break
done
dpkg --configure --pending --force-configure-any --force-depends
dpkg --configure -a
echo "== required set installed"
apt-get install -y --no-download --allow-downgrades {' '.join(extras_spec)}
apt-get clean
rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin
echo "== extras installed"
"""
    in_chroot(script)
    log("rootfs packages installed")
    stage_app()


# ------------------------------------------------------------------- app layer
def copy_tree(src: Path, dst: Path) -> None:
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(src)
        if "__pycache__" in rel.parts or path.suffix == ".pyc":
            continue
        target = dst / rel
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                target.unlink()
            shutil.copyfile(path, target)
            mode = 0o755 if (path.suffix in (".sh",) or "/bin/" in f"/{rel.as_posix()}"
                             or rel.parts[:2] in (("usr", "local"),)) else 0o644
            if rel.parts[:3] == ("usr", "local", "bin") or rel.parts[:2] == ("usr", "sbin"):
                mode = 0o755
            target.chmod(mode)


def stage_app() -> None:
    if not (ROOTFS / "usr/bin/python3").exists():
        sys.exit("rootfs is not built yet (run the rootfs stage)")
    # Stage the layer outside the rootfs and install it from inside fakeroot.
    # Never delete or replace rootfs files from out here: fakeroot's database
    # would keep the dead file's entry, and a new file that reuses the inode
    # would get the old file's type and mode in the squashfs.
    layer = BUILD / "app-layer"
    if layer.exists():
        shutil.rmtree(layer)
    copy_tree(APP_DIR / "cabletest", layer / "usr/lib/cabletest/cabletest")
    copy_tree(IMAGE_DIR / "overlay", layer)
    version = git_version()
    (layer / "usr/lib/cabletest/VERSION").write_text(version + "\n")
    script = """
rm -rf /usr/lib/cabletest
tar -C /build/app-layer -cf - . | tar -C / -xf - --no-same-owner --no-overwrite-dir --keep-directory-symlink
systemctl enable cabletest.service
systemctl set-default multi-user.target
systemctl mask getty@tty1.service
systemctl enable getty@tty2.service
for u in apt-daily.timer apt-daily-upgrade.timer e2scrub_all.timer e2scrub_reap.service \
         fstrim.timer systemd-timesyncd.service dpkg-db-backup.timer; do
  systemctl mask "$u" >/dev/null 2>&1 || true
done
rm -f /usr/sbin/policy-rc.d
passwd -d root >/dev/null
update-initramfs -u -k all
python3 -m compileall -q /usr/lib/cabletest
echo "== app layer done"
"""
    in_chroot(script)
    log(f"app layer installed ({version})")


def git_version() -> str:
    try:
        out = subprocess.run(["git", "-C", str(REPO), "describe", "--always", "--dirty", "--tags"],
                             capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        out = "nogit"
    return f"{time.strftime('%Y-%m-%d')} {out}"


# ------------------------------------------------------------------- squashfs
def stage_squash() -> None:
    BUILD.mkdir(parents=True, exist_ok=True)
    sq = BUILD / "filesystem.squashfs"
    if sq.exists():
        sq.unlink()
    script = """
mksquashfs / /build/filesystem.squashfs -noappend -comp zstd -Xcompression-level 19 -b 1M \
  -one-file-system -wildcards -e 'build' 'root/.fakeroot.state' 'root/.bash_history' \
  'var/cache/apt/archives/*.deb' 'var/log/*.log' 'tmp/*' 'boot/*' 2>&1 | tee /build/mksquashfs.log
if grep -i "skipping" /build/mksquashfs.log; then echo "mksquashfs skipped files" >&2; exit 1; fi
unsquashfs -lln /build/filesystem.squashfs > /build/squashfs-list.txt
"""
    in_chroot(script)
    verify_squashfs(BUILD / "squashfs-list.txt")
    if STAGE.exists():
        shutil.rmtree(STAGE)
    (STAGE / "live").mkdir(parents=True)
    (STAGE / "EFI/BOOT").mkdir(parents=True)
    (STAGE / "boot/grub").mkdir(parents=True)
    (STAGE / ".disk").mkdir(parents=True)
    (STAGE / "cabletest-results").mkdir(parents=True)
    shutil.move(str(sq), STAGE / "live/filesystem.squashfs")
    kernels = sorted((ROOTFS / "boot").glob("vmlinuz-*"))
    initrds = sorted((ROOTFS / "boot").glob("initrd.img-*"))
    if not kernels or not initrds:
        sys.exit("no kernel/initrd in rootfs/boot")
    shutil.copyfile(kernels[-1], STAGE / "live/vmlinuz")
    shutil.copyfile(initrds[-1], STAGE / "live/initrd.img")
    efi = {
        "EFI/BOOT/BOOTX64.EFI": "usr/lib/shim/shimx64.efi.signed",
        "EFI/BOOT/mmx64.efi": "usr/lib/shim/mmx64.efi.signed",
        "EFI/BOOT/grubx64.efi": "usr/lib/grub/x86_64-efi-signed/gcdx64.efi.signed",
    }
    for dst, src in efi.items():
        cand = BOOTCHAIN / src
        if not cand.exists():
            # shim-signed ships a "latest" symlink name on some versions
            alts = sorted(BOOTCHAIN.glob(f"{Path(src).parent}/*{Path(src).name.split('.')[0][:4]}*.signed"))
            if not alts:
                sys.exit(f"boot chain file not found: {src}")
            cand = alts[0]
        shutil.copyfile(cand.resolve(), STAGE / dst)
    shutil.copyfile(IMAGE_DIR / "grub.cfg", STAGE / "boot/grub/grub.cfg")
    (STAGE / ".disk/info").write_text(f"cabletest-live {git_version()}\n")
    dos_text(STAGE / "README.txt", (IMAGE_DIR / "STICK-README.txt").read_text())
    dos_text(STAGE / "cabletest-results/README.txt",
             "Test results are saved here: results.csv (one line per test) and one .txt\n"
             "report per test. Open results.csv in Excel.\n")
    kver = kernels[-1].name.removeprefix("vmlinuz-")
    log(f"stick files staged (kernel {kver}, squashfs "
        f"{(STAGE / 'live/filesystem.squashfs').stat().st_size / 2**20:.0f} MiB)")


def dos_text(path: Path, text: str) -> None:
    """Text for the FAT32 stick, with Windows line endings so any Notepad shows it right."""
    path.write_bytes(text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))


# Owner and mode that must come out of the build; a wrong one means fakeroot
# bookkeeping went astray (or the overlay lost an executable bit).
EXPECT = {
    "usr/local/bin/cabletest": "-rwxr-xr-x 0/0",
    "usr/local/bin/cabletest-font": "-rwxr-xr-x 0/0",
    "usr/lib/cabletest/VERSION": "-rw-r--r-- 0/0",
    "usr/lib/cabletest/cabletest/__main__.py": "-rw-r--r-- 0/0",
    "etc/systemd/system/cabletest.service": "-rw-r--r-- 0/0",
    "etc/shadow": "-rw-r----- 0/42",
    "usr/bin/su": "-rwsr-xr-x 0/0",
    "usr/lib/dbus-1.0/dbus-daemon-launch-helper": "-rwsr-xr-- 0/",
    "var/mail": "drwxrwsr-x 0/8",
}


def verify_squashfs(listing: Path) -> None:
    seen = {}
    for line in listing.read_text(errors="replace").splitlines():
        parts = line.split(None, 5)
        if len(parts) == 6 and parts[5].startswith("squashfs-root/"):
            seen[parts[5].removeprefix("squashfs-root/").split(" -> ")[0]] = f"{parts[0]} {parts[1]}"
    bad = [f"{path}: {seen.get(path, 'missing')} (want {want})"
           for path, want in EXPECT.items() if not seen.get(path, "").startswith(want)]
    if bad:
        sys.exit("squashfs check failed:\n  " + "\n  ".join(bad))
    log(f"squashfs check passed ({len(seen)} entries)")


# ---------------------------------------------------------------------- image
def write_mbr(img: Path, start_lba: int, sectors: int) -> None:
    def chs(lba: int) -> bytes:
        # out-of-range CHS: use the conventional 1023/254/63 marker
        return bytes([0xFE, 0xFF, 0xFF])
    entry = bytes([0x80]) + chs(start_lba) + bytes([0x0C]) + chs(start_lba + sectors - 1)
    entry += start_lba.to_bytes(4, "little") + sectors.to_bytes(4, "little")
    sig = hashlib.sha256(img.name.encode() + str(time.time()).encode()).digest()[:4]
    with open(img, "r+b") as f:
        f.seek(440)
        f.write(sig + b"\0\0")
        f.write(entry + bytes(48))
        f.write(b"\x55\xaa")


def stage_image() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    total = sum(p.stat().st_size for p in STAGE.rglob("*") if p.is_file())
    part_mib = int(total / 2**20 * 1.08) + 96
    start = 2048
    sectors = part_mib * 2048
    img = BUILD / "cabletest-live.img"
    with open(img, "wb") as f:
        f.truncate((start + sectors) * 512)
    write_mbr(img, start, sectors)
    files = " ".join(f"'/build/stage/{p.name}'" for p in sorted(STAGE.iterdir()))
    script = f"""
export MTOOLS_SKIP_CHECK=1
mkfs.fat -F 32 -n {LABEL} -h {start} --offset {start} /build/cabletest-live.img {sectors // 2} >/dev/null
mcopy -s -m -i /build/cabletest-live.img@@{start * 512} {files} ::/
mdir -i /build/cabletest-live.img@@{start * 512} -/ ::/ | tail -3
"""
    in_chroot(script, fakeroot=False, extra_binds={str(STAGE): "build/stage"})
    stamp = time.strftime("%Y%m%d")
    final_img = OUT / f"cabletest-live-{stamp}.img"
    final_zip = OUT / f"cabletest-live-{stamp}-files.zip"
    log(f"copying image to {final_img}")
    shutil.copyfile(img, final_img)
    log(f"writing {final_zip}")
    with zipfile.ZipFile(final_zip, "w") as z:
        for p in sorted(STAGE.rglob("*")):
            arc = p.relative_to(STAGE).as_posix()
            if p.is_dir():
                z.write(p, arc + "/")
            else:
                comp = zipfile.ZIP_STORED if p.suffix in (".squashfs", ".img") or p.name == "vmlinuz" \
                    else zipfile.ZIP_DEFLATED
                z.write(p, arc, compress_type=comp)
    shutil.copyfile(WORK / "manifest.txt", OUT / f"cabletest-live-{stamp}-packages.txt")
    sums = []
    for p in (final_img, final_zip):
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        sums.append(f"{h.hexdigest()}  {p.name}")
    (OUT / f"cabletest-live-{stamp}.sha256").write_text("\n".join(sums) + "\n")
    log(f"done: {final_img.name} ({final_img.stat().st_size / 2**20:.0f} MiB), {final_zip.name}")


STAGES = {
    "fetch": stage_fetch,
    "rootfs": stage_rootfs,
    "app": stage_app,
    "squash": stage_squash,
    "image": stage_image,
}


def main(argv: list[str]) -> None:
    stages = argv or ["all"]
    if stages == ["all"]:
        stages = ["fetch", "rootfs", "squash", "image"]
    for s in stages:
        if s not in STAGES:
            sys.exit(f"unknown stage {s!r}; choose from {', '.join(STAGES)} or all")
    WORK.mkdir(parents=True, exist_ok=True)
    for s in stages:
        t = time.time()
        log(f"=== stage {s}")
        STAGES[s]()
        log(f"=== stage {s} finished in {time.time() - t:.0f}s")


if __name__ == "__main__":
    main(sys.argv[1:])
