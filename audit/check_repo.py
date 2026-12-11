#!/usr/bin/env python3
"""Static repository hygiene & architecture contract audit for media-hub-lite."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REQUIRED_FILES = [
    "docker-compose.yml",
    "Caddyfile",
    ".env.example",
    "deploy.sh",
    "backend/Dockerfile",
    "backend/app.py",
    "backend/adapters.py",
    "backend/static/portal.html",
    "backend/static/media.html",
]

EXECUTABLE_FILES = [
    "deploy.sh",
    "audit/check_repo.py",
]

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache"}
SECRET_SCAN_SKIP_FILES = {"audit/check_repo.py", "tests/test_media_hub.py"}
DRM_SCAN_SKIP_FILES = {"audit/check_repo.py", "README.md", "AGENTS.md", "LICENSE"}
DRM_BYPASS_TOKENS = (
    "--allow-unplayable-formats",
    "pywidevine",
    "mp4decrypt",
    "widevine_cdm",
    "playready_cdm",
)
DOC_BYTE_BUDGETS = {
    "AGENTS.md": 400,
    "README.md": 650,
}
MAX_COMPOSE_SERVICES = 3


def extract_caddy_block(text: str, header_pattern: str) -> str | None:
    """Return the brace-balanced body of a Caddyfile directive block matching header_pattern."""
    match = re.search(header_pattern, text)
    if not match:
        return None
    brace_start = text.find("{", match.end() - 1)
    if brace_start == -1:
        return None
    depth = 0
    for idx in range(brace_start, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[brace_start + 1 : idx]
    return None


def extract_compose_service_block(text: str, service_name: str) -> str | None:
    """Extract a 2-space-indented service block under `services:` in docker-compose.yml."""
    match = re.search(rf"(?m)^  {re.escape(service_name)}:\s*$", text)
    if not match:
        return None
    lines = text[match.end() :].splitlines()
    block_lines: list[str] = []
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            block_lines.append(line)
            continue
        cur_indent = len(line) - len(line.lstrip(" "))
        if cur_indent <= 2:
            break
        block_lines.append(line)
    return "\n".join(block_lines)


def list_compose_services(text: str) -> list[str]:
    """Return top-level 2-space-indented service names defined under `services:`."""
    match = re.search(r"(?m)^services:\s*$", text)
    if not match:
        return []
    services: list[str] = []
    for line in text[match.end() :].splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            break
        if indent == 2:
            svc_match = re.match(r"^  ([A-Za-z0-9_.-]+):\s*(?:#.*)?$", line)
            if svc_match:
                services.append(svc_match.group(1))
    return services


def check_required_files(root: Path, failures: list[str]) -> None:
    for rel in REQUIRED_FILES:
        if not (root / rel).is_file():
            failures.append(f"Missing required file: {rel}")


def check_executables(root: Path, failures: list[str]) -> None:
    for rel in EXECUTABLE_FILES:
        path = root / rel
        if path.is_file() and not path.read_text(encoding="utf-8", errors="ignore").startswith("#!"):
            failures.append(f"File is missing a valid shebang (#!): {rel}")


def check_docker_compose(root: Path, failures: list[str]) -> None:
    path = root / "docker-compose.yml"
    if not path.is_file():
        return
    content = path.read_text(encoding="utf-8", errors="replace")

    if "172.28.0.10" not in content:
        failures.append("docker-compose.yml must pin caddy IPv4 address to 172.28.0.10")
    elif not re.search(r"ipv4_address\s*:\s*['\"]?172\.28\.0\.10['\"]?", content):
        failures.append("docker-compose.yml must set ipv4_address: 172.28.0.10 for caddy")

    if not re.search(r"subnet\s*:\s*['\"]?172\.28\.0\.0/24['\"]?", content):
        failures.append("docker-compose.yml must define subnet: 172.28.0.0/24")

    proxies_match = re.search(r"TOMATO_WEB_TRUSTED_PROXIES\s*[:=]\s*([^\n#]+)", content)
    if not proxies_match or "172.28.0.10" not in proxies_match.group(1):
        failures.append("docker-compose.yml must set TOMATO_WEB_TRUSTED_PROXIES containing 172.28.0.10")
    elif "/" in proxies_match.group(1):
        failures.append("docker-compose.yml TOMATO_WEB_TRUSTED_PROXIES must not contain CIDR '/' notation")

    if not re.search(r"TOMATO_WEB_BASE_PATH\s*[:=]\s*['\"]?/tomato['\"]?", content):
        failures.append("docker-compose.yml must set TOMATO_WEB_BASE_PATH=/tomato")

    mb_block = extract_compose_service_block(content, "media-backend")
    if mb_block is None:
        failures.append("docker-compose.yml must define media-backend service")
    else:
        if not re.search(r"^\s+user\s*:\s*['\"]?1000:1000['\"]?\s*$", mb_block, re.MULTILINE):
            failures.append('docker-compose.yml media-backend must set user: "1000:1000"')
        if not re.search(r"^\s+read_only\s*:\s*true\b", mb_block, re.MULTILINE):
            failures.append("docker-compose.yml media-backend must set read_only: true")
        cap_drop_ok = bool(
            re.search(r"cap_drop\s*:\s*(?:\[\s*['\"]?ALL['\"]?\s*\]|\n(?:\s*-\s*[^\n]+\n)*?\s*-\s*['\"]?ALL['\"]?\b)", mb_block)
        )
        if not cap_drop_ok:
            failures.append("docker-compose.yml media-backend cap_drop must include ALL")
        tmpfs_ok = bool(
            re.search(r"tmpfs\s*:\s*(?:\[[^\]]*/tmp[^\]]*\]|\n(?:\s*-\s*[^\n]+\n)*?\s*-\s*['\"]?/tmp\b)", mb_block)
        )
        if not tmpfs_ok:
            failures.append("docker-compose.yml media-backend tmpfs must include /tmp")


def check_service_footprint(root: Path, failures: list[str]) -> None:
    """Enforce lightweight 1GB VPS footprint: docker-compose.yml defines <= 3 services."""
    path = root / "docker-compose.yml"
    if not path.is_file():
        return
    content = path.read_text(encoding="utf-8", errors="replace")
    services = list_compose_services(content)
    if not services:
        failures.append("docker-compose.yml must define at least 1 service under services:")
    elif len(services) > MAX_COMPOSE_SERVICES:
        failures.append(
            f"docker-compose.yml defines {len(services)} services ({', '.join(services)}); "
            f"must be <= {MAX_COMPOSE_SERVICES} for 1GB VPS footprint"
        )


def check_caddyfile(root: Path, failures: list[str]) -> None:
    path = root / "Caddyfile"
    if not path.is_file():
        return
    content = path.read_text(encoding="utf-8", errors="replace")

    if "/media/api/events" not in content:
        failures.append("Caddyfile must configure /media/api/events for SSE")

    if not re.search(r"flush_interval\s+-1\b", content):
        failures.append("Caddyfile must set flush_interval -1 for /media/api/events SSE streaming")

    events_block = extract_caddy_block(content, r"handle(?:_path)?\s+/media/api/events\s*\{")
    if events_block is None:
        failures.append("Caddyfile must define a handle /media/api/events block")
    else:
        if not re.search(r"flush_interval\s+-1\b", events_block):
            failures.append("Caddyfile must set flush_interval -1 specifically inside handle /media/api/events")
        if not re.search(r"\bbasic_?auth\b", events_block):
            failures.append("Caddyfile must apply basic_auth inside handle /media/api/events")

    fallback_block = extract_caddy_block(content, r"(?m)^\s*handle\s*\{")
    if fallback_block is None:
        failures.append("Caddyfile must define a fallback handle { ... } block")
    elif not re.search(r"\bbasic_?auth\b", fallback_block):
        failures.append("Caddyfile must apply basic_auth inside fallback handle { ... }")

    # Verify /media/api/events is excluded from encode compression
    encode_excluded = bool(
        re.search(r"not\s+path\s+[^\n]*/media/api/events", content)
        or re.search(r"encode\s+@\w+", content)
    )
    has_raw_unfiltered_encode = bool(re.search(r"^\s*encode\s+(?:gzip|zstd|br)\b", content, re.MULTILINE))
    if has_raw_unfiltered_encode or not encode_excluded:
        failures.append("Caddyfile must exclude /media/api/events from encode (avoid unfiltered encode gzip/zstd)")

    # Verify handle /tomato* does NOT contain basic_auth / basicauth
    tomato_block = extract_caddy_block(content, r"handle(?:_path)?\s+/tomato\*?\s*\{")
    if tomato_block is None:
        failures.append("Caddyfile must define a handle /tomato* block")
    elif re.search(r"\bbasic_?auth\b", tomato_block):
        failures.append("Caddyfile must NOT apply basic_auth inside handle /tomato*")


def check_deploy_sh(root: Path, failures: list[str]) -> None:
    path = root / "deploy.sh"
    if not path.is_file():
        return
    content = path.read_text(encoding="utf-8", errors="replace")

    if not re.search(r"\bchmod\s+700\s+[^\n]*\bsecrets\b", content):
        failures.append("deploy.sh must enforce chmod 700 on secrets directory")

    if not re.search(r"ACCESS_PASS_HASH='[^'\n]*'", content):
        failures.append("deploy.sh must write ACCESS_PASS_HASH using single-quoted ACCESS_PASS_HASH='...'")


def check_deploy_syntax(root: Path, failures: list[str]) -> None:
    """Validate deploy.sh syntax via `bash -n` and verify chmod 600 + chown 1000:1000."""
    path = root / "deploy.sh"
    if not path.is_file():
        return
    content = path.read_text(encoding="utf-8", errors="replace")

    bash_bin = shutil.which("bash")
    if bash_bin:
        proc = subprocess.run(
            [bash_bin, "-n", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            failures.append(f"deploy.sh failed `bash -n` syntax check: {err}")

    if not re.search(r"\bchmod\s+600\s+[^\n]*(?:\.env|cookies\.txt)\b", content):
        failures.append("deploy.sh must enforce chmod 600 on .env / cookies.txt")

    if not re.search(r"\bchown\b[^\n]*\b1000:1000\b", content):
        failures.append("deploy.sh must enforce chown 1000:1000 for media-backend data/secrets")


def check_env_example(root: Path, failures: list[str]) -> None:
    path = root / ".env.example"
    if not path.is_file():
        return
    content = path.read_text(encoding="utf-8", errors="replace")
    match = re.search(r"^ACCESS_PASS_HASH=(.+)$", content, re.MULTILINE)
    if not match:
        failures.append(".env.example must define ACCESS_PASS_HASH")
        return
    val = match.group(1).strip()
    if not (len(val) >= 2 and val.startswith("'") and val.endswith("'")):
        failures.append(".env.example must single-quote ACCESS_PASS_HASH ('...') to prevent $ expansion")


def check_frontend_html(root: Path, failures: list[str]) -> None:
    external_cdn_re = re.compile(
        r"""(?:<script[^>]+src\s*=\s*['"]https?://|<link[^>]+href\s*=\s*['"]https?://|@import\s+(?:url\()?['"]?https?://)""",
        re.IGNORECASE,
    )
    svg_favicon_re = re.compile(r"data:image/svg\+xml", re.IGNORECASE)

    for rel in ("backend/static/portal.html", "backend/static/media.html"):
        path = root / rel
        if not path.is_file():
            continue
        html = path.read_text(encoding="utf-8", errors="replace")

        if external_cdn_re.search(html):
            failures.append(f"{rel} must not contain external http(s) <script>/<link>/@import CDN URLs")

        if not svg_favicon_re.search(html):
            failures.append(f"{rel} must include an inline SVG data:image/svg+xml favicon")

        if rel.endswith("media.html"):
            if "./api/" not in html:
                failures.append("backend/static/media.html must use relative ./api/ paths")
            if re.search(r"""['"`]/api/""", html):
                failures.append("backend/static/media.html must not contain hardcoded root /api/ paths")
            if ".innerHTML" in html:
                failures.append("backend/static/media.html must not use .innerHTML (use textContent/createElement)")


def check_no_secrets(root: Path, failures: list[str]) -> None:
    sessdata_re = re.compile(r"SESSDATA\s*=\s*([A-Za-z0-9%_,*.\-]{12,})")
    privkey_re = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")
    placeholder_tokens = ("example", "placeholder", "your_", "replace", "xxxx", "dummy", "test_")

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in filenames:
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(root).as_posix()
            if rel in SECRET_SCAN_SKIP_FILES or fname == ".env":
                continue
            try:
                text = fpath.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue

            for m in sessdata_re.finditer(text):
                val = m.group(1).lower()
                if not any(tok in val for tok in placeholder_tokens):
                    failures.append(f"Possible real SESSDATA secret committed in {rel}")
                    break

            if privkey_re.search(text):
                failures.append(f"Private key material found in {rel}")


def check_no_drm_bypass(root: Path, failures: list[str]) -> None:
    """Ensure zero DRM-circumvention flags or libraries exist in code or configs."""
    drm_re = re.compile("|".join(re.escape(tok) for tok in DRM_BYPASS_TOKENS), re.IGNORECASE)

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in filenames:
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(root).as_posix()
            if rel in DRM_SCAN_SKIP_FILES or rel.startswith("tests/"):
                continue
            try:
                text = fpath.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue

            match = drm_re.search(text)
            if match:
                failures.append(f"Prohibited DRM-circumvention token '{match.group(0)}' found in {rel}")


def check_doc_budget(root: Path, failures: list[str]) -> None:
    """Enforce strict byte ceilings on agent-facing markdown files."""
    for rel, max_bytes in DOC_BYTE_BUDGETS.items():
        path = root / rel
        if not path.is_file():
            continue
        size = path.stat().st_size
        if size > max_bytes:
            failures.append(f"{rel} exceeds doc byte budget: {size} bytes > {max_bytes} bytes")


def run_audit(root: Path) -> list[str]:
    failures: list[str] = []
    check_required_files(root, failures)
    check_executables(root, failures)
    check_docker_compose(root, failures)
    check_service_footprint(root, failures)
    check_caddyfile(root, failures)
    check_deploy_sh(root, failures)
    check_deploy_syntax(root, failures)
    check_env_example(root, failures)
    check_frontend_html(root, failures)
    check_no_secrets(root, failures)
    check_no_drm_bypass(root, failures)
    check_doc_budget(root, failures)
    return failures


def main() -> int:
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
    failures = run_audit(root)
    if failures:
        print(f"FAIL: media-hub-lite repo audit found {len(failures)} issue(s) in {root}:")
        for item in failures:
            print(f"  - {item}")
        return 1
    print(f"PASS: media-hub-lite repo audit succeeded with 0 issues ({root}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
