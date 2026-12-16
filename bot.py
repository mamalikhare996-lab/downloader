"""Media Downloader bot — social networks + adult sites, with a full admin panel.

Flow: user sends a link (or picks a section and sends a link) → bot probes it,
shows a card with caption / owner / stats, then downloads video or audio.
"""
import html
import json
import logging
import os
import re
import threading
import time
import traceback
import uuid

import downloader
import store
from tg import Tg, TgError

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("dl")

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
OWNER_ID = int(os.environ.get("OWNER_ID") or 0)
COOKIES_FILE = os.environ.get("COOKIES_FILE") or ""
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB") or 1900)
TMP_DIR = os.environ.get("TMP_DIR", "data/tmp")

tg = Tg(BOT_TOKEN)
_me = {}
_state = {}      # uid -> {"step":..., ...}
_throttle = {}   # uid -> last request ts


# ------------------------------------------------------------------ ui bits
def kb(*rows):
    return {"inline_keyboard": [list(r) for r in rows]}


def btn(text, data=None, url=None, style=None):
    d = {"text": text}
    if data:
        d["callback_data"] = data
    if url:
        d["url"] = url
    if style:
        d["style"] = style
    return d


def _strip_style(markup):
    if not markup:
        return markup
    return {"inline_keyboard": [[{k: v for k, v in b.items() if k != "style"}
                                 for b in row] for row in markup.get("inline_keyboard", [])]}


def send(chat_id, text, markup=None, **extra):
    try:
        return tg.call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                       reply_markup=markup, disable_web_page_preview=True, **extra)
    except TgError as exc:
        if markup and "style" in json.dumps(markup):
            try:
                return tg.call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                               reply_markup=_strip_style(markup), disable_web_page_preview=True, **extra)
            except TgError:
                return None
        log.warning("send: %s", exc)


def edit(chat_id, message_id, text, markup=None):
    try:
        tg.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
    except TgError:
        if markup and "style" in json.dumps(markup):
            try:
                tg.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                        parse_mode="HTML", reply_markup=_strip_style(markup),
                        disable_web_page_preview=True)
            except TgError:
                pass


def answer(cb_id, text=None, alert=False):
    try:
        tg.call("answerCallbackQuery", callback_query_id=cb_id, text=text, show_alert=alert)
    except TgError:
        pass


def code(v):
    return f"<code>{v}</code>"


def esc(v):
    return html.escape(str(v or ""))


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def short(n):
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(n)


def is_owner(uid):
    return OWNER_ID == 0 or int(uid) == OWNER_ID


def bot_username():
    if not _me:
        try:
            _me.update(tg.call("getMe") or {})
        except TgError as exc:
            log.error("getMe: %s", exc)
    return _me.get("username") or ""


# ------------------------------------------------------------------ menus
def main_menu(uid):
    adult_on = store.setting("adult_enabled", "1") == "1"
    rows = [
        [btn("📥 دانلود از شبکه‌های اجتماعی", "sec:social", style="success")],
        [btn("🔞 دانلود از سایت‌های بزرگسال", "sec:adult", style="danger")] if adult_on else
        [btn("🔞 بخش بزرگسال بسته است", "sec:adult_off")],
        [btn("📊 وضعیت من", "me", style="primary"), btn("🕘 آخرین‌ها", "hist", style="primary")],
        [btn("ℹ️ راهنما", "help", style="primary"), btn("📮 پشتیبانی", "support", style="primary")],
    ]
    if is_owner(uid):
        rows.append([btn("🛠 پنل ادمین", "admin", style="primary")])
    return kb(*rows)


def back_menu(style="primary"):
    return kb([btn("⬅️ منوی اصلی", "menu", style=style)])


SOCIAL_HELP = (
    "🔗 <b>لینک را بفرست</b>\n\n"
    "پشتیبانی می‌شود:\n"
    "اینستاگرام · تیک‌تاک · فیسبوک · ایکس (توییتر) · یوتیوب · پینترست · "
    "ردیت · تردز · اسنپ‌چت · لینکدین · ویمیو · دیلی‌موشن · تامبلر · وی‌کی · "
    "اوکی · توییچ · ساندکلود\n\n"
    "بعد از فرستادن لینک، کارت اطلاعات پست را می‌بینی و خودت انتخاب می‌کنی: "
    "<b>ویدیو</b> یا <b>آهنگ</b>\n\n"
    "کپشن، نام صاحب پست و آمار پست هم همراه فایل برایت می‌آید."
)

ADULT_HELP = (
    "🔞 <b>بخش بزرگسال</b>\n\n"
    "لینک صفحهٔ ویدیو را بفرست. پشتیبانی می‌شود:\n"
    "Pornhub · XVideos · XNXX · XHamster · RedTube · YouPorn · "
    "SpankBang · Eporner · TXXX · Beeg · HQPorner · Porntrex · Motherless\n\n"
    "کیفیت تا ۷۲۰p برای پخش روان در تلگرام. اگر خواستی فقط صدا، از دکمهٔ آهنگ استفاده کن."
)


# ------------------------------------------------------------------ info card
def media_card(info, kind):
    """Caption for the preview: platform, owner, caption, stats."""
    title = (info.get("title") or "").strip()
    desc = (info.get("description") or "").strip()
    uploader = info.get("uploader") or info.get("channel") or info.get("uploader_id") or ""
    handle = info.get("uploader_id") or ""
    if handle and not str(handle).startswith("@"):
        handle = "@" + str(handle).lstrip("@")
    views = info.get("view_count")
    likes = info.get("like_count")
    comments = info.get("comment_count")
    dur = info.get("duration")
    ts = info.get("timestamp") or info.get("release_timestamp")
    extractor = (info.get("extractor_key") or info.get("extractor") or "").lower()

    lines = []
    if kind == "adult":
        lines.append("🔞 <b>ویدیو آماده است</b>")
    else:
        lines.append("✅ <b>پست پیدا شد</b>")
    site = {"instagram": "اینستاگرام", "tiktok": "تیک‌تاک", "facebook": "فیسبوک",
            "twitter": "ایکس", "youtube": "یوتیوب", "pinterest": "پینترست",
            "reddit": "ردیت", "threads": "تردز", "vimeo": "ویمیو",
            "dailymotion": "دیلی‌موشن", "soundcloud": "ساندکلود",
            "linkedin": "لینکدین", "tumblr": "تامبلر", "twitch": "توییچ",
            "pornhub": "Pornhub", "xvideos": "XVideos", "xhamster": "XHamster",
            "xnxx": "XNXX", "redtube": "RedTube", "youporn": "YouPorn",
            "spankbang": "SpankBang", "eporner": "Eporner"}.get(extractor, extractor.title())
    if site:
        lines.append(f"🌐 سایت: {esc(site)}")
    if uploader or handle:
        who = esc(uploader)
        if handle and handle.lower() not in who.lower():
            who = f"{who} ({esc(handle)})" if who else esc(handle)
        lines.append(f"👤 صاحب پست: {who}")
    if ts:
        try:
            lines.append("📅 " + time.strftime("%Y-%m-%d", time.gmtime(int(ts))))
        except Exception:
            pass
    if title and title.lower() not in ("video", "instagram", ""):
        lines.append(f"📝 {esc(title[:280])}")
    if desc and desc != title:
        lines.append(f"\n{esc(desc[:400])}")
    meta = []
    if views is not None:
        meta.append(f"👁 {short(views)}")
    if likes is not None:
        meta.append(f"❤️ {short(likes)}")
    if comments is not None:
        meta.append(f"💬 {short(comments)}")
    if dur:
        m, s = divmod(int(dur), 60)
        meta.append(f"⏱ {m}:{s:02d}")
    if meta:
        lines.append(" · ".join(meta))
    text = "\n".join(lines)
    return text[:1000]


def card_buttons(url, kind, info):
    rows = [
        [btn("🎬 دانلود ویدیو", "dl:v", style="success")],
    ]
    if (info.get("duration") or 0) > 0 or kind == "social":
        rows.append([btn("🎵 فقط آهنگ", "dl:a", style="primary")])
    rows.append([btn("❌ لغو", "menu", style="danger")])
    return kb(*rows)


# ------------------------------------------------------------------ preview
def show_preview(chat_id, uid, url, kind, message_id=None):
    store.touch_user(uid)
    try:
        info = downloader.probe(url, kind, COOKIES_FILE or None)
    except downloader.DownloadError as exc:
        txt = f"😕 {esc(exc)}\n\nلینک دیگری بفرست یا بخش را عوض کن"
        if message_id:
            edit(chat_id, message_id, txt, back_menu())
        else:
            send(chat_id, txt, back_menu())
        return
    except Exception:
        log.error(traceback.format_exc())
        send(chat_id, "😕 نتوانستم این لینک را باز کنم", back_menu())
        return

    _state.setdefault(uid, {}).update({"url": url, "kind": kind, "info": {
        k: info.get(k) for k in ("title", "description", "uploader", "uploader_id",
                                 "duration", "view_count", "like_count", "comment_count",
                                 "timestamp", "extractor_key", "thumbnail", "id")}})

    caption = media_card(info, kind)
    markup = card_buttons(url, kind, info)
    thumb = info.get("thumbnail")
    sent = None
    if thumb:
        try:
            sent = tg.call("sendPhoto", chat_id=chat_id, photo=thumb, caption=caption,
                           parse_mode="HTML", reply_markup=markup)
        except TgError:
            sent = None
    if not sent:
        sent = send(chat_id, caption, markup)
    if sent and message_id:
        try:
            tg.call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except TgError:
            pass


# ------------------------------------------------------------------ download
def do_download(chat_id, uid, message_id, audio=False):
    st = _state.get(uid) or {}
    url, kind = st.get("url"), st.get("kind", "social")
    if not url:
        edit(chat_id, message_id, "لینکی در صف نیست. یک لینک بفرست", back_menu())
        return
    if kind == "adult" and store.setting("adult_enabled", "1") != "1":
        edit(chat_id, message_id, "بخش بزرگسال بسته شده", back_menu())
        return

    now = time.time()
    if now - _throttle.get(uid, 0) < 3 and not is_owner(uid):
        answer(None, "کمی صبر کن", alert=False)
        return
    _throttle[uid] = now

    import shutil as _sh
    os.makedirs(TMP_DIR, exist_ok=True)
    free = _sh.disk_usage(TMP_DIR).free
    need = 1200 * 1024 * 1024 if kind == "adult" else 400 * 1024 * 1024
    if free < need:
        edit(chat_id, message_id,
             f"😕 جای خالی کافی نیست ({human(free)} آزاد). کمی بعد امتحان کن",
             back_menu("danger"))
        return

    edit(chat_id, message_id, "⏳ <b>شروع دانلود…</b>\n0%", None)
    # one folder per download: cleanup() must never touch the shared temp dir
    job_dir = os.path.join(TMP_DIR, uuid.uuid4().hex[:12])
    os.makedirs(job_dir, exist_ok=True)
    t0 = time.time()
    last = {"t": 0.0}

    def progress(done, total):
        if not total:
            return
        pct = min(100, int(done * 100 / total))
        if time.time() - last["t"] < 3.0 or pct == last.get("pct"):
            return
        last["t"] = time.time()
        last["pct"] = pct
        bar = "█" * (pct // 10) + "░" * (10 - pct // 10)
        speed = ""
        try:
            eta = (total - done) / max(1, done / max(1, time.time() - t0))
            if eta > 1:
                speed = f" · {int(eta//60)}:{int(eta%60):02d} مانده"
        except Exception:
            pass
        try:
            tg.call("editMessageText", chat_id=chat_id, message_id=message_id,
                    text=f"⬇️ <b>در حال دانلود</b>\n{code(bar)} {pct}%\n"
                         f"{human(done)} / {human(total)}{speed}",
                    parse_mode="HTML", disable_web_page_preview=True)
        except TgError:
            pass

    result = None
    try:
        result = downloader.download(url, kind=kind, audio_only=audio,
                                     cookies_file=COOKIES_FILE or None,
                                     on_progress=progress, workdir=job_dir)
    except downloader.DownloadError as exc:
        downloader.cleanup(job_dir)
        store.log_download(uid, kind, downloader.host_of(url), url, False, error=str(exc))
        edit(chat_id, message_id, f"😕 <b>دانلود نشد</b>\n\n{esc(exc)}", back_menu("danger"))
        return
    except Exception:
        log.error(traceback.format_exc())
        downloader.cleanup(job_dir)
        store.log_download(uid, kind, downloader.host_of(url), url, False, error="internal")
        edit(chat_id, message_id, "😕 خطای غیرمنتظره. دوباره امتحان کن", back_menu("danger"))
        return

    path, size, info = result["path"], result["size"], result["info"]
    took = time.time() - t0
    if kind != "adult" and size > MAX_UPLOAD_MB * 1024 * 1024:
        downloader.cleanup(result["workdir"])
        store.log_download(uid, kind, downloader.host_of(url), url, False, size, took, "too big")
        edit(chat_id, message_id,
             f"😕 فایل {human(size)} شد — از سقف {human(MAX_UPLOAD_MB*1024*1024)} بیشتر است",
             back_menu("danger"))
        return

    ext = os.path.splitext(path)[1].lower()
    is_audio = ext in (".mp3", ".m4a", ".opus", ".ogg")
    title = (info.get("title") or "فایل")[:120]
    uploader = info.get("uploader") or info.get("channel") or ""
    caption_bits = [f"<b>{esc(title)}</b>"]
    if uploader:
        caption_bits.append(f"👤 {esc(uploader)}")
    caption_bits.append(f"📦 {human(size)} · ⏱ {took:.0f}s")
    caption = "\n".join(caption_bits)[:1000]

    msg = None
    try:
        edit(chat_id, message_id,
             f"📤 <b>آپلود در تلگرام…</b>\n{human(size)} — ممکن است چند دقیقه طول بکشد", None)
    except Exception:
        pass
    try:
        name = re.sub(r"[^\w\-.]+", "_", title)[:60] + ext
        if is_audio:
            msg = tg.upload("sendAudio", {"audio": (name, path)},
                            chat_id=chat_id, caption=caption, parse_mode="HTML",
                            title=title[:60], performer=(uploader or "")[:60])
        elif ext in (".mp4", ".webm", ".mkv", ".mov"):
            msg = tg.upload("sendVideo", {"video": (name, path)},
                            chat_id=chat_id, caption=caption, parse_mode="HTML",
                            supports_streaming=True, duration=int(info.get("duration") or 0) or None,
                            width=info.get("width"), height=info.get("height"))
        else:
            msg = tg.upload("sendDocument", {"document": (name, path)},
                            chat_id=chat_id, caption=caption, parse_mode="HTML")
    except TgError as exc:
        log.warning("upload: %s", exc)
        store.log_download(uid, kind, downloader.host_of(url), url, False, size, took, str(exc))
        edit(chat_id, message_id, f"😕 آپلود نشد: {esc(str(exc))[:150]}", back_menu("danger"))
        downloader.cleanup(result["workdir"])
        return
    finally:
        downloader.cleanup(result["workdir"])

    store.log_download(uid, kind, downloader.host_of(url), url, True, size, took)
    _state.get(uid, {}).pop("url", None)
    try:
        tg.call("deleteMessage", chat_id=chat_id, message_id=message_id)
    except TgError:
        pass

    if kind == "adult" and store.setting("adult_vanish", "1") == "1":
        vanish_notice(chat_id, uid, url, msg)
        return

    send(chat_id, "✅ آماده شد. لینک بعدی را بفرست", kb(
        [btn("📥 بخش اجتماعی", "sec:social", style="success"),
         btn("🔞 بخش بزرگسال", "sec:adult", style="danger")],
        [btn("🏠 منو", "menu", style="primary")]))


# ------------------------------------------------------------------ self-destruct
def vanish_notice(chat_id, uid, url, sent_msg):
    """Adult files disappear from the chat after a short countdown."""
    delay = int(store.setting("adult_vanish_sec", "30") or 30)
    token = uuid.uuid4().hex[:16]
    store.add_retry(token, uid, url, "adult")

    note = send(chat_id,
                f"⚠️ <b>هشدار امنیتی</b>\n\n"
                f"این ویدیو تا <b>{delay} ثانیهٔ دیگر</b> از چت حذف می‌شود — به دلیل "
                f"مسائل امنیتی، ربات فایل‌های این بخش را نگه نمی‌دارد.\n\n"
                f"اگر بازش خواستی، همین حالا ذخیره‌اش کن. برای دانلود مجدد دکمهٔ زیر "
                f"را بزن.",
                kb([btn("🔄 دانلود مجدد", f"again:{token}", style="success")],
                   [btn("🗑 حذف فوری", f"again:del:{token}", style="danger")]))
    if not sent_msg or not note:
        return

    def worker():
        try:
            for left in range(delay - 5, 0, -5):
                time.sleep(5)
                edit(chat_id, note["message_id"],
                     f"⚠️ <b>هشدار امنیتی</b>\n\n"
                     f"تا <b>{left} ثانیه</b> دیگر حذف می‌شود. اگر می‌خواهی نگهش داری، "
                     f"همین حالا ذخیره کن.",
                     kb([btn("🔄 دانلود مجدد", f"again:{token}", style="success")],
                        [btn("🗑 حذف فوری", f"again:del:{token}", style="danger")]))
            time.sleep(min(5, delay))
            try:
                tg.call("deleteMessage", chat_id=chat_id, message_id=sent_msg["message_id"])
            except TgError:
                pass
            edit(chat_id, note["message_id"],
                 "🗑 ویدیو حذف شد.\n\nبرای دانلود مجدد دکمهٔ زیر را بزن — "
                 "فایل دوباره ساخته و باز هم حذف می‌شود.",
                 kb([btn("🔄 دانلود مجدد", f"again:{token}", style="success")],
                    [btn("🏠 منو", "menu", style="primary")]))
        except Exception:
            log.error(traceback.format_exc())

    threading.Thread(target=worker, daemon=True).start()


# ------------------------------------------------------------------ admin
def admin_menu(uid):
    on = store.setting("adult_enabled", "1") == "1"
    join_on = store.setting("force_join_on", "1") == "1"
    vanish = store.setting("adult_vanish", "1") == "1"
    maint = store.setting("maintenance", "0") == "1"
    return kb(
        [btn("📊 آمار کلی", "adm:stats", style="primary"),
         btn("👥 کاربران", "adm:users:0", style="primary")],
        [btn("⬇️ آخرین دانلودها", "adm:logs", style="primary"),
         btn("🔥 پرطرفدارها", "adm:top", style="primary")],
        [btn("🌐 بخش بزرگسال: " + ("روشن ✅" if on else "خاموش ⛔️"),
             "adm:tg:adult", style="success" if on else "danger")],
        [btn("🔧 حالت تعمیر: " + ("روشن" if maint else "خاموش"),
             "adm:tg:maint", style="danger" if maint else "success")],
        [btn("🔢 سقف روزانه", "adm:set:daily", style="primary"),
         btn("📮 پیام‌های پشتیبانی", "adm:reports", style="primary")],
        [btn("⏳ حذف خودکار بزرگسال: " + ("روشن ✅" if vanish else "خاموش ⛔️"),
             "adm:tg:vanish", style="success" if vanish else "danger")],
        [btn("🔒 عضویت اجباری: " + ("روشن ✅" if join_on else "خاموش ⛔️"),
             "adm:join", style="success" if join_on else "danger")],
        [btn("🍪 کوکی‌ها (اینستاگرام/یوتیوب)", "adm:cookies", style="primary")],
        [btn("📢 پیام همگانی", "adm:broadcast", style="danger")],
        [btn("⬅️ منو", "menu", style="primary")],
    )


def admin_stats_text():
    s = store.stats()
    return (
        "📊 <b>آمار ربات</b>\n\n"
        f"👥 کاربران: <b>{s['users']}</b>  (+{s['new_users']} در ۲۴ ساعت)\n"
        f"⬇️ دانلود موفق: <b>{s['ok']}</b> از {s['total']} تلاش\n"
        f"📅 امروز: <b>{s['today']}</b>\n"
        f"🌐 اجتماعی: {s['social']} · 🔞 بزرگسال: {s['adult']}\n"
        f"💾 حجم کل: <b>{human(s['bytes'])}</b>"
    )


def admin_logs_text():
    rows = store.recent_downloads(15)
    if not rows:
        return "هنوز دانلودی ثبت نشده"
    out = ["⬇️ <b>آخرین دانلودها</b>\n"]
    for r in rows:
        mark = "✅" if r["ok"] else "❌"
        who = f"<code>{r['uid']}</code>"
        line = (f"{mark} {who} · {esc(r['host'] or '-')} · {human(r['size'])}"
                f" · {time.strftime('%m-%d %H:%M', time.gmtime(r['ts']))}")
        if r["error"]:
            line += f"\n   ↳ {esc(r['error'][:80])}"
        out.append(line)
    return "\n".join(out)


def admin_top_text():
    hosts = store.top_hosts()
    users = store.top_users()
    out = ["🔥 <b>پرطرفدارها</b>\n", "<b>سایت‌ها:</b>"]
    out += [f"{i+1}. {esc(h['host'])} — {h['n']}" for i, h in enumerate(hosts)] or ["—"]
    out.append("\n<b>کاربران:</b>")
    for i, u in enumerate(users):
        name = u["username"] and f"@{u['username']}" or (u["first_name"] or str(u["uid"]))
        out.append(f"{i+1}. {esc(name)} — {u['downloads']}")
    return "\n".join(out) if users else "\n".join(out + ["—"])


def admin_users_text(page=0):
    rows = store.all_users(limit=10, offset=page * 10)
    total = store.count_users()
    if not rows:
        return "کاربری نیست", 0
    out = [f"👥 <b>کاربران</b> ({total})\n"]
    for u in rows:
        flags = []
        if u["banned"]:
            flags.append("⛔️")
        if u["is_premium"]:
            flags.append("⭐️")
        name = u["username"] and f"@{u['username']}" or (u["first_name"] or "-")
        out.append(f"<code>{u['uid']}</code> {esc(name)} · ⬇️{u['downloads']} {' '.join(flags)}")
    return "\n".join(out), len(rows)


def admin_user_menu(uid):
    return kb(
        [btn("⛔️ بن", f"adm:ban:{uid}", style="danger"),
         btn("✅ آنبن", f"adm:unban:{uid}", style="success")],
        [btn("⭐️ پرمیوم", f"adm:prem:{uid}", style="success"),
         btn("♻️ ریست دانلود", f"adm:reset:{uid}", style="primary")],
        [btn("⬅️ کاربران", "adm:users:0", style="primary")],
    )


def join_admin_text():
    on = store.setting("force_join_on", "1") == "1"
    items = join_list()
    out = ["🔒 <b>عضویت اجباری</b>",
           f"وضعیت: {'روشن ✅' if on else 'خاموش ⛔️'}", ""]
    if not items:
        out.append("کانالی اضافه نشده — کاربران بدون عضویت استفاده می‌کنند")
    else:
        out.append(f"کانال‌ها ({len(items)}):")
        for i, it in enumerate(items):
            out.append(f"{i+1}. {esc(it['title'])} — <code>{esc(it['chat'])}</code>")
        out.append("\n⚠️ ربات باید در هر کانال ادمین باشد")
    return "\n".join(out)


def join_admin_markup():
    on = store.setting("force_join_on", "1") == "1"
    rows = [[btn("➕ افزودن کانال", "adm:join:add", style="success")]]
    for i, it in enumerate(join_list()):
        rows.append([btn(f"🗑 {it['title'][:22]}", f"adm:join:del:{i}", style="danger")])
    rows.append([btn("🔛 روشن/خاموش", "adm:join:toggle",
                     style="danger" if on else "success")])
    rows.append([btn("⬅️ پنل", "admin", style="primary")])
    return kb(*rows)


def broadcast(uid, text):
    users = store.all_users(limit=100000)
    ok = fail = 0
    for u in users:
        try:
            tg.call("sendMessage", chat_id=u["uid"], text=text, parse_mode="HTML",
                    disable_web_page_preview=True)
            ok += 1
        except TgError:
            fail += 1
        time.sleep(0.05)
    send(uid, f"📢 ارسال شد: ✅{ok} · ❌{fail}", back_menu("success"))


# ------------------------------------------------------------------ force join
def join_list():
    """Channels stored as 'chat|link|title' per line."""
    raw = (store.setting("force_join") or "").strip()
    out = []
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            continue
        parts = (line.split("|") + ["", ""])[:3]
        out.append({"chat": parts[0].strip(), "link": parts[1].strip(),
                    "title": parts[2].strip() or parts[0].strip()})
    return out


def save_join(items):
    store.set_setting("force_join", "\n".join(
        f"{i['chat']}|{i['link']}|{i['title']}" for i in items))


def parse_channel(text):
    """Accept @name, -100123456789, or a t.me link."""
    text = (text or "").strip()
    m = re.search(r"(?:t\.me/|telegram\.me/)(\+?[\w-]+)", text)
    if m:
        slug = m.group(1)
        if slug.startswith("+"):
            return {"chat": text, "link": text, "title": "کانال"}
        return {"chat": "@" + slug, "link": "https://t.me/" + slug, "title": "@" + slug}
    if text.startswith("@"):
        return {"chat": text, "link": "https://t.me/" + text[1:], "title": text}
    if re.fullmatch(r"-?\d{6,}", text):
        return {"chat": text, "link": "", "title": text}
    return None


def missing_channels(uid):
    """Which required channels this user has not joined."""
    if is_owner(uid) or store.setting("force_join_on", "1") != "1":
        return []
    out = []
    for item in join_list():
        try:
            m = tg.call("getChatMember", chat_id=item["chat"], user_id=uid)
            if m.get("status") in ("left", "kicked"):
                out.append(item)
        except TgError:
            # bot is not admin there / channel gone: don't lock users out
            continue
    return out


def join_markup(missing):
    rows = []
    for item in missing:
        if item["link"]:
            rows.append([btn("📣 " + item["title"][:28], url=item["link"], style="primary")])
    rows.append([btn("✅ عضو شدم", "join:check", style="success")])
    return kb(*rows)


# ------------------------------------------------------------------ routing
def gate(uid):
    """Returns (text, markup) when the user may not use the bot."""
    if store.setting("maintenance", "0") == "1" and not is_owner(uid):
        return "🔧 ربات در حال به‌روزرسانی است. کمی بعد امتحان کن", None
    u = store.get_user(uid)
    if u and u["banned"]:
        return "⛔️ دسترسی شما بسته شده است", None
    missing = missing_channels(uid)
    if missing:
        names = "\n".join("• " + esc(i["title"]) for i in missing)
        return (f"🔒 <b>اول عضو این‌ها شو</b>\n\n{names}\n\n"
                "بعد دکمهٔ «✅ عضو شدم» را بزن"), join_markup(missing)
    return None


def daily_limit_left(uid):
    if is_owner(uid):
        return 10 ** 9
    limit = int(store.setting("free_daily_limit", "30"))
    u = store.get_user(uid) or {}
    if u.get("is_premium"):
        return 10 ** 9
    used = store.user_downloads_today(uid)
    return max(0, limit - used)


def handle_message(msg):
    uid = msg["from"]["id"]
    chat_id = msg["chat"]["id"]
    text = msg.get("text") or msg.get("caption") or ""

    store.touch_user(uid, msg["from"].get("username"), msg["from"].get("first_name"))
    st = _state.setdefault(uid, {})

    blocked = gate(uid)
    if blocked:
        text, markup = blocked
        send(chat_id, text, markup or back_menu("danger"))
        return

    step = st.get("step")
    if step == "await_file:cookies" and is_owner(uid):
        doc = msg.get("document")
        if not doc:
            send(chat_id, "فایل را به‌صورت document بفرست", back_menu("danger"))
            return
        st.pop("step", None)
        try:
            info = tg.get_file(doc["file_id"])
            blob = tg.download(info["file_path"])
            if not COOKIES_FILE:
                send(chat_id, "مسیر کوکی تنظیم نشده", back_menu("danger"))
                return
            os.makedirs(os.path.dirname(COOKIES_FILE) or ".", exist_ok=True)
            with open(COOKIES_FILE, "wb") as fh:
                fh.write(blob)
            n = blob.count(b"\n")
            send(chat_id, f"✅ کوکی ذخیره شد ({n} خط)", admin_menu(uid))
        except Exception as exc:
            log.warning("cookies: %s", exc)
            send(chat_id, "😕 ذخیره نشد", admin_menu(uid))
        return
    if step == "await_text:report":
        st.pop("step", None)
        store.add_report(uid, text[:2000])
        send(chat_id, "📮 پیامت رفت برای پشتیبانی. ممنون", back_menu("success"))
        return
    if step == "await_text:broadcast" and is_owner(uid):
        st.pop("step", None)
        send(chat_id, "📢 در حال ارسال…", None)
        broadcast(uid, text)
        return
    if step == "await_text:joinadd" and is_owner(uid):
        st.pop("step", None)
        item = parse_channel(text)
        if not item:
            send(chat_id, "😕 نفهمیدم. مثال: <code>@mychannel</code> یا لینک t.me",
                 back_menu("danger"))
            return
        items = join_list()
        if any(i["chat"].lower() == item["chat"].lower() for i in items):
            send(chat_id, "این کانال از قبل هست", join_admin_markup())
            return
        # verify the bot can actually see membership there
        warning = ""
        try:
            tg.call("getChatMember", chat_id=item["chat"], user_id=uid)
        except TgError as exc:
            warning = ("\n\n⚠️ نتوانستم عضویت را چک کنم — مطمئن شو ربات در آن کانال "
                       "ادمین است. تا آن موقع این کانال کاربران را قفل نمی‌کند")
        items.append(item)
        save_join(items)
        send(chat_id, f"✅ اضافه شد: {esc(item['title'])}{warning}", join_admin_markup())
        return
    if step == "await_text:daily" and is_owner(uid):
        st.pop("step", None)
        if text.isdigit():
            store.set_setting("free_daily_limit", text)
            send(chat_id, f"✅ سقف روزانه شد {text}", back_menu("success"))
        else:
            send(chat_id, "عدد بفرست", back_menu("danger"))
        return
    if step == "await_link:adult" and text:
        st.pop("step", None)
        url = downloader.find_url(text)
        if url:
            show_preview(chat_id, uid, url, "adult")
            return

    if text.startswith("/start"):
        send(chat_id,
             "👋 <b>ربات دانلود مدیا</b>\n\n"
             "لینک پست یا ویدیو را بفرست — من کپشن، صاحب پست و آمارش را نشانت می‌دهم "
             "و بعد خودت انتخاب می‌کنی ویدیو یا آهنگ.\n\n"
             "از منوی زیر بخش را انتخاب کن",
             main_menu(uid))
        return
    if text.startswith("/admin") and is_owner(uid):
        send(chat_id, "🛠 <b>پنل ادمین</b>", admin_menu(uid))
        return
    if text.startswith("/id"):
        send(chat_id, f"<code>{uid}</code>", None)
        return

    url = downloader.find_url(text)
    if url:
        left = daily_limit_left(uid)
        if left <= 0:
            send(chat_id, "⛔️ سقف دانلود امروزت تمام شد. فردا برگرد", back_menu("danger"))
            return
        kind = downloader.classify(url)
        if kind == "adult" and store.setting("adult_enabled", "1") != "1":
            send(chat_id, "🔞 بخش بزرگسال فعلاً بسته است", back_menu("danger"))
            return
        if kind == "unknown":
            send(chat_id, "😕 این سایت را نمی‌شناسم. لینک اینستاگرام، تیک‌تاک، یوتیوب… بفرست",
                 back_menu("danger"))
            return
        show_preview(chat_id, uid, url, kind)
        return

    send(chat_id, "یک لینک بفرست یا از منو انتخاب کن", main_menu(uid))


def handle_callback(cb):
    uid = cb["from"]["id"]
    data = cb.get("data") or ""
    chat_id = cb["message"]["chat"]["id"]
    mid = cb["message"]["message_id"]
    store.touch_user(uid, cb["from"].get("username"), cb["from"].get("first_name"))
    answer(cb["id"])

    if data == "join:check":
        missing = missing_channels(uid)
        if missing:
            edit(chat_id, mid, "🔒 هنوز عضو این‌ها نشدی:\n\n" +
                 "\n".join("• " + esc(i["title"]) for i in missing), join_markup(missing))
        else:
            edit(chat_id, mid, "✅ ممنون! حالا می‌توانی استفاده کنی", main_menu(uid))
        return
    if data == "menu":
        edit(chat_id, mid, "🏠 <b>منوی اصلی</b>", main_menu(uid))
        return
    if data == "help":
        edit(chat_id, mid, SOCIAL_HELP + "\n\n" + ADULT_HELP, back_menu())
        return
    if data == "sec:social":
        _state.setdefault(uid, {})["step"] = None
        edit(chat_id, mid, SOCIAL_HELP, back_menu("success"))
        return
    if data == "sec:adult":
        if store.setting("adult_enabled", "1") != "1":
            edit(chat_id, mid, "🔞 این بخش بسته است", back_menu("danger"))
            return
        edit(chat_id, mid, ADULT_HELP, back_menu("danger"))
        return
    if data == "sec:adult_off":
        edit(chat_id, mid, "🔞 بخش بزرگسال توسط مدیر بسته شده", back_menu("danger"))
        return
    if data == "me":
        u = store.get_user(uid) or {}
        left = daily_limit_left(uid)
        prem = "⭐️ پرمیوم" if u.get("is_premium") else "عادی"
        edit(chat_id, mid,
             f"📊 <b>وضعیت تو</b>\n\n"
             f"🆔 <code>{uid}</code>\n"
             f"👤 {esc(u.get('first_name') or '-')}\n"
             f"⬇️ مجموع دانلود: <b>{u.get('downloads', 0)}</b>\n"
             f"💾 حجم: {human(u.get('bytes_total', 0))}\n"
             f"📦 امروز مانده: <b>{'نامحدود' if left > 10**8 else left}</b>\n"
             f"🏅 {prem}",
             back_menu())
        return
    if data == "hist":
        rows = store.user_history(uid, 8)
        if not rows:
            edit(chat_id, mid, "هنوز چیزی دانلود نکردی", back_menu())
            return
        out = ["🕘 <b>آخرین دانلودهای تو</b>\n"]
        for r in rows:
            out.append(f"{'✅' if r['ok'] else '❌'} {esc(r['host'] or '-')} · {human(r['size'])}"
                       f" · {time.strftime('%m-%d %H:%M', time.gmtime(r['ts']))}")
        edit(chat_id, mid, "\n".join(out), back_menu())
        return
    if data == "support":
        _state.setdefault(uid, {})["step"] = "await_text:report"
        edit(chat_id, mid, "📮 پیامت را بنویس، مستقیم می‌رسد به مدیر", back_menu("danger"))
        return
    if data.startswith("again:del:"):
        token = data.split(":")[2]
        rec = store.get_retry(token)
        if not rec:
            edit(chat_id, mid, "این لینک منقضی شده", back_menu())
            return
        try:
            tg.call("deleteMessage", chat_id=chat_id, message_id=mid)
        except TgError:
            pass
        return
    if data.startswith("again:"):
        token = data.split(":", 1)[1]
        rec = store.get_retry(token)
        if not rec or rec["uid"] != uid:
            edit(chat_id, mid, "این لینک منقضی شده. لینک را دوباره بفرست", back_menu())
            return
        left = daily_limit_left(uid)
        if left <= 0:
            edit(chat_id, mid, "⛔️ سقف دانلود امروزت تمام شد", back_menu("danger"))
            return
        _state.setdefault(uid, {}).update({"url": rec["url"], "kind": rec["kind"] or "adult"})
        do_download(chat_id, uid, mid, audio=False)
        return
    if data in ("dl:v", "dl:a"):
        do_download(chat_id, uid, mid, audio=(data == "dl:a"))
        return

    # ---------------------------------------------------------- admin
    if not is_owner(uid):
        return
    if data == "admin":
        edit(chat_id, mid, "🛠 <b>پنل ادمین</b>", admin_menu(uid))
        return
    if data == "adm:stats":
        edit(chat_id, mid, admin_stats_text(), kb([btn("⬅️ پنل", "admin", style="primary")]))
        return
    if data == "adm:logs":
        edit(chat_id, mid, admin_logs_text(), kb([btn("⬅️ پنل", "admin", style="primary")]))
        return
    if data == "adm:top":
        edit(chat_id, mid, admin_top_text(), kb([btn("⬅️ پنل", "admin", style="primary")]))
        return
    if data.startswith("adm:users:"):
        page = int(data.split(":")[2])
        text, n = admin_users_text(page)
        rows = []
        nav = []
        if page > 0:
            nav.append(btn("⬅️", f"adm:users:{page-1}", style="primary"))
        if n == 10:
            nav.append(btn("➡️", f"adm:users:{page+1}", style="primary"))
        if nav:
            rows.append(nav)
        rows.append([btn("⬅️ پنل", "admin", style="primary")])
        edit(chat_id, mid, text, kb(*rows))
        return
    if data.startswith("adm:ban:") or data.startswith("adm:unban:"):
        target = int(data.split(":")[2])
        store.set_flag(target, "banned", data.startswith("adm:ban:"))
        edit(chat_id, mid, f"✅ کاربر <code>{target}</code> به‌روز شد", admin_user_menu(target))
        return
    if data.startswith("adm:prem:"):
        target = int(data.split(":")[2])
        u = store.get_user(target) or {}
        store.set_flag(target, "is_premium", not u.get("is_premium"))
        edit(chat_id, mid, f"⭐️ وضعیت پرمیوم <code>{target}</code> عوض شد", admin_user_menu(target))
        return
    if data.startswith("adm:reset:"):
        target = int(data.split(":")[2])
        import sqlite3
        with store.conn() as c:
            c.execute("UPDATE users SET downloads=0, bytes_total=0 WHERE uid=?", (target,))
        edit(chat_id, mid, f"♻️ آمار <code>{target}</code> صفر شد", admin_user_menu(target))
        return
    if data in ("adm:tg:adult", "adm:tg:maint", "adm:tg:vanish"):
        key = {"adult": "adult_enabled", "maint": "maintenance",
               "vanish": "adult_vanish"}[data.split(":")[2]]
        cur = store.setting(key, "0")
        store.set_setting(key, "0" if cur == "1" else "1")
        edit(chat_id, mid, "✅ ذخیره شد", admin_menu(uid))
        return
    if data == "adm:set:daily":
        _state.setdefault(uid, {})["step"] = "await_text:daily"
        edit(chat_id, mid, "🔢 سقف دانلود روزانه را به عدد بفرست", back_menu("danger"))
        return
    if data == "adm:join":
        edit(chat_id, mid, join_admin_text(), join_admin_markup())
        return
    if data == "adm:join:add":
        _state.setdefault(uid, {})["step"] = "await_text:joinadd"
        edit(chat_id, mid,
             "🔒 کانال را بفرست:\n\n"
             "<code>@mychannel</code> یا <code>https://t.me/mychannel</code>\n\n"
             "یا آیدی عددی <code>-1001234567890</code>\n\n"
             "⚠️ ربات باید در آن کانال <b>ادمین</b> باشد وگرنه نمی‌تواند عضویت را چک کند",
             back_menu("danger"))
        return
    if data.startswith("adm:join:del:"):
        idx = int(data.split(":")[3])
        items = join_list()
        if 0 <= idx < len(items):
            items.pop(idx)
            save_join(items)
        edit(chat_id, mid, join_admin_text(), join_admin_markup())
        return
    if data == "adm:join:toggle":
        cur = store.setting("force_join_on", "1")
        store.set_setting("force_join_on", "0" if cur == "1" else "1")
        edit(chat_id, mid, join_admin_text(), join_admin_markup())
        return
    if data == "adm:join:test":
        missing = missing_channels(uid)
        if not join_list():
            edit(chat_id, mid, "هنوز کانالی اضافه نکردی", join_admin_markup())
        elif missing:
            edit(chat_id, mid, "🔒 به‌عنوان کاربر تست:\n\n" + join_admin_text(),
                 join_admin_markup())
        else:
            edit(chat_id, mid, "✅ همهٔ کانال‌ها در دسترس‌اند (ادمین هستی، پس چک نمی‌شوی)",
                 join_admin_markup())
        return
    if data == "adm:cookies":
        _state.setdefault(uid, {})["step"] = "await_file:cookies"
        edit(chat_id, mid,
             "🍪 <b>کوکی‌ها</b>\n\n"
             "فایل <code>cookies.txt</code> را بفرست (با افزونهٔ Get cookies.txt LOCALLY "
             "از مرورگرت بگیر). اینستاگرام و یوتیوب بدون کوکی کار نمی‌کنند.\n\n"
             f"وضعیت فعلی: {'✅ ذخیره شده' if os.path.exists(COOKIES_FILE or '') else '⛔️ خالی'}",
             back_menu("danger"))
        return
    if data == "adm:delcookies":
        try:
            os.remove(COOKIES_FILE)
        except Exception:
            pass
        edit(chat_id, mid, "🍪 کوکی‌ها حذف شد", admin_menu(uid))
        return
    if data == "adm:broadcast":
        _state.setdefault(uid, {})["step"] = "await_text:broadcast"
        edit(chat_id, mid, "📢 متن پیام همگانی را بفرست", back_menu("danger"))
        return
    if data == "adm:reports":
        rows = store.unseen_reports()
        if not rows:
            edit(chat_id, mid, "پیام جدیدی نیست", kb([btn("⬅️ پنل", "admin", style="primary")]))
            return
        out = ["📮 <b>پیام‌های پشتیبانی</b>\n"]
        for r in rows[:10]:
            out.append(f"<code>{r['uid']}</code>: {esc(r['text'][:300])}")
        store.mark_reports_seen()
        edit(chat_id, mid, "\n\n".join(out), kb([btn("⬅️ پنل", "admin", style="primary")]))
        return


# ------------------------------------------------------------------ janitor
JANITOR_EVERY = 900          # seconds between sweeps
STALE_AFTER = 45 * 60        # a temp file older than this is abandoned


def sweep_tmp(force=False):
    """Delete abandoned downloads and half-written .part files."""
    import shutil as _sh
    now = time.time()
    freed = 0
    if not os.path.isdir(TMP_DIR):
        return 0
    for root, _dirs, files in os.walk(TMP_DIR):
        for f in files:
            path = os.path.join(root, f)
            try:
                age = now - os.path.getmtime(path)
                if force or age > STALE_AFTER:
                    freed += os.path.getsize(path)
                    os.remove(path)
            except OSError:
                pass
    if freed > 1024 * 1024:
        log.info("janitor freed %s", human(freed))
    return freed


def janitor_loop():
    """Runs beside polling; keeps the container healthy without a supervisor."""
    while True:
        try:
            time.sleep(JANITOR_EVERY)
            sweep_tmp()
            import shutil as _sh
            free = _sh.disk_usage(TMP_DIR or ".").free
            if free < 700 * 1024 * 1024:
                log.warning("low disk: %s free", human(free))
                sweep_tmp(force=True)
                if OWNER_ID:
                    try:
                        tg.call("sendMessage", chat_id=OWNER_ID,
                                text=f"⚠️ فضای دیسک کم شد: {human(free)} آزاد.\n"
                                     "فایل‌های موقت پاک شدند. اگر باز تکرار شد خبرم کن",
                                parse_mode="HTML")
                    except TgError:
                        pass
        except Exception:
            log.error(traceback.format_exc())
            time.sleep(60)


# ------------------------------------------------------------------ loop
def poll():
    offset = 0
    bad = 0
    while True:
        try:
            updates = tg.call("getUpdates", offset=offset, timeout=50,
                              allowed_updates=json.dumps(["message", "callback_query"]))
            bad = 0
        except TgError as exc:
            bad += 1
            log.warning("getUpdates: %s (try %s)", exc, bad)
            time.sleep(min(30, 2 * bad))
            continue
        except Exception:
            log.error(traceback.format_exc())
            time.sleep(5)
            continue

        for up in updates or []:
            offset = up["update_id"] + 1
            try:
                if "message" in up:
                    handle_message(up["message"])
                elif "callback_query" in up:
                    handle_callback(up["callback_query"])
            except Exception:
                log.error(traceback.format_exc())
                try:
                    dst = up.get("message", {}).get("chat", {}).get("id") or \
                        up.get("callback_query", {}).get("message", {}).get("chat", {}).get("id")
                    if dst:
                        send(dst, "خطای موقت، دوباره امتحان کن", None)
                except Exception:
                    pass


def main():
    store.init()
    os.makedirs(TMP_DIR, exist_ok=True)
    me = tg.call("getMe")
    log.info("bot @%s (id %s) ready", me.get("username"), me.get("id"))
    _me.update(me)
    sweep_tmp(force=True)
    import threading
    threading.Thread(target=janitor_loop, daemon=True).start()
    log.info("janitor started")
    try:
        tg.call("setMyCommands", commands=json.dumps([
            {"command": "start", "description": "شروع"},
            {"command": "id", "description": "آیدی من"},
        ]))
    except TgError:
        pass
    poll()


if __name__ == "__main__":
    main()
