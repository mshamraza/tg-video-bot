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
| `ALLOWED_CHAT_IDS` | no | comma-separated chat ids the bot answers. Empty: the first chat to write pins itself and everyone else gets one short refusal. |
| `SELFTEST` | no | `0` turns off the startup download self-test |

## Run locally
```
BOT_TOKEN=123:abc python3 bot.py
```

## Deploy on Render (free, no card)

Render builds from a public git repo, so the code lives at
`https://github.com/<account>/tg-video-bot` (public, no secrets in it).

1. dashboard.render.com -> New -> Web Service -> **Public Git repository** -> paste the repo URL.
2. Name: `tg-video-bot` (the service URL becomes `https://tg-video-bot.onrender.com`).
3. Region: Frankfurt. Branch: `main`. Runtime: **Docker** (Dockerfile is in the repo).
4. Instance type: **Free**.
5. Environment variables:
   - `BOT_TOKEN` = the token from @BotFather
   - `WEBHOOK_URL` = the service URL, e.g. `https://tg-video-bot.onrender.com`
   - `WEBHOOK_SECRET` = any random string (Telegram echoes it back on every POST; the bot rejects POSTs without it)
6. Create Web Service. First build takes a few minutes.
7. Check: `GET /` returns `ok`; then `curl "https://api.telegram.org/bot<TOKEN>/getWebhookInfo"`
   should show that URL with `pending_update_count: 0` and no `last_error_message`.

If the service name is taken, Render appends a suffix: read the real URL from the dashboard and
set `WEBHOOK_URL` to it, then redeploy. (This is exactly what happened here: the service is
`https://tg-video-bot-5aup.onrender.com`.)

Public-repo services do not auto-deploy on push. After a push: dashboard -> Manual Deploy ->
Deploy latest commit.

At startup the bot logs one download self-test (`selftest ok: WxH Ns X MB in Ts`), so a broken
image shows up in the logs immediately. Set `SELFTEST=0` to turn it off.

### Free tier behaviour
- Sleeps after 15 idle minutes, wakes on the next inbound request in about a minute. In webhook
  mode Telegram's own POST is that request, and Telegram retries, so nothing is lost.
- 750 instance-hours a month (enough for one always-on service), 512 MB RAM, no card.
- Render may suspend a free service that initiates unusually heavy outbound traffic.
