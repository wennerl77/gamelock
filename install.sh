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

# config genérico: sempre a versão do repositório
install -m644 -o root -g root config.toml /etc/gamelock/config.toml

# dados pessoais: .env local > o já instalado > perguntar
ENV_FILE=/etc/gamelock/gamelock.env
if [[ -f .env ]]; then
  install -m600 -o root -g root .env "$ENV_FILE"
  echo "Dados pessoais copiados de .env para $ENV_FILE"
elif [[ -f "$ENV_FILE" ]]; then
  echo "Mantendo os dados pessoais em $ENV_FILE"
else
  install -m600 -o root -g root .env.example "$ENV_FILE"
  echo "Sem .env: vou criar $ENV_FILE a partir do .env.example"
fi

get_env() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -1 | tr -d "\"'"; }
set_env() { sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"; }

U=$(get_env GAMELOCK_USER)
if [[ -z "$U" || "$U" == seu_usuario_linux ]] || ! id "$U" &>/dev/null; then
  U="${SUDO_USER:-}"
  while [[ -z "$U" || "$U" == root ]] || ! id "$U" &>/dev/null; do
    read -rp "Usuário Linux que vai ter os jogos bloqueados: " U
  done
  set_env GAMELOCK_USER "$U"
fi
LC=$(get_env LEETCODE_USERNAME)
if [[ ! "$LC" =~ ^[A-Za-z0-9_-]+$ || "$LC" == seu_username_leetcode ]]; then
  LC=""
  while [[ ! "$LC" =~ ^[A-Za-z0-9_-]+$ ]]; do
    read -rp "Seu username do LeetCode: " LC
  done
  set_env LEETCODE_USERNAME "$LC"
fi
echo "Usuário: $U · LeetCode: $LC"

systemctl daemon-reload
systemctl enable gamelock
systemctl restart gamelock
sleep 1
systemctl --no-pager --lines=5 status gamelock || true
echo
echo "✅ gamelock instalado."
echo "   1. Rode 'gamelock status' para gravar a linha de base do LeetCode."
echo "   2. Reinicie o navegador para ele aceitar a página de bloqueio."
