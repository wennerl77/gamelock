#!/usr/bin/env bash
# Remove o gamelock por completo. Rode com: sudo ./uninstall.sh
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Rode com sudo: sudo $0"; exit 1; }

USER_NAME=$(sed -n 's/^GAMELOCK_USER=//p' /etc/gamelock/gamelock.env 2>/dev/null | tail -1 | tr -d "\"'" || true)
systemctl disable --now gamelock 2>/dev/null || true

# remove a CA local dos navegadores do usuário
if [[ -n "$USER_NAME" ]]; then
  H=$(getent passwd "$USER_NAME" | cut -d: -f6)
  for d in "$H/.pki/nssdb" "$H"/.var/app/*/data/pki/nssdb "$H"/.mozilla/firefox/* "$H"/.var/app/*/.mozilla/firefox/*; do
    [[ -f "$d/cert9.db" ]] || continue
    for _ in 1 2 3 4 5; do
      runuser -u "$USER_NAME" -- certutil -d "sql:$d" -D -n "gamelock (bloqueio local de sites)" 2>/dev/null || break
    done
  done
fi
rm -f /etc/systemd/system/gamelock.service /usr/local/bin/gamelock /run/gamelock.sock
rm -rf /opt/gamelock /var/lib/gamelock /etc/gamelock
rm -f /etc/opt/chrome/policies/managed/gamelock.json
systemctl daemon-reload

# tira o bloco de sites do /etc/hosts (escrevendo no mesmo arquivo)
python3 -I - <<'EOF'
p = "/etc/hosts"
lines, skip = [], False
for l in open(p).read().splitlines():
    if l.strip() == "# >>> gamelock >>>": skip = True; continue
    if l.strip() == "# <<< gamelock <<<": skip = False; continue
    if not skip: lines.append(l)
while lines and not lines[-1].strip(): lines.pop()
open(p, "w").write("\n".join(lines) + "\n")
EOF

echo "gamelock removido."
