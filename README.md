# media-hub-lite

轻量自托管下载站（1GB VPS）：B 站无水印/BV 极速解析 + 全网视频（`/media/`，Caddy Basic Auth）+ 番茄小说 EPUB（`/tomato/`，独立密码）。

```bash
git clone https://github.com/limuyo/media-hub-lite.git && cd media-hub-lite
DOMAIN=:80 bash deploy.sh --yes
bash deploy.sh --check-only
```

- 自定义域名 HTTPS：`DOMAIN=hub.example.com ACCESS_PASS='强密码' bash deploy.sh --yes`
- 校验：`python3 audit/check_repo.py && python3 -m unittest discover -s tests`
- 仅支持公开/已授权非 DRM 媒体。MIT License.
