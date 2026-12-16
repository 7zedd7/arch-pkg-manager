#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
ICON_SVG_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"
ICON_PNG_DIR="${HOME}/.local/share/icons/hicolor/256x256/apps"

mkdir -p "$BIN_DIR" "$APP_DIR" "$ICON_SVG_DIR" "$ICON_PNG_DIR"

# Install launcher script into ~/.local/bin
cat > "${BIN_DIR}/arch-pkg-manager" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="${REPO_DIR}\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m arch_pkg_manager.main "\$@"
EOF
chmod +x "${BIN_DIR}/arch-pkg-manager"

# Install desktop entry and icons
install -m 644 "${REPO_DIR}/arch-pkg-manager.desktop" "${APP_DIR}/arch-pkg-manager.desktop"
install -m 644 "${REPO_DIR}/assets/arch-pkg-manager.svg" "${ICON_SVG_DIR}/arch-pkg-manager.svg"
if [ -f "${REPO_DIR}/assets/arch-pkg-manager.png" ]; then
    install -m 644 "${REPO_DIR}/assets/arch-pkg-manager.png" "${ICON_PNG_DIR}/arch-pkg-manager.png"
fi

update-desktop-database "$APP_DIR" 2>/dev/null || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f -t "${HOME}/.local/share/icons/hicolor" 2>/dev/null || true
command -v kbuildsycoca6 >/dev/null 2>&1 && kbuildsycoca6 --noincremental 2>/dev/null || true

echo "Installed arch-pkg-manager to ${BIN_DIR}/arch-pkg-manager"
