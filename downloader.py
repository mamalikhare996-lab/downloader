"""Download engine built on yt-dlp.

Two branches share one implementation:
  social  — Instagram, TikTok, Facebook, X/Twitter, YouTube, Pinterest, Reddit…
  adult   — Pornhub, XVideos, XHamster, RedTube, YouPorn, SpankBang, Eporner…

yt-dlp already ships extractors for all of them; what differs is the browser
headers, the cookie jar and the size/quality ceiling we allow.
"""
import os
import re
import shutil
import tempfile
import time
import uuid

import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SOCIAL_DOMAINS = (
    "instagram.com", "instagr.am", "tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "facebook.com", "fb.watch", "fb.com", "twitter.com", "x.com", "t.co",
    "youtube.com", "youtu.be", "pinterest.com", "pin.it", "reddit.com",
    "redd.it", "threads.net", "snapchat.com", "linkedin.com", "vimeo.com",
    "dailymotion.com", "tumblr.com", "vk.com", "ok.ru", "twitch.tv",
    "soundcloud.com", "spotify.com", "likee.video", "kwai.com", "douyin.com",
)

ADULT_DOMAINS = (
    "pornhub.com", "pornhub.org", "xvideos.com", "xnxx.com", "xhamster.com",
    "redtube.com", "youporn.com", "spankbang.com", "eporner.com",
    "txxx.com", "beeg.com", "tube8.com", "hqporner.com", "porntrex.com",
    "porn.com", "sexvid.xxx", "motherless.com", "thumbzilla.com",
    "pornone.com", "hdzog.com", "sunporno.com", "drtuber.com",
)

URL_RE = re.compile(r"https?://[^\s<>\"']+")


class DownloadError(Exception):
    pass


def find_url(text):
    """Pull the first http(s) link out of a message."""
    if not text:
        return None
    m = URL_RE.search(text.strip())
    return m.group(0).rstrip(").,;]") if m else None


def host_of(url):
    m = re.match(r"https?://([^/:]+)", url or "")
    return (m.group(1) if m else "").lower().lstrip("www.")


def classify(url):
    """'adult' | 'social' | 'unknown'"""
    h = host_of(url)
    for d in ADULT_DOMAINS:
        if h == d or h.endswith("." + d):
            return "adult"
    for d in SOCIAL_DOMAINS:
        if h == d or h.endswith("." + d):
            return "social"
    return "unknown"


# ------------------------------------------------------------------ options
def _base_opts(tmpdir, cookies_file=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 3,
        "no_check_certificate": True,
        "geo_bypass": True,
        "nocheckcertificate": True,
        "cachedir": False,
        "outtmpl": os.path.join(tmpdir, "%(id).40s.%(ext)s"),
        "restrictfilenames": True,
        "http_headers": {
            "User-Agent": UA,
            "Accept-Language": "en-US,en;q=0.9,fa;q=0.8",
        },
        "concurrent_fragment_downloads": 4,
        "buffersize": 1024 * 512,
    }
    if cookies_file and os.path.exists(cookies_file):
        opts["cookiefile"] = cookies_file
    return opts


_AGE_COOKIE = {"pornhub.com": {"age_verified": "1", "accessAgeDisclaimerPH": "1"},
               "xvideos.com": {"age_verified": "1"},
               "xhamster.com": {"age_verified": "1", "xFilters_age": "1"}}


IMPERSONATE = ImpersonateTarget.from_str("chrome")


def _adult_opts(tmpdir, cookies_file=None, max_mb=1900):
    opts = _base_opts(tmpdir, cookies_file)
    opts["age_limit"] = 99
    opts["impersonate"] = IMPERSONATE
    # CDNs answer 404 to a request without a Referer from the site itself
    opts["http_headers"]["Referer"] = "https://www.pornhub.com/"
    opts["format"] = (f"best[height<=720][filesize<{max_mb}M]/"
                      f"best[height<=1080][filesize<{max_mb}M]/"
                      f"best[filesize<{max_mb}M]/best[height<=480]")
    opts["merge_output_format"] = "mp4"
    return opts


def _social_opts(tmpdir, cookies_file=None):
    opts = _base_opts(tmpdir, cookies_file)
    # YouTube answers "sign in to confirm you're not a bot" to plain requests;
    # a proof-of-origin token from the local provider is what actually fixes it
    opts["impersonate"] = IMPERSONATE
    opts["extractor_args"] = {
        "youtubepot-bgutilhttp": {"base_url": ["http://pot:4416"]},
        "youtube": {"player_client": ["web", "android_vr", "tv"]},
    }
    opts["format"] = "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b"
    opts["merge_output_format"] = "mp4"
    return opts


# ------------------------------------------------------------------ probe
def probe(url, kind=None, cookies_file=None):
    """Metadata + entry list without downloading media."""
    tmp = tempfile.mkdtemp(prefix="probe-")
    try:
        opts = _adult_opts(tmp, cookies_file) if (kind or classify(url)) == "adult" \
            else _social_opts(tmp, cookies_file)
        opts = dict(opts)
        opts["skip_download"] = True
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if info is None:
            raise DownloadError("چیزی پیدا نشد")
        if "entries" in info:
            entries = [e for e in info["entries"] if e]
            if not entries:
                raise DownloadError("پستی پیدا نشد")
            info = dict(entries[0])
            info["_count"] = len(entries)
        return info
    except yt_dlp.utils.DownloadError as exc:
        raise DownloadError(_clean_err(str(exc)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _clean_err(msg):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    msg = re.sub(r"^ERROR:\s*", "", msg)
    low = msg.lower()
    if "rate-limit" in low or "rate limit" in low:
        return "اینستاگرام موقتاً محدودم کرده — چند دقیقه بعد یا با کوکی امتحان کن"
    if "login" in low or "cookies" in low or "sign in" in low or "private" in low:
        return "این پست خصوصی است یا نیاز به ورود دارد"
    if "unsupported url" in low or "no suitable" in low:
        return "این لینک پشتیبانی نمی‌شود"
    if "not available" in low or "removed" in low or "404" in low:
        return "پست حذف شده یا در دسترس نیست"
    if "geo" in low and "block" in low:
        return "در این منطقه مسدود است"
    if "timed out" in low or "timeout" in low:
        return "اتصال به سایت قطع شد، دوباره امتحان کن"
    if "requested format" in low:
        return "کیفیت مناسبی پیدا نشد"
    return msg.split("\n")[0][:200]


# ------------------------------------------------------------------ download
TELEGRAM_MAX = 1950 * 1024 * 1024   # local Bot API server accepts up to 2000 MB
ADULT_CAP = 1024 * 1024 * 1024      # 1 GB for adult videos


def download(url, kind="social", audio_only=False, cookies_file=None,
             on_progress=None, max_bytes=None, workdir=None):
    """Download one video (or its audio). Returns dict with path/info.

    kind="adult" has no size cap: it takes the best quality the site serves and
    is stored whole. Only the physical limit of Telegram's upload is respected.
    """
    workdir = workdir or tempfile.mkdtemp(prefix="dl-")
    os.makedirs(workdir, exist_ok=True)
    tag = uuid.uuid4().hex[:10]
    outtmpl = os.path.join(workdir, f"{tag}-%(id).40s.%(ext)s")

    def hook(d):
        if d.get("status") == "downloading" and on_progress:
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            on_progress(done, total)

    unlimited = kind == "adult" and not max_bytes
    cap = ADULT_CAP if unlimited else (max_bytes or TELEGRAM_MAX)
    mb = max(100, int(cap // (1024 * 1024)) - 50)
    opts = _adult_opts(workdir, cookies_file, max_mb=mb) if kind == "adult" \
        else _social_opts(workdir, cookies_file)
    if kind == "adult":
        host = host_of(url)
        root = host.split(".")[-2] + "." + host.split(".")[-1] if "." in host else host
        opts["http_headers"]["Referer"] = f"https://{host}/"
    opts["outtmpl"] = outtmpl
    opts["progress_hooks"] = [hook]
    if unlimited:
        # real adult videos run long and heavy: no format cap, no byte cap
        opts["format"] = "bestvideo*+bestaudio/best"
        opts["max_filesize"] = None
        opts["http_chunk_size"] = 10 * 1024 * 1024
    else:
        opts["max_filesize"] = cap

    if audio_only:
        # pulling the muxed stream and stripping audio is far more reliable than
        # the audio-only manifests several sites hand out (TikTok returns 10101)
        opts["format"] = ("best[height<=720][filesize<1000M]/best[filesize<1000M]/"
                          "bestaudio/best")
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    elif kind != "adult":
        # keep it inside Telegram's ceiling; 720p is plenty for phone playback
        opts["format"] = (f"bv*[height<=720][filesize<{mb}M]+ba[filesize<100M]/"
                          f"b[height<=720][filesize<{mb}M]/bv*+ba/b")

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as exc:
        raise DownloadError(_clean_err(str(exc)))

    if info is None:
        raise DownloadError("دانلود نشد")
    if "entries" in info:
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise DownloadError("پستی پیدا نشد")
        info = entries[0]

    path = None
    for key in ("filepath", "_filename"):
        if info.get(key) and os.path.exists(info[key]):
            path = info[key]
            break
    if not path:
        files = [os.path.join(workdir, f) for f in os.listdir(workdir)]
        files = [f for f in files if not f.endswith((".part", ".ytdl"))]
        files.sort(key=lambda f: os.path.getsize(f), reverse=True)
        path = files[0] if files else None
    if not path or not os.path.exists(path):
        raise DownloadError("فایل ساخته نشد")

    # ffmpeg postprocessing may rename the extension (mp3)
    if audio_only:
        cand = os.path.splitext(path)[0] + ".mp3"
        if os.path.exists(cand):
            path = cand

    size = os.path.getsize(path)
    if size > TELEGRAM_MAX:
        raise DownloadError(
            f"حجم فایل {size // (1024*1024)} مگابایت شد — بیشتر از سقف آپلود تلگرام "
            f"({TELEGRAM_MAX // (1024*1024)} مگابایت)")
    if max_bytes and size > max_bytes:
        raise DownloadError(f"حجم فایل {size // (1024*1024)} مگابایت است، بیش از حد مجاز")
    return {"path": path, "size": size, "info": info, "workdir": workdir}


def thumbnail(url, workdir=None):
    """Best-effort thumbnail URL for the result card."""
    try:
        info = probe(url)
        return info.get("thumbnail")
    except Exception:
        return None


def cleanup(workdir):
    shutil.rmtree(workdir, ignore_errors=True)
