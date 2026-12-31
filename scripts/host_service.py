"""Manage continuous hosted and preview services on Andijon / Namangan.

Uses:
  - Per-user systemd services (`~/.config/systemd/user/jarvis-host-<slug>.service`)
    running apps on dedicated localhost ports (8900-8999).
  - Unprivileged per-user nginx. By default (Sanjar's rule, ticket 234983b5) a service is reached on
    the server's Tailscale address: `http://<tailscale-ip>:<app port + 100>` -> `127.0.0.1:<app port>`;
    no subdomain, no DNS record, not open to the public internet (nginx binds only the Tailscale IP).
  - Only with `--public` (when Sanjar explicitly asks): also `127.0.0.1:8880` routing
    `<slug>.sanjarbek17.uz` behind the server's Cloudflare tunnel, plus its DNS record.
    A service that already has a subdomain keeps it.

CLI usage (used by remote workers on the server):
  .venv/bin/python scripts/host_service.py start <slug> --cwd <dir> --cmd "<command>" [--port 8901] [--health /health] [--preview] [--public] [--desc "..."]
  .venv/bin/python scripts/host_service.py stop <slug>
  .venv/bin/python scripts/host_service.py list
"""
import argparse
import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from core import outbox  # noqa: E402
from core.config import NODE_NAME, STATE  # noqa: E402

HOSTED_DIR = Path.home() / "var" / "hosted"
CONF_DIR = HOSTED_DIR / "conf.d"
LOG_DIR = HOSTED_DIR / "logs"
PROXY_CONF_DIR = Path.home() / ".config" / "jarvis-hosted"
PROXY_CONF = PROXY_CONF_DIR / "nginx.conf"
UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
REGISTRY = STATE / "hosted_services.json"

PROXY_PORT = int(os.environ.get("JARVIS_PROXY_PORT", "8880"))
PORT_MIN = 8900
PORT_MAX = 8999
TS_PORT_OFFSET = 100  # Tailscale-facing nginx port = app port + this (apps stay on 127.0.0.1)
DOMAIN_SUFFIX = os.environ.get("JARVIS_HOSTED_DOMAIN", "sanjarbek17.uz")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


def sanitize_slug(raw: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", raw.strip().lower()).strip("-")[:40]
    if not s or not _SLUG_RE.match(s):
        raise ValueError(f"Invalid service slug: {raw!r}")
    return s


def domain_for(slug: str) -> str:
    return f"{sanitize_slug(slug)}.{DOMAIN_SUFFIX}"


def tailscale_ip() -> str:
    """This server's Tailscale IPv4 (100.x); "" when Tailscale is down."""
    for cmd in (["tailscale", "ip", "-4"], ["ip", "-4", "-o", "addr", "show", "dev", "tailscale0"]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        m = re.search(r"\b(100\.\d+\.\d+\.\d+)\b", r.stdout) if r.returncode == 0 else None
        if m:
            return m.group(1)
    return ""


def tailscale_port(port: int) -> int:
    return int(port) + TS_PORT_OFFSET


def _read_registry() -> dict[str, dict]:
    try:
        data = json.loads(REGISTRY.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _write_registry(data: dict[str, dict]) -> None:
    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(REGISTRY)


def _port_in_use(port: int) -> bool:
    with contextlib.suppress(OSError):
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    return False


def allocate_port(slug: str, preferred: int | None = None) -> int:
    """Return existing port for slug, preferred port if free, or next free port in 8900-8999."""
    reg = _read_registry()
    if preferred:
        return int(preferred)
    existing = reg.get(slug, {}).get("port")
    if isinstance(existing, int) and PORT_MIN <= existing <= PORT_MAX:
        return existing
    used = {int(v["port"]) for v in reg.values() if isinstance(v, dict) and str(v.get("port", "")).isdigit()}
    for p in range(PORT_MIN, PORT_MAX + 1):
        if p not in used and not _port_in_use(p):
            return p
    raise RuntimeError(f"No free ports left in {PORT_MIN}-{PORT_MAX}")


def ensure_proxy_config() -> None:
    """Write user-space nginx.conf on 127.0.0.1:8880 loading hosted app vhosts."""
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    PROXY_CONF_DIR.mkdir(parents=True, exist_ok=True)
    temp_dir = HOSTED_DIR / "tmp"
    for sub in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"):
        (temp_dir / sub).mkdir(parents=True, exist_ok=True)

    conf = (
        "worker_processes 2;\n"
        f"pid {HOSTED_DIR}/nginx.pid;\n"
        f"error_log {LOG_DIR}/nginx-error.log warn;\n\n"
        "events {\n"
        "    worker_connections 512;\n"
        "}\n\n"
        "http {\n"
        "    include /etc/nginx/mime.types;\n"
        "    default_type application/octet-stream;\n"
        f"    access_log {LOG_DIR}/nginx-access.log;\n"
        f"    client_body_temp_path {temp_dir}/client_body;\n"
        f"    proxy_temp_path {temp_dir}/proxy;\n"
        f"    fastcgi_temp_path {temp_dir}/fastcgi;\n"
        f"    uwsgi_temp_path {temp_dir}/uwsgi;\n"
        f"    scgi_temp_path {temp_dir}/scgi;\n"
        "    client_max_body_size 100m;\n"
        "    sendfile on;\n\n"
        "    server {\n"
        f"        listen 127.0.0.1:{PROXY_PORT} default_server;\n"
        "        location / {\n"
        "            return 404 '{\"ok\":false,\"error\":\"no hosted service configured for host\"}';\n"
        "            default_type application/json;\n"
        "        }\n"
        "    }\n\n"
        f"    include {CONF_DIR}/*.conf;\n"
        "}\n"
    )
    PROXY_CONF.write_text(conf)


def _server_block(listen: str, server_name: str, port: int) -> str:
    return (
        "server {\n"
        f"    listen {listen};\n"
        f"    server_name {server_name};\n"
        "    location / {\n"
        f"        proxy_pass http://127.0.0.1:{port};\n"
        "        proxy_http_version 1.1;\n"
        "        proxy_set_header Host $host;\n"
        "        proxy_set_header X-Real-IP $remote_addr;\n"
        "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        "        proxy_set_header X-Forwarded-Proto $scheme;\n"
        "        proxy_set_header Upgrade $http_upgrade;\n"
        "        proxy_set_header Connection \"upgrade\";\n"
        "        proxy_read_timeout 120s;\n"
        "    }\n"
        "}\n"
    )


def _write_vhost(slug: str, domain: str, port: int, ts_ip: str = "") -> Path:
    """Tailscale listener (when ts_ip is known) + the public subdomain one (only if domain)."""
    ensure_proxy_config()
    vhost = CONF_DIR / f"{slug}.conf"
    text = ""
    if ts_ip:
        text += _server_block(f"{ts_ip}:{tailscale_port(port)}", "_", port)
    if domain:
        text += _server_block(f"127.0.0.1:{PROXY_PORT}", domain, port)
    vhost.write_text(text)
    return vhost


def _reload_proxy() -> None:
    ensure_proxy_config()
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    proxy_unit = UNIT_DIR / "jarvis-proxy.service"
    proxy_unit.write_text(
        "[Unit]\n"
        "Description=Jarvis User Reverse Proxy (127.0.0.1:8880)\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart=/usr/sbin/nginx -g \"daemon off;\" -c {PROXY_CONF} -p {HOSTED_DIR}\n"
        "Restart=always\n"
        "RestartSec=2\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    subprocess.run(["/usr/sbin/nginx", "-t", "-c", str(PROXY_CONF), "-p", str(HOSTED_DIR)], check=True, capture_output=True, text=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, capture_output=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "jarvis-proxy.service"], check=False, capture_output=True)
    subprocess.run(["systemctl", "--user", "reload-or-restart", "jarvis-proxy.service"], check=False, capture_output=True)


def _probe_url(base: str, health_path: str, timeout: float = 2.0) -> tuple[bool, int, str]:
    """GET base+health_path (then base+"/"); return (answered below 500, status or 0, path used)."""
    path = health_path if health_path.startswith("/") else f"/{health_path}"
    for candidate in (path, "/"):
        try:
            req = urllib.request.Request(f"{base}{candidate}", method="GET", headers={"User-Agent": "jarvis-hosted-check"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status < 500:
                    return True, resp.status, candidate
        except urllib.error.HTTPError as e:
            if e.code < 500:
                return True, e.code, candidate
        except Exception:
            continue
    return False, 0, ""


def _probe_local(port: int, health_path: str = "/health") -> tuple[bool, int]:
    """Return (healthy, http_status_or_0)."""
    if not _port_in_use(port):
        return False, 0
    ok, status, _ = _probe_url(f"http://127.0.0.1:{port}", health_path)
    return ok, status


PUBLIC_RESOLVERS = ("1.1.1.1", "8.8.8.8")


def _resolves(resolver: str, domain: str) -> bool:
    """True when the public resolver answers an A record for domain (direct UDP query, so the
    server's own, possibly broken or cached, resolver never decides)."""
    import random
    import struct
    qid = random.randrange(65536)
    q = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    q += b"".join(bytes([len(p)]) + p.encode() for p in domain.rstrip(".").split(".")) + b"\x00" + struct.pack(">HH", 1, 1)
    for _ in range(2):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
                sk.settimeout(3.0)
                sk.sendto(q, (resolver, 53))
                data, _addr = sk.recvfrom(1500)
        except OSError:
            continue
        if len(data) < 12 or struct.unpack(">H", data[:2])[0] != qid:
            continue
        rcode, ancount = data[3] & 0x0F, struct.unpack(">H", data[6:8])[0]
        return rcode == 0 and ancount > 0
    return False


def check_public(domain: str, health_path: str, local_status: int, wait: float = 0.0) -> dict:
    """Is https://<domain> really reachable from outside? Resolves on 1.1.1.1 and 8.8.8.8, and the
    public HTTPS answer matches what the local app answers (a different server's catch-all 404
    is not "live"). Retries up to `wait` seconds for DNS to propagate."""
    deadline = time.time() + wait
    while True:
        dns = {r: _resolves(r, domain) for r in PUBLIC_RESOLVERS}
        ok, status, _ = _probe_url(f"https://{domain}", health_path, timeout=6.0) if all(dns.values()) else (False, 0, "")
        live = all(dns.values()) and ok and (not local_status or status == local_status)
        if live or time.time() >= deadline:
            reason = ""
            if not all(dns.values()):
                reason = "no public DNS record (" + ", ".join(r for r, v in dns.items() if not v) + " can't resolve it)"
            elif not ok:
                reason = "https did not answer"
            elif not live:
                reason = f"https answers {status} but the app answers {local_status}: the name points at another server"
            return {"live": live, "dns": dns, "https_status": status, "reason": reason, "checked_at": time.time()}
        time.sleep(2.0)


def check_tailscale(url: str, health_path: str, local_status: int) -> dict:
    """Does the Tailscale URL answer (through nginx) the way the app does locally?"""
    ok, status, _ = _probe_url(url, health_path, timeout=6.0)
    live = ok and (not local_status or status == local_status)
    reason = "" if live else ("nothing answers on the Tailscale address" if not ok
                              else f"Tailscale address answers {status} but the app answers {local_status}")
    return {"live": live, "https_status": status, "reason": reason, "checked_at": time.time()}


def _tunnel_id() -> str:
    """This server's tunnel id from its cloudflared config (the one serving *.<domain>)."""
    for conf in (Path("/etc/cloudflared/config.yml"), Path.home() / ".cloudflared" / "config.yml"):
        try:
            for line in conf.read_text().splitlines():
                m = re.match(r"^tunnel:\s*([\w-]+)\s*$", line)
                if m:
                    return m.group(1)
        except OSError:
            continue
    return ""


RESERVED_PREFIXES = ("node-", "ssh-", "grafana-", "jarvis", "www")


def ensure_dns(domain: str) -> dict:
    """Point domain's Cloudflare CNAME at THIS server's tunnel. `--overwrite-dns` so a name that
    moved from another server is re-pointed (without it cloudflared says "already exists" and the
    name keeps serving the old server). Never overwrites infrastructure names."""
    label = domain.split(".")[0]
    if label.startswith(RESERVED_PREFIXES):
        return {"ok": False, "error": f"{label!r} is a reserved infrastructure name"}
    tunnel = _tunnel_id()
    if not tunnel:
        return {"ok": False, "error": "no tunnel id found in cloudflared config"}
    try:
        r = subprocess.run(
            ["cloudflared", "tunnel", "route", "dns", "--overwrite-dns", tunnel, domain],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": str(e)}
    out = (r.stdout + r.stderr).strip()
    return {"ok": r.returncode == 0, "output": out[-300:]}


def start_service(
    slug: str,
    cwd: str,
    cmd: str,
    port: int | None = None,
    health_path: str = "/health",
    continuous: bool = True,
    description: str = "",
    project: str = "",
    env: dict[str, str] | None = None,
    public: bool = False,
) -> dict:
    """Create/restart systemd user service + user nginx vhost for a project web/backend service.
    Default: reachable on the Tailscale address only, no subdomain. `public=True` (Sanjar asked for it,
    or the service already had one) also adds <slug>.sanjarbek17.uz with its DNS record."""
    if project and (why := outbox.project_stopped(project)):
        raise RuntimeError(f"{project} is stopped ({why}); resume it before starting services.")
    slug = sanitize_slug(slug)
    port = allocate_port(slug, port)
    public = bool(public or _read_registry().get(slug, {}).get("domain"))
    domain = domain_for(slug) if public else ""
    ts_ip = tailscale_ip()
    if not ts_ip and not public:
        raise RuntimeError("Tailscale is not up on this server, so there is no Tailscale address to host on.")
    url = f"http://{ts_ip}:{tailscale_port(port)}" if ts_ip else f"https://{domain}"
    unit_name = f"jarvis-host-{slug}.service"
    work_dir = Path(cwd).expanduser().resolve()
    if not work_dir.is_dir():
        raise FileNotFoundError(f"Service directory not found: {work_dir}")

    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    home = str(Path.home())
    path_env = (
        f"{home}/flutter/bin:{home}/Android/Sdk/platform-tools:"
        f"{home}/Android/Sdk/cmdline-tools/latest/bin:{home}/.local/bin:/usr/local/bin:/usr/bin:/bin"
    )
    env_lines = [
        f"Environment=PORT={port}",
        f"Environment=HOST=127.0.0.1",
        f"Environment=PATH={path_env}",
    ]
    for k, v in (env or {}).items():
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            clean_v = str(v).replace("\n", " ")
            env_lines.append(f"Environment={k}={clean_v}")

    restart_policy = "always" if continuous else "no"
    unit_body = (
        "[Unit]\n"
        f"Description=Jarvis Hosted Service: {slug} ({domain or url})\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={work_dir}\n"
        + "\n".join(env_lines)
        + "\n"
        f"ExecStart=/bin/bash -lc {json.dumps(cmd)}\n"
        f"Restart={restart_policy}\n"
        "RestartSec=3\n"
        f"StandardOutput=append:{LOG_DIR}/{slug}.log\n"
        f"StandardError=append:{LOG_DIR}/{slug}.log\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    (UNIT_DIR / unit_name).write_text(unit_body)
    _write_vhost(slug, domain, port, ts_ip)

    _reload_proxy()
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True)
    if continuous:
        subprocess.run(["systemctl", "--user", "enable", unit_name], check=False, capture_output=True)
    subprocess.run(["systemctl", "--user", "restart", unit_name], check=True, capture_output=True, text=True)

    healthy, status_code = False, 0
    for _ in range(25):
        healthy, status_code = _probe_local(port, health_path)
        if healthy:
            break
        time.sleep(0.5)

    active = (
        subprocess.run(["systemctl", "--user", "is-active", unit_name], capture_output=True, text=True)
        .stdout.strip()
        == "active"
    )

    info = {
        "slug": slug,
        "node": NODE_NAME,
        "project": project,
        "description": description,
        "unit": unit_name,
        "cwd": str(work_dir),
        "cmd": cmd,
        "port": port,
        "domain": domain,
        "tailscale_ip": ts_ip,
        "tailscale_port": tailscale_port(port) if ts_ip else 0,
        "url": url,
        "health_path": health_path,
        "continuous": continuous,
        "active": active,
        "healthy": healthy,
        "http_status": status_code,
        "updated_at": time.time(),
    }
    info["local_healthy"] = healthy
    if domain:
        info["dns"] = ensure_dns(domain)
        # "healthy" means the PUBLIC link opens, not just the local port (ticket 04e925ad).
        info["public"] = check_public(domain, health_path, status_code, wait=45.0 if healthy else 0.0)
        info["healthy"] = bool(healthy and info["public"]["live"])
        if healthy and not info["public"]["live"]:
            info["problem"] = f"{domain} is NOT live: {info['public']['reason']}; DNS step: {info['dns'].get('error') or info['dns'].get('output', '')}"
    else:
        # no subdomain: "healthy" = the Tailscale address answers like the app does
        info["public"] = check_tailscale(url, health_path, status_code)
        info["healthy"] = bool(healthy and info["public"]["live"])
        if healthy and not info["public"]["live"]:
            info["problem"] = f"{url} is NOT reachable: {info['public']['reason']}"
    reg = _read_registry()
    reg[slug] = info
    _write_registry(reg)
    return info


def stop_service(slug: str, remove: bool = False) -> dict:
    """Stop (and optionally remove) a hosted service unit and vhost."""
    slug = sanitize_slug(slug)
    unit_name = f"jarvis-host-{slug}.service"
    subprocess.run(["systemctl", "--user", "disable", "--now", unit_name], check=False, capture_output=True)
    vhost = CONF_DIR / f"{slug}.conf"
    if vhost.exists():
        vhost.unlink(missing_ok=True)
        with contextlib.suppress(Exception):
            _reload_proxy()
    reg = _read_registry()
    entry = reg.get(slug, {"slug": slug, "unit": unit_name})
    if remove:
        reg.pop(slug, None)
        (UNIT_DIR / unit_name).unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, capture_output=True)
    else:
        entry["active"] = False
        entry["healthy"] = False
        entry["updated_at"] = time.time()
        reg[slug] = entry
    _write_registry(reg)
    return {"ok": True, "slug": slug, "stopped": True, "removed": remove}


def _status_of(slug: str, info: dict) -> dict:
    unit_name = info.get("unit") or f"jarvis-host-{slug}.service"
    active = (
        subprocess.run(["systemctl", "--user", "is-active", unit_name], capture_output=True, text=True)
        .stdout.strip()
        == "active"
    )
    port = int(info.get("port") or 0)
    healthy, status_code = _probe_local(port, info.get("health_path") or "/health") if active and port else (False, 0)
    if not healthy:
        public = {"live": False, "reason": "service not running locally"}
    elif info.get("domain"):
        public = check_public(info["domain"], info.get("health_path") or "/health", status_code)
    else:
        public = check_tailscale(info.get("url") or "", info.get("health_path") or "/health", status_code)
    return {**info, "active": active, "local_healthy": healthy, "healthy": bool(healthy and public["live"]),
            "public": public, "http_status": status_code}


def list_services() -> list[dict]:
    """Live status for every registered service. `healthy` includes the public URL (DNS + https)."""
    from concurrent.futures import ThreadPoolExecutor
    items = sorted(_read_registry().items())
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
        return list(pool.map(lambda kv: _status_of(*kv), items))


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage Jarvis hosted services on this server.")
    sub = parser.add_subparsers(dest="action", required=True)

    p_start = sub.add_parser("start", help="Start or restart a hosted service")
    p_start.add_argument("slug")
    p_start.add_argument("--cwd", required=True)
    p_start.add_argument("--cmd", required=True)
    p_start.add_argument("--port", type=int, default=None)
    p_start.add_argument("--health", default="/health")
    p_start.add_argument("--preview", action="store_true")
    p_start.add_argument("--public", action="store_true", help="also create <slug>.sanjarbek17.uz (only when Sanjar asked)")
    p_start.add_argument("--project", default="")
    p_start.add_argument("--desc", default="")

    p_stop = sub.add_parser("stop", help="Stop a hosted service")
    p_stop.add_argument("slug")
    p_stop.add_argument("--remove", action="store_true")

    sub.add_parser("list", help="List hosted services and health status")

    args = parser.parse_args()
    if args.action == "start":
        res = start_service(
            args.slug,
            cwd=args.cwd,
            cmd=args.cmd,
            port=args.port,
            health_path=args.health,
            continuous=not args.preview,
            description=args.desc,
            project=args.project,
            public=args.public,
        )
        print(json.dumps(res, indent=2))
        if res.get("problem"):
            print(f"WARNING: {res['problem']}", file=sys.stderr)
        return 0 if res.get("active") and res.get("healthy") else 1
    if args.action == "stop":
        print(json.dumps(stop_service(args.slug, remove=args.remove), indent=2))
        return 0
    if args.action == "list":
        print(json.dumps(list_services(), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
