---
name: public-domain
description: Put a service on a public <name>.sanjarbek17.uz address and prove it opens before giving Sanjar the link. Use whenever a ticket hosts a web app/API/preview, moves a name between servers, or a hosted link "doesn't open" / has no DNS.
---

# Public `<name>.sanjarbek17.uz` address (any worker, any node)

A link is only "live" when it opens from the **outside**. "Service active" and "healthy on
127.0.0.1" are not enough: ticket 04e925ad (coop-arcade) and the earlier case were both
announced live while the name had **no public DNS record** (NXDOMAIN).

History (same class of failure, 3 times): effortless-play (54fa313a: DNS only created when the Mac synced),
coop-arcade (04e925ad: record missing, still reported "active, healthy"), plus the case that hid it: a failed
DNS step was ignored and health was local-only. Both fixed in `host_service.py`; this skill is the checklist.

## How it works
`*.sanjarbek17.uz` → Cloudflare (proxied CNAME to a server's tunnel `<uuid>.cfargotunnel.com`) →
that server's `cloudflared` (`/etc/cloudflared/config.yml`, wildcard ingress) → user nginx
`127.0.0.1:8880` (`jarvis-proxy.service`) → `127.0.0.1:<port 8900-8999>` → the app (systemd user unit
`jarvis-host-<slug>`). Only the **DNS record per name** is not covered by the wildcard: it must exist
and point at the tunnel of the server that actually runs the service.

## Steps
1. **Server**: host on the node you are running on (`hostname`; Namangan/Andijon have the wildcard
   ingress). Don't host on a node without `*.sanjarbek17.uz` in its cloudflared config.
2. **Start it** (does port, unit, nginx vhost and DNS in one go):
   `<jarvis>/.venv/bin/python <jarvis>/scripts/host_service.py start <slug> --cwd <dir> --cmd "<cmd>" --health <path> --project "<Project>"`
   - The app must listen on `$PORT` (env, set by the unit) on `127.0.0.1`.
   - Port is allocated from 8900-8999 and remembered in `var/state/hosted_services.json`.
   - The DNS step runs `cloudflared tunnel route dns --overwrite-dns <this server's tunnel id> <slug>.sanjarbek17.uz`
     using the node's `~/.cloudflared/cert.pem` (sanjarbek17.uz zone; credential by name/file only, never print it).
3. **Exit code and `problem`**: the command exits 0 only if the unit is active AND the public check
   passed. Non-zero or a `problem` field = NOT live; fix it, never report the link.
4. **A name that moves servers**: just run `start` on the new server. `--overwrite-dns` re-points the
   CNAME at the new tunnel (a plain `route dns` says "already exists" and keeps serving the old server).
   Then `host_service.py stop <slug> --remove` on the old server. Infrastructure names
   (`node-*`, `ssh-*`, `grafana-*`, `jarvis*`, `www*`) are refused: never overwrite them.
5. **If the DNS step fails** (`dns.error`/`dns.output`): the node's cert.pem is missing or for the
   wrong zone (output names another zone, e.g. `medikai.uz`). Create the CNAME from a node that has
   the right cert (Namangan/Mac: `cloudflared tunnel route dns --overwrite-dns <tunnel-uuid> <name>`),
   or the Cloudflare dashboard (CNAME → `<tunnel-uuid>.cfargotunnel.com`, proxied). Tunnel ids: servers-docs
   `DNS-and-Cloudflare-Tunnels.md`.
6. **MANDATORY last step: verify from outside the server** before giving any link:
   - `dig +short <name> @1.1.1.1` and `dig +short <name> @8.8.8.8` both return addresses
   - `curl -sS -o /dev/null -w '%{http_code}\n' https://<name><health-or-/>` → 200 (and it must be the app's answer, not another server's 404)
   - open the page (headless browser / `curl` the HTML) and confirm the real content renders
   `host_service.py list` repeats the DNS+https check and shows `healthy: false` with a `public.reason`
   when the link can't be opened.
7. Report the URL and the verification results in your summary. If it can't be made to open, say so
   plainly instead of giving the link.

## Testing the steps
Use a throwaway name (`zz-<ticket>-test`), then remove it: stop the service with `--remove` and delete
the CNAME (dashboard) — or leave it pointing at nothing harmful. Never test on a real service's name.

Leftover test names: `cloudflared` can't delete DNS records, so throwaway CNAMEs (`zz-*`, `dnstest-*`)
stay in Cloudflare until removed in the dashboard; they are harmless (the proxy answers 404). Mention them
in your summary.
