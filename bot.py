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

CHAT_ID = int(
    (os.getenv("TARGET_CHAT_ID") or os.getenv("CHAT_ID") or "-1003936235079").strip()
)

SUPABASE_URL = (
    os.getenv("SUPABASE_URL") or "https://sobjcurjjwgmpthzfvhn.supabase.co"
).strip()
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
        if not SUPABASE_KEY.startswith("sb_secret_"):
            headers["Authorization"] = f"Bearer {SUPABASE_KEY}"
    return headers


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


def parse_dt_cairo(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=CAIRO_TZ)
        return dt.astimezone(CAIRO_TZ)
    except Exception:
        return None


def format_duration_ar(minutes: int) -> str:
    minutes = max(0, int(minutes))
    hours = minutes // 60
    rem_mins = minutes % 60
    if hours and rem_mins:
        return f"{hours} س و {rem_mins} د"
    if hours == 1:
        return "ساعة واحدة"
    if hours == 2:
        return "ساعتان"
    if hours > 2:
        return f"{hours} ساعات"
    return f"{rem_mins} دقيقة"


def sb_enabled() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY)


def sb_req(method: str, path: str, *, params=None, json=None):
    if not sb_enabled():
        logger.warning("Supabase is disabled: missing SUPABASE_URL or SUPABASE_KEY.")
        return None
    url = f"{SUPABASE_URL}/rest/v1/{path.lstrip('/')}"
    try:
        resp = requests.request(
            method=method.upper(),
            url=url,
            headers=build_sb_headers(),
            params=params,
            json=json,
            timeout=20,
        )
        if not resp.ok:
            logger.error(
                "Supabase %s %s -> HTTP %s: %s",
                method.upper(),
                url,
                resp.status_code,
                resp.text[:500],
            )
            return None
        return resp.json() if resp.text else True
    except Exception as exc:
        logger.error("Supabase request failed for %s %s: %s", method.upper(), url, exc)
        return None


def db_open_session(session_id: str, hours: int = 3) -> bool:
    if not sb_enabled():
        return False
    start_dt = now_cairo()
    end_dt = start_dt + timedelta(hours=hours)
    res = sb_req(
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
    return res is not None


def db_get_open_session():
    if not sb_enabled():
        return None
    rows = sb_req(
        "GET",
        "sessions",
        params={"status": "eq.open", "order": "started_at.desc", "limit": "1"},
    )
    return rows[0] if isinstance(rows, list) and rows else None


def db_get_session_by_id(session_id: str):
    if not sb_enabled():
        return None
    rows = sb_req(
        "GET",
        "sessions",
        params={"session_id": f"eq.{session_id}", "limit": "1"},
    )
    return rows[0] if isinstance(rows, list) and rows else None


def db_get_user_participant(session_id: str, user_id: int) -> dict | None:
    if not sb_enabled():
        return None
    rows = sb_req(
        "GET",
        "session_participants",
        params={
            "session_id": f"eq.{session_id}",
            "user_id": f"eq.{user_id}",
            "select": "task_text,joined_at",
            "limit": "1",
        },
    )
    return rows[0] if isinstance(rows, list) and rows else None


def db_get_user_points(user_id: int) -> int:
    if not sb_enabled():
        return 0
    rows = sb_req(
        "GET",
        "users",
        params={"user_id": f"eq.{user_id}", "select": "points", "limit": "1"},
    )
    return int(rows[0].get("points", 0)) if isinstance(rows, list) and rows else 0


def db_register_task(
    session_id: str,
    user_id: int,
    username: str | None,
    full_name: str | None,
    task_text: str,
) -> dict | None:
    if not sb_enabled():
        return None
    sess_rows = sb_req(
        "GET",
        "sessions",
        params={"session_id": f"eq.{session_id}", "select": "status,ends_at"},
    )
    if not isinstance(sess_rows, list) or not sess_rows or sess_rows[0].get("status") != "open":
        return None

    sess_row = sess_rows[0]
    ends_dt = parse_dt_cairo(sess_row.get("ends_at")) or (now_cairo() + timedelta(hours=3))

    existing = sb_req(
        "GET",
        "users",
        params={"user_id": f"eq.{user_id}", "select": "user_id,points", "limit": "1"},
    )
    current_points = (
        int(existing[0].get("points", 0)) if isinstance(existing, list) and existing else 0
    )

    user_saved = sb_req(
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
    if user_saved is None:
        return None

    joined_dt = now_cairo()
    remaining_mins = max(1, int((ends_dt - joined_dt).total_seconds() // 60))

    part_saved = sb_req(
        "POST",
        "session_participants",
        params={"on_conflict": "session_id,user_id"},
        json={
            "session_id": session_id,
            "user_id": user_id,
            "task_text": task_text.strip(),
            "joined_at": joined_dt.isoformat(),
            "completed": True,
        },
    )
    if part_saved is None:
        return None

    return {
        "joined_at": joined_dt,
        "ends_at": ends_dt,
        "remaining_mins": remaining_mins,
    }


def db_close_and_score(session_id: str, points_earned: int):
    if not sb_enabled():
        return None
    sess_info = db_get_session_by_id(session_id)
    ends_dt = parse_dt_cairo(sess_info.get("ends_at")) if sess_info else now_cairo()

    closed = sb_req(
        "PATCH",
        "sessions",
        params={"session_id": f"eq.{session_id}"},
        json={"status": "closed"},
    )
    if closed is None:
        return None

    participants = sb_req(
        "GET",
        "session_participants",
        params={"session_id": f"eq.{session_id}", "select": "user_id,task_text,joined_at"},
    )
    if not isinstance(participants, list):
        return None

    results = []
    for p in participants:
        uid = p["user_id"]
        u_rows = sb_req(
            "GET",
            "users",
            params={"user_id": f"eq.{uid}", "select": "user_id,username,full_name,points"},
        )
        if not isinstance(u_rows, list) or not u_rows:
            continue
        u = u_rows[0]
        new_points = int(u.get("points", 0)) + points_earned
        sb_req(
            "PATCH",
            "users",
            params={"user_id": f"eq.{uid}"},
            json={"points": new_points},
        )
        name = (
            u.get("full_name")
            or (f"@{u['username']}" if u.get("username") else None)
            or str(uid)
        )
        joined_dt = parse_dt_cairo(p.get("joined_at"))
        duration_mins = 0
        if joined_dt and ends_dt:
            duration_mins = max(1, int((ends_dt - joined_dt).total_seconds() // 60))

        results.append(
            {
                "name": name,
                "task_text": p["task_text"],
                "duration_label": format_duration_ar(duration_mins) if duration_mins else "مدة الجلسة",
                "earned": points_earned,
                "total_points": new_points,
            }
        )

    results.sort(key=lambda x: x["total_points"], reverse=True)
    return results


SCHEDULE_ITEMS = [
    (
        "08:00",
        "start",
        "🚨 <b>بدء المعسكر (1) - 3 ساعات مكثفة!</b> 📚🔥\n⏰ <b>الوقت:</b> من 08:00 صباحاً إلى 11:00 صباحاً.\n📌 الجلسة مفتوحة للتسجيل حتى 11:00 صباحاً؛ أي مشاركة تدخل في أي وقت يُحسب وقتها حتى نهاية الجلسة!\n⚠️ الموبايل بعيد تماماً.. انطلقوا نحو حلم الطب! 🎯🩺",
    ),
    (
        "11:00",
        "break",
        "☕ <b>بريك (1) - 20 دقيقة!</b> 🌿✨\n⏰ من 11:00 إلى 11:20 صباحاً.\nقومي اشربي مية وريحي عيونك.. ربع ساعة ونرجع أقوى! ⏳💪",
    ),
    (
        "11:20",
        "start",
        "🚨 <b>بدء المعسكر (2) - 3 ساعات مكثفة!</b> 📚🔥\n⏰ <b>الوقت:</b> من 11:20 صباحاً إلى 02:20 ظهراً.\n📌 الجلسة مفتوحة للتسجيل حتى 02:20 ظهراً؛ أي مشاركة تدخل في أي وقت يُحسب وقتها حتى نهاية الجلسة!\n⚠️ تركيز تام وممنوع أي مشتتات. استعينوا بالله! 🎯🩺",
    ),
    (
        "14:20",
        "break",
        "☕ <b>بريك (2) - 20 دقيقة!</b> 🌿✨\n⏰ من 02:20 إلى 02:40 ظهراً.\nاستراحة قصيرة ومفيدة لتجديد الطاقة. ⏳💪",
    ),
    (
        "14:40",
        "start",
        "🚨 <b>بدء المعسكر (3) - فترة العصر (3 ساعات)!</b> 📚🔥\n⏰ <b>الوقت:</b> من 02:40 ظهراً إلى 05:40 مسائاً.\n📌 الجلسة مفتوحة للتسجيل حتى 05:40 مسائاً؛ أي مشاركة تدخل في أي وقت يُحسب وقتها حتى نهاية الجلسة!\n⚠️ وعزيمة العصر تهد الجبال.. شدوا حيلكم! 🎯🩺",
    ),
    (
        "17:40",
        "break",
        "☕ <b>بريك (3) - 20 دقيقة!</b> 🌿✨\n⏰ من 05:40 إلى 06:00 مسائاً.\nافصلي شوية وجهزي نفسك للمغرب. ⏳💪",
    ),
    (
        "18:00",
        "start",
        "🚨 <b>بدء المعسكر (4) - فترة المغرب (3 ساعات)!</b> 📚🔥\n⏰ <b>الوقت:</b> من 06:00 مسائاً إلى 09:00 مسائاً.\n📌 الجلسة مفتوحة للتسجيل حتى 09:00 مسائاً؛ أي مشاركة تدخل في أي وقت يُحسب وقتها حتى نهاية الجلسة!\n⚠️ الساعات دي بتبارك اليوم كله.. استمروا! 🎯🩺",
    ),
    (
        "21:00",
        "break",
        "☕ <b>بريك (4) - 20 دقيقة!</b> 🌿✨\n⏰ من 09:00 إلى 09:20 مسائاً.\nريحوا عيونكم استعداداً لسهرة العشاء. ⏳💪",
    ),
    (
        "21:20",
        "start",
        "🚨 <b>بدء المعسكر (5) - فترة العشاء (3 ساعات)!</b> 📚🔥\n⏰ <b>الوقت:</b> من 09:20 مسائاً إلى 12:20 منتصف الليل.\n📌 الجلسة مفتوحة للتسجيل حتى 12:20 منتصف الليل؛ أي مشاركة تدخل في أي وقت يُحسب وقتها حتى نهاية الجلسة!\n⚠️ الهمة العالية تصنع الأوائل.. انطلقوا! 🎯🩺",
    ),
    (
        "00:20",
        "break",
        "☕ <b>بريك (5) - 20 دقيقة!</b> 🌿✨\n⏰ من 12:20 إلى 12:40 صباحاً.\nاستراحة خفيفة لدخول الليل والهدوء. ⏳💪",
    ),
    (
        "00:40",
        "start",
        "🚨 <b>بدء المعسكر (6) - السهرة الليلية الأولى (3 ساعات)!</b> 🌙📚🔥\n⏰ <b>الوقت:</b> من 12:40 صباحاً إلى 03:40 فجراً.\n📌 الجلسة مفتوحة للتسجيل حتى 03:40 فجراً؛ أي مشاركة تدخل في أي وقت يُحسب وقتها حتى نهاية الجلسة!\n⚠️ سهر الليل وبطولات الصامتة.. هدوء تام وتركيز خارقة! 🎯🩺",
    ),
    (
        "03:40",
        "break",
        "☕ <b>بريك (6) - 20 دقيقة!</b> 🌿✨\n⏰ من 03:40 إلى 04:00 فجراً.\nقربنا على الفجر.. اشربي مشروب دافئ وركزي. ⏳💪",
    ),
    (
        "04:00",
        "start",
        "🚨 <b>بدء المعسكر (7) - سهرة الفجر العظيمة (3 ساعات)!</b> 🌅📚🔥\n⏰ <b>الوقت:</b> من 04:00 فجراً إلى 07:00 صباحاً.\n📌 الجلسة مفتوحة للتسجيل حتى 07:00 صباحاً؛ أي مشاركة تدخل في أي وقت يُحسب وقتها حتى نهاية الجلسة!\n⚠️ بركة وقت الفجر لا تعوض.. اضربوا بقوة نحو القمة! 🎯🩺",
    ),
    (
        "07:00",
        "break",
        "☕ <b>البريك الختامي لليوم - 20 دقيقة!</b> 🌿✨\n⏰ من 07:00 إلى 07:20 صباحاً.\nعاش يا أبطال ويا عظيمات على ملحمة الـ 24 ساعة كاملة! بكرة يبدأ يوم جديد بإنجاز أكبر. تصبحون على ألف خير وثبات! ⏳💪",
    ),
]


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📝 انضمام وتسجيل تاسك المعسكر", callback_data="join_session"
                )
            ],
            [
                InlineKeyboardButton("📌 تاسكي ووقتي الحالي", callback_data="my_task"),
                InlineKeyboardButton("🏆 نقاطي الحالية", callback_data="my_points"),
            ],
        ]
    )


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
                f"• {r['name']} — {r['task_text']} | ⏱️ {r['duration_label']} (+{r['earned']} | الإجمالي: {r['total_points']})"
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
        open_sess = db_get_open_session()
        if open_sess:
            ends_dt = parse_dt_cairo(open_sess.get("ends_at"))
            end_info = ""
            if ends_dt:
                rem = max(1, int((ends_dt - now_cairo()).total_seconds() // 60))
                end_info = f"\n⏳ ينتهي المعسكر الساعة <b>{ends_dt.strftime('%I:%M %p')}</b> (متبقي {format_duration_ar(rem)})."
            status_line = (
                f"🟢 <b>حالة المعسكر الآن:</b> مفتوح (<code>{open_sess['session_id']}</code>){end_info}"
            )
        elif sb_enabled():
            status_line = (
                "⚪ <b>حالة المعسكر الآن:</b> لا يوجد معسكر مفتوح حاليًا؛ يُفتح تلقائيًا في مواعيده."
            )
        else:
            status_line = (
                "⚠️ <b>حالة المعسكر الآن:</b> بيانات Supabase غير مكتملة في إعدادات البيئة."
            )

        welcome = (
            "أهلاً بكِ في بوت المتابعة الخاص بدكتور عمر جمال 🌿✨\n\n"
            f"{status_line}\n"
            "• انضمي في أي وقت أثناء فتح الجلسة وسجّلي هدف/مادة المذاكرة في الخاص.\n"
            "• عند بدء البريك تُعرض مدة مشاركتكِ والنقاط تلقائيًا."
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
    opened = db_open_session(sess_id, hours=3)
    if not opened:
        await update.message.reply_text(
            "⚠️ تعذر فتح الجلسة في Supabase؛ راجعي سجل الأخطاء أو صلاحيات الجدول."
        )
        return

    end_dt = now_c + timedelta(hours=3)
    with state_lock:
        active_session_id = sess_id

    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("مشاركة وتسجيل التاسك ✅", callback_data="join_session")]]
    )
    await context.bot.send_message(
        chat_id=CHAT_ID,
        text=build_start_msg(
            "🚨 <b>بدء معسكر تجريبي (3 ساعات مكثفة)!</b> 📚🔥\n"
            f"⏰ <b>الوقت:</b> يبدأ الآن وينتهي الساعة <b>{end_dt.strftime('%I:%M %p')}</b>.\n"
            "📌 أي طالبة تدخل في أي وقت أثناء الجلسة يُحسب وقتها من لحظة دخولها حتى نهاية الجلسة!\n"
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
    open_sess = db_get_open_session()
    with state_lock:
        sess_to_close = active_session_id or (open_sess["session_id"] if open_sess else None)
        active_session_id = None

    if not sess_to_close:
        await update.message.reply_text("لا توجد جلسة مفتوحة لإغلاقها.")
        return

    results = db_close_and_score(sess_to_close, SESSION_POINTS)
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

    open_sess = db_get_open_session()
    if not open_sess:
        await query.answer("لا يوجد معسكر مفتوح الآن.", show_alert=True)
        return

    ends_dt = parse_dt_cairo(open_sess.get("ends_at"))
    if ends_dt:
        rem_mins = max(1, int((ends_dt - now_cairo()).total_seconds() // 60))
        time_note = (
            f"📌 الجلسة الحالية شغالة وهتنتهي الساعة <b>{ends_dt.strftime('%I:%M %p')}</b> "
            f"(الوقت المتبقي: <b>{format_duration_ar(rem_mins)}</b>).\n"
        )
    else:
        time_note = "📌 الجلسة الحالية شغالة وسيُحسب وقت مشاركتكِ حتى نهايتها.\n"

    user = query.from_user
    try:
        await context.bot.send_message(
            chat_id=user.id,
            text=f"{time_note}اكتبي التاسك أو المادة التي ستذاكرينها الآن:",
            parse_mode="HTML",
        )
        await query.answer("تم إرسال تفاصيل الجلسة لكِ في الخاص لتسجيل التاسك.")
    except Exception:
        await query.answer(
            "افتحي محادثة البوت في الخاص أولًا واضغطي Start.", show_alert=True
        )


async def on_my_task_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return

    open_sess = db_get_open_session()
    if not open_sess:
        await query.answer("لا يوجد معسكر مفتوح حاليًا.", show_alert=True)
        return

    part = db_get_user_participant(open_sess["session_id"], query.from_user.id)
    if part and part.get("task_text"):
        ends_dt = parse_dt_cairo(open_sess.get("ends_at"))
        joined_dt = parse_dt_cairo(part.get("joined_at"))
        extra_info = ""
        if ends_dt:
            rem_mins = max(0, int((ends_dt - now_cairo()).total_seconds() // 60))
            extra_info = f" | تنتهي {ends_dt.strftime('%I:%M %p')} (متبقي {format_duration_ar(rem_mins)})"
        elif joined_dt:
            extra_info = f" | بدأت {joined_dt.strftime('%I:%M %p')}"
        await query.answer(f"تاسكك: {part['task_text']}{extra_info}", show_alert=True)
    else:
        await query.answer("لم تسجلي تاسكًا في المعسكر الحالي بعد.", show_alert=True)


async def on_my_points_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return

    pts = db_get_user_points(query.from_user.id)
    await query.answer(f"إجمالي نقاطك الحالية: {pts} نقطة", show_alert=True)


async def on_private_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if (
        update.effective_chat.type != "private"
        or not update.message
        or not update.message.text
    ):
        return
    text = update.message.text.strip()
    if text.startswith("/"):
        return

    open_sess = db_get_open_session()
    if not open_sess:
        await update.message.reply_text(
            "لا يوجد معسكر مفتوح الآن لتسجيل تاسك.",
            reply_markup=main_menu_keyboard(),
        )
        return

    user = update.effective_user
    info = db_register_task(
        session_id=open_sess["session_id"],
        user_id=user.id,
        username=user.username,
        full_name=user.full_name,
        task_text=text,
    )
    if info:
        start_hm = info["joined_at"].strftime("%I:%M %p")
        end_hm = info["ends_at"].strftime("%I:%M %p")
        dur_label = format_duration_ar(info["remaining_mins"])
        await update.message.reply_text(
            f"✅ تم تسجيل تاسكك بنجاح في المعسكر:\n• {text}\n\n"
            f"🕒 بداية مشاركتكِ: <b>{start_hm}</b>\n"
            f"🏁 نهاية الجلسة الحالية: <b>{end_hm}</b>\n"
            f"⏱️ مدة مشاركتكِ في هذه الجلسة: <b>{dur_label}</b>\n"
            f"سيتم إضافة +{SESSION_POINTS} نقاط عند احتساب الجلسة.",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
    else:
        await update.message.reply_text(
            "تعذر تسجيل التاسك الآن؛ حاولي مرة أخرى أو تأكدي من فتح المعسكر."
        )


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
                    db_open_session(sess_id, hours=3)

                    with state_lock:
                        active_session_id = sess_id

                    keyboard = InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "مشاركة وتسجيل التاسك ✅",
                                    callback_data="join_session",
                                )
                            ]
                        ]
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
                        open_sess = db_get_open_session()
                        if open_sess:
                            sess_to_close = open_sess["session_id"]

                    results = None
                    if sess_to_close:
                        results = db_close_and_score(sess_to_close, SESSION_POINTS)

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
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, on_private_task
        )
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
