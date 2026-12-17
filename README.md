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
- O CLI só conversa com o daemon pelo socket `/run/gamelock.sock`. O estado (`/var/lib/gamelock`) e o config (`/etc/gamelock`) pertencem ao root, então não dá para "se dar" tempo editando um arquivo.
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
sudo ./install.sh        # pergunta seu username do LeetCode
gamelock status          # grava a linha de base
```

Depois, **reinicie o navegador** por completo. No Chrome flatpak: `flatpak kill com.google.Chrome`.

Se existir um `config.toml` na pasta do projeto (ignorado pelo git), o `install.sh` usa ele no lugar do `config.example.toml`. Reinstalar mantém o `/etc/gamelock/config.toml` já instalado.

## Uso

| Comando | O que faz |
|---|---|
| `gamelock status` | consulta o LeetCode, credita os problemas novos e mostra o estado |
| `gamelock problem` | abre um problema aleatório do LeetCode |
| `journalctl -u gamelock -f` | log: o que foi fechado e por quê |

### Configuração

Edite `/etc/gamelock/config.toml` com sudo. O daemon recarrega o arquivo sozinho. Veja os comentários em [`config.example.toml`](config.example.toml): minutos por problema, launchers, apps flatpak, pastas de jogos e sites.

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
