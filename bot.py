import asyncio
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import aiosqlite
import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "").lower().lstrip("@")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
DB_PATH = os.getenv("DB_PATH", "data/bot.sqlite3")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
INVITE_WINDOW_SECONDS = int(os.getenv("INVITE_WINDOW_SECONDS", "60"))
INVITE_LIMIT = int(os.getenv("INVITE_LIMIT", "8"))

bot = Bot(TOKEN)
dp = Dispatcher()
URL_RE = re.compile(r"(?i)(https?://|www\.|t\.me/|telegram\.me/)[^\s]+")
MENTION_RE = re.compile(r"(?<!\w)@[A-Za-z][A-Za-z0-9_]{3,}")


def now() -> int:
    return int(time.time())


def is_admin(user_id: int | None) -> bool:
    return user_id in ADMIN_IDS if user_id is not None else False


def admin_keyboard(action: str, item_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="تأكيد", callback_data=f"{action}:yes:{item_id}"), InlineKeyboardButton(text="رفض / تراجع", callback_data=f"{action}:no:{item_id}")]])


async def db() -> aiosqlite.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = await aiosqlite.connect(DB_PATH)
    conn.row_factory = aiosqlite.Row
    return conn


async def init_db() -> None:
    async with await db() as c:
        await c.executescript("""
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, message_id INTEGER, text TEXT, status TEXT DEFAULT 'pending', created_at INTEGER);
        CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, message_id INTEGER, reporter_id INTEGER, target_id INTEGER, reason TEXT, status TEXT DEFAULT 'open', created_at INTEGER);
        CREATE TABLE IF NOT EXISTS sanctions (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, action TEXT, status TEXT DEFAULT 'pending', created_at INTEGER);
        CREATE TABLE IF NOT EXISTS scheduled_deletes (chat_id INTEGER, message_id INTEGER, expires_at INTEGER, PRIMARY KEY(chat_id,message_id));
        CREATE TABLE IF NOT EXISTS messages (chat_id INTEGER, message_id INTEGER, user_id INTEGER, created_at INTEGER, PRIMARY KEY(chat_id,message_id));
        CREATE TABLE IF NOT EXISTS joins (user_id INTEGER, joined_at INTEGER);
        CREATE TABLE IF NOT EXISTS allowed_domains (domain TEXT PRIMARY KEY);
        """)


async def setting(key: str, default: str = "") -> str:
    async with await db() as c:
        cur = await c.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = await cur.fetchone()
        return row["value"] if row else default


async def set_setting(key: str, value: str) -> None:
    async with await db() as c:
        await c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


async def tell_admins(text: str, reply_markup=None) -> None:
    for uid in ADMIN_IDS:
        try:
            await bot.send_message(uid, text, reply_markup=reply_markup)
        except Exception:
            pass


async def allowed_link(text: str) -> bool:
    domains = set()
    async with await db() as c:
        async for row in await c.execute("SELECT domain FROM allowed_domains"):
            domains.add(row["domain"].lower())
    if CHANNEL_USERNAME:
        domains.add("t.me")
    for raw in URL_RE.findall(text):
        # Regex capture is the scheme prefix; obtain full URL separately below.
        pass
    for url in re.findall(r"(?i)(?:https?://|www\.|t\.me/|telegram\.me/)[^\s]+", text):
        parsed = urlparse(url if "://" in url else "https://" + url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        path = parsed.path.strip("/").lower()
        if host in domains or any(host.endswith("." + d) for d in domains):
            if host == "t.me" and CHANNEL_USERNAME and path.split("/")[0] == CHANNEL_USERNAME:
                continue
            continue
        return False
    for mention in MENTION_RE.findall(text):
        if CHANNEL_USERNAME and mention.lower() == "@" + CHANNEL_USERNAME:
            continue
        return False
    return True


async def gemini_review(image_bytes: bytes, mime: str) -> tuple[bool, str]:
    if not GEMINI_API_KEY:
        return False, "Gemini غير مضبوط؛ لم يتم الفحص"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    prompt = "قيّم الصورة فقط لمخاطر أمن القناة: احتيال/تصيد واضح، تعليمات أو صورة تلغيم برمجي، أو محتوى ضار يستهدف الأعضاء. لا تستنتج هوية أو نية صاحبها. أعد JSON فقط بالشكل {\"risk\":\"low|review|high\",\"reason\":\"سبب عربي قصير\"}. لا تتخذ أي إجراء عقابي."
    payload = {"contents": [{"parts": [{"text": prompt}, {"inline_data": {"mime_type": mime, "data": __import__("base64").b64encode(image_bytes).decode()}}]}], "generationConfig": {"responseMimeType": "application/json"}}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, timeout=35) as response:
                response.raise_for_status()
                data = await response.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        result = json.loads(text)
        return result.get("risk") == "high", str(result.get("reason", "مراجعة مطلوبة"))
    except Exception as exc:
        return False, f"تعذر فحص Gemini: {type(exc).__name__}"


async def track(message: Message) -> None:
    if message.from_user:
        async with await db() as c:
            await c.execute("INSERT OR REPLACE INTO messages VALUES(?,?,?,?)", (message.chat.id, message.message_id, message.from_user.id, now()))
            await c.execute("DELETE FROM messages WHERE created_at < ?", (now() - 48 * 3600,))


async def scheduled_cleanup() -> None:
    while True:
        try:
            async with await db() as c:
                cur = await c.execute("SELECT chat_id,message_id FROM scheduled_deletes WHERE expires_at<=?", (now(),))
                rows = await cur.fetchall()
                for row in rows:
                    try:
                        await bot.delete_message(row["chat_id"], row["message_id"])
                    except Exception:
                        pass
                    await c.execute("DELETE FROM scheduled_deletes WHERE chat_id=? AND message_id=?", (row["chat_id"], row["message_id"]))
        except Exception:
            pass
        await asyncio.sleep(20)


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer("بوت حماية القناة يعمل. أضفني مشرفاً للقناة/المجموعة مع صلاحية حذف الرسائل وحظر الأعضاء، واضبط ADMIN_IDS في .env.")


@dp.message(Command("draft"))
async def draft(message: Message):
    if not message.from_user or message.chat.type != "private":
        await message.answer("أرسل المسودة للبوت في الخاص باستخدام /draft، أو أرسل /draft كردّ على الرسالة المراد مراجعتها.")
        return
    source = message.reply_to_message
    if source:
        source_id = source.message_id
        text = source.caption or source.text or "(وسائط)"
    else:
        source_id = message.message_id
        text = message.text.partition(" ")[2].strip()
        if not text:
            await message.answer("اكتب النص بعد /draft أو أرسل الأمر كردّ على رسالة.")
            return
    async with await db() as c:
        cur = await c.execute("INSERT INTO drafts(chat_id,message_id,text,created_at) VALUES(?,?,?,?)", (message.chat.id, source_id, text, now()))
        draft_id = cur.lastrowid
    await message.answer("استلمت المسودة وأرسلتها للمراجعة.")
    await tell_admins(f"📝 مسودة #{draft_id} للمراجعة\n{text[:3500]}", admin_keyboard("draft", draft_id))


@dp.callback_query(F.data.startswith("draft:"))
async def draft_callback(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("غير مصرح", show_alert=True); return
    _, choice, raw_id = call.data.split(":")
    draft_id = int(raw_id)
    async with await db() as c:
        cur = await c.execute("SELECT * FROM drafts WHERE id=? AND status='pending'", (draft_id,)); row = await cur.fetchone()
        if not row:
            await call.answer("تمت معالجة المسودة مسبقاً", show_alert=True); return
        if choice == "yes":
            try:
                if row["message_id"]:
                    await bot.copy_message(CHANNEL_ID, row["chat_id"], row["message_id"])
                else:
                    await bot.send_message(CHANNEL_ID, row["text"])
                status = "approved"
            except Exception as exc:
                await call.answer(f"تعذر النشر: {type(exc).__name__}", show_alert=True); return
        else:
            status = "rejected"
        await c.execute("UPDATE drafts SET status=? WHERE id=?", (status, draft_id))
    await call.message.edit_reply_markup(reply_markup=None)
    await call.answer("نُشرت المسودة" if choice == "yes" else "رُفضت المسودة")


@dp.message(Command("links"))
async def links(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None): return
    arg = (message.text or "").split(maxsplit=1)
    if len(arg) < 2 or arg[1] not in {"on", "off"}:
        await message.reply("الاستخدام: /links on أو /links off"); return
    await set_setting("links", "on" if arg[1] == "on" else "off")
    await message.reply("تم تحديث منع الروابط.")


@dp.message(Command("allowdomain"))
async def allowdomain(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None): return
    args = (message.text or "").split()
    if len(args) != 2 or "." not in args[1]:
        await message.reply("الاستخدام: /allowdomain example.com"); return
    domain = args[1].lower().removeprefix("https://").removeprefix("http://").split("/")[0]
    async with await db() as c: await c.execute("INSERT OR IGNORE INTO allowed_domains VALUES(?)", (domain,))
    await message.reply(f"أُضيف {domain} للقائمة المسموحة.")


@dp.message(Command("cleardomains"))
async def cleardomains(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None): return
    async with await db() as c: await c.execute("DELETE FROM allowed_domains")
    await message.reply("تم مسح قائمة النطاقات المسموحة.")


@dp.message(Command("autodelete"))
async def autodelete(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None): return
    args = (message.text or "").split()
    if len(args) != 2 or (args[1] != "off" and (not args[1].isdigit() or int(args[1]) < 1)):
        await message.reply("الاستخدام: /autodelete 60 أو /autodelete off (الدقائق)"); return
    await set_setting("autodelete_minutes", "0" if args[1] == "off" else args[1])
    await message.reply("تم تعطيل مسح التالي." if args[1] == "off" else f"ستمَسح الرسائل الجديدة بعد {args[1]} دقيقة.")


@dp.message(Command("report"))
async def report(message: Message):
    if not message.reply_to_message:
        await message.reply("استخدم /report كردّ على الرسالة المراد الإبلاغ عنها."); return
    target = message.reply_to_message.from_user
    reason = (message.text or "بلاغ").partition(" ")[2] or "بلاغ بدون تفاصيل"
    async with await db() as c:
        cur = await c.execute("INSERT INTO reports(chat_id,message_id,reporter_id,target_id,reason,created_at) VALUES(?,?,?,?,?,?)", (message.chat.id, message.reply_to_message.message_id, message.from_user.id, target.id if target else None, reason, now()))
        rid = cur.lastrowid
    await message.reply("وصل البلاغ للمراجعة.")
    await tell_admins(f"🚩 بلاغ #{rid} من {message.from_user.id}\nالهدف: {target.id if target else 'غير معروف'}\nالسبب: {reason}", admin_keyboard("report", rid))


@dp.callback_query(F.data.startswith("report:"))
async def report_callback(call: CallbackQuery):
    if not is_admin(call.from_user.id): await call.answer("غير مصرح", show_alert=True); return
    _, choice, raw_id = call.data.split(":"); rid = int(raw_id)
    async with await db() as c:
        await c.execute("UPDATE reports SET status=? WHERE id=? AND status='open'", ("reviewed" if choice == "yes" else "dismissed", rid))
    await call.message.edit_reply_markup(reply_markup=None); await call.answer("تم تحديث البلاغ.")


@dp.message(Command("ban"))
async def ban(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None): return
    target = message.reply_to_message.from_user if message.reply_to_message else None
    args = (message.text or "").split()
    uid = target.id if target else (int(args[1]) if len(args) > 1 and args[1].isdigit() else None)
    if not uid:
        await message.reply("استخدم /ban بالرد على رسالة العضو أو /ban USER_ID"); return
    async with await db() as c:
        cur = await c.execute("INSERT INTO sanctions(user_id,action,created_at) VALUES(?,?,?)", (uid, "ban", now())); sid = cur.lastrowid
    await message.reply(f"تأكيد حظر المستخدم {uid}?", reply_markup=admin_keyboard("sanction", sid))


@dp.callback_query(F.data.startswith("sanction:"))
async def sanction_callback(call: CallbackQuery):
    if not is_admin(call.from_user.id): await call.answer("غير مصرح", show_alert=True); return
    _, choice, raw_id = call.data.split(":"); sid = int(raw_id)
    async with await db() as c:
        cur = await c.execute("SELECT * FROM sanctions WHERE id=? AND status='pending'", (sid,)); row = await cur.fetchone()
        if not row: await call.answer("تمت المعالجة مسبقاً", show_alert=True); return
        if choice == "yes":
            try: await bot.ban_chat_member(CHANNEL_ID, row["user_id"])
            except Exception as exc: await call.answer(f"فشل الحظر: {type(exc).__name__}", show_alert=True); return
            await c.execute("UPDATE sanctions SET status='applied' WHERE id=?", (sid,))
            cur = await c.execute("SELECT chat_id,message_id FROM messages WHERE user_id=? AND chat_id=? AND created_at>?", (row["user_id"], CHANNEL_ID, now()-48*3600)); messages = await cur.fetchall()
            for m in messages:
                try: await bot.delete_message(m["chat_id"], m["message_id"])
                except Exception: pass
            await c.execute("DELETE FROM messages WHERE user_id=?", (row["user_id"],))
        else: await c.execute("UPDATE sanctions SET status='cancelled' WHERE id=?", (sid,))
    await call.message.edit_reply_markup(reply_markup=None); await call.answer("تم تنفيذ الحظر" if choice == "yes" else "تم التراجع")


@dp.message(Command("undo"))
async def undo(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None): return
    args = (message.text or "").split()
    if len(args) != 2 or not args[1].isdigit(): await message.reply("الاستخدام: /undo USER_ID"); return
    await bot.unban_chat_member(CHANNEL_ID, int(args[1]), only_if_banned=True)
    async with await db() as c: await c.execute("UPDATE sanctions SET status='reverted' WHERE user_id=? AND status='applied'", (int(args[1]),))
    await message.reply("تم التراجع عن الحظر.")


@dp.message(Command("punishments"))
async def punishments(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None): return
    async with await db() as c:
        cur = await c.execute("SELECT user_id,action,status,created_at FROM sanctions ORDER BY id DESC LIMIT 20"); rows = await cur.fetchall()
    await message.answer("سجل العقوبات:\n" + ("\n".join(f"{r['user_id']} — {r['action']} — {r['status']} — {datetime.fromtimestamp(r['created_at'], timezone.utc).isoformat()}" for r in rows) or "لا توجد عقوبات."))


async def inspect(message: Message):
    if message.chat.id != CHANNEL_ID and message.chat.type not in {"group", "supergroup"}: return
    await track(message)
    text = " ".join(filter(None, [message.text, message.caption]))
    if await setting("links", "off") == "on" and text and not await allowed_link(text):
        try: await message.delete()
        except Exception: pass
        await tell_admins(f"حُذفت رسالة تحتوي رابطاً/منشن غير مسموح في {message.chat.id}.")
        return
    minutes = int(await setting("autodelete_minutes", "0") or 0)
    if minutes > 0:
        async with await db() as c:
            await c.execute("INSERT OR REPLACE INTO scheduled_deletes VALUES(?,?,?)", (message.chat.id, message.message_id, now()+minutes*60))
    if message.photo and GEMINI_API_KEY:
        try:
            photo = message.photo[-1]
            file = await bot.get_file(photo.file_id)
            from io import BytesIO
            buf = BytesIO(); await bot.download_file(file.file_path, buf)
            risky, reason = await gemini_review(buf.getvalue(), "image/jpeg")
            if risky:
                await message.delete()
                await tell_admins(f"⚠️ Gemini صنّف صورة عالية الخطورة (تقييم آلي غير قطعي). {reason}\nالمستخدم: {message.from_user.id if message.from_user else 'غير معروف'}")
        except Exception:
            pass


@dp.message()
async def on_message(message: Message):
    if message.from_user and message.from_user.is_bot: return
    await inspect(message)


@dp.channel_post()
async def on_channel_post(message: Message):
    # Telegram channel posts generally do not identify which human editor published them.
    await inspect(message)


@dp.chat_member()
async def on_join(update):
    member = update.new_chat_member
    if update.chat.id != CHANNEL_ID or member.status not in {"member", "restricted"}: return
    user = member.user
    async with await db() as c:
        await c.execute("INSERT INTO joins VALUES(?,?)", (user.id, now()))
        await c.execute("DELETE FROM joins WHERE joined_at<?", (now()-INVITE_WINDOW_SECONDS,))
        cur = await c.execute("SELECT COUNT(*) AS n FROM joins"); count = (await cur.fetchone())["n"]
    if count >= INVITE_LIMIT:
        try: await bot.ban_chat_member(CHANNEL_ID, user.id)
        except Exception: pass
        await tell_admins(f"تم رصد موجة انضمام ({count} خلال {INVITE_WINDOW_SECONDS} ثانية). محاولة حظر {user.id}; راجع صلاحيات البوت.")
    elif user.is_bot:
        try: await bot.ban_chat_member(CHANNEL_ID, user.id)
        except Exception: pass
        await tell_admins(f"رُصد حساب بوت منضم: {user.id}.")


async def main():
    await init_db()
    asyncio.create_task(scheduled_cleanup())
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
