#!/usr/bin/env bash
# Instala o gamelock. Rode com: sudo ./install.sh
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Rode com sudo: sudo $0"; exit 1; }
cd "$(dirname "$(readlink -f "$0")")"

for cmd in python3 openssl runuser notify-send; do
  command -v "$cmd" >/dev/null || { echo "Falta o comando '$cmd'. Instale-o e rode de novo."; exit 1; }
done
python3 -c 'import tomllib' 2>/dev/null || { echo "Precisa de Python 3.11 ou mais novo."; exit 1; }

install -Dm755 -o root -g root gamelockd.py   /opt/gamelock/gamelockd.py
install -Dm755 -o root -g root gamelock       /usr/local/bin/gamelock
install -Dm644 -o root -g root gamelock.service /etc/systemd/system/gamelock.service
install -d  -m700 -o root -g root /var/lib/gamelock
install -d  -m755 -o root -g root /etc/gamelock

CONFIG=/etc/gamelock/config.toml
if [[ -f "$CONFIG" ]]; then
  echo "Mantendo o config existente em $CONFIG"
else
  # config.toml local (pessoal, fora do git) tem prioridade sobre o exemplo
  if [[ -f config.toml ]]; then SRC=config.toml; else SRC=config.example.toml; fi
  install -m644 -o root -g root "$SRC" "$CONFIG"

  if grep -q '__USER__' "$CONFIG"; then
    USER_NAME="${SUDO_USER:-}"
    while [[ -z "$USER_NAME" || "$USER_NAME" == root ]]; do
      read -rp "Usuário Linux que vai ter os jogos bloqueados: " USER_NAME
    done
    sed -i "s/__USER__/$USER_NAME/" "$CONFIG"
  fi
  if grep -q '__LEETCODE_USERNAME__' "$CONFIG"; then
    LC=""
    while [[ ! "$LC" =~ ^[A-Za-z0-9_-]+$ ]]; do
      read -rp "Seu username do LeetCode: " LC
    done
    sed -i "s/__LEETCODE_USERNAME__/$LC/" "$CONFIG"
  fi
  echo "Config criado em $CONFIG (edite com sudo para ajustar jogos e sites)"
fi

systemctl daemon-reload
systemctl enable gamelock
systemctl restart gamelock
sleep 1
systemctl --no-pager --lines=5 status gamelock || true
echo
echo "✅ gamelock instalado."
echo "   1. Rode 'gamelock status' para gravar a linha de base do LeetCode."
echo "   2. Reinicie o navegador para ele aceitar a página de bloqueio."
