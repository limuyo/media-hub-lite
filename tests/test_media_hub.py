"""Comprehensive offline stdlib unittest suite for media-hub-lite."""

from __future__ import annotations

import http.client
import http.server
import gzip
import importlib
import importlib.metadata
import inspect
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _import_backend_module(name: str):
    """Import a backend module either as `name` or `backend.<name>`."""
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError:
        return importlib.import_module(f"backend.{name}")


class TestAdapters(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not (BACKEND_DIR / "adapters.py").is_file():
            raise unittest.SkipTest("backend/adapters.py not present yet")
        cls.adapters = _import_backend_module("adapters")

    def test_extract_url_from_share_texts_and_plain_url(self) -> None:
        cases = [
            (
                "3.89 复制打开抖音，看看【测试视频】 https://v.douyin.com/iRNBho6u/ 09/12",
                "https://v.douyin.com/iRNBho6u/",
            ),
            (
                "分享一篇笔记 http://xhslink.com/a/AbCdEf123456 复制后打开【小红书】查看！",
                "http://xhslink.com/a/AbCdEf123456",
            ),
            (
                "【超清无水印测试】 https://b23.tv/BV1xx411c7mD",
                "https://b23.tv/BV1xx411c7mD",
            ),
            (
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                extracted = self.adapters.extract_url(raw)
                self.assertEqual(extracted, expected)

    def test_validate_url_accepts_public_and_rejects_ssrf(self) -> None:
        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host in ("localhost", "127.0.0.1"):
                ip = "127.0.0.1"
            elif host == "169.254.169.254":
                ip = "169.254.169.254"
            elif host == "10.0.0.1":
                ip = "10.0.0.1"
            else:
                ip = "93.184.216.34"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 443))]

        with mock.patch("socket.getaddrinfo", side_effect=fake_getaddrinfo):
            for valid_url in (
                "https://www.bilibili.com/video/BV1xx411c7mD",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ):
                with self.subTest(valid_url=valid_url):
                    res = self.adapters.validate_url(valid_url)
                    if isinstance(res, tuple):
                        self.assertTrue(res[0], f"Expected valid URL to pass: {valid_url}")
                    elif res is not None:
                        self.assertTrue(res, f"Expected valid URL to pass: {valid_url}")

            ssrf_urls = [
                "http://127.0.0.1",
                "http://169.254.169.254",
                "http://localhost",
                "file:///etc/passwd",
                "http://10.0.0.1",
            ]
            for bad_url in ssrf_urls:
                with self.subTest(bad_url=bad_url):
                    rejected = False
                    try:
                        res = self.adapters.validate_url(bad_url)
                        if res is False or (isinstance(res, tuple) and not res[0]):
                            rejected = True
                    except Exception:
                        rejected = True
                    self.assertTrue(rejected, f"Expected SSRF/invalid URL to be rejected: {bad_url}")

    def test_detect_platform_all_eight_categories(self) -> None:
        cases = [
            ("https://www.bilibili.com/video/BV1xx411c7mD", ("bili", "b站")),
            ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", ("youtube", "yt")),
            ("https://x.com/example/status/1234567890", ("twitter", "x")),
            ("https://www.instagram.com/reel/CxExample123/", ("instagram", "ig")),
            ("https://www.tiktok.com/@creator/video/1234567890", ("tiktok",)),
            ("https://v.douyin.com/iRNBho6u/", ("douyin", "抖音")),
            ("https://www.xiaohongshu.com/explore/65abc123", ("xiaohongshu", "xhs", "小红书")),
            ("https://vimeo.com/123456789", ("generic", "other", "universal", "通用", "web")),
        ]
        seen_results = set()
        for url, keywords in cases:
            with self.subTest(url=url):
                raw = self.adapters.detect_platform(url)
                if isinstance(raw, dict):
                    text = " ".join(str(v) for v in raw.values()).lower()
                    key = str(raw.get("id") or raw.get("name") or raw.get("platform") or text).lower()
                elif isinstance(raw, (list, tuple)):
                    text = " ".join(str(v) for v in raw).lower()
                    key = str(raw[0]).lower()
                else:
                    text = str(raw).lower()
                    key = text
                self.assertTrue(
                    any(kw in text for kw in keywords),
                    f"Unexpected platform {raw!r} for {url}",
                )
                seen_results.add(key)
        self.assertEqual(len(seen_results), 8, "Expected 8 distinct platform categories")

    def _call_build_args(
        self,
        url: str,
        quality: str,
        output_tmpl: str,
        cookie_file: Path | None,
        max_filesize_mb: int = 2048,
    ) -> list[str]:
        fn = self.adapters.build_ytdlp_args
        sig = inspect.signature(fn)
        kwargs = {}
        for name in sig.parameters:
            lname = name.lower()
            if lname in ("url", "target_url"):
                kwargs[name] = url
            elif "quality" in lname or lname in ("preset", "fmt", "format"):
                kwargs[name] = quality
            elif "filesize" in lname or "max_size" in lname:
                kwargs[name] = max_filesize_mb
            elif "cookie" in lname:
                kwargs[name] = str(cookie_file) if cookie_file else None
            elif "out" in lname or "template" in lname or "dir" in lname or "path" in lname:
                kwargs[name] = output_tmpl
        return list(fn(**kwargs))

    def test_build_ytdlp_args_qualities_flags_and_cookies(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out_tmpl = str(Path(tmpdir) / "%(title)s.%(ext)s")
            cookie_path = Path(tmpdir) / "cookies.txt"
            cookie_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            url = "https://www.bilibili.com/video/BV1xx411c7mD"

            for quality in ("best", "1080p", "720p", "audio"):
                with self.subTest(quality=quality):
                    args_no_cookie = self._call_build_args(url, quality, out_tmpl, None)
                    joined = " ".join(args_no_cookie)
                    self.assertIn("--no-exec", args_no_cookie)
                    self.assertIn("--no-playlist", args_no_cookie)
                    self.assertNotIn("--cookies", args_no_cookie)

                    if quality == "1080p":
                        self.assertIn("1080", joined)
                    elif quality == "720p":
                        self.assertIn("720", joined)
                    elif quality == "audio":
                        self.assertTrue(
                            ("-x" in args_no_cookie or "--extract-audio" in args_no_cookie)
                            and "mp3" in joined.lower(),
                            f"Expected MP3 audio extraction flags in {args_no_cookie}",
                        )

                    args_with_cookie = self._call_build_args(url, quality, out_tmpl, cookie_path)
                    self.assertIn("--cookies", args_with_cookie)
                    self.assertIn(str(cookie_path), args_with_cookie)

    def test_build_ytdlp_opts_acceleration(self) -> None:
        if not hasattr(self.adapters, "build_ytdlp_opts"):
            self.skipTest("adapters.build_ytdlp_opts not present")
        fn = self.adapters.build_ytdlp_opts
        sig = inspect.signature(fn)
        with tempfile.TemporaryDirectory() as tmpdir:
            out_tmpl = str(Path(tmpdir) / "%(title)s.%(ext)s")
            kwargs = {}
            for name in sig.parameters:
                lname = name.lower()
                if lname in ("url", "target_url"):
                    kwargs[name] = "https://www.bilibili.com/video/BV1xx411c7mD"
                elif "quality" in lname or lname in ("preset", "fmt", "format"):
                    kwargs[name] = "best"
                elif "filesize" in lname or "max_size" in lname:
                    kwargs[name] = 2048
                elif "cookie" in lname:
                    kwargs[name] = None
                elif "out" in lname or "template" in lname or "dir" in lname or "path" in lname:
                    kwargs[name] = out_tmpl
            opts = fn(**kwargs)
            self.assertIsInstance(opts, dict)
            self.assertGreaterEqual(opts.get("concurrent_fragment_downloads", 0), 4)
            self.assertIs(opts.get("noplaylist"), True)

    def test_classify_error_drm_412_and_youtube_bot(self) -> None:
        fn = self.adapters.classify_error
        sig = inspect.signature(fn)
        needs_platform = len(sig.parameters) >= 2

        drm_msg = str(
            fn("ERROR: This video is DRM protected and cannot be downloaded", "generic")
            if needs_platform
            else fn("ERROR: This video is DRM protected and cannot be downloaded")
        )
        err412_msg = str(
            fn("ERROR: unable to download video data: HTTP Error 412: Precondition Failed", "bilibili")
            if needs_platform
            else fn("ERROR: unable to download video data: HTTP Error 412: Precondition Failed")
        )
        bot_msg = str(
            fn("ERROR: [youtube] Sign in to confirm you're not a bot", "youtube")
            if needs_platform
            else fn("ERROR: [youtube] Sign in to confirm you're not a bot")
        )

        self.assertTrue(drm_msg.strip())
        self.assertTrue(err412_msg.strip())
        self.assertTrue(bot_msg.strip())
        self.assertEqual(
            len({drm_msg, err412_msg, bot_msg}),
            3,
            "Expected distinct classifications for DRM, 412, and bot check",
        )


class TestAppHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not (BACKEND_DIR / "app.py").is_file():
            raise unittest.SkipTest("backend/app.py not present yet")

        cls._tmpdir = tempfile.TemporaryDirectory()
        tmp_path = Path(cls._tmpdir.name)
        cls.data_dir = tmp_path / "data"
        cls.data_dir.mkdir(parents=True, exist_ok=True)
        cls.cookie_file = cls.data_dir / "cookies.txt"

        cls._old_env = {
            k: os.environ.get(k)
            for k in ("DATA_DIR", "COOKIE_FILE", "MEDIA_DATA_DIR", "MEDIA_COOKIE_FILE", "DOWNLOAD_DIR")
        }
        os.environ["DATA_DIR"] = str(cls.data_dir)
        os.environ["COOKIE_FILE"] = str(cls.cookie_file)
        os.environ["MEDIA_DATA_DIR"] = str(cls.data_dir)
        os.environ["MEDIA_COOKIE_FILE"] = str(cls.cookie_file)
        os.environ["DOWNLOAD_DIR"] = str(cls.data_dir / "downloads")

        cls.app = _import_backend_module("app")
        cls.app = importlib.reload(cls.app)

        cls.server = cls._start_server(cls.app)
        host, port = cls.server.server_address[:2]
        cls.base_url = f"http://{host}:{port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def _start_server(cls, app_mod):
        if hasattr(app_mod, "create_server") and callable(app_mod.create_server):
            sig = inspect.signature(app_mod.create_server)
            if "host" in sig.parameters and "port" in sig.parameters:
                return app_mod.create_server(host="127.0.0.1", port=0)
            if len(sig.parameters) == 1:
                return app_mod.create_server(("127.0.0.1", 0))
            return app_mod.create_server()

        handler_cls = None
        for _, obj in inspect.getmembers(app_mod, inspect.isclass):
            if issubclass(obj, http.server.BaseHTTPRequestHandler) and obj is not http.server.BaseHTTPRequestHandler:
                handler_cls = obj
                break
        if handler_cls is None:
            raise RuntimeError("Could not locate BaseHTTPRequestHandler subclass in backend/app.py")
        return http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "server"):
            cls.server.shutdown()
            cls.server.server_close()
        if hasattr(cls, "_tmpdir"):
            cls._tmpdir.cleanup()
        if hasattr(cls, "_old_env"):
            for k, v in cls._old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def _request(self, method: str, path: str, body: dict | None = None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read().decode("utf-8", errors="replace")

    def test_portal_and_media_html_routes(self) -> None:
        status, headers, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", "").lower())
        self.assertIn("Media Hub Lite", body)

        status, headers, body = self._request("GET", "/media/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", "").lower())
        self.assertIn("./api/", body)

    def test_media_without_trailing_slash_redirects_302(self) -> None:
        host, port = self.server.server_address[:2]
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/media")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 302)
            self.assertEqual(resp.getheader("Location"), "/media/")
        finally:
            conn.close()

    def test_healthz_and_status_json(self) -> None:
        status, _, body = self._request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertIsInstance(json.loads(body), dict)

        status, _, body = self._request("GET", "/media/api/status")
        self.assertEqual(status, 200)
        self.assertIsInstance(json.loads(body), dict)

    def test_cookie_lifecycle_and_permissions(self) -> None:
        secret = "unit_test_sessdata_secret_987654321"
        status, _, _ = self._request(
            "POST",
            "/media/api/cookies",
            {"mode": "sessdata", "sessdata": secret, "content": secret},
        )
        self.assertEqual(status, 200)

        cookie_candidates = [self.cookie_file] + list(self.data_dir.rglob("*cookie*"))
        existing = [p for p in cookie_candidates if p.is_file()]
        self.assertTrue(existing, "Expected cookie file to be created on disk")
        mode = stat.S_IMODE(existing[0].stat().st_mode)
        self.assertEqual(mode, 0o600, f"Expected 0600 permissions on cookie file, got {oct(mode)}")

        status, _, body = self._request("GET", "/media/api/cookies")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload.get("configured"), f"Expected configured=true, got {payload}")
        self.assertNotIn(secret, body, "Cookie secret must never be echoed back by GET /media/api/cookies")

        status, _, _ = self._request("DELETE", "/media/api/cookies")
        self.assertEqual(status, 200)
        self.assertFalse(existing[0].exists(), "Expected cookie file to be deleted")

        status, _, body = self._request("GET", "/media/api/cookies")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertFalse(payload.get("configured"), f"Expected configured=false after delete, got {payload}")

    def test_probe_rejects_ssrf_with_400(self) -> None:
        for bad_url in ("http://127.0.0.1/admin", "http://169.254.169.254/latest/meta-data/"):
            with self.subTest(bad_url=bad_url):
                status, _, _ = self._request("POST", "/media/api/probe", {"url": bad_url})
                self.assertEqual(status, 400)

    def test_sse_headers_no_buffering(self) -> None:
        host, port = self.server.server_address[:2]
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/media/api/events")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", (resp.getheader("Content-Type") or "").lower())
            self.assertIn("no-cache", (resp.getheader("Cache-Control") or "").lower())
            self.assertEqual((resp.getheader("X-Accel-Buffering") or "").lower(), "no")
        finally:
            conn.close()

    def test_static_etag_304_fast_path(self) -> None:
        host, port = self.server.server_address[:2]
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
            etag = resp.getheader("ETag")
            self.assertTrue(etag, "Expected ETag header on GET /")

            conn.request("GET", "/", headers={"If-None-Match": etag})
            resp2 = conn.getresponse()
            resp2.read()
            self.assertEqual(resp2.status, 304)
        finally:
            conn.close()

    def test_probe_cache_hit(self) -> None:
        calls = 0
        sample_json = json.dumps(
            {"title": "Cached Video", "uploader": "Tester", "duration": 42, "formats": []}
        )

        def fake_runner(_cmd, _timeout):
            nonlocal calls
            calls += 1
            return (0, sample_json, "")

        url = "https://www.bilibili.com/video/BV1cachehit01"
        app_state = self.server.app_state
        with mock.patch.object(app_state, "_probe_runner", side_effect=fake_runner):
            first = app_state.probe_url(url)
            second = app_state.probe_url(url)

        self.assertEqual(calls, 1, f"Expected probe runner called once on cache hit, got {calls}")
        self.assertEqual(first.get("title"), "Cached Video")
        self.assertEqual(second.get("title"), "Cached Video")

    def test_quick_detect_http_bilibili_tomato_generic_and_ssrf(self) -> None:
        bili_q = urllib.parse.quote(
            "https://www.bilibili.com/video/BV1xx411c7mD/?p=3&spm_id_from=333.1007&vd_source=abc123",
            safe="",
        )
        status, _, body = self._request("GET", f"/media/api/quick-detect?q={bili_q}")
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {
                "ok": True,
                "platform": "bilibili",
                "platform_label": "哔哩哔哩 Bilibili",
                "normalized_url": "https://www.bilibili.com/video/BV1xx411c7mD?p=3",
                "book_id": None,
                "page": 3,
                "redirect_url": None,
            },
        )

        status, _, body = self._request("GET", "/media/api/quick-detect?q=7143038691944959011")
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {
                "ok": True,
                "platform": "tomato",
                "platform_label": "番茄小说 Tomato",
                "normalized_url": "https://fanqienovel.com/page/7143038691944959011",
                "book_id": "7143038691944959011",
                "page": None,
                "redirect_url": "/tomato/",
            },
        )

        generic_q = urllib.parse.quote("https://vimeo.com/123456789", safe="")
        status, _, body = self._request("GET", f"/media/api/quick-detect?q={generic_q}")
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {
                "ok": True,
                "platform": "generic",
                "platform_label": "全网通用 / Generic",
                "normalized_url": "https://vimeo.com/123456789",
                "book_id": None,
                "page": None,
                "redirect_url": None,
            },
        )

        for bad_path in (
            "/media/api/quick-detect",
            "/media/api/quick-detect?q=",
            "/media/api/quick-detect?q=" + urllib.parse.quote("http://127.0.0.1/admin", safe=""),
            "/media/api/quick-detect?q=" + urllib.parse.quote("http://localhost:8080", safe=""),
            "/media/api/quick-detect?q=" + urllib.parse.quote("http://169.254.169.254/latest/meta-data/", safe=""),
            "/media/api/quick-detect?q=" + urllib.parse.quote("file:///etc/passwd", safe=""),
        ):
            with self.subTest(bad_path=bad_path):
                status, _, body = self._request("GET", bad_path)
                self.assertEqual(status, 400)
                payload = json.loads(body)
                self.assertIs(payload.get("ok"), False)
                self.assertTrue(payload.get("error"))


class TestRepoHygiene(unittest.TestCase):
    def test_frontend_sse_and_disk_free_mb_contracts(self) -> None:
        media_html = (BACKEND_DIR / "static" / "media.html").read_text(encoding="utf-8")
        portal_html = (BACKEND_DIR / "static" / "portal.html").read_text(encoding="utf-8")
        self.assertIn("task_update", media_html, "media.html must register SSE listener for task_update")
        self.assertIn("free_mb", media_html, "media.html must read free_mb from /media/api/status")
        self.assertIn("free_mb", portal_html, "portal.html must read free_mb from /media/api/status")

    def test_deploy_sh_syntax(self) -> None:
        deploy_sh = REPO_ROOT / "deploy.sh"
        if not deploy_sh.is_file():
            self.skipTest("deploy.sh not present yet")
        res = subprocess.run(["bash", "-n", str(deploy_sh)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"bash -n deploy.sh failed:\n{res.stderr}")

    def test_audit_check_repo_when_complete(self) -> None:
        audit_script = REPO_ROOT / "audit" / "check_repo.py"
        required_siblings = [
            "docker-compose.yml",
            "Caddyfile",
            ".env.example",
            "deploy.sh",
            "backend/Dockerfile",
            "backend/app.py",
            "backend/adapters.py",
        ]
        missing = [rel for rel in required_siblings if not (REPO_ROOT / rel).is_file()]
        if missing:
            self.skipTest(f"Sibling files not present yet: {', '.join(missing)}")
        res = subprocess.run([sys.executable, str(audit_script)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"audit/check_repo.py failed:\n{res.stdout}\n{res.stderr}")



class TestBilibiliAndTomatoOptimizations(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.adapters = _import_backend_module("adapters")
        cls.app = _import_backend_module("app")

    def test_bare_bv_and_av_extraction_and_normalization(self) -> None:
        self.assertEqual(
            self.adapters.extract_url("BV1xx411c7mD"),
            "https://www.bilibili.com/video/BV1xx411c7mD",
        )
        self.assertEqual(
            self.adapters.extract_url("av170001"),
            "https://www.bilibili.com/video/av170001",
        )
        norm = self.adapters.normalize_bilibili_url(
            "https://www.bilibili.com/video/BV1xx411c7mD/?p=3&spm_id_from=333.1007&vd_source=abc123"
        )
        self.assertEqual(norm, "https://www.bilibili.com/video/BV1xx411c7mD?p=3")
        self.assertEqual(self.adapters.extract_bilibili_id(norm), ("bvid", "BV1xx411c7mD", 3))

    def test_bilibili_fast_api_probe_and_cache_dedup(self) -> None:
        calls = 0

        def fake_bili_api(kind: str, ident: str, _sessdata):
            nonlocal calls
            calls += 1
            return {
                "code": 0,
                "data": {
                    "bvid": ident if kind == "bvid" else "BV1xx411c7mD",
                    "title": "B站极速测试视频",
                    "owner": {"name": "UP测试君"},
                    "duration": 185,
                    "pic": "https://i0.hdslb.com/bfs/archive/test.jpg",
                    "pages": [
                        {"page": 1, "part": "第一话", "duration": 90},
                        {"page": 2, "part": "第二话", "duration": 95},
                    ],
                },
            }

        with tempfile.TemporaryDirectory() as td:
            cfg = self.app.AppConfig(
                data_dir=Path(td) / "dl",
                cookie_file=Path(td) / "secrets" / "cookies.txt",
                static_dir=BACKEND_DIR / "static",
            )
            st = self.app.MediaHubApp(cfg, bili_api_fetcher=fake_bili_api, start_background=False)
            r1 = st.probe_url("https://www.bilibili.com/video/BV1xx411c7mD/?p=2&spm_id_from=111")
            r2 = st.probe_url("https://www.bilibili.com/video/BV1xx411c7mD?p=2&vd_source=zzz")
            self.assertEqual(calls, 1)
            self.assertEqual(r1["fast_path"], "bilibili_api")
            self.assertEqual(r1["current_page"], 2)
            self.assertEqual(len(r1["pages"]), 2)
            self.assertEqual(r2["title"], "B站极速测试视频")

    def test_tomato_novel_zero_latency_detection_and_enqueue_redirect(self) -> None:
        res_id = self.adapters.detect_tomato_book("7143038691944959011")
        self.assertIsNotNone(res_id)
        self.assertEqual(res_id["platform"], "tomato")
        self.assertEqual(res_id["book_id"], "7143038691944959011")
        self.assertEqual(res_id["redirect_url"], "/tomato/")

        res_url = self.adapters.detect_tomato_book("https://fanqienovel.com/page/7143038691944959011")
        self.assertIsNotNone(res_url)
        self.assertEqual(res_url["book_id"], "7143038691944959011")

        with tempfile.TemporaryDirectory() as td:
            cfg = self.app.AppConfig(
                data_dir=Path(td) / "dl",
                cookie_file=Path(td) / "secrets" / "cookies.txt",
                static_dir=BACKEND_DIR / "static",
            )
            st = self.app.MediaHubApp(cfg, start_background=False)
            pr = st.probe_url("7143038691944959011")
            self.assertEqual(pr["fast_path"], "tomato_direct")
            self.assertEqual(pr["action"], "open_tomato")
            code, body = st.enqueue_task("https://fanqienovel.com/page/7143038691944959011", "best")
            self.assertEqual(code, 400)
            self.assertEqual(body["redirect_url"], "/tomato/")

    def test_quick_detect_pure_offline_helper(self) -> None:
        with mock.patch("socket.getaddrinfo", side_effect=AssertionError("network call forbidden")), \
             mock.patch("urllib.request.urlopen", side_effect=AssertionError("network call forbidden")):
            self.assertEqual(
                self.adapters.quick_detect("7143038691944959011"),
                {
                    "ok": True,
                    "platform": "tomato",
                    "platform_label": "番茄小说 Tomato",
                    "normalized_url": "https://fanqienovel.com/page/7143038691944959011",
                    "book_id": "7143038691944959011",
                    "page": None,
                    "redirect_url": "/tomato/",
                },
            )
            self.assertEqual(
                self.adapters.quick_detect("https://changdunovel.com/share?book_id=7143038691944959011"),
                {
                    "ok": True,
                    "platform": "tomato",
                    "platform_label": "番茄小说 Tomato",
                    "normalized_url": "https://fanqienovel.com/page/7143038691944959011",
                    "book_id": "7143038691944959011",
                    "page": None,
                    "redirect_url": "/tomato/",
                },
            )
            self.assertEqual(
                self.adapters.quick_detect("BV1xx411c7mD?p=4"),
                {
                    "ok": True,
                    "platform": "bilibili",
                    "platform_label": "哔哩哔哩 Bilibili",
                    "normalized_url": "https://www.bilibili.com/video/BV1xx411c7mD?p=4",
                    "book_id": None,
                    "page": 4,
                    "redirect_url": None,
                },
            )
            self.assertEqual(
                self.adapters.quick_detect("av170001"),
                {
                    "ok": True,
                    "platform": "bilibili",
                    "platform_label": "哔哩哔哩 Bilibili",
                    "normalized_url": "https://www.bilibili.com/video/av170001",
                    "book_id": None,
                    "page": 1,
                    "redirect_url": None,
                },
            )
            self.assertEqual(
                self.adapters.quick_detect("https://vimeo.com/123456789"),
                {
                    "ok": True,
                    "platform": "generic",
                    "platform_label": "全网通用 / Generic",
                    "normalized_url": "https://vimeo.com/123456789",
                    "book_id": None,
                    "page": None,
                    "redirect_url": None,
                },
            )
            for bad in ("", "   ", "not-a-url", "file:///etc/passwd", "http://127.0.0.1", "http://localhost", "http://169.254.169.254"):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        self.adapters.quick_detect(bad)


def _make_fake_bili_vip_requester():
    """Return a deterministic offline BiliTool mock requester and its call log."""
    calls: list[tuple[str, str, str]] = []
    combine_calls = 0

    def fake_requester(
        method: str,
        url: str,
        headers: dict[str, str],
        body_bytes: bytes | None,
        timeout: float,
    ) -> dict:
        nonlocal combine_calls
        body_text = body_bytes.decode("utf-8", errors="replace") if body_bytes else ""
        calls.append((method.upper(), url, body_text))

        if "three_days_sign" in url:
            return {
                "code": 0,
                "message": "0",
                "data": {
                    "big_point": {"point": 100},
                    "three_day_sign": {"signed": False},
                },
            }
        if "score/task/sign2" in url:
            return {"code": 0, "message": "0", "data": {}}
        if "privilege/my" in url:
            return {
                "code": 0,
                "message": "0",
                "data": {
                    "list": [
                        {"type": 1, "state": 1},
                        {"type": 9, "state": 0},
                    ]
                },
            }
        if "experience/add" in url:
            return {"code": 0, "message": "0", "data": {"type": 9, "is_grant": True}}
        if "task/combine" in url:
            combine_calls += 1
            pts = 100 if combine_calls == 1 else 155
            return {
                "code": 0,
                "message": "0",
                "data": {
                    "vip_info": {"type": 2, "status": 1},
                    "point_info": {
                        "point": pts,
                        "expire_point": 20,
                        "expire_days": 15,
                    },
                    "task_info": {
                        "modules": [
                            {
                                "module_title": "福利任务",
                                "common_task_item": [
                                    {
                                        "task_code": "bonus",
                                        "title": "大会员福利大积分",
                                        "state": 0,
                                    }
                                ],
                            },
                            {
                                "module_title": "日常任务",
                                "common_task_item": [
                                    {
                                        "task_code": "dress-view",
                                        "title": "浏览装扮商城主页10秒",
                                        "state": 0,
                                    },
                                    {
                                        "task_code": "vipmallview",
                                        "title": "浏览会员购页面10秒",
                                        "state": 0,
                                    },
                                    {
                                        "task_code": "animatetab",
                                        "title": "浏览追番频道页10秒",
                                        "state": 0,
                                    },
                                    {
                                        "task_code": "filmtab",
                                        "title": "浏览影视频道页10秒",
                                        "state": 0,
                                    },
                                    {
                                        "task_code": "ogvwatchnew",
                                        "title": "观看任意番剧/影视剧内容",
                                        "state": 0,
                                    },
                                    {
                                        "task_code": "mallbuy",
                                        "title": "购买会员购",
                                        "state": 0,
                                    },
                                ],
                            },
                        ]
                    },
                },
            }
        if "score/task/receive/v2" in url:
            return {"code": 0, "message": "0", "data": {}}
        if "score/task/complete/v2" in url:
            return {"code": 0, "message": "0", "data": {}}
        if "score/task/complete" in url:
            return {"code": 0, "message": "0", "data": {}}
        if "deliver/task/complete" in url:
            return {"code": 0, "message": "0", "data": {}}
        if "show.bilibili.com" in url and "dispatch" in url:
            return {"code": 0, "errno": 0, "msg": "ok", "data": {}}
        raise AssertionError(f"Unexpected mocked URL: {method} {url}")

    return fake_requester, calls


class TestBiliVipBigPoint(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not (BACKEND_DIR / "bili_vip.py").is_file():
            raise unittest.SkipTest("backend/bili_vip.py not present yet")
        cls.bili_vip = _import_backend_module("bili_vip")
        cls.app = _import_backend_module("app")

    def test_extract_bili_auth_netscape_and_missing(self) -> None:
        netscape_full = (
            "# Netscape HTTP Cookie File\n"
            ".bilibili.com\tTRUE\t/\tTRUE\t1999999999\tDedeUserID\t12345678\n"
            "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t1999999999\tSESSDATA\ttest_sessdata_val_abc\n"
            ".bilibili.com\tTRUE\t/\tFALSE\t1999999999\tbili_jct\ttest_csrf_val_xyz\n"
            ".bilibili.com\tTRUE\t/\tFALSE\t1999999999\tbuvid3\tTEST-BUVID3-001\n"
            ".example.com\tTRUE\t/\tFALSE\t1999999999\tSESSDATA\tignored_other_domain\n"
        )
        auth = self.bili_vip.extract_bili_auth(netscape_full)
        self.assertEqual(auth["DedeUserID"], "12345678")
        self.assertEqual(auth["SESSDATA"], "test_sessdata_val_abc")
        self.assertEqual(auth["bili_jct"], "test_csrf_val_xyz")
        self.assertEqual(auth["buvid3"], "TEST-BUVID3-001")
        self.assertEqual(self.bili_vip.missing_bili_auth_fields(auth), [])

        netscape_partial = (
            "# Netscape HTTP Cookie File\n"
            ".bilibili.com\tTRUE\t/\tTRUE\t1999999999\tSESSDATA\tonly_sessdata_here\n"
        )
        partial_auth = self.bili_vip.extract_bili_auth(netscape_partial)
        self.assertEqual(partial_auth, {"SESSDATA": "only_sessdata_here"})
        missing = self.bili_vip.missing_bili_auth_fields(partial_auth)
        self.assertIn("DedeUserID", missing)
        self.assertIn("bili_jct", missing)
        self.assertNotIn("SESSDATA", missing)

        empty_missing = self.bili_vip.missing_bili_auth_fields(self.bili_vip.extract_bili_auth(""))
        self.assertEqual(set(empty_missing), {"DedeUserID", "SESSDATA", "bili_jct"})

    def test_bili_vip_runner_full_flow_and_secret_hygiene(self) -> None:
        secret_sess = "unit_test_secret_sessdata_99887766"
        secret_jct = "unit_test_secret_bili_jct_55443322"
        auth = {
            "DedeUserID": "998877",
            "SESSDATA": secret_sess,
            "bili_jct": secret_jct,
            "buvid3": "TEST-BUVID-9988",
        }
        fake_requester, calls = _make_fake_bili_vip_requester()
        runner = self.bili_vip.BiliVipBigPointRunner(
            auth,
            requester=fake_requester,
            sleep_fn=lambda _: None,
            view_delay=0.0,
            pace_delay=0.0,
        )
        report = runner.run()

        self.assertTrue(report["ok"], f"Expected ok=True, got {report}")
        self.assertTrue(report["signed"])
        self.assertEqual(report["points_before"], 100)
        self.assertEqual(report["points_after"], 155)
        self.assertEqual(report["points_gained"], 55)
        self.assertEqual(report["expire_point"], 20)
        self.assertEqual(report["expire_days"], 15)
        self.assertTrue(report["vip_exp_claimed"])
        self.assertEqual(report["error"], "")

        called_urls = [url for _, url, _ in calls]
        for expected_ep in (
            "three_days_sign",
            "score/task/sign2",
            "privilege/my",
            "experience/add",
            "task/combine",
            "score/task/receive/v2",
            "score/task/complete",
            "score/task/complete/v2",
            "deliver/task/complete",
            "show.bilibili.com/api/activity/fire/common/event/dispatch",
        ):
            self.assertTrue(
                any(expected_ep in u for u in called_urls),
                f"Expected endpoint {expected_ep!r} to be called; got {called_urls}",
            )

        for _, url, body_text in calls:
            self.assertNotIn("mallbuy", body_text, f"Paid task must never be called: {url} {body_text}")
            self.assertNotIn("购买会员购", body_text, f"Paid task must never be called: {url} {body_text}")

        paid_items = [t for t in report["tasks"] if t.get("title") == "购买会员购"]
        self.assertTrue(paid_items, "Expected paid task recorded as skipped in report tasks")
        self.assertEqual(paid_items[0]["status"], "skipped_paid")

        serialized = json.dumps(report, ensure_ascii=False)
        self.assertNotIn(secret_sess, serialized, "SESSDATA secret leaked into report JSON")
        self.assertNotIn(secret_jct, serialized, "bili_jct secret leaked into report JSON")

    def test_bili_vip_http_status_and_run_endpoints(self) -> None:
        secret_sess = "unit_test_http_sessdata_11223344"
        secret_jct = "unit_test_http_bili_jct_66778899"
        fake_requester, _ = _make_fake_bili_vip_requester()

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg = self.app.AppConfig(
                data_dir=td_path / "downloads",
                cookie_file=td_path / "secrets" / "cookies.txt",
                static_dir=BACKEND_DIR / "static",
            )
            st = self.app.MediaHubApp(
                cfg,
                bili_vip_requester=fake_requester,
                bili_vip_sleep=lambda _: None,
                start_background=False,
            )
            srv = self.app.create_server(cfg, app_state=st, host="127.0.0.1", port=0)
            host, port = srv.server_address[:2]
            base_url = f"http://{host}:{port}"
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()

            def http_json(method: str, path: str):
                req = urllib.request.Request(base_url + path, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            try:
                code, status_before = http_json("GET", "/media/api/bili-vip/status")
                self.assertEqual(code, 200)
                self.assertFalse(status_before["cookie_ready"])
                self.assertTrue(status_before["missing_cookies"])
                self.assertFalse(status_before["running"])
                self.assertIsNone(status_before["last_run"])

                code, run_err = http_json("POST", "/media/api/bili-vip/run")
                self.assertEqual(code, 400)
                self.assertTrue(run_err.get("error"))

                cfg.cookie_file.parent.mkdir(parents=True, exist_ok=True)
                cfg.cookie_file.write_text(
                    "# Netscape HTTP Cookie File\n"
                    ".bilibili.com\tTRUE\t/\tTRUE\t1999999999\tDedeUserID\t123456\n"
                    f".bilibili.com\tTRUE\t/\tTRUE\t1999999999\tSESSDATA\t{secret_sess}\n"
                    f".bilibili.com\tTRUE\t/\tFALSE\t1999999999\tbili_jct\t{secret_jct}\n"
                    ".bilibili.com\tTRUE\t/\tFALSE\t1999999999\tbuvid3\tTEST-BUVID-HTTP\n",
                    encoding="utf-8",
                )
                os.chmod(cfg.cookie_file, 0o600)

                code, status_ready = http_json("GET", "/media/api/bili-vip/status")
                self.assertEqual(code, 200)
                self.assertTrue(status_ready["cookie_ready"])
                self.assertEqual(status_ready["missing_cookies"], [])

                code, run_ok = http_json("POST", "/media/api/bili-vip/run")
                self.assertEqual(code, 200)
                self.assertTrue(run_ok["ok"])
                self.assertTrue(run_ok["signed"])
                self.assertEqual(run_ok["points_before"], 100)
                self.assertEqual(run_ok["points_after"], 155)
                self.assertEqual(run_ok["points_gained"], 55)
                self.assertTrue(run_ok["vip_exp_claimed"])

                code, status_after = http_json("GET", "/media/api/bili-vip/status")
                self.assertEqual(code, 200)
                self.assertIsNotNone(status_after["last_run"])
                self.assertEqual(status_after["last_run"]["points_after"], 155)
                self.assertEqual(status_after["last_run"]["points_gained"], 55)
                status_text = json.dumps(status_after, ensure_ascii=False)
                self.assertNotIn(secret_sess, status_text)
                self.assertNotIn(secret_jct, status_text)

                state_file = cfg.cookie_file.parent / "bili_vip_state.json"
                self.assertTrue(state_file.is_file(), "Expected bili_vip_state.json to be persisted")
                persisted_text = state_file.read_text(encoding="utf-8")
                self.assertNotIn(secret_sess, persisted_text)
                self.assertNotIn(secret_jct, persisted_text)

                st_reloaded = self.app.MediaHubApp(
                    cfg,
                    bili_vip_requester=fake_requester,
                    bili_vip_sleep=lambda _: None,
                    start_background=False,
                )
                reloaded_status = st_reloaded.get_bili_vip_status()
                self.assertIsNotNone(reloaded_status["last_run"])
                self.assertEqual(reloaded_status["last_run"]["points_after"], 155)
                self.assertEqual(reloaded_status["last_run"]["points_gained"], 55)
            finally:
                srv.shutdown()
                srv.server_close()
                st.stop()


class TestPerformanceAndVpsOptimizations(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.adapters = _import_backend_module("adapters")
        cls.app = _import_backend_module("app")
        cls.bili_vip = _import_backend_module("bili_vip")

    def test_validate_url_dns_cache_hits_once_and_blocks_ssrf(self) -> None:
        self.assertTrue(
            hasattr(self.adapters, "clear_dns_cache"),
            "Expected adapters.clear_dns_cache() to exist",
        )
        self.adapters.clear_dns_cache()
        self.addCleanup(self.adapters.clear_dns_cache)

        resolve_counts: dict[str, int] = {}

        def fake_getaddrinfo(host, port, *args, **kwargs):
            resolve_counts[host] = resolve_counts.get(host, 0) + 1
            if host == "public.example.com":
                ip = "93.184.216.34"
            elif host == "rebind.example.com":
                ip = "127.0.0.1"
            elif host == "meta.example.com":
                ip = "169.254.169.254"
            elif host == "lan.example.com":
                ip = "10.0.0.8"
            else:
                ip = "93.184.216.34"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 443))]

        with mock.patch("socket.getaddrinfo", side_effect=fake_getaddrinfo):
            u1 = self.adapters.validate_url("https://public.example.com/video/1")
            u2 = self.adapters.validate_url("https://public.example.com/video/2")
            self.assertEqual(u1, "https://public.example.com/video/1")
            self.assertEqual(u2, "https://public.example.com/video/2")
            self.assertEqual(
                resolve_counts.get("public.example.com", 0),
                1,
                f"Expected DNS cache hit on second call, got counts={resolve_counts}",
            )

            # Clearing cache forces a fresh DNS lookup
            self.adapters.clear_dns_cache()
            self.adapters.validate_url("https://public.example.com/video/3")
            self.assertEqual(
                resolve_counts.get("public.example.com", 0),
                2,
                f"Expected fresh DNS lookup after clear_dns_cache(), got counts={resolve_counts}",
            )

            # DNS-resolved SSRF / private IPs must be rejected before caching (and remain rejected)
            for bad_url in (
                "http://rebind.example.com/admin",
                "http://meta.example.com/latest/meta-data/",
                "http://lan.example.com/internal",
                "http://127.0.0.1/admin",
                "http://169.254.169.254/latest/meta-data/",
                "http://localhost:8080/",
            ):
                with self.subTest(bad_url=bad_url):
                    with self.assertRaises(ValueError):
                        self.adapters.validate_url(bad_url)
                    with self.assertRaises(ValueError):
                        self.adapters.validate_url(bad_url)

    def test_static_gzip_negotiation_and_size_reduction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg = self.app.AppConfig(
                data_dir=td_path / "downloads",
                cookie_file=td_path / "secrets" / "cookies.txt",
                static_dir=BACKEND_DIR / "static",
            )
            st = self.app.MediaHubApp(cfg, start_background=False)
            srv = self.app.create_server(cfg, app_state=st, host="127.0.0.1", port=0)
            host, port = srv.server_address[:2]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                conn = http.client.HTTPConnection(host, port, timeout=5)
                try:
                    # 1. Request without Accept-Encoding -> uncompressed
                    conn.putrequest("GET", "/media/", skip_accept_encoding=True)
                    conn.endheaders()
                    resp_raw = conn.getresponse()
                    raw_body = resp_raw.read()
                    self.assertEqual(resp_raw.status, 200)
                    self.assertIsNone(
                        resp_raw.getheader("Content-Encoding"),
                        "Expected uncompressed response when Accept-Encoding is omitted",
                    )
                    self.assertIn(
                        "accept-encoding",
                        (resp_raw.getheader("Vary") or "").lower(),
                        "Expected Vary: Accept-Encoding header",
                    )
                    self.assertIn(b"./api/", raw_body)

                    # 2. Request with Accept-Encoding: gzip -> compressed, >50% smaller
                    conn.request("GET", "/media/", headers={"Accept-Encoding": "gzip, deflate"})
                    resp_gz = conn.getresponse()
                    gz_body = resp_gz.read()
                    self.assertEqual(resp_gz.status, 200)
                    self.assertEqual(
                        (resp_gz.getheader("Content-Encoding") or "").lower(),
                        "gzip",
                        "Expected Content-Encoding: gzip when client sends Accept-Encoding: gzip",
                    )
                    self.assertIn(
                        "accept-encoding",
                        (resp_gz.getheader("Vary") or "").lower(),
                        "Expected Vary: Accept-Encoding header on gzipped response",
                    )
                    self.assertEqual(gzip.decompress(gz_body), raw_body)
                    self.assertLess(
                        len(gz_body),
                        len(raw_body) * 0.5,
                        f"Expected >50% size reduction: raw={len(raw_body)}, gz={len(gz_body)}",
                    )
                finally:
                    conn.close()
            finally:
                srv.shutdown()
                srv.server_close()
                st.stop()

    def test_get_ytdlp_version_uses_metadata_without_importing_ytdlp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg = self.app.AppConfig(
                data_dir=td_path / "downloads",
                cookie_file=td_path / "secrets" / "cookies.txt",
                static_dir=BACKEND_DIR / "static",
            )
            st = self.app.MediaHubApp(cfg, start_background=False)
            with (
                mock.patch.dict(sys.modules, {"yt_dlp": None, "yt_dlp.version": None}),
                mock.patch("importlib.metadata.version", return_value="2026.12.11") as mock_ver,
                mock.patch(
                    "subprocess.run",
                    side_effect=AssertionError("subprocess.run must not be called on metadata fast path"),
                ) as mock_subproc,
            ):
                v1 = st.get_ytdlp_version()
                v2 = st.get_ytdlp_version()

            self.assertEqual(v1, "2026.12.11")
            self.assertEqual(v2, "2026.12.11")
            mock_ver.assert_called_once_with("yt-dlp")
            mock_subproc.assert_not_called()

    def test_bili_vip_keepalive_client_retries_once_and_closes(self) -> None:
        auth = {
            "DedeUserID": "998877",
            "SESSDATA": "unit_test_keepalive_sess",
            "bili_jct": "unit_test_keepalive_jct",
            "buvid3": "TEST-BUVID-KA",
        }

        created_conns: list[object] = []
        request_log: list[tuple[int, str, str]] = []
        stale_injected = {"done": False}

        class _FakeResponse:
            def __init__(self, payload: dict) -> None:
                self.status = 200
                self.reason = "OK"
                self.will_close = False
                self._raw = json.dumps(payload).encode("utf-8")
                self.headers = {"Content-Type": "application/json"}

            def read(self) -> bytes:
                return self._raw

            def getheader(self, name: str, default=None):
                return self.headers.get(name, default)

        class _FakeHTTPSConnection:
            def __init__(self, host, port=None, timeout=None, **kwargs) -> None:
                self.host = host
                self.port = port
                self.timeout = timeout
                self.sock = None
                self.closed = False
                self.conn_id = len(created_conns) + 1
                self._last_url = ""
                created_conns.append(self)

            def request(self, method, url, body=None, headers=None, **kwargs) -> None:
                self._last_url = url
                request_log.append((self.conn_id, method, url))

            def getresponse(self):
                # Inject a single stale keep-alive disconnect on the 2nd request
                if not stale_injected["done"] and "privilege/my" in self._last_url:
                    stale_injected["done"] = True
                    raise http.client.RemoteDisconnected("Remote end closed connection without response")

                if "three_days_sign" in self._last_url:
                    return _FakeResponse(
                        {
                            "code": 0,
                            "data": {
                                "big_point": {"point": 100},
                                "three_day_sign": {"signed": True},
                            },
                        }
                    )
                if "privilege/my" in self._last_url:
                    return _FakeResponse({"code": 0, "data": {"list": []}})
                if "task/combine" in self._last_url:
                    return _FakeResponse(
                        {
                            "code": 0,
                            "data": {
                                "point_info": {"point": 100, "expire_point": 0, "expire_days": 0},
                                "task_info": {"modules": []},
                            },
                        }
                    )
                raise AssertionError(f"Unexpected URL in keep-alive test: {self._last_url}")

            def close(self) -> None:
                self.closed = True

        with mock.patch("http.client.HTTPSConnection", side_effect=_FakeHTTPSConnection):
            runner = self.bili_vip.BiliVipBigPointRunner(
                auth,
                sleep_fn=lambda _: None,
                view_delay=0.0,
                pace_delay=0.0,
            )
            report = runner.run()

        self.assertTrue(report["ok"], f"Expected ok=True after retry-once, got {report}")
        self.assertTrue(stale_injected["done"], "Expected simulated stale disconnect to trigger")
        self.assertEqual(
            len(created_conns),
            2,
            f"Expected 2 pooled connections (1 initial + 1 after retry), got {len(created_conns)}",
        )
        self.assertGreaterEqual(
            len(request_log),
            5,
            f"Expected >=5 requests (4 logical + 1 retry), got {request_log}",
        )
        self.assertTrue(
            all(c.closed for c in created_conns),
            "Expected all keep-alive connections to be closed after runner.run()",
        )

        # Verify custom requester injection remains 100% compatible and bypasses HTTPSConnection
        fake_requester, custom_calls = _make_fake_bili_vip_requester()
        with mock.patch(
            "http.client.HTTPSConnection",
            side_effect=AssertionError("HTTPSConnection must not be used when custom requester is injected"),
        ):
            custom_runner = self.bili_vip.BiliVipBigPointRunner(
                auth,
                requester=fake_requester,
                sleep_fn=lambda _: None,
                view_delay=0.0,
                pace_delay=0.0,
            )
            custom_report = custom_runner.run()
        self.assertTrue(custom_report["ok"])
        self.assertTrue(custom_calls)



class TestIntegratedHubAndMallWatcher(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bili_vip = _import_backend_module("bili_vip")
        cls.app = _import_backend_module("app")

    def test_bili_mall_watcher_fetch_and_match(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_requester(method, url, headers, body_bytes, timeout):
            calls.append((method, url))
            self.assertEqual(method, "GET")
            self.assertIn("/x/vip_point/sku/list", url)
            return {
                "code": 0,
                "message": "0",
                "data": {
                    "skus": [
                        {
                            "token": "sku-vip-month",
                            "title": "B站大会员月卡",
                            "price": 1500,
                            "purchase_button": {"status": "available"},
                            "inventory": {"available_num": 12, "status": 1},
                            "next_sold_time": 0,
                        },
                        {
                            "token": "sku-bcoin-5",
                            "title": "5 B币券",
                            "price": 500,
                            "purchase_button": {"status": "sold_out"},
                            "inventory": {"available_num": 0, "status": 0},
                            "next_sold_time": 1700000000,
                        },
                        {
                            "token": "sku-figure-01",
                            "title": "限定手办周边",
                            "price": 9999,
                            "purchase_button": {"status": "available"},
                            "inventory": {"available_num": 3, "status": 1},
                            "next_sold_time": 0,
                        },
                    ]
                },
            }

        watcher = self.bili_vip.BiliMallWatcher(
            {"DedeUserID": "10001", "SESSDATA": "unit_test_mall_sess", "bili_jct": "unit_test_mall_jct"},
            requester=fake_requester,
        )
        skus = watcher.fetch_skus(page=1, page_size=20)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(skus), 3)

        by_token = {s["token"]: s for s in skus}
        self.assertTrue(by_token["sku-vip-month"]["available"])
        self.assertEqual(by_token["sku-vip-month"]["status"], "available")
        self.assertEqual(by_token["sku-vip-month"]["price"], 1500)

        self.assertFalse(by_token["sku-bcoin-5"]["available"])
        self.assertEqual(by_token["sku-bcoin-5"]["status"], "sold_out")
        self.assertEqual(by_token["sku-bcoin-5"]["next_sold_time"], 1700000000)

        matched = self.bili_vip.BiliMallWatcher.match_skus(skus, ["大会员", "b币"])
        self.assertEqual([m["token"] for m in matched], ["sku-vip-month", "sku-bcoin-5"])

        all_matched = self.bili_vip.BiliMallWatcher.match_skus(skus, [])
        self.assertEqual(len(all_matched), 3)

    def test_send_push_notification_bark_and_telegram_no_secret_leak(self) -> None:
        bark_url = "https://api.day.app/unit_test_bark_secret_key_999"
        tg_token = "123456789:UNIT_TEST_TG_BOT_SECRET_TOKEN_XYZ"
        tg_chat_id = "987654321"
        recorded: list[tuple[str, str, dict]] = []

        def fake_ok_requester(method, url, headers, body_bytes, timeout):
            payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            recorded.append((method, url, payload))
            if url == bark_url:
                return {"code": 200, "message": "success"}
            if "api.telegram.org" in url:
                return {"ok": True, "result": {"message_id": 42}}
            raise AssertionError(f"Unexpected push URL: {url}")

        sent = self.bili_vip.send_push_notification(
            "商城上新提醒",
            "B站大会员月卡 (1500积分)",
            bark_url=bark_url,
            tg_token=tg_token,
            tg_chat_id=tg_chat_id,
            requester=fake_ok_requester,
        )
        self.assertEqual(sent, ["bark", "telegram"])
        self.assertEqual(len(recorded), 2)

        bark_call = recorded[0]
        self.assertEqual(bark_call[0], "POST")
        self.assertEqual(bark_call[1], bark_url)
        self.assertEqual(
            bark_call[2],
            {"title": "商城上新提醒", "body": "B站大会员月卡 (1500积分)"},
        )

        tg_call = recorded[1]
        self.assertEqual(tg_call[0], "POST")
        self.assertEqual(tg_call[1], f"https://api.telegram.org/bot{tg_token}/sendMessage")
        self.assertEqual(
            tg_call[2],
            {"chat_id": tg_chat_id, "text": "商城上新提醒\nB站大会员月卡 (1500积分)"},
        )

        def fake_error_requester(method, url, headers, body_bytes, timeout):
            raise RuntimeError(f"upstream failed for {url} with {bark_url} and {tg_token}")

        sent_err = self.bili_vip.send_push_notification(
            "商城上新提醒",
            "测试错误不泄露密钥",
            bark_url=bark_url,
            tg_token=tg_token,
            tg_chat_id=tg_chat_id,
            requester=fake_error_requester,
        )
        self.assertEqual(sent_err, [])
        err_serialized = json.dumps(sent_err, ensure_ascii=False)
        self.assertNotIn(bark_url, err_serialized)
        self.assertNotIn(tg_token, err_serialized)

    def test_bili_mall_http_endpoints_persistence_dedup_and_secret_hygiene(self) -> None:
        bark_url = "https://api.day.app/unit_test_http_bark_secret_abc"
        tg_token = "99887766:UNIT_TEST_HTTP_TG_SECRET_TOKEN"
        tg_chat_id = "11223344"
        push_calls: list[tuple[str, str]] = []

        def fake_mall_requester(method, url, headers, body_bytes, timeout):
            if method == "GET" and "/x/vip_point/sku/list" in url:
                return {
                    "code": 0,
                    "data": {
                        "skus": [
                            {
                                "token": "sku-vip-1",
                                "title": "大会员月卡",
                                "price": 1500,
                                "purchase_button": {"status": "available"},
                                "inventory": {"available_num": 5, "status": 1},
                                "next_sold_time": 0,
                            },
                            {
                                "token": "sku-soldout-2",
                                "title": "大会员季卡",
                                "price": 4000,
                                "purchase_button": {"status": "sold_out"},
                                "inventory": {"available_num": 0, "status": 0},
                                "next_sold_time": 1700000100,
                            },
                        ]
                    },
                }
            if method == "POST" and url == bark_url:
                push_calls.append(("bark", url))
                return {"code": 200, "message": "ok"}
            if method == "POST" and f"bot{tg_token}/sendMessage" in url:
                push_calls.append(("telegram", url))
                return {"ok": True}
            raise AssertionError(f"Unexpected requester call: {method} {url}")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg = self.app.AppConfig(
                data_dir=td_path / "downloads",
                cookie_file=td_path / "secrets" / "cookies.txt",
                static_dir=BACKEND_DIR / "static",
                notify_bark_url=bark_url,
                notify_tg_bot_token=tg_token,
                notify_tg_chat_id=tg_chat_id,
            )
            st = self.app.MediaHubApp(
                cfg,
                bili_mall_requester=fake_mall_requester,
                start_background=False,
            )
            srv = self.app.create_server(cfg, app_state=st, host="127.0.0.1", port=0)
            host, port = srv.server_address[:2]
            base_url = f"http://{host}:{port}"
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()

            def http_json(method: str, path: str, body: dict | None = None):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Content-Type": "application/json"} if body is not None else {}
                req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        raw = resp.read().decode("utf-8")
                        return resp.status, raw, json.loads(raw)
                except urllib.error.HTTPError as err:
                    raw = err.read().decode("utf-8")
                    return err.code, raw, json.loads(raw)

            try:
                code, raw_status, status_data = http_json("GET", "/media/api/bili-mall/status")
                self.assertEqual(code, 200)
                self.assertIs(status_data["notify_bark"], True)
                self.assertIs(status_data["notify_telegram"], True)
                self.assertNotIn(bark_url, raw_status)
                self.assertNotIn(tg_token, raw_status)

                code, raw_cfg, cfg_data = http_json(
                    "POST",
                    "/media/api/bili-mall/config",
                    {"keywords": ["大会员", "B币"]},
                )
                self.assertEqual(code, 200)
                self.assertEqual(cfg_data["keywords"], ["大会员", "B币"])
                self.assertNotIn(bark_url, raw_cfg)
                self.assertNotIn(tg_token, raw_cfg)

                state_file = cfg.cookie_file.parent / "bili_vip_state.json"
                self.assertTrue(state_file.is_file(), "Expected bili_vip_state.json to be created")
                mode = stat.S_IMODE(state_file.stat().st_mode)
                self.assertEqual(mode, 0o600, f"Expected 0600 permissions on bili_vip_state.json, got {oct(mode)}")
                state_text = state_file.read_text(encoding="utf-8")
                self.assertEqual(json.loads(state_text).get("mall_keywords"), ["大会员", "B币"])
                self.assertNotIn(bark_url, state_text)
                self.assertNotIn(tg_token, state_text)

                code, raw_chk1, chk1 = http_json("POST", "/media/api/bili-mall/check", {})
                self.assertEqual(code, 200)
                self.assertEqual(chk1["available_count"], 1)
                self.assertEqual(chk1["notified"], ["bark", "telegram"])
                self.assertEqual(len(push_calls), 2)
                self.assertNotIn(bark_url, raw_chk1)
                self.assertNotIn(tg_token, raw_chk1)

                code, raw_chk2, chk2 = http_json("POST", "/media/api/bili-mall/check", {})
                self.assertEqual(code, 200)
                self.assertEqual(chk2["available_count"], 1)
                self.assertEqual(chk2["notified"], [])
                self.assertEqual(len(push_calls), 2, "Expected same-day deduplication to skip re-push")
                self.assertNotIn(bark_url, raw_chk2)
                self.assertNotIn(tg_token, raw_chk2)
            finally:
                srv.shutdown()
                srv.server_close()
                st.stop()

    def test_android_vscreen_script_syntax_and_dry_run(self) -> None:
        script_path = REPO_ROOT / "tools" / "android_bili_redeem_vscreen.sh"
        self.assertTrue(script_path.is_file(), "Expected tools/android_bili_redeem_vscreen.sh to exist")
        clean_env = {**os.environ, "BASH_ENV": ""}

        res_syntax = subprocess.run(
            ["bash", "-n", str(script_path)],
            capture_output=True,
            text=True,
            env=clean_env,
        )
        self.assertEqual(
            res_syntax.returncode,
            0,
            f"bash -n android_bili_redeem_vscreen.sh failed:\n{res_syntax.stderr}",
        )

        res_dry = subprocess.run(
            ["bash", str(script_path), "--dry-run", "--target-time", "now"],
            capture_output=True,
            text=True,
            env=clean_env,
        )
        self.assertEqual(
            res_dry.returncode,
            0,
            f"android_bili_redeem_vscreen.sh --dry-run failed:\n{res_dry.stdout}\n{res_dry.stderr}",
        )
        self.assertIn("[dry-run] No taps executed.", res_dry.stdout)
        self.assertIn("Target time : now", res_dry.stdout)

    def test_portal_and_media_integrated_contracts(self) -> None:
        portal_html = (BACKEND_DIR / "static" / "portal.html").read_text(encoding="utf-8")
        media_html = (BACKEND_DIR / "static" / "media.html").read_text(encoding="utf-8")

        self.assertIn("/media/#vip-cd", portal_html, "portal.html must link to /media/#vip-cd")
        self.assertIn("./api/bili-mall/", media_html, "media.html must wire ./api/bili-mall/")
        self.assertIn("./api/quick-detect", media_html, "media.html must wire ./api/quick-detect")
        self.assertNotIn(".innerHTML", media_html, "media.html must not use .innerHTML")


if __name__ == "__main__":
    unittest.main()
