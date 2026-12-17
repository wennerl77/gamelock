#!/usr/bin/env python3
"""gamelockd: mantém os jogos fechados até você resolver problemas no LeetCode.

Daemon leve (só stdlib). A cada TICK segundos ele olha /proc e fecha os
processos de jogos do usuário enquanto não houver tempo liberado. Ele só
acessa a rede quando o CLI `gamelock status` pede, para contar quantos
problemas você resolveu no LeetCode.

    gamelockd.py                      # modo normal (root, via systemd)
    gamelockd.py --dry-run            # só mostra o que seria fechado
    gamelockd.py --config arquivo     # outro config (para testes)
    gamelockd.py --env arquivo        # outro .env (para testes)
"""
import glob
import html
import http.server
import json
import os
import pwd
import re
import signal
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request

CONFIG_PATH = "/etc/gamelock/config.toml"   # config genérico (vem do repositório)
ENV_PATH = "/etc/gamelock/gamelock.env"     # dados pessoais (vem do seu .env)
STATE_PATH = "/var/lib/gamelock/state.json"
SOCKET_PATH = "/run/gamelock.sock"
HOSTS_PATH = "/etc/hosts"
HOSTS_BEGIN = "# >>> gamelock >>>"
HOSTS_END = "# <<< gamelock <<<"
TICK = 3                 # segundos entre varreduras do /proc
KILL_GRACE = 3           # segundos entre SIGTERM e SIGKILL
BLOCK_NOTIFY_GAP = 10     # s; outro aviso do mesmo jogo só depois disso
TLS_DIR = "/var/lib/gamelock/tls"          # chaves (só root)
CA_PUBLIC = "/etc/gamelock/ca.crt"         # certificado público da CA
CA_NICK = "gamelock (bloqueio local de sites)"
# O Chrome novo (>=131) usa o próprio banco de certificados e ignora o NSS do
# sistema. A política CACertificates é o jeito suportado de confiar na CA.
# O Chrome flatpak importa as políticas desta pasta do host.
CHROME_POLICY = "/etc/opt/chrome/policies/managed/gamelock.json"
FRIENDLY = {"steam": "Steam", "steamwebhelper": "Steam", "reaper": "Steam",
            "minecraft-launc": "Minecraft", "curseforge": "CurseForge",
            "lutris": "Lutris", "java": "Minecraft"}
STATUS_MIN_INTERVAL = 10  # não consulta o LeetCode mais de 1x a cada 10 s

# Executáveis que "rodam" outros programas (Wine, Java, Python...). Para esses,
# o argv e o cwd também são verificados. Para o resto (bash, ls, nautilus...),
# não, para não fechar o seu terminal só porque você está dentro de ~/Games.
RUNNER_RE = re.compile(r"^(wine.*|.*preloader|java|javaw|proton|python3?[\d.]*|mono|box64)$")
FLATPAK_LAUNCHERS = {"flatpak", "bwrap", "flatpak-spawn"}

DRY_RUN = "--dry-run" in sys.argv


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- config

def load_env(path):
    """Lê um arquivo KEY=VALUE (estilo .env): ignora comentários e aspas."""
    env = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip().removeprefix("export ").strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                env[key] = val
    except FileNotFoundError:
        pass
    return env


def env_list(env, key):
    """Lista separada por vírgulas: "a, b,c" -> ["a", "b", "c"]."""
    return [x.strip() for x in env.get(key, "").split(",") if x.strip()]


class Config:
    def __init__(self, path, env_path):
        self.path = path
        self.env_path = env_path
        self.mtime = None
        self.reload()

    def _mtimes(self):
        def m(p):
            try:
                return os.stat(p).st_mtime
            except FileNotFoundError:
                return None
        return (m(self.path), m(self.env_path))

    def reload_if_changed(self):
        try:
            if self._mtimes() != self.mtime:
                self.reload()
                log("config recarregado")
                return True
        except Exception as e:  # config quebrado: mantém o anterior
            log(f"erro ao recarregar config: {e}")
        return False

    def reload(self):
        mtimes = self._mtimes()
        with open(self.path, "rb") as f:
            c = tomllib.load(f)
        env = load_env(self.env_path)
        user = env.get("GAMELOCK_USER")
        leetcode = env.get("LEETCODE_USERNAME")
        if not user or not leetcode:
            raise RuntimeError(f"defina GAMELOCK_USER e LEETCODE_USERNAME em {self.env_path}")
        pw = pwd.getpwnam(user)
        home = pw.pw_dir

        def expand(p):
            return os.path.normpath(home + p[1:] if p.startswith("~") else p)

        self.user = user
        self.home = home
        self.uid = pw.pw_uid
        self.leetcode_username = leetcode
        self.minutes_per_problem = int(c.get("minutes_per_problem", 30))
        self.warn_minutes = sorted(int(m) for m in c.get("warn_minutes", [5, 1]))
        self.process_names = {n.lower() for n in
                              c.get("process_names", []) + env_list(env, "EXTRA_PROCESS_NAMES")}
        self.flatpak_apps = list(c.get("flatpak_apps", []))
        self.runner_keywords = [k.lower() for k in c.get("runner_keywords", [])]
        self.game_dirs = [expand(d) for d in
                          c.get("game_dirs", []) + env_list(env, "EXTRA_GAME_DIRS")]
        # Mesmo caminho no formato do Wine: Z:\home\<usuário>\Games
        self.wine_dirs = ["z:" + d.replace("/", "\\").lower() for d in self.game_dirs]
        self.blocked_sites = list(dict.fromkeys(
            c.get("blocked_sites", []) + env_list(env, "EXTRA_BLOCKED_SITES")))
        self.mtime = mtimes


# ---------------------------------------------------------------- state

class State:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.unlocked_until = 0.0
        self.solved_count = None
        self.warned = []
        try:
            with open(path) as f:
                d = json.load(f)
            self.unlocked_until = float(d.get("unlocked_until", 0))
            self.solved_count = d.get("solved_count")
            self.warned = list(d.get("warned", []))
        except FileNotFoundError:
            pass
        except Exception as e:
            log(f"estado ilegível, começando bloqueado: {e}")

    def save(self):
        if DRY_RUN:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"unlocked_until": self.unlocked_until,
                       "solved_count": self.solved_count,
                       "warned": self.warned}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def is_unlocked(self, now=None):
        return (now or time.time()) < self.unlocked_until


# ---------------------------------------------------------------- notificações

def notify(cfg, title, body, urgency="normal"):
    if DRY_RUN:
        log(f"[notify] {title}: {body}")
        return
    env_bus = f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{cfg.uid}/bus"
    try:
        subprocess.run(
            ["runuser", "-u", cfg.user, "--", "env", env_bus,
             "notify-send", "-a", "gamelock", "-u", urgency, "-i", "input-gaming",
             title, body],
            timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log(f"falha ao notificar: {e}")


# ---------------------------------------------------------------- /etc/hosts

def apply_hosts(cfg, locked):
    if DRY_RUN:
        return
    try:
        with open(HOSTS_PATH) as f:
            original = f.read()
    except FileNotFoundError:
        original = ""
    # remove o bloco antigo
    out, skipping = [], False
    for line in original.splitlines():
        if line.strip() == HOSTS_BEGIN:
            skipping = True
            continue
        if line.strip() == HOSTS_END:
            skipping = False
            continue
        if not skipping:
            out.append(line)
    while out and not out[-1].strip():
        out.pop()
    if locked and cfg.blocked_sites:
        out.append("")
        out.append(HOSTS_BEGIN)
        for site in cfg.blocked_sites:
            for host in {site, site[4:] if site.startswith("www.") else "www." + site}:
                out.append(f"127.0.0.1 {host}")
                out.append(f"::1       {host}")
        out.append(HOSTS_END)
    new = "\n".join(out) + "\n"
    if new != original:
        # escreve no mesmo arquivo (sem trocar o inode) para sandboxes que
        # montaram /etc/hosts verem a mudança
        with open(HOSTS_PATH, "w") as f:
            f.write(new)
        log("hosts: " + ("sites bloqueados" if locked else "sites liberados"))


# ---------------------------------------------------------------- HTTPS local (CA restrita)

def blocked_hosts(cfg):
    """Sites base (sem www.) e a lista completa com variantes www."""
    base = sorted({s.removeprefix("www.") for s in cfg.blocked_sites})
    return base, sorted({h for b in base for h in (b, "www." + b)})


def _openssl(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True)


class TLS:
    """CA local com nameConstraints: ela só consegue assinar certificados para
    os sites bloqueados. A chave fica em TLS_DIR (700, root). O certificado
    público é instalado nos bancos NSS do usuário (Chrome etc.)."""

    def __init__(self, cfg):
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ensure(cfg, startup=True)

    def ensure(self, cfg, startup=False):
        os.makedirs(TLS_DIR, mode=0o700, exist_ok=True)
        base, hosts = blocked_hosts(cfg)
        ca_key, ca_crt = f"{TLS_DIR}/ca.key", f"{TLS_DIR}/ca.crt"
        leaf_key, leaf_crt = f"{TLS_DIR}/leaf.key", f"{TLS_DIR}/leaf.crt"
        meta_path = f"{TLS_DIR}/sites.json"
        try:
            with open(meta_path) as f:
                meta = json.load(f)
        except Exception:
            meta = None

        new_ca = meta != base or not os.path.exists(ca_key)
        if new_ca:
            constraints = ",".join(f"permitted;DNS:{b}" for b in base)
            _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                     "-nodes", "-keyout", ca_key, "-out", ca_crt, "-days", "3650",
                     "-subj", "/CN=" + CA_NICK,
                     "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                     "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                     "-addext", "nameConstraints=critical," + constraints)
            log(f"nova CA local para {len(base)} sites")

        leaf_ok = (not new_ca and os.path.exists(leaf_crt) and subprocess.run(
            ["openssl", "x509", "-checkend", str(30 * 86400), "-noout", "-in", leaf_crt],
            capture_output=True).returncode == 0)
        if not leaf_ok:
            ext = f"{TLS_DIR}/leaf.ext"
            with open(ext, "w") as f:
                f.write("basicConstraints=critical,CA:FALSE\n"
                        "keyUsage=critical,digitalSignature\n"
                        "extendedKeyUsage=serverAuth\n"
                        "subjectAltName=" + ",".join(f"DNS:{h}" for h in hosts) + "\n")
            csr = f"{TLS_DIR}/leaf.csr"
            _openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                     "-keyout", leaf_key, "-out", csr, "-subj", "/CN=gamelock")
            _openssl("x509", "-req", "-in", csr, "-CA", ca_crt, "-CAkey", ca_key,
                     "-set_serial", "0x" + os.urandom(16).hex(), "-days", "397",
                     "-extfile", ext, "-out", leaf_crt)
            log("novo certificado da página de bloqueio")

        if new_ca:
            with open(meta_path, "w") as f:
                json.dump(base, f)
        os.makedirs(os.path.dirname(CA_PUBLIC), exist_ok=True)
        with open(ca_crt, "rb") as src, open(CA_PUBLIC, "wb") as dst:
            dst.write(src.read())
        os.chmod(CA_PUBLIC, 0o644)

        write_chrome_policy(ca_crt)
        if new_ca or startup:
            trust_ca(cfg, replace=new_ca)
        self.ctx.load_cert_chain(leaf_crt, leaf_key)


def write_chrome_policy(ca_crt):
    with open(ca_crt) as f:
        pem = f.read()
    der_b64 = "".join(l for l in pem.splitlines() if l and not l.startswith("-----"))
    content = json.dumps({"CACertificates": [der_b64]}, indent=2) + "\n"
    try:
        with open(CHROME_POLICY) as f:
            if f.read() == content:
                return
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(CHROME_POLICY), mode=0o755, exist_ok=True)
    with open(CHROME_POLICY, "w") as f:
        f.write(content)
    os.chmod(CHROME_POLICY, 0o644)
    log(f"política do Chrome atualizada: {CHROME_POLICY}")


def nss_dirs(cfg):
    pats = [f"{cfg.home}/.pki/nssdb",
            f"{cfg.home}/.var/app/*/data/pki/nssdb",
            f"{cfg.home}/.mozilla/firefox/*",
            f"{cfg.home}/.var/app/*/.mozilla/firefox/*"]
    return sorted({d for p in pats for d in glob.glob(p)
                   if os.path.exists(os.path.join(d, "cert9.db"))})


def trust_ca(cfg, replace):
    """Põe a CA nos bancos NSS do usuário (rodando certutil como ele)."""
    def certutil(*args):
        return subprocess.run(["runuser", "-u", cfg.user, "--", "certutil", "-d", *args],
                              capture_output=True, timeout=20).returncode == 0
    for d in nss_dirs(cfg):
        db = "sql:" + d
        present = certutil(db, "-L", "-n", CA_NICK)
        if present and not replace:
            continue
        for _ in range(5):  # remove cópias antigas
            if not certutil(db, "-D", "-n", CA_NICK):
                break
        if certutil(db, "-A", "-t", "C,,", "-n", CA_NICK, "-i", CA_PUBLIC):
            log(f"CA confiável em {d}")
        else:
            log(f"falha ao instalar CA em {d}")


# ---------------------------------------------------------------- página de bloqueio

BLOCK_PAGE = """<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bloqueado · gamelock</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; min-height:100vh; display:grid; place-items:center;
         font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
         background: radial-gradient(1200px 600px at 50% -10%, #2a2346 0%, #111018 60%);
         color:#e8e6f0; }}
  .card {{ width:min(560px, 92vw); padding:40px 36px; border-radius:20px;
          background:#1b1a24; border:1px solid #2e2c3d; box-shadow:0 20px 60px #0008;
          text-align:center; }}
  .lock {{ font-size:56px; line-height:1; }}
  h1 {{ margin:16px 0 6px; font-size:26px; }}
  .site {{ color:#a99cf5; font-weight:600; word-break:break-all; }}
  p {{ color:#b9b6c8; margin:8px 0; }}
  .stats {{ display:flex; gap:12px; justify-content:center; margin:24px 0; }}
  .stat {{ flex:1; background:#23212f; border-radius:12px; padding:14px 8px; }}
  .stat b {{ display:block; font-size:24px; color:#fff; }}
  .stat span {{ font-size:13px; color:#8f8ba3; }}
  a.btn {{ display:inline-block; margin-top:8px; padding:12px 22px; border-radius:12px;
          background:#ffa116; color:#1a1a1a; font-weight:700; text-decoration:none; }}
  a.btn:hover {{ filter:brightness(1.08); }}
  code {{ background:#23212f; padding:2px 8px; border-radius:6px; color:#e8e6f0; }}
  .steps {{ text-align:left; margin:24px auto 0; max-width:400px; color:#b9b6c8; }}
  .steps li {{ margin:6px 0; }}
</style></head>
<body><main class="card">
  <div class="lock">🔒</div>
  <h1>Esse site está bloqueado</h1>
  <p><span class="site">{host}</span> é um site de jogos, e agora é hora de focar.</p>
  <div class="stats">
    <div class="stat"><b>{solved}</b><span>problemas resolvidos</span></div>
    <div class="stat"><b>{mpp} min</b><span>por problema novo</span></div>
  </div>
  <a class="btn" href="https://leetcode.com/problems/random-one-question/all">Resolver um problema no LeetCode</a>
  <ol class="steps">
    <li>Resolva um problema que você ainda não tinha feito.</li>
    <li>Rode <code>gamelock status</code> no terminal.</li>
    <li>Recarregue esta página. Os jogos e sites ficam liberados por {mpp} min.</li>
  </ol>
</main></body></html>
"""


class BlockPageHandler(http.server.BaseHTTPRequestHandler):
    server_version = "gamelock"
    sys_version = ""

    def do_GET(self):
        d = self.server.daemon_obj
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0] or "este site"
        solved = d.state.solved_count if d.state.solved_count is not None else "?"
        body = BLOCK_PAGE.format(host=html.escape(host), solved=solved,
                                 mpp=d.cfg.minutes_per_problem).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_POST = do_GET

    def log_message(self, *args):
        pass


class BlockServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Escuta só em loopback (127.0.0.1 / ::1), nunca na rede."""
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, family, daemon_obj, tls=None):
        self.address_family = family
        self.daemon_obj = daemon_obj
        self.tls = tls
        super().__init__(addr, BlockPageHandler)

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()

    def finish_request(self, request, client_address):
        request.settimeout(10)
        if self.tls is None:
            return super().finish_request(request, client_address)
        with self.tls.ctx.wrap_socket(request, server_side=True) as tls_sock:
            self.RequestHandlerClass(tls_sock, client_address, self)

    def handle_error(self, request, client_address):
        pass  # handshake recusado, cliente fechou etc.


def start_block_servers(daemon_obj, tls):
    for host, family in (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)):
        for port, t in ((80, None), (443, tls)):
            if port == 443 and t is None:
                continue
            try:
                srv = BlockServer((host, port), family, daemon_obj, t)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
            except OSError as e:
                log(f"página de bloqueio indisponível em {host}:{port}: {e}")


# ---------------------------------------------------------------- processos

def _read(path, binary=False):
    try:
        with open(path, "rb" if binary else "r") as f:
            return f.read()
    except Exception:
        return None


def _readlink(path):
    try:
        return os.readlink(path)
    except Exception:
        return ""


def _under(path, dirs):
    return any(path == d or path.startswith(d + "/") for d in dirs)


def match_process(cfg, pid):
    """Retorna o motivo (str) se o pid for um jogo, senão None."""
    base = f"/proc/{pid}"
    raw = _read(base + "/cmdline", binary=True)
    if not raw:
        return None  # thread do kernel ou já morreu
    argv = [a.decode(errors="replace") for a in raw.rstrip(b"\0").split(b"\0")]
    exe = _readlink(base + "/exe").removesuffix(" (deleted)")
    exe_name = os.path.basename(exe).lower()
    comm = (_read(base + "/comm") or "").strip().lower()
    arg0 = os.path.basename(argv[0]).lower() if argv else ""
    arg1 = os.path.basename(argv[1]).lower() if len(argv) > 1 else ""

    # 1) app flatpak de jogo (pelo cgroup, que pega tudo dentro do sandbox)
    cgroup = _read(base + "/cgroup") or ""
    for app in cfg.flatpak_apps:
        if f"app-flatpak-{app}-" in cgroup:
            return f"flatpak {app}"
        if exe_name in FLATPAK_LAUNCHERS and any(app in a for a in argv):
            return f"flatpak run {app}"

    # 2) nome do processo
    for name in (comm, exe_name, arg0):
        if name in cfg.process_names:
            return f"nome {name}"
    if RUNNER_RE.match(exe_name) and arg1 in cfg.process_names:
        return f"script {arg1}"

    # 3) executável (ou argv[0]) dentro de uma pasta de jogos
    if _under(exe, cfg.game_dirs):
        return f"exe {exe}"
    if argv and argv[0].startswith("/") and _under(os.path.normpath(argv[0]), cfg.game_dirs):
        return f"argv0 {argv[0]}"

    # 4) runners (wine/java/python...) rodando algo de uma pasta de jogos
    if RUNNER_RE.match(exe_name) or RUNNER_RE.match(comm) or comm.endswith(".exe") or comm.endswith(".ex"):
        cmd = " ".join(argv).lower()
        if any(k in cmd for k in cfg.runner_keywords):
            return "runner com palavra-chave de jogo"
        for a in argv:
            if a.startswith("/") and _under(os.path.normpath(a), cfg.game_dirs):
                return f"runner arg {a}"
            if any(a.lower().startswith(w) for w in cfg.wine_dirs):
                return f"wine {a}"
        cwd = _readlink(base + "/cwd")
        if _under(cwd, cfg.game_dirs):
            return f"runner cwd {cwd}"
    return None


def game_label(pid, reason):
    if reason.startswith("flatpak"):
        return reason.split()[-1].split(".")[-1]          # Lutris, Minecraft
    comm = (_read(f"/proc/{pid}/comm") or "").strip()
    name = FRIENDLY.get(comm.lower())
    if name:
        return name
    for suffix in (".exe", ".ex", ".x86_64", ".sh"):
        comm = comm.removesuffix(suffix)
    return comm or "Jogo"


def find_games(cfg):
    me = os.getpid()
    found = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            if entry.stat().st_uid != cfg.uid:
                continue
        except Exception:
            continue
        reason = match_process(cfg, pid)
        if reason:
            found[pid] = reason
    return found


# ---------------------------------------------------------------- servidor (socket)

class Daemon:
    def __init__(self, cfg, state):
        self.cfg = cfg
        self.state = state
        self.term_sent = {}          # pid -> hora do SIGTERM
        self.last_blocked_notify = 0
        self.last_blocked_labels = ()
        self.tls = None
        self.last_status = (0, None)  # (hora, resposta) para evitar spam no LeetCode
        self.was_unlocked = state.is_unlocked()
        self.dry_seen = set()
        self.wake = threading.Event()

    # --- LeetCode
    def fetch_solved(self):
        body = json.dumps({
            "query": "query($u:String!){matchedUser(username:$u)"
                     "{submitStats{acSubmissionNum{difficulty count}}}}",
            "variables": {"u": self.cfg.leetcode_username},
        }).encode()
        req = urllib.request.Request(
            "https://leetcode.com/graphql", data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Referer": "https://leetcode.com",
                     "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) gamelock"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
        user = (data.get("data") or {}).get("matchedUser")
        if not user:
            raise RuntimeError(f"usuário '{self.cfg.leetcode_username}' não encontrado no LeetCode")
        for row in user["submitStats"]["acSubmissionNum"]:
            if row["difficulty"] == "All":
                return int(row["count"])
        raise RuntimeError("resposta inesperada do LeetCode")

    def handle_status(self):
        now = time.time()
        t, cached = self.last_status
        if cached and now - t < STATUS_MIN_INTERVAL:
            resp = dict(cached)
            resp["new"] = 0
            resp["gained_minutes"] = 0
            resp["baseline"] = False
            resp["remaining"] = max(0, self.state.unlocked_until - now)
            resp["locked"] = not self.state.is_unlocked(now)
            return resp

        resp = {"minutes_per_problem": self.cfg.minutes_per_problem,
                "new": 0, "gained_minutes": 0, "baseline": False}
        try:
            total = self.fetch_solved()  # rede fora do lock
        except Exception as e:
            total = None
            resp["error"] = f"não consegui consultar o LeetCode: {e}"

        with self.state.lock:
            st = self.state
            if total is not None:
                resp["total"] = total
                if st.solved_count is None:
                    st.solved_count = total
                    resp["baseline"] = True
                    log(f"linha de base: {total} problemas")
                elif total > st.solved_count:
                    new = total - st.solved_count
                    gained = new * self.cfg.minutes_per_problem * 60
                    st.unlocked_until = max(now, st.unlocked_until) + gained
                    st.solved_count = total
                    st.warned = []
                    resp["new"] = new
                    resp["gained_minutes"] = gained // 60
                    log(f"+{new} problema(s) -> +{gained // 60} min")
                st.save()
            resp["locked"] = not st.is_unlocked(now)
            resp["remaining"] = max(0, st.unlocked_until - now)
            resp["solved_count"] = st.solved_count
        if resp["new"] > 0:
            self.wake.set()  # acorda o loop principal para liberar já
        if "error" not in resp:
            self.last_status = (now, resp)
        return resp

    # --- fiscalização
    def tick(self):
        if self.cfg.reload_if_changed() and self.tls:
            try:
                self.tls.ensure(self.cfg)
            except Exception as e:
                log(f"erro ao atualizar certificados: {e}")
        now = time.time()
        warn = None
        with self.state.lock:
            unlocked = self.state.is_unlocked(now)
            remaining = self.state.unlocked_until - now
            if unlocked:
                due = [m for m in self.cfg.warn_minutes
                       if remaining <= m * 60 and m not in self.state.warned]
                if due:
                    warn = min(due)
                    # marca também os avisos maiores, para não chegarem depois
                    self.state.warned.extend(m for m in self.cfg.warn_minutes
                                             if m >= warn and m not in self.state.warned)
                    self.state.save()
        if warn is not None:
            notify(self.cfg, f"⏳ Faltam {warn} min de jogo",
                   "Salve o jogo! Depois disso ele será fechado.", "critical")

        if self.was_unlocked and not unlocked:
            notify(self.cfg, "🔒 Tempo de jogo acabou",
                   "Resolva outro problema no LeetCode e rode `gamelock status`.", "critical")
        if unlocked and not self.was_unlocked:
            notify(self.cfg, "🔓 Jogos liberados",
                   f"Você tem {int(remaining // 60)} min. Divirta-se!")
        self.was_unlocked = unlocked

        apply_hosts(self.cfg, locked=not unlocked)

        if unlocked:
            self.term_sent.clear()
            return

        games = find_games(self.cfg)
        if DRY_RUN:
            for pid, reason in games.items():
                if pid not in self.dry_seen:
                    name = (_read(f"/proc/{pid}/comm") or "?").strip()
                    log(f"[dry-run] fecharia pid {pid} ({name}): {reason}")
            self.dry_seen = set(games)
            return

        newly = []
        for pid, reason in games.items():
            sent = self.term_sent.get(pid)
            try:
                if sent is None:
                    newly.append(game_label(pid, reason))
                    os.kill(pid, signal.SIGTERM)
                    self.term_sent[pid] = now
                    log(f"SIGTERM {pid}: {reason}")
                elif now - sent >= KILL_GRACE:
                    os.kill(pid, signal.SIGKILL)
                    log(f"SIGKILL {pid}: {reason}")
            except ProcessLookupError:
                pass
        self.term_sent = {p: t for p, t in self.term_sent.items() if p in games}

        # um aviso por jogo: repete só se for outro jogo ou depois de BLOCK_NOTIFY_GAP
        labels = tuple(sorted(set(newly)))
        if labels and (labels != self.last_blocked_labels
                       or now - self.last_blocked_notify >= BLOCK_NOTIFY_GAP):
            self.last_blocked_notify = now
            self.last_blocked_labels = labels
            notify(self.cfg, f"🎮 {', '.join(labels)} bloqueado",
                   f"Resolva um problema no LeetCode ({self.cfg.minutes_per_problem} min cada) "
                   "e rode `gamelock status` no terminal.")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        daemon = self.server.daemon_obj
        try:
            line = self.rfile.readline(64).decode().strip()
            if line == "status":
                resp = daemon.handle_status()
            else:
                resp = {"error": f"comando desconhecido: {line!r}"}
        except Exception as e:
            resp = {"error": f"erro interno: {e}"}
        self.wfile.write((json.dumps(resp) + "\n").encode())


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    cfg_path = CONFIG_PATH
    if "--config" in sys.argv:
        cfg_path = sys.argv[sys.argv.index("--config") + 1]
    env_path = ENV_PATH
    if "--env" in sys.argv:
        env_path = sys.argv[sys.argv.index("--env") + 1]
    cfg = Config(cfg_path, env_path)
    state = State(STATE_PATH if not DRY_RUN else "/nonexistent/state.json")
    daemon = Daemon(cfg, state)

    if not DRY_RUN:
        try:
            os.unlink(SOCKET_PATH)
        except FileNotFoundError:
            pass
        server = Server(SOCKET_PATH, Handler)
        os.chmod(SOCKET_PATH, 0o666)
        server.daemon_obj = daemon
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            daemon.tls = TLS(cfg)
        except Exception as e:
            log(f"HTTPS da página de bloqueio desativado: {e}")
        start_block_servers(daemon, daemon.tls)

    stop = threading.Event()

    def on_signal(*_):
        stop.set()
        daemon.wake.set()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    log(f"gamelockd iniciado (usuário {cfg.user}, LeetCode {cfg.leetcode_username}"
        f"{', DRY-RUN' if DRY_RUN else ''})")
    while not stop.is_set():
        try:
            daemon.tick()
        except Exception as e:
            log(f"erro no tick: {e}")
        daemon.wake.wait(TICK)
        daemon.wake.clear()
    log("gamelockd parando")


if __name__ == "__main__":
    main()
