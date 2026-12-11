#!/usr/bin/env bash
set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

Y=0 DRY=0 CHK=0 UPD=0 LOGS=0 N=100

usage() {
  cat <<'EOF'
Usage: bash deploy.sh [-y|--yes] [--dry-run] [--check-only] [--update-ytdlp] [--logs [N]] [-h|--help]
Options: -y/--yes non-interactive | --dry-run preview | --check-only validate
         --update-ytdlp rebuild media-backend | --logs [N] redacted logs (default 100)
Env: DOMAIN HTTP_PORT HTTPS_PORT ACCESS_USER ACCESS_PASS ACCESS_PASS_HASH TOMATO_WEB_PASSWORD TOMATO_WEB_ALLOWED_HOSTS
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -y|--yes) Y=1; shift ;;
    --dry-run) DRY=1; shift ;;
    --check-only) CHK=1; shift ;;
    --update-ytdlp) UPD=1; shift ;;
    --logs) LOGS=1; if [[ $# -gt 1 && "$2" =~ ^[0-9]+$ ]]; then N="$2"; shift 2; else shift; fi ;;
    -h|--help) usage; exit 0 ;;
    *) printf '[ERROR] Unknown option: %s\n' "$1" >&2; usage >&2; exit 1 ;;
  esac
done

log()  { printf '[deploy] %s\n' "$*"; }
warn() { printf '[WARN] %s\n' "$*" >&2; }
die()  { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
need_docker() {
  command -v docker >/dev/null 2>&1 || die "Docker not installed."
  docker compose version >/dev/null 2>&1 || die "Docker Compose v2 required."
}

redact() {
  sed -E \
    -e 's/\$2[aby]\$[0-9]{2}\$[A-Za-z0-9.\/]{53}/[REDACTED_BCRYPT]/g' \
    -e 's/(TOMATO_WEB_PASSWORD|ACCESS_PASS|ACCESS_PASS_HASH)=[^[:space:]]+/\1=[REDACTED]/g' \
    -e 's/([Aa]uthorization:[[:space:]]*(Basic|Bearer)[[:space:]]+)[^[:space:]]+/\1[REDACTED]/g' \
    -e 's/([Cc]ookie:[[:space:]]*)[^[:space:]]+/\1[REDACTED]/g' \
    -e 's/(SESSDATA|bili_jct|DedeUserID)=[^;[:space:]]+/\1=[REDACTED]/g'
}

gen_secret() {
  local s=""
  if command -v openssl >/dev/null 2>&1; then s="$(openssl rand -base64 32 | tr -dc 'A-Za-z0-9' | head -c 20 || true)"; fi
  if [[ ${#s} -lt 20 ]]; then s="$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 20 || true)"; fi
  printf '%s' "$s"
}

hash_pass() {
  if ((DRY)); then
    printf '%s' '$2a$14$DRY_RUN_PLACEHOLDER_HASH'
  else
    log "Hashing ACCESS_PASS with caddy:2.8-alpine..." >&2
    docker run --rm caddy:2.8-alpine caddy hash-password --plaintext "$1" | tr -d '\r\n'
  fi
}

is_https_domain() {
  local d="${1#"${1%%[![:space:]]*}"}"
  d="${d%"${d##*[![:space:]]}"}"
  [[ -n "$d" && "$d" != :* && "$d" != http://* && "$d" != localhost && "$d" != localhost:* ]] || return 1
  [[ "$d" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+(:[0-9]+)?$ ]] && return 1
  [[ "$d" == *:* && "$d" != https://* ]] && return 1
  return 0
}

env_val() {
  local l v
  [[ -f .env ]] || return 0
  l="$(grep -E "^${1}=" .env | tail -n 1 || true)"
  [[ -n "$l" ]] || return 0
  v="${l#*=}"
  if [[ "$v" =~ ^\'(.*)\'$ || "$v" =~ ^\"(.*)\"$ ]]; then v="${BASH_REMATCH[1]}"; fi
  printf '%s' "$v"
}

res() { local v="${!1:-}"; [[ -n "$v" ]] || v="$(env_val "$1")"; printf '%s' "${v:-$2}"; }

if ((LOGS)); then need_docker; docker compose logs --tail="$N" 2>&1 | redact; exit 0; fi

if ((UPD)); then
  need_docker
  if ((DRY)); then log "[dry-run] rebuild & restart media-backend (--no-cache)"; exit 0; fi
  docker compose build --no-cache media-backend
  docker compose up -d --no-deps media-backend
  log "media-backend updated."; exit 0
fi

if ((CHK)); then
  need_docker
  for f in docker-compose.yml Caddyfile config.tomato.example.yml .env; do [[ -f "$f" ]] || die "Missing $f"; done
  hl="$(grep -E '^ACCESS_PASS_HASH=' .env | tail -n 1 || true)"
  [[ -n "$hl" ]] || die "ACCESS_PASS_HASH missing in .env"
  [[ "$hl" =~ ^ACCESS_PASS_HASH=\'\$.*\'$ ]] || warn "ACCESS_PASS_HASH should be single-quoted."
  tpw="$(env_val TOMATO_WEB_PASSWORD)"
  [[ -n "$tpw" && "$tpw" != "change-me-to-a-strong-password" ]] || die "TOMATO_WEB_PASSWORD unset or placeholder."
  docker compose config -q && log "Check passed."; exit 0
fi

need_docker

EX_D="$(env_val DOMAIN)"
F_D="${DOMAIN:-${EX_D:-:80}}"
if ((!Y)) && [[ -t 0 && -z "${DOMAIN:-}" && -z "$EX_D" ]]; then
  read -r -p "DOMAIN (:80 or HTTPS domain) [:80]: " in_d; F_D="${in_d:-:80}"
fi
F_U="$(res ACCESS_USER admin)"

if [[ -n "${TOMATO_WEB_COOKIE_SECURE:-}" ]]; then F_SEC="$TOMATO_WEB_COOKIE_SECURE"
elif is_https_domain "$F_D"; then F_SEC="true"
else F_SEC="false"; fi

EX_T="$(env_val TOMATO_WEB_PASSWORD)" GEN_T=""
if [[ -n "${TOMATO_WEB_PASSWORD:-}" ]]; then F_T="$TOMATO_WEB_PASSWORD"
elif [[ -n "$EX_T" && "$EX_T" != "change-me-to-a-strong-password" ]]; then F_T="$EX_T"
else GEN_T="$(gen_secret)"; F_T="$GEN_T"; fi

EX_H="$(env_val ACCESS_PASS_HASH)" GEN_P=""
if [[ -n "${ACCESS_PASS_HASH:-}" ]]; then F_H="$ACCESS_PASS_HASH"
elif [[ -n "${ACCESS_PASS:-}" ]]; then F_H="$(hash_pass "$ACCESS_PASS")"
elif [[ -n "$EX_H" && "$EX_H" != *REPLACE_WITH_SINGLE_QUOTED_BCRYPT_HASH* ]]; then F_H="$EX_H"
else GEN_P="$(gen_secret)"; F_H="$(hash_pass "$GEN_P")"; fi

if ((DRY)); then
  log "[dry-run] mkdir data/tomato/{books,logs} data/downloads secrets (chmod 700), seed config.yml"
  if [[ "$(id -u)" -eq 0 ]]; then log "[dry-run] chown -R 1000:1000 data/downloads secrets"; fi
  log "[dry-run] write .env (chmod 600): DOMAIN=${F_D} COOKIE_SECURE=${F_SEC} ACCESS_USER=${F_U}"
  log "[dry-run] docker compose up -d --build"
  exit 0
fi

mkdir -p data/tomato/books data/tomato/logs data/downloads secrets
chmod 700 secrets
if [[ ! -f data/tomato/config.yml ]]; then cp config.tomato.example.yml data/tomato/config.yml; fi
if [[ "$(id -u)" -eq 0 ]]; then chown -R 1000:1000 data/downloads secrets; fi

umask 077
cat > .env.tmp <<EOF
DOMAIN=${F_D}
HTTP_PORT=$(res HTTP_PORT 80)
HTTPS_PORT=$(res HTTPS_PORT 443)
ACCESS_USER=${F_U}
ACCESS_PASS_HASH='${F_H}'
TOMATO_WEB_PASSWORD=${F_T}
TOMATO_WEB_COOKIE_SECURE=${F_SEC}
TOMATO_WEB_ALLOWED_HOSTS=$(res TOMATO_WEB_ALLOWED_HOSTS "")
FILE_TTL_MINUTES=$(res FILE_TTL_MINUTES 120)
MIN_FREE_MB=$(res MIN_FREE_MB 2048)
MAX_FILESIZE_MB=$(res MAX_FILESIZE_MB 2048)
COOLDOWN_412_SECONDS=$(res COOLDOWN_412_SECONDS 300)
TZ=$(res TZ Asia/Shanghai)
EOF
mv .env.tmp .env && chmod 600 .env
log "Wrote .env (chmod 600)."

docker compose config -q
docker compose up -d --build
log "Deployment complete!"
docker compose ps

if [[ -n "$GEN_P" || -n "$GEN_T" ]]; then
  printf '\n=== Generated Credentials (save now) ===\n'
  if [[ -n "$GEN_P" ]]; then printf 'Media Hub Basic Auth : %s / %s\n' "$F_U" "$GEN_P"; fi
  if [[ -n "$GEN_T" ]]; then printf 'Tomato WebUI Password: %s\n' "$GEN_T"; fi
  printf '========================================\n'
fi
