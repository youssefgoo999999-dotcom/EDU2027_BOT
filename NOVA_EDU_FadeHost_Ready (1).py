# -*- coding: utf-8 -*-
"""
NOVA EDU - Smart Handwritten Notebook edition

Install:
    pip install -r requirements.txt

Environment variables:
    BOT_TOKEN
    GROQ_API_KEY
    ADMIN_ID
    GROQ_MODEL             (optional, default: openai/gpt-oss-120b)
    HANDWRITING_FONT       (Arabic handwriting .ttf/.otf file)
    HANDWRITING_BOLD_FONT  (optional bold handwriting .ttf/.otf file)
"""

import asyncio
import base64
import glob
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import arabic_reshaper
import requests
from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFont
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

# ========================= CONFIG =========================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")
except ValueError:
    ADMIN_ID = 0

API_URL = "https://api.groq.com/openai/v1/chat/completions"
MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")

HANDWRITING_FONT = os.getenv("HANDWRITING_FONT", "").strip()
HANDWRITING_BOLD_FONT = os.getenv("HANDWRITING_BOLD_FONT", "").strip()


def _resolve_template_path() -> Path:
    base_dir = Path(__file__).resolve().parent
    candidates = [
        base_dir / "ROUSI_EDU_blank_template.png",
        base_dir / "ROUSI_EDU_blank_template (1).png",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return candidates[0]


TEMPLATE_PATH = _resolve_template_path()
DB_PATH = Path(__file__).resolve().with_name("nova_edu.sqlite3")
BACKUP_DIR = Path(__file__).resolve().with_name("backups")
BACKUP_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("nova_edu")

SCHOOLS = {
    "general": "التعليم العام",
    "languages": "مدارس اللغات",
    "experimental": "المدارس التجريبية",
    "private": "المدارس الخاصة",
    "azhar": "التعليم الأزهري",
    "industrial": "التعليم الصناعي",
    "commercial": "التعليم التجاري",
    "agricultural": "التعليم الزراعي",
    "hotel": "التعليم الفندقي",
    "american": "American",
    "british": "British",
    "ib": "IB",
    "french": "French",
    "german": "German",
}

STAGES = {
    "primary": "المرحلة الابتدائية",
    "prep": "المرحلة الإعدادية",
    "secondary": "الثانوية العامة",
    "technical": "التعليم الفني",
}

SUBJECTS = [
    "الرياضيات", "اللغة العربية", "اللغة الإنجليزية", "اللغة الفرنسية",
    "اللغة الألمانية", "العلوم", "الفيزياء", "الكيمياء", "الأحياء",
    "التاريخ", "الجغرافيا", "الفلسفة", "علم النفس", "الحاسب الآلي",
    "البرمجة", "المحاسبة", "الاقتصاد", "التسويق", "الرسم الفني",
    "التكنولوجيا", "مواد التخصص", "ميكانيكا", "كهرباء", "رسم فني صناعي",
    "قياسات وأجهزة", "تكنولوجيا الإنتاج", "مادة أخرى",
]

TECHNICAL = {"industrial", "commercial", "agricultural", "hotel"}
INDUSTRIAL_SUBJECTS = {
    "ميكانيكا", "كهرباء", "رسم فني صناعي", "قياسات وأجهزة", "تكنولوجيا الإنتاج"
}

# SQLite persistence: users, settings, channels, bans, solution history and feedback.
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
    joined_at TEXT NOT NULL, last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS required_channels (
    chat_id TEXT PRIMARY KEY, invite_link TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS banned_users (user_id INTEGER PRIMARY KEY, reason TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS solutions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
    question TEXT, answer TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
    solution_id INTEGER, rating INTEGER, note TEXT, created_at TEXT NOT NULL
);
""")
db.commit()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def setting(key, default=""):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    db.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    db.commit()


def is_admin(user_id):
    return bool(ADMIN_ID and user_id == ADMIN_ID)


def track_user(user):
    stamp = now_iso()
    db.execute(
        """INSERT INTO users(user_id,username,first_name,joined_at,last_seen)
           VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
           username=excluded.username, first_name=excluded.first_name, last_seen=excluded.last_seen""",
        (user.id, user.username or "", user.first_name or "", stamp, stamp),
    )
    db.commit()


def is_banned(user_id):
    return db.execute("SELECT 1 FROM banned_users WHERE user_id=?", (user_id,)).fetchone() is not None


async def access_allowed(update, context):
    user = update.effective_user
    if not user:
        return False
    track_user(user)
    if is_admin(user.id):
        return True
    if is_banned(user.id):
        target = update.effective_message
        if target:
            await target.reply_text("⛔ تم إيقاف استخدامك للبوت. تواصل مع الإدارة.")
        return False
    if setting("maintenance", "0") == "1":
        target = update.effective_message
        if target:
            await target.reply_text("🛠 البوت في وضع الصيانة حاليًا. حاول لاحقًا.")
        return False
    channels = db.execute("SELECT chat_id,invite_link FROM required_channels").fetchall()
    missing = []
    for channel in channels:
        try:
            member = await context.bot.get_chat_member(channel["chat_id"], user.id)
            if member.status not in ("member", "administrator", "creator"):
                missing.append(channel["invite_link"])
        except Exception:
            missing.append(channel["invite_link"])
    if missing:
        rows = [[InlineKeyboardButton("📢 اشترك في القناة", url=url)] for url in missing]
        rows.append([InlineKeyboardButton("✅ تحقق من الاشتراك", callback_data="gate:check")])
        target = update.effective_message
        if target:
            await target.reply_text(
                "🔒 لازم تشترك في القنوات المطلوبة ثم اضغط تحقق.",
                reply_markup=InlineKeyboardMarkup(rows),
            )
        return False
    return True


def keyboard(items, prefix, columns=2):
    rows = []
    for i in range(0, len(items), columns):
        rows.append([
            InlineKeyboardButton(name, callback_data=f"{prefix}:{key}")
            for key, name in items[i:i + columns]
        ])
    return InlineKeyboardMarkup(rows)


def get_grades(stage):
    if stage == "primary":
        return [(str(i), f"الصف {i} الابتدائي") for i in range(1, 7)]
    if stage == "prep":
        return [(str(i), f"الصف {i} الإعدادي") for i in range(1, 4)]
    if stage == "secondary":
        return [(str(i), f"الصف {i} الثانوي") for i in range(1, 4)]
    return [(str(i), f"الصف {i} الفني") for i in range(1, 6)]


def main_menu(user_id):
    rows = [
        [InlineKeyboardButton("✨ حل أي سؤال من أي مادة", callback_data="mode:any")],
        [InlineKeyboardButton("🎓 الحل حسب مرحلتي ومادتي", callback_data="mode:guided")],
        [InlineKeyboardButton("📚 سجل الحلول", callback_data="history:show")],
    ]
    if is_admin(user_id):
        rows.append([InlineKeyboardButton("👑 لوحة تحكم الأدمن", callback_data="admin:home")])
    return InlineKeyboardMarkup(rows)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await access_allowed(update, context):
        return
    context.user_data.clear()
    await update.message.reply_text(
        "🎓 أهلاً بك في NOVA EDU\nمساعدك التعليمي الذكي.\n\nاختار من القائمة:",
        reply_markup=main_menu(update.effective_user.id),
    )


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not await access_allowed(update, context):
        return

    try:
        action, value = query.data.split(":", 1)
    except (AttributeError, ValueError):
        await query.message.reply_text("حدث خطأ في الاختيار. ابدأ من /start")
        return

    if action == "mode":
        if value == "any":
            context.user_data.update(ready=True, any_subject=True)
            await query.edit_message_text(
                "✨ ابعت السؤال كنص أو صورة، وهحلّه من أي مادة من غير ما تختار المرحلة أو المادة."
            )
        elif value == "guided":
            context.user_data.clear()
            await query.edit_message_text(
                "اختر نوع التعليم:",
                reply_markup=keyboard(list(SCHOOLS.items()), "school"),
            )
        return

    if action == "gate":
        if value == "check":
            if await access_allowed(update, context):
                await query.edit_message_text(
                    "✅ تم التحقق من الاشتراك.",
                    reply_markup=main_menu(query.from_user.id),
                )
        return

    if action == "history":
        rows = db.execute(
            "SELECT id,question FROM solutions WHERE user_id=? ORDER BY id DESC LIMIT 10",
            (query.from_user.id,),
        ).fetchall()
        if not rows:
            await query.edit_message_text(
                "لسه مفيش حلول محفوظة.",
                reply_markup=main_menu(query.from_user.id),
            )
        else:
            hist_buttons = [
                [InlineKeyboardButton(
                    f"📄 {((r['question'] or 'سؤال بصورة')[:38])}",
                    callback_data=f"historyview:{r['id']}",
                )]
                for r in rows
            ]
            hist_buttons.append([InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="adm:menu")])
            await query.edit_message_text(
                "📚 اختار الحل اللي عايز تفتحه:",
                reply_markup=InlineKeyboardMarkup(hist_buttons),
            )
        return

    if action == "historyview":
        row = db.execute(
            "SELECT question,answer FROM solutions WHERE id=? AND user_id=?",
            (int(value), query.from_user.id),
        ).fetchone()
        if not row:
            await query.message.reply_text("الحل مش موجود.")
        else:
            await send_long_text(
                query.message,
                "السؤال: " + (row["question"] or "") + "\n\n" + row["answer"],
            )
        return

    if action == "admin":
        if not is_admin(query.from_user.id):
            await query.answer("القائمة للأدمن فقط", show_alert=True)
            return
        await show_admin_panel(query.message, edit=True)
        return

    if action == "adm":
        if not is_admin(query.from_user.id):
            await query.answer("غير مصرح", show_alert=True)
            return
        await admin_action(query, context, value)
        return

    if action == "rate":
        try:
            solution_id, score = value.split("-", 1)
            db.execute(
                "INSERT INTO feedback(user_id,solution_id,rating,created_at) VALUES(?,?,?,?)",
                (query.from_user.id, int(solution_id), int(score), now_iso()),
            )
            db.commit()
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text("شكرًا لتقييمك! ⭐")
        except Exception:
            await query.message.reply_text("تعذر حفظ التقييم.")
        return

    if action == "school":
        if value not in SCHOOLS:
            await query.edit_message_text("اختيار غير صحيح. ابدأ من /start")
            return
        context.user_data["school"] = value
        stages = [("technical", "التعليم الفني")] if value in TECHNICAL else list(STAGES.items())
        await query.edit_message_text(
            "📚 اختر المرحلة الدراسية:",
            reply_markup=keyboard(stages, "stage"),
        )

    elif action == "stage":
        if value not in STAGES:
            await query.edit_message_text("اختيار غير صحيح. ابدأ من /start")
            return
        context.user_data["stage"] = value
        await query.edit_message_text(
            "🎒 اختر الصف الدراسي:",
            reply_markup=keyboard(get_grades(value), "grade"),
        )

    elif action == "grade":
        if value not in {key for key, _ in get_grades(context.user_data.get("stage", ""))}:
            await query.edit_message_text("اختيار غير صحيح. ابدأ من /start")
            return
        context.user_data["grade"] = value
        subject_choices = SUBJECTS + (
            sorted(INDUSTRIAL_SUBJECTS) if context.user_data.get("school") == "industrial" else []
        )
        context.user_data["subject_choices"] = subject_choices
        await query.edit_message_text(
            "📖 اختر المادة:",
            reply_markup=keyboard([(str(i), subject) for i, subject in enumerate(subject_choices)], "subject"),
        )

    elif action == "subject":
        subject_choices = context.user_data.get("subject_choices", SUBJECTS)
        try:
            index = int(value)
        except ValueError:
            index = -1
        if not 0 <= index < len(subject_choices):
            await query.edit_message_text("اختيار غير صحيح. ابدأ من /start")
            return
        if not all(k in context.user_data for k in ("school", "stage", "grade")):
            await query.edit_message_text("انتهت بيانات الاختيار. ابدأ من /start")
            return
        context.user_data.update(subject=subject_choices[index], ready=True, any_subject=False)
        await query.edit_message_text(
            f"✅ تم تجهيز حسابك الدراسي!\n"
            f"🏫 {SCHOOLS[context.user_data['school']]}\n"
            f"📚 {STAGES[context.user_data['stage']]}\n"
            f"🎒 الصف {context.user_data['grade']}\n"
            f"📖 {subject_choices[index]}\n\n"
            "أرسل سؤالاً كنص أو صورة ورقة، وسأقرأه وأجهز الحل."
        )

    elif action == "view":
        await deliver_selected_view(query, context, value)


def make_prompt(context, question):
    data = context.user_data
    school = SCHOOLS.get(data.get("school"), "غير محدد")
    stage = STAGES.get(data.get("stage"), "غير محدد")
    grade = data.get("grade", "غير محدد")
    subject = data.get("subject", "أي مادة")
    student_context = (
        "السؤال من أي مادة؛ استنتج التخصص من محتواه ولا تفترض مادة مسبقًا."
        if data.get("any_subject")
        else f"بيانات الطالب: {school}، {stage}، الصف {grade}، المادة {subject}."
    )

    return f"""أنت NOVA EDU، مدرس عربي مبسّط وصبره كبير، تشرح لطالب مبتدئ كأنك تكتب في كشكوله.
{student_context}

اقرأ السؤال المرفق إن كان هناك صورة، واستخرج نصه بدقة.
إذا كان المحتوى ورقة أو ملخصاً وليس سؤالاً، نظّمه في نقاط واضحة دون اختراع معلومات.
إذا كان سؤالاً، أخرج حلاً صحيحاً ومبسّطاً جداً وفق طبيعة المادة:
- لا تعِد كتابة السؤال؛ فهو موجود في خانته أعلى الورقة.
- ابدأ بالخطوة الأولى مباشرة دون مقدمة إنشائية أو عنوان "الحل".
- اكتب من 2 إلى 5 خطوات قصيرة ومرتبة (مثل: الخطوة ١: ... ثم سطر المعادلة أو التطبيق تحتها).
- كل خطوة قصيرة وواضحة وفيها إجراء واحد فقط؛ لا تدمج خطوتين ولا تقفز خطوة مهمة بدون توضيح.
- اجعل كل معادلة أو علاقة رياضية/علمية في سطر مستقل واضح، وحافظ على الأرقام والرموز كما هي دون عكس ترتيب الأطراف.
- في المواد اللغوية أو التاريخية أو الجغرافية أو النظرية التزم بأسلوب المادة نفسها (قاعدة، استخراج، سبب ونتيجة، نقطة واضحة) لا بقالب الرياضيات.
- لا تستخدم Markdown أو علامات # أو ** أو جداول.
- اجعل السطر الأخير قبل الإجابة النهائية واضحاً، ثم اكتب الإجابة النهائية في سطر مستقل بصيغة: الإجابة النهائية: ...
- لا تكتب أي كلام بعد الإجابة النهائية.

محتوى المستخدم/السؤال:
{question or 'اقرأ محتوى الورقة وحدد المطلوب ثم ساعد الطالب.'}"""


def call_ai(prompt, image_bytes=None):
    if not GROQ_API_KEY:
        raise RuntimeError("لم يتم ضبط GROQ_API_KEY في متغيرات البيئة.")

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }

    if image_bytes:
        encoded = base64.b64encode(image_bytes).decode("ascii")
        content = [
            {"type": "text", "text": prompt},
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
            },
        ]
    else:
        content = prompt

    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 3500,
        "temperature": 0.25,
    }

    response = requests.post(
        API_URL,
        headers=headers,
        json=payload,
        timeout=150,
    )

    if response.status_code != 200:
        try:
            detail = response.json().get("error", {}).get("message", response.text[:700])
        except Exception:
            detail = response.text[:700]
        raise RuntimeError(f"Groq API {response.status_code}: {detail}")

    choices = response.json().get("choices", [])
    answer = choices[0].get("message", {}).get("content", "").strip() if choices else ""
    if not answer:
        raise RuntimeError("لم يصل رد من نموذج الذكاء الاصطناعي.")
    return answer


# ====================== ARABIC TEXT + FONTS ======================

_ARABIC_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_RESHARPER = arabic_reshaper.ArabicReshaper(
    configuration={"delete_harakat": False, "support_ligatures": True}
)


def _contains_arabic(text: str) -> bool:
    return bool(_ARABIC_RE.search(str(text)))


def _is_pure_math_line(text: str) -> bool:
    s = str(text).strip()
    if not s or _contains_arabic(s):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9٠-٩\s+\-*/=<>^÷×±≠≤≥.,():\[\]]+", s)) and bool(
        re.search(r"[0-9٠-٩=+\-*/÷×]", s)
    )


def _shape_once(text: str) -> str:
    s = str(text)
    if not s:
        return ""
    if _is_pure_math_line(s):
        return s
    if not _contains_arabic(s):
        return s
    reshaped = _RESHARPER.reshape(s)
    return get_display(reshaped)


_FONT_CACHE = {}


def _font_candidates(bold=False):
    explicit = HANDWRITING_BOLD_FONT if bold and HANDWRITING_BOLD_FONT else HANDWRITING_FONT
    candidates = [explicit] if explicit else []
    if bold:
        candidates += [
            "./fonts/handwriting-bold.ttf", "./fonts/handwriting-bold.otf",
            "./fonts/handwriting.ttf", "./fonts/ArefRuqaa-Bold.ttf",
            "./fonts/Amiri-Bold.ttf",
            "/system/fonts/NotoNaskhArabic-Bold.ttf",
            "/system/fonts/NotoNaskhArabicUI-Bold.ttf",
            "/system/fonts/NotoSansArabic-Bold.ttf",
            "/system/fonts/DroidNaskh-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
    else:
        candidates += [
            "./fonts/handwriting.ttf", "./fonts/handwriting.otf",
            "./fonts/ArefRuqaa-Regular.ttf", "./fonts/Amiri-Regular.ttf",
            "/usr/share/fonts/opentype/fonts-hosny-amiri/Amiri-Regular.ttf",
            "/system/fonts/NotoNaskhArabic-Regular.ttf",
            "/system/fonts/NotoNaskhArabicUI-Regular.ttf",
            "/system/fonts/NotoSansArabic-Regular.ttf",
            "/system/fonts/DroidNaskh-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    android_patterns = (
        ["/system/fonts/*Arabic*Bold*.ttf", "/system/fonts/*Naskh*Bold*.ttf"]
        if bold else
        ["/system/fonts/*Arabic*.ttf", "/system/fonts/*Naskh*.ttf"]
    )
    for pattern in android_patterns:
        candidates.extend(sorted(glob.glob(pattern)))
    return list(dict.fromkeys(path for path in candidates if path))


def load_font(size, bold=False):
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    sample = _shape_once("العربية")
    for font_path in _font_candidates(bold):
        if not Path(font_path).is_file():
            continue
        try:
            font = ImageFont.truetype(font_path, size)
            probe = font.getmask(sample).getbbox()
            if probe:
                _FONT_CACHE[key] = font
                log.info("Using Arabic font: %s", font_path)
                return font
        except Exception as exc:
            log.warning("Could not load Arabic font %s: %s", font_path, exc)
    raise RuntimeError(
        "لم يتم العثور على خط يدعم العربية. ضع ملف خط عربي TTF داخل مجلد fonts "
        "باسم handwriting.ttf بجوار ملف البوت أو عيّن HANDWRITING_FONT."
    )


def clean_line_for_paper(line):
    line = line.strip()
    line = re.sub(r"^#{1,6}\s*", "", line)
    line = re.sub(r"^\s*[-*•]\s+", "• ", line)
    line = re.sub(r"\*\*(.*?)\*\*", r"\1", line)
    line = re.sub(r"(?<!\*)\*(?!\*)(.*?)\*(?!\*)", r"\1", line)
    return line.replace("`", "")


def _measure_shaped(draw, shaped_text, font):
    box = draw.textbbox((0, 0), shaped_text, font=font)
    return max(1, box[2] - box[0])


def _wrap_words(draw, text, font, max_width):
    words = text.split()
    if not words:
        return [""]
    rows = []
    current = ""
    for word in words:
        candidate = word if not current else current + " " + word
        if _measure_shaped(draw, _shape_once(candidate), font) <= max_width:
            current = candidate
        elif current:
            rows.append(current)
            current = word
        else:
            rows.append(word)
            current = ""
    if current:
        rows.append(current)
    return rows


def _classify_line(line):
    s = line.strip()
    if not s:
        return "blank"
    if re.match(r"^(الإجابة النهائية|الإجابة الصحيحة|الناتج النهائي)\s*[:：]?", s):
        return "final"
    if re.match(
        r"^(فهم السؤال|فهم المطلوب|القاعدة المستخدمة|القانون|المعطيات|المطلوب|"
        r"خطوات الحل|الحل|إيجاد|التحقق|عنوان السؤال)\s*[:：]?",
        s,
    ):
        return "heading"
    if re.match(r"^(?:الخطوة\s*[١٢٣٤٥٦٧٨٩0-9]+|[١٢٣٤٥٦٧٨٩0-9]+[.)、:-]|[•●▪])", s):
        return "step"
    if re.search(r"(=|≠|≤|≥|⇒|→|÷|×)", s):
        return "equation"
    return "body"


def _draw_shaped_aligned(draw, text, font, fill, right_x, left_x, y):
    shaped = _shape_once(text)
    w = _measure_shaped(draw, shaped, font)
    x = max(left_x, right_x - w)
    draw.text((x, y), shaped, font=font, fill=fill)
    return x, w


def _render_notebook_page(lines, page_number=1, total_pages=1, question="", final_answer="", line_gap=44, font_scale=1.0):
    if not TEMPLATE_PATH.is_file():
        raise RuntimeError(
            "ملف القالب غير موجود. ضع ROUSI_EDU_blank_template.png بجوار ملف البوت."
        )
    paper = Image.open(TEMPLATE_PATH).convert("RGB")
    width, height = paper.size
    draw = ImageDraw.Draw(paper)
    sx = width / 1054.0
    sy = height / 1491.0
    body_size = max(24, int(round(35 * font_scale * sy)))
    heading_size = max(25, int(round(36 * font_scale * sy)))
    final_size = max(24, int(round(34 * sy)))
    question_size = max(22, int(round(30 * sy)))
    badge_num_size = max(14, int(round(19 * sy)))
    body_font = load_font(body_size, False)
    heading_font = load_font(heading_size, True)
    final_font = load_font(final_size, True)
    question_font = load_font(question_size, False)
    small_font = load_font(badge_num_size, True)
    if question and question not in (
        "اقرأ محتوى الورقة أو السؤال في الصورة بدقة.",
        "اقرأ هذه الورقة ونظّم محتواها.",
    ):
        q_max_w = int(670 * sx)
        q_lines = _wrap_words(draw, question.strip(), question_font, q_max_w)[:2]
        q_right = int(755 * sx)
        q_left = int(75 * sx)
        q_y = int(132 * sy)
        q_step = int(38 * sy)
        for q_line in q_lines:
            _draw_shaped_aligned(draw, q_line, question_font, (24, 42, 105), q_right, q_left, q_y)
            q_y += q_step
    body_top = int(312 * sy)
    body_bottom = int(1205 * sy)
    right_margin = int(930 * sx)
    left_limit = int(85 * sx)
    scaled_gap = max(28, int(round(line_gap * sy)))
    max_rows = max(1, (body_bottom - body_top) // scaled_gap)
    visible_lines = lines[:max_rows]
    for idx, (role, text) in enumerate(visible_lines):
        if role == "blank" or not text.strip():
            continue
        y = body_top + idx * scaled_gap
        font = heading_font if role in ("heading", "step") else body_font
        color = (175, 35, 58) if role == "heading" else (25, 38, 100)
        display_text = text
        step_match = re.match(r"^(?:[١٢٣٤٥٦٧٨٩0-9]+)[.)、:-]\s*(.+)$", text)
        if role == "heading" and step_match:
            num_part, rest_part = step_match.groups()
            display_text = rest_part
            cx = int(958 * sx)
            cy = y + int(18 * sy)
            r = int(18 * sy)
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(180, 35, 65), width=2)
            shaped_num = _shape_once(num_part)
            nw = _measure_shaped(draw, shaped_num, small_font)
            draw.text((cx - nw // 2, cy - int(11 * sy)), shaped_num, font=small_font, fill=(180, 35, 65))
        x_drawn, w_text = _draw_shaped_aligned(draw, display_text, font, color, right_margin, left_limit, y)
        if role == "heading":
            underline_y = y + int(38 * font_scale * sy)
            draw.line((x_drawn, underline_y, x_drawn + w_text, underline_y), fill=(180, 35, 65), width=2)
    final_text = final_answer.strip()
    if final_text:
        final_line = _wrap_words(draw, final_text, final_font, int(650 * sx))[0]
        _draw_shaped_aligned(
            draw,
            final_line,
            final_font,
            (25, 38, 100),
            int(740 * sx),
            int(80 * sx),
            int(1258 * sy),
        )
    if total_pages > 1:
        page_label = f"{page_number}/{total_pages}"
        draw.text((int(75 * sx), height - int(55 * sy)), page_label, font=small_font, fill=(120, 95, 100))
    output = BytesIO()
    if width > 1054:
        new_height = int(height * (1054 / width))
        resampling = getattr(Image, "Resampling", Image)
        paper = paper.resize((1054, new_height), resampling.LANCZOS)
    paper.save(output, format="JPEG", quality=85, optimize=True, progressive=True)
    output.seek(0)
    return output


def render_paper(content, style="notebook", question=""):
    scratch = Image.new("RGB", (20, 20), "white")
    scratch_draw = ImageDraw.Draw(scratch)
    body_font = load_font(35, False)
    heading_font = load_font(36, True)
    max_width = 845
    prepared = []
    final_parts = []
    collecting_final = False
    for raw in content.splitlines():
        cleaned = clean_line_for_paper(raw)
        role = _classify_line(cleaned)
        if role == "final":
            collecting_final = True
            stripped_final = re.sub(
                r"^(الإجابة النهائية|الإجابة الصحيحة|الناتج النهائي)\s*[:：]?\s*",
                "",
                cleaned,
            ).strip()
            if stripped_final:
                final_parts.append(stripped_final)
            continue
        if collecting_final and cleaned.strip():
            final_parts.append(cleaned.strip())
            continue
        if role == "blank":
            prepared.append(("blank", ""))
            continue
        font = heading_font if role in ("heading", "step") else body_font
        for wrapped in _wrap_words(scratch_draw, cleaned, font, max_width):
            prepared.append((role, wrapped))
    max_single_page_rows = 20
    if len(prepared) > max_single_page_rows:
        prepared = [item for item in prepared if item[0] != "blank"]
    line_gap = 44
    font_scale = 1.0
    if len(prepared) > 18:
        line_gap = 38
        font_scale = 0.92
    if len(prepared) > 22:
        line_gap = 34
        font_scale = 0.86
    final_answer = " — ".join(part for part in final_parts if part)
    return [
        _render_notebook_page(
            prepared or [("body", "لا يوجد محتوى لعرضه.")],
            page_number=1,
            total_pages=1,
            question=question,
            final_answer=final_answer,
            line_gap=line_gap,
            font_scale=font_scale,
        )
    ]


# =========================== TELEGRAM ===========================

async def send_long_text(message, answer):
    full = "🎓 NOVA EDU\n\n" + answer
    for index in range(0, len(full), 3900):
        await message.reply_text(full[index:index + 3900])


async def deliver_selected_view(query, context, mode):
    answer = context.user_data.get("pending_answer")
    if not answer:
        await query.message.reply_text("انتهت صلاحية الحل. أرسل السؤال مرة أخرى.")
        return

    await query.edit_message_text("⏳ جاري تجهيز النتيجة بالشكل الذي اخترته...")

    try:
        if mode == "text":
            await send_long_text(query.message, answer)

        elif mode in ("notebook", "computer"):
            pages = await asyncio.to_thread(
                render_paper, answer, mode, context.user_data.get("pending_question", "")
            )
            caption = (
                "📒 ورقة حل مُنسّقة رقميًا بخط عربي"
                if mode == "notebook"
                else "📄 ورقة حل مُنسّقة رقميًا"
            )
            for page_index, page in enumerate(pages, start=1):
                page_caption = (
                    f"🎓 NOVA EDU\n{caption}"
                    if len(pages) == 1
                    else f"🎓 NOVA EDU\n{caption} — صفحة {page_index}/{len(pages)}"
                )
                await query.message.reply_photo(photo=page, caption=page_caption)

        else:
            await query.message.reply_text("اختيار غير معروف.")
            return

        solution_id = context.user_data.get("pending_solution_id")
        if solution_id:
            await query.message.reply_text(
                "قيّم الحل من فضلك:",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("⭐", callback_data=f"rate:{solution_id}-1"),
                    InlineKeyboardButton("⭐⭐", callback_data=f"rate:{solution_id}-2"),
                    InlineKeyboardButton("⭐⭐⭐", callback_data=f"rate:{solution_id}-3"),
                    InlineKeyboardButton("⭐⭐⭐⭐", callback_data=f"rate:{solution_id}-4"),
                    InlineKeyboardButton("⭐⭐⭐⭐⭐", callback_data=f"rate:{solution_id}-5"),
                ]]),
            )

    except Exception as exc:
        log.exception("Output rendering failed")
        await query.message.reply_text(f"تعذر تجهيز النتيجة: {str(exc)[:500]}")


async def process_question(message, context, question, image_bytes=None):
    if not context.user_data.get("ready"):
        await message.reply_text("ابدأ أولاً باستخدام /start واختر المرحلة والمادة.")
        return

    wait_message = await message.reply_text(
        "⏳ NOVA EDU بيقرأ المحتوى وبيجهز الشرح بالخطوات..."
    )

    try:
        prompt = make_prompt(context, question)
        answer = await asyncio.to_thread(call_ai, prompt, image_bytes)
        context.user_data["pending_answer"] = answer
        context.user_data["pending_question"] = question
        cur = db.execute(
            "INSERT INTO solutions(user_id,question,answer,created_at) VALUES(?,?,?,?)",
            (message.from_user.id, question[:2000], answer, now_iso()),
        )
        db.commit()
        context.user_data["pending_solution_id"] = cur.lastrowid

        await wait_message.edit_text(
            "✅ تم تجهيز المحتوى والحل بالخطوات!\n\n"
            "اختار طريقة عرض النتيجة:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📝 الحل في نص", callback_data="view:text")],
                [InlineKeyboardButton("📒 الحل بشكل المدرس في الكشكول", callback_data="view:notebook")],
                [InlineKeyboardButton("📄 ورقة مكتوبة بالكمبيوتر", callback_data="view:computer")],
            ]),
        )

    except Exception as exc:
        log.exception("AI processing failed")
        await wait_message.edit_text(
            f"❌ حصل خطأ أثناء المعالجة:\n{str(exc)[:700]}"
        )


async def text_solver(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await process_question(update.message, context, update.message.text or "")


async def photo_solver(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await access_allowed(update, context):
        return
    try:
        photo = update.message.photo[-1]
        telegram_file = await context.bot.get_file(photo.file_id)
        image_bytes = bytes(await telegram_file.download_as_bytearray())
        await process_question(
            update.message,
            context,
            update.message.caption or "اقرأ محتوى الورقة أو السؤال في الصورة بدقة.",
            image_bytes,
        )
    except Exception as exc:
        log.exception("Photo download failed")
        await update.message.reply_text(f"تعذر قراءة الصورة: {str(exc)[:500]}")


async def document_solver(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await access_allowed(update, context):
        return
    document = update.message.document
    if not document or not (document.mime_type or "").startswith("image/"):
        await update.message.reply_text(
            "حالياً أرسل صورة الورقة كصورة مباشرة، أو أرسل النص في رسالة."
        )
        return

    try:
        telegram_file = await context.bot.get_file(document.file_id)
        image_bytes = bytes(await telegram_file.download_as_bytearray())
        await process_question(
            update.message,
            context,
            update.message.caption or "اقرأ هذه الورقة ونظّم محتواها.",
            image_bytes,
        )
    except Exception as exc:
        log.exception("Document image download failed")
        await update.message.reply_text(f"تعذر قراءة الملف: {str(exc)[:500]}")


async def show_admin_panel(message, edit=False):
    total = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    today = db.execute(
        "SELECT COUNT(*) FROM users WHERE joined_at LIKE ?",
        (datetime.now(timezone.utc).date().isoformat() + "%",),
    ).fetchone()[0]
    channels = db.execute("SELECT COUNT(*) FROM required_channels").fetchone()[0]
    text = (
        f"👑 لوحة تحكم NOVA EDU\n👥 إجمالي المستخدمين: {total}"
        f"\n🆕 مستخدمو اليوم: {today}\n📢 قنوات الاشتراك: {channels}"
        f"\n🛠 الصيانة: {'مفعلة' if setting('maintenance','0') == '1' else 'متوقفة'}"
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 الإحصائيات", callback_data="adm:stats"),
         InlineKeyboardButton("📢 إدارة الاشتراك", callback_data="adm:channels")],
        [InlineKeyboardButton("🛠 تشغيل/إيقاف الصيانة", callback_data="adm:maintenance")],
        [InlineKeyboardButton("📣 إذاعة رسالة", callback_data="adm:broadcast")],
        [InlineKeyboardButton("🚫 حظر", callback_data="adm:ban"),
         InlineKeyboardButton("✅ فك حظر", callback_data="adm:unban")],
        [InlineKeyboardButton("💾 نسخة احتياطية", callback_data="adm:backup")],
        [InlineKeyboardButton("🏠 الرئيسية", callback_data="adm:menu")],
    ])
    if edit:
        await message.edit_text(text, reply_markup=markup)
    else:
        await message.reply_text(text, reply_markup=markup)


async def admin_action(query, context, action):
    if action == "menu":
        await query.edit_message_text("القائمة الرئيسية:", reply_markup=main_menu(query.from_user.id))
    elif action == "stats":
        total = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        solutions = db.execute("SELECT COUNT(*) FROM solutions").fetchone()[0]
        ratings = db.execute("SELECT COUNT(*) FROM feedback").fetchone()[0]
        banned = db.execute("SELECT COUNT(*) FROM banned_users").fetchone()[0]
        await query.edit_message_text(
            f"📊 المستخدمون: {total}\nالحلول: {solutions}\nالتقييمات: {ratings}\nالمحظورون: {banned}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("رجوع", callback_data="admin:home")]]),
        )
    elif action == "channels":
        rows = db.execute("SELECT chat_id,invite_link FROM required_channels").fetchall()
        listing = "\n".join(f"{r['chat_id']} — {r['invite_link']}" for r in rows) or "لا توجد قنوات."
        await query.edit_message_text(
            "📢 الاشتراك الإجباري\n" + listing +
            "\nإضافة: /addchannel @channel https://t.me/link\nحذف: /delchannel @channel",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("رجوع", callback_data="admin:home")]]),
        )
    elif action == "maintenance":
        set_setting("maintenance", "0" if setting("maintenance", "0") == "1" else "1")
        await show_admin_panel(query.message, edit=True)
    elif action in ("broadcast", "ban", "unban"):
        context.user_data["admin_mode"] = action
        await query.message.reply_text({
            "broadcast": "أرسل نص الإذاعة الآن.",
            "ban": "أرسل ID المستخدم للحظر.",
            "unban": "أرسل ID المستخدم لفك الحظر.",
        }[action])
    elif action == "backup":
        path = BACKUP_DIR / f"nova_edu_{datetime.now().strftime('%Y%m%d_%H%M%S')}.sqlite3"
        target = sqlite3.connect(path)
        db.backup(target)
        target.close()
        with open(path, "rb") as f:
            await query.message.reply_document(f, filename=path.name, caption="نسخة احتياطية للبيانات")


async def admin_text_handler(update, context):
    mode = context.user_data.pop("admin_mode", None)
    if not mode or not is_admin(update.effective_user.id):
        return False
    value = (update.message.text or "").strip()
    if mode == "broadcast":
        users = db.execute("SELECT user_id FROM users").fetchall()
        sent = 0
        for row in users:
            try:
                await context.bot.send_message(row["user_id"], value)
                sent += 1
            except Exception:
                pass
        await update.message.reply_text(f"تم إرسال الرسالة إلى {sent} مستخدم.")
    else:
        try:
            uid = int(value)
            if mode == "ban":
                db.execute("INSERT OR REPLACE INTO banned_users(user_id,reason) VALUES(?,?)", (uid, "حظر إداري"))
            else:
                db.execute("DELETE FROM banned_users WHERE user_id=?", (uid,))
            db.commit()
            await update.message.reply_text("تم تنفيذ الأمر.")
        except ValueError:
            await update.message.reply_text("أرسل ID صحيحًا.")
    return True


async def add_channel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if len(context.args) < 2:
        await update.message.reply_text("استخدم: /addchannel @channel https://t.me/link")
        return
    db.execute(
        "INSERT OR REPLACE INTO required_channels(chat_id,invite_link) VALUES(?,?)",
        (context.args[0], context.args[1]),
    )
    db.commit()
    await update.message.reply_text("تمت إضافة القناة. اجعل البوت مشرفًا فيها.")


async def delete_channel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text("استخدم: /delchannel @channel")
        return
    db.execute("DELETE FROM required_channels WHERE chat_id=?", (context.args[0],))
    db.commit()
    await update.message.reply_text("تم حذف القناة.")


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ هذه القائمة خاصة بالأدمن.")
        return
    track_user(update.effective_user)
    await show_admin_panel(update.message)


async def any_message_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user.id) and await admin_text_handler(update, context):
        return
    if not await access_allowed(update, context):
        return
    await process_question(update.message, context, update.message.text or "")


def main():
    if not BOT_TOKEN:
        raise ValueError("ضع توكن البوت في متغير البيئة BOT_TOKEN.")
    if not GROQ_API_KEY:
        raise ValueError("ضع مفتاح Groq API في متغير البيئة GROQ_API_KEY.")
    if not ADMIN_ID:
        raise ValueError("ضع Telegram ID الخاص بك في متغير البيئة ADMIN_ID.")

    telegram_request = HTTPXRequest(
        connection_pool_size=20,
        connect_timeout=30,
        read_timeout=120,
        write_timeout=120,
        pool_timeout=30,
    )
    app = Application.builder().token(BOT_TOKEN).request(telegram_request).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin))
    app.add_handler(CommandHandler("addchannel", add_channel))
    app.add_handler(CommandHandler("delchannel", delete_channel))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.PHOTO, photo_solver))
    app.add_handler(MessageHandler(filters.Document.IMAGE, document_solver))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, any_message_guard))

    log.info("NOVA EDU SMART NOTEBOOK STARTED")
    app.run_polling()


if __name__ == "__main__":
    main()
