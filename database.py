import sqlite3
from datetime import datetime

DB_PATH = "bot_data.db"


def get_connection() -> sqlite3.Connection:
    """اتصال به دیتابیس SQLite"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """ساخت جداول دیتابیس در صورت نبود + مهاجرت برای نسخه‌های قبلی"""
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS blocked_users (
                user_id   INTEGER PRIMARY KEY,
                blocked_at TEXT NOT NULL,
                reason    TEXT DEFAULT 'مسدود شده توسط ادمین'
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id   INTEGER,
                user_id     INTEGER NOT NULL,
                username    TEXT,
                text        TEXT,
                media_type  TEXT,
                category    TEXT,
                timestamp   TEXT NOT NULL,
                replied     INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS thread_links (
                bot_message_id INTEGER NOT NULL,
                user_id        INTEGER NOT NULL,
                thread_id      INTEGER NOT NULL,
                thread_type    TEXT NOT NULL DEFAULT 'admin',
                PRIMARY KEY (bot_message_id, user_id)
            )
        """)
        # کاربرانی که حداقل یک‌بار با ربات /start زده‌اند (برای اعتبارسنجی لینک ناشناس)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id    INTEGER PRIMARY KEY,
                username   TEXT,
                first_seen TEXT NOT NULL
            )
        """)
        # گفتگوهای ناشناس کاربر-به-کاربر (از طریق لینک اختصاصی)
        # عمداً متن پیام‌ها اینجا ذخیره نمی‌شود تا حریم خصوصی طرفین حفظ شود
        conn.execute("""
            CREATE TABLE IF NOT EXISTS link_threads (
                thread_id  INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id   INTEGER NOT NULL,
                sender_id  INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        # کد تصادفی و بی‌معنی برای هر کاربر — تا آیدی عددی واقعی هرگز داخل لینک قرار نگیرد
        conn.execute("""
            CREATE TABLE IF NOT EXISTS link_codes (
                code       TEXT PRIMARY KEY,
                user_id    INTEGER NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )
        """)
        # وضعیت «در انتظار نوشتن پیام ناشناس» — عمداً در دیتابیس نگه داشته می‌شود (نه در RAM)
        # تا در صورت ری‌استارت ربات بین کلیک روی لینک و نوشتن پیام، این وضعیت گم نشود
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_link_intents (
                user_id    INTEGER PRIMARY KEY,
                owner_id   INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        # مهاجرت ستون‌های جدید برای دیتابیس‌های قدیمی‌تر
        for stmt in [
            "ALTER TABLE messages ADD COLUMN thread_id INTEGER",
            "ALTER TABLE messages ADD COLUMN category TEXT",
            "ALTER TABLE thread_links ADD COLUMN thread_type TEXT NOT NULL DEFAULT 'admin'",
        ]:
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass
        # برای پیام‌های قدیمی که thread_id ندارند، خودشان را thread می‌کنیم
        conn.execute("UPDATE messages SET thread_id = id WHERE thread_id IS NULL")
        conn.commit()


# -------- users (برای قابلیت لینک ناشناس) --------

def upsert_user(user_id: int, username: str | None) -> None:
    """ثبت/به‌روزرسانی کاربر در جدول users (برای اعتبارسنجی صاحب لینک)"""
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO users (user_id, username, first_seen) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username = excluded.username",
            (user_id, username, datetime.now().isoformat())
        )
        conn.commit()


def user_exists(user_id: int) -> bool:
    """بررسی اینکه آیا کاربر حداقل یک‌بار با ربات شروع کرده (برای اعتبارسنجی لینک)"""
    with get_connection() as conn:
        row = conn.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return row is not None


# -------- blocked_users --------

def block_user(user_id: int, reason: str = "مسدود شده توسط ادمین") -> None:
    """مسدود کردن کاربر"""
    with get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO blocked_users (user_id, blocked_at, reason) VALUES (?, ?, ?)",
            (user_id, datetime.now().isoformat(), reason)
        )
        conn.commit()


def unblock_user(user_id: int) -> bool:
    """رفع مسدودیت کاربر — True اگر کاربر واقعاً مسدود بوده"""
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM blocked_users WHERE user_id = ?", (user_id,))
        conn.commit()
        return cur.rowcount > 0


def is_blocked(user_id: int) -> bool:
    """بررسی مسدود بودن کاربر"""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM blocked_users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return row is not None


def get_all_blocked() -> list[dict]:
    """لیست تمام کاربران مسدود شده"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT user_id, blocked_at, reason FROM blocked_users ORDER BY blocked_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


# -------- messages & threads --------

def save_message(
    user_id: int,
    username: str,
    text: str | None,
    media_type: str | None = None,
    category: str | None = None,
    thread_id: int | None = None,
) -> tuple[int, int]:
    """ذخیره پیام در دیتابیس.

    اگر thread_id داده نشود، یک گفتگوی (thread) جدید ساخته می‌شود.
    خروجی: (شماره پیام, شماره گفتگو)
    """
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO messages (thread_id, user_id, username, text, media_type, category, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (thread_id, user_id, username, text, media_type, category, datetime.now().isoformat())
        )
        new_id = cur.lastrowid
        if thread_id is None:
            conn.execute("UPDATE messages SET thread_id = ? WHERE id = ?", (new_id, new_id))
            thread_id = new_id
        conn.commit()
        return new_id, thread_id


def mark_thread_replied(thread_id: int) -> None:
    """علامت‌گذاری تمام پیام‌های یک گفتگو به عنوان پاسخ داده شده"""
    with get_connection() as conn:
        conn.execute("UPDATE messages SET replied = 1 WHERE thread_id = ?", (thread_id,))
        conn.commit()


def save_thread_link(bot_message_id: int, user_id: int, thread_id: int, thread_type: str = "admin") -> None:
    """ذخیره ارتباط بین پیام ارسالی ربات به کاربر و شماره گفتگو
    (برای تشخیص اینکه کاربر روی کدام گفتگو ریپلای می‌زند)
    thread_type: 'admin' برای گفتگوی کاربر-ادمین، 'link' برای گفتگوی ناشناس کاربر-به-کاربر"""
    with get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO thread_links (bot_message_id, user_id, thread_id, thread_type) "
            "VALUES (?, ?, ?, ?)",
            (bot_message_id, user_id, thread_id, thread_type)
        )
        conn.commit()


def get_thread_link(bot_message_id: int, user_id: int) -> dict | None:
    """گرفتن اطلاعات گفتگو از روی پیامی که کاربر به آن ریپلای کرده است
    خروجی: {"thread_id": int, "thread_type": "admin"|"link"} یا None"""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT thread_id, thread_type FROM thread_links WHERE bot_message_id = ? AND user_id = ?",
            (bot_message_id, user_id)
        ).fetchone()
        return {"thread_id": row["thread_id"], "thread_type": row["thread_type"]} if row else None


# -------- link_threads (گفتگوی ناشناس کاربر-به-کاربر) --------

def create_link_thread(owner_id: int, sender_id: int) -> int:
    """ساخت یک گفتگوی ناشناس جدید بین صاحب لینک و فرستنده. خروجی: شماره گفتگو"""
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO link_threads (owner_id, sender_id, created_at) VALUES (?, ?, ?)",
            (owner_id, sender_id, datetime.now().isoformat())
        )
        conn.commit()
        return cur.lastrowid


def get_or_create_link_thread(owner_id: int, sender_id: int) -> int:
    """اگر گفتگوی ناشناس بین این دو کاربر از قبل وجود داشته باشد همان را برمی‌گرداند،
    وگرنه یکی جدید می‌سازد. جلوگیری از ساخت چندین گفتگوی جدا برای یک مکالمه‌ی پیوسته."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT thread_id FROM link_threads WHERE owner_id = ? AND sender_id = ? "
            "ORDER BY thread_id DESC LIMIT 1",
            (owner_id, sender_id)
        ).fetchone()
        if row:
            return row["thread_id"]
    return create_link_thread(owner_id, sender_id)


def get_link_thread(thread_id: int) -> dict | None:
    """گرفتن اطلاعات یک گفتگوی ناشناس (صاحب لینک و فرستنده)"""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT owner_id, sender_id FROM link_threads WHERE thread_id = ?", (thread_id,)
        ).fetchone()
        return {"owner_id": row["owner_id"], "sender_id": row["sender_id"]} if row else None


def get_link_stats() -> dict:
    """آمار کلی گفتگوهای ناشناس کاربر-به-کاربر"""
    with get_connection() as conn:
        total_threads = conn.execute("SELECT COUNT(*) FROM link_threads").fetchone()[0]
        unique_owners = conn.execute("SELECT COUNT(DISTINCT owner_id) FROM link_threads").fetchone()[0]
        return {"total_threads": total_threads, "unique_owners": unique_owners}


# -------- link_codes (کد ناشناس به‌جای آیدی واقعی در لینک) --------

def get_or_create_link_code(user_id: int) -> str:
    """کد اختصاصی و غیرقابل‌حدس کاربر را برمی‌گرداند؛ اگر وجود نداشت می‌سازد.
    این کد جایگزین آیدی عددی واقعی در لینک اشتراک‌گذاری می‌شود تا آیدی کسی فاش نشود."""
    import secrets
    with get_connection() as conn:
        row = conn.execute("SELECT code FROM link_codes WHERE user_id = ?", (user_id,)).fetchone()
        if row:
            return row["code"]
        while True:
            code = secrets.token_urlsafe(9)
            exists = conn.execute("SELECT 1 FROM link_codes WHERE code = ?", (code,)).fetchone()
            if not exists:
                break
        conn.execute(
            "INSERT INTO link_codes (code, user_id, created_at) VALUES (?, ?, ?)",
            (code, user_id, datetime.now().isoformat())
        )
        conn.commit()
        return code


def resolve_link_code(code: str) -> int | None:
    """گرفتن آیدی واقعی کاربر از روی کد لینک؛ None اگر کد نامعتبر باشد"""
    with get_connection() as conn:
        row = conn.execute("SELECT user_id FROM link_codes WHERE code = ?", (code,)).fetchone()
        return row["user_id"] if row else None


# -------- pending_link_intents (وضعیت «در انتظار نوشتن پیام ناشناس»، پایدار در دیتابیس) --------

def set_pending_link_target(user_id: int, owner_id: int) -> None:
    """ثبت اینکه کاربر user_id در حال نوشتن یک پیام ناشناس برای owner_id است"""
    with get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO pending_link_intents (user_id, owner_id, created_at) VALUES (?, ?, ?)",
            (user_id, owner_id, datetime.now().isoformat())
        )
        conn.commit()


def get_pending_link_target(user_id: int) -> int | None:
    """گرفتن آیدی صاحب لینکی که کاربر user_id قرار است برایش پیام ناشناس بفرستد"""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT owner_id FROM pending_link_intents WHERE user_id = ?", (user_id,)
        ).fetchone()
        return row["owner_id"] if row else None


def clear_pending_link_target(user_id: int) -> None:
    """پاک کردن وضعیت «در انتظار نوشتن پیام ناشناس» برای یک کاربر"""
    with get_connection() as conn:
        conn.execute("DELETE FROM pending_link_intents WHERE user_id = ?", (user_id,))
        conn.commit()


def get_stats() -> dict:
    """آمار کلی ربات"""
    with get_connection() as conn:
        total_messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        unique_users = conn.execute("SELECT COUNT(DISTINCT user_id) FROM messages").fetchone()[0]
        blocked_count = conn.execute("SELECT COUNT(*) FROM blocked_users").fetchone()[0]
        unanswered = conn.execute("SELECT COUNT(*) FROM messages WHERE replied = 0").fetchone()[0]
        return {
            "total_messages": total_messages,
            "unique_users": unique_users,
            "blocked_count": blocked_count,
            "unanswered": unanswered,
        }


def get_category_stats() -> dict:
    """تعداد پیام‌ها به تفکیک دسته‌بندی"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT category, COUNT(*) as cnt FROM messages WHERE category IS NOT NULL GROUP BY category"
        ).fetchall()
        return {r["category"]: r["cnt"] for r in rows}
