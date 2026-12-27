$ErrorActionPreference = 'Stop'
$folder = Join-Path $HOME '.ssh\maxvol-recovery'
$pub = (Get-Content -Raw -LiteralPath (Join-Path $folder 'fetch.pub')).Trim()
$recipient = (Get-Content -Raw -LiteralPath (Join-Path $folder 'recipient.txt')).Trim()
if ($pub -cnotmatch '^ssh-ed25519 [A-Za-z0-9+/]{68} maxvol-fetch$' -or $recipient -cnotmatch '^age1[a-z0-9]{58}$') { throw 'Unexpected public key format' }
$code = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot 'snapshot_vps.py')
$setup = @'
set -eu
test "$(id -u)" = 0
test -f /opt/maxvol/docker-compose.yml
if ! command -v age >/dev/null; then
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends age </dev/null
fi
user=maxvol-fetch
home=/home/maxvol-fetch
if id "$user" >/dev/null 2>&1; then
  test "$(getent passwd "$user" | cut -d: -f6,7)" = "$home:/bin/sh"
  test "$(id -Gn "$user")" = "$user"
else
  test ! -e "$home"
  useradd --create-home --user-group --shell /bin/sh "$user"
fi
install -d -o root -g root -m 755 "$home" "$home/.ssh" /usr/local/lib/maxvol
install -d -o maxvol -g maxvol-fetch -m 2750 /var/lib/maxvol-recovery
chmod 2750 /var/lib/maxvol-recovery
auth="$home/.ssh/authorized_keys"
entry='restrict,command="/usr/bin/python3 -I /usr/local/lib/maxvol/snapshot_vps.py export" PUBLIC_KEY'
if test -e "$auth"; then
    test "$(cat "$auth")" = "$entry" || { echo "Existing access key differs."; exit 1; }
else
    (set -C; umask 022; printf '%s\n' "$entry" > "$auth")
fi
chmod 644 "$auth"
if test -e /etc/maxvol-recipient.txt; then
    test "$(cat /etc/maxvol-recipient.txt)" = 'RECIPIENT_KEY' || { echo "Recipient differs."; exit 1; }
fi
printf '%s\n' 'RECIPIENT_KEY' > /etc/maxvol-recipient.txt
chmod 644 /etc/maxvol-recipient.txt
cat > /usr/local/lib/maxvol/snapshot_vps.py <<'PY_CODE'
SNAPSHOT_SOURCE
PY_CODE
chmod 644 /usr/local/lib/maxvol/snapshot_vps.py
cat > /etc/systemd/system/maxvol-snapshot.service <<'SERVICE'
[Unit]
Description=MAXVOL encrypted recovery archive
After=docker.service
[Service]
Type=oneshot
User=maxvol
WorkingDirectory=/opt/maxvol
ExecStart=/usr/bin/python3 -I /usr/local/lib/maxvol/snapshot_vps.py capture
UMask=0027
NoNewPrivileges=true
PrivateTmp=true
TimeoutStartSec=5min
SERVICE
cat > /etc/systemd/system/maxvol-snapshot.timer <<'TIMER'
[Unit]
Description=MAXVOL scheduled recovery snapshots
[Timer]
OnCalendar=*-*-* 02,08,14,17,20,23:10:00 Europe/Moscow
Persistent=true
[Install]
WantedBy=timers.target
TIMER
systemctl daemon-reload
systemctl enable --now maxvol-snapshot.timer
if ! systemctl start maxvol-snapshot.service; then
    journalctl -u maxvol-snapshot.service -n 25 --no-pager
    exit 1
fi
systemctl list-timers maxvol-snapshot.timer --no-pager
ls -lh /var/lib/maxvol-recovery
'@
Write-Host 'MAXVOL backup setup. Enter VPS password once. Input is hidden.'
$setup = $setup.Replace('PUBLIC_KEY',$pub).Replace('RECIPIENT_KEY',$recipient).Replace('SNAPSHOT_SOURCE',$code)
$setup | ssh.exe -T -o StrictHostKeyChecking=yes maxvol "tr -d '\r' | bash -se"
if ($LASTEXITCODE -ne 0) { throw 'Snapshot setup failed. Keep this window open for diagnostics.' }
Write-Host 'MAXVOL backup ready. You can close this setup window.'
