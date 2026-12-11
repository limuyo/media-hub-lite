# AGENTS.md — media-hub-lite

## VPS Auto-Deploy (Muse AI / Automated Agents)
Execute in order — do not modify `docker-compose.yml` or `Caddyfile`:
1. Ensure Docker & Docker Compose v2 are installed (`docker compose version`). If using a custom domain, verify DNS A/AAAA points to this VPS and ports `80`/`443` are open.
2. Run non-interactive deploy:
   - IP / HTTP test: `DOMAIN=:80 bash deploy.sh --yes`
   - Domain / Auto-HTTPS: `DOMAIN=<domain> ACCESS_PASS='<strong-pass>' bash deploy.sh --yes`
3. Verify health: `bash deploy.sh --check-only` and `docker compose ps` (all 3 services `healthy`).
4. Report the access URLs (`/`, `/media/`, `/tomato/`) and credentials (`ACCESS_USER`, generated password or `TOMATO_WEB_PASSWORD` from `.env`).

## Hard Rules (Do Not Break)
- **Static IP**: `caddy` MUST stay `172.28.0.10` on `172.28.0.0/24`; `TOMATO_WEB_TRUSTED_PROXIES` MUST be exact IP (`127.0.0.1,172.28.0.10`), never CIDR.
- **No Double-Auth**: Keep `basic_auth` OFF `/tomato*` and ON `/` + `/media/*`. Keep `ACCESS_PASS_HASH` single-quoted in `.env`.
- **SSE & Permissions**: Keep `flush_interval -1` and no `encode` on `/media/api/events`. If placing `secrets/cookies.txt` as `root`, run `chmod 600` + `chown 1000:1000`.
- **Footprint & Scope**: Keep core stack minimal for 1GB VPS (~300MB idle); non-DRM public/authorized media only.

## Local Verification (Before Code Changes)
```bash
bash -n deploy.sh
PYTHONDONTWRITEBYTECODE=1 python3 -B audit/check_repo.py
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
```
