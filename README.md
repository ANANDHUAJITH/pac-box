# 📦 PacBox 3.0

> Install Arch Linux packages to **any location you choose** — not just `/` — via lightweight `systemd-nspawn` containers.

---

## The Problem PacBox Solves

`pacman` (and AUR helpers like `yay`/`paru`) always install to the **host root filesystem** (`/`). There's no built-in way to say "install this to my games drive at `/mnt/sdb1/`" or "keep this isolated from my main system."

PacBox fixes this by wrapping each install location in a minimal Arch Linux container. You get:

- Packages installed **exactly where you want** (any path, any partition)
- Complete isolation — containers can't break your host system
- Multiple independent containers (one per drive, one for games, one for dev tools…)
- Full pacman + AUR support inside each container
- Desktop integration: apps exported as `.desktop` files that launch inside the container automatically

---

## Installation

```bash
git clone https://github.com/pacbox/pacbox
cd pacbox
chmod +x install.sh
./install.sh
```

The installer will:
1. Check for Arch Linux + pacman
2. Install all GTK4/libadwaita/VTE Python bindings via pacman
3. Place `pacbox` in `~/.local/bin/`
4. Install a `.desktop` launcher
5. Install a polkit policy for privilege escalation

---

## Runtime Dependencies

| Package                  | Purpose                                      |
|--------------------------|----------------------------------------------|
| `python-gobject`         | Python GObject bindings                      |
| `gtk4`                   | UI toolkit                                   |
| `libadwaita`             | GNOME HIG widgets                            |
| `vte4`                   | Embedded terminal (VTE 3.91)                 |
| `systemd`                | `systemd-nspawn` container runtime           |
| `polkit`                 | Privilege escalation without full sudo       |
| `arch-install-scripts`   | `pacstrap` for bootstrapping containers      |
| `rsync`                  | Snapshot fallback (btrfs preferred)          |

Optional: `yay` or `paru` for AUR package support.

---

## First Run

1. Launch `pacbox` (or open from app menu)
2. Click **+** (Add Container)
3. Give it a name (e.g. `games`)
4. Click **Scan** to detect partitions, or type a path manually
5. Choose AUR helper (yay/paru/none)
6. Click **Initialize Container**

`pacstrap` will bootstrap a minimal Arch Linux environment at your chosen path. This typically takes 2–5 minutes depending on your connection.

---

## Multiple Containers

You can have as many containers as you want. Common setups:

```
~/.config/pacbox/containers.json:

  games     →  /mnt/sdb1/pacbox-games    (games drive)
  dev       →  /mnt/nvme0/dev-tools      (NVMe SSD for dev)
  media     →  /home/user/media-apps     (home directory)
```

Each container appears in the left sidebar. Click to switch between them.

---

## Container Architecture

Each container is a standalone Arch root filesystem:

```
/mnt/your-drive/my-container/
├── bin -> usr/bin
├── etc/
│   ├── pacman.conf
│   ├── pacman.d/mirrorlist     ← copied from host at init
│   └── sudoers.d/wheel-nopass
├── home/
│   └── yourusername/           ← matching UID from host
├── usr/
│   ├── bin/pacman
│   ├── bin/yay  (if installed)
│   └── share/applications/     ← .desktop files exported to host
└── var/
    └── cache/pacman/           ← optionally shared with host
```

`systemd-nspawn` bind-mounts `/tmp`, `/dev`, `/proc`, `/sys`, your Wayland/X11 socket, and resolv.conf so GUI apps and network access work.

---

## Desktop Integration

After installing a package, click **Export Applications** in the Overview page. PacBox will:

1. Scan `<container>/usr/share/applications/*.desktop`
2. Create `~/.local/share/applications/pacbox-<name>_<app>.desktop` on the host
3. Create `~/.local/bin/pacbox-<name>_<app>` launcher scripts

Apps appear in your regular app launcher prefixed with `[📦]` so you know they run inside a container.

---

## Snapshots

PacBox supports two snapshot methods:

- **btrfs subvolume snapshot** — instant, space-efficient (preferred on btrfs)
- **rsync copy** — works on any filesystem (fallback)

Snapshots are stored at `<container-parent>/pacbox-snapshots/`.

---

## Architecture Notes

### Why `systemd-nspawn` instead of Docker/Podman?

- No daemon required
- Uses the same kernel as the host
- Display forwarding (Wayland/X11) works trivially
- Works with polkit for privilege escalation
- Shares pacman cache with host to avoid re-downloading packages

### Why polkit instead of sudo?

`pkexec` (polkit) integrates with the desktop session and shows a graphical authentication dialog rather than requiring a terminal password prompt.

---

## Troubleshooting

**`pacstrap` fails:**
- Ensure `arch-install-scripts` is installed: `pacman -S arch-install-scripts`
- Check that the target path is writable and has enough space (5 GB minimum)

**Terminal doesn't connect:**
- Ensure `vte4` is installed: `pacman -S vte4`
- VTE version mismatch: the app tries both 9-arg and 10-arg `spawn_async` signatures

**AUR helper fails to build:**
- `yay` requires `go`: `pacman -S go`
- `paru` requires `rust`: `pacman -S rust`

**GUI apps don't launch from desktop:**
- Check that `$DISPLAY` or `$WAYLAND_DISPLAY` is set in your session
- The wrapper script captures these at export time; re-export after display changes

---

## License

MIT — see `LICENSE`.
