#!/usr/bin/env bash
# PacBox Uninstaller
set -euo pipefail

echo "Removing PacBox files..."

rm -f  "$HOME/.local/bin/pacbox"
rm -f  "$HOME/.local/share/applications/pacbox.desktop"
rm -rf "$HOME/.local/share/pacbox"

# Remove all exported wrapper scripts and desktop files
find "$HOME/.local/bin"                   -name "pacbox-*"         -delete 2>/dev/null || true
find "$HOME/.local/share/applications"    -name "pacbox-*.desktop" -delete 2>/dev/null || true

update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true

# Remove polkit policy (needs root)
if [[ -f /usr/share/polkit-1/actions/org.pacbox.app.policy ]]; then
    pkexec rm -f /usr/share/polkit-1/actions/org.pacbox.app.policy
fi

echo "PacBox uninstalled."
echo "Note: your containers and config at ~/.config/pacbox/ were NOT deleted."
echo "To also remove config: rm -rf ~/.config/pacbox/"
