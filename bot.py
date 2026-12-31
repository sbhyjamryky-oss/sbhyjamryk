# -*- coding: utf-8 -*-
"""
WARD Hosting v3 — نظام استضافة بوتات ومواقع للمالك فقط
يدعم: ملفات مفردة (.py/.php/.js) + مشاريع كاملة (ZIP)
"""

import asyncio
import os
import re
import sqlite3
import logging
import shutil
import json
import uuid
import zipfile
import html as html_module
import time as _time_module
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, List
from contextlib import asynccontextmanager

import aiofiles
from aiogram import Bot, Dispatcher, types
from aiogram.contrib.fsm_storage.memory import MemoryStorage
from aiogram.dispatcher import FSMContext
from aiogram.dispatcher.filters.state import State, StatesGroup
from aiogram.dispatcher.middlewares import BaseMiddleware
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, InputFile

# ============================================================
# الإعدادات
# ============================================================
BOT_TOKEN = "7630173401:AAGu58-KQK0qkEHKtu-UGpl6ItooV1EiZ8M"
OWNER_ID = 1489001988
DEVELOPER_USERNAME = "S3s_a"

BASE_DIR = Path(__file__).parent
UPLOADS_DIR = BASE_DIR / "uploads"
BOTS_DIR = UPLOADS_DIR / "bots"
SITES_DIR = UPLOADS_DIR / "sites"
LOGS_DIR = BASE_DIR / "logs"
BACKUPS_DIR = BASE_DIR / "backups"
DB_PATH = BASE_DIR / "ward_host.db"

for d in [UPLOADS_DIR, BOTS_DIR, SITES_DIR, LOGS_DIR, BACKUPS_DIR]:
    d.mkdir(parents=True, exist_ok=True)

SITE_HOST_DEFAULT = "http://localhost:8082"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(BASE_DIR / "bot.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("ward_host")

AI_SYSTEM_PROMPT = (
    "أنت WARD-AI، مساعد تقني متخصص بتشخيص أخطاء بوتات تيليجرام المبنية "
    "بلغة Python أو PHP أو JavaScript. لديك سجل الخطأ الكامل. "
    "اشرح المشكلة بوضوح ودقة بالعربية، وقدّم مثالاً عملياً على الحل. "
    "إذا كان الحل يتطلب تعديل كود، ضع الكود المقترح دائماً داخل code block "
    "منسّق. كن مختصراً ومباشراً، لا تتجاوز 400 كلمة."
)

# ============================================================
# قاعدة البيانات
# ============================================================
def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@asynccontextmanager
async def db_cursor():
    conn = get_db()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


async def init_db():
    async with db_cursor() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_type TEXT DEFAULT 'python',
                status TEXT DEFAULT 'stopped',
                bot_token TEXT,
                run_file TEXT,
                project_dir TEXT,
                project_type TEXT DEFAULT 'single',
                created_at TEXT DEFAULT (datetime('now')),
                last_error TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                site_url TEXT,
                status TEXT DEFAULT 'active',
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                details TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS project_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id INTEGER NOT NULL,
                file_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                size_bytes INTEGER DEFAULT 0,
                added_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute("UPDATE bots SET status = 'stopped' WHERE status = 'running'")
        logger.info("Database initialized ✓")


# ============================================================
# دوال مساعدة عامة
# ============================================================
def is_owner(user_id: int) -> bool:
    return user_id == OWNER_ID


async def log_activity(action: str, details: str = ""):
    async with db_cursor() as conn:
        conn.execute(
            "INSERT INTO activity_log (action, details) VALUES (?, ?)",
            (action, details)
        )


async def get_config(key: str, default: Optional[str] = None) -> Optional[str]:
    async with db_cursor() as conn:
        row = conn.execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


async def set_config(key: str, value: str):
    async with db_cursor() as conn:
        conn.execute(
            "INSERT INTO config (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value)
        )


def sanitize_html(text: str, max_len: int = 4000) -> str:
    if text is None:
        return ""
    safe = html_module.escape(str(text), quote=False)
    if len(safe) > max_len:
        safe = safe[:max_len] + "\n…"
    return safe


def mask_token(token: Optional[str]) -> str:
    if not token:
        return "غير محدد"
    if len(token) <= 14:
        return token
    return f"{token[:8]}…{token[-4:]}"


async def safe_send(chat_id: int, text: str, reply_markup=None, parse_mode="HTML"):
    for attempt in (1, 2):
        try:
            await bot.send_message(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)
            return True
        except Exception as e:
            logger.warning(f"safe_send attempt {attempt}: {e}")
            if attempt == 1:
                await asyncio.sleep(1.5)
    try:
        await bot.send_message(chat_id, text[:4000], parse_mode=None)
        return True
    except Exception:
        return False


def format_uptime(seconds: float) -> str:
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts = []
    if days: parts.append(f"{days} يوم")
    if hours: parts.append(f"{hours} ساعة")
    if mins: parts.append(f"{mins} دقيقة")
    if secs or not parts: parts.append(f"{secs} ثانية")
    return " و ".join(parts)


# ============================================================
# البوت والـ Dispatcher
# ============================================================
storage = MemoryStorage()
bot = Bot(token=BOT_TOKEN, parse_mode=types.ParseMode.HTML)
dp = Dispatcher(bot, storage=storage)


@dp.errors_handler()
async def global_error_handler(update: types.Update, exception: Exception):
    logger.error(f"Unhandled error: {exception}", exc_info=True)
    try:
        if update.callback_query and update.callback_query.message:
            await bot.send_message(
                update.callback_query.message.chat.id,
                "⚠️ صار خطأ: " + sanitize_html(str(exception), 300)
            )
        elif update.message:
            await bot.send_message(update.message.chat.id, "⚠️ صار خطأ غير متوقع.")
    except Exception:
        pass
    return True


class OwnerOnlyMiddleware(BaseMiddleware):
    async def on_pre_process_message(self, message: types.Message, data: dict):
        if not is_owner(message.from_user.id):
            await message.answer("⛔ هذا البوت خاص.")
            raise Exception("Not owner")

    async def on_pre_process_callback_query(self, callback: types.CallbackQuery, data: dict):
        if not is_owner(callback.from_user.id):
            await callback.answer("⛔ غير مصرح", show_alert=True)
            raise Exception("Not owner")


dp.middleware.setup(OwnerOnlyMiddleware())


# ============================================================
# الحالات (FSM)
# ============================================================
class UploadBotState(StatesGroup):
    waiting_file = State()

class UploadProjectState(StatesGroup):
    waiting_zip = State()

class UploadSiteState(StatesGroup):
    waiting_file = State()

class ChangeTokenState(StatesGroup):
    waiting_token = State()

class ChangeRunFileState(StatesGroup):
    waiting_run_file = State()

class ChangeOwnerIdState(StatesGroup):
    waiting_owner_id = State()

class AskAIState(StatesGroup):
    waiting_question = State()

class FindReplaceOldState(StatesGroup):
    waiting_old = State()
    waiting_new = State()

class SetSiteIPState(StatesGroup):
    waiting_url = State()

class AddAIKeyState(StatesGroup):
    waiting_key = State()

class ProjectEditState(StatesGroup):
    waiting_choice = State()
    waiting_content = State()
    waiting_upload = State()
    waiting_download = State()





# ============================================================
# لوحات المفاتيح
# ============================================================
def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📤 رفع بوت", callback_data="upload_bot", style="success"),
            InlineKeyboardButton(text="📦 رفع مشروع ZIP", callback_data="upload_project", style="success"),
        ],
        [
            InlineKeyboardButton(text="🌐 رفع موقع", callback_data="upload_site", style="success"),
            InlineKeyboardButton(text="🤖 بوتاتي", callback_data="my_bots", style="primary"),
        ],
        [
            InlineKeyboardButton(text="📁 مواقعي", callback_data="my_sites", style="primary"),
            InlineKeyboardButton(text="📊 إحصائيات", callback_data="stats", style="primary"),
        ],
        [
            InlineKeyboardButton(text="📜 سجل العمليات", callback_data="activity_log", style="primary"),
            InlineKeyboardButton(text="⚙️ الإعدادات", callback_data="settings", style="primary"),
        ],
        [
            InlineKeyboardButton(text="🔄 إعادة تشغيل الكل", callback_data="restart_all", style="danger"),
        ],
        [
            InlineKeyboardButton(text="👨‍💻 المطور", url=f"https://t.me/{DEVELOPER_USERNAME}", style="primary"),
        ],
    ])


def bot_control_keyboard(bot_id: int, status: str, is_project: bool = False, has_req: bool = False) -> InlineKeyboardMarkup:
    buttons = []
    if status == "running":
        buttons.append([
            InlineKeyboardButton(text="⏹️ إيقاف", callback_data=f"bot_stop_{bot_id}", style="danger"),
            InlineKeyboardButton(text="🔄 إعادة تشغيل", callback_data=f"bot_restart_{bot_id}", style="primary"),
        ])
    else:
        buttons.append([
            InlineKeyboardButton(text="▶️ تشغيل", callback_data=f"bot_run_{bot_id}", style="success"),
        ])

    # أزرار المشروع (تظهر فقط لو المشروع ZIP)
    if is_project:
        buttons.append([
            InlineKeyboardButton(text="📁 ملفات المشروع", callback_data=f"proj_files_{bot_id}", style="primary"),
            InlineKeyboardButton(text="📦 تحميل ZIP", callback_data=f"proj_download_{bot_id}", style="success"),
        ])
        if has_req:
            buttons.append([
                InlineKeyboardButton(text="📋 تثبيت requirements.txt", callback_data=f"proj_install_req_{bot_id}", style="success"),
            ])

    buttons.extend([
        [
            InlineKeyboardButton(text="📜 سجل الأخطاء", callback_data=f"bot_log_{bot_id}", style="primary"),
            InlineKeyboardButton(text="📄 السجل الكامل", callback_data=f"bot_full_log_{bot_id}", style="primary"),
        ],
        [
            InlineKeyboardButton(text="👁️ معاينة الكود", callback_data=f"bot_view_{bot_id}_0", style="primary"),
            InlineKeyboardButton(text="✏️ تحرير", callback_data=f"bot_edit_{bot_id}", style="primary"),
        ],
        [
            InlineKeyboardButton(text="🔑 تغيير التوكن", callback_data=f"bot_token_{bot_id}", style="primary"),
            InlineKeyboardButton(text="📝 ملف التشغيل", callback_data=f"bot_runfile_{bot_id}", style="primary"),
        ],
        [
            InlineKeyboardButton(text="🆔 OWNER_ID", callback_data=f"bot_owner_{bot_id}", style="primary"),
            InlineKeyboardButton(text="🤖 اسأل WARD-AI", callback_data=f"bot_ai_{bot_id}", style="success"),
        ],
        [
            InlineKeyboardButton(text="⚡ السرعة", callback_data=f"bot_speed_{bot_id}", style="primary"),
            InlineKeyboardButton(text="⏱️ وقت التشغيل", callback_data=f"bot_uptime_{bot_id}", style="primary"),
        ],
        [
            InlineKeyboardButton(text="⬇️ تحميل", callback_data=f"bot_download_{bot_id}", style="success"),
            InlineKeyboardButton(text="🗑️ حذف", callback_data=f"bot_delete_{bot_id}", style="danger"),
        ],
        [
            InlineKeyboardButton(text="‹ رجوع للقائمة", callback_data="my_bots", style="danger"),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def site_control_keyboard(site_id: int, has_valid_url: bool) -> InlineKeyboardMarkup:
    buttons = []
    if has_valid_url:
        buttons.append([
            InlineKeyboardButton(text="🔗 فتح الموقع", callback_data=f"site_open_{site_id}", style="success"),
        ])
    buttons.extend([
        [
            InlineKeyboardButton(text="⬇️ تحميل", callback_data=f"site_download_{site_id}", style="primary"),
            InlineKeyboardButton(text="🗑️ حذف", callback_data=f"site_delete_{site_id}", style="danger"),
        ],
        [
            InlineKeyboardButton(text="‹ رجوع للمواقع", callback_data="my_sites", style="danger"),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ============================================================
# متغيرات العمليات
# ============================================================
RUNNING_PROCESSES: Dict[int, asyncio.subprocess.Process] = {}
BOT_START_TIME = _time_module.time()


# ============================================================
# دوال قاعدة البيانات - البوتات
# ============================================================
async def get_bot_by_id(bot_id: int) -> Optional[sqlite3.Row]:
    async with db_cursor() as conn:
        return conn.execute("SELECT * FROM bots WHERE id = ?", (bot_id,)).fetchone()


async def get_all_bots() -> List[sqlite3.Row]:
    async with db_cursor() as conn:
        return conn.execute("SELECT * FROM bots ORDER BY created_at DESC").fetchall()


async def add_bot(file_name: str, file_path: str, file_type: str = "python") -> int:
    async with db_cursor() as conn:
        cur = conn.execute(
            "INSERT INTO bots (file_name, file_path, file_type) VALUES (?, ?, ?)",
            (file_name, file_path, file_type)
        )
        return cur.lastrowid


async def delete_bot(bot_id: int):
    async with db_cursor() as conn:
        conn.execute("DELETE FROM project_files WHERE bot_id = ?", (bot_id,))
        conn.execute("DELETE FROM bots WHERE id = ?", (bot_id,))


async def update_bot_status(bot_id: int, status: str, error: str = ""):
    async with db_cursor() as conn:
        conn.execute(
            "UPDATE bots SET status = ?, last_error = ? WHERE id = ?",
            (status, error[:500] if error else "", bot_id)
        )


async def get_site_by_id(site_id: int) -> Optional[sqlite3.Row]:
    async with db_cursor() as conn:
        return conn.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()


async def get_all_sites() -> List[sqlite3.Row]:
    async with db_cursor() as conn:
        return conn.execute("SELECT * FROM sites ORDER BY created_at DESC").fetchall()


async def add_site(file_name: str, file_path: str, site_url: str = "") -> int:
    async with db_cursor() as conn:
        cur = conn.execute(
            "INSERT INTO sites (file_name, file_path, site_url) VALUES (?, ?, ?)",
            (file_name, file_path, site_url)
        )
        return cur.lastrowid


# ============================================================
# تشغيل / إيقاف البوتات
# ============================================================
def is_safe_run_file(name: str) -> bool:
    if not name:
        return False
    if not re.match(r"^[A-Za-z0-9_.\-]+$", name):
        return False
    if ".." in name or name.startswith("/"):
        return False
    return True


def interpreter_for_file(file_path) -> str:
    suffix = Path(file_path).suffix.lower()
    if suffix == ".js":
        return shutil.which("node") or "node"
    if suffix == ".php":
        return shutil.which("php") or "php"
    return "python3"


def classify_bot_failure(log_text: str) -> str:
    if "ModuleNotFoundError" in log_text:
        m = re.search(r"No module named ['\"]([A-Za-z0-9_\.]+)['\"]", log_text)
        if m:
            return f"مكتبة ناقصة: {m.group(1)}. ثبّتها بـ pip install {m.group(1)}"
    if "Unauthorized" in log_text:
        return "التوكن غير صحيح أو ملغى."
    if "Conflict: terminated by other" in log_text:
        return "التوكن مستخدم في مكان آخر بنفس الوقت."
    if "SyntaxError" in log_text:
        return "خطأ في صيغة الكود (SyntaxError)."
    if "FileNotFoundError" in log_text:
        return "ملف مفقود. تأكد من فك ZIP كامل."
    return "البوت توقف فور التشغيل. راجع السجل."


async def run_bot_process(bot_id: int, file_path: str) -> tuple:
    try:
        if bot_id in RUNNING_PROCESSES and RUNNING_PROCESSES[bot_id].returncode is None:
            return False, "البوت شغال أصلاً."

        bot_data = await get_bot_by_id(bot_id)
        if not bot_data:
            return False, "البوت غير موجود."

        token = bot_data["bot_token"]
        if not token or not re.match(r"^\d+:[A-Za-z0-9_-]+$", token):
            await update_bot_status(bot_id, "stopped", "توكن غير صالح")
            return False, "توكن غير صالح."

        is_project = bot_data["project_type"] == "project" and bot_data["project_dir"]

        if is_project:
            project_dir = Path(bot_data["project_dir"])
            if not project_dir.exists():
                await update_bot_status(bot_id, "stopped", "مجلد المشروع غير موجود")
                return False, "مجلد المشروع غير موجود."

            if bot_data["run_file"]:
                if not is_safe_run_file(bot_data["run_file"]):
                    return False, "اسم ملف التشغيل غير صالح."
                file_to_run = project_dir / bot_data["run_file"]
            else:
                main_file = find_project_main_file(project_dir)
                if not main_file:
                    await update_bot_status(bot_id, "stopped", "لا يوجد ملف رئيسي")
                    return False, "لا يوجد ملف رئيسي (bot.py/main.py)."
                file_to_run = main_file
        else:
            file_to_run = Path(file_path)
            if bot_data["run_file"]:
                if not is_safe_run_file(bot_data["run_file"]):
                    return False, "اسم ملف التشغيل غير صالح."
                file_to_run = Path(file_path).parent / bot_data["run_file"]

        if not file_to_run.exists():
            await update_bot_status(bot_id, "stopped", "ملف التشغيل غير موجود")
            return False, f"ملف التشغيل غير موجود: {file_to_run.name}"

        log_file = LOGS_DIR / f"bot_{bot_id}.log"
        cwd_for_process = str(file_to_run.parent) if is_project else None

        try:
            with open(log_file, "w", encoding="utf-8") as f:
                process = await asyncio.create_subprocess_exec(
                    interpreter_for_file(file_to_run),
                    str(file_to_run),
                    env={**os.environ, "BOT_TOKEN": token},
                    stdout=f,
                    stderr=f,
                    start_new_session=True,
                    cwd=cwd_for_process,
                )
        except Exception as e:
            await update_bot_status(bot_id, "stopped", f"تعذر البدء: {e}")
            return False, f"تعذر البدء: {e}"

        RUNNING_PROCESSES[bot_id] = process

        for _ in range(5):
            await asyncio.sleep(1)
            if process.returncode is not None:
                break

        if process.returncode is not None:
            RUNNING_PROCESSES.pop(bot_id, None)
            log_text = ""
            try:
                log_text = log_file.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                pass
            reason = classify_bot_failure(log_text)
            await update_bot_status(bot_id, "stopped", reason)
            return False, reason

        await update_bot_status(bot_id, "running", "")
        logger.info(f"Bot {bot_id} started")
        return True, ""

    except Exception as e:
        logger.error(f"Failed start bot {bot_id}: {e}", exc_info=True)
        RUNNING_PROCESSES.pop(bot_id, None)
        await update_bot_status(bot_id, "stopped", str(e))
        return False, str(e)


async def stop_bot_process(bot_id: int) -> bool:
    try:
        if bot_id in RUNNING_PROCESSES:
            process = RUNNING_PROCESSES[bot_id]
            if process.returncode is None:
                try:
                    process.terminate()
                    await asyncio.wait_for(process.wait(), timeout=10)
                except asyncio.TimeoutError:
                    try:
                        process.kill()
                        await process.wait()
                    except Exception:
                        pass
                except Exception:
                    pass
                finally:
                    RUNNING_PROCESSES.pop(bot_id, None)
            else:
                RUNNING_PROCESSES.pop(bot_id, None)
        await update_bot_status(bot_id, "stopped", "")
        return True
    except Exception as e:
        logger.error(f"stop_bot_process: {e}", exc_info=True)
        RUNNING_PROCESSES.pop(bot_id, None)
        return False


# ============================================================
# نظام ZIP للمشاريع
# ============================================================
MAX_PROJECT_SIZE_MB = 200
MAX_FILES_IN_PROJECT = 500


def is_safe_zip_member(name: str) -> bool:
    if not name:
        return False
    if name.startswith("/") or ".." in name.split("/"):
        return False
    if ":" in name and len(name) > 1 and name[1] == ":":
        return False
    return True


def safe_extract_zip(zip_path: Path, extract_to: Path) -> tuple:
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = zf.namelist()
            if len(members) > MAX_FILES_IN_PROJECT:
                return False, f"عدد ملفات كبير ({len(members)})", 0
            unsafe = [m for m in members if not is_safe_zip_member(m)]
            if unsafe:
                return False, f"مسارات غير آمنة: {unsafe[:3]}", 0
            total_size = sum(info.file_size for info in zf.infolist())
            if total_size > MAX_PROJECT_SIZE_MB * 1024 * 1024:
                return False, f"الحجم كبير ({total_size // 1024 // 1024} MB)", 0
            extract_to.mkdir(parents=True, exist_ok=True)
            zf.extractall(extract_to)
            extracted = [f for f in extract_to.rglob("*") if f.is_file()]
            return True, "", len(extracted)
    except zipfile.BadZipFile:
        return False, "الملف ليس ZIP صالح.", 0
    except Exception as e:
        return False, f"خطأ: {e}", 0


def find_project_main_file(project_dir: Path) -> Optional[Path]:
    """
    يبحث عن الملف الرئيسي بشكل ذكي:
    1) يجرّب في الجذر مباشرة
    2) لو مجدش، يدخل أول مجلد فرعي ويجرّب فيه
    3) لو مجدش، يبحث بشكل عام في كل مجلدات المشروع
    """
    MAIN_NAMES = ("bot.py", "main.py", "app.py", "run.py", "index.py")
    
    # 1) الجذر مباشرة
    for name in MAIN_NAMES:
        c = project_dir / name
        if c.exists() and c.is_file():
            return c
    
    # 2) أي ملف .py في الجذر
    py_files = [f for f in project_dir.iterdir() if f.is_file() and f.suffix == ".py"]
    if py_files:
        return py_files[0]
    
    # 3) لو كل ده فشل، ابحث بشكل عام في كل مجلدات المشروع
    # (هذا يحل مشكلة الـZIP اللي فيه مجلد فرعي واحد بالمشروع)
    for name in MAIN_NAMES:
        for c in project_dir.rglob(name):
            if c.is_file():
                # تجنّب الدخول في __MACOSX أو ملفات مخفية
                parts = c.relative_to(project_dir).parts
                if any(p.startswith(".") or p == "__MACOSX" for p in parts):
                    continue
                return c
    
    # 4) آخر حل: أي .py في أي مكان بالمشروع
    for c in project_dir.rglob("*.py"):
        if c.is_file():
            parts = c.relative_to(project_dir).parts
            if any(p.startswith(".") or p == "__MACOSX" for p in parts):
                continue
            return c
    
    return None


def detect_project_requirements(project_dir: Path) -> Optional[Path]:
    for name in ("requirements.txt", "req.txt"):
        c = project_dir / name
        if c.exists():
            return c
    return None


async def register_project_files(bot_id: int, project_dir: Path):
    async with db_cursor() as conn:
        conn.execute("DELETE FROM project_files WHERE bot_id = ?", (bot_id,))
        for f in project_dir.rglob("*"):
            if f.is_file() and not f.name.startswith("."):
                try:
                    size = f.stat().st_size
                except Exception:
                    size = 0
                conn.execute(
                    "INSERT INTO project_files (bot_id, file_name, file_path, size_bytes) VALUES (?, ?, ?, ?)",
                    (bot_id, str(f.relative_to(project_dir)), str(f), size)
                )


async def list_project_files(bot_id: int) -> List[Path]:
    async with db_cursor() as conn:
        rows = conn.execute(
            "SELECT file_path FROM project_files WHERE bot_id = ? ORDER BY file_name",
            (bot_id,)
        ).fetchall()
    return [Path(r["file_path"]) for r in rows]


async def build_project_zip(bot_id: int) -> Optional[Path]:
    b = await get_bot_by_id(bot_id)
    if not b or not b["project_dir"]:
        return None
    project_dir = Path(b["project_dir"])
    if not project_dir.exists():
        return None
    zip_path = BACKUPS_DIR / f"project_{bot_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in project_dir.rglob("*"):
                if f.is_file():
                    zf.write(f, f.relative_to(project_dir))
        return zip_path
    except Exception as e:
        logger.error(f"build_project_zip: {e}", exc_info=True)
        return None


async def install_project_requirements(bot_id: int) -> tuple:
    b = await get_bot_by_id(bot_id)
    if not b or not b["project_dir"]:
        return False, "ليس مشروعاً."
    project_dir = Path(b["project_dir"])
    req_file = detect_project_requirements(project_dir)
    if not req_file:
        return False, "لا يوجد requirements.txt."
    try:
        proc = await asyncio.create_subprocess_exec(
            "pip", "install", "-r", str(req_file),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=180)
        except asyncio.TimeoutError:
            proc.kill()
            return False, "انتهت مهلة التثبيت (3 دقائق)."
        if proc.returncode == 0:
            return True, stdout.decode(errors="ignore")[-500:]
        return False, stderr.decode(errors="ignore")[-800:]
    except Exception as e:
        return False, str(e)





# ============================================================
# سجلات البوت
# ============================================================
async def read_log_file(bot_id: int, max_chars: int = 3500, only_errors: bool = False) -> str:
    log_file = LOGS_DIR / f"bot_{bot_id}.log"
    if not log_file.exists():
        return "لا يوجد سجل بعد."
    try:
        content = log_file.read_text(encoding="utf-8", errors="ignore")
        if not content.strip():
            return "السجل فارغ."
        if only_errors:
            lines = []
            for line in content.splitlines():
                low = line.lower()
                if any(kw in low for kw in ["error", "exception", "traceback", "failed", "errno"]):
                    lines.append(line)
            if not lines:
                return "✅ لا توجد أخطاء."
            content = "\n".join(lines)
        if len(content) > max_chars:
            content = "...\n" + content[-max_chars:]
        return sanitize_html(content, max_len=max_chars + 50)
    except Exception as e:
        return f"تعذر القراءة: {e}"


# ============================================================
# معاينة الكود
# ============================================================
async def get_code_preview(file_path: str, page: int = 0, lines_per_page: int = 80) -> dict:
    try:
        if not os.path.exists(file_path):
            return {"preview": "الملف غير موجود.", "page": 0, "total_pages": 1, "has_next": False, "has_prev": False}
        content = Path(file_path).read_text(encoding="utf-8", errors="ignore")
        all_lines = content.splitlines()
        total_pages = max(1, (len(all_lines) + lines_per_page - 1) // lines_per_page)
        page = max(0, min(page, total_pages - 1))
        start = page * lines_per_page
        end = start + lines_per_page
        preview_lines = all_lines[start:end]
        return {
            "preview": f"<pre>{sanitize_html(chr(10).join(preview_lines), max_len=3500)}</pre>",
            "page": page,
            "total_pages": total_pages,
            "has_next": page < total_pages - 1,
            "has_prev": page > 0,
        }
    except Exception as e:
        return {"preview": f"خطأ: {e}", "page": 0, "total_pages": 1, "has_next": False, "has_prev": False}


# ============================================================
# تعديل الكود
# ============================================================
def patch_token_in_source(content: str, new_token: str) -> tuple:
    patterns = [
        re.compile(r'(BOT_TOKEN\s*=\s*)(["\'])(?:(?!\2).)*\2', re.IGNORECASE),
        re.compile(r'(\bTOKEN\s*=\s*)(["\'])(?:(?!\2).)*\2', re.IGNORECASE),
        re.compile(r'(Bot\(\s*token\s*=\s*)(["\'])(?:(?!\2).)*\2', re.IGNORECASE),
    ]
    found = False

    def repl(m):
        nonlocal found
        found = True
        q = m.group(2)
        return f"{m.group(1)}{q}{new_token}{q}"

    new_content = content
    for p in patterns:
        new_content, n = p.subn(repl, new_content, count=1)
        if n:
            break
    return new_content, found


def patch_owner_id_in_source(content: str, new_owner: str) -> tuple:
    pattern = re.compile(
        r'(OWNER_ID\s*=\s*)(?:int\(\s*)?(["\']?)(?:(?!\2).)*\2(\s*\))?',
        re.IGNORECASE
    )
    found = False

    def repl(m):
        nonlocal found
        found = True
        return f"OWNER_ID = {new_owner}"

    new_content, n = pattern.subn(repl, content, count=1)
    return new_content, found


async def apply_token_to_file(file_path: Path, new_token: str):
    if not file_path.exists():
        return
    try:
        content = file_path.read_text(encoding="utf-8", errors="ignore")
        new_content, found = patch_token_in_source(content, new_token)
        if not found:
            new_content = f'BOT_TOKEN = "{new_token}"  # من WARD Hosting\n' + content
        file_path.write_text(new_content, encoding="utf-8")
    except Exception as e:
        logger.warning(f"apply_token: {e}")


# ============================================================
# أدوات الأداء
# ============================================================
async def measure_speed() -> float:
    start = _time_module.time()
    async with db_cursor() as conn:
        conn.execute("SELECT 1").fetchone()
    return (_time_module.time() - start) * 1000


# ============================================================
# دوال المواقع
# ============================================================
async def get_site_host_url() -> str:
    return await get_config("site_host_url", SITE_HOST_DEFAULT)


async def build_site_url(file_path: Path) -> str:
    host = await get_site_host_url()
    try:
        rel = file_path.resolve().relative_to(SITES_DIR.resolve())
    except ValueError:
        rel = Path(file_path.name)
    return f"{host.rstrip('/')}/{rel.as_posix()}"


def is_valid_public_url(url: Optional[str]) -> bool:
    if not url:
        return False
    low = url.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        return False
    if "localhost" in low or "127.0.0.1" in low or "0.0.0.0" in low:
        return False
    return True


# ============================================================
# دوال AI
# ============================================================
async def get_ai_api_keys() -> List[str]:
    result = []
    env_key = os.environ.get("OPENROUTER_API_KEY")
    if env_key:
        result.append(env_key)
    raw = await get_config("openrouter_keys", "")
    if raw:
        try:
            keys = json.loads(raw)
            if isinstance(keys, list):
                result.extend([k for k in keys if isinstance(k, str) and k.strip()])
        except Exception:
            pass
    return result


async def ask_ai(messages: list, system_prompt: str = AI_SYSTEM_PROMPT) -> tuple:
    try:
        from aiohttp import ClientSession, ClientTimeout
    except ImportError:
        return False, "⚠️ aiohttp غير مثبت."

    keys = await get_ai_api_keys()
    if not keys:
        return False, "⚠️ لا يوجد مفتاح AI.\nضيفه من الإعدادات."

    history = ""
    for m in messages[:-1]:
        role = "المستخدم" if m.get("role") == "user" else "المساعد"
        history += f"\n[{role}]: {m.get('content', '')}"

    last = messages[-1]["content"] if messages else ""
    full_text = f"{system_prompt}\n{history}\n\nالسؤال الحالي:\n{last}"
    full_text = full_text[:12000]

    timeout = ClientTimeout(total=60)
    last_error = ""

    for key in keys:
        try:
            async with ClientSession(timeout=timeout) as session:
                payload = {
                    "model": "google/gemini-flash-1.5",
                    "messages": [{"role": "user", "content": full_text}],
                }
                headers = {
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": "https://t.me/WARDHosting",
                    "X-Title": "WARD Hosting Bot",
                }
                async with session.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    json=payload,
                    headers=headers,
                ) as resp:
                    body = await resp.text()
                    if resp.status != 200:
                        last_error = f"HTTP {resp.status}: {body[:200]}"
                        continue
                    try:
                        data = json.loads(body)
                        reply = data["choices"][0]["message"]["content"]
                        if reply:
                            return True, reply
                    except (KeyError, IndexError, json.JSONDecodeError):
                        last_error = f"رد غير متوقع: {body[:200]}"
                        continue
        except asyncio.TimeoutError:
            last_error = "انتهت مهلة الاتصال."
            continue
        except Exception as e:
            last_error = f"{type(e).__name__}: {str(e)[:150]}"
            continue

    return False, f"⚠️ فشل الاتصال.\nآخر خطأ: {last_error}"


def format_ai_reply(reply: str, max_len: int = 3800) -> str:
    if not reply:
        return ""
    if len(reply) > max_len:
        reply = reply[:max_len] + "\n…"
    segments = re.split(r"```(?:[a-zA-Z0-9_+-]*\n)?(.*?)```", reply, flags=re.DOTALL)
    out = []
    for i, chunk in enumerate(segments):
        if i % 2 == 1:
            code = html_module.escape(chunk.strip("\n"))
            out.append(f"<pre><code>{code}</code></pre>")
        elif chunk:
            out.append(html_module.escape(chunk))
    return "".join(out)


# ============================================================
# هاندلر /start
# ============================================================
@dp.message_handler(commands=['start'], state='*')
async def cmd_start(message: types.Message, state: FSMContext):
    await state.finish()
    if not is_owner(message.from_user.id):
        return
    text = (
        "━━━━━━━━━━━━━━━━━━━\n"
        "◆ WARD Hosting v3 ◆\n"
        "━━━━━━━━━━━━━━━━━━━\n\n"
        "👑 مرحباً بك\n\n"
        "◆ المميزات الجديدة:\n"
        "▫️ رفع بوتات مفردة (.py/.php/.js)\n"
        "▫️ رفع مشاريع ZIP كاملة\n"
        "▫️ تثبيت requirements.txt تلقائياً\n"
        "▫️ إدارة ملفات المشروع (تعديل/إضافة/حذف)\n"
        "▫️ تحميل المشروع كامل ZIP\n"
        "▫️ WARD-AI للتشخيص والإصلاح\n\n"
        f"🆔 آيديك: <code>{message.from_user.id}</code>\n\n"
        "👇 اختر من القائمة:"
    )
    await message.answer(text, reply_markup=main_menu_keyboard())


@dp.callback_query_handler(text='main_menu', state='*')
async def cb_main_menu(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    try:
        await callback.message.edit_text(
            "◆ القائمة الرئيسية ◆\n\n👇 اختر:",
            reply_markup=main_menu_keyboard()
        )
    except Exception:
        await callback.message.answer(
            "◆ القائمة الرئيسية ◆\n\n👇 اختر:",
            reply_markup=main_menu_keyboard()
        )


@dp.callback_query_handler(text='noop', state='*')
async def cb_noop(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()


# ============================================================
# رفع بوت مفرد
# ============================================================
@dp.callback_query_handler(text='upload_bot', state='*')
async def cb_upload_bot(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    text = (
        "📤 رفع بوت مفرد\n\n"
        "📝 الشروط:\n"
        "▫️ .py أو .php أو .js\n"
        "▫️ الحد 20MB\n"
        "▫️ لبوت بملف واحد فقط\n\n"
        "💡 لو بوتك فيه ملفات متعددة، استخدم 'رفع مشروع ZIP'.\n\n"
        "👇 أرسل الملف:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data="main_menu", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await UploadBotState.waiting_file.set()


@dp.message_handler(content_types=types.ContentType.DOCUMENT, state=UploadBotState.waiting_file)
async def handle_bot_upload(message: types.Message, state: FSMContext):
    doc = message.document
    if not doc.file_name.endswith((".py", ".php", ".js")):
        await message.answer("⚠️ يجب .py أو .php أو .js")
        return
    if doc.file_size > 20 * 1024 * 1024:
        await message.answer("⚠️ الحد 20MB")
        return

    if doc.file_name.endswith(".php"):
        ftype = "php"
    elif doc.file_name.endswith(".js"):
        ftype = "javascript"
    else:
        ftype = "python"

    safe_name = f"{uuid.uuid4().hex[:8]}_{doc.file_name}"
    dest = BOTS_DIR / safe_name

    try:
        file_info = await bot.get_file(doc.file_id)
        await bot.download_file(file_info.file_path, destination=dest)
        bot_id = await add_bot(doc.file_name, str(dest), ftype)
        await log_activity("رفع بوت", f"#{bot_id} {doc.file_name}")

        text = (
            f"✅ تم رفع البوت\n\n"
            f"🆔 #{bot_id}\n"
            f"📄 <code>{sanitize_html(doc.file_name, 200)}</code>\n"
            f"🏷️ {ftype.upper()}\n\n"
            f"👇 اضبط التوكن وشغّل."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎛️ إدارة البوت", callback_data=f"bot_panel_{bot_id}", style="success")],
            [InlineKeyboardButton(text="‹ القائمة", callback_data="main_menu", style="danger")],
        ])
        await message.answer(text, reply_markup=kb)
        await state.finish()
    except Exception as e:
        logger.error(f"Bot upload: {e}", exc_info=True)
        await message.answer(f"❌ خطأ: {sanitize_html(str(e), 300)}")
        await state.finish()


# ============================================================
# رفع مشروع ZIP
# ============================================================
@dp.callback_query_handler(text='upload_project', state='*')
async def cb_upload_project(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    text = (
        "📦 رفع مشروع كامل (ZIP)\n\n"
        "📝 الشروط:\n"
        "▫️ .zip فقط\n"
        "▫️ لازم يحتوي bot.py أو main.py في الجذر\n"
        "▫️ الحد: 100MB للـZIP / 200MB بعد الفك\n"
        "▫️ الحد: 500 ملف\n\n"
        "💡 ضغّط كل ملفات مشروعك في ZIP واحد.\n\n"
        "👇 أرسل الـZIP:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data="main_menu", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await UploadProjectState.waiting_zip.set()


@dp.message_handler(content_types=types.ContentType.DOCUMENT, state=UploadProjectState.waiting_zip)
async def handle_project_upload(message: types.Message, state: FSMContext):
    doc = message.document
    if not doc.file_name.lower().endswith(".zip"):
        await message.answer("⚠️ الملف يجب .zip")
        return
    if doc.file_size > 100 * 1024 * 1024:
        await message.answer("⚠️ الحد 100MB")
        return

    project_uuid = uuid.uuid4().hex[:12]
    zip_temp = BOTS_DIR / f"_temp_{project_uuid}.zip"
    project_dir = BOTS_DIR / f"project_{project_uuid}"

    try:
        file_info = await bot.get_file(doc.file_id)
        await bot.download_file(file_info.file_path, destination=zip_temp)

        status_msg = await message.answer("⏳ جاري فك الضغط...")

        ok, err, file_count = safe_extract_zip(zip_temp, project_dir)
        if not ok:
            await status_msg.edit_text(f"❌ فشل الفك:\n{err}")
            try:
                zip_temp.unlink(missing_ok=True)
                shutil.rmtree(project_dir, ignore_errors=True)
            except Exception:
                pass
            await state.finish()
            return

        main_file = find_project_main_file(project_dir)
        if not main_file:
            await status_msg.edit_text(
                "❌ لا يوجد ملف رئيسي (bot.py أو main.py) في جذر المشروع."
            )
            try:
                zip_temp.unlink(missing_ok=True)
                shutil.rmtree(project_dir, ignore_errors=True)
            except Exception:
                pass
            await state.finish()
            return

        try:
            zip_temp.unlink(missing_ok=True)
        except Exception:
            pass

        bot_id = await add_bot(doc.file_name, str(main_file), "python")
        async with db_cursor() as conn:
            conn.execute(
                "UPDATE bots SET project_dir = ?, project_type = 'project', run_file = ? WHERE id = ?",
                (str(project_dir), main_file.name, bot_id)
            )

        await register_project_files(bot_id, project_dir)
        req_file = detect_project_requirements(project_dir)
        req_msg = "\n📋 يوجد requirements.txt — ستثبّته من لوحة المشروع." if req_file else ""

        await log_activity("رفع مشروع", f"#{bot_id} {doc.file_name} ({file_count} ملف)")

        text = (
            f"✅ تم رفع المشروع\n\n"
            f"🆔 #{bot_id}\n"
            f"📦 <code>{sanitize_html(doc.file_name, 100)}</code>\n"
            f"📁 عدد الملفات: {file_count}\n"
            f"🎯 الملف الرئيسي: <code>{main_file.name}</code>"
            f"{req_msg}\n\n"
            f"👇 اضبط التوكن وشغّل."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎛️ إدارة المشروع", callback_data=f"bot_panel_{bot_id}", style="success")],
            [InlineKeyboardButton(text="‹ القائمة", callback_data="main_menu", style="danger")],
        ])
        await status_msg.edit_text(text, reply_markup=kb)
        await state.finish()

    except Exception as e:
        logger.error(f"Project upload: {e}", exc_info=True)
        await message.answer(f"❌ خطأ: {sanitize_html(str(e), 300)}")
        try:
            zip_temp.unlink(missing_ok=True)
            shutil.rmtree(project_dir, ignore_errors=True)
        except Exception:
            pass
        await state.finish()






# ============================================================
# قائمة البوتات
# ============================================================
@dp.callback_query_handler(text='my_bots', state='*')
async def cb_my_bots(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()

    bots = await get_all_bots()
    if not bots:
        text = "🤖 لا توجد بوتات.\n\nابدأ بـ 'رفع بوت' أو 'رفع مشروع ZIP'."
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📤 رفع بوت", callback_data="upload_bot", style="success")],
            [InlineKeyboardButton(text="📦 رفع مشروع", callback_data="upload_project", style="success")],
            [InlineKeyboardButton(text="‹ رجوع", callback_data="main_menu", style="danger")],
        ])
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except Exception:
            await callback.message.answer(text, reply_markup=kb)
        return

    text = f"🤖 البوتات ({len(bots)}):\n\n"
    kb = InlineKeyboardMarkup(inline_keyboard=[])

    for b in bots:
        icon = "🟢" if b["status"] == "running" else "🔴"
        ptype = "📦" if b["project_type"] == "project" else "📄"
        text += f"{icon}{ptype} #{b['id']} — {sanitize_html(b['file_name'], 50)}\n"
        kb.inline_keyboard.append([
            InlineKeyboardButton(
                text=f"{icon}{ptype} #{b['id']} — {b['file_name'][:28]}",
                callback_data=f"bot_panel_{b['id']}",
                style="success" if b["status"] == "running" else "primary"
            )
        ])

    kb.inline_keyboard.append([
        InlineKeyboardButton(text="📤 رفع بوت", callback_data="upload_bot", style="success"),
        InlineKeyboardButton(text="📦 رفع مشروع", callback_data="upload_project", style="success"),
    ])
    kb.inline_keyboard.append([
        InlineKeyboardButton(text="‹ رجوع", callback_data="main_menu", style="danger"),
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


# ============================================================
# لوحة إدارة البوت
# ============================================================
async def render_bot_panel(chat_id: int, message_id: Optional[int], bot_id: int):
    b = await get_bot_by_id(bot_id)
    if not b:
        await safe_send(chat_id, "❌ البوت غير موجود.")
        return

    is_project = b["project_type"] == "project"
    has_req = False
    if is_project and b["project_dir"]:
        has_req = detect_project_requirements(Path(b["project_dir"])) is not None

    # معاينة قصيرة
    preview_text = ""
    try:
        if is_project:
            file_count = len(await list_project_files(bot_id))
            preview_text = f"\n📁 المشروع: {file_count} ملف\n"
        else:
            preview = await get_code_preview(b["file_path"], page=0, lines_per_page=8)
            preview_text = f"\n📄 معاينة:\n{preview['preview']}"
    except Exception:
        pass

    status_text = {"running": "🟢 يعمل", "stopped": "🔴 متوقف"}.get(b["status"], b["status"])
    type_label = "📦 مشروع ZIP" if is_project else "📄 ملف مفرد"

    text = (
        f"🎛️ إدارة البوت #{bot_id}\n\n"
        f"📄 الاسم: <code>{sanitize_html(b['file_name'], 100)}</code>\n"
        f"🏷️ النوع: {type_label}\n"
        f"📊 الحالة: {status_text}\n"
        f"🔑 التوكن: <code>{mask_token(b['bot_token'])}</code>\n"
        f"📝 التشغيل: <code>{b['run_file'] or 'تلقائي'}</code>\n"
    )
    if b["last_error"]:
        text += f"\n⚠️ آخر خطأ: {sanitize_html(b['last_error'], 200)}"
    text += preview_text

    kb = bot_control_keyboard(bot_id, b["status"], is_project, has_req)

    try:
        if message_id:
            await bot.edit_message_text(text, chat_id, message_id, reply_markup=kb)
        else:
            await bot.send_message(chat_id, text, reply_markup=kb)
    except Exception as e:
        logger.warning(f"render_bot_panel: {e}")
        try:
            text_simple = text.split("📄 معاينة:")[0].split("📁 المشروع:")[0]
            if message_id:
                await bot.edit_message_text(text_simple, chat_id, message_id, reply_markup=kb)
            else:
                await bot.send_message(chat_id, text_simple, reply_markup=kb)
        except Exception:
            await bot.send_message(chat_id, text_simple, reply_markup=kb)


@dp.callback_query_handler(text_startswith="bot_panel_", state='*')
async def cb_bot_panel(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    await render_bot_panel(callback.message.chat.id, callback.message.message_id, bot_id)


# ============================================================
# تشغيل / إيقاف / إعادة تشغيل
# ============================================================
@dp.callback_query_handler(text_startswith="bot_run_", state='*')
async def cb_bot_run(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return

    b = await get_bot_by_id(bot_id)
    if not b:
        await callback.answer("غير موجود", show_alert=True)
        return
    if not b["bot_token"]:
        await callback.answer("⚠️ ضع التوكن أولاً", show_alert=True)
        return

    await callback.answer("⏳ جاري التشغيل...")
    try:
        await callback.message.edit_text(
            f"🎛️ البوت #{bot_id}\n\n⏳ جاري التشغيل...",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⏳", callback_data="noop", style="primary")]
            ])
        )
    except Exception:
        pass

    started, reason = await run_bot_process(bot_id, b["file_path"])
    await log_activity("تشغيل" if started else "فشل تشغيل", f"#{bot_id} {reason}")
    await render_bot_panel(callback.message.chat.id, callback.message.message_id, bot_id)

    if started:
        await callback.answer("✅ اشتغل", show_alert=True)
    else:
        await callback.answer(f"❌ {reason}", show_alert=True)


@dp.callback_query_handler(text_startswith="bot_stop_", state='*')
async def cb_bot_stop(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    await callback.answer("⏳...")
    await stop_bot_process(bot_id)
    await log_activity("إيقاف", f"#{bot_id}")
    await render_bot_panel(callback.message.chat.id, callback.message.message_id, bot_id)
    await callback.answer("✅ تم الإيقاف", show_alert=True)


@dp.callback_query_handler(text_startswith="bot_restart_", state='*')
async def cb_bot_restart(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    b = await get_bot_by_id(bot_id)
    if not b:
        return

    await callback.answer("⏳...")
    try:
        await callback.message.edit_text(
            f"🎛️ #{bot_id}\n\n🔄 إعادة تشغيل...",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⏳", callback_data="noop", style="primary")]
            ])
        )
    except Exception:
        pass

    await stop_bot_process(bot_id)
    started, reason = await run_bot_process(bot_id, b["file_path"])
    await log_activity("إعادة تشغيل" if started else "فشل", f"#{bot_id}")
    await render_bot_panel(callback.message.chat.id, callback.message.message_id, bot_id)
    await callback.answer("✅" if started else f"❌ {reason}", show_alert=True)


# ============================================================
# سجل الأخطاء + السجل الكامل
# ============================================================
@dp.callback_query_handler(text_startswith="bot_log_", state='*')
async def cb_bot_log(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    content = await read_log_file(bot_id, only_errors=True)
    text = f"📜 سجل الأخطاء — #{bot_id}\n\n<pre>{content}</pre>"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 تحديث", callback_data=f"bot_log_{bot_id}", style="success")],
        [InlineKeyboardButton(text="📄 الكامل", callback_data=f"bot_full_log_{bot_id}", style="primary")],
        [InlineKeyboardButton(text="‹ رجوع", callback_data=f"bot_panel_{bot_id}", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


@dp.callback_query_handler(text_startswith="bot_full_log_", state='*')
async def cb_bot_full_log(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[3])
    except (IndexError, ValueError):
        return
    content = await read_log_file(bot_id, only_errors=False)
    text = f"📄 السجل الكامل — #{bot_id}\n\n<pre>{content}</pre>"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 تحديث", callback_data=f"bot_full_log_{bot_id}", style="success")],
        [InlineKeyboardButton(text="‹ رجوع", callback_data=f"bot_panel_{bot_id}", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


# ============================================================
# معاينة الكود
# ============================================================
@dp.callback_query_handler(text_startswith="bot_view_", state='*')
async def cb_bot_view(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    if len(parts) < 4:
        return
    try:
        bot_id = int(parts[2])
        page = int(parts[3])
    except (IndexError, ValueError):
        return

    b = await get_bot_by_id(bot_id)
    if not b:
        return

    result = await get_code_preview(b["file_path"], page=page, lines_per_page=80)
    text = (
        f"👁️ معاينة الكود — #{bot_id}\n"
        f"📄 الصفحة {result['page'] + 1}/{result['total_pages']}\n\n"
        f"{result['preview']}"
    )
    nav = []
    if result["has_prev"]:
        nav.append(InlineKeyboardButton(text="‹ السابق", callback_data=f"bot_view_{bot_id}_{result['page'] - 1}", style="primary"))
    if result["has_next"]:
        nav.append(InlineKeyboardButton(text="التالي ›", callback_data=f"bot_view_{bot_id}_{result['page'] + 1}", style="primary"))
    kb = InlineKeyboardMarkup(inline_keyboard=[])
    if nav:
        kb.inline_keyboard.append(nav)
    kb.inline_keyboard.append([
        InlineKeyboardButton(text="✏️ تحرير", callback_data=f"bot_edit_{bot_id}", style="primary"),
        InlineKeyboardButton(text="‹ رجوع", callback_data=f"bot_panel_{bot_id}", style="danger"),
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


# ============================================================
# Find & Replace
# ============================================================
@dp.callback_query_handler(text_startswith="bot_edit_", state='*')
async def cb_bot_edit_start(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    await state.update_data(edit_bot_id=bot_id)
    text = (
        f"✏️ تحرير البوت #{bot_id}\n\n"
        "أرسل <b>النص القديم</b> الذي تريد استبداله."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data=f"bot_panel_{bot_id}", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await FindReplaceOldState.waiting_old.set()


@dp.message_handler(state=FindReplaceOldState.waiting_old, content_types=types.ContentType.TEXT)
async def msg_find_old(message: types.Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("edit_bot_id")
    if not bot_id:
        await state.finish()
        return
    b = await get_bot_by_id(bot_id)
    if not b:
        await message.answer("❌")
        await state.finish()
        return
    old_text = message.text
    content = Path(b["file_path"]).read_text(encoding="utf-8", errors="ignore")
    if old_text not in content:
        await message.answer("⚠️ النص غير موجود في الملف.")
        return
    await state.update_data(find_old=old_text)
    await message.answer(f"✅ موجود ({content.count(old_text)} مرة).\n\nأرسل النص الجديد:")
    await FindReplaceOldState.waiting_new.set()


@dp.message_handler(state=FindReplaceOldState.waiting_new, content_types=types.ContentType.TEXT)
async def msg_find_new(message: types.Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("edit_bot_id")
    old_text = data.get("find_old")
    if not bot_id or old_text is None:
        await state.finish()
        return
    b = await get_bot_by_id(bot_id)
    if not b:
        await message.answer("❌")
        await state.finish()
        return
    new_text = message.text
    file_path = Path(b["file_path"])
    try:
        backup = BACKUPS_DIR / f"bot_{bot_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.py"
        shutil.copy2(file_path, backup)
        content = file_path.read_text(encoding="utf-8", errors="ignore")
        count = content.count(old_text)
        new_content = content.replace(old_text, new_text)
        file_path.write_text(new_content, encoding="utf-8")
        await log_activity("تحرير", f"#{bot_id} ({count})")
        text = f"✅ تم ({count} مرة)\n💾 نسخة: <code>{backup.name}</code>"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎛️ البوت", callback_data=f"bot_panel_{bot_id}", style="primary")],
        ])
        await message.answer(text, reply_markup=kb)
    except Exception as e:
        await message.answer(f"❌ {e}")
    await state.finish()


# ============================================================
# تغيير التوكن
# ============================================================
@dp.callback_query_handler(text_startswith="bot_token_", state='*')
async def cb_bot_token_start(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    await state.update_data(token_bot_id=bot_id)
    text = f"🔑 التوكن للبوت #{bot_id}\n\nأرسل التوكن الجديد:"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data=f"bot_panel_{bot_id}", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await ChangeTokenState.waiting_token.set()


@dp.message_handler(state=ChangeTokenState.waiting_token, content_types=types.ContentType.TEXT)
async def msg_change_token(message: types.Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("token_bot_id")
    if not bot_id:
        await state.finish()
        return
    new_token = message.text.strip()
    if not re.match(r"^\d+:[A-Za-z0-9_-]+$", new_token):
        await message.answer("⚠️ صيغة غير صحيحة.")
        return
    b = await get_bot_by_id(bot_id)
    if not b:
        await message.answer("❌")
        await state.finish()
        return
    async with db_cursor() as conn:
        conn.execute("UPDATE bots SET bot_token = ? WHERE id = ?", (new_token, bot_id))
    # طبّق على الملف الرئيسي
    await apply_token_to_file(Path(b["file_path"]), new_token)
    # لو مشروع: ابحث في كل ملفات .py وطبّق عليهم
    if b["project_type"] == "project" and b["project_dir"]:
        project_dir = Path(b["project_dir"])
        for pyf in project_dir.rglob("*.py"):
            try:
                await apply_token_to_file(pyf, new_token)
            except Exception:
                pass
    try:
        await message.delete()
    except Exception:
        pass
    await log_activity("تغيير توكن", f"#{bot_id}")
    text = f"✅ تم تحديث التوكن للبوت #{bot_id}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎛️ البوت", callback_data=f"bot_panel_{bot_id}", style="primary")],
    ])
    await message.answer(text, reply_markup=kb)
    await state.finish()


# ============================================================
# تغيير ملف التشغيل
# ============================================================
@dp.callback_query_handler(text_startswith="bot_runfile_", state='*')
async def cb_bot_runfile_start(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    await state.update_data(runfile_bot_id=bot_id)
    text = (
        f"📝 ملف التشغيل للبوت #{bot_id}\n\n"
        "أرسل اسم الملف (مثال: bot.py)"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data=f"bot_panel_{bot_id}", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await ChangeRunFileState.waiting_run_file.set()


@dp.message_handler(state=ChangeRunFileState.waiting_run_file, content_types=types.ContentType.TEXT)
async def msg_change_runfile(message: types.Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("runfile_bot_id")
    if not bot_id:
        await state.finish()
        return
    new_file = message.text.strip()
    if not is_safe_run_file(new_file):
        await message.answer("⚠️ اسم غير صالح.")
        return
    async with db_cursor() as conn:
        conn.execute("UPDATE bots SET run_file = ? WHERE id = ?", (new_file, bot_id))
    try:
        await message.delete()
    except Exception:
        pass
    await log_activity("ملف تشغيل", f"#{bot_id} → {new_file}")
    text = f"✅ تم تحديث ملف التشغيل: <code>{sanitize_html(new_file, 100)}</code>"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎛️ البوت", callback_data=f"bot_panel_{bot_id}", style="primary")],
    ])
    await message.answer(text, reply_markup=kb)
    await state.finish()


# ============================================================
# تغيير OWNER_ID
# ============================================================
@dp.callback_query_handler(text_startswith="bot_owner_", state='*')
async def cb_bot_owner_start(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    await state.update_data(owner_bot_id=bot_id)
    text = f"🆔 OWNER_ID للبوت #{bot_id}\n\nأرسل الآيدي الجديد:"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data=f"bot_panel_{bot_id}", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await ChangeOwnerIdState.waiting_owner_id.set()


@dp.message_handler(state=ChangeOwnerIdState.waiting_owner_id, content_types=types.ContentType.TEXT)
async def msg_change_owner(message: types.Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("owner_bot_id")
    if not bot_id:
        await state.finish()
        return
    new_owner = message.text.strip()
    if not new_owner.isdigit():
        await message.answer("⚠️ أرقام فقط.")
        return
    b = await get_bot_by_id(bot_id)
    if not b:
        await state.finish()
        return
    file_path = Path(b["file_path"])
    content = file_path.read_text(encoding="utf-8", errors="ignore")
    new_content, found = patch_owner_id_in_source(content, new_owner)
    if not found:
        new_content = f"OWNER_ID = {new_owner}\n" + content
    file_path.write_text(new_content, encoding="utf-8")
    try:
        await message.delete()
    except Exception:
        pass
    await log_activity("OWNER_ID", f"#{bot_id} → {new_owner}")
    text = f"✅ OWNER_ID = <code>{new_owner}</code>"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎛️ البوت", callback_data=f"bot_panel_{bot_id}", style="primary")],
    ])
    await message.answer(text, reply_markup=kb)
    await state.finish()


# ============================================================
# السرعة + وقت التشغيل
# ============================================================
@dp.callback_query_handler(text_startswith="bot_speed_", state='*')
async def cb_bot_speed(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    speed = await measure_speed()
    text = f"⚡ سرعة الاستجابة\n\n📊 <b>{speed:.2f} ms</b>"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄", callback_data=f"bot_speed_{bot_id}", style="success")],
        [InlineKeyboardButton(text="‹ رجوع", callback_data=f"bot_panel_{bot_id}", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


@dp.callback_query_handler(text_startswith="bot_uptime_", state='*')
async def cb_bot_uptime(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    uptime = _time_module.time() - BOT_START_TIME
    text = f"⏱️ وقت التشغيل\n\n🕐 <b>{format_uptime(uptime)}</b>"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄", callback_data=f"bot_uptime_{bot_id}", style="success")],
        [InlineKeyboardButton(text="‹ رجوع", callback_data=f"bot_panel_{bot_id}", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


# ============================================================
# تحميل + حذف
# ============================================================
@dp.callback_query_handler(text_startswith="bot_download_", state='*')
async def cb_bot_download(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    b = await get_bot_by_id(bot_id)
    if not b:
        return
    file_path = Path(b["file_path"])
    if not file_path.exists():
        await callback.answer("الملف غير موجود.", show_alert=True)
        return
    try:
        await bot.send_document(callback.from_user.id, InputFile(str(file_path)))
    except Exception as e:
        await callback.answer(f"خطأ: {e}", show_alert=True)


@dp.callback_query_handler(text_startswith="bot_delete_", state='*')
async def cb_bot_delete(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    b = await get_bot_by_id(bot_id)
    if not b:
        return
    await stop_bot_process(bot_id)
    # احذف الملف الرئيسي
    try:
        Path(b["file_path"]).unlink(missing_ok=True)
    except Exception:
        pass
    # لو مشروع: احذف المجلد كامل
    if b["project_type"] == "project" and b["project_dir"]:
        shutil.rmtree(b["project_dir"], ignore_errors=True)
    await delete_bot(bot_id)
    await log_activity("حذف", f"#{bot_id}")
    text = f"✅ تم حذف البوت #{bot_id} نهائياً."
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤖 بوتاتي", callback_data="my_bots", style="primary")],
        [InlineKeyboardButton(text="‹ القائمة", callback_data="main_menu", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


# ============================================================
# إدارة ملفات المشروع
# ============================================================
@dp.callback_query_handler(text_startswith="proj_files_", state='*')
async def cb_proj_files(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    try:
        bot_id = int(callback.data.split("_")[2])
    except (IndexError, ValueError):
        return
    await show_project_files(callback.message, bot_id, 0, edit=True)


async def show_project_files(message: types.Message, bot_id: int, page: int = 0, edit: bool = True):
    b = await get_bot_by_id(bot_id)
    if not b or b["project_type"] != "project":
        return
    files = await list_project_files(bot_id)
    per_page = 20
    total_pages = max(1, (len(files) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    project_dir = Path(b["project_dir"])
    text = f"📁 ملفات المشروع #{bot_id}\n📊 إجمالي الملفات: {len(files)}\n📄 الصفحة: {page + 1}/{total_pages}\n\n"
    if not files:
        text += "لا توجد ملفات."
    else:
        for i, f in enumerate(files[page * per_page:(page + 1) * per_page], page * per_page + 1):
            try:
                rel = f.relative_to(project_dir)
                size = f.stat().st_size
                sz = f"{size / 1024:.1f}KB" if size < 1024 * 1024 else f"{size / (1024 * 1024):.1f}MB"
                text += f"{i}. <code>{sanitize_html(str(rel), 100)}</code> ({sz})\n"
            except Exception:
                continue
    rows = []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ السابق", callback_data=f"proj_page_{bot_id}_{page-1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton(text="التالي ➡️", callback_data=f"proj_page_{bot_id}_{page+1}"))
    if nav:
        rows.append(nav)
    rows.extend([
        [InlineKeyboardButton(text="✏️ تعديل", callback_data=f"proj_edit_{bot_id}", style="primary"),
         InlineKeyboardButton(text="➕ إضافة ملفات", callback_data=f"proj_add_{bot_id}", style="success")],
        [InlineKeyboardButton(text="🗑️ حذف", callback_data=f"proj_del_{bot_id}", style="danger"),
         InlineKeyboardButton(text="📥 تحميل ملفات محددة", callback_data=f"proj_get_{bot_id}", style="success")],
        [InlineKeyboardButton(text="📦 تحميل ZIP كامل", callback_data=f"proj_download_{bot_id}", style="success")],
        [InlineKeyboardButton(text="‹ رجوع", callback_data=f"bot_panel_{bot_id}", style="danger")],
    ])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        if edit:
            await message.edit_text(text, reply_markup=kb)
        else:
            await message.answer(text, reply_markup=kb)
    except Exception:
        await message.answer(text, reply_markup=kb)


@dp.callback_query_handler(text_startswith="proj_page_", state='*')
async def cb_proj_page(callback: types.CallbackQuery, state: FSMContext):
    try:
        _, _, bot_id, page = callback.data.split("_")
        await callback.answer()
        await show_project_files(callback.message, int(bot_id), int(page), edit=True)
    except Exception:
        await callback.answer("تعذر فتح الصفحة", show_alert=True)


@dp.callback_query_handler(text_startswith="proj_download_", state='*')
async def cb_proj_download(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer("⏳")
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    zip_path = await build_project_zip(bot_id)
    if not zip_path:
        await callback.answer("❌ فشل", show_alert=True)
        return
    try:
        await bot.send_document(
            callback.from_user.id,
            InputFile(str(zip_path)),
            caption=f"📦 المشروع #{bot_id} كامل"
        )
    except Exception as e:
        await callback.answer(f"خطأ: {e}", show_alert=True)
    finally:
        try:
            zip_path.unlink(missing_ok=True)
        except Exception:
            pass


@dp.callback_query_handler(text_startswith="proj_install_req_", state='*')
async def cb_proj_install_req(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[3])
    except (IndexError, ValueError):
        return
    await callback.answer("⏳")
    try:
        await callback.message.edit_text(
            f"📦 تثبيت متطلبات #{bot_id}...\n⏳ قد يستغرق دقائق.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⏳", callback_data="noop", style="primary")]
            ])
        )
    except Exception:
        pass
    ok, msg = await install_project_requirements(bot_id)
    await log_activity("تثبيت req" if ok else "فشل req", f"#{bot_id}")
    text = f"{'✅' if ok else '❌'} نتيجة التثبيت:\n\n<pre>{sanitize_html(msg, 3500)}</pre>"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎛️ المشروع", callback_data=f"bot_panel_{bot_id}", style="primary")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


@dp.callback_query_handler(text_startswith="proj_edit_", state='*')
async def cb_proj_edit(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    b = await get_bot_by_id(bot_id)
    if not b or b["project_type"] != "project":
        return
    files = await list_project_files(bot_id)
    if not files:
        await callback.answer("لا ملفات", show_alert=True)
        return
    text = "✏️ اختر الملف (اكتب رقمه):\n\n"
    for i, f in enumerate(files[:20], 1):
        try:
            text += f"{i}. <code>{sanitize_html(str(f.relative_to(Path(b['project_dir']))), 60)}</code>\n"
        except Exception:
            continue
    await state.update_data(proj_bot_id=bot_id, proj_files=[str(f) for f in files], mode="edit")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data=f"proj_files_{bot_id}", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await ProjectEditState.waiting_choice.set()


async def show_project_selection(message: types.Message, state: FSMContext, page: int = 0, edit: bool = True):
    data = await state.get_data()
    files = data.get("proj_files", [])
    bot_id = data.get("proj_bot_id")
    b = await get_bot_by_id(bot_id) if bot_id else None
    if not b:
        return
    per_page = 20
    total_pages = max(1, (len(files) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    mode = data.get("selection_mode", "delete")
    action = "حذف" if mode == "delete" else "تحميل"
    text = f"{ '🗑️' if mode == 'delete' else '📥' } حدد الملفات المراد {action}ها\nاكتب الأرقام مفصولة بفاصلة، مثال: 2,5,8\nالصفحة {page+1}/{total_pages} — الأرقام إجمالية لكل الصفحات\n\n"
    root = Path(b["project_dir"])
    for i, raw in enumerate(files[page*per_page:(page+1)*per_page], page*per_page + 1):
        fp = Path(raw)
        try:
            name = str(fp.relative_to(root))
        except Exception:
            name = fp.name
        text += f"{i}. <code>{sanitize_html(name, 100)}</code>\n"
    rows = []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ السابق", callback_data=f"proj_select_page_{page-1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton(text="التالي ➡️", callback_data=f"proj_select_page_{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="‹ إلغاء", callback_data=f"proj_files_{bot_id}", style="danger")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        if edit:
            await message.edit_text(text, reply_markup=kb)
        else:
            await message.answer(text, reply_markup=kb)
    except Exception:
        await message.answer(text, reply_markup=kb)


@dp.callback_query_handler(text_startswith="proj_select_page_", state='*')
async def cb_proj_select_page(callback: types.CallbackQuery, state: FSMContext):
    try:
        page = int(callback.data.rsplit("_", 1)[1])
        await callback.answer()
        await show_project_selection(callback.message, state, page, edit=True)
    except Exception:
        await callback.answer("تعذر فتح الصفحة", show_alert=True)


@dp.callback_query_handler(text_startswith="proj_del_", state='*')
async def cb_proj_del(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    try:
        bot_id = int(callback.data.split("_")[2])
    except (IndexError, ValueError):
        return
    b = await get_bot_by_id(bot_id)
    if not b or b["project_type"] != "project":
        return
    files = await list_project_files(bot_id)
    if not files:
        await callback.answer("لا توجد ملفات", show_alert=True)
        return
    await state.update_data(proj_bot_id=bot_id, proj_files=[str(f) for f in files], mode="delete", selection_mode="delete")
    await ProjectEditState.waiting_choice.set()
    await show_project_selection(callback.message, state, 0, edit=True)


@dp.message_handler(state=ProjectEditState.waiting_choice, content_types=types.ContentType.TEXT)
async def msg_proj_choice(message: types.Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("proj_bot_id")
    files = data.get("proj_files", [])
    mode = data.get("mode", "edit")
    if not bot_id or not files:
        await state.finish()
        return
    if mode == "delete":
        try:
            numbers = [int(x) for x in re.split(r"[,،\s]+", message.text.strip()) if x]
            indexes = sorted(set(n - 1 for n in numbers))
            if not indexes or any(i < 0 or i >= len(files) for i in indexes):
                raise ValueError
            deleted = []
            for idx in reversed(indexes):
                fp = Path(files[idx])
                if fp.is_file():
                    fp.unlink()
                    deleted.append(fp.name)
                    parent = fp.parent
                    while parent != Path((await get_bot_by_id(bot_id))["project_dir"]):
                        try:
                            parent.rmdir()
                            parent = parent.parent
                        except OSError:
                            break
            b = await get_bot_by_id(bot_id)
            await register_project_files(bot_id, Path(b["project_dir"]))
            await log_activity("حذف ملفات", f"#{bot_id} عدد {len(deleted)}")
            await message.answer(f"✅ تم حذف {len(deleted)} ملف/ملفات بنجاح.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📁 عرض الملفات", callback_data=f"proj_files_{bot_id}", style="primary")]
            ]))
        except ValueError:
            await message.answer("⚠️ أرقام غير صحيحة. مثال: 2,5,8")
            return
        except Exception as e:
            await message.answer(f"❌ {sanitize_html(str(e), 300)}")
        await state.finish()
        return

    try:
        idx = int(message.text.strip()) - 1
        if idx < 0 or idx >= len(files):
            raise ValueError
    except ValueError:
        await message.answer("⚠️ رقم غير صالح.")
        return
    file_path = Path(files[idx])

    # mode == "edit": اعرض المحتوى واطلب الجديد
    try:
        content = file_path.read_text(encoding="utf-8", errors="ignore")
        await state.update_data(proj_edit_path=str(file_path))
        await message.answer(
            f"📄 <code>{sanitize_html(file_path.name, 100)}</code>\n\n"
            f"<pre>{sanitize_html(content[:2500], 2500)}</pre>\n\n"
            "أرسل الكود الجديد كاملاً:"
        )
        await ProjectEditState.waiting_content.set()
    except Exception as e:
        await message.answer(f"❌ {e}")
        await state.finish()


@dp.message_handler(state=ProjectEditState.waiting_content, content_types=types.ContentType.TEXT)
async def msg_proj_content(message: types.Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("proj_bot_id")
    path = data.get("proj_edit_path")
    if not bot_id or not path:
        await state.finish()
        return
    try:
        Path(path).write_text(message.text, encoding="utf-8")
        await log_activity("تعديل ملف", f"#{bot_id} {Path(path).name}")
        text = f"✅ تم حفظ <code>{sanitize_html(Path(path).name, 100)}</code>"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎛️ المشروع", callback_data=f"bot_panel_{bot_id}", style="primary")],
        ])
        await message.answer(text, reply_markup=kb)
    except Exception as e:
        await message.answer(f"❌ {e}")
    await state.finish()


@dp.callback_query_handler(text_startswith="proj_get_", state='*')
async def cb_proj_get(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    try:
        bot_id = int(callback.data.split("_")[2])
    except (IndexError, ValueError):
        return
    b = await get_bot_by_id(bot_id)
    files = await list_project_files(bot_id)
    if not b or not files:
        await callback.answer("لا توجد ملفات", show_alert=True)
        return
    await state.update_data(proj_bot_id=bot_id, proj_files=[str(f) for f in files], selection_mode="download")
    await ProjectEditState.waiting_download.set()
    await show_project_selection(callback.message, state, 0, edit=True)


@dp.message_handler(state=ProjectEditState.waiting_download, content_types=types.ContentType.TEXT)
async def msg_proj_download_selected(message: types.Message, state: FSMContext):
    data = await state.get_data()
    files = data.get("proj_files", [])
    bot_id = data.get("proj_bot_id")
    try:
        indexes = sorted(set(int(x) - 1 for x in re.split(r"[,،\s]+", message.text.strip()) if x))
        if not indexes or any(i < 0 or i >= len(files) for i in indexes):
            raise ValueError
    except ValueError:
        await message.answer("⚠️ أرقام غير صحيحة. مثال: 1,3,7")
        return
    sent = 0
    for idx in indexes:
        fp = Path(files[idx])
        if fp.is_file():
            try:
                await bot.send_document(message.chat.id, InputFile(str(fp)), caption=fp.name[:900])
                sent += 1
            except Exception as e:
                await message.answer(f"تعذر إرسال {sanitize_html(fp.name, 100)}: {sanitize_html(str(e), 150)}")
    await message.answer(f"✅ تم إرسال {sent} ملف/ملفات.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📁 العودة لملفات المشروع", callback_data=f"proj_files_{bot_id}", style="primary")]
    ]))
    await state.finish()


@dp.callback_query_handler(text_startswith="proj_add_", state='*')
async def cb_proj_add(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    b = await get_bot_by_id(bot_id)
    if not b or b["project_type"] != "project":
        return
    await state.update_data(proj_bot_id=bot_id)
    text = "➕ إضافة ملف للمشروع\n\nأرسل الملف (سيوضع في الجذر):"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data=f"bot_panel_{bot_id}", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await ProjectEditState.waiting_upload.set()


@dp.message_handler(content_types=types.ContentType.DOCUMENT, state=ProjectEditState.waiting_upload)
async def msg_proj_add_file(message: types.Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("proj_bot_id")
    if not bot_id:
        await state.finish()
        return
    b = await get_bot_by_id(bot_id)
    if not b or not b["project_dir"]:
        await message.answer("❌ المشروع غير موجود")
        await state.finish()
        return
    doc = message.document
    project_dir = Path(b["project_dir"])
    safe_name = Path(doc.file_name or "uploaded_file").name
    target = project_dir / safe_name
    try:
        file_info = await bot.get_file(doc.file_id)
        await bot.download_file(file_info.file_path, destination=target)
        await register_project_files(bot_id, project_dir)
        await log_activity("إضافة ملف", f"#{bot_id} {safe_name}")
        await message.answer(
            f"✅ تمت إضافة <code>{sanitize_html(safe_name, 100)}</code>\n"
            "📎 ابعت الملف التالي، أو اضغط إنهاء بعد ما تخلص.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ إنهاء الإضافة", callback_data=f"proj_files_{bot_id}", style="success")]
            ])
        )
        # Keep the state active so additional documents and Telegram albums are accepted.
    except Exception as e:
        await message.answer(f"❌ {sanitize_html(str(e), 300)}")






# ============================================================
# رفع موقع
# ============================================================
@dp.callback_query_handler(text='upload_site', state='*')
async def cb_upload_site(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    text = (
        "🌐 رفع موقع\n\n"
        "📝 .html أو .htm أو .php — الحد 20MB\n\n"
        "👇 أرسل الملف:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data="main_menu", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await UploadSiteState.waiting_file.set()


@dp.message_handler(content_types=types.ContentType.DOCUMENT, state=UploadSiteState.waiting_file)
async def handle_site_upload(message: types.Message, state: FSMContext):
    doc = message.document
    if not doc.file_name.endswith((".html", ".htm", ".php")):
        await message.answer("⚠️ يجب .html أو .htm أو .php")
        return
    if doc.file_size > 20 * 1024 * 1024:
        await message.answer("⚠️ الحد 20MB")
        return

    safe_name = f"{uuid.uuid4().hex[:8]}_{doc.file_name}"
    dest = SITES_DIR / safe_name
    try:
        file_info = await bot.get_file(doc.file_id)
        await bot.download_file(file_info.file_path, destination=dest)
        site_url = await build_site_url(dest)
        site_id = await add_site(doc.file_name, str(dest), site_url)
        await log_activity("رفع موقع", f"#{site_id} {doc.file_name}")

        text = (
            f"✅ تم رفع الموقع\n\n"
            f"🆔 #{site_id}\n"
            f"📄 <code>{sanitize_html(doc.file_name, 200)}</code>\n"
            f"🔗 <code>{sanitize_html(site_url, 200)}</code>\n\n"
        )
        if is_valid_public_url(site_url):
            text += "💡 الرابط جاهز."
        else:
            text += "⚠️ الرابط localhost — اضبط IP عام من الإعدادات."

        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📁 مواقعي", callback_data="my_sites", style="success")],
            [InlineKeyboardButton(text="‹ القائمة", callback_data="main_menu", style="danger")],
        ])
        await message.answer(text, reply_markup=kb)
        await state.finish()
    except Exception as e:
        logger.error(f"Site upload: {e}", exc_info=True)
        await message.answer(f"❌ {sanitize_html(str(e), 300)}")
        await state.finish()


@dp.callback_query_handler(text='my_sites', state='*')
async def cb_my_sites(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    sites = await get_all_sites()
    if not sites:
        text = "📁 لا توجد مواقع."
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🌐 رفع موقع", callback_data="upload_site", style="success")],
            [InlineKeyboardButton(text="‹ رجوع", callback_data="main_menu", style="danger")],
        ])
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except Exception:
            await callback.message.answer(text, reply_markup=kb)
        return
    text = f"📁 مواقعك ({len(sites)}):\n\n"
    kb = InlineKeyboardMarkup(inline_keyboard=[])
    for s in sites:
        url_ok = is_valid_public_url(s["site_url"])
        icon = "🟢" if url_ok else "🟡"
        text += f"{icon} #{s['id']} — {sanitize_html(s['file_name'], 60)}\n"
        kb.inline_keyboard.append([
            InlineKeyboardButton(
                text=f"{icon} #{s['id']} — {s['file_name'][:30]}",
                callback_data=f"site_panel_{s['id']}",
                style="success" if url_ok else "primary"
            )
        ])
    kb.inline_keyboard.append([InlineKeyboardButton(text="🌐 رفع موقع", callback_data="upload_site", style="success")])
    kb.inline_keyboard.append([InlineKeyboardButton(text="‹ رجوع", callback_data="main_menu", style="danger")])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


async def render_site_panel(chat_id: int, message_id: Optional[int], site_id: int):
    s = await get_site_by_id(site_id)
    if not s:
        await safe_send(chat_id, "❌ الموقع غير موجود.")
        return
    url_ok = is_valid_public_url(s["site_url"])
    text = (
        f"🌐 إدارة الموقع #{site_id}\n\n"
        f"📄 <code>{sanitize_html(s['file_name'], 100)}</code>\n"
        f"🔗 <code>{sanitize_html(s['site_url'] or 'غير محدد', 200)}</code>\n"
        f"📊 {'🟢 جاهز' if url_ok else '🟡 يحتاج IP'}\n"
        f"🕒 {s['created_at']}\n"
    )
    if not url_ok:
        text += "\n⚠️ الرابط localhost — لن يفتح من جهازك."
    kb = site_control_keyboard(site_id, url_ok)
    try:
        if message_id:
            await bot.edit_message_text(text, chat_id, message_id, reply_markup=kb)
        else:
            await bot.send_message(chat_id, text, reply_markup=kb)
    except Exception:
        pass


@dp.callback_query_handler(text_startswith="site_panel_", state='*')
async def cb_site_panel(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        site_id = int(parts[2])
    except (IndexError, ValueError):
        return
    await render_site_panel(callback.message.chat.id, callback.message.message_id, site_id)


@dp.callback_query_handler(text_startswith="site_open_", state='*')
async def cb_site_open(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    parts = callback.data.split("_")
    try:
        site_id = int(parts[2])
    except (IndexError, ValueError):
        return
    s = await get_site_by_id(site_id)
    if not s or not is_valid_public_url(s["site_url"]):
        await callback.answer("⚠️ الرابط غير صالح", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔗 فتح", url=s["site_url"], style="success")],
        [InlineKeyboardButton(text="‹ رجوع", callback_data=f"site_panel_{site_id}", style="danger")],
    ])
    await callback.message.answer(f"🔗 #{site_id}", reply_markup=kb)
    await callback.answer()


@dp.callback_query_handler(text_startswith="site_download_", state='*')
async def cb_site_download(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        site_id = int(parts[2])
    except (IndexError, ValueError):
        return
    s = await get_site_by_id(site_id)
    if not s:
        return
    fp = Path(s["file_path"])
    if not fp.exists():
        await callback.answer("الملف غير موجود", show_alert=True)
        return
    try:
        await bot.send_document(callback.from_user.id, InputFile(str(fp)))
    except Exception as e:
        await callback.answer(f"خطأ: {e}", show_alert=True)


@dp.callback_query_handler(text_startswith="site_delete_", state='*')
async def cb_site_delete(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        site_id = int(parts[2])
    except (IndexError, ValueError):
        return
    s = await get_site_by_id(site_id)
    if not s:
        return
    try:
        Path(s["file_path"]).unlink(missing_ok=True)
    except Exception:
        pass
    async with db_cursor() as conn:
        conn.execute("DELETE FROM sites WHERE id = ?", (site_id,))
    await log_activity("حذف موقع", f"#{site_id}")
    text = f"✅ تم حذف الموقع #{site_id}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📁 مواقعي", callback_data="my_sites", style="primary")],
        [InlineKeyboardButton(text="‹ القائمة", callback_data="main_menu", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


# ============================================================
# إحصائيات + سجل
# ============================================================
@dp.callback_query_handler(text='stats', state='*')
async def cb_stats(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    bots = await get_all_bots()
    sites = await get_all_sites()
    running = sum(1 for b in bots if b["status"] == "running")
    projects = sum(1 for b in bots if b["project_type"] == "project")
    singles = len(bots) - projects

    try:
        size = sum(f.stat().st_size for f in UPLOADS_DIR.rglob("*") if f.is_file()) / (1024 * 1024)
    except Exception:
        size = 0
    try:
        db_size = DB_PATH.stat().st_size / (1024 * 1024)
    except Exception:
        db_size = 0

    speed = await measure_speed()
    uptime = _time_module.time() - BOT_START_TIME

    text = (
        "━━━━━━━━━━━━━━━━━━━\n"
        "📊 إحصائيات\n"
        "━━━━━━━━━━━━━━━━━━━\n\n"
        "🤖 <b>البوتات:</b>\n"
        f"  ▫️ الإجمالي: {len(bots)}\n"
        f"  ▫️ 🟢 يعمل: {running}\n"
        f"  ▫️ 📄 مفرد: {singles}\n"
        f"  ▫️ 📦 مشاريع: {projects}\n\n"
        "🌐 <b>المواقع:</b>\n"
        f"  ▫️ الإجمالي: {len(sites)}\n\n"
        "💾 <b>التخزين:</b>\n"
        f"  ▫️ الرفعات: {size:.2f} MB\n"
        f"  ▫️ القاعدة: {db_size:.2f} MB\n\n"
        "⚡ <b>الأداء:</b>\n"
        f"  ▫️ السرعة: {speed:.2f} ms\n"
        f"  ▫️ التشغيل: {format_uptime(uptime)}\n"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 تحديث", callback_data="stats", style="success")],
        [InlineKeyboardButton(text="‹ رجوع", callback_data="main_menu", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


@dp.callback_query_handler(text='activity_log', state='*')
async def cb_activity_log(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    async with db_cursor() as conn:
        rows = conn.execute("SELECT * FROM activity_log ORDER BY created_at DESC LIMIT 30").fetchall()
    if not rows:
        text = "📜 لا يوجد سجل."
    else:
        text = "📜 آخر 30 عملية:\n\n<pre>"
        for r in rows:
            ts = r["created_at"][:19] if r["created_at"] else ""
            text += f"[{ts}] {r['action']}: {r['details'] or ''}\n"
        text += "</pre>"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 تحديث", callback_data="activity_log", style="success")],
        [InlineKeyboardButton(text="‹ رجوع", callback_data="main_menu", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


# ============================================================
# الإعدادات
# ============================================================
@dp.callback_query_handler(text='settings', state='*')
async def cb_settings(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    host = await get_site_host_url()
    keys = await get_ai_api_keys()
    ai_status = f"✅ {len(keys)} مفتاح" if keys else "❌ لا يوجد"
    text = (
        "⚙️ الإعدادات\n\n"
        f"🔗 رابط المواقع: <code>{sanitize_html(host, 200)}</code>\n"
        f"🤖 مفاتيح AI: {ai_status}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔗 ضبط IP/دومين", callback_data="settings_set_ip", style="success")],
        [InlineKeyboardButton(text="🤖 مفاتيح AI", callback_data="settings_ai_keys", style="success")],
        [InlineKeyboardButton(text="🔄 مزامنة الروابط", callback_data="settings_sync", style="primary")],
        [InlineKeyboardButton(text="‹ رجوع", callback_data="main_menu", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


@dp.callback_query_handler(text='settings_set_ip', state='*')
async def cb_settings_set_ip(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    text = "🔗 أرسل الرابط الجديد (http:// أو https://):\n\nمثال: <code>http://192.168.1.10:8082</code>"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data="settings", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await SetSiteIPState.waiting_url.set()


@dp.message_handler(state=SetSiteIPState.waiting_url, content_types=types.ContentType.TEXT)
async def msg_set_site_ip(message: types.Message, state: FSMContext):
    url = message.text.strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        await message.answer("⚠️ يجب http:// أو https://")
        return
    if any(x in url.lower() for x in ("localhost", "127.0.0.1", "0.0.0.0")):
        await message.answer("⚠️ لا يمكن localhost أو 127.0.0.1")
        return
    url = url.rstrip("/")
    await set_config("site_host_url", url)
    async with db_cursor() as conn:
        sites = conn.execute("SELECT id, file_path FROM sites").fetchall()
        for s in sites:
            new_url = await build_site_url(Path(s["file_path"]))
            conn.execute("UPDATE sites SET site_url = ? WHERE id = ?", (new_url, s["id"]))
    await log_activity("رابط المواقع", url)
    text = f"✅ تم الحفظ:\n<code>{sanitize_html(url, 200)}</code>\n\n🔄 تم تحديث {len(sites)} موقع."
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚙️ الإعدادات", callback_data="settings", style="primary")],
    ])
    await message.answer(text, reply_markup=kb)
    await state.finish()


@dp.callback_query_handler(text='settings_ai_keys', state='*')
async def cb_settings_ai_keys(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    keys = await get_ai_api_keys()
    text = "🤖 إدارة مفاتيح AI\n\n"
    if keys:
        text += f"📊 {len(keys)} مفتاح:\n"
        for i, k in enumerate(keys, 1):
            text += f"{i}. <code>{k[:8]}...{k[-4:]}</code>\n"
    else:
        text += "❌ لا يوجد مفاتيح.\nأضف مفتاح OpenRouter."
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ إضافة", callback_data="settings_ai_add", style="success")],
        [InlineKeyboardButton(text="🗑️ حذف الكل", callback_data="settings_ai_clear", style="danger")],
        [InlineKeyboardButton(text="‹ رجوع", callback_data="settings", style="primary")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


@dp.callback_query_handler(text='settings_ai_add', state='*')
async def cb_settings_ai_add(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    text = "➕ أرسل مفتاح OpenRouter\n\n💡 من: https://openrouter.ai/keys"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إلغاء", callback_data="settings_ai_keys", style="danger")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await AddAIKeyState.waiting_key.set()


@dp.message_handler(state=AddAIKeyState.waiting_key, content_types=types.ContentType.TEXT)
async def msg_add_ai_key(message: types.Message, state: FSMContext):
    new_key = message.text.strip()
    if not new_key or len(new_key) < 20:
        await message.answer("⚠️ مفتاح قصير.")
        return
    raw = await get_config("openrouter_keys", "[]")
    try:
        keys = json.loads(raw)
        if not isinstance(keys, list):
            keys = []
    except Exception:
        keys = []
    if new_key in keys:
        await message.answer("ℹ️ مضاف مسبقاً.")
        await state.finish()
        return
    keys.append(new_key)
    await set_config("openrouter_keys", json.dumps(keys))
    try:
        await message.delete()
    except Exception:
        pass
    await log_activity("مفتاح AI", f"إجمالي: {len(keys)}")
    text = f"✅ تم. إجمالي: {len(keys)}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤖 المفاتيح", callback_data="settings_ai_keys", style="primary")],
    ])
    await message.answer(text, reply_markup=kb)
    await state.finish()


@dp.callback_query_handler(text='settings_ai_clear', state='*')
async def cb_settings_ai_clear(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    await set_config("openrouter_keys", "[]")
    await log_activity("حذف مفاتيح AI")
    text = "✅ تم حذف كل المفاتيح."
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤖 المفاتيح", callback_data="settings_ai_keys", style="primary")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


@dp.callback_query_handler(text='settings_sync', state='*')
async def cb_settings_sync(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    async with db_cursor() as conn:
        sites = conn.execute("SELECT id, file_path FROM sites").fetchall()
        for s in sites:
            new_url = await build_site_url(Path(s["file_path"]))
            conn.execute("UPDATE sites SET site_url = ? WHERE id = ?", (new_url, s["id"]))
    text = f"✅ تم تحديث {len(sites)} موقع."
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ رجوع", callback_data="settings", style="primary")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


# ============================================================
# إعادة تشغيل الكل
# ============================================================
@dp.callback_query_handler(text='restart_all', state='*')
async def cb_restart_all(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer("⏳")
    bots = await get_all_bots()
    if not bots:
        try:
            await callback.message.edit_text(
                "🤖 لا توجد بوتات.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="‹ رجوع", callback_data="main_menu", style="danger")],
                ])
            )
        except Exception:
            pass
        return
    try:
        await callback.message.edit_text(
            f"🔄 إعادة تشغيل {len(bots)} بوت...\n⏳ قد يستغرق دقائق.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⏳", callback_data="noop", style="primary")]
            ])
        )
    except Exception:
        pass
    started = 0
    failed = 0
    for b in bots:
        if b["bot_token"]:
            await stop_bot_process(b["id"])
            ok, _ = await run_bot_process(b["id"], b["file_path"])
            if ok:
                started += 1
            else:
                failed += 1
    text = f"✅ تم\n\n🟢 نجح: {started}\n🔴 فشل: {failed}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤖 بوتاتي", callback_data="my_bots", style="primary")],
        [InlineKeyboardButton(text="‹ القائمة", callback_data="main_menu", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


# ============================================================
# WARD-AI
# ============================================================
@dp.callback_query_handler(text_startswith="bot_ai_clear_", state='*')
async def cb_bot_ai_clear(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer("🗑️")
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[3])
    except (IndexError, ValueError):
        return
    await state.update_data(ai_bot_id=bot_id, ai_history=[])
    text = f"🤖 WARD-AI — #{bot_id}\n\n✅ تم حذف التاريخ.\n\nاكتب سؤالك:"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ إنهاء", callback_data=f"bot_panel_{bot_id}", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await AskAIState.waiting_question.set()


@dp.callback_query_handler(text_startswith="bot_ai_", state='*')
async def cb_bot_ai(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.answer()
    parts = callback.data.split("_")
    try:
        bot_id = int(parts[2])
    except (IndexError, ValueError):
        return
    keys = await get_ai_api_keys()
    if not keys:
        await callback.answer("⚠️ لا يوجد مفتاح AI.\nضيفه من الإعدادات.", show_alert=True)
        return
    await state.update_data(ai_bot_id=bot_id, ai_history=[])
    text = (
        f"🤖 WARD-AI — #{bot_id}\n\n"
        "اكتب سؤالك وسيتم إرفاق سجل الأخطاء.\n\n"
        "💡 أمثلة:\n"
        "▫️ لماذا توقف بوتي؟\n"
        "▫️ في خطأ في السجل، شخّصه\n"
        "▫️ أضف ميزة كذا\n\n"
        "اضغط 'إنهاء' للخروج."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑️ حذف المحادثة", callback_data=f"bot_ai_clear_{bot_id}", style="danger")],
        [InlineKeyboardButton(text="‹ إنهاء", callback_data=f"bot_panel_{bot_id}", style="danger")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)
    await AskAIState.waiting_question.set()


@dp.message_handler(state=AskAIState.waiting_question, content_types=types.ContentType.TEXT)
async def msg_ask_ai(message: types.Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("ai_bot_id")
    history = data.get("ai_history", [])
    if not bot_id:
        await state.finish()
        return
    b = await get_bot_by_id(bot_id)
    if not b:
        await message.answer("❌")
        await state.finish()
        return

    error_log = await read_log_file(bot_id, max_chars=2500, only_errors=True)
    user_content = (
        f"سجل الأخطاء:\n```\n{error_log}\n```\n\n"
        f"سؤال: {message.text}"
    )
    messages = history + [{"role": "user", "content": user_content}]

    thinking = await message.answer("🤖 WARD-AI يفكّر...")
    ok, reply = await ask_ai(messages, AI_SYSTEM_PROMPT)
    try:
        await thinking.delete()
    except Exception:
        pass

    if ok:
        new_history = history + [
            {"role": "user", "content": message.text},
            {"role": "assistant", "content": reply}
        ]
        new_history = new_history[-4:]
        await state.update_data(ai_history=new_history)
        formatted = format_ai_reply(reply)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🗑️ حذف", callback_data=f"bot_ai_clear_{bot_id}", style="danger")],
            [InlineKeyboardButton(text="‹ إنهاء", callback_data=f"bot_panel_{bot_id}", style="danger")],
        ])
        try:
            await message.answer(f"🤖 {formatted}", reply_markup=kb)
        except Exception:
            await message.answer(f"🤖 {reply[:4000]}", reply_markup=kb, parse_mode=None)
    else:
        await message.answer(f"❌ {reply}")
    await AskAIState.waiting_question.set()


# ============================================================
# التشغيل
# ============================================================
async def main():
    await init_db()
    logger.info("=" * 50)
    logger.info("WARD Hosting v3 — Starting...")
    logger.info(f"Owner: {OWNER_ID}")
    logger.info("=" * 50)
    try:
        await dp.start_polling()
    except Exception as e:
        logger.critical(f"Polling crashed: {e}", exc_info=True)
        raise


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped.")
