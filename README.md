# Arch Package Manager

A lightweight, native **PySide6 (Qt6)** desktop application for Arch Linux that lists all installed software alongside **how** it was installed (Official repos, AUR, Flatpak, Snap, AppImage, pipx) and **when** it was installed, with safe update, install, uninstall, and maintenance workflows.

## Screenshots

| Dark Theme | Light Theme |
| :---: | :---: |
| ![Dark Theme](docs/screenshot-dark.png) | ![Light Theme](docs/screenshot-light.png) |

---

## Features & Arch Safety Guarantees

- **Unified Inventory & Install Dates:** Reads `pacman -Qi`, `pacman-conf --repo-list`, `pacman -Qm`, `flatpak list`, `snap list`, `pipx`, and local `AppImage`s concurrently. Resolves app logos from `.desktop` entries, icon themes, and `/usr/share/swcatalog/icons/`.
- **Safe Update Checks (`checkupdates`):** Checks official updates without modifying `/var/lib/pacman/sync/` (prevents partial upgrades), alongside AUR (`<helper> -Qua`) and Flatpak (`flatpak remote-ls --updates`).
- **Arch Linux News Check before `Update All`:** Asynchronously checks `https://archlinux.org/feeds/news/` against your last `starting full system upgrade` in `/var/log/pacman.log` and highlights unread headlines before you run `-Syu`.
- **Search & Install with Built-in `PKGBUILD` Viewer:** Live-streams `pacman -Ss` / `<helper> -Ss` and `flatpak search` with system-profile keyword suggestions (`arch · DE · Wayland/X11 · GPU`), AUR RPC v5 votes/out-of-date flags, and a read-only **PKGBUILD** tab for AUR packages.
- **No `-Rdd` & Critical Package Guard:** Uninstalls dry-run `pacman -Rs --print-format` first. Blocking reverse dependencies are explained and blocked in the GUI; critical system packages (`base`, `glibc`, `linux*`, `pacman`, `systemd`, etc.) trigger explicit warnings.
- **Explicit Per-Folder User Data Removal:** Never auto-deletes `~/` data. Matching user config/data/cache folders are listed individually with sizes and unchecked checkboxes.
- **Isolated Maintenance & History:** Cleans Pacman cache safely (`paccache -rk2`), cleans AUR cache without touching `/var/cache/pacman/pkg` (`paru -Sc --aur` / `yay -Sc --aur`), detects `.pacnew`/`.pacsave` files (`pacdiff -o`), gates orphan removal behind a warning, and includes a searchable `/var/log/pacman.log` History viewer.
- **Database Lock & Transaction Protection:** Checks `/var/lib/pacman/db.lck` before transactions and disables hard-killing active `pacman` transactions.

---

## Commands Executed Under the Hood

| Action | Command / Mechanism |
| :--- | :--- |
| Inventory & Repo Map | `pacman -Qi`, `pacman -Sl`, `pacman -Qm`, `pacman-conf --repo-list`, `flatpak list` |
| Check Updates | `checkupdates`, `paru -Qua` / `yay -Qua`, `flatpak remote-ls --updates` |
| Update All | `<helper> -Syu && flatpak update -y` (or `pkexec pacman -Syu`) |
| Install Package | `<helper> -S <pkg>` / `pkexec pacman -S <pkg>` / `flatpak install -y <id>` |
| Uninstall Package | `pkexec pacman -Rns <pkg>` (or `-R <pkg>`), `flatpak uninstall -y [--delete-data] <id>` |
| Clean Pacman Cache | `pkexec paccache -rk2` |
| Clean AUR Cache | `paru -Sc --aur` / `yay -Sc --aur` |
| Config & Orphan Checks | `pacdiff -o` (read-only), `pacman -Qdtq` (read-only until confirmed) |

---

## Installation

### Prebuilt Package (GitHub Releases)
Download and install the latest `.pkg.tar.zst` directly with `pacman`:
```bash
gh release download v0.1.0 -R 7zedd7/arch-pkg-manager -p '*.pkg.tar.zst' && sudo pacman -U arch-pkg-manager-*.pkg.tar.zst
```
*(Or download the `.pkg.tar.zst` and `SHA256SUMS` directly from [Releases](https://github.com/7zedd7/arch-pkg-manager/releases) and run `sudo pacman -U <package>.pkg.tar.zst`.)*

### AUR (recommended on Arch Linux)
```bash
paru -S arch-pkg-manager-git
# or
yay -S arch-pkg-manager-git
```

### Manual `makepkg`
```bash
git clone https://github.com/7zedd7/arch-pkg-manager.git
cd arch-pkg-manager/packaging
makepkg -si
```

### Local User Install (`~/.local`)
```bash
git clone https://github.com/7zedd7/arch-pkg-manager.git
cd arch-pkg-manager
./install.sh
```

### Run Directly from Source
```bash
./run.sh
```

---

## License

Licensed under **GPL-3.0-or-later**. See [LICENSE](LICENSE).
