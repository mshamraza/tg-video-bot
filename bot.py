#!/usr/bin/env python3
"""Telegram video downloader bot.

Send a link -> get the video file back (yt-dlp under the hood).
No framework: raw Bot API over HTTPS, long polling, one thread per message.
Deps: yt-dlp, requests (+ ffmpeg in the image for merging).
"""
import base64
import json
import os
import re
import shutil
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
API = "https://api.telegram.org/bot%s" % TOKEN
MAX_UPLOAD = 50 * 1024 * 1024  # Telegram Bot API upload limit for bots
SIZE_BUDGET = 42 * 1024 * 1024  # leave room for audio track when merging
COOKIES_PATH = os.environ.get("COOKIES_FILE") or "/tmp/cookies.txt"
PORT = int(os.environ.get("PORT", "7860"))
# Where Telegram should POST. Order: Render's own injected URL, then the env var, then the
# known service URL. A mistyped env var can never win over Render's own URL.
DEFAULT_WEBHOOK_URL = "https://tg-video-bot-5aup.onrender.com"
WEBHOOK_URL = (os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
               or os.environ.get("WEBHOOK_URL", "").strip().rstrip("/")
               or DEFAULT_WEBHOOK_URL)
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
SELFTEST_URL = os.environ.get(
    "SELFTEST_URL",
    "https://www.facebook.com/reel/1702560974613548",
).strip()
SELFTEST = os.environ.get("SELFTEST", "1") != "0"
# Only these chats get answers. Empty means the first chat to write pins itself.
ALLOWED_CHATS = {c.strip() for c in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if c.strip()}
_pinned = set(ALLOWED_CHATS)
_pin_lock = threading.Lock()

URL_RE = re.compile(r"https?://[^\s<>\"']+")

HELP_TEXT = (
    "ابعتلي لينك فيديو (إنستجرام، تيك توك، فيسبوك، ثريدز، يوتيوب، وأي حاجة تانية) "
    "وأنا أرجعهولك ملف هنا على طول.\n"
    "لو الفيديو أكبر من 50 ميجا (حد تليجرام للبوتات) هبعتلك اللينك المباشر بدل الملف."
)


class BotError(Exception):
    def __init__(self, reason, link=None):
        self.reason = reason
        self.link = link
        super().__init__(reason)


# Order matters: first match wins.
ERR_MAP = (
    (("unsupported url",), "اللينك ده مش مدعوم"),
    (("private", "members only", "has been removed", "deleted", "404",
      "no video formats", "not available"), "الفيديو خاص أو مش موجود"),
    (("login", "sign in", "logged", "rate-limit", "cookies", "authentication",
      "requested content is not available", "empty media response",
      "only works when logged-in", "not a bot", "unexpected response",
      "403", "forbidden", "blocked"), "الموقع محتاج تسجيل دخول أو بيرفض الطلب من السيرفر"),
    (("country", "geo"), "الفيديو مش متاح في البلد دي"),
    (("timed out", "timeout", "connection", "network", "temporary failure",
      "getaddrinfo"), "مشكلة شبكة، جرب تاني بعد شوية"),
)


def _reason_from(exc):
    msg = str(exc).replace("ERROR: ", "").strip()
    low = msg.lower()
    for keys, reason in ERR_MAP:
        if any(k in low for k in keys):
            return reason
    first = msg.splitlines()[0] if msg else "خطأ غير معروف"
    return first[:140]


def _cookies_file():
    b64 = os.environ.get("COOKIES_B64")
    if b64:
        try:
            with open(COOKIES_PATH, "wb") as fh:
                fh.write(base64.b64decode(b64))
        except Exception:
            pass
    return COOKIES_PATH if os.path.exists(COOKIES_PATH) else None


def _ydl_opts(tmpdir):
    opts = {
        "outtmpl": os.path.join(tmpdir, "%(id).40s.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 2,
        "fragment_retries": 2,
        "socket_timeout": 30,
        "restrictfilenames": True,
        "concurrent_fragment_downloads": 4,
    }
    cookies = _cookies_file()
    if cookies:
        opts["cookiefile"] = cookies
    return opts


def _est_size(fmt, duration):
    for key in ("filesize", "filesize_approx"):
        if fmt.get(key):
            return fmt[key]
    tbr = fmt.get("tbr") or 0
    if tbr and duration:
        return int(tbr * 125 * duration)  # kbit/s -> bytes
    return None


def _format_string(info, budget=SIZE_BUDGET):
    """Best quality that should fit, oriented by the short side so vertical
    clips keep their full resolution. None means let yt-dlp decide."""
    duration = info.get("duration") or 0
    picks = []
    for fmt in info.get("formats") or []:
        if (fmt.get("vcodec") or "none") == "none":
            continue
        w, h = fmt.get("width") or 0, fmt.get("height") or 0
        if not w or not h or not fmt.get("format_id"):
            continue
        est = _est_size(fmt, duration)
        if est is not None and est > budget:
            continue
        picks.append((
            min(w, h),
            fmt["format_id"],
            (fmt.get("ext") or "") == "mp4",
            (fmt.get("acodec") or "none") != "none",
        ))
    if not picks:
        return None
    picks.sort(key=lambda p: (not p[2], -p[0]))
    seen, chain = set(), []
    for short, fid, is_mp4, has_audio in picks:
        key = (short, is_mp4, has_audio)
        if key in seen:
            continue
        seen.add(key)
        chain.append(fid if has_audio else "%s+bestaudio/%s" % (fid, fid))
    return "/".join(chain) + "/best"


def _first_item(info):
    if info and info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        return entries[0] if entries else None
    return info


def _download_once(url, fmt):
    """Returns (tmpdir, info, path, size)."""
    import yt_dlp

    tmpdir = tempfile.mkdtemp(prefix="tgdl-")
    opts = _ydl_opts(tmpdir)
    if fmt:
        opts["format"] = fmt
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = _first_item(ydl.extract_info(url, download=True))
            if not info:
                raise BotError("مفيش فيديو في اللينك ده")
            path = ydl.prepare_filename(info)
            if not os.path.exists(path):
                files = [os.path.join(tmpdir, f) for f in os.listdir(tmpdir)]
                files = [f for f in files if os.path.isfile(f)]
                if not files:
                    raise BotError("التحميل خلص من غير ملف")
                path = max(files, key=os.path.getsize)
        return tmpdir, info, path, os.path.getsize(path)
    except BotError:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise BotError(_reason_from(exc))


def _direct_link(info):
    if (info.get("url") or "").startswith("http"):
        return info["url"]
    for fmt in info.get("requested_formats") or []:
        if (fmt.get("url") or "").startswith("http"):
            return fmt["url"]
    return info.get("webpage_url")


def download(url):
    """Download the best version that fits Telegram. Returns dict or raises BotError."""
    import yt_dlp

    probe = tempfile.mkdtemp(prefix="tgdl-probe-")
    try:
        with yt_dlp.YoutubeDL(_ydl_opts(probe)) as ydl:
            info = _first_item(ydl.extract_info(url, download=False))
        if not info:
            raise BotError("مفيش فيديو في اللينك ده")
        fmt = _format_string(info)
    except BotError:
        raise
    except Exception as exc:
        raise BotError(_reason_from(exc))
    finally:
        shutil.rmtree(probe, ignore_errors=True)

    tmpdir, info, path, size = _download_once(url, fmt)
    if size > MAX_UPLOAD:
        shutil.rmtree(tmpdir, ignore_errors=True)
        tmpdir, info, path, size = _download_once(url, "worstvideo[ext=mp4]+worstaudio/worst")
        if size > MAX_UPLOAD:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise BotError(
                "الفيديو أكبر من 50 ميجا (%.0f ميجا)، وده حد تليجرام للبوتات"
                % (size / 1048576.0),
                _direct_link(info),
            )
    return {
        "tmpdir": tmpdir,
        "path": path,
        "size": size,
        "title": (info.get("title") or "فيديو").strip()[:200],
        "duration": int(info.get("duration") or 0),
        "width": int(info.get("width") or 0),
        "height": int(info.get("height") or 0),
        "webpage": info.get("webpage_url") or url,
        "direct": _direct_link(info),
    }


def host_of(url):
    try:
        return url.split("//", 1)[-1].split("/", 1)[0]
    except Exception:
        return "?"


def is_allowed(chat_id):
    cid = str(chat_id)
    with _pin_lock:
        if ALLOWED_CHATS:
            return cid in ALLOWED_CHATS
        if not _pinned:
            _pinned.add(cid)
            print("pinned first chat=%s" % cid, flush=True)
            return True
        return cid in _pinned


def fmt_dur(seconds):
    seconds = max(0, int(seconds or 0))
    if not seconds:
        return ""
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return ("%d:%02d:%02d" % (h, m, s)) if h else ("%d:%02d" % (m, s))


def tg(method, **params):
    try:
        return requests.post("%s/%s" % (API, method), json=params, timeout=30).json()
    except Exception:
        return {"ok": False}


def tg_upload(method, data, files):
    try:
        return requests.post("%s/%s" % (API, method), data=data, files=files,
                             timeout=600).json()
    except Exception as exc:
        return {"ok": False, "description": str(exc)}


def send_video(chat_id, res, caption):
    data = {"chat_id": str(chat_id), "caption": caption[:1024], "supports_streaming": "true"}
    if res.get("duration"):
        data["duration"] = str(res["duration"])
    if res.get("width"):
        data["width"] = str(res["width"])
    if res.get("height"):
        data["height"] = str(res["height"])
    with open(res["path"], "rb") as fh:
        r = tg_upload("sendVideo", data,
                      {"video": (os.path.basename(res["path"]), fh, "video/mp4")})
    if r.get("ok"):
        return True
    if "too large" in (r.get("description") or "").lower():
        return False
    with open(res["path"], "rb") as fh:
        r2 = tg_upload("sendDocument",
                       {"chat_id": str(chat_id), "caption": caption[:1024]},
                       {"document": (os.path.basename(res["path"]), fh, "video/mp4")})
    return bool(r2.get("ok"))


def handle_message(msg):
    chat_id = msg["chat"]["id"]
    text = msg.get("text") or msg.get("caption") or ""
    match = URL_RE.search(text)
    if not match:
        if text.strip().startswith(("/start", "/help")):
            tg("sendMessage", chat_id=chat_id, text=HELP_TEXT, disable_web_page_preview=True)
        else:
            tg("sendMessage", chat_id=chat_id,
               text="ابعتلي لينك الفيديو وأنا أرجعهولك ملف.", disable_web_page_preview=True)
        return

    if not is_allowed(chat_id):
        print("refused chat=%s (not on the allow-list)" % chat_id, flush=True)
        tg("sendMessage", chat_id=chat_id, text="البوت ده خاص بصاحبه بس.")
        return

    url = match.group(0).rstrip(").,،")
    print("incoming chat=%s host=%s" % (chat_id, host_of(url)), flush=True)
    tg("sendMessage", chat_id=chat_id, text="⏳ بجيب الفيديو...")
    try:
        res = download(url)
    except BotError as exc:
        print("download refused chat=%s: %s" % (chat_id, exc.reason), flush=True)
        body = "مقدرتش: %s" % exc.reason
        if exc.link:
            body += "\n%s" % exc.link
        tg("sendMessage", chat_id=chat_id, text=body)
        return
    except Exception:
        traceback.print_exc()
        tg("sendMessage", chat_id=chat_id, text="مقدرتش أحمّل الفيديو ده.")
        return

    dur = fmt_dur(res["duration"])
    caption = res["title"] + ("\n" + dur if dur else "")
    try:
        print("download ok chat=%s %.2fMB %sx%s %ds -> sending" % (
            chat_id, res["size"] / 1048576.0, res["width"], res["height"],
            res["duration"]), flush=True)
        if not send_video(chat_id, res, caption):
            print("upload too large chat=%s, sent link instead" % chat_id, flush=True)
            tg("sendMessage", chat_id=chat_id,
               text="الفيديو كبير على الرفع، ده اللينك المباشر:\n%s" % (res["direct"] or res["webpage"]))
    finally:
        shutil.rmtree(res["tmpdir"], ignore_errors=True)


def safe_handle(msg):
    try:
        handle_message(msg)
    except Exception:
        traceback.print_exc()


def self_test():
    """One download at startup, logged, so a broken image shows up in the logs."""
    started = time.time()
    try:
        res = download(SELFTEST_URL)
        print("selftest ok: %sx%s %ds %.2fMB in %.1fs" % (
            res["width"], res["height"], res["duration"],
            res["size"] / 1048576.0, time.time() - started), flush=True)
        shutil.rmtree(res["tmpdir"], ignore_errors=True)
    except BotError as exc:
        print("selftest failed: %s" % exc.reason, flush=True)
    except Exception as exc:
        print("selftest error: %r" % (exc,), flush=True)


def poll_loop():
    offset = None
    while True:
        try:
            r = requests.get(
                "%s/getUpdates" % API,
                params={"timeout": 25, "offset": offset, "allowed_updates": '["message"]'},
                timeout=45,
            ).json()
        except Exception:
            time.sleep(3)
            continue
        if not r.get("ok"):
            time.sleep(3)
            continue
        for upd in r.get("result", []):
            offset = upd["update_id"] + 1
            msg = upd.get("message") or upd.get("edited_message")
            if msg:
                threading.Thread(target=safe_handle, args=(msg,), daemon=True).start()


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self._reply(200, b"ok")

    def do_POST(self):
        # Telegram webhook: answer 200 at once, do the work in a thread.
        if not self.path.startswith("/webhook"):
            self._reply(404, b"no")
            return
        if WEBHOOK_SECRET and self.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
            self._reply(403, b"no")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            update = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._reply(400, b"bad")
            return
        msg = update.get("message") or update.get("edited_message")
        if msg:
            threading.Thread(target=safe_handle, args=(msg,), daemon=True).start()
        self._reply(200, b"ok")

    def _reply(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def set_webhook():
    """Point Telegram at this service. Never drop queued updates: on a free host the
    message that wakes the service is usually still queued when we boot."""
    url = "%s/webhook" % WEBHOOK_URL
    try:
        info = requests.get("%s/getWebhookInfo" % API, timeout=20).json()
        current = (info.get("result") or {}).get("url")
        if current == url and WEBHOOK_SECRET:
            print("webhook already correct: %s" % url, flush=True)
            return
    except Exception:
        pass
    payload = {"url": url, "allowed_updates": ["message"], "drop_pending_updates": False}
    if WEBHOOK_SECRET:
        payload["secret_token"] = WEBHOOK_SECRET
    try:
        r = requests.post("%s/setWebhook" % API, json=payload, timeout=30).json()
        print("setWebhook -> %s: %s" % (url, r), flush=True)
    except Exception as exc:
        print("setWebhook failed: %s" % (exc,), flush=True)


def main():
    if not TOKEN:
        raise SystemExit("BOT_TOKEN is not set")
    threading.Thread(
        target=lambda: ThreadingHTTPServer(("0.0.0.0", PORT), Health).serve_forever(),
        daemon=True,
    ).start()
    if SELFTEST:
        threading.Thread(target=self_test, daemon=True).start()
    if WEBHOOK_URL:
        set_webhook()
        print("bot running in webhook mode on :%d" % PORT, flush=True)
        while True:
            time.sleep(3600)
    print("bot running in polling mode, health on :%d" % PORT, flush=True)
    poll_loop()


if __name__ == "__main__":
    main()
