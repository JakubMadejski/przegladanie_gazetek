#!/bin/bash
set -e

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"
UVICORN_BIN="$PROJECT_DIR/.venv/bin/uvicorn"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"

mkdir -p "$LAUNCH_AGENTS_DIR"

echo "=== Konfiguracja usług GazetkoAgent na macOS (Mac mini M2) ==="
echo "Katalog projektu: $PROJECT_DIR"

# 1. Usługa API (FastAPI na porcie 8000)
API_PLIST="$LAUNCH_AGENTS_DIR/com.gazetkoagent.api.plist"
PASSWORD_XML="$(printf '%s' "${GAZETKI_HASLO:-}" | sed 's/&/\&amp;/g; s/</\&lt;/g')"
touch "$API_PLIST" && chmod 600 "$API_PLIST"   # może zawierać hasło
cat <<EOF > "$API_PLIST"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.gazetkoagent.api</string>
    <key>ProgramArguments</key>
    <array>
        <string>$UVICORN_BIN</string>
        <string>api.app:app</string>
        <string>--host</string>
        <string>0.0.0.0</string>
        <string>--port</string>
        <string>8000</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>GAZETKI_BIND</key>
        <string>0.0.0.0</string>
        <!-- Własna domena albo tunel: nazwy po przecinku, np. gazetki.mojadomena.pl -->
        <key>GAZETKI_HOSTS</key>
        <string>${GAZETKI_HOSTS:-}</string>
        <key>GAZETKI_ORIGINS</key>
        <string>${GAZETKI_ORIGINS:-}</string>
        <!-- Hasło do strony; konieczne, gdy tunel wystawia ją do internetu -->
        <key>GAZETKI_HASLO</key>
        <string>$PASSWORD_XML</string>
    </dict>
    <key>WorkingDirectory</key>
    <string>$PROJECT_DIR</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$PROJECT_DIR/logs/api_stdout.log</string>
    <key>StandardErrorPath</key>
    <string>$PROJECT_DIR/logs/api_stderr.log</string>
</dict>
</plist>
EOF

mkdir -p "$PROJECT_DIR/logs"

echo "Usługa launchd została utworzona: $API_PLIST"
echo ""
echo "Aby ją aktywować, wykonaj w terminalu:"
echo "  launchctl load $API_PLIST"
echo ""
echo "Gazetki pobierasz ręcznie, kiedy chcesz:"
echo "  $PYTHON_BIN -m cli.main sync"
echo ""
echo "API będzie dostępne pod adresem: http://localhost:8000"
echo "=== Gotowe! ==="

