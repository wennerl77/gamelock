# gamelock 🔒🎮

Bloqueia seus jogos no Linux até você resolver problemas no **LeetCode**.

Cada problema novo que você resolve libera **30 minutos** de jogo. Fora desse tempo:

- launchers e jogos (Steam, Lutris, Minecraft, qualquer coisa em `~/Games`…) são fechados poucos segundos depois de abrirem, com uma notificação;
- sites de jogos mostram uma página de aviso local no lugar do site.

```
$ gamelock status
🔒 Bloqueado · resolvidos no LeetCode: 101 (+0 novos) · resolva 1 problema = 30 min

# ...resolve um problema no LeetCode...

$ gamelock status
🔓 Liberado por 30:00 · resolvidos no LeetCode: 102 (+1 novo → +30 min)
```

## Como funciona

- **`gamelockd`** é um daemon root e leve: só Python stdlib, uma varredura do `/proc` a cada 3 s e ~15 MB de RAM. Ele **nunca acessa a rede sozinho**.
- **`gamelock status`** é o único momento em que algo consulta o LeetCode. Ele busca o total de problemas resolvidos no seu perfil público (API GraphQL). Cada problema novo desde a última consulta vale `minutes_per_problem` minutos, e o tempo acumula. Refazer um problema não conta.
- A primeira consulta só grava a **linha de base**. Problemas resolvidos antes da instalação não valem.
- O CLI só conversa com o daemon pelo socket `/run/gamelock.sock`. O estado (`/var/lib/gamelock`), o config e os dados pessoais (`/etc/gamelock`) pertencem ao root, então não dá para "se dar" tempo editando um arquivo nem trocar de conta do LeetCode.
- Avisos chegam 5 min e 1 min antes do tempo acabar.

### Como os jogos são detectados

O daemon fecha processos do seu usuário quando:

1. rodam dentro do sandbox de um app flatpak de jogo (pelo cgroup `app-flatpak-<id>-…`);
2. o nome é de um launcher (`steam`, `lutris`, `minecraft-launcher`…);
3. o executável fica numa das `game_dirs`. Isso inclui jogos instalados no futuro;
4. são Wine/Java/Python rodando algo de uma `game_dirs` (inclusive caminhos Wine `Z:\…`) ou com uma palavra-chave como `net.minecraft`.

Um terminal ou gerenciador de arquivos aberto numa pasta de jogos **não** é fechado.

### Página de bloqueio dos sites

Os sites em `blocked_sites` apontam para `127.0.0.1` via `/etc/hosts`. Ali o daemon serve uma página de aviso em HTTP e HTTPS, escutando só em loopback.

Para o HTTPS funcionar sem erro, o gamelock cria uma **CA local restrita por _name constraints_**. Ela só consegue emitir certificados para os domínios da lista, então não serve para interceptar nenhum outro site. A chave fica só com o root, em `/var/lib/gamelock/tls`. Essa CA é marcada como confiável:

- no Chrome/Chromium, pela política `CACertificates` em `/etc/opt/chrome/policies/managed/gamelock.json`. Por isso o Chrome mostra "Gerenciado pela sua organização";
- nos bancos NSS do usuário (`~/.pki/nssdb`, flatpaks, Firefox).

Quando a lista de sites muda, a CA é regenerada sozinha. Depois disso, reinicie o navegador.

## Instalação

Requisitos: Linux com systemd, Python ≥ 3.11, `openssl`, `notify-send` e `certutil` (pacote `nss`).

```bash
git clone https://github.com/wennerl77/gamelock.git
cd gamelock
cp .env.example .env     # preencha seu usuário Linux e seu username do LeetCode
sudo ./install.sh
gamelock status          # grava a linha de base
```

Depois, **reinicie o navegador** por completo. No Chrome flatpak: `flatpak kill com.google.Chrome`.

Sem `.env`, o `install.sh` pergunta o username do LeetCode e usa o usuário que rodou o `sudo`.

## Uso

| Comando | O que faz |
|---|---|
| `gamelock status` | consulta o LeetCode, credita os problemas novos e mostra o estado |
| `gamelock problem` | abre um problema aleatório do LeetCode |
| `journalctl -u gamelock -f` | log: o que foi fechado e por quê |

### Configuração

São dois arquivos:

| Arquivo | Vai para | O que tem |
|---|---|---|
| [`config.toml`](config.toml) (versionado) | `/etc/gamelock/config.toml` | regras genéricas: minutos por problema, launchers, apps flatpak, pastas de jogos e sites |
| `.env` (só no seu PC, ver [`.env.example`](.env.example)) | `/etc/gamelock/gamelock.env` | `GAMELOCK_USER`, `LEETCODE_USERNAME` e os extras pessoais `EXTRA_GAME_DIRS`, `EXTRA_PROCESS_NAMES` e `EXTRA_BLOCKED_SITES`, separados por vírgula |

Depois de editar algum deles, rode `sudo ./install.sh` de novo. Você também pode editar direto os arquivos em `/etc/gamelock`: o daemon os recarrega sozinho.

Para testar a detecção sem fechar nada:

```bash
sudo python3 /opt/gamelock/gamelockd.py --dry-run
```

## Desinstalar

```bash
sudo ./uninstall.sh
```

Isso remove o serviço, os arquivos, o bloco do `/etc/hosts`, a política do Chrome e a CA dos navegadores.

## Limitações

O objetivo é **atrito**, não uma prisão. Com `sudo` você sempre consegue desligar tudo, e os sites podem ser acessados por VPN ou proxy.
