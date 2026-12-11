# media-hub-lite

个人轻量全能下载站（1GB VPS 可跑，空载约 300MB）：整合 **B 站无水印 + 全网 1000+ 站点视频/音频下载**（进程内 `yt-dlp` + `aria2` 16 线程加速 + `ffmpeg` 无损混流）与 **番茄小说 EPUB 下载**（`tomato-web-lite`），单 Caddy 统一反代、零双重弹窗。

## 一键部署（VPS / Muse AI 直接执行）

```bash
git clone https://github.com/limuyo/media-hub-lite.git
cd media-hub-lite
DOMAIN=:80 bash deploy.sh --yes
bash deploy.sh --check-only
```

- 绑定域名自动 HTTPS：`DOMAIN=hub.example.com ACCESS_PASS='你的密码' bash deploy.sh --yes`
- 如未传 `ACCESS_PASS` / `TOMATO_WEB_PASSWORD`，脚本自动生成强密码并写入 `.env`（`chmod 600`）。

## 发给 Muse AI 的一行部署指令

> 克隆 `https://github.com/limuyo/media-hub-lite.git`，严格按根目录 `AGENTS.md` 执行非交互部署与健康检查，完成后把访问地址和 `.env` 里生成的登录信息发给我。

## 访问入口与常用运维

| 入口 | 功能 | 鉴权方式 |
| --- | --- | --- |
| `/` | 统一门户首页 | Caddy Basic Auth（`ACCESS_USER` / `ACCESS_PASS`） |
| `/media/` | B 站无水印 / YouTube / X / IG / TikTok / 抖音 / 小红书 | Caddy Basic Auth |
| `/tomato/` | 番茄小说 EPUB 检索与下载 | 番茄原生密码（`TOMATO_WEB_PASSWORD`） |

```bash
bash deploy.sh --update-ytdlp   # 更新 yt-dlp 引擎
bash deploy.sh --check-only     # 健康检查
bash deploy.sh --logs 100       # 脱敏日志
```

> 仅支持公开或已授权的非 DRM 媒体流，不包含任何 DRM 绕过功能。MIT License.
