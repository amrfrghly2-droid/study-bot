import asyncio
import logging
import os
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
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
logging.getLogger("httpx").setLevel(logging.WARNING)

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
DAILY_REPORT_HOUR = int((os.getenv("DAILY_REPORT_HOUR") or "0").strip())
DAILY_REPORT_MINUTE = int((os.getenv("DAILY_REPORT_MINUTE") or "0").strip())
ADMIN_USER_IDS = {
    int(x.strip())
    for x in (os.getenv("ADMIN_USER_IDS") or "").split(",")
    if x.strip().isdigit()
}

# مواعيد الرسائل اليومية والخاصة (بتوقيت القاهرة)
MORNING_ADHKAR_HOUR = int((os.getenv("MORNING_ADHKAR_HOUR") or "8").strip())
MORNING_ADHKAR_MINUTE = int((os.getenv("MORNING_ADHKAR_MINUTE") or "0").strip())

EVENING_ADHKAR_HOUR = int((os.getenv("EVENING_ADHKAR_HOUR") or "17").strip())
EVENING_ADHKAR_MINUTE = int((os.getenv("EVENING_ADHKAR_MINUTE") or "15").strip())

QURAN_WARD_HOUR = int((os.getenv("QURAN_WARD_HOUR") or "13").strip())
QURAN_WARD_MINUTE = int((os.getenv("QURAN_WARD_MINUTE") or "30").strip())

DAILY_MOTIVATION_HOUR = int((os.getenv("DAILY_MOTIVATION_HOUR") or "18").strip())
DAILY_MOTIVATION_MINUTE = int((os.getenv("DAILY_MOTIVATION_MINUTE") or "30").strip())

SALAWAT_INTERVAL_MINUTES = int(
    (os.getenv("SALAWAT_INTERVAL_MINUTES") or "150").strip()
)
DM_BROADCAST_DELAY_SEC = float((os.getenv("DM_BROADCAST_DELAY_SEC") or "0.6").strip())

# مسار أو رابط صور أذكار الصباح والمساء
MORNING_ADHKAR_PHOTO = (
    os.getenv("MORNING_ADHKAR_PHOTO") or "assets/morning_adhkar.jpg"
).strip()
EVENING_ADHKAR_PHOTO = (
    os.getenv("EVENING_ADHKAR_PHOTO") or "assets/evening_adhkar.jpg"
).strip()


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


active_session_id: str | None = None
active_session_end: datetime | None = None


class SimpleHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK - Auto 3h Study Camp Bot is running on Cairo time.")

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


async def is_allowed_member(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if user_id in ADMIN_USER_IDS:
        return True
    try:
        member = await context.bot.get_chat_member(chat_id=CHAT_ID, user_id=user_id)
        return member.status in ("member", "administrator", "creator", "restricted")
    except Exception as exc:
        logger.warning(
            "Failed to verify membership for %s in %s: %s", user_id, CHAT_ID, exc
        )
        return False


def db_upsert_user(
    user_id: int,
    username: str | None = None,
    full_name: str | None = None,
    points: int | None = None,
) -> bool:
    if not sb_enabled():
        return False
    current_points = points
    if current_points is None:
        existing = sb_req(
            "GET",
            "users",
            params={"user_id": f"eq.{user_id}", "select": "points", "limit": "1"},
        )
        current_points = (
            int(existing[0].get("points", 0))
            if isinstance(existing, list) and existing
            else 0
        )
    res = sb_req(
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
    return res is not None


def db_get_all_user_ids() -> list[int]:
    if not sb_enabled():
        return []
    rows = sb_req("GET", "users", params={"select": "user_id"})
    if not isinstance(rows, list):
        return []
    user_ids: list[int] = []
    seen: set[int] = set()
    for r in rows:
        uid = r.get("user_id")
        if uid is not None:
            i_uid = int(uid)
            if i_uid not in seen:
                seen.add(i_uid)
                user_ids.append(i_uid)
    return user_ids


def db_open_session_until(session_id: str, start_dt: datetime, end_dt: datetime) -> bool:
    if not sb_enabled():
        return False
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
    if (
        not isinstance(sess_rows, list)
        or not sess_rows
        or sess_rows[0].get("status") != "open"
    ):
        return None

    sess_row = sess_rows[0]
    ends_dt = parse_dt_cairo(sess_row.get("ends_at")) or (
        now_cairo() + timedelta(hours=3)
    )

    if not db_upsert_user(user_id=user_id, username=username, full_name=full_name):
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
                "duration_label": (
                    format_duration_ar(duration_mins) if duration_mins else "مدة الجلسة"
                ),
                "earned": points_earned,
                "total_points": new_points,
            }
        )

    results.sort(key=lambda x: x["total_points"], reverse=True)
    return results


def db_get_daily_top_users(target_day: datetime, limit: int = 5) -> list[dict]:
    if not sb_enabled():
        return []

    day_start = target_day.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)

    participants = sb_req(
        "GET",
        "session_participants",
        params={"select": "session_id,user_id,joined_at"},
    )
    if not isinstance(participants, list) or not participants:
        return []

    sessions = sb_req(
        "GET",
        "sessions",
        params={"select": "session_id,ends_at"},
    )
    ends_by_session: dict[str, datetime] = {}
    if isinstance(sessions, list):
        for s in sessions:
            sid = s.get("session_id")
            edt = parse_dt_cairo(s.get("ends_at"))
            if sid and edt:
                ends_by_session[sid] = edt

    users_rows = sb_req(
        "GET",
        "users",
        params={"select": "user_id,username,full_name,points"},
    )
    users_map: dict[int, dict] = {}
    if isinstance(users_rows, list):
        for u in users_rows:
            if "user_id" in u:
                users_map[int(u["user_id"])] = u

    totals_by_user: dict[int, dict] = {}
    current_now = now_cairo()
    for p in participants:
        joined_dt = parse_dt_cairo(p.get("joined_at"))
        if not joined_dt or not (day_start <= joined_dt < day_end):
            continue

        uid = int(p["user_id"])
        sid = p.get("session_id") or ""
        ends_dt = ends_by_session.get(sid) or min(day_end, joined_dt + timedelta(hours=3))
        effective_end = min(ends_dt, current_now) if ends_dt > current_now else ends_dt
        mins = max(1, int((effective_end - joined_dt).total_seconds() // 60))

        u = users_map.get(uid, {})
        name = (
            u.get("full_name")
            or (f"@{u['username']}" if u.get("username") else None)
            or str(uid)
        )
        total_pts = int(u.get("points", 0))

        if uid not in totals_by_user:
            totals_by_user[uid] = {
                "user_id": uid,
                "name": name,
                "minutes": 0,
                "sessions_count": 0,
                "total_points": total_pts,
            }
        totals_by_user[uid]["minutes"] += mins
        totals_by_user[uid]["sessions_count"] += 1
        totals_by_user[uid]["total_points"] = total_pts

    ranked = sorted(
        totals_by_user.values(),
        key=lambda item: (item["minutes"], item["total_points"]),
        reverse=True,
    )
    return ranked[:limit]


BLOCKS_3H = [
    (8, 0, 11, 0, "المعسكر الصباحي (1)"),
    (11, 20, 14, 20, "معسكر الظهيرة (2)"),
    (14, 40, 17, 40, "معسكر العصر (3)"),
    (18, 0, 21, 0, "معسكر المغرب (4)"),
    (21, 15, 0, 15, "معسكر العشاء (5)"),
    (0, 40, 3, 40, "سهرة الليل (6)"),
    (4, 0, 7, 0, "سهرة الفجر (7)"),
]

DAILY_MOTIVATIONAL_MESSAGES = [
    (
        "🎯 <b>رسالة اليوم التحفيزية:</b>\n"
        "حلمك مش هيتحقق بالفرجة أو التأجيل، حلمك مستنيك تسيب الموبايل وتقعد على مكتبك بجد. "
        "افتكر تعب أهلك وصبرهم عليك، وكل ساعة بتذاكرها النهاردة بتقربك خطوة من اليوم اللي هترفع فيه راسهم. عافر وماتستسلمش! 💪🔥"
    ),
    (
        "🔥 <b>رسالة اليوم التحفيزية:</b>\n"
        "اللي بيوصلوا مش أكتر ناس ذكاءً، دول أكتر ناس كملوا لما الكسل والتشتت حاولوا يوقفوهم. "
        "اقفل الموبايل، خليك قد كلمتك مع نفسك، واشتغل كأن النتيجة متوقفة على التزامك النهاردة. حلمك يستاهل! 🚀📚"
    ),
    (
        "🌱 <b>رسالة اليوم التحفيزية:</b>\n"
        "كل مرة بتحس فيها إنك تعبان أو عايز تأجل، بص لوش أهلك وشوف قد إيه بيتمنوا يشوفوك في المكان اللي تستحقه. "
        "التعب مؤقت والفخر بيك هيفضل، قوم شد حيلك وابدأ ولو بتاسك واحد دلوقتي! 💯✨"
    ),
    (
        "⚡ <b>رسالة اليوم التحفيزية:</b>\n"
        "الوقت اللي بيعدي مابيرجعش، وكل دقيقة بتضيعها قدام الشاشات بتاخد من رصيد حلمك. "
        "خليك بطل موقفك، سيب التليفون على جنب، وادخل المعسكر بعزيمة راجل قد المسؤولية! 🛡️📖"
    ),
    (
        "🏆 <b>رسالة اليوم التحفيزية:</b>\n"
        "مفيش حاجة بتيجي بالساهل، واللي بيتعب في الخفاء ربنا بيكرمه في العلن. "
        "خلي التزامك ثابت، وافتكر إن تعبك النهاردة هو أمانة في رقبتك لنفسك ولأهلك. يلا عافر! 🔥🎯"
    ),
    (
        "🧭 <b>رسالة اليوم التحفيزية:</b>\n"
        "لو حسيت إن الطريق طويل، افتكر إنت بدأت ليه ومين اللي واقف في ضهرك من غير ما يطلب مقابل. "
        "اقفل المشتتات، ركّز في هدفك، وخلي كل ساعة مذاكرة شهادة إنك قد التحدي! 💪🌟"
    ),
    (
        "💎 <b>رسالة اليوم التحفيزية:</b>\n"
        "الالتزام اليومي هو الفرق بين واحد بيحلم وواحد بيعيش الحلم. "
        "سجل تاسكك، ابدأ فورًا، وخلي يومك ده يوم يليق بطموحك وتعب أهلك معاك! 🚀📚"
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


def camp_channel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "مشاركة وتسجيل التاسك ✅", callback_data="join_session"
                )
            ]
        ]
    )


def camp_dm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔥 سأشارك الآن وأسجل تاسكي", callback_data="join_session"
                )
            ],
            [
                InlineKeyboardButton("📌 تاسكي الحالي", callback_data="my_task"),
                InlineKeyboardButton("🏆 نقاطي", callback_data="my_points"),
            ],
        ]
    )


def morning_adhkar_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ قرأتها", callback_data="morning_adhkar_done"
                ),
                InlineKeyboardButton(
                    "📖 سأقرأها الآن", callback_data="morning_adhkar_later"
                ),
            ]
        ]
    )


def evening_adhkar_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ قرأتها", callback_data="evening_adhkar_done"
                ),
                InlineKeyboardButton(
                    "📖 سأقرأها الآن", callback_data="evening_adhkar_later"
                ),
            ]
        ]
    )


def quran_ward_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ أتممت ورد القرآن", callback_data="quran_done"
                ),
                InlineKeyboardButton(
                    "📌 سأقرأه في البريك القادم", callback_data="quran_later"
                ),
            ]
        ]
    )


def build_camp_start_msg(title: str, start_dt: datetime, end_dt: datetime) -> str:
    return (
        f"🚨 <b>بدء {title} - 3 ساعات مكثفة!</b> 📚🔥\n"
        f"⏰ <b>الوقت:</b> من <b>{start_dt.strftime('%I:%M %p')}</b> إلى <b>{end_dt.strftime('%I:%M %p')}</b>.\n"
        "📌 المعسكر مفتوح الآن؛ أي طالب يدخل في أي وقت يُحسب وقته من لحظة دخوله حتى نهاية المعسكر.\n"
        "📌 اضغط على الزر لتسجيل تاسكك في الخاص.\n\n"
        "🤲 اللهم إني أسألك فهم النبيين وحفظ المرسلين، اللهم لا سهل إلا ما جعلته سهلًا.\n"
        "ﷺ صلوا على النبي ﷺ"
    )


def build_camp_dm_push_msg(title: str, start_dt: datetime, end_dt: datetime) -> str:
    return (
        f"🚨 <b>{title} بدأ الآن!</b> 🔥\n"
        f"⏰ المدة: من <b>{start_dt.strftime('%I:%M %p')}</b> إلى <b>{end_dt.strftime('%I:%M %p')}</b> (3 ساعات).\n\n"
        "سيب الموبايل من إيدك واقفل أي تشتيت؛ حلمك يستاهل وتعب أهلك يستاهل إنك تعافر عشانه. "
        "المعسكر شغال دلوقتي، ادخل وسجّل تاسكك وابدأ فورًا! 💪📚"
    )


def build_morning_adhkar_caption() -> str:
    return (
        "🌅 <b>أذكار الصباح</b> 🌿\n"
        "ابدأ يومك بذكر الله وحفظه؛ هل قرأت أذكار الصباح ولا لسه؟"
    )


def build_evening_adhkar_caption() -> str:
    return (
        "🌙 <b>أذكار المساء</b> ✨\n"
        "اختم يومك بذكر الله وحفظه؛ هل قرأت أذكار المساء ولا لسه؟"
    )


def build_quran_ward_msg() -> str:
    return (
        "📖 <b>ورد القرآن اليومي</b> ✨\n"
        "وسط اليوم والضغط، خليك فاكر إن ورد القرآن هو اللي بيبارك في وقتك ويريّح قلبك.\n\n"
        "هل خلصت ورد القرآن بتاعك النهاردة ولا لسه؟ لو لسه، خذ دقايق وابدأ بيه دلوقتي! 🌿"
    )


def build_salawat_dm_msg() -> str:
    return (
        "ﷺ <b>صلوا على النبي ﷺ</b>\n"
        "اللهم صلِّ وسلم وبارك على سيدنا محمد وعلى آله وصحبه أجمعين. عطر وقتك بالصلاة عليه وكمل مذاكرتك ببركة. 🌿✨"
    )


def build_camp_end_msg(title: str, results: list[dict] | None) -> str:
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
        f"☕ <b>انتهى {title} - وقت البريك والنتائج!</b> 🌿✨{extra}\n\n"
        "🤲 اللهم إني أستودعك ما قرأت وما حفظت فردّه إليّ عند حاجتي إليه.\n"
        "ﷺ صلوا على النبي ﷺ"
    )


def build_daily_top5_msg(day_dt: datetime, top_users: list[dict]) -> str:
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
    date_str = day_dt.strftime("%Y-%m-%d")

    if not top_users:
        body = "• لم تُسجّل مشاركات كافية في معسكرات اليوم بعد؛ غدًا فرصة جديدة للتصدر!"
    else:
        lines = []
        for idx, u in enumerate(top_users[:5]):
            medal = medals[idx] if idx < len(medals) else f"{idx + 1}."
            dur_str = format_duration_ar(u["minutes"])
            lines.append(
                f"{medal} <b>{u['name']}</b> — ⏱️ <b>{dur_str}</b> | 🏆 النقاط: <b>{u['total_points']}</b>"
            )
        body = "\n".join(lines)

    return (
        f"🌟 <b>أبطال الالتزام اليومي (أعلى 5) — {date_str}</b> 🌟\n"
        "الاستمرارية اليومية تصنع الفارق الكبير بإذن الله، وكل دقيقة مذاكرة تُبنى عليها قمة التفوق! 💪📚\n\n"
        f"{body}\n\n"
        "✨ تحية لكل من التزم وحاول وأكمل، ومعسكر جديد بانتظار أبطال اليوم الجديد!\n"
        "ﷺ صلوا على النبي ﷺ"
    )


async def send_dm_to_all_users(
    app: Application,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
):
    user_ids = db_get_all_user_ids()
    if not user_ids:
        return
    for uid in user_ids:
        try:
            await app.bot.send_message(
                chat_id=uid,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.debug("Skipping DM to user %s: %s", uid, exc)
        if DM_BROADCAST_DELAY_SEC > 0:
            await asyncio.sleep(DM_BROADCAST_DELAY_SEC)


async def send_photo_dm_to_all_users(
    app: Application,
    photo_source: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup | None = None,
):
    user_ids = db_get_all_user_ids()
    if not user_ids:
        return

    is_url = photo_source.startswith(("http://", "https://"))
    local_path = Path(photo_source)
    if not is_url and not local_path.exists():
        logger.warning("Adhkar photo not found at path: %s", photo_source)
        await send_dm_to_all_users(app, caption, reply_markup=reply_markup)
        return

    cached_file_id: str | None = None
    for uid in user_ids:
        try:
            if is_url:
                photo_arg = photo_source
            elif cached_file_id:
                photo_arg = cached_file_id
            else:
                photo_arg = local_path.read_bytes()

            sent_msg = await app.bot.send_photo(
                chat_id=uid,
                photo=photo_arg,
                caption=caption,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
            if not is_url and not cached_file_id and sent_msg and sent_msg.photo:
                cached_file_id = sent_msg.photo[-1].file_id
        except Exception as exc:
            logger.debug("Skipping photo DM to user %s: %s", uid, exc)
        if DM_BROADCAST_DELAY_SEC > 0:
            await asyncio.sleep(DM_BROADCAST_DELAY_SEC)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    user = update.effective_user
    if update.effective_chat.type == "private":
        db_upsert_user(
            user_id=user.id,
            username=user.username,
            full_name=user.full_name,
        )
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
                "⚪ <b>حالة المعسكر الآن:</b> لا يوجد معسكر مفتوح حاليًا؛ يُفتح تلقائيًا في موعده القادم."
            )
        else:
            status_line = (
                "⚠️ <b>حالة المعسكر الآن:</b> بيانات Supabase غير مكتملة في إعدادات البيئة."
            )

        welcome = (
            "أهلًا بك في بوت المتابعة الخاص بدكتور عمر جمال 🌿✨\n\n"
            f"{status_line}\n"
            "• البوت يفتح ويغلق المعسكرات تلقائيًا كل 3 ساعات دون أي تدخل.\n"
            "• انضم في أي وقت أثناء فتح المعسكر وسجّل تاسكك هنا في الخاص."
        )
        await update.message.reply_text(
            welcome,
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
    else:
        await update.message.reply_text("البوت يعمل تلقائيًا على مدار اليوم بتوقيت القاهرة.")


async def on_join_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return

    user = query.from_user
    if not await is_allowed_member(user.id, context):
        await query.answer(
            "عذرًا، هذا البوت مخصص للمشتركين في المتابعة فقط.",
            show_alert=True,
        )
        return

    db_upsert_user(
        user_id=user.id,
        username=user.username,
        full_name=user.full_name,
    )

    open_sess = db_get_open_session()
    if not open_sess:
        await query.answer("لا يوجد معسكر مفتوح الآن.", show_alert=True)
        return

    ends_dt = parse_dt_cairo(open_sess.get("ends_at"))
    if ends_dt and ends_dt <= now_cairo():
        await query.answer("انتهى وقت المعسكر الحالي.", show_alert=True)
        return

    if ends_dt:
        rem_mins = max(1, int((ends_dt - now_cairo()).total_seconds() // 60))
        time_note = (
            f"📌 المعسكر الحالي شغال وهينتهي الساعة <b>{ends_dt.strftime('%I:%M %p')}</b> "
            f"(الوقت المتبقي: <b>{format_duration_ar(rem_mins)}</b>).\n"
        )
    else:
        time_note = "📌 المعسكر الحالي شغال وسيُحسب وقت مشاركتك حتى نهايته.\n"

    try:
        await context.bot.send_message(
            chat_id=user.id,
            text=f"{time_note}اكتب التاسك أو المادة التي ستذاكرها الآن:",
            parse_mode="HTML",
        )
        await query.answer("تم إرسال تفاصيل المعسكر لك في الخاص لتسجيل التاسك.")
    except Exception:
        await query.answer(
            "افتح محادثة البوت في الخاص أولًا واضغط Start.", show_alert=True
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
        extra_info = ""
        if ends_dt:
            rem_mins = max(0, int((ends_dt - now_cairo()).total_seconds() // 60))
            extra_info = (
                f" | ينتهي {ends_dt.strftime('%I:%M %p')} (متبقي {format_duration_ar(rem_mins)})"
            )
        await query.answer(f"تاسكك: {part['task_text']}{extra_info}", show_alert=True)
    else:
        await query.answer("لم تسجّل تاسكًا في المعسكر الحالي بعد.", show_alert=True)


async def on_my_points_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return

    pts = db_get_user_points(query.from_user.id)
    await query.answer(f"إجمالي نقاطك الحالية: {pts} نقطة", show_alert=True)


async def on_adhkar_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user or not query.data:
        return

    if query.data == "morning_adhkar_done":
        await query.answer("بارك الله فيك، بداية صباحية موفقة ومباركة!", show_alert=True)
    elif query.data == "morning_adhkar_later":
        await query.answer("خذ دقايق واقرأ أذكار الصباح الآن قبل الانشغال.", show_alert=True)
    elif query.data == "evening_adhkar_done":
        await query.answer("تقبل الله منك وجعل مساءك طمأنينة وبركة!", show_alert=True)
    elif query.data == "evening_adhkar_later":
        await query.answer("خذ دقايق واقرأ أذكار المساء الآن قبل ما يضيع وقتها.", show_alert=True)


async def on_quran_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return
    if query.data == "quran_done":
        await query.answer("تقبل الله منك وجعله نورًا لقلبك ووقتك!", show_alert=True)
    else:
        await query.answer("اجعل لوردك وقتًا ثابتًا ولا تؤجله للآخر.", show_alert=True)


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

    user = update.effective_user
    if not user or not await is_allowed_member(user.id, context):
        await update.message.reply_text(
            "عذرًا، تسجيل التاسكات متاح للمشتركين المسجلين في المتابعة فقط."
        )
        return

    open_sess = db_get_open_session()
    if not open_sess:
        await update.message.reply_text(
            "لا يوجد معسكر مفتوح الآن لتسجيل تاسك.",
            reply_markup=main_menu_keyboard(),
        )
        return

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
            f"🕒 بداية مشاركتك: <b>{start_hm}</b>\n"
            f"🏁 نهاية المعسكر الحالي: <b>{end_hm}</b>\n"
            f"⏱️ مدة مشاركتك في هذا المعسكر: <b>{dur_label}</b>\n"
            f"سيتم إضافة +{SESSION_POINTS} نقاط عند انتهاء المعسكر.",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
    else:
        await update.message.reply_text(
            "تعذر تسجيل التاسك الآن؛ حاول مرة أخرى أو تأكد من فتح المعسكر."
        )


def resolve_block_window(now: datetime, sh: int, sm: int, eh: int, em: int):
    start_dt = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)

    if (eh, em) <= (sh, sm):
        if now.hour < sh or (now.hour == sh and now.minute < sm):
            start_dt = start_dt - timedelta(days=1)
        else:
            end_dt = end_dt + timedelta(days=1)
    return start_dt, end_dt


async def sync_current_block_on_startup(
    app: Application, triggered_starts: set[str], triggered_ends: set[str]
):
    global active_session_id, active_session_end
    now = now_cairo()

    for sh, sm, eh, em, title in BLOCKS_3H:
        start_dt, end_dt = resolve_block_window(now, sh, sm, eh, em)
        start_key = f"{start_dt.strftime('%Y-%m-%d_%H%M')}_start"
        end_key = f"{end_dt.strftime('%Y-%m-%d_%H%M')}_end"

        if now >= end_dt:
            triggered_ends.add(end_key)
            triggered_starts.add(start_key)
            continue

        if start_dt <= now < end_dt:
            sess_id = f"camp_{start_dt.strftime('%Y%m%d_%H%M')}"
            existing_open = db_get_open_session()
            if not existing_open or existing_open.get("session_id") != sess_id:
                db_open_session_until(sess_id, start_dt, end_dt)
            triggered_starts.add(start_key)
            active_session_id = sess_id
            active_session_end = end_dt
            logger.info("Auto-synced active camp on startup: %s until %s", sess_id, end_dt)


async def scheduler_loop(app: Application):
    global active_session_id, active_session_end
    triggered_starts: set[str] = set()
    triggered_ends: set[str] = set()
    sent_daily_reports: set[str] = set()
    sent_morning_adhkar: set[str] = set()
    sent_evening_adhkar: set[str] = set()
    sent_quran_ward: set[str] = set()
    sent_daily_motivation: set[str] = set()
    last_salawat_at: datetime | None = None

    await sync_current_block_on_startup(app, triggered_starts, triggered_ends)

    now_init = now_cairo()
    midnight_today = now_init.replace(hour=0, minute=0, second=0, microsecond=0)
    report_trigger_init = now_init.replace(
        hour=DAILY_REPORT_HOUR,
        minute=DAILY_REPORT_MINUTE,
        second=0,
        microsecond=0,
    )
    if (
        DAILY_REPORT_HOUR == 0
        and DAILY_REPORT_MINUTE == 0
        and now_init > midnight_today
    ):
        sent_daily_reports.add(f"{now_init.strftime('%Y-%m-%d')}_daily_top5")
    elif now_init > report_trigger_init:
        sent_daily_reports.add(f"{now_init.strftime('%Y-%m-%d')}_daily_top5")

    morning_adhkar_init = now_init.replace(
        hour=MORNING_ADHKAR_HOUR, minute=MORNING_ADHKAR_MINUTE, second=0, microsecond=0
    )
    if now_init > morning_adhkar_init:
        sent_morning_adhkar.add(f"{now_init.strftime('%Y-%m-%d')}_morning_adhkar")

    evening_adhkar_init = now_init.replace(
        hour=EVENING_ADHKAR_HOUR, minute=EVENING_ADHKAR_MINUTE, second=0, microsecond=0
    )
    if now_init > evening_adhkar_init:
        sent_evening_adhkar.add(f"{now_init.strftime('%Y-%m-%d')}_evening_adhkar")

    quran_init = now_init.replace(
        hour=QURAN_WARD_HOUR, minute=QURAN_WARD_MINUTE, second=0, microsecond=0
    )
    if now_init > quran_init:
        sent_quran_ward.add(f"{now_init.strftime('%Y-%m-%d')}_quran")

    mot_init = now_init.replace(
        hour=DAILY_MOTIVATION_HOUR,
        minute=DAILY_MOTIVATION_MINUTE,
        second=0,
        microsecond=0,
    )
    if now_init > mot_init:
        sent_daily_motivation.add(f"{now_init.strftime('%Y-%m-%d')}_motivation")

    logger.info(
        "Automatic 3h camp scheduler running on Cairo time: %s",
        now_cairo().strftime("%Y-%m-%d %H:%M:%S"),
    )

    while True:
        now = now_cairo()
        date_key = now.strftime("%Y-%m-%d")
        yesterday_key = (now - timedelta(days=1)).strftime("%Y-%m-%d")

        triggered_starts = {
            k for k in triggered_starts if k.startswith((date_key, yesterday_key))
        }
        triggered_ends = {
            k for k in triggered_ends if k.startswith((date_key, yesterday_key))
        }
        sent_daily_reports = {k for k in sent_daily_reports if k.startswith(date_key)}
        sent_morning_adhkar = {k for k in sent_morning_adhkar if k.startswith(date_key)}
        sent_evening_adhkar = {k for k in sent_evening_adhkar if k.startswith(date_key)}
        sent_quran_ward = {k for k in sent_quran_ward if k.startswith(date_key)}
        sent_daily_motivation = {
            k for k in sent_daily_motivation if k.startswith(date_key)
        }

        # 1) تقرير أعلى 5 يوميًا
        report_trigger_dt = now.replace(
            hour=DAILY_REPORT_HOUR,
            minute=DAILY_REPORT_MINUTE,
            second=0,
            microsecond=0,
        )
        daily_key = f"{date_key}_daily_top5"
        if now >= report_trigger_dt and daily_key not in sent_daily_reports:
            target_day = (
                now - timedelta(days=1)
                if (DAILY_REPORT_HOUR == 0 and DAILY_REPORT_MINUTE == 0)
                else now
            )
            top_users = db_get_daily_top_users(target_day, limit=5)
            await app.bot.send_message(
                chat_id=CHAT_ID,
                text=build_daily_top5_msg(target_day, top_users),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            sent_daily_reports.add(daily_key)
            logger.info(
                "Sent daily top-5 report for %s", target_day.strftime("%Y-%m-%d")
            )

        # 2) صورة أذكار الصباح في الخاص مع أزرار تفاعلية
        morning_adhkar_dt = now.replace(
            hour=MORNING_ADHKAR_HOUR,
            minute=MORNING_ADHKAR_MINUTE,
            second=0,
            microsecond=0,
        )
        morning_adhkar_key = f"{date_key}_morning_adhkar"
        if now >= morning_adhkar_dt and morning_adhkar_key not in sent_morning_adhkar:
            sent_morning_adhkar.add(morning_adhkar_key)
            asyncio.create_task(
                send_photo_dm_to_all_users(
                    app,
                    photo_source=MORNING_ADHKAR_PHOTO,
                    caption=build_morning_adhkar_caption(),
                    reply_markup=morning_adhkar_keyboard(),
                )
            )

        # 3) صورة أذكار المساء في الخاص مع أزرار تفاعلية
        evening_adhkar_dt = now.replace(
            hour=EVENING_ADHKAR_HOUR,
            minute=EVENING_ADHKAR_MINUTE,
            second=0,
            microsecond=0,
        )
        evening_adhkar_key = f"{date_key}_evening_adhkar"
        if now >= evening_adhkar_dt and evening_adhkar_key not in sent_evening_adhkar:
            sent_evening_adhkar.add(evening_adhkar_key)
            asyncio.create_task(
                send_photo_dm_to_all_users(
                    app,
                    photo_source=EVENING_ADHKAR_PHOTO,
                    caption=build_evening_adhkar_caption(),
                    reply_markup=evening_adhkar_keyboard(),
                )
            )

        # 4) ورد القرآن وسط اليوم في الخاص
        quran_dt = now.replace(
            hour=QURAN_WARD_HOUR,
            minute=QURAN_WARD_MINUTE,
            second=0,
            microsecond=0,
        )
        quran_key = f"{date_key}_quran"
        if now >= quran_dt and quran_key not in sent_quran_ward:
            sent_quran_ward.add(quran_key)
            asyncio.create_task(
                send_dm_to_all_users(
                    app,
                    build_quran_ward_msg(),
                    reply_markup=quran_ward_keyboard(),
                )
            )

        # 5) رسالة تحفيزية يومية متغيرة في الخاص
        mot_dt = now.replace(
            hour=DAILY_MOTIVATION_HOUR,
            minute=DAILY_MOTIVATION_MINUTE,
            second=0,
            microsecond=0,
        )
        mot_key = f"{date_key}_motivation"
        if now >= mot_dt and mot_key not in sent_daily_motivation:
            sent_daily_motivation.add(mot_key)
            day_ordinal = now.toordinal()
            msg_text = DAILY_MOTIVATIONAL_MESSAGES[
                day_ordinal % len(DAILY_MOTIVATIONAL_MESSAGES)
            ]
            asyncio.create_task(send_dm_to_all_users(app, msg_text))

        # 6) تذكير دوري بالصلاة على النبي ﷺ في الخاص
        if SALAWAT_INTERVAL_MINUTES > 0 and (
            last_salawat_at is None
            or (now - last_salawat_at).total_seconds()
            >= SALAWAT_INTERVAL_MINUTES * 60
        ):
            last_salawat_at = now
            asyncio.create_task(send_dm_to_all_users(app, build_salawat_dm_msg()))

        # 7) معسكرات الـ 3 ساعات (بدء + إشعار خاص + نهاية ونتائج)
        for sh, sm, eh, em, title in BLOCKS_3H:
            start_dt, end_dt = resolve_block_window(now, sh, sm, eh, em)
            start_key = f"{start_dt.strftime('%Y-%m-%d_%H%M')}_start"
            end_key = f"{end_dt.strftime('%Y-%m-%d_%H%M')}_end"

            if start_dt <= now < end_dt and start_key not in triggered_starts:
                sess_id = f"camp_{start_dt.strftime('%Y%m%d_%H%M')}"
                existing_open = db_get_open_session()
                if not existing_open or existing_open.get("session_id") != sess_id:
                    db_open_session_until(sess_id, start_dt, end_dt)

                triggered_starts.add(start_key)
                active_session_id = sess_id
                active_session_end = end_dt

                await app.bot.send_message(
                    chat_id=CHAT_ID,
                    text=build_camp_start_msg(title, start_dt, end_dt),
                    parse_mode="HTML",
                    reply_markup=camp_channel_keyboard(),
                    disable_web_page_preview=True,
                )

                asyncio.create_task(
                    send_dm_to_all_users(
                        app,
                        build_camp_dm_push_msg(title, start_dt, end_dt),
                        reply_markup=camp_dm_keyboard(),
                    )
                )

            if (
                now >= end_dt
                and start_key in triggered_starts
                and end_key not in triggered_ends
            ):
                sess_id = f"camp_{start_dt.strftime('%Y%m%d_%H%M')}"
                triggered_ends.add(end_key)
                if active_session_id == sess_id:
                    active_session_id = None
                    active_session_end = None

                results = db_close_and_score(sess_id, SESSION_POINTS)
                await app.bot.send_message(
                    chat_id=CHAT_ID,
                    text=build_camp_end_msg(title, results),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )

        await asyncio.sleep(2)


async def run_bot_async():
    logger.info("Building Telegram Application...")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(on_join_btn, pattern="^join_session$"))
    app.add_handler(CallbackQueryHandler(on_my_task_btn, pattern="^my_task$"))
    app.add_handler(CallbackQueryHandler(on_my_points_btn, pattern="^my_points$"))
    app.add_handler(
        CallbackQueryHandler(
            on_adhkar_btn,
            pattern="^(morning_adhkar_done|morning_adhkar_later|evening_adhkar_done|evening_adhkar_later)$",
        )
    )
    app.add_handler(
        CallbackQueryHandler(on_quran_btn, pattern="^(quran_done|quran_later)$")
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, on_private_task
        )
    )

    await app.initialize()
    await app.start()
    logger.info("Starting updater polling...")
    await app.updater.start_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )
    logger.info("Polling is active. Starting scheduler loop...")

    stop_event = asyncio.Event()
    sched_task = asyncio.create_task(scheduler_loop(app))

    try:
        await stop_event.wait()
    finally:
        logger.info("Stopping bot...")
        sched_task.cancel()
        if app.updater.running:
            await app.updater.stop()
        await app.stop()
        await app.shutdown()


def main():
    asyncio.run(run_bot_async())


if __name__ == "__main__":
    main()
