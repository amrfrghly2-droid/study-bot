import asyncio
import logging
import os
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Lock, Thread
from zoneinfo import ZoneInfo

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

CAIRO_TZ = ZoneInfo("Africa/Cairo")

TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
if not TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required.")

CHAT_ID = int((os.getenv("TARGET_CHAT_ID") or os.getenv("CHAT_ID") or "-1003936235079").strip())

SUPABASE_URL = (os.getenv("SUPABASE_URL") or "https://sobjcurjjwgmpthzfvhn.supabase.co").strip()
if SUPABASE_URL.endswith("/rest/v1"):
    SUPABASE_URL = SUPABASE_URL[: -len("/rest/v1")]
elif SUPABASE_URL.endswith("/rest/v1/"):
    SUPABASE_URL = SUPABASE_URL[: -len("/rest/v1/")]
SUPABASE_URL = SUPABASE_URL.rstrip("/")

SUPABASE_KEY = (os.getenv("SUPABASE_KEY") or "").strip()
SESSION_POINTS = int((os.getenv("SESSION_POINTS") or "10").strip())
ADMIN_USER_IDS = {
    int(x.strip())
    for x in (os.getenv("ADMIN_USER_IDS") or "").split(",")
    if x.strip().isdigit()
}


def build_sb_headers() -> dict:
    headers = {
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=representation",
    }
    if SUPABASE_KEY:
        headers["apikey"] = SUPABASE_KEY
        # مفاتيح sb_secret_ تعمل كـ apikey وBearer في REST API؛ نضعها في كليهما بأمان
        headers["Authorization"] = f"Bearer {SUPABASE_KEY}"
    return headers


SB_HEADERS = build_sb_headers()

state_lock = Lock()
active_session_id: str | None = None


class SimpleHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK - 24h Study Camp Bot is running on Cairo time.")

    def log_message(self, format, *args):
        return


def run_web_server():
    port = int((os.getenv("PORT") or "10000").strip())
    httpd = HTTPServer(("", port), SimpleHandler)
    httpd.serve_forever()


Thread(target=run_web_server, daemon=True).start()


def now_cairo() -> datetime:
    return datetime.now(CAIRO_TZ)


def sb_enabled() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY)


def sb_req(method: str, path: str, *, params=None, json=None):
    if not sb_enabled():
        logger.warning("Supabase is disabled: missing SUPABASE_URL or SUPABASE_KEY.")
        return None
    url = f"{SUPABASE_URL}/rest/v1/{path.lstrip('/')}"
    resp = requests.request(
        method=method,
        url=url,
        headers=SB_HEADERS,
        params=params,
        json=json,
        timeout=20,
    )
    if not resp.ok:
        logger.error("Supabase %s %s -> %s: %s", method, url, resp.status_code, resp.text[:400])
    resp.raise_for_status()
    return resp.json() if resp.text else None


def db_open_session(session_id: str, hours: int = 3):
    if not sb_enabled():
        return
    start_dt = now_cairo()
    end_dt = start_dt + timedelta(hours=hours)
    sb_req(
        "POST",
        "sessions",
        params={"on_conflict": "session_id"},
        json={
            "session_id": session_id,
            "started_at": start_dt.isoformat(),
            "ends_at": end_dt.isoformat(),
            "status": "open",
        },
    )


def db_get_open_session():
    if not sb_enabled():
        return None
    rows = sb_req(
        "GET",
        "sessions",
        params={"status": "eq.open", "order": "started_at.desc", "limit": "1"},
    )
    return rows[0] if rows else None


def db_get_user_task(session_id: str, user_id: int) -> str | None:
    if not sb_enabled():
        return None
    rows = sb_req(
        "GET",
        "session_participants",
        params={
            "session_id": f"eq.{session_id}",
            "user_id": f"eq.{user_id}",
            "select": "task_text",
            "limit": "1",
        },
    )
    return rows[0]["task_text"] if rows else None


def db_get_user_points(user_id: int) -> int:
    if not sb_enabled():
        return 0
    rows = sb_req(
        "GET",
        "users",
        params={"user_id": f"eq.{user_id}", "select": "points", "limit": "1"},
    )
    return int(rows[0].get("points", 0)) if rows else 0


def db_register_task(
    session_id: str,
    user_id: int,
    username: str | None,
    full_name: str | None,
    task_text: str,
) -> bool:
    if not sb_enabled():
        return False
    sess_rows = sb_req(
        "GET",
        "sessions",
        params={"session_id": f"eq.{session_id}", "select": "status"},
    )
    if not sess_rows or sess_rows[0].get("status") != "open":
        return False

    existing = (
        sb_req(
            "GET",
            "users",
            params={"user_id": f"eq.{user_id}", "select": "user_id,points", "limit": "1"},
        )
        or []
    )
    current_points = int(existing[0].get("points", 0)) if existing else 0

    sb_req(
        "POST",
        "users",
        params={"on_conflict": "user_id"},
        json={
            "user_id": user_id,
            "username": username,
            "full_name": full_name,
            "points": current_points,
        },
    )
    sb_req(
        "POST",
        "session_participants",
        params={"on_conflict": "session_id,user_id"},
        json={
            "session_id": session_id,
            "user_id": user_id,
            "task_text": task_text.strip(),
            "completed": True,
        },
    )
    return True


def db_close_and_score(session_id: str, points_earned: int):
    if not sb_enabled():
        return None
    sb_req(
        "PATCH",
        "sessions",
        params={"session_id": f"eq.{session_id}"},
        json={"status": "closed"},
    )
    participants = (
        sb_req(
            "GET",
            "session_participants",
            params={"session_id": f"eq.{session_id}", "select": "user_id,task_text"},
        )
        or []
    )

    results = []
    for p in participants:
        uid = p["user_id"]
        u_rows = (
            sb_req(
                "GET",
                "users",
                params={"user_id": f"eq.{uid}", "select": "user_id,username,full_name,points"},
            )
            or []
        )
        if not u_rows:
            continue
        u = u_rows[0]
        new_points = int(u.get("points", 0)) + points_earned
        sb_req(
            "PATCH",
            "users",
            params={"user_id": f"eq.{uid}"},
            json={"points": new_points},
        )
        name = u.get("full_name") or (f"@{u['username']}" if u.get("username") else None) or str(uid)
        results.append({
            "name": name,
            "task_text": p["task_text"],
            "earned": points_earned,
            "total_points": new_points,
        })

    results.sort(key=lambda x: x["total_points"], reverse=True)
    return results


SCHEDULE_ITEMS = [
    ("08:00", "start", "🚨 <b>بدء المعسكر (1) - 3 ساعات مكثفة!</b> 📚🔥\n⏰ <b>الوقت:</b> من 08:00 صباحاً إلى 11:00 صباحاً.\n⚠️ الموبايل بعيد تماماً.. انطلقوا نحو حلم الطب! 🎯🩺"),
    ("11:00", "break", "☕ <b>بريك (1) - 20 دقيقة!</b> 🌿✨\n⏰ من 11:00 إلى 11:20 صباحاً.\nقومي اشربي مية وريحي عيونك.. ربع ساعة ونرجع أقوى! ⏳💪"),
    ("11:20", "start", "🚨 <b>بدء المعسكر (2) - 3 ساعات مكثفة!</b> 📚🔥\n⏰ <b>الوقت:</b> من 11:20 صباحاً إلى 02:20 ظهراً.\n⚠️ تركيز تام وممنوع أي مشتتات. استعينوا بالله! 🎯🩺"),
    ("14:20", "break", "☕ <b>بريك (2) - 20 دقيقة!</b> 🌿✨\n⏰ من 02:20 إلى 02:40 ظهراً.\nاستراحة قصيرة ومفيدة لتجديد الطاقة. ⏳💪"),
    ("14:40", "start", "🚨 <b>بدء المعسكر (3) - فترة العصر (3 ساعات)!</b> 📚🔥\n⏰ <b>الوقت:</b> من 02:40 ظهراً إلى 05:40 مسائاً.\n⚠️ وعزيمة العصر تهد الجبال.. شدوا حيلكم! 🎯🩺"),
    ("17:40", "break", "☕ <b>بريك (3) - 20 دقيقة!</b> 🌿✨\n⏰ من 05:40 إلى 06:00 مسائاً.\nافصلي شوية وجهزي نفسك للمغرب. ⏳💪"),
    ("18:00", "start", "🚨 <b>بدء المعسكر (4) - فترة المغرب (3 ساعات)!</b> 📚🔥\n⏰ <b>الوقت:</b> من 06:00 مسائاً إلى 09:00 مسائاً.\n⚠️ الساعات دي بتبارك اليوم كله.. استمروا! 🎯🩺"),
    ("21:00", "break", "☕ <b>بريك (4) - 20 دقيقة!</b> 🌿✨\n⏰ من 09:00 إلى 09:20 مسائاً.\nريحوا عيونكم استعداداً لسهرة العشاء. ⏳💪"),
    ("21:20", "start", "🚨 <b>بدء المعسكر (5) - فترة العشاء (3 ساعات)!</b> 📚🔥\n⏰ <b>الوقت:</b> من 09:20 مسائاً إلى 12:20 منتصف الليل.\n⚠️ الهمة العالية تصنع الأوائل.. انطلقوا! 🎯🩺"),
    ("00:20", "break", "☕ <b>بريك (5) - 20 دقيقة!</b> 🌿✨\n⏰ من 12:20 إلى 12:40 صباحاً.\nاستراحة خفيفة لدخول الليل والهدوء. ⏳💪"),
    ("00:40", "start", "🚨 <b>بدء المعسكر (6) - السهرة الليلية الأولى (3 ساعات)!</b> 🌙📚🔥\n⏰ <b>الوقت:</b> من 12:40 صباحاً إلى 03:40 فجراً.\n⚠️ سهر الليل وبطولات الصامتة.. هدوء تام وتركيز خارقة! 🎯🩺"),
    ("03:40", "break", "☕ <b>بريك (6) - 20 دقيقة!</b> 🌿✨\n⏰ من 03:40 إلى 04:00 فجراً.\nقربنا على الفجر.. اشربي مشروب دافئ وركزي. ⏳💪"),
    ("04:00", "start", "🚨 <b>بدء المعسكر (7) - سهرة الفجر العظيمة (3 ساعات)!</b> 🌅📚🔥\n⏰ <b>الوقت:</b> من 04:00 فجراً إلى 07:00 صباحاً.\n⚠️ بركة وقت الفجر لا تعوض.. اضربوا بقوة نحو القمة! 🎯🩺"),
    ("07:00", "break", "☕ <b>البريك الختامي لليوم - 20 دقيقة!</b> 🌿✨\n⏰ من 07:00 إلى 07:20 صباحاً.\nعاش يا أبطال ويا عظيمات على ملحمة الـ 24 ساعة كاملة! بكرة يبدأ يوم جديد بإنجاز أكبر. تصبحون على ألف خير وثبات! ⏳💪"),
]


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📝 انضمام وتسجيل تاسك المعسكر", callback_data="join_session")],
        [
            InlineKeyboardButton("📌 تاسكي الحالي", callback_data="my_task"),
            InlineKeyboardButton("🏆 نقاطي الحالية", callback_data="my_points"),
        ],
    ])


def build_start_msg(base_text: str) -> str:
    return (
        f"{base_text}\n"
        "📌 اضغطي على الزر لتسجيل تاسكك في الخاص.\n\n"
        "🤲 اللهم إني أسألك فهم النبيين وحفظ المرسلين، اللهم لا سهل إلا ما جعلته سهلًا.\n"
        "ﷺ صلوا على النبي ﷺ"
    )


def build_break_msg(base_text: str, results: list[dict] | None) -> str:
    extra = ""
    if results is not None:
        if results:
            lines = [
                f"• {r['name']} — {r['task_text']} (+{r['earned']} | الإجمالي: {r['total_points']})"
                for r in results
            ]
            extra = "\n\n🏆 <b>نتائج المعسكر:</b>\n" + "\n".join(lines)
        else:
            extra = "\n\n🏆 <b>نتائج المعسكر:</b>\n• لا توجد مشاركات مسجلة."

    return (
        f"{base_text}{extra}\n\n"
        "🤲 اللهم إني أستودعك ما قرأت وما حفظت فردّه إليّ عند حاجتي إليه.\n"
        "ﷺ صلوا على النبي ﷺ"
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    if update.effective_chat.type == "private":
        open_sess = None
        db_error = False
        try:
            open_sess = db_get_open_session()
        except Exception as e:
            logger.error("cmd_start db error: %s", e)
            db_error = True

        if db_error:
            status_line = "⚠️ <b>حالة المعسكر الآن:</b> تعذر التحقق من قاعدة البيانات مؤقتًا."
        elif open_sess:
            status_line = f"🟢 <b>حالة المعسكر الآن:</b> مفتوح (<code>{open_sess['session_id']}</code>)"
        else:
            status_line = "⚪ <b>حالة المعسكر الآن:</b> لا يوجد معسكر مفتوح حاليًا؛ يُفتح تلقائيًا في مواعيده."

        welcome = (
            "أهلاً بكِ في بوت المتابعة الخاص بدكتور عمر جمال 🌿✨\n\n"
            f"{status_line}\n"
            "• انضمي للجلسة وسجّلي هدف/مادة المذاكرة في الخاص.\n"
            "• عند بدء البريك تُحتسب النقاط تلقائيًا وتُعرض النتائج."
        )
        await update.message.reply_text(
            welcome,
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
    else:
        await update.message.reply_text("البوت يعمل تلقائيًا على توقيت القاهرة.")


async def cmd_test_open(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    if ADMIN_USER_IDS and update.effective_user.id not in ADMIN_USER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمشرفين.")
        return

    global active_session_id
    now_c = now_cairo()
    sess_id = f"test_{now_c.strftime('%Y%m%d_%H%M%S')}"
    try:
        db_open_session(sess_id, hours=3)
    except Exception as e:
        await update.message.reply_text(f"خطأ في فتح الجلسة بـ Supabase: {e}")
        return

    with state_lock:
        active_session_id = sess_id

    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("مشاركة وتسجيل التاسك ✅", callback_data="join_session")]]
    )
    await context.bot.send_message(
        chat_id=CHAT_ID,
        text=build_start_msg(
            "🚨 <b>بدء معسكر تجريبي (3 ساعات مكثفة)!</b> 📚🔥\n"
            "⏰ <b>الوقت:</b> جلسة متابعة مفتوحة للتسجيل.\n"
            "⚠️ ركزي على هدفك وابدئي فورًا! 🎯🩺"
        ),
        parse_mode="HTML",
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )
    await update.message.reply_text(f"✅ تم فتح الجلسة التجريبية: {sess_id}")


async def cmd_test_close(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    if ADMIN_USER_IDS and update.effective_user.id not in ADMIN_USER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمشرفين.")
        return

    global active_session_id
    open_sess = None
    try:
        open_sess = db_get_open_session()
    except Exception as e:
        logger.error("cmd_test_close db error: %s", e)

    with state_lock:
        sess_to_close = active_session_id or (open_sess["session_id"] if open_sess else None)
        active_session_id = None

    if not sess_to_close:
        await update.message.reply_text("لا توجد جلسة مفتوحة لإغلاقها.")
        return

    try:
        results = db_close_and_score(sess_to_close, SESSION_POINTS)
    except Exception as e:
        await update.message.reply_text(f"خطأ في إغلاق الجلسة بـ Supabase: {e}")
        return

    await context.bot.send_message(
        chat_id=CHAT_ID,
        text=build_break_msg("☕ <b>انتهت الجلسة - وقت البريك!</b> 🌿✨", results),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await update.message.reply_text(f"✅ تم إغلاق الجلسة {sess_to_close} واحتساب النقاط.")


async def on_join_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return

    try:
        open_sess = db_get_open_session()
    except Exception as e:
        logger.error("on_join_btn db error: %s", e)
        await query.answer("تعذر التحقق من الجلسة حاليًا، حاولي مرة أخرى.", show_alert=True)
        return

    if not open_sess:
        await query.answer("لا يوجد معسكر مفتوح الآن.", show_alert=True)
        return

    user = query.from_user
    try:
        await context.bot.send_message(
            chat_id=user.id,
            text="📌 اكتبي التاسك أو المادة التي ستذاكرينها في هذا المعسكر الآن:",
        )
        await query.answer("تم إرسال رسالة لكِ في الخاص لتسجيل التاسك.")
    except Exception:
        await query.answer("افتحي محادثة البوت في الخاص أولًا واضغطي Start.", show_alert=True)


async def on_my_task_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return

    try:
        open_sess = db_get_open_session()
        if not open_sess:
            await query.answer("لا يوجد معسكر مفتوح حاليًا.", show_alert=True)
            return
        task_text = db_get_user_task(open_sess["session_id"], query.from_user.id)
    except Exception as e:
        logger.error("on_my_task_btn db error: %s", e)
        await query.answer("تعذر جلب تاسكك حاليًا.", show_alert=True)
        return

    if task_text:
        await query.answer(f"تاسكك: {task_text}", show_alert=True)
    else:
        await query.answer("لم تسجلي تاسكًا في المعسكر الحالي بعد.", show_alert=True)


async def on_my_points_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return

    try:
        pts = db_get_user_points(query.from_user.id)
    except Exception as e:
        logger.error("on_my_points_btn db error: %s", e)
        await query.answer("تعذر جلب نقاطك حاليًا.", show_alert=True)
        return

    await query.answer(f"إجمالي نقاطك الحالية: {pts} نقطة", show_alert=True)


async def on_private_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private" or not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    if text.startswith("/"):
        return

    try:
        open_sess = db_get_open_session()
    except Exception as e:
        logger.error("on_private_task db error: %s", e)
        await update.message.reply_text("تعذر التحقق من الجلسة حاليًا.")
        return

    if not open_sess:
        await update.message.reply_text(
            "لا يوجد معسكر مفتوح الآن لتسجيل تاسك.",
            reply_markup=main_menu_keyboard(),
        )
        return

    user = update.effective_user
    try:
        ok = db_register_task(
            session_id=open_sess["session_id"],
            user_id=user.id,
            username=user.username,
            full_name=user.full_name,
            task_text=text,
        )
    except Exception as e:
        logger.error("db_register_task error: %s", e)
        await update.message.reply_text("حدث خطأ أثناء تسجيل التاسك في قاعدة البيانات.")
        return

    if ok:
        await update.message.reply_text(
            f"✅ تم تسجيل تاسكك بنجاح في المعسكر:\n• {text}\n\n"
            f"سيتم إضافة +{SESSION_POINTS} نقاط عند بدء البريك.",
            reply_markup=main_menu_keyboard(),
        )
    else:
        await update.message.reply_text("تعذر التسجيل لأن المعسكر مغلق.")


async def scheduler_loop(app: Application):
    global active_session_id
    sent_slots: set[str] = set()
    now_c = now_cairo()
    logger.info("Bot running on Cairo time: %s", now_c.strftime("%Y-%m-%d %H:%M:%S"))

    while True:
        now = now_cairo()
        current_hm = now.strftime("%H:%M")
        date_key = now.strftime("%Y-%m-%d")

        with state_lock:
            sent_slots = {k for k in sent_slots if k.startswith(date_key)}

        for target_hm, kind, msg_text in SCHEDULE_ITEMS:
            slot_key = f"{date_key}_{target_hm}"
            if current_hm == target_hm:
                with state_lock:
                    if slot_key in sent_slots:
                        continue
                    sent_slots.add(slot_key)

                if kind == "start":
                    sess_id = f"camp_{date_key}_{target_hm.replace(':', '')}"
                    try:
                        db_open_session(sess_id, hours=3)
                    except Exception as e:
                        logger.error("Supabase open session error: %s", e)

                    with state_lock:
                        active_session_id = sess_id

                    keyboard = InlineKeyboardMarkup(
                        [[InlineKeyboardButton("مشاركة وتسجيل التاسك ✅", callback_data="join_session")]]
                    )
                    await app.bot.send_message(
                        chat_id=CHAT_ID,
                        text=build_start_msg(msg_text),
                        parse_mode="HTML",
                        reply_markup=keyboard,
                        disable_web_page_preview=True,
                    )
                else:
                    with state_lock:
                        sess_to_close = active_session_id
                        active_session_id = None

                    if not sess_to_close:
                        try:
                            open_sess = db_get_open_session()
                            if open_sess:
                                sess_to_close = open_sess["session_id"]
                        except Exception as e:
                            logger.error("Supabase get open session on break error: %s", e)

                    results = None
                    if sess_to_close:
                        try:
                            results = db_close_and_score(sess_to_close, SESSION_POINTS)
                        except Exception as e:
                            logger.error("Supabase close session error: %s", e)

                    await app.bot.send_message(
                        chat_id=CHAT_ID,
                        text=build_break_msg(msg_text, results),
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )

        await asyncio.sleep(2)


async def post_init(app: Application):
    app.create_task(scheduler_loop(app))


def main():
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("test_open", cmd_test_open))
    app.add_handler(CommandHandler("test_close", cmd_test_close))
    app.add_handler(CallbackQueryHandler(on_join_btn, pattern="^join_session$"))
    app.add_handler(CallbackQueryHandler(on_my_task_btn, pattern="^my_task$"))
    app.add_handler(CallbackQueryHandler(on_my_points_btn, pattern="^my_points$"))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, on_private_task))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
