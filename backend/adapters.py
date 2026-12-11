"""Pure-stdlib URL extraction, SSRF validation, platform detection, Bilibili/Tomato fast-paths, yt-dlp builders, cookie/probe helpers, and error classification."""
from __future__ import annotations

from collections import OrderedDict
import ipaddress, os, re, shutil, socket, threading, time
from pathlib import Path
from typing import Any, Final, TypedDict
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit


class PlatformEntry(TypedDict):
    id: str
    label: str


class FormatItem(TypedDict):
    format_id: str
    ext: str
    resolution: str
    filesize: int | None
    vcodec: str
    acodec: str


class BiliPageItem(TypedDict):
    page: int
    part: str
    duration: int


class ProbeResult(TypedDict, total=False):
    ok: bool
    url: str
    platform: str
    platform_label: str
    title: str
    uploader: str
    duration: int | float | None
    thumbnail: str
    formats: list[FormatItem]
    fast_path: str
    pages: list[BiliPageItem]
    current_page: int
    book_id: str
    action: str
    redirect_url: str


class QuickDetectResult(TypedDict):
    ok: bool
    platform: str
    platform_label: str
    normalized_url: str
    book_id: str | None
    page: int | None
    redirect_url: str | None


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
    ("tomato", "番茄小说 Tomato", ("fanqienovel.com", "changdunovel.com")),
)
GENERIC_PLATFORM: Final[tuple[str, str]] = ("generic", "全网通用 / Generic")
SUPPORTED_PLATFORMS: Final[list[PlatformEntry]] = [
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
_BILI_BVID_RE = re.compile(r"(?<![A-Za-z0-9_])(BV1[0-9A-Za-z]{9})(?:\?p=(\d+))?(?![A-Za-z0-9_])")
_BILI_AID_RE = re.compile(r"(?<![A-Za-z0-9_])[aA][vV](\d+)(?:\?p=(\d+))?(?![A-Za-z0-9_])")
_TOMATO_BARE_RE = re.compile(r"^\d{18,20}$")
_TOMATO_FANQIE_RE = re.compile(r"fanqienovel\.com/page/(\d{10,22})", re.IGNORECASE)
_TOMATO_CHANGDU_RE = re.compile(r"changdunovel\.com/[^\s]*?[?&]book_id=(\d{10,22})", re.IGNORECASE)
_TRAILING_PUNCT = "】）），。\"'》」』、；：！？.,;!?"
_BILI_TRACKING_PARAMS: Final[frozenset[str]] = frozenset({
    "spm_id_from", "vd_source", "buvid", "share_source", "share_medium",
    "share_plat", "share_session_id", "share_tag", "share_from", "from_spmid",
    "mid", "ts", "unique_k", "bbid", "is_story_h5", "p_from", "up_id",
    "seid", "from", "plat_id", "utm_source", "utm_medium", "utm_campaign",
})
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(c) for c in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
        "172.16.0.0/12", "192.168.0.0/16", "::1/128", "::/128", "fc00::/7", "fe80::/10",
    )
)
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "metadata.google.internal", "metadata"})
_ARIA2_ARGS: Final[tuple[str, ...]] = ("-x", "16", "-s", "16", "-k", "1M", "--file-allocation=none", "--summary-interval=0")

_DNS_CACHE_TTL: Final[float] = 300.0
_DNS_CACHE_MAX: Final[int] = 256
_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE: OrderedDict[tuple[str, int], float] = OrderedDict()


def clear_dns_cache() -> None:
    """Clear the thread-safe DNS validation cache."""
    with _DNS_CACHE_LOCK:
        _DNS_CACHE.clear()


def detect_tomato_book(raw_text: str) -> ProbeResult | None:
    if not isinstance(raw_text, str):
        return None
    s = raw_text.strip()
    if not s:
        return None
    book_id: str | None = None
    if _TOMATO_BARE_RE.match(s):
        book_id = s
    else:
        low = s.lower()
        if "fanqienovel.com" in low and (m := _TOMATO_FANQIE_RE.search(s)):
            book_id = m.group(1)
        elif "changdunovel.com" in low and (m := _TOMATO_CHANGDU_RE.search(s)):
            book_id = m.group(1)
    if not book_id:
        return None
    return {
        "ok": True,
        "platform": "tomato",
        "platform_label": "番茄小说 Tomato",
        "book_id": book_id,
        "url": f"https://fanqienovel.com/page/{book_id}",
        "action": "open_tomato",
        "redirect_url": "/tomato/",
        "title": f"番茄小说 #{book_id}",
        "uploader": "番茄小说",
        "duration": None,
        "thumbnail": "",
        "formats": [],
        "fast_path": "tomato_direct",
    }


def extract_url(raw_text: str) -> str:
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("请输入包含有效链接的文本。")
    if match := _URL_PATTERN.search(raw_text):
        url = match.group(0).rstrip(_TRAILING_PUNCT)
        while url.endswith(")") and url.count("(") < url.count(")"):
            url = url[:-1]
        url = url.rstrip(_TRAILING_PUNCT)
        if url:
            return url
    if m := _BILI_BVID_RE.search(raw_text):
        p = m.group(2)
        return f"https://www.bilibili.com/video/{m.group(1)}" + (f"?p={p}" if p and int(p) > 1 else "")
    if m := _BILI_AID_RE.search(raw_text):
        p = m.group(2)
        return f"https://www.bilibili.com/video/av{m.group(1)}" + (f"?p={p}" if p and int(p) > 1 else "")
    raise ValueError("未在输入中找到有效的 HTTP/HTTPS 链接。")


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


def validate_url(url: str, *, resolve_dns: bool = True) -> str:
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
    if not resolve_dns:
        return cleaned

    resolver = socket.getaddrinfo
    cache_key = (hostname, id(resolver))
    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        expires_at = _DNS_CACHE.get(cache_key)
        if expires_at is not None:
            if expires_at > now:
                _DNS_CACHE.move_to_end(cache_key)
                return cleaned
            del _DNS_CACHE[cache_key]

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = resolver(hostname, port, type=socket.SOCK_STREAM)
    except OSError:
        return cleaned
    if not infos:
        return cleaned
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        if (resolved_ip := _try_parse_ip(raw_ip)) is not None:
            _check_ip_allowed(resolved_ip)

    with _DNS_CACHE_LOCK:
        _DNS_CACHE[cache_key] = time.monotonic() + _DNS_CACHE_TTL
        _DNS_CACHE.move_to_end(cache_key)
        while len(_DNS_CACHE) > _DNS_CACHE_MAX:
            _DNS_CACHE.popitem(last=False)
    return cleaned


def detect_platform(url: str) -> tuple[str, str]:
    host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    for pid, label, domains in PLATFORM_RULES:
        if any(host == d or host.endswith("." + d) for d in domains):
            return pid, label
    return GENERIC_PLATFORM


def extract_bilibili_id(url: str) -> tuple[str, str, int] | None:
    if detect_platform(url)[0] != "bilibili":
        return None
    parsed = urlsplit(url)
    p = 1
    if p_vals := parse_qs(parsed.query).get("p"):
        try:
            if (pv := int(p_vals[0])) >= 1:
                p = pv
        except ValueError:
            pass
    if m := _BILI_BVID_RE.search(parsed.path):
        return ("bvid", m.group(1), p)
    if m := _BILI_AID_RE.search(parsed.path):
        return ("aid", m.group(1), p)
    return None


def normalize_bilibili_url(url: str) -> str:
    if detect_platform(url)[0] != "bilibili":
        return url
    if bili_id := extract_bilibili_id(url):
        kind, val, p = bili_id
        base = f"https://www.bilibili.com/video/{val if kind == 'bvid' else 'av' + val}"
        return f"{base}?p={p}" if p > 1 else base
    parsed = urlsplit(url)
    kept = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k.lower() not in _BILI_TRACKING_PARAMS]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(kept), ""))


def quick_detect(raw_text: str) -> QuickDetectResult:
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("请输入包含有效链接的文本。")
    if tomato := detect_tomato_book(raw_text):
        return {
            "ok": True,
            "platform": "tomato",
            "platform_label": "番茄小说 Tomato",
            "normalized_url": str(tomato["url"]),
            "book_id": str(tomato["book_id"]),
            "page": None,
            "redirect_url": "/tomato/",
        }
    url = validate_url(extract_url(raw_text), resolve_dns=False)
    pid, label = detect_platform(url)
    if pid == "bilibili":
        normalized = normalize_bilibili_url(url)
        bili_id = extract_bilibili_id(normalized)
        if bili_id is not None:
            page = bili_id[2]
        else:
            page = 1
            if p_vals := parse_qs(urlsplit(normalized).query).get("p"):
                try:
                    if (pv := int(p_vals[0])) >= 1:
                        page = pv
                except ValueError:
                    pass
        return {
            "ok": True,
            "platform": "bilibili",
            "platform_label": label,
            "normalized_url": normalized,
            "book_id": None,
            "page": page,
            "redirect_url": None,
        }
    return {
        "ok": True,
        "platform": pid,
        "platform_label": label,
        "normalized_url": url,
        "book_id": None,
        "page": None,
        "redirect_url": None,
    }


def platform_headers(pid: str) -> dict[str, str]:
    if pid == "bilibili":
        return {"Referer": "https://www.bilibili.com/"}
    return {"User-Agent": DESKTOP_USER_AGENT} if pid in ("douyin", "xiaohongshu") else {}


def _has_valid_cookie_file(cookie_file: str | None) -> bool:
    try:
        return bool(cookie_file) and os.path.isfile(cookie_file) and os.path.getsize(cookie_file) > 0
    except OSError:
        return False


def extract_sessdata(cookie_file: str | Path | None) -> str | None:
    if not cookie_file:
        return None
    try:
        with open(cookie_file, encoding="utf-8", errors="ignore") as fh:
            for ln in fh:
                s = ln.strip()
                if not s or s.startswith("#"):
                    continue
                parts = ln.rstrip("\r\n").split("\t")
                if len(parts) == 7 and "bilibili.com" in parts[0].lower() and parts[5] == "SESSDATA" and parts[6]:
                    return parts[6]
    except OSError:
        pass
    return None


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
            hdr |= "netscape" in s.lower()
            out.append(ln)
            continue
        if len(ln.split("\t")) != 7:
            raise ValueError("Cookie 需 7 列制表符分隔。")
        n += 1
        out.append(ln)
    if not n:
        raise ValueError("无有效 Cookie。")
    return ("" if hdr else "# Netscape HTTP Cookie File\n") + "\n".join(out) + "\n"


def format_probe_result(url: str, pid: str, label: str, info: dict[str, Any]) -> ProbeResult:
    fmts: list[FormatItem] = []
    seen: set[tuple[str, str, str]] = set()
    for f in info.get("formats") or ():
        if not isinstance(f, dict):
            continue
        ext, h = str(f.get("ext") or ""), f.get("height")
        res = f"{h}p" if isinstance(h, int) and h > 0 else str(f.get("resolution") or "audio")
        vc, ac = str(f.get("vcodec") or "none"), str(f.get("acodec") or "none")
        if (k := (res, ext, "audio" if vc == "none" else "video")) not in seen:
            seen.add(k)
            fmts.append({
                "format_id": str(f.get("format_id") or ""),
                "ext": ext,
                "resolution": res,
                "filesize": f.get("filesize") or f.get("filesize_approx"),
                "vcodec": vc,
                "acodec": ac,
            })
            if len(fmts) >= 12:
                break
    return {
        "ok": True,
        "url": url,
        "platform": pid,
        "platform_label": label,
        "title": str(info.get("title") or ""),
        "uploader": str(info.get("uploader") or info.get("channel") or ""),
        "duration": info.get("duration"),
        "thumbnail": str(info.get("thumbnail") or ""),
        "formats": fmts,
    }


def format_bilibili_api_probe(url: str, label: str, data: dict[str, Any], current_page: int) -> ProbeResult:
    owner = data.get("owner") if isinstance(data.get("owner"), dict) else {}
    pages: list[BiliPageItem] = [
        {"page": int(pg.get("page") or i + 1), "part": str(pg.get("part") or ""), "duration": int(pg.get("duration") or 0)}
        for i, pg in enumerate((data.get("pages") or [])[:50])
        if isinstance(pg, dict)
    ]
    return {
        "ok": True,
        "url": url,
        "platform": "bilibili",
        "platform_label": label,
        "title": str(data.get("title") or ""),
        "uploader": str(owner.get("name") or ""),
        "duration": data.get("duration"),
        "thumbnail": str(data.get("pic") or ""),
        "formats": [],
        "fast_path": "bilibili_api",
        "pages": pages,
        "current_page": current_page,
    }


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
