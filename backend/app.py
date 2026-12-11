from __future__ import annotations

import gzip, importlib.metadata, json, logging, mimetypes, os, queue, re, shutil, signal, subprocess, tempfile, threading, time, urllib.request, uuid
from collections import OrderedDict
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlsplit

from adapters import (
  DESKTOP_USER_AGENT, SUPPORTED_PLATFORMS, SUPPORTED_QUALITIES, build_ytdlp_args, build_ytdlp_opts,
  classify_error, detect_platform, detect_tomato_book, extract_bilibili_id, extract_sessdata,
  extract_url, format_bilibili_api_probe, format_probe_result, normalize_bilibili_url,
  parse_cookies, platform_headers, quick_detect, validate_url,
)
from bili_vip import (
  BiliMallWatcher, BiliVipBigPointRunner, extract_bili_auth, missing_bili_auth_fields,
  send_push_notification,
)

APP_VERSION = "1.0.0"
_TID_RE = re.compile(r"^[a-f0-9-]{8,64}$")
_PROG_RE = re.compile(r"\[download\]\s+(?P<p>\d+(?:\.\d+)?)%(?:.*?at\s+(?P<s>\S+))?(?:.*?ETA\s+(?P<e>\S+))?")
_RNG_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_KW_SPLIT_RE = re.compile(r"[,，\r\n]+")
_MAX_JSON, _MAX_CK, _SSE_KA, _CLN_INT, _CHUNK = 65536, 524288, 15.0, 60.0, 524288
_PC_MAX, _PC_TTL, _DK_TTL, _CK_TTL, _BILI_API_TIMEOUT = 64, 120.0, 2.0, 1.0, 6.0

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("media-hub-lite")

class _DownloadCancelled(Exception):
  pass

def _parse_mall_keywords(raw: str | list[str]) -> list[str]:
  items = [raw] if isinstance(raw, str) else list(raw or [])
  out: list[str] = []
  seen: set[str] = set()
  for entry in items:
    for part in _KW_SPLIT_RE.split(str(entry)):
      kw = part.strip()
      if kw and kw not in seen:
        seen.add(kw)
        out.append(kw)
        if len(out) >= 20:
          return out
  return out

@dataclass(frozen=True)
class AppConfig:
  host: str = "0.0.0.0"
  port: int = 8080
  data_dir: Path = Path("/data/downloads")
  cookie_file: Path = Path("/data/secrets/cookies.txt")
  static_dir: Path = Path(__file__).resolve().parent / "static"
  ytdlp_bin: str = "yt-dlp"
  file_ttl_minutes: int = 120
  min_free_mb: int = 2048
  max_filesize_mb: int = 2048
  cooldown_412_seconds: int = 300
  max_concurrent_downloads: int = 1
  bili_sign_enabled: bool = False
  bili_sign_hour: int = 9
  bili_mall_watch_enabled: bool = False
  bili_mall_interval_sec: int = 300
  bili_mall_keywords: str = ""
  notify_bark_url: str = ""
  notify_tg_bot_token: str = ""
  notify_tg_chat_id: str = ""

  @classmethod
  def from_env(cls) -> AppConfig:
    g, sd = os.environ.get, Path(__file__).resolve().parent / "static"
    bse = g("BILI_SIGN_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    try:
      bsh = max(0, min(23, int(g("BILI_SIGN_HOUR", "9"))))
    except ValueError:
      bsh = 9
    bmwe = g("BILI_MALL_WATCH_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    try:
      bmis = max(60, min(3600, int(g("BILI_MALL_INTERVAL_SEC", "300"))))
    except ValueError:
      bmis = 300
    return cls(
      g("HOST", "0.0.0.0"), int(g("PORT", "8080")), Path(g("DATA_DIR", "/data/downloads")),
      Path(g("COOKIE_FILE", "/data/secrets/cookies.txt")), Path(g("STATIC_DIR", str(sd))),
      g("YTDLP_BIN", "yt-dlp"), int(g("FILE_TTL_MINUTES", "120")), int(g("MIN_FREE_MB", "2048")),
      int(g("MAX_FILESIZE_MB", "2048")), int(g("COOLDOWN_412_SECONDS", "300")),
      max(1, min(4, int(g("MAX_CONCURRENT_DOWNLOADS", "1")))),
      bili_sign_enabled=bse, bili_sign_hour=bsh,
      bili_mall_watch_enabled=bmwe, bili_mall_interval_sec=bmis,
      bili_mall_keywords=g("BILI_MALL_KEYWORDS", "").strip(),
      notify_bark_url=g("NOTIFY_BARK_URL", "").strip(),
      notify_tg_bot_token=g("NOTIFY_TG_BOT_TOKEN", "").strip(),
      notify_tg_chat_id=g("NOTIFY_TG_CHAT_ID", "").strip(),
    )

class EventBroker:
  def __init__(self) -> None:
    self._lk, self._subs = threading.Lock(), set()
  def subscribe(self) -> queue.Queue[bytes]:
    q: queue.Queue[bytes] = queue.Queue(maxsize=64)
    with self._lk: self._subs.add(q)
    return q
  def unsubscribe(self, q: queue.Queue[bytes]) -> None:
    with self._lk: self._subs.discard(q)
  def publish(self, ev: str, pl: dict[str, Any]) -> None:
    f = f"event: {ev}\ndata: {json.dumps(pl, ensure_ascii=False)}\n\n".encode()
    with self._lk: subs = list(self._subs)
    for q in subs:
      try: q.put_nowait(f)
      except queue.Full:
        try: q.get_nowait(); q.put_nowait(f)
        except queue.Empty: pass

def _safe_child(base: Path, *parts: str) -> Path:
  b = base.resolve(); t = b.joinpath(*parts).resolve()
  if not t.is_relative_to(b): raise ValueError("非法路径。")
  return t

def _disp(name: str) -> str:
  st, ex = os.path.splitext(name)
  s = re.sub(r"[^A-Za-z0-9._-]+", "_", st).strip("._-") or "media"
  return f'attachment; filename="{s[:80]}{re.sub(r"[^A-Za-z0-9.]+", "", ex)[:12]}"; filename*=UTF-8\'\'{quote(name, safe="")}'

def _fmt_spd(bps: float | None) -> str:
  if not bps or bps <= 0: return ""
  for u in ("B/s", "KiB/s", "MiB/s", "GiB/s"):
    if bps < 1024 or u == "GiB/s": return f"{bps:.1f}{u}"
    bps /= 1024
  return ""

def _fmt_eta(secs: float | None) -> str:
  if secs is None or secs < 0: return ""
  m, s = divmod(int(secs), 60); h, m = divmod(m, 60)
  return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

def _parse_range(hdr: str, size: int) -> tuple[int, int] | None:
  m = _RNG_RE.match(hdr.strip())
  if not m or size <= 0 or m.groups() == ("", ""): return None
  ss, es = m.groups()
  if ss == "":
    return (max(0, size - int(es)), size - 1) if int(es) > 0 else None
  s, e = int(ss), int(es) if es else size - 1
  return (s, min(e, size - 1)) if s < size and e >= s else None

def _fetch_bili_api(kind: str, val: str, sessdata: str | None = None) -> dict[str, Any]:
  hdrs = {"Referer": "https://www.bilibili.com/", "User-Agent": DESKTOP_USER_AGENT}
  if sessdata: hdrs["Cookie"] = f"SESSDATA={sessdata}"
  req = urllib.request.Request(f"https://api.bilibili.com/x/web-interface/view?{kind}={quote(val, safe='')}", headers=hdrs)
  with urllib.request.urlopen(req, timeout=_BILI_API_TIMEOUT) as resp:
    return json.loads(resp.read().decode("utf-8"))

class MediaHubApp:
  def __init__(
    self,
    config: AppConfig | None = None,
    *,
    probe_runner: Callable[[list[str], int], tuple[int, str, str]] | None = None,
    bili_api_fetcher: Callable[..., Any] | None = None,
    bili_vip_requester: Callable[..., Any] | None = None,
    bili_vip_sleep: Callable[[float], None] | None = None,
    bili_mall_requester: Callable[..., Any] | None = None,
    start_background: bool = True,
  ) -> None:
    self.config = self._c = config or AppConfig.from_env()
    self._c.data_dir.mkdir(parents=True, exist_ok=True)
    self._c.cookie_file.parent.mkdir(parents=True, exist_ok=True)
    self._probe_runner, self._bili_api_fetcher = probe_runner, bili_api_fetcher
    self._bili_vip_requester, self._bili_vip_sleep = bili_vip_requester, bili_vip_sleep
    self._bili_mall_requester = bili_mall_requester
    self.broker, self._lk = EventBroker(), threading.Lock()
    self.events = self.broker
    self._tasks: dict[str, dict[str, Any]] = {}
    self._procs: dict[str, subprocess.Popen[str]] = {}
    self._cancels: dict[str, threading.Event] = {}
    self._task_files: dict[str, Path] = {}
    self._q: queue.Queue[str | None] = queue.Queue()
    self._cd, self._ver, self._dk = 0.0, None, (0.0, 0)
    self._ck_cache: tuple[float, dict[str, Any]] | None = None
    self._pc: OrderedDict[tuple[str, float], tuple[float, dict[str, Any]]] = OrderedDict()
    self._sc: dict[Path, tuple[int, bytes, bytes, str, str]] = {}
    self._bili_vip_lock = threading.Lock()
    self._bili_vip_running: bool = False
    self._bili_vip_last_run: dict[str, Any] | None = None
    self._bili_vip_last_auto_date: str = ""
    self._bili_mall_keywords: list[str] = _parse_mall_keywords(self._c.bili_mall_keywords)
    self._bili_mall_last_check: str = ""
    self._bili_mall_last_check_mono: float = 0.0
    self._bili_mall_matched: list[dict[str, Any]] = []
    self._bili_mall_error: str = ""
    self._bili_mall_notified: set[tuple[str, str]] = set()
    self._load_bili_vip_state()
    self._stop_event, self._ws, self._cth = threading.Event(), [], None
    if start_background: self.start()
  def start(self) -> None:
    self._ws = [t for t in self._ws if t.is_alive()]
    for i in range(len(self._ws), max(1, min(4, self._c.max_concurrent_downloads))):
      t = threading.Thread(target=self._wloop, name=f"w-{i}", daemon=True); t.start(); self._ws.append(t)
    if not (self._cth and self._cth.is_alive()):
      self._cth = threading.Thread(target=self._cloop, name="ttl", daemon=True); self._cth.start()
  def stop(self) -> None:
    self._stop_event.set()
    for _ in range(max(1, len(self._ws))): self._q.put(None)
    with self._lk: procs, evs = list(self._procs.values()), list(self._cancels.values())
    for ev in evs: ev.set()
    for p in procs:
      try: p.terminate()
      except OSError: pass
    for t in self._ws:
      if t.is_alive(): t.join(timeout=3.0)
    if self._cth and self._cth.is_alive(): self._cth.join(timeout=2.0)
  def get_ytdlp_version(self) -> str:
    if self._ver is not None: return self._ver
    if self._c.ytdlp_bin == "yt-dlp":
      try:
        self._ver = importlib.metadata.version("yt-dlp"); return self._ver
      except importlib.metadata.PackageNotFoundError:
        try:
          import yt_dlp.version
          self._ver = str(yt_dlp.version.__version__); return self._ver
        except Exception: pass
    try:
      r = subprocess.run([self._c.ytdlp_bin, "--version"], capture_output=True, text=True, timeout=5, check=False)
      lns = (r.stdout or "").strip().splitlines()
      self._ver = lns[0] if r.returncode == 0 and lns else "unknown"
    except (OSError, subprocess.SubprocessError): self._ver = "unavailable"
    return self._ver
  def get_free_mb(self) -> int:
    now = time.monotonic()
    if self._dk[0] > 0.0 and now - self._dk[0] < _DK_TTL: return self._dk[1]
    try: mb = int(shutil.disk_usage(self._c.data_dir).free // 1048576)
    except OSError: mb = 0
    self._dk = (now, mb); return mb
  def get_cooldown_remaining(self) -> int:
    with self._lk: return max(0, int(self._cd - time.time()))
  def get_cookie_status(self) -> dict[str, Any]:
    now = time.monotonic()
    if (c := self._ck_cache) is not None and now - c[0] < _CK_TTL:
      return dict(c[1])
    res: dict[str, Any] = dict(configured=False, size=0, updated_at=None)
    try:
      if self._c.cookie_file.is_file() and (st := self._c.cookie_file.stat()).st_size > 0:
        res = dict(configured=True, size=st.st_size, updated_at=st.st_mtime)
    except OSError: pass
    self._ck_cache = (now, res)
    return dict(res)
  def save_cookies(self, mode: str, content: str) -> dict[str, Any]:
    data, cf = parse_cookies(mode, content), self._c.cookie_file
    cf.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ck-", dir=str(cf.parent)); tp = Path(tmp)
    try:
      with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh: fh.write(data)
      os.chmod(tp, 0o600); os.replace(tp, cf); os.chmod(cf, 0o600)
    except Exception: tp.unlink(missing_ok=True); raise
    self._ck_cache = None
    return {"ok": True, **self.get_cookie_status()}
  def delete_cookies(self) -> dict[str, Any]:
    try: self._c.cookie_file.unlink(missing_ok=True)
    except OSError as e: raise RuntimeError(f"删除失败：{e}") from e
    self._ck_cache = None
    return dict(ok=True, configured=False, size=0, updated_at=None)
  @staticmethod
  def _sanitize_bili_vip_report(report: dict[str, Any]) -> dict[str, Any]:
    tasks_raw = report.get("tasks")
    tasks: list[dict[str, str]] = []
    if isinstance(tasks_raw, list):
      for item in tasks_raw:
        if isinstance(item, dict):
          tasks.append({str(k): str(v) for k, v in item.items()})
    return {
      "ok": bool(report.get("ok", False)),
      "signed": bool(report.get("signed", False)),
      "points_before": int(report.get("points_before", 0) or 0),
      "points_after": int(report.get("points_after", 0) or 0),
      "points_gained": int(report.get("points_gained", 0) or 0),
      "expire_point": int(report.get("expire_point", 0) or 0),
      "expire_days": int(report.get("expire_days", 0) or 0),
      "vip_exp_claimed": bool(report.get("vip_exp_claimed", False)),
      "tasks": tasks,
      "ran_at": str(report.get("ran_at") or ""),
      "error": str(report.get("error") or ""),
    }
  def _load_bili_vip_state(self) -> None:
    sf = self.config.cookie_file.parent / "bili_vip_state.json"
    try:
      if not sf.is_file(): return
      raw = json.loads(sf.read_text(encoding="utf-8"))
      if isinstance(raw, dict):
        lr = raw.get("last_run") if "last_run" in raw else raw
        if isinstance(lr, dict) and "ok" in lr:
          self._bili_vip_last_run = self._sanitize_bili_vip_report(lr)
        if isinstance(raw.get("last_auto_date"), str):
          self._bili_vip_last_auto_date = raw["last_auto_date"]
        if isinstance(raw.get("mall_keywords"), list):
          self._bili_mall_keywords = _parse_mall_keywords(raw["mall_keywords"])
    except Exception:
      pass
  def _save_bili_vip_state(
    self,
    last_run: dict[str, Any] | None,
    last_auto_date: str,
    mall_keywords: list[str] | None = None,
  ) -> None:
    sf = self.config.cookie_file.parent / "bili_vip_state.json"
    kws = list(self._bili_mall_keywords) if mall_keywords is None else list(mall_keywords)
    try:
      sf.parent.mkdir(parents=True, exist_ok=True)
      payload = json.dumps(
        {"last_run": last_run, "last_auto_date": last_auto_date, "mall_keywords": kws},
        ensure_ascii=False,
      )
      fd, tmp = tempfile.mkstemp(prefix=".bili-vip-", dir=str(sf.parent)); tp = Path(tmp)
      try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh: fh.write(payload)
        os.chmod(tp, 0o600); os.replace(tp, sf); os.chmod(sf, 0o600)
      except Exception:
        tp.unlink(missing_ok=True); raise
    except Exception:
      pass
  def _read_bili_auth(self) -> tuple[dict[str, str], list[str]]:
    text = ""
    try:
      if self._c.cookie_file.is_file():
        text = self._c.cookie_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
      text = ""
    auth = extract_bili_auth(text)
    return auth, missing_bili_auth_fields(auth)
  def get_bili_vip_status(self) -> dict[str, Any]:
    _, missing = self._read_bili_auth()
    with self._bili_vip_lock:
      running = self._bili_vip_running
      last_run = dict(self._bili_vip_last_run) if self._bili_vip_last_run is not None else None
    return {
      "enabled": self._c.bili_sign_enabled,
      "hour": self._c.bili_sign_hour,
      "cookie_ready": len(missing) == 0,
      "missing_cookies": missing,
      "running": running,
      "last_run": last_run,
    }
  def run_bili_vip_checkin(self) -> tuple[int, dict[str, Any]]:
    auth, missing = self._read_bili_auth()
    if missing:
      return 400, {"error": "缺少 B 站登录 Cookie（需要 DedeUserID、SESSDATA、bili_jct），请先在上方导入 Cookie。"}
    with self._bili_vip_lock:
      if self._bili_vip_running:
        return 409, {"error": "大积分签到正在执行中，请稍候。"}
      self._bili_vip_running = True
    kwargs: dict[str, Any] = {}
    if self._bili_vip_requester is not None: kwargs["requester"] = self._bili_vip_requester
    if self._bili_vip_sleep is not None: kwargs["sleep_fn"] = self._bili_vip_sleep
    report: dict[str, Any] | None = None
    try:
      raw_report = BiliVipBigPointRunner(auth, **kwargs).run()
      report = self._sanitize_bili_vip_report(raw_report if isinstance(raw_report, dict) else {})
    except Exception as exc:
      report = self._sanitize_bili_vip_report({
        "ok": False,
        "ran_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "error": str(exc) or "大积分签到执行失败。",
      })
    finally:
      with self._bili_vip_lock:
        if report is not None:
          self._bili_vip_last_run = report
        lad = self._bili_vip_last_auto_date
        kws = list(self._bili_mall_keywords)
        self._bili_vip_running = False
    assert report is not None
    self._save_bili_vip_state(report, lad, kws)
    self.events.publish("bili_vip", self.get_bili_vip_status())
    return 200, dict(report)
  def _maybe_run_scheduled_bili_vip(self) -> None:
    if not self._c.bili_sign_enabled: return
    lt = time.localtime()
    if lt.tm_hour != self._c.bili_sign_hour: return
    today = time.strftime("%Y-%m-%d", lt)
    with self._bili_vip_lock:
      if today == self._bili_vip_last_auto_date or self._bili_vip_running: return
      self._bili_vip_last_auto_date = today
    threading.Thread(target=self.run_bili_vip_checkin, name="bili-vip-auto", daemon=True).start()
  def get_bili_mall_status(self) -> dict[str, Any]:
    with self._bili_vip_lock:
      kws = list(self._bili_mall_keywords)
      last_check = self._bili_mall_last_check
      matched = [dict(item) for item in self._bili_mall_matched]
      error = self._bili_mall_error
    return {
      "enabled": self._c.bili_mall_watch_enabled,
      "interval_sec": self._c.bili_mall_interval_sec,
      "keywords": kws,
      "notify_bark": self._c.notify_bark_url.strip().startswith(("http://", "https://")),
      "notify_telegram": bool(self._c.notify_tg_bot_token.strip() and self._c.notify_tg_chat_id.strip()),
      "last_check": last_check,
      "available_count": sum(1 for item in matched if item.get("available")),
      "matched": matched,
      "error": error,
    }
  def update_bili_mall_config(self, keywords_raw: str | list[str]) -> dict[str, Any]:
    kws = _parse_mall_keywords(keywords_raw)
    with self._bili_vip_lock:
      self._bili_mall_keywords = kws
      lr = self._bili_vip_last_run
      lad = self._bili_vip_last_auto_date
    self._save_bili_vip_state(lr, lad, kws)
    status = self.get_bili_mall_status()
    self.events.publish("bili_mall", status)
    return status
  def check_bili_mall(self, keywords_override: str | list[str] | None = None) -> tuple[int, dict[str, Any]]:
    auth, _ = self._read_bili_auth()
    if keywords_override is not None:
      kws = _parse_mall_keywords(keywords_override)
    else:
      with self._bili_vip_lock:
        kws = list(self._bili_mall_keywords)
    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    now_mono = time.monotonic()
    notified: list[str] = []
    try:
      skus = BiliMallWatcher(auth, requester=self._bili_mall_requester).fetch_skus()
      matched = BiliMallWatcher.match_skus(skus, kws)
    except Exception as exc:
      with self._bili_vip_lock:
        self._bili_mall_last_check = now_str
        self._bili_mall_last_check_mono = now_mono
        self._bili_mall_error = str(exc) or "大积分商城检测失败。"
      status = self.get_bili_mall_status()
      self.events.publish("bili_mall", status)
      return 200, {**status, "notified": notified}

    today = time.strftime("%Y-%m-%d", time.localtime())
    with self._bili_vip_lock:
      self._bili_mall_notified = {entry for entry in self._bili_mall_notified if entry[0] == today}
      new_avail: list[dict[str, Any]] = []
      new_keys: list[tuple[str, str]] = []
      for item in matched:
        if item.get("available"):
          key = (today, str(item.get("token") or item.get("title") or ""))
          if key not in self._bili_mall_notified:
            new_avail.append(item)
            new_keys.append(key)
      self._bili_mall_last_check = now_str
      self._bili_mall_last_check_mono = now_mono
      self._bili_mall_matched = matched
      self._bili_mall_error = ""

    has_push = (
      self._c.notify_bark_url.strip().startswith(("http://", "https://"))
      or bool(self._c.notify_tg_bot_token.strip() and self._c.notify_tg_chat_id.strip())
    )
    if new_avail and has_push:
      title = f"B站大积分商城可兑提醒 ({len(new_avail)}件)"
      body = "\n".join(f"{it['title']} ({it['price']}积分)" for it in new_avail[:10])
      notified = send_push_notification(
        title,
        body,
        bark_url=self._c.notify_bark_url,
        tg_token=self._c.notify_tg_bot_token,
        tg_chat_id=self._c.notify_tg_chat_id,
        requester=self._bili_mall_requester,
      )
      if notified:
        with self._bili_vip_lock:
          self._bili_mall_notified.update(new_keys)

    status = self.get_bili_mall_status()
    self.events.publish("bili_mall", status)
    return 200, {**status, "notified": notified}
  def _maybe_run_scheduled_bili_mall(self) -> None:
    if not self._c.bili_mall_watch_enabled: return
    now = time.monotonic()
    with self._bili_vip_lock:
      if self._bili_mall_last_check_mono > 0.0 and (now - self._bili_mall_last_check_mono) < self._c.bili_mall_interval_sec:
        return
    try:
      self.check_bili_mall()
    except Exception:
      pass
  def get_status(self) -> dict[str, Any]:
    now = time.time()
    with self._lk:
      act = sum(1 for t in self._tasks.values() if t["status"] in ("queued", "running"))
      cd = max(0, int(self._cd - now))
    return dict(version=APP_VERSION, ytdlp_version=self.get_ytdlp_version(), free_mb=self.get_free_mb(), active_tasks=act, has_cookies=self.get_cookie_status()["configured"], cooldown_remaining=cd, platforms=SUPPORTED_PLATFORMS)
  def list_tasks(self) -> list[dict[str, Any]]:
    with self._lk: return sorted((dict(t) for t in self._tasks.values()), key=lambda x: x["created_at"], reverse=True)
  def _cache_probe(self, key: tuple[str, float], res: dict[str, Any]) -> dict[str, Any]:
    with self._lk:
      self._pc[key] = (time.monotonic() + _PC_TTL, res); self._pc.move_to_end(key)
      while len(self._pc) > _PC_MAX: self._pc.popitem(last=False)
    return dict(res)
  def _probe_bili_fast(self, url: str, label: str, ck_configured: bool) -> dict[str, Any] | None:
    if self._bili_api_fetcher is None and self._probe_runner is not None:
      return None
    bili_id = extract_bilibili_id(url)
    if bili_id is None:
      return None
    kind, val, page_num = bili_id
    sessdata = extract_sessdata(self._c.cookie_file) if ck_configured else None
    fetcher = self._bili_api_fetcher or _fetch_bili_api
    try:
      raw = fetcher(kind, val, sessdata)
      payload = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except Exception:
      return None
    if isinstance(payload, dict) and payload.get("code") == 0 and isinstance(payload.get("data"), dict):
      return dict(format_bilibili_api_probe(url, label, payload["data"], page_num))
    return None
  def probe_url(self, raw_url: str) -> dict[str, Any]:
    if tomato := detect_tomato_book(raw_url):
      return dict(tomato)
    url = validate_url(extract_url(raw_url))
    pid, label = detect_platform(url)
    if pid == "bilibili":
      url = normalize_bilibili_url(url)
    ck = self.get_cookie_status()
    key, now = (url, float(ck["updated_at"] or 0.0)), time.monotonic()
    with self._lk:
      if (hit := self._pc.get(key)) and now < hit[0]:
        self._pc.move_to_end(key); return dict(hit[1])
      self._pc.pop(key, None)

    if pid == "bilibili" and (fast_res := self._probe_bili_fast(url, label, bool(ck["configured"]))) is not None:
      return self._cache_probe(key, fast_res)

    hdrs, info, err, c = platform_headers(pid), None, None, self._c
    if self._probe_runner is None and c.ytdlp_bin == "yt-dlp":
      try:
        import yt_dlp
        opts: dict[str, Any] = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True, "socket_timeout": 20}
        if hdrs: opts["http_headers"] = hdrs
        if ck["configured"]: opts["cookiefile"] = str(c.cookie_file)
        try:
          with yt_dlp.YoutubeDL(opts) as ydl: info = ydl.extract_info(url, download=False) or {}
        except Exception as e: err = str(e)
      except ImportError: pass

    if info is None and err is None:
      cmd = [c.ytdlp_bin, "--dump-single-json", "--no-playlist", "--skip-download", "--no-exec"]
      for k, v in hdrs.items(): cmd += ["--add-header", f"{k}:{v}"]
      if ck["configured"]: cmd += ["--cookies", str(c.cookie_file)]
      cmd += ["--", url]
      if self._probe_runner is not None: rc, out, serr = self._probe_runner(cmd, 25)
      else:
        try: p = subprocess.run(cmd, capture_output=True, text=True, timeout=25, check=False); rc, out, serr = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired as e: raise RuntimeError("解析超时。") from e
        except OSError as e: raise RuntimeError(f"引擎错误：{e}") from e
      if rc != 0: err = serr or out
      else:
        try: info = json.loads(out)
        except json.JSONDecodeError as e: raise RuntimeError("无效 JSON。") from e

    if err is not None:
      if pid == "bilibili" and "412" in err: self._trig_412()
      raise RuntimeError(classify_error(err, pid))
    return self._cache_probe(key, dict(format_probe_result(url, pid, label, info or {})))
  def enqueue_task(self, raw_url: str, quality: str = "best") -> tuple[int, dict[str, Any]]:
    if tomato := detect_tomato_book(raw_url):
      return 400, {
        "error": "检测到番茄小说链接/书号，请点击前往 /tomato/ 专用 EPUB 下载器。",
        "platform": "tomato",
        "book_id": tomato["book_id"],
        "redirect_url": "/tomato/",
      }
    url = validate_url(extract_url(raw_url))
    if quality not in SUPPORTED_QUALITIES: raise ValueError(f"不支持清晰度：{quality}")
    pid, label = detect_platform(url)
    if pid == "bilibili":
      url = normalize_bilibili_url(url)
    if (mb := self.get_free_mb()) < self._c.min_free_mb: return 507, {"error": f"空间不足({mb}MB)。"}
    if pid == "bilibili" and (rem := self.get_cooldown_remaining()) > 0: return 429, {"error": f"B站冷却中({rem}s)。", "cooldown_remaining": rem}
    now, tid = time.time(), uuid.uuid4().hex
    t = dict(id=tid, url=url, platform=pid, platform_label=label, quality=quality, status="queued", progress=0.0, speed="", eta="", title="", filename="", filesize=0, error="", created_at=now, updated_at=now, completed_at=None, download_url=None)
    with self._lk: self._tasks[tid] = t
    self._q.put(tid); self.broker.publish("task_update", {"task": dict(t)})
    return 202, {"task": dict(t)}
  def delete_task(self, tid: str) -> bool:
    if not _TID_RE.match(tid): return False
    with self._lk:
      if (t := self._tasks.pop(tid, None)) is None: return False
      t["status"], t["updated_at"] = "error", time.time()
      proc, ev = self._procs.pop(tid, None), self._cancels.pop(tid, None)
      self._task_files.pop(tid, None)
    if ev: ev.set()
    if proc:
      try: proc.terminate(); proc.wait(timeout=3.0)
      except (OSError, subprocess.SubprocessError):
        try: proc.kill()
        except OSError: pass
    self._rm_dir(tid); self.broker.publish("snapshot", {"tasks": self.list_tasks()})
    return True
  def get_download_file(self, tid: str) -> tuple[Path, str] | None:
    if not _TID_RE.match(tid): return None
    with self._lk:
      t, fp = self._tasks.get(tid), self._task_files.get(tid)
      if not t or t["status"] != "done" or fp is None: return None
      fn = t.get("filename") or fp.name
    try:
      r = fp.resolve()
      if r.is_relative_to(self._c.data_dir.resolve()) and r.is_file(): return r, fn
    except OSError: pass
    return None
  def get_static_entry_gz(self, target: Path) -> tuple[bytes, bytes, str, str]:
    st = target.stat()
    if (c := self._sc.get(target)) and c[0] == st.st_mtime_ns: return c[1], c[2], c[3], c[4]
    data, etag = target.read_bytes(), f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
    gz = gzip.compress(data, compresslevel=6)
    ct = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    if ct.startswith("text/") or ct in ("application/javascript", "application/json"): ct += "; charset=utf-8"
    self._sc[target] = (st.st_mtime_ns, data, gz, etag, ct)
    return data, gz, etag, ct
  def get_static_entry(self, target: Path) -> tuple[bytes, str, str]:
    data, _, etag, ct = self.get_static_entry_gz(target)
    return data, etag, ct
  def _trig_412(self) -> None:
    with self._lk: self._cd = time.time() + self._c.cooldown_412_seconds
  def _rm_dir(self, tid: str) -> None:
    try:
      if (d := _safe_child(self._c.data_dir, tid)).exists(): shutil.rmtree(d, ignore_errors=True)
    except ValueError: pass
  def _upd(self, tid: str, *, pub: bool = True, **kw: Any) -> None:
    with self._lk:
      if (t := self._tasks.get(tid)) is None: return
      t.update(kw); t["updated_at"] = time.time(); snap = dict(t)
    if pub: self.broker.publish("task_update", {"task": snap})
  def _wloop(self) -> None:
    while not self._stop_event.is_set():
      tid = self._q.get()
      if tid is None: break
      with self._lk:
        t = self._tasks.get(tid)
        if not t or t["status"] != "queued": continue
        url, q, plat = t["url"], t["quality"], t["platform"]
      self._run_dl(tid, url, q, plat)
  def _run_dl(self, tid: str, url: str, quality: str, plat: str) -> None:
    try: tdir = _safe_child(self._c.data_dir, tid); tdir.mkdir(parents=True, exist_ok=True)
    except (ValueError, OSError) as e: return self._upd(tid, status="error", error=f"目录失败：{e}")
    tmpl, ck = str(tdir / "%(title).120s.%(ext)s"), (str(self._c.cookie_file) if self.get_cookie_status()["configured"] else None)
    self._upd(tid, status="running", progress=0.0)
    err = self._dl_in(tid, url, quality, tmpl, ck)
    if err is None: err = self._dl_sub(tid, url, quality, tmpl, ck)
    with self._lk:
      if tid not in self._tasks: return self._rm_dir(tid)
    if err:
      if plat == "bilibili" and "412" in err: self._trig_412()
      self._upd(tid, status="error", error=classify_error(err, plat)); return self._rm_dir(tid)
    files = [p for p in tdir.iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl", ".tmp", ".aria2"))]
    if not files: return self._upd(tid, status="error", error="未找到媒体文件。")
    m = max(files, key=lambda p: p.stat().st_size)
    with self._lk: self._task_files[tid] = m
    self._upd(tid, status="done", progress=100.0, speed="", eta="", title=m.stem, filename=m.name, filesize=m.stat().st_size, completed_at=time.time(), download_url=f"/media/api/files/{tid}")
  def _dl_in(self, tid: str, url: str, quality: str, tmpl: str, ck: str | None) -> str | None:
    if self._c.ytdlp_bin != "yt-dlp": return None
    try: import yt_dlp
    except ImportError: return None
    ev, tr = threading.Event(), [0.0, ""]
    with self._lk:
      if tid not in self._tasks: return ""
      self._cancels[tid] = ev

    def _hook(d: dict[str, Any]) -> None:
      if ev.is_set() or self._stop_event.is_set(): raise _DownloadCancelled()
      st, now = str(d.get("status") or ""), time.monotonic()
      if st == "finished" and tr[1] != "finished":
        tr[:] = [now, st]; self._upd(tid, status="running", progress=99.0)
      elif st == "downloading" and (now - tr[0] >= 0.35 or tr[1] != st):
        tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        tr[:] = [now, st]
        self._upd(tid, status="running", progress=round(min(99.9, ((d.get("downloaded_bytes") or 0) / tot * 100.0) if tot else 0.0), 1), speed=_fmt_spd(d.get("speed")), eta=_fmt_eta(d.get("eta")))

    opts = build_ytdlp_opts(url, quality, tmpl, ck, self._c.max_filesize_mb); opts["progress_hooks"] = [_hook]
    try:
      with yt_dlp.YoutubeDL(opts) as ydl: ydl.download([url])
      return ""
    except _DownloadCancelled: return ""
    except Exception as e: return str(e) or "download failed"
    finally:
      with self._lk: self._cancels.pop(tid, None)
  def _dl_sub(self, tid: str, url: str, quality: str, tmpl: str, ck: str | None) -> str:
    try: proc = subprocess.Popen([self._c.ytdlp_bin, *build_ytdlp_args(url, quality, tmpl, ck, self._c.max_filesize_mb)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    except OSError as e: return f"ERROR: 启动失败：{e}"
    with self._lk:
      if tid not in self._tasks: proc.terminate(); return ""
      self._procs[tid] = proc
    lns: list[str] = []
    lp = 0.0
    try:
      assert proc.stdout is not None
      for raw in proc.stdout:
        if not (ln := raw.strip()): continue
        lns = (lns + [ln])[-120:] if len(lns) >= 200 else lns + [ln]
        now, m = time.monotonic(), _PROG_RE.search(ln)
        if m and now - lp >= 0.35:
          lp = now; self._upd(tid, status="running", progress=min(99.9, float(m.group("p"))), speed=m.group("s") or "", eta=m.group("e") or "")
        elif "[Merger]" in ln or "[ExtractAudio]" in ln:
          lp = now; self._upd(tid, status="running", progress=99.0)
      rc = proc.wait()
    finally:
      with self._lk: self._procs.pop(tid, None)
    return "" if rc == 0 else ("\n".join(lns) or f"exit {rc}")
  def _cloop(self) -> None:
    while not self._stop_event.wait(_CLN_INT):
      self.cleanup_expired_files()
      self._maybe_run_scheduled_bili_vip()
      self._maybe_run_scheduled_bili_mall()
  def cleanup_expired_files(self) -> int:
    cut, rm = time.time() - max(1, self._c.file_ttl_minutes) * 60, 0
    with self._lk:
      exp = [tid for tid, t in self._tasks.items() if t["status"] in ("done", "error") and (t.get("completed_at") or t.get("updated_at") or t["created_at"]) < cut]
      for tid in exp: self._tasks.pop(tid, None); self._task_files.pop(tid, None)
      tracked = set(self._tasks)
    for tid in exp: self._rm_dir(tid); rm += 1
    try:
      for ch in self._c.data_dir.iterdir():
        if ch.is_dir() and ch.name not in tracked and ch.stat().st_mtime < cut:
          shutil.rmtree(ch, ignore_errors=True); rm += 1
    except OSError: pass
    if rm > 0: self.broker.publish("snapshot", {"tasks": self.list_tasks()})
    return rm

class MediaHubHTTPServer(ThreadingHTTPServer):
  daemon_threads, allow_reuse_address = True, True
  def __init__(self, addr: tuple[str, int], handler: type[BaseHTTPRequestHandler], app_state: MediaHubApp) -> None:
    self.app_state = app_state
    super().__init__(addr, handler)

class MediaHubRequestHandler(BaseHTTPRequestHandler):
  protocol_version = "HTTP/1.1"
  def log_message(self, fmt: str, *args: Any) -> None:
    log.info("%s - %s", self.address_string(), fmt % args)
  @property
  def app(self) -> MediaHubApp:
    return self.server.app_state  # type: ignore[attr-defined]
  def _send(self, st: int, hdrs: dict[str, str], body: bytes = b"") -> None:
    self.send_response(st)
    for k, v in hdrs.items(): self.send_header(k, v)
    self.send_header("Content-Length", str(len(body))); self.end_headers()
    if body: self.wfile.write(body)
  def _json(self, st: int, pl: dict[str, Any]) -> None:
    self._send(st, {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"}, json.dumps(pl, ensure_ascii=False).encode())
  def _send_416(self, size: int) -> None:
    self._send(416, {"Content-Range": f"bytes */{size}"})
  def _rjson(self, max_b: int = _MAX_JSON) -> dict[str, Any]:
    if not (hdr := self.headers.get("Content-Length")): return {}
    try: n = int(hdr)
    except ValueError as e: raise ValueError("无效长度。") from e
    if not (0 <= n <= max_b): raise ValueError("请求体超限。")
    if not (raw := self.rfile.read(n)): return {}
    try: d = json.loads(raw.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as e: raise ValueError("无效 JSON。") from e
    if not isinstance(d, dict): raise ValueError("须为 JSON 对象。")
    return d
  def _static(self, rel: str) -> None:
    try: t = _safe_child(self.app.config.static_dir, rel)
    except ValueError: return self._json(403, {"error": "禁止访问"})
    if not t.is_file(): return self._json(404, {"error": "资源不存在"})
    data, gz, etag, ct = self.app.get_static_entry_gz(t)
    if (inm := (self.headers.get("If-None-Match") or "").strip()) and inm in (etag, f"W/{etag}"):
      return self._send(304, {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"})
    ae = (self.headers.get("Accept-Encoding") or "").lower()
    hdrs = {"Content-Type": ct, "ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    if "gzip" in ae and len(gz) < len(data):
      hdrs["Content-Encoding"] = "gzip"
      return self._send(200, hdrs, gz)
    self._send(200, hdrs, data)
  def _sse(self) -> None:
    self.send_response(200)
    for k, v in (("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-cache"), ("Connection", "keep-alive"), ("X-Accel-Buffering", "no")): self.send_header(k, v)
    self.end_headers(); q = self.app.broker.subscribe()
    try:
      self.wfile.write(f"event: snapshot\ndata: {json.dumps({'tasks': self.app.list_tasks()}, ensure_ascii=False)}\n\n".encode()); self.wfile.flush()
      while not self.app._stop_event.is_set():
        try: self.wfile.write(q.get(timeout=_SSE_KA))
        except queue.Empty: self.wfile.write(b": keepalive\n\n")
        self.wfile.flush()
    except OSError: pass
    finally: self.app.broker.unsubscribe(q)
  def _dl_file(self, tid: str) -> None:
    if not (found := self.app.get_download_file(tid)): return self._json(404, {"error": "文件不存在或已过期"})
    fp, fn = found; size = fp.stat().st_size; st, s, e = 200, 0, size - 1
    if rng := self.headers.get("Range"):
      if not (r := _parse_range(rng, size)): return self._send_416(size)
      s, e, st = r[0], r[1], 206
    ln = max(0, e - s + 1) if size > 0 else 0
    hdrs = {"Content-Type": mimetypes.guess_type(fn)[0] or "application/octet-stream", "Content-Disposition": _disp(fn), "Accept-Ranges": "bytes", "Content-Length": str(ln)}
    if st == 206: hdrs["Content-Range"] = f"bytes {s}-{e}/{size}"
    self.send_response(st)
    for k, v in hdrs.items(): self.send_header(k, v)
    self.end_headers()
    if not ln: return
    try:
      with fp.open("rb") as fh:
        fh.seek(s); rem = ln
        while rem > 0 and (ch := fh.read(min(_CHUNK, rem))): self.wfile.write(ch); rem -= len(ch)
    except OSError: pass
  def _quick_detect(self, query: str) -> None:
    q = (parse_qs(query, keep_blank_values=True).get("q") or [""])[0]
    try:
      self._json(200, dict(quick_detect(q)))
    except ValueError as e:
      self._json(400, {"ok": False, "error": str(e)})
  def do_GET(self) -> None:
    parsed = urlsplit(self.path)
    p = parsed.path
    rt = {
      "/": lambda: self._static("portal.html"),
      "/media": lambda: self._send(302, {"Location": "/media/"}),
      "/media/": lambda: self._static("media.html"),
      "/healthz": lambda: self._json(200, {"status": "ok", "version": APP_VERSION}),
      "/media/api/status": lambda: self._json(200, self.app.get_status()),
      "/media/api/tasks": lambda: self._json(200, {"tasks": self.app.list_tasks()}),
      "/media/api/events": self._sse,
      "/media/api/cookies": lambda: self._json(200, self.app.get_cookie_status()),
      "/media/api/quick-detect": lambda: self._quick_detect(parsed.query),
      "/media/api/bili-vip/status": lambda: self._json(200, self.app.get_bili_vip_status()),
      "/media/api/bili-mall/status": lambda: self._json(200, self.app.get_bili_mall_status()),
    }
    if fn := rt.get(p): return fn()
    if p.startswith("/media/api/files/"): return self._dl_file(p[17:].strip("/"))
    if p.startswith("/static/"): return self._static(p[8:])
    self._json(404, {"error": "路由不存在"})
  def do_POST(self) -> None:
    p = urlsplit(self.path).path
    try:
      if p == "/media/api/probe": return self._json(200, self.app.probe_url(str(self._rjson().get("url") or "")))
      if p == "/media/api/tasks":
        b = self._rjson(); st, pl = self.app.enqueue_task(str(b.get("url") or ""), str(b.get("quality") or "best")); return self._json(st, pl)
      if p == "/media/api/cookies":
        b = self._rjson(_MAX_CK); return self._json(200, self.app.save_cookies(str(b.get("mode") or ""), str(b.get("content") or b.get("sessdata") or "")))
      if p == "/media/api/bili-vip/run":
        st, pl = self.app.run_bili_vip_checkin(); return self._json(st, pl)
      if p == "/media/api/bili-mall/config":
        b = self._rjson()
        kw = b.get("keywords", "")
        if not isinstance(kw, (str, list)):
          raise ValueError("keywords 须为字符串或列表。")
        return self._json(200, self.app.update_bili_mall_config(kw))
      if p == "/media/api/bili-mall/check":
        b = self._rjson()
        kw = b.get("keywords")
        if kw is not None and not isinstance(kw, (str, list)):
          raise ValueError("keywords 须为字符串或列表。")
        st, pl = self.app.check_bili_mall(kw); return self._json(st, pl)
    except ValueError as e: return self._json(400, {"ok": False, "error": str(e)} if p == "/media/api/probe" else {"error": str(e)})
    except RuntimeError as e: return self._json(502, {"ok": False, "error": str(e)})
    except OSError as e: return self._json(500, {"error": f"保存失败：{e}"})
    self._json(404, {"error": "路由不存在"})
  def do_DELETE(self) -> None:
    p = urlsplit(self.path).path
    if p.startswith("/media/api/tasks/"):
      tid = p[17:].strip("/")
      return self._json(200, {"ok": True, "id": tid}) if self.app.delete_task(tid) else self._json(404, {"error": "任务不存在"})
    if p == "/media/api/cookies":
      try: return self._json(200, self.app.delete_cookies())
      except RuntimeError as e: return self._json(500, {"error": str(e)})
    self._json(404, {"error": "路由不存在"})

AppState = MediaHubApp

def create_server(config: AppConfig | None = None, *, app_state: MediaHubApp | None = None, host: str | None = None, port: int | None = None) -> MediaHubHTTPServer:
  st = app_state or MediaHubApp(config or AppConfig.from_env())
  return MediaHubHTTPServer((host if host is not None else st.config.host, port if port is not None else st.config.port), MediaHubRequestHandler, st)

def main() -> None:
  cfg = AppConfig.from_env(); srv = create_server(cfg)
  log.info("media-hub-lite v%s listening on %s:%s", APP_VERSION, cfg.host, srv.server_address[1])
  def _sig(sn: int, _: Any) -> None:
    log.info("Signal %s, stopping...", sn); threading.Thread(target=srv.shutdown, daemon=True).start()
  signal.signal(signal.SIGTERM, _sig); signal.signal(signal.SIGINT, _sig)
  try: srv.serve_forever()
  finally: srv.server_close(); srv.app_state.stop()

if __name__ == "__main__":
  main()
