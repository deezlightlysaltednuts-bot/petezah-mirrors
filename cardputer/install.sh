#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Installing PeteFilms inside M5CardputerZero-APPLaunch..."
sudo install -m 0755 "$SCRIPT_DIR/petefilms.py" /usr/bin/petefilms
sudo install -m 0644 "$SCRIPT_DIR/petefilms.png" /usr/share/APPLaunch/share/images/petefilms.png

sudo tee /usr/share/APPLaunch/applications/petefilms.desktop >/dev/null <<'EOF'
[Desktop Entry]
Type=Application
Name=PeteFilms
Comment=PeteZah Films player for M5Stack Cardputer Zero
Exec=/usr/bin/petefilms
Icon=share/images/petefilms.png
Terminal=false
Categories=AudioVideo;Video;
StartupNotify=false
EOF
sudo chmod 0644 /usr/share/APPLaunch/applications/petefilms.desktop

echo "PeteFilms installed! Launch PeteFilms from the Cardputer Zero app launcher."
