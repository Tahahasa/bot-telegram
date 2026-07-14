import logging
import os
from collections import defaultdict
from datetime import datetime, timedelta

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ForceReply,
)
from telegram.error import Forbidden, BadRequest
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)

from config import BOT_TOKEN, ADMIN_IDS, MAX_MESSAGES_PER_MINUTE
from database import (
    init_db,
    block_user,
    unblock_user,
    is_blocked,
    get_all_blocked,
    save_message,
    mark_thread_replied,
    save_thread_link,
    get_thread_link,
    get_stats,
    get_category_stats,
    upsert_user,
    user_exists,
    create_link_thread,
    get_or_create_link_thread,
    get_link_thread,
    get_link_stats,
    get_or_create_link_code,
    resolve_link_code,
    set_pending_link_target,
    get_pending_link_target,
    clear_pending_link_target,
)

# -------- لاگ‌گیری --------
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
    handlers=[
        logging.FileHandler("bot.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# -------- فایل لاگ متنی همه‌ی پیام‌های رفت‌وبرگشت --------
# توجه: طبق درخواست، این فایل هم پیام‌های کاربر-ادمین و هم گفتگوهای ناشناس کاربر-به-کاربر را ذخیره می‌کند.
CHAT_LOG_PATH = "chat_log.txt"


def log_chat_message(category: str, thread_id: int, from_label: str, to_label: str, text: str) -> None:
    """ذخیره‌ی متن یک پیام در فایل لاگ متنی. بلافاصله flush و fsync می‌شود تا فایل همیشه به‌روز باشد."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = (
        f"[{timestamp}] {category} #{thread_id}\n"
        f"از: {from_label}   →   به: {to_label}\n"
        f"متن: {text}\n"
        f"{'-' * 50}\n"
    )
    try:
        with open(CHAT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
    except Exception as e:
        logger.error(f"خطا در نوشتن فایل لاگ پیام‌ها: {e}")


def is_admin(user_id: int) -> bool:
    """بررسی اینکه آیا کاربر یکی از ادمین‌هاست"""
    return user_id in ADMIN_IDS


# -------- دسته‌بندی پیام‌ها --------
CATEGORIES = {
    "suggestion": "💡 پیشنهاد",
    "criticism": "⚠️ انتقاد",
    "romantic": "❤️ عاشقانه",
    "question": "❓ سوال",
    "other": "✉️ سایر",
}


def category_keyboard() -> InlineKeyboardMarkup:
    """ساخت کیبورد انتخاب دسته‌بندی پیام"""
    items = list(CATEGORIES.items())
    rows = []
    for i in range(0, len(items), 2):
        pair = items[i:i + 2]
        rows.append([InlineKeyboardButton(label, callback_data=f"cat:{code}") for code, label in pair])
    return InlineKeyboardMarkup(rows)


BTN_MYLINK = "🔗 لینک ناشناس من"
BTN_HELP = "📖 راهنما"
BTN_ABOUT = "ℹ️ درباره ربات"

BTN_STATS = "📊 آمار"
BTN_GETLOG = "📄 دریافت فایل لاگ"
BTN_BLOCKED = "⛔ کاربران مسدود"
BTN_ADMINS = "👮 لیست ادمین‌ها"


def user_reply_keyboard() -> ReplyKeyboardMarkup:
    """کیبورد ثابت پایین صفحه برای کاربران عادی"""
    return ReplyKeyboardMarkup(
        [[BTN_MYLINK], [BTN_HELP, BTN_ABOUT]],
        resize_keyboard=True,
    )


def admin_reply_keyboard() -> ReplyKeyboardMarkup:
    """کیبورد ثابت پایین صفحه برای ادمین‌ها"""
    return ReplyKeyboardMarkup(
        [[BTN_STATS, BTN_GETLOG], [BTN_BLOCKED, BTN_ADMINS]],
        resize_keyboard=True,
    )


def admin_keyboard(user_id: int, thread_id: int) -> InlineKeyboardMarkup:
    """کیبورد استاندارد ادمین برای هر پیام (پاسخ / مسدود / رفع مسدودیت)"""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✉️ پاسخ", callback_data=f"reply:{user_id}:{thread_id}"),
            InlineKeyboardButton("⛔ مسدود", callback_data=f"block_confirm:{user_id}"),
        ],
        [InlineKeyboardButton("🔓 رفع مسدودیت", callback_data=f"unblock:{user_id}")],
    ])


async def build_user_link(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> str:
    """ساخت لینک اختصاصی پیام ناشناس برای یک کاربر (با کد بی‌معنی، نه آیدی واقعی)"""
    bot_username = context.bot.username
    code = get_or_create_link_code(user_id)
    return f"https://t.me/{bot_username}?start={code}"


async def notify_all_admins(context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup=None, exclude: int | None = None):
    """ارسال پیام به تمام ادمین‌ها (به‌جز ادمینی که exclude شده، اگر مشخص شده باشد)"""
    for admin_id in ADMIN_IDS:
        if admin_id == exclude:
            continue
        try:
            await context.bot.send_message(chat_id=admin_id, text=text, reply_markup=reply_markup)
        except Exception as e:
            logger.error(f"خطا در ارسال پیام به ادمین {admin_id}: {e}")


# -------- Rate Limiting (در RAM — فقط شمارنده موقت) --------
user_message_times: dict[int, list[datetime]] = defaultdict(list)


def is_rate_limited(user_id: int) -> bool:
    """بررسی اینکه آیا کاربر بیش از حد پیام فرستاده"""
    now = datetime.now()
    cutoff = now - timedelta(minutes=1)
    times = [t for t in user_message_times[user_id] if t > cutoff]
    user_message_times[user_id] = times
    if len(times) >= MAX_MESSAGES_PER_MINUTE:
        return True
    user_message_times[user_id].append(now)
    return False


# -------- /start --------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """خوشامدگویی به کاربر یا شروع ارسال پیام ناشناس از طریق لینک اختصاصی یک کاربر دیگر"""
    user = update.effective_user
    upsert_user(user.id, user.username)
    if is_blocked(user.id):
        return

    # ---- ورود از طریق لینک اختصاصی یک کاربر (t.me/bot?start=CODE) ----
    args = context.args
    if args:
        owner_id = resolve_link_code(args[0])
        if owner_id is None:
            await update.message.reply_text("⚠️ این لینک نامعتبره.")
            return
        if owner_id == user.id:
            await update.message.reply_text("این لینک خودته! نمی‌تونی برای خودت پیام ناشناس بفرستی 😄")
            return
        if is_admin(owner_id):
            await update.message.reply_text("⚠️ این لینک نامعتبره.")
            return
        if not user_exists(owner_id) or is_blocked(owner_id):
            await update.message.reply_text("⚠️ این لینک نامعتبره یا در دسترس نیست.")
            return
        set_pending_link_target(user.id, owner_id)
        await update.message.reply_text(
            "✉️ داری برای این کاربر یه پیام کاملاً ناشناس می‌فرستی.\n"
            "متن پیامت رو بنویس:",
            reply_markup=user_reply_keyboard(),
        )
        logger.info(f"کاربر {user.id} از طریق لینک کاربر {owner_id} وارد شد.")
        return

    if is_admin(user.id):
        await update.message.reply_text(
            "👮 سلام ادمین!\n"
            "از دکمه‌های پایین صفحه می‌تونی ربات رو مدیریت کنی.",
            reply_markup=admin_reply_keyboard(),
        )
        return

    clear_pending_link_target(user.id)

    await update.message.reply_text(
        "سلام ❤️\n"
        "پیامی که می‌خوای به صورت ناشناس بفرستی رو اینجا بنویس.\n"
        "بعد از فرستادن، دسته پیامت رو انتخاب کن تا برای ادمین ارسال شه.\n\n"
        "وقتی ادمین جواب داد، کافیه روی همون پیام Reply بزنی تا گفتگو ادامه پیدا کنه 💬\n\n"
        "🔗 با دکمه‌ی پایین صفحه هم می‌تونی لینک اختصاصی خودت رو بگیری تا بقیه هم بتونن برات پیام ناشناس بفرستن!",
        reply_markup=user_reply_keyboard(),
    )
    logger.info(f"کاربر {user.id} (@{user.username}) استارت زد.")


# -------- /mylink --------
async def mylink_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ارسال لینک اختصاصی پیام ناشناس به کاربر"""
    user = update.effective_user
    upsert_user(user.id, user.username)
    if is_blocked(user.id):
        return
    if is_admin(user.id):
        await update.message.reply_text("⚠️ ادمین‌ها فعلاً نمی‌تونن از قابلیت لینک ناشناس استفاده کنن.")
        return
    link = await build_user_link(context, user.id)
    await update.message.reply_text(
        "🔗 این لینک اختصاصی توئه:\n"
        f"{link}\n\n"
        "هر کسی از این لینک وارد بشه می‌تونه برات یه پیام کاملاً ناشناس بفرسته "
        "(هویتش هیچ‌وقت برات فاش نمی‌شه). می‌تونی بهش هم به همون شکل ناشناس جواب بدی.\n\n"
        "این لینک رو تو بیو، استوری یا هر جای دیگه‌ای که دوست داری به اشتراک بذار."
    )


# -------- راهنما / درباره ربات (هم برای دکمه، هم /menu) --------
HELP_TEXT = (
    "📖 راهنما:\n\n"
    "• پیامت رو بنویس\n"
    "• یکی از دسته‌ها رو انتخاب کن (پیشنهاد، انتقاد، عاشقانه، سوال، سایر)\n"
    "• پیام به صورت کامل ناشناس برای ادمین ارسال میشه\n"
    "• وقتی ادمین جواب داد، روی همون پیام Reply بزن تا گفتگو ادامه پیدا کنه\n\n"
    "🔗 با دکمه‌ی «لینک ناشناس من» یه لینک اختصاصی بگیر تا بقیه هم برات پیام ناشناس بفرستن؛ "
    "می‌تونی به همون شکل ناشناس جوابشون رو هم بدی."
)
ABOUT_TEXT = "ℹ️ این ربات یک سیستم چت ناشناس است. پیام‌هایت بدون مشخصات شخصی برای ادمین ارسال می‌شود ❤️"


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT)


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(ABOUT_TEXT)


# -------- /menu --------
async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """نمایش منوی دکمه‌ای ربات"""
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 لینک ناشناس من", callback_data="menu:mylink")],
        [InlineKeyboardButton("📖 راهنما", callback_data="menu:help")],
        [InlineKeyboardButton("ℹ️ درباره ربات", callback_data="menu:about")],
    ])
    await update.message.reply_text("📋 منو:", reply_markup=keyboard)


# -------- /stats (فقط ادمین) --------
async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """نمایش آمار ربات به ادمین"""
    if not is_admin(update.effective_user.id):
        return
    s = get_stats()
    text = (
        "📊 آمار ربات\n\n"
        f"📩 کل پیام‌ها: {s['total_messages']}\n"
        f"👥 کاربران منحصربه‌فرد: {s['unique_users']}\n"
        f"⛔ کاربران مسدود: {s['blocked_count']}\n"
        f"📭 پیام‌های بی‌پاسخ: {s['unanswered']}\n"
    )
    cat_stats = get_category_stats()
    if cat_stats:
        text += "\n🏷 دسته‌بندی پیام‌ها:\n"
        for code, cnt in cat_stats.items():
            text += f"{CATEGORIES.get(code, code)}: {cnt}\n"

    link_stats = get_link_stats()
    text += (
        "\n🔗 پیام ناشناس کاربر-به-کاربر:\n"
        f"گفتگوهای شروع‌شده: {link_stats['total_threads']}\n"
        f"کاربرانی که لینک‌شون استفاده شده: {link_stats['unique_owners']}\n"
    )
    await update.message.reply_text(text)


# -------- /blocked (فقط ادمین) --------
async def blocked_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """لیست کاربران مسدود"""
    if not is_admin(update.effective_user.id):
        return
    blocked = get_all_blocked()
    if not blocked:
        await update.message.reply_text("هیچ کاربری مسدود نشده ✅")
        return
    lines = ["⛔ کاربران مسدود شده:\n"]
    for b in blocked:
        lines.append(f"🆔 {b['user_id']} — {b['blocked_at'][:10]}")
    await update.message.reply_text("\n".join(lines))


# -------- /unblock (فقط ادمین) --------
async def unblock_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """رفع مسدودیت با دستور /unblock user_id"""
    if not is_admin(update.effective_user.id):
        return
    args = context.args
    if not args or not args[0].isdigit():
        await update.message.reply_text("فرمت صحیح:\n/unblock 123456789")
        return
    uid = int(args[0])
    if unblock_user(uid):
        await update.message.reply_text(f"✅ کاربر {uid} از مسدودیت خارج شد.")
        logger.info(f"ادمین کاربر {uid} را آنبلاک کرد.")
    else:
        await update.message.reply_text(f"⚠️ کاربر {uid} در لیست مسدودها نبود.")


# -------- /getlog (فقط ادمین) --------
async def getlog_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ارسال فایل لاگ متنی کامل پیام‌ها برای ادمین"""
    if not is_admin(update.effective_user.id):
        return
    if not os.path.exists(CHAT_LOG_PATH) or os.path.getsize(CHAT_LOG_PATH) == 0:
        await update.message.reply_text("هنوز پیامی ثبت نشده.")
        return
    try:
        with open(CHAT_LOG_PATH, "rb") as f:
            await update.message.reply_document(document=f, filename=CHAT_LOG_PATH)
    except Exception as e:
        logger.error(f"خطا در ارسال فایل لاگ: {e}")
        await update.message.reply_text(f"⚠️ خطا در ارسال فایل لاگ: {e}")


# -------- /admins (فقط ادمین) --------
async def admins_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """نمایش لیست ادمین‌های فعلی ربات"""
    if not is_admin(update.effective_user.id):
        return
    lines = ["👮 ادمین‌های فعلی ربات:\n"]
    for admin_id in ADMIN_IDS:
        lines.append(f"🆔 {admin_id}")
    lines.append(
        "\nبرای افزودن یا حذف ادمین، متغیر ADMIN_IDS را در تنظیمات Railway "
        "ویرایش کن (آیدی‌های عددی را با کاما جدا کن)."
    )
    await update.message.reply_text("\n".join(lines))


# -------- نگاشت دکمه‌های ثابت پایین صفحه به توابع مربوطه --------
USER_BUTTON_HANDLERS = {
    BTN_MYLINK: mylink_command,
    BTN_HELP: help_command,
    BTN_ABOUT: about_command,
}
ADMIN_BUTTON_HANDLERS = {
    BTN_STATS: stats_command,
    BTN_GETLOG: getlog_command,
    BTN_BLOCKED: blocked_command,
    BTN_ADMINS: admins_command,
}


# -------- پیام متنی کاربران --------
async def user_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """دریافت پیام متنی از کاربر — ادامه گفتگو یا شروع گفتگوی جدید با دسته‌بندی"""
    user = update.effective_user
    text = update.message.text

    # ---- اگر کاربر «در انتظار نوشتن پیام ناشناس» برای صاحب یه لینک بود، اولویت با همینه ----
    # (این وضعیت در دیتابیس نگه داشته می‌شود، نه در RAM، تا با ری‌استارت ربات گم نشود)
    # ---- دکمه‌های ثابت پایین صفحه (هم ادمین، هم کاربر عادی) — همیشه اولویت دارند تا کاربر بتونه از هر حالتی خارج شه ----
    if is_admin(user.id):
        handler = ADMIN_BUTTON_HANDLERS.get(text)
        if handler:
            clear_pending_link_target(user.id)
            await handler(update, context)
        return

    handler = USER_BUTTON_HANDLERS.get(text)
    if handler:
        clear_pending_link_target(user.id)
        await handler(update, context)
        return

    # ---- اگر کاربر «در حال گفتگوی ناشناس» با صاحب یه لینک بود، ادامه بده ----
    # این وضعیت «چسبنده» است: تا وقتی کاربر با یه دکمه یا /start جدید ازش خارج نشه،
    # هر پیامی که بفرسته برای همون صاحب لینک ارسال می‌شه (نه پیش ادمین)
    pending_owner_id = get_pending_link_target(user.id)
    if pending_owner_id:
        if is_blocked(user.id):
            await update.message.reply_text("⛔ شما توسط ادمین مسدود شده‌اید.")
            return
        upsert_user(user.id, user.username)
        await send_link_message(update, context, sender_id=user.id, owner_id=pending_owner_id, text=text)
        return

    if is_blocked(user.id):
        await update.message.reply_text("⛔ شما توسط ادمین مسدود شده‌اید.")
        return
    if is_rate_limited(user.id):
        await update.message.reply_text(
            "⚠️ خیلی سریع پیام می‌فرستی! لطفاً چند لحظه صبر کن."
        )
        return

    upsert_user(user.id, user.username)
    username = user.username or "NoUsername"

    # آیا این پیام ادامه‌ی یک گفتگوی قبلیه؟ (ریپلای به جواب ادمین یا ریپلای در گفتگوی ناشناس لینک)
    reply_to = update.message.reply_to_message
    link_info = get_thread_link(reply_to.message_id, user.id) if reply_to else None

    if link_info and link_info["thread_type"] == "link":
        # ادامه گفتگوی ناشناس کاربر-به-کاربر
        await continue_link_thread(update, context, user_id=user.id, thread_id=link_info["thread_id"], text=text)
        return

    thread_id = link_info["thread_id"] if link_info else None

    if thread_id:
        # ادامه گفتگو با ادمین — نیازی به دسته‌بندی نیست
        _, thread_id = save_message(user.id, username, text, media_type="text", thread_id=thread_id)
        msg = (
            f"💬 پاسخ جدید در گفتگو #{thread_id}\n\n"
            f"👤 @{username} | 🆔 {user.id}\n\n"
            f"✉️ متن:\n{text}"
        )
        await notify_all_admins(context, msg, reply_markup=admin_keyboard(user.id, thread_id))
        log_chat_message("ADMIN-THREAD", thread_id, f"کاربر {user.id} (@{username})", "ادمین‌ها", text)
        await update.message.reply_text("✅ پاسخ شما در ادامه گفتگو ارسال شد.")
        logger.info(f"پیام جدید در گفتگو #{thread_id} از کاربر {user.id}.")
        return

    # پیام جدید — اول دسته‌بندی کن
    context.user_data["pending_message"] = {"text": text}
    await update.message.reply_text(
        "این پیام رو در چه دسته‌ای قرار می‌دی؟",
        reply_markup=category_keyboard(),
    )


# -------- گفتگوی ناشناس کاربر-به-کاربر (از طریق لینک اختصاصی) --------
async def send_link_message(update: Update, context: ContextTypes.DEFAULT_TYPE, sender_id: int, owner_id: int, text: str) -> None:
    """ارسال اولین پیام ناشناس به صاحب لینک و شروع یک گفتگوی جدید"""
    if is_blocked(owner_id):
        await update.message.reply_text("⚠️ ارسال پیام به این کاربر امکان‌پذیر نیست.")
        return
    thread_id = get_or_create_link_thread(owner_id, sender_id)
    try:
        sent = await context.bot.send_message(
            chat_id=owner_id,
            text=(
                "📩 یک پیام ناشناس جدید دریافت کردی:\n\n"
                f"{text}\n\n"
                "💬 برای پاسخ (کاملاً ناشناس)، روی همین پیام Reply بزن."
            ),
        )
        save_thread_link(sent.message_id, owner_id, thread_id, thread_type="link")
        log_chat_message("LINK-THREAD", thread_id, f"کاربر {sender_id}", f"کاربر {owner_id} (صاحب لینک)", text)
        await update.message.reply_text(
            "✅ پیامت به صورت کاملاً ناشناس ارسال شد.\n"
            "هر پیام دیگه‌ای هم از الان بفرستی، برای همین شخص میره. "
            "برای خروج از این حالت، یکی از دکمه‌های پایین صفحه رو بزن."
        )
        logger.info(f"گفتگوی ناشناس #{thread_id}: پیام از {sender_id} به {owner_id} ارسال شد.")
    except Forbidden:
        await update.message.reply_text("⚠️ این کاربر ربات رو بلاک کرده و پیام نرسید.")
        logger.warning(f"کاربر {owner_id} ربات را بلاک کرده (ارسال لینک ناشناس).")
    except BadRequest as e:
        await update.message.reply_text(f"⚠️ خطا در ارسال پیام: {e}")
        logger.error(f"BadRequest در ارسال پیام لینک ناشناس به {owner_id}: {e}")


async def continue_link_thread(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, thread_id: int, text: str) -> None:
    """ارسال پاسخ در یک گفتگوی ناشناس موجود (از هر دو طرف)"""
    pair = get_link_thread(thread_id)
    if not pair:
        await update.message.reply_text("⚠️ این گفتگو دیگر معتبر نیست.")
        return
    other_id = pair["sender_id"] if user_id == pair["owner_id"] else pair["owner_id"]
    if is_blocked(other_id):
        await update.message.reply_text("⚠️ ارسال پیام در این گفتگو امکان‌پذیر نیست.")
        return
    try:
        sent = await context.bot.send_message(
            chat_id=other_id,
            text=(
                "✉️ پاسخ جدید (ناشناس):\n\n"
                f"{text}\n\n"
                "💬 برای ادامه گفتگو، روی همین پیام Reply بزن."
            ),
        )
        save_thread_link(sent.message_id, other_id, thread_id, thread_type="link")
        log_chat_message("LINK-THREAD", thread_id, f"کاربر {user_id}", f"کاربر {other_id}", text)
        await update.message.reply_text("✅ پاسخت ارسال شد.")
        logger.info(f"گفتگوی ناشناس #{thread_id}: پاسخ از {user_id} به {other_id} ارسال شد.")
    except Forbidden:
        await update.message.reply_text("⚠️ طرف مقابل ربات رو بلاک کرده و پیام نرسید.")
    except BadRequest as e:
        await update.message.reply_text(f"⚠️ خطا در ارسال پیام: {e}")
        logger.error(f"BadRequest در ادامه گفتگوی ناشناس #{thread_id}: {e}")


# -------- پیام مدیا (عکس، ویس، ویدیو، فایل) --------
async def user_media_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """دریافت مدیا از کاربر و forward به همه ادمین‌ها"""
    user = update.effective_user
    if is_admin(user.id):
        return
    if is_blocked(user.id):
        await update.message.reply_text("⛔ شما توسط ادمین مسدود شده‌اید.")
        return
    if is_rate_limited(user.id):
        await update.message.reply_text("⚠️ خیلی سریع پیام می‌فرستی! لطفاً صبر کن.")
        return

    upsert_user(user.id, user.username)
    username = user.username or "NoUsername"

    if update.message.photo:
        media_type = "photo"
    elif update.message.voice:
        media_type = "voice"
    elif update.message.video:
        media_type = "video"
    elif update.message.document:
        media_type = "document"
    else:
        media_type = "other"

    caption = update.message.caption or ""

    reply_to = update.message.reply_to_message
    link_info = get_thread_link(reply_to.message_id, user.id) if reply_to else None

    if link_info and link_info["thread_type"] == "link":
        await update.message.reply_text(
            "⚠️ در گفتگوی ناشناس فقط ارسال پیام متنی پشتیبانی می‌شه، لطفاً متن بفرست."
        )
        return

    existing_thread_id = link_info["thread_id"] if link_info else None
    is_continuation = existing_thread_id is not None

    _, thread_id = save_message(
        user.id, username, caption or f"[{media_type}]",
        media_type=media_type, thread_id=existing_thread_id
    )

    if is_continuation:
        header = (
            f"💬 پاسخ جدید (مدیا) در گفتگو #{thread_id}\n"
            f"👤 @{username} | 🆔 {user.id}\nنوع: {media_type}"
        )
    else:
        header = (
            f"📩 پیام جدید (مدیا) — گفتگو #{thread_id}\n"
            f"👤 @{username} | 🆔 {user.id}\nنوع: {media_type}"
        )

    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(chat_id=admin_id, text=header)
            await update.message.forward(chat_id=admin_id)
            await context.bot.send_message(
                chat_id=admin_id, text="⬆️ پیام بالا", reply_markup=admin_keyboard(user.id, thread_id)
            )
        except Exception as e:
            logger.error(f"خطا در forward مدیا به ادمین {admin_id}: {e}")

    log_chat_message(
        "ADMIN-THREAD", thread_id, f"کاربر {user.id} (@{username})", "ادمین‌ها",
        caption or f"[فایل {media_type}]"
    )
    await update.message.reply_text("✅ پیام شما به صورت ناشناس ارسال شد.")


# -------- دکمه‌ها --------
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مدیریت کلیک روی دکمه‌های شیشه‌ای"""
    query = update.callback_query
    await query.answer()

    data = query.data
    parts = data.split(":")
    action = parts[0]

    # ---- منو (برای همه کاربران) ----
    if action == "menu":
        section = parts[1]
        if section == "help":
            await query.message.reply_text(HELP_TEXT)
        elif section == "mylink":
            if is_admin(query.from_user.id):
                await query.message.reply_text("⚠️ ادمین‌ها فعلاً نمی‌تونن از قابلیت لینک ناشناس استفاده کنن.")
                return
            link = await build_user_link(context, query.from_user.id)
            await query.message.reply_text(
                "🔗 این لینک اختصاصی توئه:\n"
                f"{link}\n\n"
                "هر کسی از این لینک وارد بشه می‌تونه برات یه پیام کاملاً ناشناس بفرسته."
            )
        else:
            await query.message.reply_text(ABOUT_TEXT)
        return

    # ---- انتخاب دسته‌بندی پیام جدید (برای کاربر فرستنده) ----
    if action == "cat":
        code = parts[1]
        pending = context.user_data.get("pending_message")
        if not pending:
            await query.edit_message_text("⚠️ این پیام منقضی شده. لطفاً پیام جدیدی بفرست.")
            return
        user = query.from_user
        username = user.username or "NoUsername"
        text = pending["text"]
        _, thread_id = save_message(user.id, username, text, media_type="text", category=code)
        label = CATEGORIES.get(code, "✉️ سایر")
        admin_msg = (
            f"📩 پیام جدید — گفتگو #{thread_id}\n"
            f"🏷 دسته: {label}\n\n"
            f"👤 @{username} | 🆔 {user.id}\n\n"
            f"✉️ متن:\n{text}"
        )
        await notify_all_admins(context, admin_msg, reply_markup=admin_keyboard(user.id, thread_id))
        log_chat_message("ADMIN-THREAD", thread_id, f"کاربر {user.id} (@{username})", "ادمین‌ها", text)
        await query.edit_message_text(f"✅ پیام شما (دسته: {label}) به صورت ناشناس ارسال شد.")
        context.user_data.pop("pending_message", None)
        logger.info(f"پیام #{thread_id} (دسته: {code}) از کاربر {user.id} دریافت شد.")
        return

    # ---- از این به بعد فقط ادمین‌ها ----
    if not is_admin(query.from_user.id):
        return

    if action == "reply":
        user_id = int(parts[1])
        thread_id = int(parts[2])
        context.user_data["pending_reply"] = {"user_id": user_id, "thread_id": thread_id}
        sent = await query.message.reply_text(
            f"✏️ پاسخ به گفتگو #{thread_id} را بنویسید:",
            reply_markup=ForceReply(selective=True),
        )
        context.user_data["force_reply_msg_id"] = sent.message_id

    elif action == "block_confirm":
        user_id = int(parts[1])
        confirm_keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ بله، مسدود کن", callback_data=f"block:{user_id}"),
                InlineKeyboardButton("❌ انصراف", callback_data="cancel"),
            ]
        ])
        await query.message.reply_text(
            f"⚠️ آیا مطمئنی که می‌خوای کاربر {user_id} را مسدود کنی؟",
            reply_markup=confirm_keyboard,
        )

    elif action == "block":
        user_id = int(parts[1])
        block_user(user_id)
        await query.message.reply_text(f"⛔ کاربر {user_id} مسدود شد.")
        logger.info(f"ادمین {query.from_user.id} کاربر {user_id} را مسدود کرد.")
        await notify_all_admins(
            context, f"ℹ️ کاربر {user_id} توسط ادمین دیگری مسدود شد.", exclude=query.from_user.id
        )

    elif action == "unblock":
        user_id = int(parts[1])
        if unblock_user(user_id):
            await query.message.reply_text(f"✅ مسدودیت کاربر {user_id} برداشته شد.")
            await notify_all_admins(
                context, f"ℹ️ مسدودیت کاربر {user_id} توسط ادمین دیگری برداشته شد.", exclude=query.from_user.id
            )
        else:
            await query.message.reply_text(f"ℹ️ کاربر {user_id} مسدود نبود.")

    elif action == "cancel":
        await query.message.reply_text("❌ عملیات لغو شد.")


# -------- پاسخ ادمین (reply به ForceReply) --------
async def admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ارسال پاسخ ادمین به کاربر و فعال‌سازی قابلیت ادامه گفتگو"""
    if not is_admin(update.effective_user.id):
        return

    pending = context.user_data.get("pending_reply")
    force_reply_msg_id = context.user_data.get("force_reply_msg_id")

    reply_to = update.message.reply_to_message
    if not pending or not reply_to or reply_to.message_id != force_reply_msg_id:
        return

    user_id = pending["user_id"]
    thread_id = pending["thread_id"]
    text = update.message.text
    replying_admin_id = update.effective_user.id

    try:
        sent = await context.bot.send_message(
            chat_id=user_id,
            text=(
                f"✉️ جواب پیامت رسید:\n\n{text}\n\n"
                f"💬 برای ادامه گفتگو، روی همین پیام Reply بزن."
            ),
        )
        save_thread_link(sent.message_id, user_id, thread_id)
        mark_thread_replied(thread_id)
        log_chat_message("ADMIN-THREAD", thread_id, f"ادمین {replying_admin_id}", f"کاربر {user_id}", text)
        await update.message.reply_text("✅ پاسخ ارسال شد.")
        logger.info(f"ادمین {replying_admin_id} به گفتگو #{thread_id} (کاربر {user_id}) پاسخ داد.")
        # اطلاع به سایر ادمین‌ها که این گفتگو پاسخ داده شده، تا پاسخ تکراری نفرستند
        await notify_all_admins(
            context,
            f"ℹ️ گفتگو #{thread_id} توسط ادمین دیگری پاسخ داده شد.",
            exclude=replying_admin_id,
        )
    except Forbidden:
        await update.message.reply_text("⚠️ کاربر ربات را بلاک کرده و پیام نرسید.")
        logger.warning(f"کاربر {user_id} ربات را بلاک کرده.")
    except BadRequest as e:
        await update.message.reply_text(f"⚠️ خطا در ارسال: {e}")
        logger.error(f"BadRequest برای کاربر {user_id}: {e}")
    finally:
        context.user_data.pop("pending_reply", None)
        context.user_data.pop("force_reply_msg_id", None)


# -------- اجرای ربات --------
def main() -> None:
    init_db()
    logger.info("ربات در حال راه‌اندازی...")
    logger.info(f"ادمین‌های فعال: {ADMIN_IDS}")

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    # دستورات
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("mylink", mylink_command))
    app.add_handler(CommandHandler("menu", menu_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("getlog", getlog_command))
    app.add_handler(CommandHandler("blocked", blocked_command))
    app.add_handler(CommandHandler("unblock", unblock_command))
    app.add_handler(CommandHandler("admins", admins_command))

    # پاسخ ادمین — باید قبل از user_text_message باشد
    app.add_handler(MessageHandler(filters.REPLY & filters.TEXT & filters.User(user_id=ADMIN_IDS), admin_reply))

    # پیام متنی کاربران
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, user_text_message))

    # پیام مدیا
    app.add_handler(MessageHandler(
        filters.PHOTO | filters.VOICE | filters.VIDEO | filters.Document.ALL,
        user_media_message
    ))

    # دکمه‌ها
    app.add_handler(CallbackQueryHandler(button_handler))

    logger.info("ربات با موفقیت راه‌اندازی شد ✅")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
