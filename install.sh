#!/bin/sh
# Installs PhoneCam for the current user: ~/.local/bin/phonecam and an app launcher entry.
# Устанавливает PhoneCam для текущего пользователя: ~/.local/bin/phonecam и ярлык в меню приложений.
set -e
cd "$(dirname "$0")"
install -Dm755 phonecam.py "$HOME/.local/bin/phonecam"
mkdir -p "$HOME/.local/share/applications"
sed "s|^Exec=.*|Exec=$HOME/.local/bin/phonecam|" phonecam.desktop > "$HOME/.local/share/applications/phonecam.desktop"
echo "PhoneCam installed: $HOME/.local/bin/phonecam (and PhoneCam in the app launcher)"
