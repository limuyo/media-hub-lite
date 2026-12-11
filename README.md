# media-hub-lite

1核2G VPS 全能站：B站无水印/BV 极速解析 + 全网 1000+ 站点（`/media/`）+ 番茄小说 EPUB（`/tomato/`）+ B站大会员大积分每日签到与只读补货监控推送（Bark/TG）。

```bash
git clone https://github.com/limuyo/media-hub-lite.git && cd media-hub-lite
DOMAIN=:80 bash deploy.sh --yes
```

- HTTPS：`DOMAIN=hub.example.com ACCESS_PASS='密码' bash deploy.sh --yes`
- 安卓虚拟屏定时点击：`tools/android_bili_redeem_vscreen.sh --dry-run`
- 校验：`python3 audit/check_repo.py && python3 -m unittest discover -s tests`
- 仅公开/授权非 DRM 媒体，MIT。
