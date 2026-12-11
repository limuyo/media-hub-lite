"""Pure-stdlib URL extraction, SSRF validation, platform detection, yt-dlp builders, cookie/probe helpers, and error classification."""
from __future__ import annotations

import ipaddress, os, re, shutil, socket
from typing import Any, Final
from urllib.parse import urlsplit

SUPPORTED_QUALITIES: Final[tuple[str, ...]] = ("best", "1080p", "720p", "audio")
DESKTOP_USER_AGENT: Final[str] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PLATFORM_RULES: Final[tuple[tuple[str, str, tuple[str, ...]], ...]] = (
    ("bilibili", "哔哩哔哩 Bilibili", ("bilibili.com", "b23.tv", "bili2233.cn")),
    ("youtube", "YouTube", ("youtube.com", "youtu.be", "music.youtube.com")),
    ("douyin", "抖音 Douyin", ("douyin.com", "iesdouyin.com")),
    ("tiktok", "TikTok", ("tiktok.com",)),
    ("xiaohongshu", "小红书 Xiaohongshu", ("xiaohongshu.com", "xhslink.com")),
    ("x_twitter", "X / Twitter", ("x.com", "twitter.com", "t.co")),
    ("instagram", "Instagram", ("instagram.com", "instagr.am")),
)
GENERIC_PLATFORM: Final[tuple[str, str]] = ("generic", "全网通用 / Generic")
SUPPORTED_PLATFORMS: Final[list[dict[str, str]]] = [
    {"id": pid, "label": label} for pid, label, _ in PLATFORM_RULES
] + [{"id": GENERIC_PLATFORM[0], "label": GENERIC_PLATFORM[1]}]

QUALITY_FORMATS: Final[dict[str, str]] = {
    "best": "bv*+ba/b",
    "1080p": "bv*[height<=1080]+ba/b[height<=1080]/b",
    "720p": "bv*[height<=720]+ba/b[height<=720]/b",
    "audio": "ba/b",
}

ERROR_RULES: Final[tuple[tuple[tuple[str, ...], str, dict[str, str]], ...]] = (
    (("drm protected", "drm", "widevine", "playready", "fairplay"),
     "该媒体受 DRM 数字版权保护，本工具不提供也不支持绕过 DRM 保护的下载。", {}),
    (("412", "precondition failed"),
     "目标站点返回 HTTP 412 限流保护，已进入冷却期，请稍后再试。",
     {"bilibili": "触发哔哩哔哩 HTTP 412 风控限流，已进入冷却保护期，请稍后再试或在 Cookie 管理中更新 SESSDATA。"}),
    (("sign in", "not a bot", "login required", "fresh cookies", "use --cookies",
      "cookies are needed", "captcha", "verify", "http error 403", "http error 401"),
     "目标平台触发登录校验或人机验证，请在「Cookie 管理」中上传或更新对应平台的 cookies.txt 后重试。", {}),
    (("max-filesize", "file is larger than"),
     "目标文件超过单文件大小上限，请尝试切换至 720p 或纯音频（audio）模式。", {}),
    (("not available in your country", "geo-restricted", "geo restricted"),
     "该内容存在地区版权限制，当前服务器网络环境无法访问。", {}),
    (("video unavailable", "private video", "http error 404", "has been removed"),
     "目标内容不存在、已设为私密或已被删除，无法解析下载。", {}),
    (("timed out", "timeout"), "连接目标平台超时，请检查服务器网络或稍后重试。", {}),
)

_URL_PATTERN = re.compile(r"https?://[^\s<>\"'】）），。》」』\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+", re.IGNORECASE)
_TRAILING_PUNCT = "】）），。\"'》」』、；：！？.,;!?"
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(c) for c in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
        "172.16.0.0/12", "192.168.0.0/16", "::1/128", "::/128", "fc00::/7", "fe80::/10",
    )
)
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "metadata.google.internal", "metadata"})
_ARIA2_ARGS = ["-x", "16", "-s", "16", "-k", "1M", "--file-allocation=none", "--summary-interval=0"]


def extract_url(raw_text: str) -> str:
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("请输入包含有效链接的文本。")
    match = _URL_PATTERN.search(raw_text)
    if not match:
        raise ValueError("未在输入中找到有效的 HTTP/HTTPS 链接。")
    url = match.group(0).rstrip(_TRAILING_PUNCT)
    while url.endswith(")") and url.count("(") < url.count(")"):
        url = url[:-1]
    url = url.rstrip(_TRAILING_PUNCT)
    if not url:
        raise ValueError("未在输入中找到有效的 HTTP/HTTPS 链接。")
    return url


def _check_ip_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _check_ip_allowed(ip.ipv4_mapped)
    if (
        ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified
        or ip.is_multicast or ip.is_reserved
        or any(ip.version == net.version and ip in net for net in _BLOCKED_NETWORKS)
    ):
        raise ValueError(f"出于安全限制，禁止访问内网或保留地址：{ip}")


def _try_parse_ip(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        try:
            return ipaddress.IPv4Address(socket.inet_aton(hostname))
        except OSError:
            return None


def validate_url(url: str) -> str:
    if not isinstance(url, str):
        raise ValueError("链接必须是字符串。")
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("链接不能为空。")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise ValueError("链接包含非法控制字符。")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"仅支持 http/https 协议，已拒绝：{scheme or '未知协议'}")
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("链接缺少有效的主机名。")
    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"出于安全限制，禁止访问本地或内部主机：{hostname}")
    if (ip_obj := _try_parse_ip(hostname)) is not None:
        _check_ip_allowed(ip_obj)
    return cleaned


def detect_platform(url: str) -> tuple[str, str]:
    host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    for pid, label, domains in PLATFORM_RULES:
        if any(host == d or host.endswith("." + d) for d in domains):
            return pid, label
    return GENERIC_PLATFORM


def platform_headers(pid: str) -> dict[str, str]:
    if pid == "bilibili":
        return {"Referer": "https://www.bilibili.com/"}
    return {"User-Agent": DESKTOP_USER_AGENT} if pid in ("douyin", "xiaohongshu") else {}


def _has_valid_cookie_file(cookie_file: str | None) -> bool:
    try:
        return bool(cookie_file) and os.path.isfile(cookie_file) and os.path.getsize(cookie_file) > 0
    except OSError:
        return False


def _validate_build_params(quality: str, max_filesize_mb: int) -> None:
    if quality not in QUALITY_FORMATS:
        raise ValueError(f"不支持的清晰度选项：{quality}，可选值：{', '.join(SUPPORTED_QUALITIES)}")
    if max_filesize_mb <= 0:
        raise ValueError("max_filesize_mb 必须大于 0。")


def build_ytdlp_args(url: str, quality: str, output_template: str, cookie_file: str | None, max_filesize_mb: int) -> list[str]:
    _validate_build_params(quality, max_filesize_mb)
    pid, _ = detect_platform(url)
    args = [
        "--no-playlist", "--no-exec", "--restrict-filenames", "--concurrent-fragments", "8",
        "--max-filesize", f"{int(max_filesize_mb)}M", "--newline", "--progress",
        "-o", output_template, "-f", QUALITY_FORMATS[quality],
    ]
    args += ["-x", "--audio-format", "mp3", "--audio-quality", "0"] if quality == "audio" else ["--merge-output-format", "mp4"]
    if pid == "bilibili":
        args += ["--add-header", "Referer:https://www.bilibili.com/"]
        if quality != "audio":
            args += ["-S", "ext:mp4:m4a,vcodec:h264,acodec:aac"]
    elif pid in ("douyin", "xiaohongshu"):
        args += ["--user-agent", DESKTOP_USER_AGENT]
    if _has_valid_cookie_file(cookie_file):
        args += ["--cookies", str(cookie_file)]
    return args + ["--", url]


def build_ytdlp_opts(
    url: str, quality: str, output_template: str, cookie_file: str | None = None,
    max_filesize_mb: int = 2048, concurrent_fragments: int = 8, use_aria2: bool = True,
) -> dict[str, Any]:
    _validate_build_params(quality, max_filesize_mb)
    pid, _ = detect_platform(url)
    opts: dict[str, Any] = {
        "outtmpl": output_template, "format": QUALITY_FORMATS[quality], "noplaylist": True,
        "restrictfilenames": True, "max_filesize": int(max_filesize_mb) * 1024 * 1024,
        "concurrent_fragment_downloads": max(1, min(16, int(concurrent_fragments))),
        "quiet": True, "no_warnings": True, "noprogress": True,
    }
    if quality == "audio":
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"}]
    else:
        opts["merge_output_format"] = "mp4"
    if hdrs := platform_headers(pid):
        opts["http_headers"] = hdrs
    if pid == "bilibili" and quality != "audio":
        opts["format_sort"] = ["ext:mp4:m4a", "vcodec:h264", "acodec:aac"]
    if _has_valid_cookie_file(cookie_file):
        opts["cookiefile"] = str(cookie_file)
    if use_aria2 and shutil.which("aria2c"):
        opts["external_downloader"] = "aria2c"
        opts["external_downloader_args"] = {"default": list(_ARIA2_ARGS)}
    return opts


def parse_cookies(mode: str, body: str) -> str:
    if mode == "sessdata":
        v = body.strip()
        if not v or any(c in v for c in "\r\n\t "):
            raise ValueError("SESSDATA 无效。")
        return f"# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tTRUE\t2147483647\tSESSDATA\t{v}\n"
    if mode != "netscape":
        raise ValueError("仅支持 sessdata 或 netscape。")
    n, hdr, out = 0, False, []
    for ln in (x.rstrip("\r\n") for x in body.splitlines()):
        if not (s := ln.strip()):
            continue
        if s.startswith("#"):
            hdr |= "netscape" in s.lower(); out.append(ln); continue
        if len(ln.split("\t")) != 7:
            raise ValueError("Cookie 需 7 列制表符分隔。")
        n += 1; out.append(ln)
    if not n:
        raise ValueError("无有效 Cookie。")
    return ("" if hdr else "# Netscape HTTP Cookie File\n") + "\n".join(out) + "\n"


def format_probe_result(url: str, pid: str, label: str, info: dict[str, Any]) -> dict[str, Any]:
    fmts, seen = [], set()
    for f in info.get("formats") or ():
        if not isinstance(f, dict):
            continue
        ext, h = str(f.get("ext") or ""), f.get("height")
        res = f"{h}p" if isinstance(h, int) and h > 0 else str(f.get("resolution") or "audio")
        vc, ac = str(f.get("vcodec") or "none"), str(f.get("acodec") or "none")
        if (k := (res, ext, "audio" if vc == "none" else "video")) not in seen:
            seen.add(k)
            fmts.append({"format_id": str(f.get("format_id") or ""), "ext": ext, "resolution": res, "filesize": f.get("filesize") or f.get("filesize_approx"), "vcodec": vc, "acodec": ac})
            if len(fmts) >= 12:
                break
    return {"ok": True, "url": url, "platform": pid, "platform_label": label, "title": info.get("title") or "", "uploader": info.get("uploader") or info.get("channel") or "", "duration": info.get("duration"), "thumbnail": info.get("thumbnail") or "", "formats": fmts}


def classify_error(stderr: str, platform: str) -> str:
    text = (stderr or "").strip()
    lower = text.lower()
    for tokens, default_msg, overrides in ERROR_RULES:
        if any(tok in lower for tok in tokens):
            return overrides.get(platform, default_msg)
    for line in reversed([ln.strip() for ln in text.splitlines() if ln.strip()]):
        if "cookie" not in line.lower() and "sessdata" not in line.lower() and line.startswith("ERROR:"):
            return f"下载失败：{line[6:].strip()[:180]}"
    return "解析或下载失败，请确认链接有效或稍后重试。"
