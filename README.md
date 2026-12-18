# Telegram video downloader bot

Send a link, get the video back as a file. Built on yt-dlp, raw Bot API, no framework.

## What it does
- Any link yt-dlp supports: Instagram, TikTok, Facebook, Threads, YouTube, X, Vimeo...
- Replies with the video file + a caption with the title and duration.
- Picks the best quality whose short side is highest (so vertical reels stay 1080x1920 / 720x1280) that fits under Telegram's 50 MB bot upload limit.
- Over 50 MB: replies with the direct media link and a one-line reason instead of failing.
- Sites that refuse datacenter IPs or need cookies: one short line back, never a stack trace.
- Optional cookies: set `COOKIES_B64` to a base64 Netscape cookies.txt and yt-dlp will use it.

## Env vars
| var | needed | meaning |
| --- | --- | --- |
| `BOT_TOKEN` | yes | token from @BotFather |
| `WEBHOOK_URL` | no | public base URL (e.g. `https://xxx.onrender.com`). Set it and the bot runs in webhook mode; leave it unset and it long-polls. |
| `WEBHOOK_SECRET` | no | random string, sent to Telegram as the webhook secret and checked on each POST |
| `PORT` | no | port to bind (Render sets it; default 10000) |
| `COOKIES_B64` | no | base64 of a cookies.txt for login-only sites |

## Run locally
```
BOT_TOKEN=123:abc python3 bot.py
```

## Deploy on Render (free, no card)
1. New > Web Service, pick the public repo, Runtime: Docker.
2. Instance type: Free.
3. Env: `BOT_TOKEN`, `WEBHOOK_URL` = the service URL, `WEBHOOK_SECRET` = any random string.
4. Deploy. Health check: `GET /` returns `ok`.
