#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════════════╗
║  PacBox — Isolated Package Manager for Arch Linux                           ║
║  Version: 3.0.0                                                             ║
║                                                                             ║
║  Installs packages to ANY user-specified partition or path via              ║
║  systemd-nspawn containers, completely isolated from the host system.       ║
║                                                                             ║
║  Key differences from vanilla pacman:                                       ║
║    • Each container lives on its own path/partition                         ║
║    • Multiple independent containers (one per game drive, media drive, etc) ║
║    • Desktop integration via wrapper scripts                                ║
║    • Full VTE terminal inside each container                                ║
║    • Snapshot / rollback support                                            ║
╚══════════════════════════════════════════════════════════════════════════════╝

Runtime dependencies (Arch packages):
  python-gobject  gtk4  libadwaita  vte4  python-psutil
  systemd  polkit  arch-install-scripts  rsync

Optional:
  yay / paru  (AUR support)
  btrfs-progs (btrfs snapshots instead of rsync)
"""

# ─────────────────────────────── stdlib ──────────────────────────────────────
import os
import sys
import json
import subprocess
import threading
import logging
import pathlib
import shutil
import re
import time
import hashlib
import textwrap
from dataclasses import dataclass, field, asdict
from typing import Optional, List, Callable, Dict, Any, Tuple
from enum import Enum, auto

# ─────────────────────────────── GObject / GTK ───────────────────────────────
import gi
gi.require_version("Gtk",  "4.0")
gi.require_version("Adw",  "1")
gi.require_version("Vte",  "3.91")

from gi.repository import (
    Gtk, Adw, Gio, Vte,
    GLib, Gdk, GObject, Pango
)

# ══════════════════════════════════════════════════════════════════════════════
# CONSTANTS
# ══════════════════════════════════════════════════════════════════════════════

APP_ID      = "org.pacbox.PacBox"
APP_VERSION = "3.0.0"
APP_NAME    = "PacBox"

CONFIG_DIR    = pathlib.Path.home() / ".config"  / "pacbox"
DATA_DIR      = pathlib.Path.home() / ".local"   / "share" / "pacbox"
LOG_FILE      = CONFIG_DIR / "pacbox.log"
CONTAINERS_DB = CONFIG_DIR / "containers.json"

HOST_APPS_DIR = pathlib.Path.home() / ".local" / "share" / "applications"
HOST_BIN_DIR  = pathlib.Path.home() / ".local" / "bin"

# ── CSS ───────────────────────────────────────────────────────────────────────
APP_CSS = """
/* ── Typography ── */
.mono { font-family: "JetBrains Mono", "Cascadia Code", monospace; font-size: 13px; }
.title-hero { font-size: 28px; font-weight: 900; letter-spacing: -1px; }

/* ── Status badges ── */
.badge-ready    { background: rgba(0,200,100,.15); color: #00e068;
                  border-radius: 20px; padding: 2px 10px; font-size: 11px; font-weight: bold; }
.badge-error    { background: rgba(255,80,80,.15);  color: #ff5050;
                  border-radius: 20px; padding: 2px 10px; font-size: 11px; font-weight: bold; }
.badge-init     { background: rgba(255,200,0,.15);  color: #ffc800;
                  border-radius: 20px; padding: 2px 10px; font-size: 11px; font-weight: bold; }
.badge-missing  { background: rgba(150,150,150,.15); color: #999;
                  border-radius: 20px; padding: 2px 10px; font-size: 11px; font-weight: bold; }

/* ── Sidebar ── */
.sidebar-nav     { background: rgba(0,0,0,.12); }
.nav-item        { border-radius: 8px; margin: 2px 0; }
.nav-item:hover  { background: rgba(255,255,255,.08); }

/* ── Cards ── */
.card-surface { background: rgba(255,255,255,.05);
                border-radius: 12px; border: 1px solid rgba(255,255,255,.07); }

/* ── Terminal ── */
.terminal-bar { background: rgba(0,0,0,.4); padding: 4px 12px; }

/* ── File manager ── */
.dir-row  { color: @accent_color; font-weight: 600; }
.file-row { opacity: .9; }

/* ── Progress overlay ── */
.progress-overlay { background: rgba(0,0,0,.55); border-radius: 12px; padding: 24px; }

/* ── Accent buttons ── */
.destructive-pill { border-radius: 20px; }
.suggested-pill   { border-radius: 20px; }
"""

# ══════════════════════════════════════════════════════════════════════════════
# DATA MODELS
# ══════════════════════════════════════════════════════════════════════════════

class ContainerStatus(Enum):
    MISSING      = "missing"
    INITIALIZING = "initializing"
    READY        = "ready"
    ERROR        = "error"
    UPDATING     = "updating"

STATUS_LABELS = {
    ContainerStatus.MISSING:      ("Missing",      "badge-missing"),
    ContainerStatus.INITIALIZING: ("Initializing…","badge-init"),
    ContainerStatus.READY:        ("Ready",         "badge-ready"),
    ContainerStatus.ERROR:        ("Error",         "badge-error"),
    ContainerStatus.UPDATING:     ("Updating…",     "badge-init"),
}

@dataclass
class PartitionInfo:
    name:       str
    path:       str
    size:       str
    fstype:     str
    mountpoint: Optional[str]
    removable:  bool
    label:      str = ""

@dataclass
class ContainerConfig:
    """Persisted metadata for one container instance."""
    name:        str
    root:        str          # absolute path to the container root
    aur_helper:  str = "yay"
    share_cache: bool = True
    created_at:  float = field(default_factory=time.time)
    notes:       str = ""

@dataclass
class FileItem:
    name:         str
    path:         str          # path INSIDE the container (e.g. /usr/bin)
    is_dir:       bool
    size:         int
    modified:     float
    icon_name:    str

@dataclass
class PackageInfo:
    name:        str
    version:     str
    description: str
    source:      str           # "official" | "aur"
    installed:   bool

# ══════════════════════════════════════════════════════════════════════════════
# SYSTEM UTILITIES
# ══════════════════════════════════════════════════════════════════════════════

class SystemUtils:
    """Low-level helpers: run commands, detect storage, etc."""

    @staticmethod
    def run(cmd: List[str],
            cwd:     Optional[str]           = None,
            capture: bool                    = True,
            env:     Optional[Dict[str,str]] = None,
            timeout: Optional[int]           = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                cmd, cwd=cwd, capture_output=capture, text=True,
                env={**os.environ, **(env or {})},
                timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(cmd, 1, "", "Command timed out")
        except Exception as exc:
            return subprocess.CompletedProcess(cmd, 1, "", str(exc))

    @staticmethod
    def run_async(cmd:      List[str],
                  callback: Callable,
                  cwd:      Optional[str] = None) -> None:
        def _worker():
            result = SystemUtils.run(cmd, cwd)
            GLib.idle_add(callback, result)
        threading.Thread(target=_worker, daemon=True).start()

    @staticmethod
    def detect_partitions() -> List[PartitionInfo]:
        """Return every block-device partition visible to lsblk."""
        result = SystemUtils.run(
            ["lsblk", "-J", "-o", "NAME,PATH,SIZE,FSTYPE,MOUNTPOINT,TYPE,RM,LABEL"]
        )
        parts: List[PartitionInfo] = []
        if result.returncode != 0:
            return parts

        def _walk(devices: list) -> None:
            for dev in devices:
                if dev.get("type") == "part":
                    parts.append(PartitionInfo(
                        name       = dev.get("name", ""),
                        path       = dev.get("path", ""),
                        size       = dev.get("size", "?"),
                        fstype     = dev.get("fstype") or "unknown",
                        mountpoint = dev.get("mountpoint"),
                        removable  = bool(dev.get("rm", False)),
                        label      = dev.get("label") or "",
                    ))
                for child in dev.get("children", []):
                    _walk([child])

        try:
            data = json.loads(result.stdout)
            _walk(data.get("blockdevices", []))
        except (json.JSONDecodeError, TypeError, KeyError):
            pass
        return parts

    @staticmethod
    def disk_usage(path: str) -> Dict[str, int]:
        try:
            s = shutil.disk_usage(path)
            return {"total": s.total, "used": s.used, "free": s.free}
        except Exception:
            return {"total": 0, "used": 0, "free": 0}

    @staticmethod
    def human(n: int) -> str:
        for unit in ("B","KB","MB","GB","TB"):
            if n < 1024:
                return f"{n:.1f} {unit}"
            n /= 1024
        return f"{n:.1f} PB"

    @staticmethod
    def ensure(path: pathlib.Path) -> None:
        path.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def tool_exists(name: str) -> bool:
        return shutil.which(name) is not None

# ══════════════════════════════════════════════════════════════════════════════
# CONTAINER REGISTRY  (multi-container management)
# ══════════════════════════════════════════════════════════════════════════════

class ContainerRegistry:
    """
    Stores the list of all PacBox containers (name → root path, options).
    Persisted to ~/.config/pacbox/containers.json.
    """

    def __init__(self):
        SystemUtils.ensure(CONFIG_DIR)
        self._data: List[ContainerConfig] = []
        self._load()

    def _load(self) -> None:
        if CONTAINERS_DB.exists():
            try:
                raw = json.loads(CONTAINERS_DB.read_text())
                self._data = [ContainerConfig(**d) for d in raw]
            except Exception:
                self._data = []

    def save(self) -> None:
        CONTAINERS_DB.write_text(
            json.dumps([asdict(c) for c in self._data], indent=2)
        )

    def all(self) -> List[ContainerConfig]:
        return list(self._data)

    def get(self, name: str) -> Optional[ContainerConfig]:
        return next((c for c in self._data if c.name == name), None)

    def add(self, cfg: ContainerConfig) -> None:
        self._data = [c for c in self._data if c.name != cfg.name]
        self._data.append(cfg)
        self.save()

    def remove(self, name: str) -> None:
        self._data = [c for c in self._data if c.name != name]
        self.save()

    def update(self, cfg: ContainerConfig) -> None:
        self.add(cfg)

# ══════════════════════════════════════════════════════════════════════════════
# CONTAINER ENGINE
# ══════════════════════════════════════════════════════════════════════════════

class ContainerEngine:
    """
    Manages ONE container instance (one root path).
    All package operations happen inside systemd-nspawn.
    """

    def __init__(self, cfg: ContainerConfig):
        self.cfg    = cfg
        self.root   = pathlib.Path(cfg.root)
        self.status = ContainerStatus.MISSING
        self._probe()

    # ── status ────────────────────────────────────────────────────────────────

    def _probe(self) -> None:
        if not self.root.exists():
            self.status = ContainerStatus.MISSING
        elif (self.root / "usr" / "bin" / "pacman").exists():
            self.status = ContainerStatus.READY
        else:
            self.status = ContainerStatus.ERROR

    def is_ready(self) -> bool:
        self._probe()
        return self.status == ContainerStatus.READY

    # ── nspawn helpers ────────────────────────────────────────────────────────

    def _nspawn_base(self,
                     extra_binds: Optional[List[str]] = None,
                     as_user:     Optional[str]       = None) -> List[str]:
        """Build the systemd-nspawn prefix with all required binds."""
        uid  = os.getuid()
        xdg  = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        home = f"/home/{os.environ.get('USER','user')}"

        binds = [
            "--bind=/tmp",
            f"--bind={xdg}",
            "--bind=/dev",
            "--bind=/proc",
            "--bind=/sys",
            "--bind=/etc/resolv.conf",
            "--bind=/etc/localtime",
        ]
        if self.cfg.share_cache and pathlib.Path("/var/cache/pacman").exists():
            binds.append("--bind=/var/cache/pacman")
        if extra_binds:
            binds.extend(f"--bind={b}" for b in extra_binds)

        cmd = [
            "pkexec", "systemd-nspawn",
            "-D", str(self.root),
            "--register=no",
            "--keep-unit",
            "--timezone=off",
        ]
        if as_user:
            cmd += [f"--user={as_user}"]
        return cmd + binds

    def _env_args(self) -> List[str]:
        """Environment variables forwarded into the container."""
        user = os.environ.get("USER", "user")
        uid  = os.getuid()
        pairs = {
            "DISPLAY":         os.environ.get("DISPLAY", ":0"),
            "WAYLAND_DISPLAY": os.environ.get("WAYLAND_DISPLAY", ""),
            "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}"),
            "HOME":            f"/home/{user}",
            "USER":            user,
            "TERM":            "xterm-256color",
            "LANG":            os.environ.get("LANG", "en_US.UTF-8"),
        }
        for k in ("XDG_SESSION_TYPE","XDG_CURRENT_DESKTOP","DBUS_SESSION_BUS_ADDRESS"):
            if k in os.environ:
                pairs[k] = os.environ[k]
        args = []
        for k, v in pairs.items():
            if v:
                args += ["-E", f"{k}={v}"]
        return args

    # ── initialization ────────────────────────────────────────────────────────

    def initialize(self, progress_cb: Callable[[str], None],
                         done_cb:     Callable[[bool, str], None]) -> None:
        """
        Bootstrap a minimal Arch Linux root at self.root using pacstrap.
        Runs in a background thread; uses GLib.idle_add for UI callbacks.
        """
        def _run():
            def _progress(msg: str) -> None:
                GLib.idle_add(progress_cb, msg)

            self.status = ContainerStatus.INITIALIZING
            _progress("Creating target directory…")
            SystemUtils.ensure(self.root)

            if (self.root / "usr" / "bin" / "pacman").exists():
                self.status = ContainerStatus.READY
                GLib.idle_add(done_cb, True, "Container already initialized.")
                return

            # ── Step 1: pacstrap ──────────────────────────────────────────────
            pkgs = ["base", "base-devel", "pacman", "file",
                    "sudo", "git", "wget", "curl", "ca-certificates"]
            helper = self.cfg.aur_helper
            if helper == "yay":
                pkgs.append("go")
            elif helper == "paru":
                pkgs.append("rust")

            _progress(f"Running pacstrap (this will take a while)…")
            r = SystemUtils.run(
                ["pkexec", "pacstrap", "-K", "-c", str(self.root)] + pkgs,
                timeout=1800
            )
            if r.returncode != 0:
                self.status = ContainerStatus.ERROR
                GLib.idle_add(done_cb, False,
                              f"pacstrap failed:\n{r.stderr or r.stdout or 'unknown error'}")
                return

            # ── Step 2: copy mirrorlist ───────────────────────────────────────
            _progress("Configuring pacman mirrorlist…")
            SystemUtils.run([
                "pkexec", "cp",
                "/etc/pacman.d/mirrorlist",
                str(self.root / "etc" / "pacman.d" / "mirrorlist")
            ])

            # ── Step 3: pacman keyring ────────────────────────────────────────
            _progress("Initializing pacman keyring…")
            SystemUtils.run(
                self._nspawn_base() + [
                    "/bin/bash", "-c",
                    "pacman-key --init && pacman-key --populate archlinux"
                ],
                timeout=300
            )

            # ── Step 4: create matching user ──────────────────────────────────
            _progress("Creating user inside container…")
            user = os.environ.get("USER", "user")
            uid  = os.getuid()
            SystemUtils.run(
                self._nspawn_base() + [
                    "/bin/bash", "-c",
                    (f"id {user} &>/dev/null || "
                     f"useradd -m -u {uid} -G wheel '{user}' ; "
                     f"echo '%wheel ALL=(ALL) NOPASSWD: ALL' "
                     f"> /etc/sudoers.d/wheel-nopass")
                ],
                timeout=60
            )

            # ── Step 5: AUR helper ────────────────────────────────────────────
            if helper not in ("none", ""):
                _progress(f"Installing AUR helper ({helper})…")
                self._install_aur_helper(helper)

            self.status = ContainerStatus.READY
            GLib.idle_add(done_cb, True, "Container initialized successfully.")

        threading.Thread(target=_run, daemon=True).start()

    def _install_aur_helper(self, helper: str) -> None:
        user = os.environ.get("USER", "user")
        clone_url = {
            "yay":  "https://aur.archlinux.org/yay.git",
            "paru": "https://aur.archlinux.org/paru.git",
        }.get(helper)
        if not clone_url:
            return
        script = (
            f"cd /tmp && rm -rf {helper} && "
            f"git clone {clone_url} && "
            f"cd {helper} && makepkg -si --noconfirm"
        )
        SystemUtils.run(
            self._nspawn_base(as_user=user) + ["/bin/bash", "-c", script],
            timeout=600
        )

    # ── package operations ────────────────────────────────────────────────────

    def update(self, done_cb: Callable[[bool, str], None]) -> None:
        def _run():
            self.status = ContainerStatus.UPDATING
            r = SystemUtils.run(
                self._nspawn_base() + ["pacman", "-Syu", "--noconfirm"],
                timeout=1800
            )
            self.status = ContainerStatus.READY
            GLib.idle_add(done_cb, r.returncode == 0, r.stdout + "\n" + r.stderr)
        threading.Thread(target=_run, daemon=True).start()

    def install_packages(self, packages: List[str],
                               done_cb:  Callable[[bool, str], None]) -> None:
        def _run():
            official, aur = [], []
            for pkg in packages:
                r = SystemUtils.run(
                    self._nspawn_base() + ["pacman", "-Si", pkg],
                    timeout=30
                )
                (official if r.returncode == 0 else aur).append(pkg)

            out_parts = []

            if official:
                r = SystemUtils.run(
                    self._nspawn_base() + ["pacman", "-S", "--noconfirm"] + official,
                    timeout=600
                )
                out_parts.append(r.stdout + "\n" + r.stderr)

            if aur and self.cfg.aur_helper not in ("none", ""):
                user = os.environ.get("USER", "user")
                r = SystemUtils.run(
                    self._nspawn_base(as_user=user) +
                    [self.cfg.aur_helper, "-S", "--noconfirm"] + aur,
                    timeout=900
                )
                out_parts.append(r.stdout + "\n" + r.stderr)

            combined = "\n".join(out_parts)
            success  = "error" not in combined.lower() and \
                       "failed" not in combined.lower()
            GLib.idle_add(done_cb, success, combined)
        threading.Thread(target=_run, daemon=True).start()

    def remove_package(self, pkg: str,
                            done_cb: Callable[[bool, str], None]) -> None:
        def _run():
            r = SystemUtils.run(
                self._nspawn_base() + ["pacman", "-Rns", "--noconfirm", pkg],
                timeout=300
            )
            GLib.idle_add(done_cb, r.returncode == 0, r.stderr or r.stdout)
        threading.Thread(target=_run, daemon=True).start()

    def search_packages(self, query: str,
                              done_cb: Callable[[List[PackageInfo]], None]) -> None:
        def _run():
            results: List[PackageInfo] = []

            r = SystemUtils.run(
                self._nspawn_base() + ["pacman", "-Ss", query],
                timeout=60
            )
            if r.returncode == 0:
                results.extend(_parse_pacman_search(r.stdout, "official"))

            if self.cfg.aur_helper not in ("none", ""):
                user = os.environ.get("USER", "user")
                r = SystemUtils.run(
                    self._nspawn_base(as_user=user) +
                    [self.cfg.aur_helper, "-Ss", query],
                    timeout=60
                )
                if r.returncode == 0:
                    results.extend(_parse_pacman_search(r.stdout, "aur"))

            GLib.idle_add(done_cb, results)
        threading.Thread(target=_run, daemon=True).start()

    def list_installed(self, done_cb: Callable[[List[PackageInfo]], None]) -> None:
        def _run():
            r = SystemUtils.run(
                self._nspawn_base() + ["pacman", "-Q"],
                timeout=30
            )
            pkgs = []
            if r.returncode == 0:
                for line in r.stdout.strip().splitlines():
                    p = line.split()
                    if len(p) >= 2:
                        pkgs.append(PackageInfo(
                            name=p[0], version=p[1],
                            description="", source="installed", installed=True
                        ))
            GLib.idle_add(done_cb, pkgs)
        threading.Thread(target=_run, daemon=True).start()

    # ── snapshot ──────────────────────────────────────────────────────────────

    def snapshot(self, tag: str, done_cb: Callable[[bool, str], None]) -> None:
        """Create a snapshot via btrfs subvolume (preferred) or rsync fallback."""
        def _run():
            snap_dir = self.root.parent / "pacbox-snapshots"
            snap_name = f"{self.root.name}_{tag}_{int(time.time())}"
            snap_path = snap_dir / snap_name

            # try btrfs first
            r = SystemUtils.run(
                ["pkexec", "btrfs", "subvolume", "snapshot",
                 str(self.root), str(snap_path)],
                timeout=120
            )
            if r.returncode != 0:
                # fallback to rsync
                SystemUtils.run(["pkexec", "mkdir", "-p", str(snap_dir)])
                r = SystemUtils.run(
                    ["pkexec", "rsync", "-aHAX", "--delete",
                     str(self.root) + "/", str(snap_path) + "/"],
                    timeout=3600
                )
            ok  = r.returncode == 0
            msg = str(snap_path) if ok else (r.stderr or "snapshot failed")
            GLib.idle_add(done_cb, ok, msg)
        threading.Thread(target=_run, daemon=True).start()

    # ── desktop export ────────────────────────────────────────────────────────

    def export_apps(self) -> Tuple[int, List[str]]:
        """
        Scan /usr/share/applications inside the container and create
        wrapper .desktop files + launcher scripts on the host.
        Returns (count_exported, list_of_names).
        """
        SystemUtils.ensure(HOST_APPS_DIR)
        SystemUtils.ensure(HOST_BIN_DIR)

        prefix      = f"pacbox-{self.root.name}"
        apps_dir    = self.root / "usr" / "share" / "applications"
        exported    = []

        if not apps_dir.exists():
            return 0, []

        for desktop in apps_dir.glob("*.desktop"):
            try:
                content  = desktop.read_text(errors="replace")
                lines    = content.splitlines(keepends=True)
                new_lines: List[str] = []
                exec_cmd = ""
                app_stem = desktop.stem

                for line in lines:
                    if line.startswith("Exec="):
                        raw = line.split("=", 1)[1].strip()
                        raw = raw.replace("pkexec ", "").replace("sudo ", "")
                        exec_cmd = re.sub(r"%[a-zA-Z]", "", raw).strip()
                        wrapper  = self._write_wrapper(app_stem, exec_cmd, prefix)
                        new_lines.append(f"Exec={wrapper} %U\n")
                    elif line.startswith("Name="):
                        app_name = line.split("=", 1)[1].strip()
                        new_lines.append(f"Name=[📦] {app_name}\n")
                    elif line.startswith("TryExec="):
                        new_lines.append("")   # skip TryExec – wrapper handles it
                    else:
                        new_lines.append(line)

                host_desktop = HOST_APPS_DIR / f"{prefix}_{app_stem}.desktop"
                host_desktop.write_text("".join(new_lines))
                exported.append(app_stem)

            except Exception as exc:
                logging.warning("export %s: %s", desktop.name, exc)

        SystemUtils.run(["update-desktop-database", str(HOST_APPS_DIR)])
        return len(exported), exported

    def _write_wrapper(self, app: str, exec_cmd: str, prefix: str) -> str:
        uid    = os.getuid()
        user   = os.environ.get("USER", "user")
        w_path = HOST_BIN_DIR / f"{prefix}_{app}"
        script = textwrap.dedent(f"""\
            #!/bin/bash
            # PacBox launcher — {app}
            # Container: {self.root}
            exec pkexec systemd-nspawn \\
                -D "{self.root}" --register=no \\
                --bind=/tmp \\
                --bind={os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")} \\
                --bind=/dev --bind=/proc --bind=/sys \\
                --bind=/etc/resolv.conf --bind=/etc/localtime \\
                -E DISPLAY="{os.environ.get('DISPLAY',':0')}" \\
                -E WAYLAND_DISPLAY="{os.environ.get('WAYLAND_DISPLAY','')}" \\
                -E XDG_RUNTIME_DIR="{os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{uid}')}" \\
                -E HOME="/home/{user}" -E USER="{user}" \\
                --user="{user}" \\
                /bin/bash -lc 'exec {exec_cmd} "$@"' -- "$@"
        """)
        w_path.write_text(script)
        w_path.chmod(0o755)
        return str(w_path)

    def remove_exports(self) -> None:
        prefix = f"pacbox-{self.root.name}"
        for f in HOST_APPS_DIR.glob(f"{prefix}_*.desktop"):
            f.unlink(missing_ok=True)
        for f in HOST_BIN_DIR.glob(f"{prefix}_*"):
            f.unlink(missing_ok=True)
        SystemUtils.run(["update-desktop-database", str(HOST_APPS_DIR)])


# ══════════════════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def _parse_pacman_search(output: str, source: str) -> List[PackageInfo]:
    """Parse `pacman -Ss` or `yay -Ss` output."""
    results: List[PackageInfo] = []
    current: Optional[PackageInfo] = None
    for line in output.splitlines():
        if line.startswith("    ") or line.startswith("\t"):
            if current:
                current.description = line.strip()
        else:
            if current:
                results.append(current)
                current = None
            m = re.match(r"^[^\s/]*/([^\s]+)\s+([^\s]+)", line)
            if m:
                current = PackageInfo(
                    name=m.group(1), version=m.group(2),
                    description="", source=source, installed=False
                )
    if current:
        results.append(current)
    return results


# ══════════════════════════════════════════════════════════════════════════════
# GObject LIST MODELS
# ══════════════════════════════════════════════════════════════════════════════

class FileItemModel(GObject.Object):
    __gtype_name__ = "FileItemModel"
    name     = GObject.Property(type=str,  default="")
    path     = GObject.Property(type=str,  default="")
    is_dir   = GObject.Property(type=bool, default=False)
    size_str = GObject.Property(type=str,  default="")
    mod_str  = GObject.Property(type=str,  default="")
    icon     = GObject.Property(type=str,  default="text-x-generic-symbolic")

    def __init__(self, item: FileItem):
        super().__init__()
        self.name     = item.name
        self.path     = item.path
        self.is_dir   = item.is_dir
        self.size_str = "—" if item.is_dir else SystemUtils.human(item.size)
        self.mod_str  = (time.strftime("%Y-%m-%d %H:%M", time.localtime(item.modified))
                         if item.modified else "—")
        self.icon     = item.icon_name


class PkgModel(GObject.Object):
    __gtype_name__ = "PkgModel"
    name    = GObject.Property(type=str,  default="")
    version = GObject.Property(type=str,  default="")
    desc    = GObject.Property(type=str,  default="")
    source  = GObject.Property(type=str,  default="")
    inst    = GObject.Property(type=bool, default=False)

    def __init__(self, info: PackageInfo):
        super().__init__()
        self.name    = info.name
        self.version = info.version
        self.desc    = info.description or "No description"
        self.source  = info.source
        self.inst    = info.installed


# ══════════════════════════════════════════════════════════════════════════════
# UI HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def _lbl(text: str, css: str = "", xalign: float = 0.0,
         wrap: bool = False) -> Gtk.Label:
    w = Gtk.Label(label=text, xalign=xalign)
    if css:
        for c in css.split():
            w.add_css_class(c)
    if wrap:
        w.set_wrap(True)
        w.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    return w


def _btn(label: str, css: str = "", icon: str = "") -> Gtk.Button:
    if icon:
        b = Gtk.Button.new_from_icon_name(icon)
        b.set_tooltip_text(label)
    else:
        b = Gtk.Button(label=label)
    for c in css.split():
        b.add_css_class(c)
    return b


def _hbox(spacing: int = 8) -> Gtk.Box:
    return Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=spacing)


def _vbox(spacing: int = 8) -> Gtk.Box:
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)


def _separator_h() -> Gtk.Separator:
    return Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)


def _separator_v() -> Gtk.Separator:
    return Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)


# ══════════════════════════════════════════════════════════════════════════════
# CONTAINER CARD  (sidebar item)
# ══════════════════════════════════════════════════════════════════════════════

class ContainerCard(Gtk.Box):
    """A clickable card in the sidebar representing one container."""

    def __init__(self, cfg: ContainerConfig,
                       on_select: Callable[["ContainerCard"], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.cfg       = cfg
        self.on_select = on_select
        self._build()

    def _build(self):
        self.add_css_class("card-surface")
        self.set_margin_bottom(6)

        inner = _vbox(4)
        inner.set_margin_top(10)
        inner.set_margin_bottom(10)
        inner.set_margin_start(12)
        inner.set_margin_end(12)

        top = _hbox(8)
        self.name_lbl   = _lbl(self.cfg.name, "accent")
        self.status_lbl = Gtk.Label(label="…")
        self.status_lbl.set_halign(Gtk.Align.END)
        self.status_lbl.set_hexpand(True)
        top.append(self.name_lbl)
        top.append(self.status_lbl)
        inner.append(top)

        self.path_lbl = _lbl(self.cfg.root, "mono dim-label")
        self.path_lbl.set_ellipsize(Pango.EllipsizeMode.START)
        inner.append(self.path_lbl)

        self.disk_lbl = _lbl("", "dim-label")
        inner.append(self.disk_lbl)

        self.append(inner)

        gesture = Gtk.GestureClick()
        gesture.connect("pressed", lambda *_: self.on_select(self))
        self.add_controller(gesture)

    def refresh_status(self, status: ContainerStatus) -> None:
        text, css = STATUS_LABELS[status]
        self.status_lbl.set_text(text)
        for old in ("badge-ready","badge-error","badge-init","badge-missing"):
            self.status_lbl.remove_css_class(old)
        self.status_lbl.add_css_class(css)

    def refresh_disk(self, root: str) -> None:
        usage = SystemUtils.disk_usage(root)
        if usage["total"] > 0:
            pct = usage["used"] / usage["total"] * 100
            self.disk_lbl.set_text(
                f"{SystemUtils.human(usage['used'])} / "
                f"{SystemUtils.human(usage['total'])} ({pct:.0f}%)"
            )


# ══════════════════════════════════════════════════════════════════════════════
# PAGE: SETUP / ADD CONTAINER
# ══════════════════════════════════════════════════════════════════════════════

class SetupPage(Gtk.Box):
    """
    Wizard for creating a new container on a user-chosen partition / path.
    This is the core UX that differentiates PacBox from raw pacman.
    """

    def __init__(self, registry: ContainerRegistry,
                       on_done: Callable[[ContainerConfig], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.registry   = registry
        self.on_done    = on_done
        self.partitions: List[PartitionInfo] = []
        self._build()

    def _build(self):
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        tv.add_top_bar(hb)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)

        outer = _vbox(0)
        outer.set_halign(Gtk.Align.CENTER)
        outer.set_valign(Gtk.Align.CENTER)
        outer.set_margin_top(48)
        outer.set_margin_bottom(48)
        outer.set_margin_start(48)
        outer.set_margin_end(48)
        outer.set_size_request(520, -1)

        # ── Hero ─────────────────────────────────────────────────────────────
        hero = _vbox(8)
        hero.set_halign(Gtk.Align.CENTER)
        hero.set_margin_bottom(32)

        icon_lbl = _lbl("📦", xalign=0.5)
        icon_lbl.set_markup('<span size="xx-large">📦</span>')
        icon_lbl.set_halign(Gtk.Align.CENTER)
        hero.append(icon_lbl)

        t = _lbl("New Container", "title-hero", xalign=0.5)
        t.set_halign(Gtk.Align.CENTER)
        hero.append(t)

        sub = _lbl(
            "Choose exactly where packages will be installed.\n"
            "Each container is completely isolated from your host system.",
            "dim-label", xalign=0.5, wrap=True
        )
        sub.set_halign(Gtk.Align.CENTER)
        sub.set_justify(Gtk.Justification.CENTER)
        hero.append(sub)
        outer.append(hero)

        # ── Container name ────────────────────────────────────────────────────
        grp1 = Adw.PreferencesGroup(title="Container Name")
        self.name_entry = Adw.EntryRow(title="Name (e.g. games, media, dev)")
        grp1.add(self.name_entry)
        outer.append(grp1)
        outer.append(_separator_h())

        # ── Storage location ──────────────────────────────────────────────────
        grp2 = Adw.PreferencesGroup(title="Storage Location")
        grp2.set_description(
            "Pick an existing partition OR type any path. "
            "The container will be self-contained in that directory — "
            "nothing is installed to your host root filesystem."
        )

        # Partition picker
        self.part_row = Adw.ActionRow(
            title="Detected Partitions",
            subtitle="Click 'Scan' to detect block devices"
        )
        self.scan_btn = _btn("Scan", "pill")
        self.scan_btn.connect("clicked", self._scan_partitions)
        self.part_row.add_suffix(self.scan_btn)

        # Partition dropdown (rebuilt after scan)
        self.part_dd = Gtk.DropDown.new(Gtk.StringList.new(["(scan first…)"]), None)
        self.part_dd.connect("notify::selected", self._on_part_selected)
        self.part_row.add_suffix(self.part_dd)
        grp2.add(self.part_row)

        # Manual path entry
        self.path_entry = Adw.EntryRow(title="Target Path")
        self.path_entry.set_text("")
        grp2.add(self.path_entry)
        outer.append(grp2)
        outer.append(_separator_h())

        # ── Options ───────────────────────────────────────────────────────────
        grp3 = Adw.PreferencesGroup(title="Options")

        aur_row = Adw.ComboRow(title="AUR Helper",
                               subtitle="Needed to install AUR packages")
        aur_model = Gtk.StringList.new(["yay", "paru", "none"])
        aur_row.set_model(aur_model)
        self.aur_row = aur_row
        grp3.add(aur_row)

        cache_row = Adw.SwitchRow(title="Share Host Pacman Cache",
                                   subtitle="Speeds up installs if cache exists on host")
        cache_row.set_active(True)
        self.cache_row = cache_row
        grp3.add(cache_row)

        outer.append(grp3)

        # ── Progress / status ─────────────────────────────────────────────────
        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(True)
        self.progress.set_visible(False)
        self.progress.set_margin_top(12)
        outer.append(self.progress)

        self.status_lbl = _lbl("", "dim-label", wrap=True)
        self.status_lbl.set_halign(Gtk.Align.CENTER)
        self.status_lbl.set_margin_top(4)
        outer.append(self.status_lbl)

        # ── Action button ─────────────────────────────────────────────────────
        self.init_btn = Gtk.Button(label="Initialize Container")
        self.init_btn.add_css_class("suggested-action")
        self.init_btn.add_css_class("pill")
        self.init_btn.set_margin_top(24)
        self.init_btn.set_halign(Gtk.Align.CENTER)
        self.init_btn.set_size_request(240, -1)
        self.init_btn.connect("clicked", self._start_init)
        outer.append(self.init_btn)

        scroll.set_child(outer)
        tv.set_content(scroll)
        self.append(tv)

    # ── partition scan ────────────────────────────────────────────────────────

    def _scan_partitions(self, _btn):
        self.scan_btn.set_sensitive(False)
        self.scan_btn.set_label("Scanning…")
        def _worker():
            parts = SystemUtils.detect_partitions()
            GLib.idle_add(self._populate_parts, parts)
        threading.Thread(target=_worker, daemon=True).start()

    def _populate_parts(self, parts: List[PartitionInfo]):
        self.partitions = parts
        self.scan_btn.set_sensitive(True)
        self.scan_btn.set_label("Rescan")

        labels = ["— choose partition —"]
        for p in parts:
            mp   = p.mountpoint or "unmounted"
            name = f"{p.name}  {p.size}  {p.fstype}  [{mp}]"
            if p.label:
                name = f"{p.label} ({name})"
            labels.append(name)

        self.part_dd.set_model(Gtk.StringList.new(labels))

    def _on_part_selected(self, dd, _pspec):
        idx = dd.get_selected()
        if idx < 1 or idx > len(self.partitions):
            return
        p = self.partitions[idx - 1]
        base = p.mountpoint or f"/mnt/{p.name}"
        name = self.name_entry.get_text().strip() or "pacbox"
        self.path_entry.set_text(f"{base}/{name}")

    # ── initialization ────────────────────────────────────────────────────────

    def _start_init(self, _btn):
        name = self.name_entry.get_text().strip()
        path = self.path_entry.get_text().strip()

        if not name:
            self._set_status("Please enter a container name.", "error")
            return
        if not path:
            self._set_status("Please enter or select a target path.", "error")
            return
        if self.registry.get(name):
            self._set_status(f"A container named '{name}' already exists.", "error")
            return

        aur_helpers = ["yay", "paru", "none"]
        cfg = ContainerConfig(
            name        = name,
            root        = path,
            aur_helper  = aur_helpers[self.aur_row.get_selected()],
            share_cache = self.cache_row.get_active(),
        )

        self.init_btn.set_sensitive(False)
        self.progress.set_visible(True)
        self._set_status("Initializing…", "warning")

        engine = ContainerEngine(cfg)
        engine.initialize(
            progress_cb = self._on_progress,
            done_cb     = lambda ok, msg: self._on_done(ok, msg, cfg)
        )

    def _on_progress(self, msg: str):
        self.progress.pulse()
        self.status_lbl.set_text(msg)

    def _on_done(self, ok: bool, msg: str, cfg: ContainerConfig):
        self.init_btn.set_sensitive(True)
        self.progress.set_visible(False)
        if ok:
            self.registry.add(cfg)
            self._set_status("✓ " + msg, "success")
            GLib.timeout_add(1200, lambda: self.on_done(cfg) or False)
        else:
            self._set_status("✗ " + msg, "error")

    def _set_status(self, msg: str, kind: str = ""):
        self.status_lbl.set_text(msg)
        for k in ("success", "error", "warning"):
            self.status_lbl.remove_css_class(k)
        if kind:
            self.status_lbl.add_css_class(kind)


# ══════════════════════════════════════════════════════════════════════════════
# PAGE: FILE MANAGER
# ══════════════════════════════════════════════════════════════════════════════

class FileManagerPage(Gtk.Box):

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.container_root: Optional[pathlib.Path] = None
        self.current_path   = "/"
        self._build()

    def _build(self):
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        tv.add_top_bar(hb)

        # breadcrumbs inside header
        self.crumb_box = _hbox(4)
        hb.set_title_widget(self.crumb_box)

        # toolbar: new-folder, refresh
        self.refresh_btn = _btn("Refresh", icon="view-refresh-symbolic")
        self.refresh_btn.connect("clicked", lambda *_: self._load(self.current_path))
        hb.pack_end(self.refresh_btn)

        # ColumnView
        self.store = Gio.ListStore.new(FileItemModel)

        def _make_col(title, setup_fn, bind_fn, expand=False):
            f = Gtk.SignalListItemFactory()
            f.connect("setup", setup_fn)
            f.connect("bind",  bind_fn)
            col = Gtk.ColumnViewColumn(title=title, factory=f)
            col.set_expand(expand)
            return col

        col_name = _make_col("Name",     self._s_name, self._b_name, expand=True)
        col_size = _make_col("Size",     self._s_size, self._b_size)
        col_date = _make_col("Modified", self._s_date, self._b_date)

        self.cv = Gtk.ColumnView()
        self.cv.append_column(col_name)
        self.cv.append_column(col_size)
        self.cv.append_column(col_date)
        sel = Gtk.SingleSelection(model=self.store)
        self.cv.set_model(sel)
        self.cv.connect("activate", self._activated)

        sw = Gtk.ScrolledWindow()
        sw.set_vexpand(True)
        sw.set_child(self.cv)

        tv.set_content(sw)
        self.append(tv)

    def load_root(self, root: str):
        self.container_root = pathlib.Path(root)
        self._load("/")

    def _load(self, path: str):
        if not self.container_root:
            return
        self.current_path = path
        self._update_crumbs()
        self.store.remove_all()

        target = self.container_root / path.lstrip("/")
        if not target.exists():
            return

        try:
            if path != "/":
                parent = str(pathlib.Path(path).parent) or "/"
                self.store.append(FileItemModel(FileItem(
                    name="..", path=parent, is_dir=True,
                    size=0, modified=0.0, icon_name="go-up-symbolic"
                )))

            entries = sorted(target.iterdir(),
                             key=lambda e: (not e.is_dir(), e.name.lower()))
            for entry in entries:
                try:
                    st    = entry.stat()
                    isdir = entry.is_dir(follow_symlinks=False)
                    icon  = "folder-symbolic" if isdir else _icon_for(entry)
                    child = str(pathlib.Path(path) / entry.name)
                    self.store.append(FileItemModel(FileItem(
                        name=entry.name, path=child,
                        is_dir=isdir, size=st.st_size,
                        modified=st.st_mtime, icon_name=icon
                    )))
                except (PermissionError, OSError):
                    continue
        except PermissionError:
            pass

    def _update_crumbs(self):
        while self.crumb_box.get_last_child():
            self.crumb_box.remove(self.crumb_box.get_last_child())

        root_btn = Gtk.Button(label="/")
        root_btn.add_css_class("flat")
        root_btn.connect("clicked", lambda *_: self._load("/"))
        self.crumb_box.append(root_btn)

        parts   = [p for p in self.current_path.split("/") if p]
        current = "/"
        for part in parts:
            sep = _lbl(" › ", "dim-label")
            self.crumb_box.append(sep)
            current = (current + "/" + part).replace("//", "/")
            btn = Gtk.Button(label=part)
            btn.add_css_class("flat")
            btn._target = current
            btn.connect("clicked", lambda b, *_: self._load(b._target))
            self.crumb_box.append(btn)

    def _activated(self, _cv, pos):
        item = self.cv.get_model().get_item(pos)
        if item and item.is_dir:
            self._load(item.path)

    # ── factory callbacks ─────────────────────────────────────────────────────

    def _s_name(self, _f, li):
        box = _hbox(8)
        box.set_margin_start(6)
        box.append(Gtk.Image())
        box.append(Gtk.Label(xalign=0))
        li.set_child(box)

    def _b_name(self, _f, li):
        box  = li.get_child()
        img  = box.get_first_child()
        lbl  = img.get_next_sibling()
        obj  = li.get_item()
        img.set_from_icon_name(obj.icon)
        lbl.set_text(obj.name)
        lbl.set_css_classes(["dir-row"] if obj.is_dir else ["file-row"])

    def _s_size(self, _f, li):
        li.set_child(Gtk.Label(xalign=1.0))

    def _b_size(self, _f, li):
        li.get_child().set_text(li.get_item().size_str)

    def _s_date(self, _f, li):
        li.set_child(Gtk.Label(xalign=0.0))

    def _b_date(self, _f, li):
        li.get_child().set_text(li.get_item().mod_str)


def _icon_for(path: pathlib.Path) -> str:
    ext = path.suffix.lower()
    return {
        ".desktop": "application-x-desktop-symbolic",
        ".py":      "text-x-script-symbolic",
        ".sh":      "text-x-script-symbolic",
        ".so":      "application-x-sharedlib-symbolic",
        ".a":       "application-x-sharedlib-symbolic",
        ".png":     "image-x-generic-symbolic",
        ".jpg":     "image-x-generic-symbolic",
        ".mp3":     "audio-x-generic-symbolic",
        ".ogg":     "audio-x-generic-symbolic",
        ".mp4":     "video-x-generic-symbolic",
        ".mkv":     "video-x-generic-symbolic",
        ".pdf":     "x-office-document-symbolic",
        ".tar":     "package-x-generic-symbolic",
        ".gz":      "package-x-generic-symbolic",
        ".zst":     "package-x-generic-symbolic",
        ".xz":      "package-x-generic-symbolic",
    }.get(ext, "text-x-generic-symbolic")


# ══════════════════════════════════════════════════════════════════════════════
# PAGE: TERMINAL
# ══════════════════════════════════════════════════════════════════════════════

class TerminalPage(Gtk.Box):

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.engine: Optional[ContainerEngine] = None
        self._build()

    def _build(self):
        tv  = Adw.ToolbarView()
        hb  = Adw.HeaderBar()
        tv.add_top_bar(hb)

        # status bar
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.set_margin_start(12)
        bar.set_margin_end(12)
        bar.set_margin_top(4)
        bar.set_margin_bottom(4)
        bar.add_css_class("terminal-bar")

        self.term_status = _lbl("Not connected", "dim-label")
        bar.append(self.term_status)

        reconnect = _btn("Reconnect", icon="view-refresh-symbolic")
        reconnect.connect("clicked", lambda *_: self._spawn())
        bar.append(reconnect)

        tv.add_bottom_bar(bar)

        # VTE terminal
        self.term = Vte.Terminal()
        self.term.set_vexpand(True)
        self.term.set_hexpand(True)

        fg, bg = Gdk.RGBA(), Gdk.RGBA()
        fg.parse("#e8e8e8")
        bg.parse("#0d1117")
        self.term.set_colors(fg, bg, [])
        self.term.set_font(
            Pango.FontDescription.from_string("JetBrains Mono 12")
        )

        sw = Gtk.ScrolledWindow()
        sw.set_child(self.term)
        sw.set_vexpand(True)

        tv.set_content(sw)
        self.append(tv)

    def attach(self, engine: ContainerEngine):
        self.engine = engine
        self._spawn()

    def _spawn(self):
        if not self.engine or not self.engine.is_ready():
            self.term_status.set_text("Container not ready")
            return

        user = os.environ.get("USER", "user")
        args = (self.engine._nspawn_base(as_user=user) +
                self.engine._env_args() +
                ["/bin/bash", "--login"])

        # Try both VTE spawn signatures (9 vs 10 args depending on binding version)
        for extra in ([], [None]):
            try:
                self.term.spawn_async(
                    Vte.PtyFlags.DEFAULT,
                    str(self.engine.root),
                    args, None,
                    GLib.SpawnFlags.DEFAULT,
                    None, -1, None,
                    self._spawned,
                    *extra
                )
                return
            except TypeError:
                continue
        self.term_status.set_text("VTE spawn failed — check bindings version")

    def _spawned(self, _term, pid, err, *_args):
        if err:
            self.term_status.set_text(f"Error: {err}")
        else:
            self.term_status.set_text(f"PID {pid} — container shell active")


# ══════════════════════════════════════════════════════════════════════════════
# PAGE: PACKAGE MANAGER
# ══════════════════════════════════════════════════════════════════════════════

class PackagesPage(Gtk.Box):

    def __init__(self, on_toast: Callable[[str], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.engine:   Optional[ContainerEngine] = None
        self.on_toast  = on_toast
        self._selected: Optional[PkgModel] = None
        self._build()

    def _build(self):
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        tv.add_top_bar(hb)

        body = _vbox(12)
        body.set_margin_top(12)
        body.set_margin_start(12)
        body.set_margin_end(12)
        body.set_margin_bottom(12)

        # ── Tabs: Search vs Installed ─────────────────────────────────────────
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        switcher = Gtk.StackSwitcher(stack=self.stack)
        switcher.set_halign(Gtk.Align.CENTER)
        hb.set_title_widget(switcher)

        # ── Search tab ────────────────────────────────────────────────────────
        search_box = _vbox(8)

        sbar = _hbox(8)
        self.q_entry = Gtk.SearchEntry()
        self.q_entry.set_placeholder_text("Search packages (e.g. firefox, neovim)…")
        self.q_entry.set_hexpand(True)
        self.q_entry.connect("activate", self._do_search)
        sbar.append(self.q_entry)

        s_btn = _btn("Search", "suggested-action pill")
        s_btn.connect("clicked", self._do_search)
        sbar.append(s_btn)
        search_box.append(sbar)

        self.search_store = Gio.ListStore.new(PkgModel)
        search_box.append(self._make_list(self.search_store))

        install_btn = _btn("Install Selected", "suggested-action pill")
        install_btn.set_halign(Gtk.Align.END)
        install_btn.connect("clicked", self._install_selected)
        self.install_btn = install_btn
        install_btn.set_sensitive(False)
        search_box.append(install_btn)

        self.stack.add_titled(search_box, "search", "Search")

        # ── Installed tab ─────────────────────────────────────────────────────
        inst_box = _vbox(8)

        inst_toolbar = _hbox(8)
        refresh_inst = _btn("Refresh", "pill", icon="view-refresh-symbolic")
        refresh_inst.connect("clicked", self._load_installed)
        inst_toolbar.append(refresh_inst)

        remove_btn = _btn("Remove Selected", "destructive-action pill")
        remove_btn.connect("clicked", self._remove_selected)
        self.remove_btn = remove_btn
        remove_btn.set_sensitive(False)
        inst_toolbar.append(remove_btn)
        inst_box.append(inst_toolbar)

        self.inst_store = Gio.ListStore.new(PkgModel)
        inst_box.append(self._make_list(self.inst_store, installed_view=True))

        self.stack.add_titled(inst_box, "installed", "Installed")

        body.append(self.stack)

        # ── Progress ──────────────────────────────────────────────────────────
        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(True)
        self.progress.set_visible(False)
        body.append(self.progress)

        tv.set_content(body)
        self.append(tv)

    def _make_list(self, store: Gio.ListStore,
                         installed_view: bool = False) -> Gtk.ScrolledWindow:
        f = Gtk.SignalListItemFactory()
        f.connect("setup", self._pkg_setup)
        f.connect("bind",  self._pkg_bind)
        sel  = Gtk.SingleSelection(model=store)
        lv   = Gtk.ListView(model=sel, factory=f)
        lv.set_vexpand(True)
        lv.connect("activate", self._pkg_activated)
        if installed_view:
            self._inst_lv = lv
        else:
            self._search_lv = lv
        sw = Gtk.ScrolledWindow()
        sw.set_vexpand(True)
        sw.set_child(lv)
        return sw

    def attach(self, engine: ContainerEngine):
        self.engine = engine
        self._load_installed()

    def _pkg_setup(self, _f, li):
        box  = _vbox(2)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(12)
        box.set_margin_end(12)

        row1 = _hbox(8)
        name = Gtk.Label(xalign=0)
        name.add_css_class("accent")
        src  = Gtk.Label(xalign=0)
        src.add_css_class("dim-label")
        row1.append(name)
        row1.append(src)
        box.append(row1)

        desc = Gtk.Label(xalign=0, wrap=True)
        desc.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        desc.add_css_class("dim-label")
        box.append(desc)

        li.set_child(box)

    def _pkg_bind(self, _f, li):
        box   = li.get_child()
        row1  = box.get_first_child()
        name  = row1.get_first_child()
        src   = name.get_next_sibling()
        desc  = row1.get_next_sibling()
        obj   = li.get_item()
        name.set_text(f"{obj.name}  {obj.version}")
        src.set_text(f"[{obj.source}]")
        desc.set_text(obj.desc)

    def _pkg_activated(self, lv, pos):
        self._selected = lv.get_model().get_item(pos)
        self.install_btn.set_sensitive(True)
        self.remove_btn.set_sensitive(True)

    def _do_search(self, *_):
        if not self.engine:
            return
        q = self.q_entry.get_text().strip()
        if not q:
            return
        self.search_store.remove_all()
        self._busy(True)
        self.engine.search_packages(q, self._on_search_results)

    def _on_search_results(self, pkgs: List[PackageInfo]):
        self._busy(False)
        for p in pkgs:
            self.search_store.append(PkgModel(p))
        self.on_toast(f"Found {len(pkgs)} packages")

    def _load_installed(self, *_):
        if not self.engine:
            return
        self.inst_store.remove_all()
        self._busy(True)
        self.engine.list_installed(self._on_installed)

    def _on_installed(self, pkgs: List[PackageInfo]):
        self._busy(False)
        for p in pkgs:
            self.inst_store.append(PkgModel(p))
        self.on_toast(f"{len(pkgs)} packages installed")

    def _install_selected(self, *_):
        if not self._selected or not self.engine:
            return
        self._busy(True)
        self.engine.install_packages(
            [self._selected.name],
            lambda ok, msg: (
                self._busy(False),
                self.on_toast(
                    f"Installed {self._selected.name}" if ok
                    else f"Failed: {msg[:80]}"
                ),
                self._load_installed() if ok else None
            )
        )

    def _remove_selected(self, *_):
        if not self._selected or not self.engine:
            return
        self._busy(True)
        self.engine.remove_package(
            self._selected.name,
            lambda ok, msg: (
                self._busy(False),
                self.on_toast(
                    f"Removed {self._selected.name}" if ok
                    else f"Failed: {msg[:80]}"
                ),
                self._load_installed() if ok else None
            )
        )

    def _busy(self, on: bool):
        self.progress.set_visible(on)
        if on:
            GLib.timeout_add(100, lambda: self.progress.pulse() or self.progress.get_visible())


# ══════════════════════════════════════════════════════════════════════════════
# PAGE: CONTAINER OVERVIEW (dashboard for one selected container)
# ══════════════════════════════════════════════════════════════════════════════

class ContainerOverviewPage(Gtk.Box):
    """Shows stats, snapshot controls, and export controls for one container."""

    def __init__(self, on_toast: Callable[[str], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.on_toast = on_toast
        self.engine: Optional[ContainerEngine] = None
        self._build()

    def _build(self):
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        hb.set_title_widget(Gtk.Label(label="Container Overview"))
        tv.add_top_bar(hb)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)

        body = _vbox(16)
        body.set_margin_top(24)
        body.set_margin_start(24)
        body.set_margin_end(24)
        body.set_margin_bottom(24)

        # Info group
        self.info_grp = Adw.PreferencesGroup(title="Container Info")
        self.name_row   = Adw.ActionRow(title="Name")
        self.path_row   = Adw.ActionRow(title="Root Path")
        self.status_row = Adw.ActionRow(title="Status")
        self.disk_row   = Adw.ActionRow(title="Disk Usage")
        self.aur_row    = Adw.ActionRow(title="AUR Helper")
        for row in (self.name_row, self.path_row, self.status_row,
                    self.disk_row, self.aur_row):
            self.info_grp.add(row)
        body.append(self.info_grp)

        # Actions group
        act_grp = Adw.PreferencesGroup(title="Actions")

        update_row = Adw.ActionRow(
            title="Update System",
            subtitle="Run pacman -Syu inside the container"
        )
        upd_btn = _btn("Update", "suggested-action pill")
        upd_btn.connect("clicked", self._update)
        update_row.add_suffix(upd_btn)
        act_grp.add(update_row)

        snap_row = Adw.ActionRow(
            title="Create Snapshot",
            subtitle="btrfs subvolume snapshot or rsync fallback"
        )
        snap_btn = _btn("Snapshot", "pill")
        snap_btn.connect("clicked", self._snapshot)
        snap_row.add_suffix(snap_btn)
        act_grp.add(snap_row)

        export_row = Adw.ActionRow(
            title="Export Applications",
            subtitle="Create .desktop launchers on host"
        )
        exp_btn = _btn("Export", "pill")
        exp_btn.connect("clicked", self._export)
        export_row.add_suffix(exp_btn)
        act_grp.add(export_row)

        unexport_row = Adw.ActionRow(
            title="Remove Exported Apps",
            subtitle="Delete host .desktop files and wrapper scripts"
        )
        unexp_btn = _btn("Remove", "destructive-action pill")
        unexp_btn.connect("clicked", self._unexport)
        unexport_row.add_suffix(unexp_btn)
        act_grp.add(unexport_row)

        body.append(act_grp)

        self.progress = Gtk.ProgressBar()
        self.progress.set_visible(False)
        body.append(self.progress)

        scroll.set_child(body)
        tv.set_content(scroll)
        self.append(tv)

    def load(self, engine: ContainerEngine):
        self.engine = engine
        cfg  = engine.cfg
        self.name_row.set_subtitle(cfg.name)
        self.path_row.set_subtitle(cfg.root)
        self.aur_row.set_subtitle(cfg.aur_helper or "none")

        engine._probe()
        text, css = STATUS_LABELS[engine.status]
        self.status_row.set_subtitle(text)

        usage = SystemUtils.disk_usage(cfg.root)
        if usage["total"] > 0:
            pct = usage["used"] / usage["total"] * 100
            self.disk_row.set_subtitle(
                f"{SystemUtils.human(usage['used'])} used / "
                f"{SystemUtils.human(usage['total'])} total ({pct:.0f}%)"
            )
        else:
            self.disk_row.set_subtitle("—")

    def _update(self, *_):
        if not self.engine:
            return
        self.progress.set_visible(True)
        GLib.timeout_add(100, lambda: self.progress.pulse() or self.progress.get_visible())
        self.engine.update(lambda ok, msg: (
            setattr(self.progress, "visible", False),
            self.on_toast("System updated ✓" if ok else f"Update failed: {msg[:60]}")
        ))

    def _snapshot(self, *_):
        if not self.engine:
            return
        tag = f"manual-{int(time.time())}"
        self.engine.snapshot(tag, lambda ok, msg: self.on_toast(
            f"Snapshot saved to {msg}" if ok else f"Snapshot failed: {msg[:60]}"
        ))

    def _export(self, *_):
        if not self.engine:
            return
        n, names = self.engine.export_apps()
        self.on_toast(f"Exported {n} applications")

    def _unexport(self, *_):
        if not self.engine:
            return
        self.engine.remove_exports()
        self.on_toast("Exports removed")


# ══════════════════════════════════════════════════════════════════════════════
# MAIN WINDOW
# ══════════════════════════════════════════════════════════════════════════════

class MainWindow(Adw.ApplicationWindow):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_default_size(1280, 820)
        self.set_title(APP_NAME)

        self.registry = ContainerRegistry()
        self.active_engine: Optional[ContainerEngine] = None
        self._cards: Dict[str, ContainerCard] = {}

        self._apply_css()
        self._build()
        self._populate_sidebar()

    # ── CSS ───────────────────────────────────────────────────────────────────

    def _apply_css(self):
        prov = Gtk.CssProvider()
        try:
            prov.load_from_string(APP_CSS)
        except AttributeError:
            try:
                prov.load_from_data(APP_CSS.encode())
            except TypeError:
                prov.load_from_data(APP_CSS, -1)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), prov,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    # ── Layout ────────────────────────────────────────────────────────────────

    def _build(self):
        self.toast = Adw.ToastOverlay()
        self.set_content(self.toast)

        root_box = _hbox(0)
        self.toast.set_child(root_box)

        # ── Left sidebar ──────────────────────────────────────────────────────
        sidebar_tv = Adw.ToolbarView()
        sidebar_tv.set_size_request(280, -1)

        sidebar_hb = Adw.HeaderBar()
        title_lbl  = _lbl(APP_NAME, "accent")
        sidebar_hb.set_title_widget(title_lbl)

        add_btn = _btn("Add Container", icon="list-add-symbolic")
        add_btn.connect("clicked", self._show_setup)
        sidebar_hb.pack_end(add_btn)
        sidebar_tv.add_top_bar(sidebar_hb)

        sidebar_scroll = Gtk.ScrolledWindow()
        sidebar_scroll.set_vexpand(True)
        sidebar_scroll.set_hscrollbar_policy(Gtk.PolicyType.NEVER)

        self.sidebar_list = _vbox(0)
        self.sidebar_list.set_margin_top(8)
        self.sidebar_list.set_margin_start(8)
        self.sidebar_list.set_margin_end(8)
        self.sidebar_list.set_margin_bottom(8)
        sidebar_scroll.set_child(self.sidebar_list)
        sidebar_tv.set_content(sidebar_scroll)

        sidebar_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sidebar_box.append(sidebar_tv)
        sidebar_box.add_css_class("sidebar-nav")
        root_box.append(sidebar_box)
        root_box.append(_separator_v())

        # ── Right content area ────────────────────────────────────────────────
        right_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        right_box.set_hexpand(True)
        right_box.set_vexpand(True)

        # Inner navigation: per-container sub-pages
        self.nav_bar_box = _hbox(0)
        self.nav_bar_box.set_margin_top(4)
        self.nav_bar_box.set_margin_bottom(4)
        self.nav_bar_box.set_margin_start(12)
        self.nav_bar_box.set_margin_end(12)
        self.nav_bar_box.set_visible(False)
        right_box.append(self.nav_bar_box)
        right_box.append(_separator_h())

        self.page_stack = Gtk.Stack()
        self.page_stack.set_hexpand(True)
        self.page_stack.set_vexpand(True)
        self.page_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.page_stack.set_transition_duration(200)
        right_box.append(self.page_stack)

        root_box.append(right_box)

        # ── Pages ─────────────────────────────────────────────────────────────
        self.welcome_page  = self._make_welcome()
        self.setup_page    = SetupPage(self.registry, self._on_container_created)
        self.overview_page = ContainerOverviewPage(self.toast_msg)
        self.files_page    = FileManagerPage()
        self.terminal_page = TerminalPage()
        self.packages_page = PackagesPage(self.toast_msg)

        self.page_stack.add_named(self.welcome_page,  "welcome")
        self.page_stack.add_named(self.setup_page,    "setup")
        self.page_stack.add_named(self.overview_page, "overview")
        self.page_stack.add_named(self.files_page,    "files")
        self.page_stack.add_named(self.terminal_page, "terminal")
        self.page_stack.add_named(self.packages_page, "packages")

        self._build_nav_bar()

    def _make_welcome(self) -> Gtk.Box:
        box = _vbox(16)
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)
        icon = _lbl("", xalign=0.5)
        icon.set_markup('<span size="xxx-large">📦</span>')
        icon.set_halign(Gtk.Align.CENTER)
        box.append(icon)
        t = _lbl("PacBox", "title-hero", xalign=0.5)
        t.set_halign(Gtk.Align.CENTER)
        box.append(t)
        sub = _lbl(
            "Install packages to any location — not just /.\n"
            "Click  +  to create your first container.",
            "dim-label", xalign=0.5, wrap=True
        )
        sub.set_halign(Gtk.Align.CENTER)
        sub.set_justify(Gtk.Justification.CENTER)
        box.append(sub)
        add = _btn("Create First Container", "suggested-action pill")
        add.connect("clicked", self._show_setup)
        add.set_halign(Gtk.Align.CENTER)
        add.set_margin_top(8)
        box.append(add)

        outer = Gtk.Box()
        outer.set_halign(Gtk.Align.FILL)
        outer.set_valign(Gtk.Align.FILL)
        outer.set_hexpand(True)
        outer.set_vexpand(True)
        outer.set_halign(Gtk.Align.CENTER)
        outer.set_valign(Gtk.Align.CENTER)
        outer.append(box)
        return outer

    def _build_nav_bar(self):
        pages = [
            ("Overview",  "overview",  "preferences-system-symbolic"),
            ("Files",     "files",     "folder-symbolic"),
            ("Terminal",  "terminal",  "utilities-terminal-symbolic"),
            ("Packages",  "packages",  "package-x-generic-symbolic"),
        ]
        self._nav_btns: Dict[str, Gtk.ToggleButton] = {}
        last_btn = None
        for label, name, icon in pages:
            btn = Gtk.ToggleButton(label=label)
            btn.add_css_class("flat")
            if last_btn:
                btn.set_group(last_btn)
            btn._page = name
            btn.connect("toggled", self._nav_toggled)
            self.nav_bar_box.append(btn)
            self._nav_btns[name] = btn
            last_btn = btn

    # ── Sidebar population ────────────────────────────────────────────────────

    def _populate_sidebar(self):
        while self.sidebar_list.get_first_child():
            self.sidebar_list.remove(self.sidebar_list.get_first_child())
        self._cards.clear()

        containers = self.registry.all()
        if not containers:
            self.page_stack.set_visible_child_name("welcome")
            return

        for cfg in containers:
            card = ContainerCard(cfg, self._select_container)
            engine = ContainerEngine(cfg)
            card.refresh_status(engine.status)
            if engine.is_ready():
                card.refresh_disk(cfg.root)
            self.sidebar_list.append(card)
            self._cards[cfg.name] = card

        # auto-select first ready container
        for cfg in containers:
            e = ContainerEngine(cfg)
            if e.is_ready():
                self._select_container(self._cards[cfg.name])
                return

        self.page_stack.set_visible_child_name("welcome")

    def _select_container(self, card: ContainerCard):
        cfg    = card.cfg
        engine = ContainerEngine(cfg)
        self.active_engine = engine

        self.overview_page.load(engine)
        self.files_page.load_root(cfg.root)
        self.packages_page.attach(engine)
        self.terminal_page.attach(engine)

        self.nav_bar_box.set_visible(True)
        self._nav_btns["overview"].set_active(True)
        self.page_stack.set_visible_child_name("overview")

    # ── Navigation ────────────────────────────────────────────────────────────

    def _nav_toggled(self, btn: Gtk.ToggleButton):
        if btn.get_active():
            self.page_stack.set_visible_child_name(btn._page)

    def _show_setup(self, *_):
        self.nav_bar_box.set_visible(False)
        self.page_stack.set_visible_child_name("setup")

    def _on_container_created(self, cfg: ContainerConfig):
        self._populate_sidebar()
        if cfg.name in self._cards:
            self._select_container(self._cards[cfg.name])

    # ── Toast ─────────────────────────────────────────────────────────────────

    def toast_msg(self, text: str):
        t = Adw.Toast(title=text)
        t.set_timeout(3)
        self.toast.add_toast(t)


# ══════════════════════════════════════════════════════════════════════════════
# APPLICATION
# ══════════════════════════════════════════════════════════════════════════════

class PacBoxApp(Adw.Application):

    def __init__(self):
        super().__init__(
            application_id = APP_ID,
            flags          = Gio.ApplicationFlags.FLAGS_NONE,
        )

    def do_startup(self):
        Adw.Application.do_startup(self)
        SystemUtils.ensure(CONFIG_DIR)
        logging.basicConfig(
            filename = str(LOG_FILE),
            level    = logging.INFO,
            format   = "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
        logging.info("PacBox %s starting up", APP_VERSION)

        # Check hard dependencies at startup
        missing = [t for t in ("systemd-nspawn", "pacstrap", "pkexec")
                   if not SystemUtils.tool_exists(t)]
        if missing:
            logging.warning("Missing tools: %s", missing)

    def do_activate(self):
        win = MainWindow(application=self)
        win.present()


# ══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    app = PacBoxApp()
    sys.exit(app.run(sys.argv))
