"""Bilibili VIP BigPoint (大会员大积分) daily sign-in & free task runner (stdlib only)."""
from __future__ import annotations

import datetime
import http.client
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

AUTH_KEYS = ("DedeUserID", "SESSDATA", "bili_jct", "buvid3")
REQUIRED_AUTH_KEYS = ("DedeUserID", "SESSDATA", "bili_jct")
ONE_TIME_CODES = frozenset({"bonus", "privilege"})
SUPPORTED_FREE_CODES = frozenset({"dress-view", "vipmallview", "animatetab", "filmtab", "ogvwatchnew"})
_DELIVER_POS = {"animatetab": "jp_channel", "filmtab": "tv_channel"}
_UA = (
    "Mozilla/5.0 (Linux; Android 14; SM-S9280) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36 BiliApp/8451100"
)
_REF_TASK = "https://big.bilibili.com/mobile/bigPoint/task"
_REF_INDEX = "https://big.bilibili.com/mobile/index"
_API = "https://api.bilibili.com"
RequesterFn = Callable[[str, str, dict[str, str], bytes | None, float], dict[str, Any]]


def extract_bili_auth(cookie_text: str) -> dict[str, str]:
    """Parse Netscape cookies.txt or raw Cookie header into Bilibili auth fields."""
    if not isinstance(cookie_text, str) or not cookie_text.strip():
        return {}
    found: dict[str, str] = {}
    for raw in cookie_text.splitlines():
        line = raw.strip()
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        if line.startswith("#HttpOnly_"):
            line = line[10:]
        parts = line.split("\t")
        if len(parts) >= 7:
            dom = parts[0].strip().lstrip(".").lower()
            name, val = parts[5].strip(), parts[6].strip()
            if (dom == "bilibili.com" or dom.endswith(".bilibili.com")) and name in AUTH_KEYS and val:
                found[name] = val
    if not found:
        cleaned = re.sub(r"(?i)^\s*cookie\s*:\s*", "", cookie_text.strip())
        for seg in re.split(r"[;\r\n]+", cleaned):
            if "=" in seg:
                k, v = (s.strip() for s in seg.split("=", 1))
                if k in AUTH_KEYS and v:
                    found[k] = v
    return {k: found[k] for k in AUTH_KEYS if k in found}


def missing_bili_auth_fields(auth: dict[str, str]) -> list[str]:
    """Return required Bilibili auth keys that are absent or blank."""
    data = auth or {}
    return [k for k in REQUIRED_AUTH_KEYS if not str(data.get(k, "")).strip()]


def _to_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _redact(text: str, auth: dict[str, str]) -> str:
    """Scrub SESSDATA and bili_jct (raw and URL-encoded) from text."""
    out = str(text)
    for key in ("SESSDATA", "bili_jct"):
        secret = str(auth.get(key, "")).strip()
        if secret:
            out = out.replace(secret, "[REDACTED]")
            quoted = urllib.parse.quote(secret, safe="")
            if quoted != secret:
                out = out.replace(quoted, "[REDACTED]")
    return out


def _default_requester(
    method: str, url: str, headers: dict[str, str], body_bytes: bytes | None, timeout: float
) -> dict[str, Any]:
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not isinstance(parsed, dict):
        raise ValueError("Unexpected non-object JSON response")
    return parsed


class _KeepAliveClient:
    """Lightweight stdlib HTTP/1.1 Keep-Alive connection pool keyed by (scheme, host, port)."""

    __slots__ = ("_conns", "_ssl_ctx", "_timeout")

    def __init__(self, timeout: float = 10.0) -> None:
        self._conns: dict[tuple[str, str, int], http.client.HTTPConnection] = {}
        self._ssl_ctx: ssl.SSLContext | None = None
        self._timeout = float(timeout)

    def _get_conn(self, scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
        key = (scheme, host, port)
        conn = self._conns.get(key)
        if conn is not None:
            conn.timeout = timeout
            sock = getattr(conn, "sock", None)
            if sock is not None:
                sock.settimeout(timeout)
            return conn
        if scheme == "https":
            if self._ssl_ctx is None:
                self._ssl_ctx = ssl.create_default_context()
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        self._conns[key] = conn
        return conn

    def _drop_conn(self, key: tuple[str, str, int]) -> None:
        conn = self._conns.pop(key, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def request(
        self, method: str, url: str, headers: dict[str, str], body_bytes: bytes | None, timeout: float
    ) -> dict[str, Any]:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        if scheme not in ("http", "https") or not host:
            raise ValueError(f"Unsupported URL: {url}")
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        key = (scheme, host, port)
        eff_timeout = float(timeout) if timeout is not None else self._timeout
        req_headers = {"Connection": "keep-alive", "Accept-Encoding": "identity", **headers}

        raw = b""
        status = 0
        reason = ""
        resp_headers = None
        for attempt in range(2):
            conn = self._get_conn(scheme, host, port, eff_timeout)
            try:
                conn.request(method, path, body=body_bytes, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read()
                status = resp.status
                reason = getattr(resp, "reason", "")
                resp_headers = getattr(resp, "headers", None)
                if getattr(resp, "will_close", False):
                    self._drop_conn(key)
                break
            except (http.client.HTTPException, OSError):
                self._drop_conn(key)
                if attempt == 1:
                    raise

        if status >= 400:
            raise urllib.error.HTTPError(url, status, reason, resp_headers, None)
        parsed_json = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(parsed_json, dict):
            raise ValueError("Unexpected non-object JSON response")
        return parsed_json

    __call__ = request

    def close(self) -> None:
        for conn in self._conns.values():
            try:
                conn.close()
            except Exception:
                pass
        self._conns.clear()


class BiliVipBigPointRunner:
    """Executes Bilibili VIP BigPoint daily sign-in, exp pack, and free tasks."""

    __slots__ = ("_auth", "_pool", "_requester", "_sleep", "_view_delay", "_pace_delay", "_timeout")

    def __init__(
        self, auth: dict[str, str], *, requester: RequesterFn | None = None,
        sleep_fn: Callable[[float], None] | None = None, view_delay: float = 10.0,
        pace_delay: float = 1.5, timeout: float = 10.0,
    ) -> None:
        self._auth = {k: str(v).strip() for k, v in (auth or {}).items() if str(v).strip()}
        self._timeout = float(timeout)
        if requester is not None:
            self._pool: _KeepAliveClient | None = None
            self._requester: RequesterFn = requester
        else:
            self._pool = _KeepAliveClient(timeout=self._timeout)
            self._requester = self._pool
        self._sleep = sleep_fn or time.sleep
        self._view_delay, self._pace_delay = float(view_delay), float(pace_delay)

    def _base_params(self) -> dict[str, str]:
        now = time.time()
        return {
            "build": "8451100", "disable_rcmd": "0", "mobi_app": "android", "platform": "android",
            "statistics": '{"appId":1,"platform":3,"version":"8451100","abtest":""}',
            "t": str(int(now * 1000)), "ts": str(int(now)),
        }

    def _pace(self) -> None:
        if self._pace_delay > 0:
            self._sleep(self._pace_delay)

    def _req(
        self, method: str, url: str, *, params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None, form_body: dict[str, Any] | None = None,
        referer: str = _REF_TASK,
    ) -> dict[str, Any]:
        full_url = f"{url}?{urllib.parse.urlencode(params)}" if params else url
        cookie = "; ".join(f"{k}={self._auth[k]}" for k in AUTH_KEYS if self._auth.get(k))
        headers = {"Cookie": cookie, "User-Agent": _UA, "Referer": referer}
        body: bytes | None = None
        if json_body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            body = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
        elif form_body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"
            body = urllib.parse.urlencode(form_body).encode("utf-8")
        return self._requester(method, full_url, headers, body, self._timeout)

    def _fetch_combine(self) -> dict[str, Any]:
        return self._req("GET", f"{_API}/x/vip_point/task/combine", params={
            "buvid": self._auth.get("buvid3", ""), "csrf": self._auth["bili_jct"], "brand": "Samsung",
            "channel": "bili", "containerName": "AbstractWebActivity", "device": "phone", **self._base_params(),
        })

    def _receive(self, code: str) -> dict[str, Any]:
        self._pace()
        return self._req("POST", f"{_API}/pgc/activity/score/task/receive/v2", form_body={"taskCode": code})

    def _run_free_task(self, code: str) -> dict[str, Any]:
        if code in ("dress-view", "ogvwatchnew"):
            self._pace()
            return self._req("POST", f"{_API}/pgc/activity/score/task/complete/v2", form_body={"taskCode": code})
        if code == "vipmallview":
            self._pace()
            return self._req(
                "POST", "https://show.bilibili.com/api/activity/fire/common/event/dispatch",
                json_body={"csrf": self._auth["bili_jct"], "eventId": "hevent_oy4b7h3epeb"},
            )
        if self._view_delay > 0:
            self._sleep(self._view_delay)
        form = {"position": _DELIVER_POS[code], "c_locale": "zh_CN", "channel": "bili", "s_locale": "zh_CN", **self._base_params()}
        return self._req("POST", f"{_API}/pgc/activity/deliver/task/complete", form_body=form)

    def run(self) -> dict[str, Any]:
        """Run daily sign-in, VIP exp pack, and free BigPoint tasks."""
        ran_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        res: dict[str, Any] = {
            "ok": False, "signed": False, "points_before": 0, "points_after": 0, "points_gained": 0,
            "expire_point": 0, "expire_days": 0, "vip_exp_claimed": False, "tasks": [], "ran_at": ran_at, "error": "",
        }
        missing = missing_bili_auth_fields(self._auth)
        if missing:
            res["error"] = f"Missing required Bilibili auth fields: {', '.join(missing)}"
            return res

        csrf, tasks = self._auth["bili_jct"], res["tasks"]
        try:
            # a. Check sign-in status & initial points
            st = self._req("GET", f"{_API}/x/vip/vip_center/sign_in/three_days_sign", params={"csrf": csrf, **self._base_params()})
            if st.get("code") != 0:
                res["error"] = _redact(f"Sign-in status check failed: {st.get('message') or st.get('msg') or st.get('code')}", self._auth)
                return res
            sdata = st.get("data") or {}
            pts_before = _to_int((sdata.get("big_point") or {}).get("point"))
            res["points_before"] = res["points_after"] = pts_before
            signed = bool((sdata.get("three_day_sign") or {}).get("signed"))

            # b. Sign in if not yet signed
            if not signed:
                self._pace()
                now = time.time()
                sr = self._req(
                    "POST", f"{_API}/pgc/activity/score/task/sign2",
                    params={"mobi_app": "android", "csrf": csrf, "platform": "android"},
                    json_body={"device": "phone", "t": int(now * 1000), "ts": int(now)}, referer=_REF_INDEX,
                )
                signed = sr.get("code") == 0
                tasks.append({"code": "sign2", "title": "每日签到", "status": "done" if signed else f"failed:{sr.get('code')}"})
            else:
                tasks.append({"code": "sign2", "title": "每日签到", "status": "already_done"})
            res["signed"] = signed

            # c. VIP daily exp pack (+10)
            self._pace()
            for item in (self._req("GET", f"{_API}/x/vip/privilege/my").get("data") or {}).get("list") or []:
                if item.get("type") == 9:
                    state = item.get("state")
                    if state == 0:
                        self._pace()
                        ar = self._req("POST", f"{_API}/x/vip/experience/add", form_body={"csrf": csrf})
                        res["vip_exp_claimed"] = ar.get("code") == 0
                        tasks.append({"code": "vip_exp", "title": "大会员每日经验", "status": "done" if res["vip_exp_claimed"] else f"failed:{ar.get('code')}"})
                    elif state == 1:
                        res["vip_exp_claimed"] = True
                        tasks.append({"code": "vip_exp", "title": "大会员每日经验", "status": "already_claimed"})
                    elif state == 2:
                        tasks.append({"code": "vip_exp", "title": "大会员每日经验", "status": "需先观看视频"})
                    break

            # d-g. Fetch combine & execute one-time + supported free daily tasks
            self._pace()
            modules = ((self._fetch_combine().get("data") or {}).get("task_info") or {}).get("modules") or []
            seen: set[str] = set()
            for mod in modules:
                mod_title = str(mod.get("module_title") or "")
                for item in mod.get("common_task_item") or []:
                    code = str(item.get("task_code") or "").strip()
                    title = str(item.get("title") or item.get("main_title") or code)
                    state = _to_int(item.get("state"), -1)
                    if not code or code in seen:
                        continue
                    seen.add(code)
                    if code in ONE_TIME_CODES:
                        if state == 3:
                            tasks.append({"code": code, "title": title, "status": "already_done"})
                        else:
                            if state == 0:
                                self._receive(code)
                            self._pace()
                            cr = self._req("POST", f"{_API}/pgc/activity/score/task/complete", json_body={"taskCode": code})
                            tasks.append({"code": code, "title": title, "status": "done" if cr.get("code") == 0 else f"failed:{cr.get('code')}"})
                    elif mod_title == "日常任务" or code in SUPPORTED_FREE_CODES:
                        if code not in SUPPORTED_FREE_CODES or "购买" in title or "buy" in code.lower() or "buy" in title.lower():
                            tasks.append({"code": code, "title": title, "status": "skipped_paid"})
                        elif state == 3:
                            tasks.append({"code": code, "title": title, "status": "already_done"})
                        else:
                            if state == 0:
                                self._receive(code)
                            cr = self._run_free_task(code)
                            tasks.append({"code": code, "title": title, "status": "done" if cr.get("code") == 0 else f"failed:{cr.get('code')}"})

            # h. Final combine fetch for updated point totals
            self._pace()
            pinfo = (self._fetch_combine().get("data") or {}).get("point_info") or {}
            pts_after = _to_int(pinfo.get("point"), pts_before)
            res.update(
                ok=True, points_after=pts_after, points_gained=pts_after - pts_before,
                expire_point=_to_int(pinfo.get("expire_point")), expire_days=_to_int(pinfo.get("expire_days")),
            )
            return res
        except Exception as exc:
            res["points_gained"] = res["points_after"] - res["points_before"]
            res["error"] = _redact(f"{type(exc).__name__}: {exc}", self._auth)
            return res
        finally:
            if self._pool is not None:
                self._pool.close()
