#!/bin/sh
# Install MediaMTX as a relay on a Linux ARM board (S7 V7). Run by hand ON THE BOARD, as root:
#   sudo sh install_board.sh [VERSION]          (default v1.22.1; copy mediamtx_board.yml next to this script)
# It downloads the release for this CPU, installs /usr/local/bin/mediamtx and /usr/local/etc/mediamtx.yml,
# and starts it as a systemd service. Nothing here touches the camera, the router or the VPN.
set -eu
VERSION="${1:-v1.22.1}"
case "$(uname -m)" in
  aarch64|arm64) ARCH=linux_arm64 ;;
  armv7l) ARCH=linux_armv7 ;;
  armv6l) ARCH=linux_armv6 ;;
  x86_64) ARCH=linux_amd64 ;;
  *) echo "unsupported CPU: $(uname -m)" >&2; exit 1 ;;
esac
HERE="$(cd "$(dirname "$0")" && pwd)"
[ -f "$HERE/mediamtx_board.yml" ] || { echo "mediamtx_board.yml must be next to this script" >&2; exit 1; }
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
URL="https://github.com/bluenviron/mediamtx/releases/download/${VERSION}/mediamtx_${VERSION}_${ARCH}.tar.gz"
SUMS="https://github.com/bluenviron/mediamtx/releases/download/${VERSION}/checksums.sha256"
fetch() { if command -v curl >/dev/null 2>&1; then curl -fsSL "$1" -o "$2"; else wget -qO "$2" "$1"; fi; }
echo "downloading $URL"
fetch "$URL" "$TMP/m.tgz"
fetch "$SUMS" "$TMP/sums"
WANT="$(grep " mediamtx_${VERSION}_${ARCH}.tar.gz\$" "$TMP/sums" | cut -d' ' -f1)"
GOT="$(sha256sum "$TMP/m.tgz" | cut -d' ' -f1)"
[ -n "$WANT" ] && [ "$WANT" = "$GOT" ] || { echo "checksum mismatch for $URL" >&2; exit 1; }
tar -xzf "$TMP/m.tgz" -C "$TMP" mediamtx
install -m 0755 "$TMP/mediamtx" /usr/local/bin/mediamtx
mkdir -p /usr/local/etc
if [ -f /usr/local/etc/mediamtx.yml ]; then cp /usr/local/etc/mediamtx.yml "/usr/local/etc/mediamtx.yml.bak-$(date +%s)"; fi
install -m 0600 "$HERE/mediamtx_board.yml" /usr/local/etc/mediamtx.yml      # it holds the camera password
cat > /etc/systemd/system/mediamtx.service <<UNIT
[Unit]
Description=MediaMTX relay (camera -> SRT/RTSP)
Wants=network-online.target
After=network-online.target

[Service]
ExecStart=/usr/local/bin/mediamtx /usr/local/etc/mediamtx.yml
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now mediamtx
systemctl --no-pager status mediamtx | head -5
echo "edit the camera URL and OPERATOR-PASSWORD in /usr/local/etc/mediamtx.yml, then: systemctl restart mediamtx"
