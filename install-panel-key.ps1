$ErrorActionPreference = 'Stop'
$keyFile = Join-Path $HOME '.ssh\maxvol_panel_ed25519.pub'
$key = (Get-Content -LiteralPath $keyFile -Raw).Trim()
if ($key -cnotmatch '^ssh-ed25519 [A-Za-z0-9+/]{68} maxvol-panel$') {
    throw 'Expected a dedicated MAXVOL Ed25519 public key.'
}
$setup = @'
set -eu
user=maxvol-tunnel
home=/home/maxvol-tunnel
if id "$user" >/dev/null 2>&1; then
    test "$(getent passwd "$user" | cut -d: -f6,7)" = "$home:/usr/sbin/nologin"
    test "$(id -Gn "$user")" = "$user"
else
    test ! -e "$home"
    useradd --create-home --user-group --shell /usr/sbin/nologin "$user"
fi
install -d -o root -g root -m 755 "$home" "$home/.ssh"
auth="$home/.ssh/authorized_keys"
entry='restrict,port-forwarding,permitopen="127.0.0.1:8768",command="/bin/false" PUBLIC_KEY'
if test -e "$auth"; then
    test "$(cat "$auth")" = "$entry" || { echo "Existing key differs. Stopping."; exit 1; }
else
    (set -C; umask 022; printf '%s\n' "$entry" > "$auth")
fi
chmod 644 "$auth"
echo "MAXVOL panel public key installed."
'@
Write-Host 'MAXVOL - enter your VPS password once at the SSH prompt. Input is hidden.'
$setup.Replace('PUBLIC_KEY', $key) | ssh.exe -T -o StrictHostKeyChecking=yes maxvol "tr -d '\r' | sh -se"
if ($LASTEXITCODE -ne 0) { throw 'SSH setup failed.' }
Write-Host 'Done. You can close this setup window.'
