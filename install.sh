#!/usr/bin/env bash
# ╔══════════════════════════════════════════════════════════════════════╗
# ║  PacBox Installer — installs PacBox and its dependencies            ║
# ║  Run as a regular user (polkit will prompt for root when needed)    ║
# ╚══════════════════════════════════════════════════════════════════════╝
set -euo pipefail

PACBOX_VERSION="3.0.0"
INSTALL_DIR="$HOME/.local/share/pacbox"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="$HOME/.local/share/applications"
CONFIG_DIR="$HOME/.config/pacbox"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
info()    { echo -e "${GREEN}[PacBox]${NC} $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error()   { echo -e "${RED}[ERROR]${NC} $*"; exit 1; }
step()    { echo -e "\n${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"; echo -e "${GREEN}  $*${NC}"; echo -e "${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"; }

echo ""
echo "  ╔══════════════════════════════════════════╗"
echo "  ║      📦  PacBox $PACBOX_VERSION Installer        ║"
echo "  ║  Containerized Packages for Arch Linux   ║"
echo "  ╚══════════════════════════════════════════╝"
echo ""

# ── Prerequisite check ────────────────────────────────────────────────────────
step "Checking system prerequisites"

[[ "$(uname -s)" == "Linux" ]] || error "PacBox requires Linux."
command -v pacman &>/dev/null    || error "pacman not found — PacBox requires Arch Linux."
command -v python3 &>/dev/null   || error "python3 not found."

PYTHON_VER=$(python3 -c "import sys; print(sys.version_info >= (3, 10))")
[[ "$PYTHON_VER" == "True" ]] || error "Python 3.10+ required."

# ── Pacman dependencies ───────────────────────────────────────────────────────
step "Installing runtime dependencies via pacman"

REQUIRED_PKGS=(
    python-gobject
    gtk4
    libadwaita
    python-psutil
    vte4               # provides gi.repository.Vte 3.91
    systemd            # systemd-nspawn
    polkit
    arch-install-scripts   # pacstrap
    rsync
    lsblk              # util-linux (usually already installed)
)

MISSING=()
for pkg in "${REQUIRED_PKGS[@]}"; do
    pacman -Qi "$pkg" &>/dev/null || MISSING+=("$pkg")
done

if [[ ${#MISSING[@]} -gt 0 ]]; then
    info "Installing missing packages: ${MISSING[*]}"
    pkexec pacman -S --needed --noconfirm "${MISSING[@]}"
else
    info "All runtime dependencies present ✓"
fi

# Optional: AUR helpers (don't error if absent)
for helper in yay paru; do
    if command -v "$helper" &>/dev/null; then
        info "AUR helper found: $helper ✓"
    fi
done

# ── Install application files ─────────────────────────────────────────────────
step "Installing PacBox application files"

mkdir -p "$INSTALL_DIR" "$BIN_DIR" "$DESKTOP_DIR" "$CONFIG_DIR"

install -m 644 "$SCRIPT_DIR/pacbox.py"          "$INSTALL_DIR/pacbox.py"
info "Installed: $INSTALL_DIR/pacbox.py"

# ── Launcher script ───────────────────────────────────────────────────────────
cat > "$BIN_DIR/pacbox" << 'LAUNCHER'
#!/bin/bash
# PacBox launcher
exec python3 "$HOME/.local/share/pacbox/pacbox.py" "$@"
LAUNCHER
chmod +x "$BIN_DIR/pacbox"
info "Installed launcher: $BIN_DIR/pacbox"

# ── Desktop entry ─────────────────────────────────────────────────────────────
cat > "$DESKTOP_DIR/pacbox.desktop" << DESKTOP
[Desktop Entry]
Version=1.0
Type=Application
Name=PacBox
GenericName=Containerized Package Manager
Comment=Install Arch packages to any partition via systemd-nspawn containers
Exec=$BIN_DIR/pacbox
Icon=package-x-generic
Terminal=false
Categories=System;PackageManager;
Keywords=pacman;arch;packages;container;aur;
StartupNotify=true
DESKTOP
update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
info "Installed .desktop entry"

# ── Polkit policy ─────────────────────────────────────────────────────────────
step "Installing polkit policy (requires root)"

POLKIT_DIR="/usr/share/polkit-1/actions"
POLICY_FILE="$POLKIT_DIR/org.pacbox.app.policy"

pkexec bash -c "cat > '$POLICY_FILE'" << 'POLICY'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC
    "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
    "http://www.freedesktop.org/standards/PolicyKit/1.0/policyconfig.dtd">
<policyconfig>
  <vendor>PacBox</vendor>
  <vendor_url>https://github.com/pacbox/pacbox</vendor_url>

  <action id="org.pacbox.manage-container">
    <description>Manage package containers</description>
    <message>PacBox needs administrator privileges to manage containers.</message>
    <defaults>
      <allow_any>auth_admin</allow_any>
      <allow_inactive>auth_admin</allow_inactive>
      <allow_active>auth_admin_keep</allow_active>
    </defaults>
  </action>

  <action id="org.pacbox.mount-partition">
    <description>Mount partitions for containers</description>
    <message>PacBox needs administrator privileges to mount a partition.</message>
    <defaults>
      <allow_any>auth_admin</allow_any>
      <allow_inactive>auth_admin</allow_inactive>
      <allow_active>auth_admin_keep</allow_active>
    </defaults>
  </action>
</policyconfig>
POLICY

info "Polkit policy installed: $POLICY_FILE"

# ── PATH check ────────────────────────────────────────────────────────────────
step "Checking PATH"

if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
    warn "$BIN_DIR is not in your PATH."
    warn "Add this to your shell RC file (~/.bashrc / ~/.zshrc):"
    echo ""
    echo "    export PATH=\"\$HOME/.local/bin:\$PATH\""
    echo ""
fi

# ── Done ──────────────────────────────────────────────────────────────────────
step "Installation complete!"

echo ""
echo "  Launch PacBox with:   pacbox"
echo "  Or from your app menu: PacBox"
echo ""
echo "  First run: click '+' to create a container on your"
echo "  chosen partition or directory."
echo ""
echo "  Tip: you can have multiple containers — one per drive,"
echo "  one for games, one for development tools, etc."
echo ""
