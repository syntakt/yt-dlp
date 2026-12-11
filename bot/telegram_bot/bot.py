#!/usr/bin/env python3
"""
YT-DLP Telegram Bot — русскоязычный интерфейс
"""

import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import html as _html
from functools import wraps
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, urlencode, parse_qs, urlunparse

from telegram import (
    Bot,
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputFile,
    InputTextMessageContent,
    Message,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

import config
import database as db
import fileserver
import worker_rpc
import runtime
import feature_store
import features
import media_options
from safe_urls import canonical_url
from worker_rpc import download_video, download_work_in_progress, get_video_info, get_thumbnail, download_torrent, fetch_magnet_metadata
from downloader import (
    DownloadCancelledError,
    DownloadResult,
    FormatInfo,
    ProgressTracker,
    TorrentMeta,
    VideoInfo,
    disk_has_capacity,
    get_best_video_formats,
    height_from_resolution,
    parse_torrent_file,
    run_blocking,
    shutdown_executor,
)

# ── Logging ──────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


class _TokenMaskFilter(logging.Filter):
    """Заменяет токен бота на <TOKEN> во всех лог-сообщениях."""

    def __init__(self, token: str):
        super().__init__()
        self._token = token

    def _mask(self, text: str) -> str:
        return text.replace(self._token, "<TOKEN>") if self._token else text

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._token:
            return True
        if isinstance(record.msg, str):
            record.msg = self._mask(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self._mask(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            else:
                args = record.args if isinstance(record.args, tuple) else (record.args,)
                record.args = tuple(
                    self._mask(a) if isinstance(a, str) else a
                    for a in args
                )
        # Маскируем exc_text (кешированный traceback) — без этого токен утекает
        # через TelegramError, который содержит URL с токеном в str(exception)
        if record.exc_text:
            record.exc_text = self._mask(record.exc_text)
        if record.exc_info and record.exc_info[1]:
            # Перезаписываем args исключения, чтобы при форматировании токен не утёк
            exc = record.exc_info[1]
            if hasattr(exc, 'args') and exc.args:
                exc.args = tuple(
                    self._mask(a) if isinstance(a, str) else a
                    for a in exc.args
                )
        if record.stack_info:
            record.stack_info = self._mask(record.stack_info)
        return True


class _TokenMaskFormatter(logging.Formatter):
    """Форматтер, маскирующий токен в финальном выводе (включая traceback)."""

    def __init__(self, token: str, fmt=None, datefmt=None):
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._token = token

    def format(self, record: logging.LogRecord) -> str:
        output = super().format(record)
        if self._token:
            output = output.replace(self._token, "<TOKEN>")
        return _safe_error_text(output)


# ── Session state keys ───────────────────────────────────────────────────────────
KEY_MAIN_MENU_MSG = "main_menu_msg_id"  # message_id последнего сообщения главного меню
KEY_QUALITY_MSG = "quality_menu_msg_id"  # message_id меню выбора качества (для удаления при новой ссылке)
KEY_BOUND_SESSIONS = "_bound_sessions"
KEY_RESOLVE_SESSIONS = "_resolve_sessions"
KEY_TORRENT_SESSIONS = "_torrent_sessions"  # token -> {"meta": TorrentMeta}
# Ожидание диапазона отрывка: {"message": Message, "format_id": str, "duration": int}
KEY_PENDING_CLIP = "_pending_clip"
# (chat_id, message_id) -> (start, end): передаёт диапазон в _handle_download_callback
KEY_CLIP_RANGES = "_clip_ranges"

# Промежуточное хранилище .torrent-файлов (magnet-метаданные и загруженные документы).
# Под DOWNLOAD_DIR (том /downloads доступен на запись); чистится после загрузки/по TTL.
_TORRENTS_STAGE_DIR = config.DOWNLOAD_DIR / "torrents"
# magnet:?xt=urn:btih:<40 hex | 32 base32>
_MAGNET_RE = re.compile(
    r"magnet:\?[^\s<>\"']*xt=urn:btih:(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})[^\s<>\"']*",
    re.IGNORECASE,
)


def _session_key(chat_id: int, message_id: int) -> tuple[int, int]:
    return chat_id, message_id


# ── Каталоги активных загрузок ───────────────────────────────────────────────────
#
# _cleanup_job удаляет всё в DOWNLOAD_DIR старше TTL по mtime каталога верхнего
# уровня (user_<id>). Но mtime user_<id> НЕ обновляется при записи внутрь
# user_<id>/pl_7/, поэтому долгая загрузка (плейлист — до DOWNLOAD_TIMEOUT×items,
# торрент — до TORRENT_TIMEOUT) сносилась прямо во время работы.
# Здесь ведём реестр активных каталогов, который очистка обязана пропускать.
_ACTIVE_DIRS: set[Path] = set()


def _mark_dir_active(path: Path) -> Path:
    resolved = path.resolve()
    _ACTIVE_DIRS.add(resolved)
    return resolved


def _unmark_dir_active(resolved: Path) -> None:
    _ACTIVE_DIRS.discard(resolved)


def _is_dir_in_use(item: Path) -> bool:
    """True, если item — активный каталог загрузки или его родитель."""
    try:
        resolved = item.resolve()
    except OSError:
        return False
    return download_work_in_progress(resolved) or any(
        active == resolved or resolved in active.parents for active in _ACTIVE_DIRS
    )


# ── Анти-флуд по пользователю ────────────────────────────────────────────────────

_USER_ACTIONS: dict[int, list[float]] = {}


def _allow_user_action(user_id: int) -> bool:
    """Token bucket на «дорогие» действия (разбор ссылок, .torrent).

    _claim_download ограничивает только одновременные загрузки, поэтому один
    пользователь мог бесконечно наполнять очередь запросов метаданных.
    """
    limit = config.USER_ACTIONS_PER_MINUTE
    now = time.monotonic()
    if len(_USER_ACTIONS) > 10_000:
        for uid in [u for u, hits in _USER_ACTIONS.items() if not hits or now - hits[-1] > 60]:
            _USER_ACTIONS.pop(uid, None)
    hits = [h for h in _USER_ACTIONS.get(user_id, ()) if now - h < 60]
    if len(hits) >= limit:
        _USER_ACTIONS[user_id] = hits
        return False
    hits.append(now)
    _USER_ACTIONS[user_id] = hits
    return True


# ── Сборка сообщений в пределах лимита Telegram ──────────────────────────────────

_TG_TEXT_LIMIT = 4096
_TG_SAFE_BUDGET = 3800   # запас на служебные строки и «показано N из M»


def _join_within_limit(
    lines: list[str], budget: int = _TG_SAFE_BUDGET
) -> tuple[str, int]:
    """Склеивает строки, пока помещаются в бюджет.

    Возвращает (текст, число невлезших строк). Режем ПО СТРОКАМ, а не по
    символам: обрезка HTML посередине тега ломает parse_mode=HTML.
    """
    out: list[str] = []
    total = 0
    for i, line in enumerate(lines):
        add = len(line) + 1
        if total + add > budget:
            return "\n".join(out), len(lines) - i
        out.append(line)
        total += add
    return "\n".join(out), 0


def _remember_bound_session(ctx, chat_id: int, message_id: int, url: str, info: VideoInfo) -> None:
    sessions = ctx.user_data.setdefault(KEY_BOUND_SESSIONS, {})
    sessions[_session_key(chat_id, message_id)] = (info, url)
    while len(sessions) > 50:
        sessions.pop(next(iter(sessions)))


def _forget_bound_session(ctx, chat_id: int, message_id: int) -> None:
    sessions = ctx.user_data.get(KEY_BOUND_SESSIONS) or {}
    sessions.pop(_session_key(chat_id, message_id), None)


def _restore_session(ctx, chat_id: int, message_id: int, user_id: int = 0):
    """Restore VideoInfo and URL from DB session (by message_id), fallback to user_data.

    DB session is authoritative: each quality menu is saved with its own
    (chat_id, message_id) key, so multiple videos don't interfere.
    user_data is a fallback for single-URL flow or when DB write failed.

    Returns (info, url) or (None, None).
    """
    # DB first — keyed by message_id + user_id, correct even with multiple videos
    try:
        session = db.get_session(chat_id, message_id, user_id=user_id)
    except sqlite3.Error as e:
        logger.warning("DB session lookup failed: %s", e)
        session = None
    if session:
        try:
            info = _deserialize_video_info(session["video_info_json"])
            url = session["url"]
            return info, url
        except Exception as e:
            logger.warning("restore_session failed: %s", e)
    fallback = (ctx.user_data.get(KEY_BOUND_SESSIONS) or {}).get(
        _session_key(chat_id, message_id)
    )
    if fallback:
        return fallback
    return None, None


# ── Session serialization (persist quality-menu state across restarts) ───────────

def _serialize_video_info(info: VideoInfo) -> str:
    return json.dumps(asdict(info))


def _deserialize_video_info(data: str) -> VideoInfo:
    d = json.loads(data)
    formats = [FormatInfo(**f) for f in d.pop("formats", [])]
    return VideoInfo(formats=formats, **d)


# ── Поддерживаемые платформы (текст для /start и /help) ─────────────────────────

SUPPORTED_SITES_TEXT = (
    "📌 <b>Поддерживаемые платформы:</b>\n"
    "• <b>Видео:</b> YouTube, Vimeo, Dailymotion, Rutube, ВКонтакте, OK.ru\n"
    "• <b>Соцсети:</b> Instagram, TikTok, Twitter/X, Facebook, Pinterest\n"
    "• <b>Стриминг:</b> Twitch, Kick, YouTube Live\n"
    "• <b>Музыка:</b> SoundCloud, Bandcamp, Mixcloud, YouTube Music\n"
    "• <b>Новости/прочее:</b> Reddit, Telegram, Coub, и 1000+ других\n"
    "(<a href='https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md'>полный список</a>)"
)


# ── Декораторы ───────────────────────────────────────────────────────────────────

def require_auth(func):
    """Отклоняет неавторизованных пользователей."""
    @wraps(func)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        # channel_post / анонимные апдейты не имеют пользователя — игнорируем,
        # иначе AttributeError на user.id
        if user is None or update.effective_message is None:
            return
        try:
            db.upsert_user(user.id, user.username, user.full_name)
            if db.is_super_admin(user.id):
                return await func(update, ctx)
            if not db.is_authorized(user.id):
                row = db.get_user(user.id)
                if row and not row["is_approved"] and not row["is_banned"]:
                    await update.effective_message.reply_text(
                        "⏳ Ваша заявка на доступ ожидает одобрения администратора.\n"
                        "Вы получите уведомление после одобрения."
                    )
                elif row and row["is_banned"]:
                    await update.effective_message.reply_text("🚫 Вы заблокированы и не можете использовать этого бота.")
                else:
                    await _send_access_request(update, ctx)
                return
        except sqlite3.Error as e:
            logger.error("DB error in require_auth: %s", e)
            await update.effective_message.reply_text("⚠️ Временная ошибка. Попробуйте позже.")
            return
        return await func(update, ctx)
    return wrapper


def require_admin(func):
    """Отклоняет не-администраторов (только ADMIN_IDS из .env)."""
    @wraps(func)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if user is None or update.effective_message is None:
            return
        try:
            if not db.is_super_admin(user.id):
                await update.effective_message.reply_text("🚫 Требуется доступ администратора.")
                return
        except sqlite3.Error as e:
            logger.error("DB error in require_admin: %s", e)
            await update.effective_message.reply_text("⚠️ Временная ошибка. Попробуйте позже.")
            return
        return await func(update, ctx)
    return wrapper


# ── Запрос доступа ───────────────────────────────────────────────────────────────

async def _send_access_request(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    db.upsert_user(user.id, user.username, user.full_name)

    # Забаненный пользователь не может зарегистрироваться даже при open-режиме
    row = db.get_user(user.id)
    if row and row["is_banned"]:
        await update.effective_message.reply_text(
            "🚫 Вы заблокированы и не можете использовать этого бота."
        )
        return

    if config.REGISTRATION_MODE == "open":
        db.approve_user(user.id, 0)
        await update.effective_message.reply_text(
            "✅ Регистрация открыта! Вы получили доступ.\n"
            "Отправьте /start для начала."
        )
        return

    await update.effective_message.reply_text(
        "👋 Добро пожаловать! Это приватный бот.\n\n"
        "Ваша заявка на доступ отправлена администратору.\n"
        "Пожалуйста, ожидайте одобрения."
    )

    # Уведомляем администраторов — не чаще раза в 24 ч на пользователя:
    # без троттлинга неодобренный пользователь мог флудить админам,
    # повторяя /start (каждый раз всем уходила «Новая заявка»)
    if not db.mark_access_request_notified(user.id):
        return

    uname = f"@{_esc(user.username)}" if user.username else _esc(user.full_name)
    msg = (
        f"🔔 <b>Новая заявка на доступ</b>\n\n"
        f"👤 Имя: {_esc(user.full_name)}\n"
        f"🔗 Username: {uname}\n"
        f"🆔 ID: <code>{user.id}</code>"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Одобрить", callback_data=f"approve:{user.id}"),
        InlineKeyboardButton("🚫 Отклонить", callback_data=f"deny:{user.id}"),
    ]])
    for admin_id in config.ADMIN_IDS:
        try:
            await ctx.bot.send_message(admin_id, msg, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        except TelegramError:
            pass


# ── Версия бота ──────────────────────────────────────────────────────────────────

def _get_bot_version() -> str:
    """Возвращает версию бота: <yt-dlp version>-<git commit hash>.

    Пример: 2026.03.03-1feacfc
    """
    # yt-dlp версия (из установленного пакета)
    try:
        from yt_dlp.version import __version__ as ytdlp_ver
    except Exception:
        ytdlp_ver = "unknown"
    # Git commit hash бота (из ENV → файла .git_commit → git → "dev")
    commit = os.environ.get("GIT_COMMIT", "")
    if not commit or commit == "dev":
        try:
            commit = Path(os.path.dirname(__file__) or ".").joinpath(".git_commit").read_text().strip()
        except Exception:
            pass
    if not commit or commit == "dev":
        try:
            import subprocess
            commit = subprocess.check_output(
                ["git", "rev-parse", "--short=7", "HEAD"],
                cwd=os.path.dirname(__file__) or ".",
                stderr=subprocess.DEVNULL,
                timeout=5,
            ).decode().strip()
        except Exception:
            commit = "dev"
    return f"{ytdlp_ver}-{commit[:7]}"


BOT_VERSION = _get_bot_version()


def _get_build_age() -> str:
    """«2026-08-08 (14 дн назад)» — насколько протух образ.

    Экстракторы ломаются на стороне сайтов, поэтому образ надо пересобирать
    регулярно; без этой строки админ никак не видел возраст сборки.
    """
    raw = os.environ.get("BUILD_DATE", "").strip()
    if not raw:
        try:
            raw = Path(os.path.dirname(__file__) or ".").joinpath(".build_date").read_text().strip()
        except OSError:
            return "неизвестно"
    if not raw:
        return "неизвестно"
    try:
        built = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    if built.tzinfo is None:
        built = built.replace(tzinfo=timezone.utc)
    days = (datetime.now(timezone.utc) - built).days
    if days <= 0:
        return f"{built:%Y-%m-%d} (сегодня)"
    return f"{built:%Y-%m-%d} ({days} дн назад)"


BUILD_AGE = _get_build_age()


# ── Основные команды ─────────────────────────────────────────────────────────────

def _build_main_menu(user_obj) -> tuple[str, InlineKeyboardMarkup]:
    """Возвращает (текст, клавиатура) главного меню для авторизованного пользователя."""
    text = (
        f"👋 Привет, <b>{_esc(user_obj.first_name)}</b>!\n\n"
        "Я помогу тебе скачать видео или аудио с популярных сайтов.\n"
        "Просто отправь мне ссылку на видео!\n\n"
        + SUPPORTED_SITES_TEXT
        + "\n\n📋 <b>Команды:</b>\n"
        "/help — справка\n"
        "/history — история загрузок\n"
        "/status — статус бота\n\n"
        f"<code>v{BOT_VERSION}</code>"
    )
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📖 Справка", callback_data="menu:help"),
            InlineKeyboardButton("📜 История", callback_data="menu:history"),
            InlineKeyboardButton("📊 Статус", callback_data="menu:status"),
        ]
    ])
    return text, keyboard


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not update.effective_message or not update.effective_user:
        return
    user = update.effective_user
    db.upsert_user(user.id, user.username, user.full_name)

    if db.is_super_admin(user.id) or db.is_authorized(user.id):
        # Удаляем предыдущее сообщение главного меню, чтобы не накапливались
        prev_msg_id = ctx.user_data.get((KEY_MAIN_MENU_MSG, update.effective_chat.id))
        if prev_msg_id:
            try:
                await ctx.bot.delete_message(chat_id=update.effective_chat.id, message_id=prev_msg_id)
            except TelegramError:
                pass
        text, keyboard = _build_main_menu(user)
        sent = await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=keyboard,
        )
        ctx.user_data[(KEY_MAIN_MENU_MSG, sent.chat_id)] = sent.message_id
        _track_msg(ctx, sent)
        # Удаляем само сообщение /start чтобы не засорять чат
        try:
            await update.effective_message.delete()
        except TelegramError:
            pass
    else:
        await _send_access_request(update, ctx)


def _build_help_text(user_id: int, verbose: bool = True) -> str:
    """Build help text. verbose=True for full /help version."""
    is_adm = db.is_super_admin(user_id)
    text = (
        "📖 <b>Справка по боту</b>\n\n"
        "<b>Как использовать:</b>\n"
        "1. Отправьте ссылку на видео\n"
        "2. Выберите качество или аудио\n"
        "3. Дождитесь загрузки и отправки файла\n\n"
        + SUPPORTED_SITES_TEXT
    )
    if config.ALLOW_TORRENTS:
        text += (
            "\n\n🧲 <b>Торренты:</b> пришлите magnet-ссылку "
            "(желательно с трекерами) или <code>.torrent</code>-файл. "
            "Бот скачает и отдаст медиа-файлы из раздачи."
        )
    text += (
        "\n\n⚠️ <b>Ограничения:</b>\n"
        f"• Максимальный размер файла: {config.MAX_FILE_SIZE_MB} МБ\n"
    )
    if verbose:
        text += f"• Таймаут загрузки: {config.DOWNLOAD_TIMEOUT // 60} мин\n"
    text += (
        "\n<b>Команды:</b>\n"
        "/start — главное меню\n"
        "/help — эта справка\n"
        "/history — последние 10 загрузок\n"
        "/status — статус бота и диск\n"
        "/cancel — отменить текущую операцию\n"
        "/clean — убрать из чата сообщения бота\n"
    )
    if is_adm:
        text += (
            "\n<b>Команды администратора:</b>\n"
            "/pending — заявки на доступ\n"
            "/users — список пользователей\n"
            "/approve &lt;id&gt; — одобрить пользователя\n"
            "/deny &lt;id&gt; — отклонить пользователя\n"
            "/ban &lt;id&gt; — заблокировать\n"
            "/unban &lt;id&gt; — разблокировать\n"
            "/stats — глобальная статистика\n"
        )
    return text


@require_auth
async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = _build_help_text(update.effective_user.id, verbose=True)
    # Удаляем команду пользователя
    try:
        await update.message.delete()
    except TelegramError:
        pass
    # Удаляем предыдущее меню бота, чтобы не захламлять чат
    prev_msg_id = ctx.user_data.get((KEY_MAIN_MENU_MSG, update.effective_chat.id))
    if prev_msg_id:
        try:
            await ctx.bot.delete_message(chat_id=update.effective_chat.id, message_id=prev_msg_id)
        except TelegramError:
            pass
    sent = await ctx.bot.send_message(
        update.effective_chat.id, text,
        parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("« Назад", callback_data="menu:back"),
        ]]),
    )
    ctx.user_data[(KEY_MAIN_MENU_MSG, sent.chat_id)] = sent.message_id


@require_auth
async def cmd_history(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Удаляем команду пользователя
    try:
        await update.message.delete()
    except TelegramError:
        pass
    # Удаляем предыдущее сообщение меню
    prev_msg_id = ctx.user_data.get((KEY_MAIN_MENU_MSG, update.effective_chat.id))
    if prev_msg_id:
        try:
            await ctx.bot.delete_message(chat_id=update.effective_chat.id, message_id=prev_msg_id)
        except TelegramError:
            pass

    rows = db.get_user_history(update.effective_user.id, limit=10)
    if not rows:
        sent = await ctx.bot.send_message(
            update.effective_chat.id, "📭 История загрузок пуста.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("« Назад", callback_data="menu:back"),
            ]]),
        )
        ctx.user_data[(KEY_MAIN_MENU_MSG, sent.chat_id)] = sent.message_id
        return

    lines = ["📜 <b>Последние загрузки:</b>\n"]
    for i, row in enumerate(rows, 1):
        status_icon = {
            "done": "✅", "partial": "⚠️", "cancelled": "🛑",
            "error": "❌", "ready": "📦", "pending": "⏳", "downloading": "⏳",
        }.get(row["status"], "•")
        title = _esc((row["title"] or row["url"])[:50])  # MEDIUM-3: escape HTML
        lines.append(f"{i}. {status_icon} {title}")
        if row["quality"]:
            lines.append(f"   └ {row['quality']}, {_human_size(row['file_size'])}")
    sent = await ctx.bot.send_message(
        update.effective_chat.id,
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑 Очистить историю", callback_data="clear_history")],
            [InlineKeyboardButton("« Назад", callback_data="menu:back")],
        ]),
    )
    ctx.user_data[(KEY_MAIN_MENU_MSG, sent.chat_id)] = sent.message_id


def _fmt_date_short(iso_str: str | None) -> str:
    """Форматирует ISO дату в короткий вид: 14.03.26 12:30."""
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.strftime("%d.%m.%y %H:%M")
    except (ValueError, AttributeError):
        return iso_str[:16] if iso_str else "—"


async def _build_status_text(user_id: int, verbose: bool = True) -> str:
    """Build status text. verbose=True for full /status version.

    Тяжёлые запросы идут через db.aio() (отдельный поток) — они сканируют
    таблицы и раньше блокировали event loop.
    """
    stats = await db.aio(db.get_global_stats)
    disk = shutil.disk_usage(str(config.DOWNLOAD_DIR))
    disk_pct = disk.used / disk.total * 100
    disk_warn = " ⚠️" if disk_pct >= config.DISK_ALERT_THRESHOLD else ""
    is_super = db.is_super_admin(user_id)
    text = "📊 <b>Статус бота</b>\n\n"
    if verbose:
        user_stats = await db.aio(db.get_user_stats, user_id)
        text += (
            f"📥 Ваших загрузок: <b>{user_stats['downloads']}</b>\n"
            f"💾 Вы скачали: <b>{_human_size(user_stats['total_bytes'])}</b>\n\n"
        )
    if is_super:
        # Полная статистика — только для суперадминов (ADMIN_IDS)
        text += (
            f"👥 Пользователей: {stats['total_users']}\n"
            f"📥 Всего загрузок: {stats['total_downloads']}\n"
            f"💾 Отправлено: {_human_size(stats['total_size_bytes'])}\n"
            f"⏳ Ожидают: {stats['pending_requests']}\n\n"
            f"🖥 Диск: {_human_size(disk.free)} свободно / {_human_size(disk.total)} ({disk_pct:.0f}%){disk_warn}"
        )
    else:
        # Обычные пользователи и обычные админы — только диск
        text += f"🖥 Диск: {_human_size(disk.free)} свободно / {_human_size(disk.total)} ({disk_pct:.0f}%){disk_warn}"

    # Подробная информация — только для суперадминов (ADMIN_IDS)
    if verbose and is_super:
        # Конфигурация
        text += "\n\n⚙️ <b>Конфигурация:</b>\n"
        text += f"• Режим регистрации: <code>{config.REGISTRATION_MODE}</code>\n"
        text += f"• Макс. размер файла: {config.MAX_FILE_SIZE_MB} МБ\n"
        text += f"• Параллельных загрузок: {config.MAX_CONCURRENT_DOWNLOADS}\n"
        text += f"• Таймаут загрузки: {config.DOWNLOAD_TIMEOUT // 60} мин\n"
        text += f"• TTL ссылок: {config.ttl_label()}\n"
        _channels = []
        if config.PUBLIC_BASE_URL:
            _channels.append("публичная ссылка")
        if config.DIRECT_BASE_URL:
            _channels.append("Direct")
        if config.RELAY_BASE_URLS:
            _channels.append(f"Relay x{len(config.RELAY_BASE_URLS)}")
        text += f"• Каналы доставки: {', '.join(_channels) if _channels else 'только Telegram'}\n"
        text += f"• HMAC подпись: {'✓' if config.SERVER_SECRET else '✗'}\n"
        text += f"• Версия: <code>v{BOT_VERSION}</code>\n"
        text += f"• Сборка образа: {BUILD_AGE}"

        # Список пользователей с подробностями.
        # ВАЖНО: собираем построчно и режем по бюджету — на ~30 пользователях
        # сообщение перерастало лимит Telegram в 4096 символов, и админ вместо
        # /status получал BadRequest в error_handler, то есть вообще ничего.
        all_users = await db.aio(db.get_all_users_detailed)
        if all_users:
            user_lines: list[str] = []
            for u in all_users:
                uid = u["user_id"]
                uname = f"@{_esc(u['username'])}" if u.get("username") else _esc(u.get("full_name") or "—")
                # Роль
                if uid in config.ADMIN_IDS:
                    role = "👑"
                elif u["is_banned"]:
                    role = "🚫"
                elif not u["is_approved"]:
                    role = "⏳"
                else:
                    role = "👤"
                block = (
                    f"\n{role} {uname} <code>{uid}</code>\n"
                    f"   📅 Добавлен: {_fmt_date_short(u.get('created_at'))}"
                )
                if u.get("downloads", 0):
                    block += (
                        f"\n   📥 Загрузок: {u['downloads']} ({_human_size(u.get('total_bytes', 0))})"
                        f"\n   🕐 Последняя: {_fmt_date_short(u.get('last_download_at'))}"
                    )
                else:
                    block += "\n   📥 Загрузок: 0"
                user_lines.append(block)

            header = f"\n\n👥 <b>Пользователи ({len(all_users)}):</b>\n"
            budget = _TG_SAFE_BUDGET - len(text) - len(header) - 120
            body, dropped = _join_within_limit(user_lines, max(0, budget))
            text += header + body
            if dropped:
                text += f"\n\n…и ещё {dropped} — полный список: /users"

        # Ожидающие одобрения (отдельным блоком если есть)
        if stats['pending_requests']:
            pending = await db.aio(db.get_pending_users)
            pending_lines = []
            for r in pending:
                uname = f"@{_esc(r['username'])}" if r['username'] else _esc(r['full_name'])
                pending_lines.append(
                    f"• {uname} — <code>{r['user_id']}</code>"
                    f" ({_fmt_date_short(r['created_at'])})"
                )
            header = "\n\n⏳ <b>Ожидают одобрения:</b>\n"
            budget = _TG_SAFE_BUDGET - len(text) - len(header) - 60
            body, dropped = _join_within_limit(pending_lines, max(0, budget))
            text += header + body
            if dropped:
                text += f"\n…и ещё {dropped} (см. /pending)"

    return text


@require_auth
async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Удаляем команду пользователя
    try:
        await update.message.delete()
    except TelegramError:
        pass
    # Удаляем предыдущее сообщение меню
    prev_msg_id = ctx.user_data.get((KEY_MAIN_MENU_MSG, update.effective_chat.id))
    if prev_msg_id:
        try:
            await ctx.bot.delete_message(chat_id=update.effective_chat.id, message_id=prev_msg_id)
        except TelegramError:
            pass
    text = await _build_status_text(update.effective_user.id, verbose=True)
    sent = await ctx.bot.send_message(
        update.effective_chat.id, text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("« Назад", callback_data="menu:back"),
        ]]),
    )
    ctx.user_data[(KEY_MAIN_MENU_MSG, sent.chat_id)] = sent.message_id


@require_auth
async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Взводим флаги отмены всех активных загрузок пользователя
    for cancel_flag in (ctx.user_data.get("_cancel_flags") or {}).values():
        cancel_flag[0] = True
    # Удаляем команду пользователя
    try:
        await update.message.delete()
    except TelegramError:
        pass
    # Удаляем предыдущее сообщение меню
    prev_msg_id = ctx.user_data.get((KEY_MAIN_MENU_MSG, update.effective_chat.id))
    if prev_msg_id:
        try:
            await ctx.bot.delete_message(chat_id=update.effective_chat.id, message_id=prev_msg_id)
        except TelegramError:
            pass
    for chat_id, message_id in list((ctx.user_data.get(KEY_BOUND_SESSIONS) or {}).keys()):
        try:
            db.delete_session(chat_id, message_id, user_id=update.effective_user.id)
        except sqlite3.Error as e:
            logger.warning("Could not delete cancelled session: %s", e)
    ctx.user_data.pop(KEY_BOUND_SESSIONS, None)
    ctx.user_data.pop(KEY_RESOLVE_SESSIONS, None)
    ctx.user_data.pop(KEY_PENDING_CLIP, None)
    ctx.user_data.pop(KEY_CLIP_RANGES, None)
    ctx.user_data.pop((KEY_QUALITY_MSG, update.effective_chat.id), None)
    # Показываем главное меню вместо тупика "Отменено"
    user = update.effective_user
    text, keyboard = _build_main_menu(user)
    sent = await ctx.bot.send_message(
        update.effective_chat.id, text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=keyboard,
    )
    ctx.user_data[(KEY_MAIN_MENU_MSG, sent.chat_id)] = sent.message_id


@require_auth
async def cmd_clean(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Удаляет из чата всё, что бот сюда написал.

    Telegram позволяет боту удалять только собственные сообщения и только за
    последние 48 часов — что не удалось, молча пропускаем.
    """
    chat_id = update.effective_chat.id
    if chat_id < 0 and not db.is_super_admin(update.effective_user.id):
        await _send_transient(ctx, chat_id, "Очистка общего чата доступна только администратору бота.")
        return
    try:
        await update.message.delete()
    except TelegramError:
        pass

    ids = list((ctx.chat_data or {}).get(KEY_BOT_MESSAGES) or [])
    # Идём от свежих к старым: старше 48 ч всё равно не удалятся
    deleted = 0
    for message_id in reversed(ids):
        try:
            await ctx.bot.delete_message(chat_id=chat_id, message_id=message_id)
            deleted += 1
        except TelegramError:
            continue
    if ctx.chat_data is not None:
        ctx.chat_data[KEY_BOT_MESSAGES] = []

    # Меню и сессии указывали на уже удалённые сообщения
    ctx.user_data.pop((KEY_MAIN_MENU_MSG, update.effective_chat.id), None)
    ctx.user_data.pop((KEY_QUALITY_MSG, update.effective_chat.id), None)

    note = "🧹 Удалено сообщений: %d\nПрисланные файлы остаются в чате." % deleted
    if deleted < len(ids):
        note += "\nЧасть сообщений старше 48 часов — Telegram их удалять не разрешает."
    await _send_transient(ctx, chat_id, note)


@require_auth
async def cmd_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Показывает клавиатуру с командами бота."""
    # Удаляем команду пользователя
    try:
        await update.message.delete()
    except TelegramError:
        pass
    # Удаляем предыдущее сообщение меню
    prev_msg_id = ctx.user_data.get((KEY_MAIN_MENU_MSG, update.effective_chat.id))
    if prev_msg_id:
        try:
            await ctx.bot.delete_message(chat_id=update.effective_chat.id, message_id=prev_msg_id)
        except TelegramError:
            pass
    is_adm = db.is_super_admin(update.effective_user.id)
    user_buttons = [
        [
            InlineKeyboardButton("📜 История", callback_data="menu:history"),
            InlineKeyboardButton("📊 Статус", callback_data="menu:status"),
        ],
        [
            InlineKeyboardButton("❓ Справка", callback_data="menu:help"),
        ],
    ]
    admin_buttons = [
        [
            InlineKeyboardButton("⏳ Заявки (/pending)", callback_data="menu:pending"),
            InlineKeyboardButton("👥 Пользователи (/users)", callback_data="menu:users"),
        ],
        [
            InlineKeyboardButton("📊 Статистика (/stats)", callback_data="menu:stats"),
        ],
    ]
    buttons = user_buttons + (admin_buttons if is_adm else [])
    sent = await ctx.bot.send_message(
        update.effective_chat.id,
        "📋 <b>Меню команд</b>\n\nВыберите действие или отправьте ссылку на видео:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    ctx.user_data[(KEY_MAIN_MENU_MSG, sent.chat_id)] = sent.message_id


# ── Обработчик URL ───────────────────────────────────────────────────────────────

def _extract_urls(text: str) -> list[str]:
    """Извлекает все http(s)-ссылки из текста (до 2048 символов каждый)."""
    urls = re.findall(r'https?://[^\s<>"\']+', text)
    return [u[:2048] for u in urls]


async def _filter_supported_urls(urls: list[str], limit: int = 5) -> list[str]:
    try:
        return await worker_rpc.supported_urls(urls[:limit])
    except (RuntimeError, TimeoutError):
        return []


def _strip_playlist_param(url: str) -> str:
    """Убирает параметры list= и index= из YouTube URL."""
    parsed = urlparse(url)
    params = parse_qs(parsed.query, keep_blank_values=True)
    params.pop("list", None)
    params.pop("index", None)
    params.pop("start_radio", None)
    new_query = urlencode([(k, val) for k, vals in params.items() for val in vals])
    return urlunparse(parsed._replace(query=new_query))


def _redact_url_for_storage(url: str) -> str:
    """Unknown URLs can carry credentials in paths and even hostnames."""
    return canonical_url(url) or '<private-source>'


def _safe_error_text(error: object) -> str:
    """Remove bot credentials and user-supplied URLs from persisted errors."""
    text = str(error)
    if config.BOT_TOKEN:
        text = text.replace(config.BOT_TOKEN, "<TOKEN>")
    return re.sub(r'https?://[^\s<>"\']+', "<URL>", text, flags=re.IGNORECASE)


def _session_url_for_storage(url: str) -> Optional[str]:
    return canonical_url(url)


def _save_session_safe(
    chat_id: int,
    message_id: int,
    url: str,
    info: VideoInfo,
    user_id: int = 0,
    *,
    ctx=None,
) -> None:
    if ctx is not None:
        _remember_bound_session(ctx, chat_id, message_id, url, info)
    stored_url = _session_url_for_storage(url)
    if not stored_url:
        logger.info(
            "Session URL for user %s was not persisted because it contains credentials or sensitive query keys",
            user_id,
        )
        return
    stored_info = asdict(info)
    for field in ("url", "webpage_url", "thumbnail"):
        value = stored_info.get(field) or ""
        stored_info[field] = _session_url_for_storage(value) or ""
    stored_info["url"] = stored_url
    db.save_session(chat_id, message_id, stored_url, json.dumps(stored_info), user_id=user_id)


def _is_youtube_mixed_url(url: str) -> bool:
    """True если YouTube URL содержит и v= и list= (видео + плейлист/миксTape)."""
    parsed = urlparse(url)
    # Строгая проверка хоста: подстрочный поиск матчил бы "youtube.com.evil.tld"
    host = (parsed.hostname or "").lower()
    is_yt = (
        host == "youtube.com" or host.endswith(".youtube.com")
        or host == "youtu.be"
    )
    if not is_yt:
        return False
    params = parse_qs(parsed.query)
    return "v" in params and "list" in params


@require_auth
async def handle_url(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    feature_ui = ctx.bot_data.get('_features')
    if feature_ui and await feature_ui.handle_input(update, ctx):
        return

    # Ждём интервал отрывка — тогда это не ссылка, а ответ на запрос бота
    if await _handle_clip_reply(update, ctx, text):
        return

    if not _allow_user_action(update.effective_user.id):
        await _send_transient(
            ctx, update.effective_chat.id,
            "⏳ Слишком много запросов подряд. Подождите минуту и попробуйте снова.",
        )
        return

    # ── Magnet-ссылки (BitTorrent) обрабатываем до обычных URL ────────────────────
    # regex использует только non-capturing группы, поэтому findall отдаёт полные матчи.
    magnets = _MAGNET_RE.findall(text)
    if magnets:
        if not config.ALLOW_TORRENTS:
            await update.message.reply_text(
                "⚠️ Скачивание торрентов отключено администратором."
            )
            return
        try:
            await update.message.delete()
        except TelegramError:
            pass
        await _start_magnet(update, ctx, magnets[0][:4096])
        return

    # Ищем все URL в сообщении
    urls = _extract_urls(text)
    valid_urls = await _filter_supported_urls(urls)

    if not valid_urls:
        await _send_transient(
            ctx, update.effective_chat.id,
            "❓ Ссылка не распознана как поддерживаемая.\n\n"
            "Отправьте прямую ссылку на страницу видео.\n"
            + SUPPORTED_SITES_TEXT,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        try:
            await update.message.delete()
        except TelegramError:
            pass
        return

    # Удаляем оригинальное сообщение пользователя (убирает превью ссылки).
    try:
        await update.message.delete()
    except TelegramError:
        pass

    # Удаляем предыдущее меню выбора качества (если не было нажато ни одной кнопки).
    # Это очищает чат от неактуальных меню при вставке новой ссылки.
    _prev_quality_msg = ctx.user_data.pop((KEY_QUALITY_MSG, update.effective_chat.id), None)
    if _prev_quality_msg:
        try:
            await ctx.bot.delete_message(update.effective_chat.id, _prev_quality_msg)
        except TelegramError:
            pass  # уже удалено или бот нажал кнопку → меню трансформировалось в прогресс

    # Одна ссылка — стандартный флоу с поддержкой смешанного YouTube URL
    if len(valid_urls) == 1:
        url = valid_urls[0]
        if _is_youtube_mixed_url(url):
            clean_url = _strip_playlist_param(url)
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("📹 Скачать это видео", callback_data="resolve:video")],
                [InlineKeyboardButton("📋 Скачать плейлист целиком", callback_data="resolve:playlist")],
                [InlineKeyboardButton("❌ Отмена", callback_data="cancel")],
            ])
            prompt = await update.effective_chat.send_message(
                "🔗 Ссылка содержит и видео, и плейлист.\n"
                "Что вы хотите скачать?",
                reply_markup=keyboard,
            )
            choices = ctx.user_data.setdefault(KEY_RESOLVE_SESSIONS, {})
            choices[_session_key(prompt.chat_id, prompt.message_id)] = {
                "video": clean_url,
                "playlist": url,
            }
            return
        msg = await update.effective_chat.send_message("🔍 Получаю информацию о видео…")
        _track_msg(ctx, msg)
        await _spawn_update_task(
            update,
            ctx,
            _fetch_and_show_menu(url, msg, ctx, user_id=update.effective_user.id),
            name=f"metadata_{update.effective_user.id}_{msg.message_id}", status_message=msg,
        )
        return

    # Несколько ссылок — отправляем все статусы сразу, затем получаем инфо параллельно.
    # Сессии сохраняются в БД по (chat_id, message_id), поэтому параллельное обновление
    # ctx.user_data не мешает: при нажатии кнопки бот восстанавливает данные из БД.
    batch = valid_urls[:5]
    msgs = []
    for i, url in enumerate(batch, 1):
        msg = await update.effective_chat.send_message(
            f"🔍 [{i}/{len(batch)}] Получаю информацию о видео…"
        )
        _track_msg(ctx, msg)
        msgs.append(msg)
    _uid = update.effective_user.id
    for url, msg in zip(batch, msgs):
        await _spawn_update_task(
            update,
            ctx,
            _fetch_and_show_menu(url, msg, ctx, user_id=_uid),
            name=f"metadata_{_uid}_{msg.message_id}", status_message=msg,
        )


async def handle_inline_query(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline-режим: @botname <url> в любом чате → кнопка «Скачать».

    Результат вставляет URL как текст в текущий чат. Если это личный чат с ботом,
    handle_url обработает его автоматически.
    """
    query = update.inline_query
    user = update.effective_user

    # Проверяем авторизацию (inline не проходит через require_auth)
    # NB: switch_pm_text/switch_pm_parameter удалены из PTB v21 (Bot API 6.7) —
    # используем button=InlineQueryResultsButton.
    if not (db.is_super_admin(user.id) or db.is_authorized(user.id)):
        await query.answer(
            results=[],
            button=InlineQueryResultsButton(
                text="🔐 Требуется доступ — нажмите для регистрации",
                start_parameter="start",
            ),
            cache_time=5,
        )
        return

    if not _allow_user_action(user.id):
        await query.answer(results=[], cache_time=0, is_personal=True)
        return
    raw = (query.query or "").strip()
    if not raw:
        await query.answer(
            results=[],
            button=InlineQueryResultsButton(
                text="📥 Введите ссылку на видео после @botname",
                start_parameter="start",
            ),
            cache_time=5,
        )
        return

    urls = _extract_urls(raw)
    valid = await _filter_supported_urls(urls)
    if not valid:
        await query.answer(
            results=[],
            button=InlineQueryResultsButton(
                text="❓ Ссылка не поддерживается",
                start_parameter="start",
            ),
            cache_time=5,
        )
        return

    results = [
        InlineQueryResultArticle(
            id=f"dl_{i}",
            title=f"📥 Скачать {'видео/аудио' if i == 0 else f'ссылку {i + 1}'}",
            description=u[:120],
            input_message_content=InputTextMessageContent(u),
        )
        for i, u in enumerate(valid[:5])
    ]
    await query.answer(results, cache_time=0, is_personal=True)


async def _fetch_and_show_menu(url: str, msg: Message, ctx: ContextTypes.DEFAULT_TYPE, user_id: int = 0):
    """Получает информацию о видео и показывает меню выбора качества."""
    try:
        async with ctx.bot_data["_metadata_sem"]:
            info: VideoInfo = await get_video_info(url)
    except Exception as e:
        err_str = _safe_error_text(e)
        logger.error("get_video_info error: %s", err_str)
        friendly = _login_required_text(err_str)
        if friendly:
            await msg.edit_text(friendly, parse_mode=ParseMode.HTML)
        else:
            await msg.edit_text(
                f"❌ Не удалось получить информацию о видео:\n<code>{_esc(err_str[:300])}</code>",
                parse_mode=ParseMode.HTML,
            )
        return

    if info.is_playlist:
        await _show_playlist_menu(msg, info, ctx)
        # Сохраняем сессию плейлиста в БД (для корректной работы при нескольких URL)
        try:
            _save_session_safe(msg.chat_id, msg.message_id, url, info, user_id=user_id, ctx=ctx)
        except Exception as e:
            logger.warning("save_session (playlist) failed: %s", e)
    else:
        sent = await _show_video_menu(msg, info, ctx)
        if sent:
            _track_msg(ctx, sent)
            # Запоминаем message_id меню выбора качества — удалим при следующей ссылке.
            ctx.user_data[(KEY_QUALITY_MSG, sent.chat_id)] = sent.message_id
            try:
                _save_session_safe(sent.chat_id, sent.message_id, url, info, user_id=user_id, ctx=ctx)
            except Exception as e:
                logger.warning("save_session failed: %s", e)


# ── BitTorrent (magnet + .torrent) ───────────────────────────────────────────────

def _sweep_stale_torrents(max_age_s: int = 7200) -> None:
    """Удаляет заброшенные staged .torrent-файлы (пользователь не подтвердил загрузку)."""
    try:
        if not _TORRENTS_STAGE_DIR.exists():
            return
        now = time.time()
        for f in _TORRENTS_STAGE_DIR.glob("*.torrent"):
            try:
                if now - f.stat().st_mtime > max_age_s:
                    f.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _remember_torrent_session(ctx, token: str, meta: TorrentMeta) -> None:
    sessions = ctx.user_data.setdefault(KEY_TORRENT_SESSIONS, {})
    sessions[token] = {"meta": meta}
    while len(sessions) > 30:
        old_token, _ = next(iter(sessions.items()))
        old = sessions.pop(old_token)
        # Чистим staged-файл заброшенной сессии
        try:
            src = old["meta"].source
            if src and src.endswith(".torrent"):
                Path(src).unlink(missing_ok=True)
        except Exception:
            pass


async def _start_magnet(update: Update, ctx: ContextTypes.DEFAULT_TYPE, magnet: str) -> None:
    """Получает метаданные magnet-ссылки и показывает меню подтверждения."""
    msg = await update.effective_chat.send_message("🧲 Получаю метаданные торрента…")
    _track_msg(ctx, msg)
    await _spawn_update_task(
        update, ctx,
        _prepare_magnet(magnet, msg, ctx, user_id=update.effective_user.id),
        name=f"magnet_{update.effective_user.id}_{msg.message_id}", status_message=msg,
    )


async def _prepare_magnet(magnet: str, msg: Message, ctx: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    _sweep_stale_torrents()
    token = uuid.uuid4().hex[:16]
    meta_dir = _TORRENTS_STAGE_DIR / f"meta_{token}"
    try:
        async with ctx.bot_data["_metadata_sem"]:
            meta = await fetch_magnet_metadata(magnet, meta_dir)
    except (TimeoutError, RuntimeError, ValueError) as e:
        await msg.edit_text(
            "❌ Не удалось получить метаданные торрента.\n"
            f"<code>{_esc(str(e)[:200])}</code>\n\n"
            "Убедитесь, что magnet содержит трекеры (<code>&amp;tr=</code>), "
            "или попросите администратора включить DHT.",
            parse_mode=ParseMode.HTML,
        )
        shutil.rmtree(meta_dir, ignore_errors=True)
        return
    except Exception as e:
        logger.error("magnet metadata error: %s", _safe_error_text(e))
        await msg.edit_text("❌ Внутренняя ошибка при обработке magnet-ссылки.")
        shutil.rmtree(meta_dir, ignore_errors=True)
        return

    # Переносим сохранённый .torrent в стабильное место, чтобы качать без повторного
    # запроса метаданных и с точным выбором файлов.
    _TORRENTS_STAGE_DIR.mkdir(parents=True, exist_ok=True)
    stage = _TORRENTS_STAGE_DIR / f"{token}.torrent"
    saved = sorted(meta_dir.glob("*.torrent"))
    try:
        if saved:
            shutil.move(str(saved[0]), str(stage))
            meta.source = str(stage)
    finally:
        shutil.rmtree(meta_dir, ignore_errors=True)

    await _show_torrent_confirm(msg, meta, ctx, token)


async def handle_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Приём .torrent-файла как документа."""
    if update.effective_user is None or update.effective_message is None:
        return
    # Авторизация (документы не проходят через require_auth-декоратор автоматически)
    user = update.effective_user
    try:
        db.upsert_user(user.id, user.username, user.full_name)
        if not (db.is_super_admin(user.id) or db.is_authorized(user.id)):
            return  # молча игнорируем — не флудим на каждый чужой документ
    except sqlite3.Error as e:
        logger.error("DB error in handle_document: %s", e)
        return

    doc = update.message.document
    if doc is None:
        return
    name = (doc.file_name or "").lower()
    is_torrent = name.endswith(".torrent") or doc.mime_type == "application/x-bittorrent"
    if not is_torrent:
        return  # не .torrent — не наше

    if not config.ALLOW_TORRENTS:
        await update.message.reply_text("⚠️ Скачивание торрентов отключено администратором.")
        return
    if doc.file_size and doc.file_size > config.TORRENT_FILE_MAX_BYTES:
        await update.message.reply_text("⚠️ .torrent-файл слишком большой.")
        return
    if not _allow_user_action(user.id):
        await update.message.reply_text(
            "⏳ Слишком много запросов подряд. Подождите минуту и попробуйте снова."
        )
        return

    msg = await update.effective_chat.send_message("🧲 Читаю .torrent…")
    _track_msg(ctx, msg)
    _sweep_stale_torrents()
    token = uuid.uuid4().hex[:16]
    _TORRENTS_STAGE_DIR.mkdir(parents=True, exist_ok=True)
    stage = _TORRENTS_STAGE_DIR / f"{token}.torrent"
    try:
        tg_file = await doc.get_file()
        await tg_file.download_to_drive(custom_path=str(stage))
    except Exception as e:
        logger.error("torrent document download failed: %s", _safe_error_text(e))
        stage.unlink(missing_ok=True)
        await msg.edit_text(
            "❌ Не удалось прочитать .torrent-файл.\n"
            "Попробуйте прислать magnet-ссылку вместо файла."
        )
        return

    try:
        meta = await run_blocking(parse_torrent_file, stage)
    except (ValueError, OSError) as e:
        logger.warning("torrent parse failed: %s", e)
        stage.unlink(missing_ok=True)
        await msg.edit_text("❌ Некорректный .torrent-файл.")
        return
    meta.source = str(stage)
    await _show_torrent_confirm(msg, meta, ctx, token)


async def _show_torrent_confirm(msg: Message, meta: TorrentMeta, ctx: ContextTypes.DEFAULT_TYPE, token: str) -> None:
    """Меню подтверждения торрента: имя, размер, число медиа-файлов."""
    media_only = config.TORRENT_MEDIA_ONLY
    media = meta.media_files if media_only else meta.files
    total = meta.total_size or 0

    # Проверка: есть ли что качать
    if media_only and not media:
        try:
            Path(meta.source).unlink(missing_ok=True)
        except Exception:
            pass
        await msg.edit_text(
            "⚠️ В этом торренте нет медиа-файлов (video/audio).\n"
            "Бот отдаёт только медиа."
        )
        return

    # Проверка агрегатного лимита размера
    if total and total > config.TORRENT_MAX_TOTAL_BYTES:
        try:
            Path(meta.source).unlink(missing_ok=True)
        except Exception:
            pass
        await msg.edit_text(
            f"⚠️ Торрент слишком большой: <b>{_human_size(total)}</b>\n"
            f"Лимит: <b>{config.TORRENT_MAX_TOTAL_MB} МБ</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    _remember_torrent_session(ctx, token, meta)

    n_media = len(media)
    files_note = f"{n_media} медиа-файл(ов)" if media_only else f"{len(meta.files)} файл(ов)"
    size_note = f"~{_human_size(total)}" if total else "размер уточнится при загрузке"
    caption = (
        f"🧲 <b>{_esc(meta.name[:120])}</b>\n"
        f"📦 {size_note}\n"
        f"🗂 {files_note}\n\n"
        "Скачать медиа из этой раздачи?"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"📥 Скачать ({n_media})", callback_data=f"tor:{token}")],
        [InlineKeyboardButton("❌ Отмена", callback_data=f"torcancel:{token}")],
    ])
    await msg.edit_text(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)


async def _handle_torrent_callback(query, ctx: ContextTypes.DEFAULT_TYPE, token: str) -> None:
    """Запускает загрузку торрента по подтверждению пользователя."""
    if not config.ALLOW_TORRENTS:
        await query.answer("⚠️ Торренты отключены администратором.", show_alert=True)
        return
    sessions = ctx.user_data.get(KEY_TORRENT_SESSIONS) or {}
    session = sessions.pop(token, None)
    if not session:
        await query.answer("❌ Сессия истекла. Отправьте magnet/.torrent заново.", show_alert=True)
        return
    meta: TorrentMeta = session["meta"]
    try:
        await _download_confirmed_torrent(query, ctx, meta)
    finally:
        if meta.source.endswith(".torrent"):
            try:
                Path(meta.source).unlink(missing_ok=True)
            except OSError:
                pass


async def _download_confirmed_torrent(query, ctx, meta: TorrentMeta) -> None:
    user = query.from_user
    if not disk_has_capacity(config.DOWNLOAD_DIR, meta.total_size or 0):
        await query.edit_message_text("⚠️ Недостаточно свободного места для этой раздачи.")
        return

    dl_id = db.add_download(user.id, f"torrent:{meta.name[:80]}")
    db.update_download(dl_id, title=meta.name, format_id="torrent",
                       quality="Торрент", status="downloading")

    tmp_dir = config.DOWNLOAD_DIR / f"user_{user.id}" / f"tor_{dl_id}"
    cancel_flag = [False]
    cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Отменить", callback_data="cancel")]])
    status_msg = query.message
    status_key = None
    final_status = None

    async def _on_progress(tracker: ProgressTracker) -> None:
        if cancel_flag[0]:
            return
        speed_str = f"{tracker.speed / 1_048_576:.1f} МБ/с" if tracker.speed else "—"
        if tracker.eta:
            m, s = divmod(int(tracker.eta), 60)
            eta_str = f"{m}м {s:02d}с" if m else f"{s}с"
        else:
            eta_str = "—"
        if tracker.total:
            pct = tracker.downloaded / tracker.total * 100
            body = f"⏳ {pct:.1f}% • {speed_str} • ETA: {eta_str}"
        else:
            body = f"⏳ {_human_size(tracker.downloaded)} • {speed_str}"
        try:
            await status_msg.edit_text(
                f"⬇️ Скачиваю торрент: <b>{_esc(meta.name[:120])}</b>\n\n{body}",
                parse_mode=ParseMode.HTML, reply_markup=cancel_kb,
            )
        except TelegramError:
            pass

    _active_dir = None
    try:
        try:
            tmp_dir.resolve().relative_to(config.DOWNLOAD_DIR.resolve())
        except ValueError:
            logger.error("Torrent dir path traversal: %s", tmp_dir)
            final_status = "error"
            db.update_download(dl_id, status=final_status, error="download dir validation failed")
            await query.answer("❌ Внутренняя ошибка.", show_alert=True)
            return
        _active_dir = _mark_dir_active(tmp_dir)
        status_msg = await query.edit_message_text(
            f"⬇️ Скачиваю торрент: <b>{_esc(meta.name[:120])}</b>\n\n⏳ Подключаюсь к пирам…",
            parse_mode=ParseMode.HTML, reply_markup=cancel_kb,
        )
        status_key = _session_key(status_msg.chat_id, status_msg.message_id)
        ctx.user_data.setdefault("_cancel_flags", {})[status_key] = cancel_flag
        sem: asyncio.Semaphore = ctx.bot_data["_download_sem"]
        if sem.locked():
            try:
                await status_msg.edit_text(
                    f"⏳ <b>Торрент в очереди</b>\n{_esc(meta.name[:120])}\n\n"
                    f"Все {config.MAX_CONCURRENT_DOWNLOADS} слота заняты — начнётся автоматически.",
                    parse_mode=ParseMode.HTML, reply_markup=cancel_kb,
                )
            except TelegramError:
                pass
        async with _download_slot(sem, cancel_flag):
            if cancel_flag[0]:
                raise DownloadCancelledError("CANCELLED")
            results = await download_torrent(
                meta=meta, output_dir=tmp_dir,
                progress_callback=_on_progress, cancel_flag=cancel_flag,
                media_only=config.TORRENT_MEDIA_ONLY,
            )

        if not (db.is_super_admin(user.id) or db.is_authorized(user.id)):
            logger.info("User %s revoked during torrent %d", user.id, dl_id)
            final_status = "error"
            db.update_download(dl_id, status=final_status, error="access revoked before delivery")
            try:
                await status_msg.edit_text("🚫 Ваш доступ был отозван. Файлы не доставлены.")
            except TelegramError:
                await _send_transient(
                    ctx, query.message.chat_id, "🚫 Ваш доступ был отозван. Файлы не доставлены.",
                )
            return

        if not results:
            final_status = "error"
            db.update_download(dl_id, status=final_status, error="no media files")
            await status_msg.edit_text("⚠️ В раздаче не оказалось медиа-файлов для отправки.")
            return

        sent, skipped = await _deliver_results_batch(query.message.chat_id, results, ctx, download_id=dl_id)
        final_status = "partial" if skipped else ("ready" if _has_fileserver() else "done")
        db.update_download(dl_id, title=meta.name, status=final_status)
        summary = f"✅ Торрент обработан. Отправлено файлов: {sent}"
        if skipped:
            summary += f" (пропущено {skipped} — лимит размера или ошибка; готовые файлы доступны в /queue)"
        try:
            await status_msg.edit_text(summary)
            _schedule_delete(ctx.bot, status_msg.chat_id, status_msg.message_id)
        except TelegramError:
            pass

    except DownloadCancelledError:
        db.update_download(dl_id, status="cancelled", error="CANCELLED")
        try:
            await status_msg.edit_text("⛔ Загрузка торрента отменена.")
        except TelegramError:
            pass
    except asyncio.CancelledError:
        cancel_flag[0] = True
        if final_status is None:
            db.update_download(dl_id, status="cancelled", error="CANCELLED")
        raise
    except TimeoutError:
        db.update_download(dl_id, status="error", error="timeout")
        try:
            await status_msg.edit_text("⏱ Торрент не успел скачаться за отведённое время.")
        except TelegramError:
            pass
    except Exception as e:
        err = _safe_error_text(e)
        logger.error("Torrent error: %s", err)
        db.update_download(dl_id, status="error", error=err)
        try:
            await status_msg.edit_text(f"❌ Ошибка загрузки торрента:\n<code>{_esc(err[:250])}</code>",
                                       parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
    finally:
        ctx.user_data.get("_cancel_flags", {}).pop(status_key, None)
        if _active_dir is not None:
            _unmark_dir_active(_active_dir)
            if not download_work_in_progress(tmp_dir):
                shutil.rmtree(tmp_dir, ignore_errors=True)


def _external_network_allowed() -> bool:
    return not config.SSRF_PROTECTION or config.TRUST_EXTERNAL_NETWORK_FOR_SSRF


def _has_fileserver() -> bool:
    return bool(config.PUBLIC_BASE_URL or config.DIRECT_BASE_URL or config.RELAY_BASE_URLS)


async def _send_link_lines(ctx, chat_id: int, header: str, lines: list[str]) -> None:
    """Send complete HTML lines in bounded messages (large playlists/torrents)."""
    batch: list[str] = []
    size = len(header)

    async def send():
        msg = await ctx.bot.send_message(
            chat_id, header + "\n".join(batch),
            parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        )
        _track_msg(ctx, msg)
        _schedule_link_expiry_cleanup(ctx, chat_id, msg.message_id, config.FILE_TTL_SECONDS)

    for line in lines:
        if batch and size + len(line) + 1 > _TG_SAFE_BUDGET:
            await send()
            batch = []
            size = len(header)
        batch.append(line)
        size += len(line) + 1
    if batch:
        await send()


async def _deliver_results_batch(chat_id: int, results: list[DownloadResult], ctx, download_id=None) -> tuple[int, int]:
    """Доставляет пачку файлов: ссылки файлового сервера одним сообщением или файлы в Telegram.

    Используется торрентами и разбиением по главам — оба дают несколько файлов.
    Возвращает (отправлено, пропущено).
    """
    sent = 0
    skipped = 0
    prepared = []
    # Register the whole batch before the first network await. Shutdown or a
    # Telegram outage must not discard files still waiting for their turn.
    for result in results:
        if not (result.success and result.file_path and result.file_path.exists()):
            skipped += 1
            continue
        if result.file_size > config.MAX_FILE_SIZE_BYTES or (
                not _has_fileserver() and not _fits_telegram(result.file_size)):
            skipped += 1
            continue
        token = fileserver.move_and_register(result.file_path, config.FILE_TTL_SECONDS, download_id=download_id)
        result.file_path = fileserver.get_entry(token).path
        prepared.append((result, token))
    fs_lines = []
    for result, token in prepared:
        if _has_fileserver():
            base = config.DIRECT_BASE_URL or config.PUBLIC_BASE_URL or config.RELAY_BASE_URLS[0]
            link = f'{base}/info/{token}'
            title = result.title or result.file_path.stem
            fs_lines.append(f'{len(fs_lines) + 1}. <a href="{_html.escape(link, quote=True)}">'
                            f'{_esc(title[:60])}</a>  {_human_size(result.file_size)}')
            sent += 1
            continue
        entry = fileserver.claim(token)
        if not entry:
            skipped += 1
            continue
        try:
            await _deliver_file(chat_id, result, ctx.bot, keep_file=True)
        except TelegramError as exc:
            logger.warning('Batch delivery retained for retry: %s', _safe_error_text(exc))
            skipped += 1
        else:
            fileserver.unregister(token, delete_file=True)
            sent += 1
        finally:
            fileserver.release(token)
    if fs_lines:
        header = f'🔗 <b>Ссылки для скачивания</b> (действуют {config.ttl_label()}):\n'
        await _send_link_lines(ctx, chat_id, header, fs_lines)
    return sent, skipped


# ── Меню видео ───────────────────────────────────────────────────────────────────

def _build_quality_menu(info: VideoInfo) -> tuple[str, InlineKeyboardMarkup]:
    """Строит текст и клавиатуру меню выбора качества. Используется при показе и возврате."""
    video_fmts = get_best_video_formats(info.formats)
    likes_str = f"  👍 {_fmt_num(info.like_count)}" if info.like_count else ""
    has_oversized = any(
        (_estimate_download_size(f, info.duration or 0, audio_only=False) or 0) > config.MAX_FILE_SIZE_BYTES
        for f in video_fmts
    )
    size_note = (
        f"\n\n⚠️ — файл превышает лимит <b>{config.MAX_FILE_SIZE_MB} МБ</b>, скачивание будет отклонено"
        if has_oversized else ""
    )
    caption = (
        f"🎬 <b>{_esc(info.title)}</b>\n"
        f"👤 {_esc(info.uploader or '—')}\n"
        f"⏱ {info.duration_str}  👁 {info.views_str}{likes_str}\n"
        f"🌐 {_esc(info.extractor or '—')}\n\n"
        f"Выберите качество для загрузки:{size_note}"
    )
    buttons = []
    for f in video_fmts:
        est = _estimate_download_size(f, info.duration or 0, audio_only=False)
        too_large = est is not None and est > config.MAX_FILE_SIZE_BYTES
        size_hint = f" [{f.size_str}]" if f.filesize or f.tbr else ""
        fps_hint = f" {f.fps}fps" if f.fps and f.fps > 30 else ""
        warn = " ⚠️" if too_large else ""
        label = f"🎥 {f.resolution}{fps_hint} MP4{size_hint}{warn}"
        buttons.append([InlineKeyboardButton(label, callback_data=f"dl:v:{f.format_id}")])
    buttons.append([InlineKeyboardButton("⚡ Лучшее качество (авто)", callback_data="dl:v:best")])
    buttons.append([InlineKeyboardButton('⚙️ Параметры · языки · авторазмер', callback_data='fx:options')])
    if config.ALLOW_AUDIO:
        buttons.append([InlineKeyboardButton("🎵 Аудио MP3 (192 kbps)", callback_data="dl:a:best")])
        # Альтернативные аудио-форматы объединяем в одну строку
        _alt_audio: list[InlineKeyboardButton] = []
        if config.ALLOW_OPUS:
            _alt_audio.append(InlineKeyboardButton("⚡ OPUS (быстро)", callback_data="dl:ao:best"))
        if config.ALLOW_WAV:
            _alt_audio.append(InlineKeyboardButton("🎵 WAV (PCM)", callback_data="dl:aw:best"))
        if _alt_audio:
            buttons.append(_alt_audio)
    if config.ALLOW_SUBTITLES:
        buttons.append([InlineKeyboardButton('📄 Выбрать субтитры / текст', callback_data='fx:options')])
    _extra: list[InlineKeyboardButton] = []
    if config.ALLOW_CLIPS and _external_network_allowed() and info.duration and not info.is_live:
        _extra.append(InlineKeyboardButton("✂️ Отрывок", callback_data="dl:clip:best"))
    # Кнопку разбиения показываем только если у видео реально есть главы
    if config.ALLOW_SPLIT_CHAPTERS and info.chapter_count > 1:
        _extra.append(InlineKeyboardButton(
            f"🔖 По главам ({info.chapter_count})", callback_data="dl:sc:best"
        ))
    if _extra:
        buttons.append(_extra)
    buttons.append([
        InlineKeyboardButton("🔄 Обновить", callback_data="refresh"),
        InlineKeyboardButton("ℹ️ Подробнее", callback_data="info"),
        InlineKeyboardButton("❌ Отмена", callback_data="cancel"),
    ])
    return caption, InlineKeyboardMarkup(buttons)


async def _show_video_menu(msg: Message, info: VideoInfo, ctx: ContextTypes.DEFAULT_TYPE):
    caption, keyboard = _build_quality_menu(info)
    if info.thumbnail:
        try:
            thumbnail = await get_thumbnail(info.thumbnail)
        except Exception as exc:
            logger.info("Thumbnail unavailable: %s", _safe_error_text(exc))
            thumbnail = None
        try:
            if thumbnail is None:
                return await msg.edit_text(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)
            await msg.delete()
            return await ctx.bot.send_photo(
                msg.chat_id,
                photo=InputFile(thumbnail, filename="thumbnail.jpg"),
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        except TelegramError:
            # Миниатюра недоступна или сообщение уже удалено —
            # отправляем новое текстовое сообщение вместо редактирования удалённого.
            try:
                return await ctx.bot.send_message(
                    msg.chat_id,
                    text=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            except TelegramError:
                pass
    return await msg.edit_text(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)


# ── Меню плейлиста ───────────────────────────────────────────────────────────────

async def _show_playlist_menu(msg: Message, info: VideoInfo, ctx: ContextTypes.DEFAULT_TYPE):
    if not config.ALLOW_PLAYLISTS:
        await msg.edit_text("⚠️ Загрузка плейлистов отключена администратором.")
        return

    count_str = f"{info.playlist_count} видео" if info.playlist_count else "несколько видео"
    caption = (
        f"📋 <b>Плейлист: {_esc(info.title)}</b>\n"
        f"🎬 Количество: {count_str}\n\n"
        "⚠️ Плейлисты могут быть очень большими.\n"
        "Выберите действие:"
    )
    _pl_max = config.MAX_PLAYLIST_ITEMS
    _pl_half = max(1, _pl_max // 2)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton('⚙️ Выбрать элементы, качество и язык', callback_data='fx:options')],
        [InlineKeyboardButton(f"📥 Первые {_pl_half} видео (лучшее качество)", callback_data=f"pl:{_pl_half}:best")],
        [InlineKeyboardButton(f"📥 Первые {_pl_max} видео (лучшее качество)", callback_data=f"pl:{_pl_max}:best")],
        [InlineKeyboardButton(f"🎵 Только аудио — первые {_pl_half}", callback_data=f"pl:{_pl_half}:audio")],
        [InlineKeyboardButton(f"🎵 Только аудио — первые {_pl_max}", callback_data=f"pl:{_pl_max}:audio")],
        [InlineKeyboardButton("❌ Отмена", callback_data="cancel")],
    ])
    await msg.edit_text(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)


# ── Callback-обработчик ──────────────────────────────────────────────────────────

def _claim_download(ctx, user_id: int, chat_id: int, message_id: int) -> str | None:
    active_by_user = ctx.bot_data.setdefault("_active_downloads_by_user", {})
    active_messages = ctx.bot_data.setdefault("_active_download_messages", set())
    key = (user_id, chat_id, message_id)
    if len(active_messages) >= 256:
        return "Очередь заполнена. Попробуйте позже."
    if key in active_messages:
        return "Эта загрузка уже запущена."
    if active_by_user.get(user_id, 0) >= config.MAX_CONCURRENT_DOWNLOADS_PER_USER:
        return (
            f"Достигнут лимит активных загрузок: "
            f"{config.MAX_CONCURRENT_DOWNLOADS_PER_USER}."
        )
    active_messages.add(key)
    active_by_user[user_id] = active_by_user.get(user_id, 0) + 1
    return None


def _release_download(ctx, user_id: int, chat_id: int, message_id: int) -> None:
    active_by_user = ctx.bot_data.get("_active_downloads_by_user") or {}
    active_messages = ctx.bot_data.get("_active_download_messages") or set()
    active_messages.discard((user_id, chat_id, message_id))
    remaining = active_by_user.get(user_id, 0) - 1
    if remaining > 0:
        active_by_user[user_id] = remaining
    else:
        active_by_user.pop(user_id, None)


async def _spawn_update_task(update: Update, ctx, coro, name: str, status_message=None) -> None:
    if ctx.bot_data.get('_stopping'):
        coro.close()
        return
    pending = ctx.bot_data.setdefault("_pending_tasks", {})
    uid = update.effective_user.id
    is_metadata = name.startswith(("metadata_", "magnet_", "refresh_", "resolve_", "deliver_"))
    if is_metadata and (sum(pending.values()) >= 256 or pending.get(uid, 0) >= 16):
        coro.close()
        logger.info("Background task queue full for user %s", uid)
        text = "⏳ Очередь заполнена. Попробуйте позже."
        if status_message is not None:
            await status_message.edit_text(text)
        else:
            await _send_transient(ctx, update.effective_chat.id, text)
        return
    pending[uid] = pending.get(uid, 0) + 1

    def finished(_task):
        ctx.bot_data.get('_update_tasks', set()).discard(_task)
        remaining = pending.get(uid, 1) - 1
        if remaining:
            pending[uid] = remaining
        else:
            pending.pop(uid, None)

    try:
        task = ctx.application.create_task(coro, update=update, name=name)
        ctx.bot_data.setdefault('_update_tasks', set()).add(task)
    except BaseException:
        coro.close()
        finished(None)
        raise
    task.add_done_callback(finished)


@asynccontextmanager
async def _download_slot(sem, cancel_flag):
    acquired = False
    try:
        while not cancel_flag[0]:
            try:
                await asyncio.wait_for(sem.acquire(), .2)
                acquired = True
                break
            except asyncio.TimeoutError:
                continue
        yield
    finally:
        if acquired:
            sem.release()


class ManagedApplication(Application):
    async def stop(self):
        self.bot_data['_stopping'] = True
        tasks = list(self.bot_data.get('_update_tasks', ()))
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await worker_rpc.shutdown()
        await super().stop()


class _MessageQuery:
    """CallbackQuery-подобный адаптер поверх обычного сообщения.

    Нужен, чтобы поток «скачать отрывок» (запускается текстовым сообщением с
    диапазоном, а не нажатием кнопки) переиспользовал _handle_download_callback
    целиком, вместо копии его 200 строк с обработкой очереди, отмены и доставки.
    """

    def __init__(self, message: Message, user):
        self.message = message
        self.from_user = user
        self.data = ""

    async def answer(self, text: str = "", show_alert: bool = False):
        if text:
            await self.message.reply_text(text)

    async def edit_message_text(self, *args, **kwargs):
        return await self.message.edit_text(*args, **kwargs)

    async def edit_message_caption(self, *args, **kwargs):
        return await self.message.edit_caption(*args, **kwargs)

    async def edit_message_reply_markup(self, *args, **kwargs):
        return await self.message.edit_reply_markup(*args, **kwargs)


async def handle_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = update.effective_user
    # Отвечаем на callback сразу — убирает «часики» на кнопке у пользователя.
    # Игнорируем ошибку если запрос уже протух (повторное нажатие, рестарт бота).
    try:
        await query.answer()
    except TelegramError:
        pass

    data = query.data
    if not isinstance(data, str) or user is None or query.message is None:
        # callback без data (например, game callback) — нечего обрабатывать
        return

    # Кнопки одобрения/отклонения — обрабатываются отдельно (до auth-проверки),
    # т.к. приходят от администраторов (их авторизацию проверяет сам handler)
    if data.startswith("approve:") or data.startswith("deny:"):
        await _handle_admin_approval(query, ctx, data)
        return

    # ── Авторизация: все остальные callback требуют одобренного аккаунта ─────────
    try:
        user_is_auth = db.is_authorized(user.id) or db.is_super_admin(user.id)
    except sqlite3.Error as e:
        logger.error("DB error in handle_callback auth check: %s", e)
        await query.answer("⚠️ Временная ошибка. Попробуйте позже.", show_alert=True)
        return
    if not user_is_auth:
        await query.answer(
            "🚫 Доступ запрещён. Отправьте /start чтобы запросить доступ.",
            show_alert=True,
        )
        return

    # Кнопки меню /start (без скачивания)
    if data.startswith("menu:"):
        await _handle_menu_callback(query, ctx, data)
        return

    if data == "cancel":
        # Флаг отмены ищем по message_id сообщения с кнопкой — при параллельных
        # загрузках у каждой свой флаг (один общий cancel_flag отменял бы не ту).
        _flags: dict = ctx.user_data.get("_cancel_flags") or {}
        cancel_flag = _flags.get(_session_key(query.message.chat_id, query.message.message_id))
        if cancel_flag is not None:
            # Загрузка активна: сигнализируем через cancel_flag.
            # _cancel_hook в progress_hook yt-dlp поднимает _DownloadCancelled
            # (BaseException) → поток корректно завершается → download_video()
            # возвращает result.error="CANCELLED" → меню качества показывается снова.
            #
            # НЕ вызываем task.cancel(): он прерывает asyncio-сторону, но поток
            # в executor продолжает работать и скачивать файл — это и есть
            # причина «кнопка Стоп не работает».
            cancel_flag[0] = True
            # Визуальный фидбек: меняем кнопку на «Останавливаем…»
            try:
                await query.edit_message_reply_markup(
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("⏳ Останавливаем…", callback_data="noop"),
                    ]])
                )
            except TelegramError:
                pass
            # query.answer() already called in handle_callback
            return
        key = _session_key(query.message.chat_id, query.message.message_id)
        owned, _url = _restore_session(ctx, *key, user_id=user.id)
        if not owned and key not in (ctx.user_data.get(KEY_RESOLVE_SESSIONS) or {}):
            await query.answer("Это меню недоступно или принадлежит другому пользователю.", show_alert=True)
            return
        # Пользователь явно закрывает своё меню — удаляем сессию из БД
        try:
            db.delete_session(query.message.chat_id, query.message.message_id, user_id=user.id)
        except Exception:
            pass
        _forget_bound_session(ctx, query.message.chat_id, query.message.message_id)
        resolve_sessions = ctx.user_data.get(KEY_RESOLVE_SESSIONS) or {}
        resolve_sessions.pop(
            _session_key(query.message.chat_id, query.message.message_id), None
        )
        # Возвращаем пользователя на главное меню вместо тупика "Отменено"
        main_text, main_kb = _build_main_menu(user)
        try:
            await query.edit_message_text(
                main_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=main_kb,
            )
            ctx.user_data[(KEY_MAIN_MENU_MSG, query.message.chat_id)] = query.message.message_id
        except TelegramError:
            try:
                await query.message.delete()
            except TelegramError:
                pass
            sent = await ctx.bot.send_message(
                query.message.chat_id,
                main_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=main_kb,
            )
            ctx.user_data[(KEY_MAIN_MENU_MSG, sent.chat_id)] = sent.message_id
        return

    if data == "info":
        info, url = _restore_session(ctx, query.message.chat_id, query.message.message_id, user_id=user.id)
        if not info:
            await query.answer("❌ Сессия истекла. Отправьте ссылку заново.", show_alert=True)
            return
        await _show_info(query, info, ctx, url=url or "")
        return

    if data == "back_to_quality":
        await _handle_back_to_quality(query, ctx)
        return

    if data == "refresh":
        if not _allow_user_action(user.id):
            await query.answer("Слишком много запросов. Подождите минуту.", show_alert=True)
            return
        await _spawn_update_task(
            update,
            ctx,
            _handle_refresh_quality(query, ctx),
            name=f"refresh_{query.from_user.id}_{query.message.message_id}",
        )
        return

    # Выбор: видео или плейлист для смешанного URL
    if data.startswith("resolve:"):
        if not _allow_user_action(user.id):
            await query.answer("Слишком много запросов. Подождите минуту.", show_alert=True)
            return
        await _spawn_update_task(
            update,
            ctx,
            _handle_resolve_callback(query, ctx, data),
            name=f"resolve_{query.from_user.id}_{query.message.message_id}",
        )
        return

    if data.startswith("torcancel:"):
        # Пользователь отменил подтверждение торрента — чистим сессию и staged-файл
        token = data.split(":", 1)[1]
        sessions = ctx.user_data.get(KEY_TORRENT_SESSIONS) or {}
        session = sessions.pop(token, None)
        if session is None:
            await query.answer("Сессия недоступна.", show_alert=True)
            return
        if session:
            try:
                Path(session["meta"].source).unlink(missing_ok=True)
            except Exception:
                pass
        try:
            await query.edit_message_text("❌ Торрент отменён.")
            _schedule_delete(ctx.bot, query.message.chat_id, query.message.message_id)
        except TelegramError:
            pass
        return

    if data == "clear_history":
        deleted = db.clear_user_history(user.id)
        await query.answer(f"🗑 Удалено записей: {deleted}", show_alert=True)
        main_text, main_kb = _build_main_menu(user)
        try:
            await query.edit_message_text(
                main_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=main_kb,
            )
            ctx.user_data[(KEY_MAIN_MENU_MSG, query.message.chat_id)] = query.message.message_id
        except TelegramError:
            pass
        return

    if data.startswith("deliver:"):
        if not _allow_user_action(user.id):
            await query.answer("Слишком много запросов. Подождите минуту.", show_alert=True)
            return
        await _spawn_update_task(
            update,
            ctx,
            _handle_deliver_callback(query, ctx, data),
            name=f"deliver_{user.id}_{query.message.message_id}",
        )
    elif data.startswith("dl:"):
        if not _allow_user_action(user.id):
            await query.answer("Слишком много запросов. Подождите минуту.", show_alert=True)
            return
        claim_error = _claim_download(
            ctx, user.id, query.message.chat_id, query.message.message_id
        )
        if claim_error:
            await _send_transient(ctx, query.message.chat_id, f"⚠️ {claim_error}")
            return

        async def _run_download():
            try:
                await _handle_download_callback(query, ctx, data)
            finally:
                _release_download(
                    ctx, user.id, query.message.chat_id, query.message.message_id
                )

        await _spawn_update_task(
            update,
            ctx,
            _run_download(),
            name=f"download_{user.id}_{query.message.message_id}",
        )
    elif data.startswith("pl:"):
        if not _allow_user_action(user.id):
            await query.answer("Слишком много запросов. Подождите минуту.", show_alert=True)
            return
        claim_error = _claim_download(
            ctx, user.id, query.message.chat_id, query.message.message_id
        )
        if claim_error:
            await _send_transient(ctx, query.message.chat_id, f"⚠️ {claim_error}")
            return

        async def _run_playlist():
            try:
                await _handle_playlist_callback(query, ctx, data)
            finally:
                _release_download(
                    ctx, user.id, query.message.chat_id, query.message.message_id
                )

        await _spawn_update_task(
            update,
            ctx,
            _run_playlist(),
            name=f"playlist_{user.id}_{query.message.message_id}",
        )
    elif data.startswith("tor:"):
        if not _allow_user_action(user.id):
            await query.answer("Слишком много запросов. Подождите минуту.", show_alert=True)
            return
        token = data.split(":", 1)[1]
        claim_error = _claim_download(
            ctx, user.id, query.message.chat_id, query.message.message_id
        )
        if claim_error:
            await _send_transient(ctx, query.message.chat_id, f"⚠️ {claim_error}")
            return

        async def _run_torrent():
            try:
                await _handle_torrent_callback(query, ctx, token)
            finally:
                _release_download(
                    ctx, user.id, query.message.chat_id, query.message.message_id
                )

        await _spawn_update_task(
            update,
            ctx,
            _run_torrent(),
            name=f"torrent_{user.id}_{query.message.message_id}",
        )


async def _handle_menu_callback(query, ctx, data: str):
    """Обрабатывает inline-кнопки главного меню /start."""
    action = data.split(":", 1)[1]
    user = query.from_user

    if action == "help":
        text = _build_help_text(user.id, verbose=False)
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("« Назад", callback_data="menu:back"),
            ]]),
        )

    elif action == "history":
        rows = db.get_user_history(user.id, limit=10)
        if not rows:
            text = "📭 История загрузок пуста."
            buttons = [[InlineKeyboardButton("« Назад", callback_data="menu:back")]]
        else:
            lines = ["📜 <b>Последние загрузки:</b>\n"]
            for i, row in enumerate(rows, 1):
                icon = {
                    "done": "✅", "partial": "⚠️", "cancelled": "🛑",
                    "error": "❌", "ready": "📦", "pending": "⏳", "downloading": "⏳",
                }.get(row["status"], "•")
                title = _esc((row["title"] or row["url"])[:50])  # MEDIUM-3: escape HTML
                lines.append(f"{i}. {icon} {title}")
            text = "\n".join(lines)
            buttons = [
                [InlineKeyboardButton("🗑 Очистить историю", callback_data="clear_history")],
                [InlineKeyboardButton("« Назад", callback_data="menu:back")],
            ]
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(buttons),
        )

    elif action == "status":
        text = await _build_status_text(user.id, verbose=False)
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("« Назад", callback_data="menu:back"),
            ]]),
        )

    elif action == "back":
        text, keyboard = _build_main_menu(query.from_user)
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=keyboard,
        )
        ctx.user_data[(KEY_MAIN_MENU_MSG, query.message.chat_id)] = query.message.message_id

    elif action == "pending":
        if not db.is_super_admin(user.id):
            await query.answer("🚫 Только для администраторов.", show_alert=True)
            return
        rows = db.get_pending_users()
        if not rows:
            text = "✅ Заявок на доступ нет."
        else:
            lines = ["⏳ <b>Ожидают одобрения:</b>\n"]
            for r in rows:
                uname = f"@{_esc(r['username'])}" if r['username'] else _esc(r['full_name'])
                lines.append(f"• {uname} <code>{r['user_id']}</code>")
            text = "\n".join(lines) + "\n\nИспользуйте /pending для одобрения."
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Назад", callback_data="menu:back")]]),
        )

    elif action == "users":
        if not db.is_super_admin(user.id):
            await query.answer("🚫 Только для администраторов.", show_alert=True)
            return
        rows = await db.aio(db.list_users, True)
        if not rows:
            text = "Нет одобренных пользователей."
        else:
            header = f"👥 <b>Пользователи ({len(rows)}):</b>\n"
            body, dropped = _join_within_limit(
                _user_list_lines(rows[:20]), _TG_SAFE_BUDGET - len(header)
            )
            text = header + body
            hidden = dropped + max(0, len(rows) - 20)
            if hidden:
                text += f"\n…и ещё {hidden} — полный список: /users"
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Назад", callback_data="menu:back")]]),
        )

    elif action == "stats":
        if not db.is_super_admin(user.id):
            await query.answer("🚫 Только для администраторов.", show_alert=True)
            return
        stats = db.get_global_stats()
        disk = shutil.disk_usage(str(config.DOWNLOAD_DIR))
        text = (
            "📊 <b>Глобальная статистика</b>\n\n"
            f"👥 Пользователей: {stats['total_users']}\n"
            f"⏳ Ожидают: {stats['pending_requests']}\n"
            f"📥 Загрузок: {stats['total_downloads']}\n"
            f"💾 Отправлено: {_human_size(stats['total_size_bytes'])}\n\n"
            f"🖥 Диск: {_human_size(disk.free)} свободно / {_human_size(disk.total)}"
        )
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Назад", callback_data="menu:back")]]),
        )


async def _handle_resolve_callback(query, ctx, data: str):
    """Обрабатывает выбор 'видео' или 'плейлист' для смешанного URL."""
    choice = data.split(":", 1)[1]
    if choice not in {"video", "playlist"}:
        await query.edit_message_text("❌ Некорректный выбор.")
        return
    choices = ctx.user_data.get(KEY_RESOLVE_SESSIONS) or {}
    urls = choices.pop(_session_key(query.message.chat_id, query.message.message_id), None)
    url = urls.get(choice) if urls else None

    if not url:
        await query.edit_message_text("❌ Сессия истекла. Отправьте ссылку заново.")
        return

    await query.edit_message_text("🔍 Получаю информацию о видео…")
    await _fetch_and_show_menu(url, query.message, ctx, user_id=query.from_user.id)


async def _show_info(query, info: VideoInfo, ctx, url: str = ""):
    text = (
        f"ℹ️ <b>{_esc(info.title)}</b>\n\n"
        f"👤 Автор: {_esc(info.uploader or '—')}\n"
        f"⏱ Длительность: {info.duration_str}\n"
        f"👁 Просмотры: {info.views_str}\n"
        f"🌐 Платформа: {_esc(info.extractor or '—')}\n"
    )
    if info.like_count:
        text += f"👍 Лайки: {_fmt_num(info.like_count)}\n"
    if info.description:
        text += f"\n📝 {_esc(info.description[:400])}…"
    back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("« Назад к выбору качества", callback_data="back_to_quality")]])
    try:
        await query.edit_message_caption(text, parse_mode=ParseMode.HTML, reply_markup=back_kb)
    except TelegramError:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=back_kb)
    # Сбрасываем таймер 2-часовой очистки при активном использовании
    if url:
        try:
            _save_session_safe(
                query.message.chat_id, query.message.message_id, url, info,
                user_id=query.from_user.id, ctx=ctx,
            )
        except Exception:
            pass


async def _handle_back_to_quality(query, ctx: ContextTypes.DEFAULT_TYPE):
    """Возврат к меню выбора качества из экрана 'Подробнее'."""
    info, url = _restore_session(ctx, query.message.chat_id, query.message.message_id, user_id=query.from_user.id)
    if not info:
        await query.answer("❌ Сессия истекла. Отправьте ссылку заново.", show_alert=True)
        return
    caption, keyboard = _build_quality_menu(info)
    try:
        await query.edit_message_caption(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    except TelegramError:
        try:
            await query.edit_message_text(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        except TelegramError:
            pass
    # Сбрасываем таймер 2-часовой очистки при активном использовании
    if url:
        try:
            _save_session_safe(
                query.message.chat_id, query.message.message_id, url, info,
                user_id=query.from_user.id, ctx=ctx,
            )
        except Exception:
            pass


async def _handle_refresh_quality(query, ctx: ContextTypes.DEFAULT_TYPE):
    """Повторно запрашивает форматы видео и обновляет меню выбора качества."""
    old_info, url = _restore_session(ctx, query.message.chat_id, query.message.message_id, user_id=query.from_user.id)
    if not url:
        await query.answer("❌ Сессия истекла. Отправьте ссылку заново.", show_alert=True)
        return

    # Показываем индикатор загрузки — заменяем кнопки на «Обновление…»
    try:
        await query.edit_message_reply_markup(
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("⏳ Обновление форматов…", callback_data="noop"),
            ]])
        )
    except TelegramError:
        pass

    # Повторная экстракция форматов
    try:
        async with ctx.bot_data["_metadata_sem"]:
            info: VideoInfo = await get_video_info(url)
    except Exception as e:
        safe_error = _safe_error_text(e)
        logger.error("refresh get_video_info error: %s", safe_error)
        # Восстанавливаем старое меню при ошибке
        if old_info:
            caption, keyboard = _build_quality_menu(old_info)
            try:
                await query.edit_message_caption(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)
            except TelegramError:
                try:
                    await query.edit_message_text(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)
                except TelegramError:
                    pass
        await query.answer(f"❌ Ошибка обновления: {safe_error[:100]}", show_alert=True)
        return

    old_count = len(get_best_video_formats(old_info.formats)) if old_info else 0
    new_count = len(get_best_video_formats(info.formats))

    caption, keyboard = _build_quality_menu(info)
    try:
        await query.edit_message_caption(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    except TelegramError:
        try:
            await query.edit_message_text(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        except TelegramError:
            pass

    # Обновляем сессию в БД
    try:
        _save_session_safe(
            query.message.chat_id, query.message.message_id, url, info,
            user_id=query.from_user.id, ctx=ctx,
        )
    except Exception:
        pass

    # Уведомляем пользователя о результате
    if new_count > old_count:
        await query.answer(f"✅ Найдено форматов: {new_count} (было {old_count})", show_alert=False)
    elif new_count == old_count:
        await query.answer(f"Форматов: {new_count} (без изменений)", show_alert=False)
    else:
        await query.answer(f"Форматов: {new_count}", show_alert=False)


async def _handle_admin_approval(query, ctx, data: str):
    if not db.is_super_admin(query.from_user.id):
        await query.answer("🚫 Только администраторы (ADMIN_IDS) могут одобрять/отклонять.", show_alert=True)
        return

    action, uid_str = data.split(":", 1)
    try:
        target_id = int(uid_str)
    except ValueError:
        await query.answer("Некорректный ID пользователя.", show_alert=True)
        return

    # Защита суперадминов от deny через inline-кнопку
    if action == "deny" and target_id in config.ADMIN_IDS:
        await query.answer("🚫 Нельзя отклонить суперадминистратора.", show_alert=True)
        return

    try:
        if action == "approve":
            row = db.get_user(target_id)
            if row and row["is_banned"]:
                # Устаревшая кнопка «Одобрить» не должна тихо снимать бан,
                # поставленный позже. Снятие бана — только явный /unban.
                await query.answer(
                    f"🚫 Пользователь заблокирован. Сначала: /unban {target_id}",
                    show_alert=True,
                )
                return
            ok = db.approve_user(target_id, query.from_user.id)
            if ok:
                await query.edit_message_text(f"✅ Пользователь {target_id} одобрен.")
                try:
                    await ctx.bot.send_message(
                        target_id,
                        "✅ Ваша заявка одобрена! Отправьте /start для начала."
                    )
                except TelegramError:
                    pass
            else:
                await query.answer("Пользователь не найден.", show_alert=True)
        else:
            db.ban_user(target_id)
            await query.edit_message_text(f"🚫 Пользователь {target_id} отклонён/заблокирован.")
            try:
                await ctx.bot.send_message(target_id, "❌ Ваша заявка на доступ отклонена.")
            except TelegramError:
                pass
    except sqlite3.Error as e:
        logger.error("DB error in admin approval: %s", e)
        await query.answer("⚠️ Временная ошибка БД. Попробуйте позже.", show_alert=True)


# Битрейты для оценки размера аудио, kbps. WAV — несжатый PCM 16 бит/44.1 кГц.
_AUDIO_BITRATE_KBPS = {"mp3": 192, "opus": 128, "wav": 1411}


def _estimate_download_size(
    fmt_obj: Optional[FormatInfo],
    duration: int,
    audio_only: bool,
    audio_format: str = "mp3",
) -> Optional[int]:
    """Оценивает итоговый размер файла ДО загрузки.

    Возвращает None если нет данных для оценки.
    При audio_only считает по битрейту выбранного формата: раньше здесь всегда
    подставлялся MP3 192 kbps, из-за чего WAV недооценивался в ~7 раз и обе
    предпроверки (лимит размера и свободное место) были бесполезны.
    При video оценивает видео + аудио-дорожку (~128 kbps).
    """
    if audio_only:
        if duration:
            kbps = _AUDIO_BITRATE_KBPS.get(audio_format, 192)
            return int(kbps * 1000 / 8 * duration)
        return None

    if not fmt_obj:
        return None

    # Точный размер известен
    if fmt_obj.filesize:
        base = fmt_obj.filesize
    elif fmt_obj.tbr and duration:
        base = int(fmt_obj.tbr * 1000 / 8 * duration)
    else:
        return None

    # Add audio overhead only for video-only formats (no built-in audio)
    has_audio = fmt_obj.acodec not in ("none", "", None)
    audio_overhead = 0
    if not has_audio and duration:
        audio_overhead = int(128 * 1000 / 8 * duration)
    # 10% overhead for container and metadata
    return int((base + audio_overhead) * 1.1)


_VALID_DL_TYPES = {"v", "a", "ao", "aw", "s", "sc", "clip"}

# Диапазон отрывка: «10:00-12:30», «1:02:00 - 1:05:00», «90-150» (секунды)
_TIME_RANGE_RE = re.compile(
    r"^\s*(?P<start>[\d:]{1,9})\s*[-–—]\s*(?P<end>[\d:]{1,9})\s*$"
)


def _parse_timestamp(text: str) -> Optional[float]:
    """«90» → 90, «1:30» → 90, «1:02:03» → 3723. None при мусоре."""
    parts = text.split(":")
    if len(parts) > 3:
        return None
    total = 0.0
    for part in parts:
        if not part.isdigit():
            return None
        total = total * 60 + int(part)
    return total


def _parse_time_range(text: str, duration: int = 0) -> tuple[float, float] | None:
    """Разбирает «10:00-12:30» в (600, 750) с валидацией.

    Возвращает None, если формат непонятен, конец не позже начала, отрывок
    длиннее MAX_CLIP_SECONDS или начало выходит за длительность видео.
    """
    match = _TIME_RANGE_RE.match(text)
    if not match:
        return None
    start = _parse_timestamp(match.group("start"))
    end = _parse_timestamp(match.group("end"))
    if start is None or end is None or end <= start:
        return None
    if end - start > config.MAX_CLIP_SECONDS:
        return None
    if duration and start >= duration:
        return None
    return start, end


def _fmt_clock(seconds: float) -> str:
    """600 → «10:00», 3723 → «1:02:03»."""
    total = int(seconds)
    h, r = divmod(total, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


async def _ask_for_clip_range(query, ctx, info: VideoInfo, url: str, format_id: str) -> None:
    """Просит прислать интервал отрывка и запоминает ожидание."""
    limit_min = max(1, config.MAX_CLIP_SECONDS // 60)
    prompt = (
        f"✂️ <b>Отрывок</b> — {_esc(info.title[:80])}\n"
        f"Длительность: {info.duration_str}\n\n"
        "Пришлите интервал сообщением:\n"
        "<code>10:00-12:30</code>   •   <code>1:02:00-1:05:00</code>   •   <code>90-150</code>\n\n"
        f"Максимум {limit_min} мин на отрывок. Для отмены — /cancel."
    )
    try:
        prompt_msg = await query.edit_message_text(prompt, parse_mode=ParseMode.HTML)
    except TelegramError:
        # Меню было фото-сообщением (его нельзя отредактировать в текст): шлём
        # новое сообщение, а старое меню убираем — иначе в чате остаётся
        # неактуальная карточка с живыми кнопками выбора качества.
        prompt_msg = await ctx.bot.send_message(
            query.message.chat_id, prompt, parse_mode=ParseMode.HTML,
        )
        old_chat_id, old_msg_id = query.message.chat_id, query.message.message_id
        try:
            await query.message.delete()
        except TelegramError:
            pass
        try:
            db.delete_session(old_chat_id, old_msg_id, user_id=query.from_user.id)
        except sqlite3.Error as e:
            logger.warning("Could not delete stale clip-menu session: %s", e)
        _forget_bound_session(ctx, old_chat_id, old_msg_id)
        ctx.user_data.pop((KEY_QUALITY_MSG, query.message.chat_id), None)
    ctx.user_data[KEY_PENDING_CLIP] = {
        "message": prompt_msg,
        "format_id": format_id,
        "duration": info.duration or 0,
    }
    try:
        _save_session_safe(
            prompt_msg.chat_id, prompt_msg.message_id, url, info,
            user_id=query.from_user.id, ctx=ctx,
        )
    except Exception as e:
        logger.warning("save_session (clip prompt) failed: %s", e)


async def _handle_clip_reply(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str) -> bool:
    """Обрабатывает присланный интервал отрывка. True — сообщение обработано."""
    pending = ctx.user_data.get(KEY_PENDING_CLIP)
    if not pending:
        return False
    if pending["message"].chat_id != update.effective_chat.id:
        return False
    if not config.ALLOW_CLIPS or not _external_network_allowed():
        ctx.user_data.pop(KEY_PENDING_CLIP, None)
        return False
    # Ответ с диапазоном тоже считается «дорогим» действием: он порождает
    # загрузку, поэтому не должен обходить анти-флуд.
    if not _allow_user_action(update.effective_user.id):
        await update.message.reply_text(
            "⏳ Слишком много запросов подряд. Подождите минуту и попробуйте снова."
        )
        return True

    clip = _parse_time_range(text, pending.get("duration", 0))
    if clip is None:
        limit_min = max(1, config.MAX_CLIP_SECONDS // 60)
        await update.message.reply_text(
            "❌ Не понял интервал. Формат: <code>10:00-12:30</code>\n"
            f"Конец должен быть позже начала, длина — не больше {limit_min} мин.",
            parse_mode=ParseMode.HTML,
        )
        return True

    ctx.user_data.pop(KEY_PENDING_CLIP, None)
    prompt_msg: Message = pending["message"]
    try:
        await update.message.delete()
    except TelegramError:
        pass

    key = _session_key(prompt_msg.chat_id, prompt_msg.message_id)
    ctx.user_data.setdefault(KEY_CLIP_RANGES, {})[key] = clip

    user = update.effective_user
    claim_error = _claim_download(ctx, user.id, *key)
    if claim_error:
        ctx.user_data.get(KEY_CLIP_RANGES, {}).pop(key, None)
        await update.effective_chat.send_message(f"⚠️ {claim_error}")
        return True

    query = _MessageQuery(prompt_msg, user)

    async def _run_clip():
        try:
            await _handle_download_callback(query, ctx, f"dl:v:{pending['format_id']}")
        finally:
            _release_download(ctx, user.id, *key)

    await _spawn_update_task(
        update, ctx, _run_clip(), name=f"clip_{user.id}_{prompt_msg.message_id}",
    )
    return True


def _subtitle_note(dl_type: str, result: DownloadResult) -> str:
    """Честно сообщает, вшились субтитры или их не оказалось у видео."""
    if dl_type != "s":
        return ""
    if result.has_subtitles:
        return "📄 Субтитры вшиты в файл\n"
    return "⚠️ Субтитры на выбранном языке не найдены\n"


def _fits_telegram(file_size: int) -> bool:
    """Влезает ли файл в лимит загрузки Telegram (2000 МБ / 50 МБ без local API)."""
    return file_size <= config.TELEGRAM_UPLOAD_LIMIT_BYTES


def _build_delivery_buttons(dl_id: int, file_size: int = 0) -> list[list[InlineKeyboardButton]]:
    ttl = config.ttl_label()
    buttons: list[list[InlineKeyboardButton]] = []
    # Кнопку «в Telegram» показываем только если файл реально влезет: при
    # MAX_FILE_SIZE_MB > 2000 бот предлагал отправку, а Telegram отклонял её
    # уже после длинной заливки.
    if _fits_telegram(file_size):
        buttons.append([InlineKeyboardButton(
            "📤 Отправить в Telegram", callback_data=f"deliver:{dl_id}:tg"
        )])
    if config.PUBLIC_BASE_URL:
        buttons.append([InlineKeyboardButton(
            f"🔗 Публичная ссылка ({ttl})",
            callback_data=f"deliver:{dl_id}:link",
        )])
    if config.DIRECT_BASE_URL:
        buttons.append([InlineKeyboardButton(
            f"🌐 Прямая ссылка с сервера ({ttl})",
            callback_data=f"deliver:{dl_id}:direct",
        )])
    for relay_idx, relay_url in enumerate(config.RELAY_BASE_URLS):
        relay_host = urlparse(relay_url).netloc or f"relay {relay_idx + 1}"
        label = (
            f"🔄 Relay-ссылка ({ttl})"
            if len(config.RELAY_BASE_URLS) == 1
            else f"🔄 Relay {relay_idx + 1}: {relay_host[:24]} ({ttl})"
        )
        buttons.append([InlineKeyboardButton(
            label, callback_data=f"deliver:{dl_id}:relay{relay_idx}"
        )])
    return buttons


async def _handle_download_callback(query, ctx, data: str):
    # data: dl:<type>:<format_id>   type: v=video, a=audio, s=subtitle
    parts = data.split(":", 2)
    if len(parts) < 3:
        await query.answer("❌ Некорректный запрос.", show_alert=True)
        return
    dl_type = parts[1]
    format_id = parts[2]

    if dl_type not in _VALID_DL_TYPES:
        logger.warning("Invalid dl_type %r from user %s", dl_type, query.from_user.id)
        await query.answer("❌ Некорректный тип загрузки.", show_alert=True)
        return

    enabled = {
        "v": True,
        "a": config.ALLOW_AUDIO,
        "ao": config.ALLOW_AUDIO and config.ALLOW_OPUS,
        "aw": config.ALLOW_AUDIO and config.ALLOW_WAV,
        "s": config.ALLOW_SUBTITLES,
        "clip": config.ALLOW_CLIPS and _external_network_allowed(),
        "sc": config.ALLOW_SPLIT_CHAPTERS,
    }
    if not enabled.get(dl_type, False):
        await query.answer("⚠️ Эта функция отключена администратором.", show_alert=True)
        return
    if dl_type in {"a", "ao", "aw", "sc"}:
        if format_id != "best":
            await query.answer("❌ Некорректный формат.", show_alert=True)
            return

    sem: asyncio.Semaphore = ctx.bot_data["_download_sem"]

    # Restore session: DB first (correct for multi-URL), fallback to user_data.
    user = query.from_user
    info, url = _restore_session(ctx, query.message.chat_id, query.message.message_id, user_id=user.id)
    if not info or not url:
        await query.answer("❌ Сессия истекла. Отправьте ссылку заново.", show_alert=True)
        return

    if info.is_live and not _external_network_allowed():
        await query.answer("Прямые эфиры отключены сетевой политикой сервера. Дождитесь записи.", show_alert=True)
        return

    # Сохраняем до возможного удаления сообщения (при фото-меню)
    _session_chat_id = query.message.chat_id
    _session_msg_id = query.message.message_id

    # Меню выбора качества трансформируется в сообщение прогресса —
    # сбрасываем ключ, чтобы следующий URL не пытался удалить уже изменившееся сообщение.
    ctx.user_data.pop((KEY_QUALITY_MSG, query.message.chat_id), None)

    # «✂️ Отрывок» — не скачивание, а запрос диапазона: просим прислать его
    # сообщением и запоминаем ожидание. Сессия остаётся привязанной к этому же
    # message_id, поэтому после ответа поток продолжится штатным путём.
    if dl_type == "clip":
        await _ask_for_clip_range(query, ctx, info, url, format_id)
        return

    dl_id = db.add_download(user.id, _redact_url_for_storage(url))
    # CRITICAL-3: validate format_id against known formats (allowlist)
    if dl_type == "v" and format_id not in ("best",):
        valid_fids = {f.format_id for f in info.formats}
        if format_id not in valid_fids:
            logger.warning(
                "Invalid format_id %r from user %s (not in offered formats)",
                format_id, query.from_user.id,
            )
            db.update_download(dl_id, status="error", error="invalid format_id")
            await query.answer("❌ Неверный формат. Отправьте ссылку заново.", show_alert=True)
            return

    audio_only = dl_type in ("a", "ao", "aw")
    audio_format = "opus" if dl_type == "ao" else "wav" if dl_type == "aw" else "mp3"
    split_chapters = dl_type == "sc"
    # Диапазон отрывка кладёт сюда _handle_clip_reply перед перезапуском потока
    clip_range = (ctx.user_data.get(KEY_CLIP_RANGES) or {}).pop(
        _session_key(query.message.chat_id, query.message.message_id), None
    )
    subtitle_lang = format_id if dl_type == "s" else None
    user_options = features.options(ctx, query.message, user.id)
    if not subtitle_lang and config.ALLOW_SUBTITLES:
        subtitle_lang = user_options['subtitle_language'] or None
    if dl_type == "s":
        # SEC: validate subtitle_lang (callback_data is user-controllable)
        if not subtitle_lang or not media_options.language(subtitle_lang):
            logger.warning("Invalid subtitle_lang %r from user %s", subtitle_lang, query.from_user.id)
            db.update_download(dl_id, status="error", error="invalid subtitle lang")
            await query.answer("❌ Некорректный язык субтитров.", show_alert=True)
            return
        format_id = "best"

    if dl_type == "a":
        quality_label = "Аудио MP3"
        fmt_obj = None
    elif dl_type == "ao":
        quality_label = "Аудио OPUS"
        fmt_obj = None
    elif dl_type == "aw":
        quality_label = "Аудио WAV"
        fmt_obj = None
    elif dl_type == "s":
        quality_label = f"Субтитры ({subtitle_lang})"
        fmt_obj = None
    elif dl_type == "sc":
        quality_label = "По главам"
        fmt_obj = None
    elif format_id == "best":
        quality_label = "Лучшее качество"
        fmt_obj = None
    else:
        fmt_obj = next((f for f in info.formats if f.format_id == format_id), None)
        quality_label = f"Видео {fmt_obj.resolution}" if fmt_obj else "Лучшее качество"

    if clip_range:
        quality_label += f" · отрывок {_fmt_clock(clip_range[0])}–{_fmt_clock(clip_range[1])}"

    max_height = height_from_resolution(fmt_obj.resolution) if fmt_obj else None
    standalone_subtitles = bool(subtitle_lang and user_options['subtitle_format'] != 'embed')
    if format_id == 'best' and not audio_only and not standalone_subtitles and user_options['quality'] != 'best':
        if user_options['quality'] == 'auto':
            chosen = media_options.auto_format(info, min(config.TELEGRAM_UPLOAD_LIMIT_BYTES, config.MAX_FILE_SIZE_BYTES),
                                               user_options['audio_language'], user_options['compatible'])
            if chosen is None:
                db.update_download(dl_id, status='error', error='no size estimate fits Telegram')
                await query.message.reply_text('Не удалось надёжно оценить формат под лимит Telegram. Выберите качество вручную.')
                return
            format_id, fmt_obj = chosen.format_id, chosen
            max_height = height_from_resolution(chosen.resolution)
            quality_label = f'Авто под Telegram: {chosen.resolution} (оценка)'
        else:
            max_height = int(user_options['quality'])
            quality_label = f'До {max_height}p'
    download_options = {'audio_only': audio_only, 'audio_format': audio_format, 'subtitle_lang': subtitle_lang,
                        'max_height': max_height, 'clip_range': clip_range, 'split_chapters': split_chapters,
                        'is_live': info.is_live, 'audio_language': user_options['audio_language'],
                        'compatible': user_options['compatible'], 'subtitle_source': user_options['subtitle_source'],
                        'subtitle_format': user_options['subtitle_format'], 'sponsorblock': user_options['sponsorblock']}
    cache_options = dict(download_options, format_id=format_id,
                         server_sponsorblock=config.SPONSORBLOCK_MODE, embed_metadata=config.EMBED_METADATA,
                         embed_thumbnail=config.EMBED_THUMBNAIL, embed_chapters=config.EMBED_CHAPTERS)
    cache_key = media_options.cache_key(url, cache_options, live=info.is_live,
                                        cookies=bool(config.COOKIES_FILE) or split_chapters)
    ready = feature_store.ready_delivery(user.id, cache_key) if user_options['skip_duplicates'] else None
    if ready:
        entry = fileserver.get_entry(fileserver.token_for_key(ready['token_key']))
        if entry:
            await query.message.reply_text('Этот файл уже готов. Выберите доставку:',
                                           reply_markup=InlineKeyboardMarkup(_build_delivery_buttons(ready['download_id'], entry.file_size)))
            with db.get_connection() as conn:
                conn.execute("DELETE FROM download_history WHERE id=? AND user_id=? AND status='pending'", (dl_id, user.id))
            return
    feature_store.save_job(dl_id, user.id, url, {'data': data, 'options': user_options, 'clip_range': clip_range})
    cached = feature_store.cached(user.id, cache_key) if user_options['skip_duplicates'] else None
    if cached and _fits_telegram(cached['size']) and cached['size'] <= config.MAX_FILE_SIZE_BYTES:
        try:
            send = getattr(ctx.bot, 'send_' + cached['kind'])
            await send(query.message.chat_id, **{cached['kind']: cached['file_id']}, caption=info.title[:200])
            db.update_download(dl_id, title=info.title, status='done', file_size=cached['size'], quality='Повтор из Telegram')
            return
        except TelegramError as exc:
            # Only invalid file identifiers invalidate cache; network errors should remain retryable.
            if 'file' not in str(exc).lower() and 'identifier' not in str(exc).lower():
                db.update_download(dl_id, status='error', error='Telegram temporarily unavailable')
                await query.message.reply_text('Telegram временно недоступен. Повторите отправку позднее.')
                return
            feature_store.forget_file(user.id, cache_key)

    # Проверяем размер файла ДО начала загрузки (экономит трафик и время).
    # Для форматов без точного filesize оцениваем по TBR × длительность.
    _est_size = _estimate_download_size(
        fmt_obj, info.duration or 0, audio_only, audio_format
    ) if not standalone_subtitles else 0
    if _est_size and _est_size > config.MAX_FILE_SIZE_BYTES:
        _known = fmt_obj and fmt_obj.filesize
        _label = _human_size(_est_size) + ("" if _known else " (оценка)")
        # ВАЖНО: query.answer() уже вызван в handle_callback → второй вызов
        # show_alert=True Telegram игнорирует. Показываем ошибку редактированием.
        _caption, _keyboard = _build_quality_menu(info)
        try:
            await query.edit_message_text(
                f"⚠️ <b>Файл слишком большой</b>: {_label}\n"
                f"Лимит: <b>{config.MAX_FILE_SIZE_MB} МБ</b>\n"
                f"Выберите более низкое качество:\n\n{_caption}",
                parse_mode=ParseMode.HTML,
                reply_markup=_keyboard,
            )
        except TelegramError:
            pass
        db.update_download(dl_id, status="error", error=f"pre-check: too large ~{_est_size}")
        return

    if not disk_has_capacity(config.DOWNLOAD_DIR, _est_size or 0):
        db.update_download(dl_id, status="error", error="insufficient free disk space")
        _caption, _keyboard = _build_quality_menu(info)
        await query.edit_message_text(
            "⚠️ Недостаточно свободного места для этой загрузки. "
            "Попробуйте выбрать меньший формат позже.\n\n" + _caption,
            parse_mode=ParseMode.HTML,
            reply_markup=_keyboard,
        )
        return

    db.update_download(dl_id, title=info.title, format_id=format_id, quality=quality_label, status="queued")

    _active_dir = None
    status_msg = query.message
    try:
        cancel_flag = [False]
        ctx.bot_data.setdefault('_jobs_live', {})[dl_id] = (user.id, cancel_flag)
        cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Отменить", callback_data="cancel")]])

        try:
            status_msg = await query.edit_message_text(
                f"⬇️ Загружаю: <b>{_esc(info.title)}</b>\n"
                f"Качество: {quality_label}\n\n"
                "⏳ Пожалуйста, подождите…",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb,
            )
        except TelegramError:
            # Фото-сообщение нельзя отредактировать в текст — удаляем и отправляем новое
            try:
                await query.message.delete()
            except TelegramError:
                pass
            status_msg = await ctx.bot.send_message(
                query.message.chat_id,
                f"⬇️ Загружаю: <b>{_esc(info.title)}</b>\n"
                f"Качество: {quality_label}\n\n"
                "⏳ Пожалуйста, подождите…",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb,
            )

        # Регистрируем флаг отмены по message_id статусного сообщения — у каждой
        # параллельной загрузки свой флаг, кнопка «Отменить» останавливает именно её.
        ctx.user_data.setdefault("_cancel_flags", {})[_session_key(status_msg.chat_id, status_msg.message_id)] = cancel_flag

        async def _on_progress(tracker: ProgressTracker) -> None:
            if cancel_flag[0]:
                return
            if tracker.status == "finished":
                db.update_download(dl_id, status="processing")
                # Загрузка потока завершена — идёт пост-обработка (FFmpeg).
                # Для аудио: конвертация в MP3.
                # Для видео: слияние видео+аудио потоков (fired дважды — после каждого потока).
                if not audio_only:
                    proc_str = "🔄 Обрабатываю (FFmpeg)..."
                elif audio_format == "opus":
                    proc_str = "🔄 Извлекаю OPUS..."
                elif audio_format == "wav":
                    proc_str = "🔄 Конвертирую в WAV..."
                else:
                    proc_str = "🔄 Конвертирую в MP3..."
                try:
                    await status_msg.edit_text(
                        f"⬇️ Загружаю: <b>{_esc(info.title)}</b>\n"
                        f"Качество: {quality_label}\n\n"
                        f"{proc_str}",
                        parse_mode=ParseMode.HTML,
                        reply_markup=cancel_kb,
                    )
                except TelegramError:
                    pass
                return
            speed_str = f"{tracker.speed / 1_048_576:.1f} МБ/с" if tracker.speed else "—"
            if tracker.eta:
                m, s = divmod(int(tracker.eta), 60)
                eta_str = f"{m}м {s:02d}с" if m else f"{s}с"
            else:
                eta_str = "—"
            if tracker.total:
                pct = tracker.downloaded / tracker.total * 100
                dl_str = f"⏳ {pct:.1f}% • {speed_str} • ETA: {eta_str}"
            else:
                # Размер неизвестен (HLS/DASH фрагменты, aria2c) — показываем скачанное
                dl_str = f"⏳ {_human_size(tracker.downloaded)} • {speed_str}"
                if eta_str != "—":
                    dl_str += f" • ETA: {eta_str}"
            try:
                await status_msg.edit_text(
                    f"⬇️ Загружаю: <b>{_esc(info.title)}</b>\n"
                    f"Качество: {quality_label}\n\n"
                    f"{dl_str}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=cancel_kb,
                )
            except TelegramError:
                pass

        try:
            await ctx.bot.send_chat_action(query.message.chat_id, ChatAction.UPLOAD_DOCUMENT)
        except TelegramError:
            pass

        # Перепривязываем сессию к текущему сообщению (если меню было фото и удалено)
        try:
            _save_session_safe(
                status_msg.chat_id, status_msg.message_id, url, info,
                user_id=user.id, ctx=ctx,
            )
            if _session_msg_id != status_msg.message_id:
                db.delete_session(_session_chat_id, _session_msg_id, user_id=user.id)
                _forget_bound_session(ctx, _session_chat_id, _session_msg_id)
        except Exception as e:
            logger.warning("re-key session failed: %s", e)

        tmp_dir = config.DOWNLOAD_DIR / f"user_{user.id}" / f"dl_{dl_id}"
        # MEDIUM-4: ensure tmp_dir is inside DOWNLOAD_DIR before use
        try:
            tmp_dir.resolve().relative_to(config.DOWNLOAD_DIR.resolve())
        except ValueError:
            logger.error("Download dir path traversal: %s is outside %s", tmp_dir, config.DOWNLOAD_DIR)
            db.update_download(dl_id, status="error", error="download dir validation failed")
            ctx.user_data.get("_cancel_flags", {}).pop(_session_key(status_msg.chat_id, status_msg.message_id), None)
            await query.answer("❌ Внутренняя ошибка.", show_alert=True)
            return
        # Защищаем каталог от часовой очистки на время загрузки
        _active_dir = _mark_dir_active(tmp_dir)
        # Если все слоты заняты — уведомляем пользователя и ждём в очереди.
        _need_queue = sem.locked()
        if _need_queue:
            try:
                await status_msg.edit_text(
                    f"⏳ <b>В очереди загрузок</b>\n"
                    f"{_esc(info.title)}\n\n"
                    f"Все {config.MAX_CONCURRENT_DOWNLOADS} слота заняты — загрузка начнётся автоматически.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=cancel_kb,
                )
            except TelegramError:
                pass

        async with _download_slot(sem, cancel_flag):
            if cancel_flag[0]:
                db.update_download(dl_id, status="cancelled", error="CANCELLED")
                _unmark_dir_active(_active_dir)
                _caption, _keyboard = _build_quality_menu(info)
                try:
                    await status_msg.edit_text(
                        _caption, parse_mode=ParseMode.HTML, reply_markup=_keyboard
                    )
                except TelegramError:
                    pass
                return
            # Если ждали в очереди — восстанавливаем статус "загружаю"
            if _need_queue:
                try:
                    await status_msg.edit_text(
                        f"⬇️ Загружаю: <b>{_esc(info.title)}</b>\n"
                        f"Качество: {quality_label}\n\n"
                        "⏳ Пожалуйста, подождите…",
                        parse_mode=ParseMode.HTML,
                        reply_markup=cancel_kb,
                    )
                except TelegramError:
                    pass
            db.update_download(dl_id, status="downloading")
            try:
                result: DownloadResult = await download_video(
                    url=url,
                    format_id=format_id,
                    output_dir=tmp_dir,
                    **download_options,
                    progress_callback=_on_progress,
                    cancel_flag=cancel_flag,
                )

                ctx.user_data.get("_cancel_flags", {}).pop(_session_key(status_msg.chat_id, status_msg.message_id), None)

                if not result.success:
                    _caption, _keyboard = _build_quality_menu(info)
                    if result.error == "CANCELLED":
                        # Отмена через _cancel_hook — возвращаем меню качества
                        db.update_download(
                            dl_id, status="cancelled", error="CANCELLED"
                        )
                        try:
                            await status_msg.edit_text(_caption, parse_mode=ParseMode.HTML, reply_markup=_keyboard)
                        except TelegramError:
                            pass
                        return
                    safe_error = _safe_error_text(result.error)
                    db.update_download(dl_id, status="error", error=safe_error)
                    # Специальное сообщение для превышения лимита размера файла
                    if result.error and result.error.startswith("File too large"):
                        # Парсим "File too large: 12.3 GB (max 10.0 GB)" → берём размер
                        actual_size = result.error.replace("File too large: ", "").split(" (")[0]
                        err_text = (
                            f"⚠️ <b>Файл слишком большой</b>\n\n"
                            f"Скачанный файл <b>{actual_size}</b> превысил лимит "
                            f"<b>{config.MAX_FILE_SIZE_MB} МБ</b>.\n\n"
                            f"Выберите более низкое качество:\n\n{_caption}"
                        )
                    elif result.error and _login_required_text(result.error):
                        err_text = _login_required_text(result.error)
                    else:
                        err_text = f"❌ Ошибка: <code>{_esc(safe_error[:300])}</code>\n\n{_caption}"
                    try:
                        await status_msg.edit_text(err_text, parse_mode=ParseMode.HTML, reply_markup=_keyboard)
                        _schedule_delete(ctx.bot, status_msg.chat_id, status_msg.message_id)
                    except TelegramError:
                        pass
                    return

                # Re-auth: проверяем, не забанили ли пользователя во время загрузки
                if not (db.is_super_admin(user.id) or db.is_authorized(user.id)):
                    logger.info("User %s was banned/revoked during download %d — file not delivered", user.id, dl_id)
                    db.update_download(
                        dl_id, status="error", error="access revoked before delivery"
                    )
                    try:
                        await status_msg.edit_text("🚫 Ваш доступ был отозван. Файл не будет доставлен.")
                    except TelegramError:
                        pass
                    return

                # Разбиение по главам даёт несколько файлов — отдаём их пачкой
                # тем же путём, что и торренты (ссылки одним сообщением).
                if len(result.parts) > 1:
                    batch = []
                    for part in result.parts:
                        try:
                            batch.append(DownloadResult(
                                success=True, file_path=part, title=part.stem,
                                file_size=part.stat().st_size,
                            ))
                        except OSError:
                            continue
                    sent_count, skipped_count = await _deliver_results_batch(
                        query.message.chat_id, batch, ctx, download_id=dl_id
                    )
                    db.update_download(
                        dl_id,
                        status="partial" if skipped_count else (
                            "ready" if _has_fileserver() else "done"
                        ),
                        file_size=sum(b.file_size for b in batch),
                    )
                    summary = f"✅ Разбито по главам. Отправлено файлов: {sent_count}"
                    if skipped_count:
                        summary += f" (пропущено {skipped_count} — лимит размера или ошибка; готовые файлы доступны в /queue)"
                    try:
                        await status_msg.edit_text(summary)
                        _schedule_delete(ctx.bot, status_msg.chat_id, status_msg.message_id)
                    except TelegramError:
                        pass
                    return

                fs_token = None
                # Keep every completed file retryable until its TTL.
                # Регистрация вынесена в отдельный try: раньше падение
                # ЛЮБОГО следующего шага (в т.ч. edit_text по удалённому
                # сообщению) удаляло уже скачанный файл и отдавало
                # «Неожиданная ошибка» — результат часовой загрузки терялся.
                try:
                    fs_token = fileserver.move_and_register(
                        result.file_path,
                        config.FILE_TTL_SECONDS,
                        download_id=dl_id,
                    )
                except Exception as e:
                    logger.error("fileserver.move_and_register failed: %s", e)
                    fs_token = None

                if fs_token:
                    # Привязываем delivery к dl_id (не к глобальному user_data),
                    # чтобы параллельные загрузки не перезаписывали друг друга.
                    deliveries = ctx.user_data.setdefault("_deliveries", {})
                    # Чистим записи, чей файл уже удалён по TTL — иначе словарь
                    # растёт неограниченно, если кнопку доставки так и не нажали
                    for _stale_id in [
                        k for k, v in deliveries.items()
                        if not fileserver.get_entry(v["token"])
                    ]:
                        deliveries.pop(_stale_id, None)
                    deliveries[dl_id] = {
                        "token": fs_token,
                        "dl_id": dl_id,
                        "info": info,
                        "url": url,
                        "file_size": result.file_size,
                        "title": result.title or info.title,
                        'cache_key': cache_key, 'streamable': result.streamable,
                    }
                    stored_info = asdict(info)
                    for field in ('url', 'webpage_url', 'thumbnail'):
                        stored_info[field] = canonical_url(stored_info.get(field, '')) or ''
                    db.set_delivery_context(fs_token[:32], json.dumps({
                        'info': stored_info, 'url': canonical_url(url) or '',
                        'cache_key': cache_key, 'streamable': result.streamable,
                    }))
                    ready_text = (
                        f"✅ <b>{_esc(result.title or info.title)}</b>\n"
                        f"📦 {_human_size(result.file_size)}\n"
                        + _subtitle_note(dl_type, result)
                        + ("" if _fits_telegram(result.file_size) else
                           "⚠️ Файл больше лимита Telegram — доступна только ссылка\n")
                        + "\nКак получить файл?"
                    )
                    ready_markup = InlineKeyboardMarkup(
                        _build_delivery_buttons(dl_id, result.file_size)
                    )
                    try:
                        await status_msg.edit_text(
                            ready_text, parse_mode=ParseMode.HTML, reply_markup=ready_markup
                        )
                    except TelegramError:
                        # Сообщение недоступно — шлём новое, файл НЕ трогаем
                        status_msg = await ctx.bot.send_message(
                            query.message.chat_id, ready_text,
                            parse_mode=ParseMode.HTML, reply_markup=ready_markup,
                        )
                    db.update_download(
                        dl_id, status="ready", file_size=result.file_size
                    )
                elif not _fits_telegram(result.file_size):
                    # Ни ссылки, ни возможности отправить в Telegram
                    db.update_download(
                        dl_id, status="error",
                        error="file exceeds Telegram upload limit",
                    )
                    _caption, _keyboard = _build_quality_menu(info)
                    try:
                        await status_msg.edit_text(
                            f"⚠️ <b>Файл {_human_size(result.file_size)} превышает лимит "
                            f"отправки Telegram "
                            f"({_human_size(config.TELEGRAM_UPLOAD_LIMIT_BYTES)})</b>\n"
                            "Ссылочная доставка не настроена — выберите качество ниже:\n\n"
                            + _caption,
                            parse_mode=ParseMode.HTML,
                            reply_markup=_keyboard,
                        )
                    except TelegramError:
                        pass
                else:
                    # Прямая отправка в Telegram
                    await ctx.bot.send_chat_action(query.message.chat_id, ChatAction.UPLOAD_DOCUMENT)
                    sent_message = await _deliver_file_with_progress(
                        query.message.chat_id, result, ctx.bot, status_msg
                    )
                    feature_store.remember_file(user.id, cache_key, sent_message)
                    _caption, _keyboard = _build_quality_menu(info)
                    try:
                        await status_msg.edit_text(
                            f"✅ <b>{_esc(result.title or info.title)}</b>  {_human_size(result.file_size)}\n"
                            + _subtitle_note(dl_type, result) + "\n"
                            + _caption,
                            parse_mode=ParseMode.HTML,
                            reply_markup=_keyboard,
                        )
                        _schedule_delete(ctx.bot, status_msg.chat_id, status_msg.message_id)
                    except TelegramError:
                        pass
                    db.update_download(
                        dl_id, status="done", file_size=result.file_size
                    )
                    try:
                        _save_session_safe(
                            status_msg.chat_id, status_msg.message_id, url, info,
                            user_id=user.id, ctx=ctx,
                        )
                    except Exception:
                        pass

            except asyncio.CancelledError:
                raise  # Поднимаем наверх — будет поймано во внешнем try

            except Exception as e:
                safe_error = _safe_error_text(e)
                logger.error("Download error: %s", safe_error)
                db.update_download(dl_id, status="error", error=safe_error)
                _caption, _keyboard = _build_quality_menu(info)
                try:
                    await status_msg.edit_text(
                        f"❌ Неожиданная ошибка:\n<code>{_esc(safe_error[:200])}</code>\n\n{_caption}",
                        parse_mode=ParseMode.HTML,
                        reply_markup=_keyboard,
                    )
                except TelegramError:
                    pass
            finally:
                _unmark_dir_active(_active_dir)
                if not download_work_in_progress(tmp_dir):
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                ctx.user_data.get("_cancel_flags", {}).pop(_session_key(status_msg.chat_id, status_msg.message_id), None)
                # Сессия меню остаётся привязана к этому сообщению,
                # чтобы можно было выбрать другой формат.

    except asyncio.CancelledError:
        # Не должно возникать при нормальной работе (task.cancel() больше не вызывается).
        # Оставляем как safety-net на случай внешней отмены задачи (например, shutdown бота).
        db.update_download(dl_id, status="cancelled", error="CANCELLED")
        _unmark_dir_active(_active_dir)
        raise

    except Exception as exc:
        db.update_download(dl_id, status="error", error=_safe_error_text(exc))
        raise

    finally:
        ctx.bot_data.get("_jobs_live", {}).pop(dl_id, None)

        _unmark_dir_active(_active_dir)
        ctx.user_data.get("_cancel_flags", {}).pop(_session_key(status_msg.chat_id, status_msg.message_id), None)


async def _notify_link_expiry(bot: Bot, chat_id: int, title: str, info_url: str, token: str, delay: int) -> None:
    """Уведомляет пользователя за 10 минут до истечения ссылки файлового сервера."""
    await asyncio.sleep(delay)
    # Проверяем, что файл ещё существует (не был скачан досрочно)
    if fileserver.get_entry(token):
        try:
            notice = await bot.send_message(
                chat_id,
                f"⏰ <b>Ссылка истекает через 10 минут:</b>\n"
                f'<a href="{_html.escape(info_url, quote=True)}">{_esc(title[:60])}</a>\n\n'
                "Успейте скачать!",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            # Через 10 минут ссылка мертва — предупреждение тоже не нужно
            _schedule_delete(bot, chat_id, notice.message_id, delay=600)
        except TelegramError:
            pass


async def _handle_deliver_callback(query, ctx, data: str):
    """Обрабатывает выбор способа доставки файла: Telegram, публичная ссылка, прямая с сервера или relay."""
    # callback_data format: "deliver:<dl_id>:<action>"
    parts = data.split(":", 2)
    if len(parts) < 3:
        await query.answer("❌ Некорректный запрос.", show_alert=True)
        return
    try:
        cb_dl_id = int(parts[1])
    except ValueError:
        await query.answer("❌ Некорректный запрос.", show_alert=True)
        return
    action = parts[2]  # "tg", "link", "direct" или "relay<N>"
    relay_index: int | None = None
    if action.startswith("relay"):
        try:
            relay_index = int(action.removeprefix("relay") or "0")
        except ValueError:
            relay_index = None
        if relay_index is None or not (0 <= relay_index < len(config.RELAY_BASE_URLS)):
            await query.answer("❌ Relay-сервер недоступен.", show_alert=True)
            return
    elif action not in ("tg", "link", "direct"):
        await query.answer("❌ Некорректный запрос.", show_alert=True)
        return

    # Re-auth: проверяем, не забанили ли пользователя
    if not (db.is_super_admin(query.from_user.id) or db.is_authorized(query.from_user.id)):
        await query.answer("🚫 Ваш доступ был отозван.", show_alert=True)
        return

    deliveries = ctx.user_data.get("_deliveries", {})
    pd = deliveries.get(cb_dl_id)
    if not pd:
        saved = db.get_delivery(cb_dl_id, query.from_user.id)
        if saved:
            context = json.loads(saved['context'])
            payload = context.get('info')
            if payload:
                payload['formats'] = [FormatInfo(**item) for item in payload.get('formats', [])]
                restored_info = VideoInfo(**payload)
            else:
                restored_info = VideoInfo(url='', title=saved['title'] or '', uploader='', duration=0,
                                          view_count=0, like_count=None, thumbnail='', description='')
            pd = {'token': fileserver.token_for_key(saved['token_key']), 'dl_id': cb_dl_id,
                  'info': restored_info, 'url': context.get('url', ''),
                  'cache_key': context.get('cache_key'), 'streamable': context.get('streamable', False),
                  'file_size': 0, 'title': saved['title'] or restored_info.title}
            restored_entry = fileserver.get_entry(pd['token'])
            if restored_entry:
                pd['file_size'] = restored_entry.file_size

    if not pd:
        if query.message.chat_id == query.from_user.id:
            try:
                await query.edit_message_text("❌ Сессия доставки истекла. Отправьте ссылку заново.")
                return
            except TelegramError:
                pass
        await _send_transient(ctx, query.message.chat_id, "Эта доставка вам недоступна. Ваши файлы — в /queue.",
                              message_thread_id=getattr(query.message, 'message_thread_id', None))
        return

    token: str = pd["token"]
    dl_id: int = pd["dl_id"]
    info: VideoInfo = pd["info"]
    url: str = pd.get("url", "")
    file_size: int = pd.get("file_size", 0)
    title: str = pd.get("title", "")

    entry = fileserver.get_entry(token)

    if action in ("link", "direct") or relay_index is not None:
        # ── Доставка через ссылку файлового сервера ──────────────────────────────
        if not entry:
            await query.answer("❌ Файл недоступен (истёк TTL). Скачайте заново.", show_alert=True)
            deliveries.pop(cb_dl_id, None)
            return

        base = (
            config.DIRECT_BASE_URL if action == "direct" else
            config.RELAY_BASE_URLS[relay_index] if relay_index is not None else
            config.PUBLIC_BASE_URL
        )
        if not base:
            await query.answer("Этот способ доставки отключён.", show_alert=True)
            return
        # Claim this delivery before the first await; concurrent link/TG
        # callbacks must not both publish or consume the same file.
        deliveries.pop(cb_dl_id, None)
        info_url = f"{base}/info/{token}"
        remaining_ttl = max(1, int(entry.expires_at - time.time()))
        ttl = fileserver._fmt_ttl(remaining_ttl)
        _caption, _keyboard = _build_quality_menu(info)

        via_label = (
            "сервер" if action == "direct" else
            f"relay {relay_index + 1}" if relay_index is not None and len(config.RELAY_BASE_URLS) > 1 else
            "relay" if relay_index is not None else
            "публичный адрес"
        )

        link_text = (
            f"🔗 <b>Ссылка для скачивания ({via_label}):</b>\n"
            f'<a href="{_html.escape(info_url, quote=True)}">{_esc(info_url)}</a>\n\n'
            f"📦 {_human_size(file_size)}\n"
            f"⏱ Действует <b>{ttl}</b> (докачка и повторы доступны до истечения срока)\n\n"
            + _caption
        )
        delivery_message = query.message
        try:
            try:
                await query.edit_message_text(
                    link_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=_keyboard,
                )
                _schedule_delete(ctx.bot, query.message.chat_id, query.message.message_id)
            except TelegramError:
                delivery_message = await ctx.bot.send_message(
                    query.message.chat_id,
                    link_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=_keyboard,
                )
        except BaseException:
            # Keep a failed/cancelled publication retryable without allowing
            # concurrent callbacks to consume the same delivery.
            if fileserver.get_entry(token):
                deliveries[cb_dl_id] = pd
            raise
        _track_msg(ctx, delivery_message)
        # Ссылка перестанет работать по TTL — тогда и уберём сообщение
        _schedule_link_expiry_cleanup(
            ctx, delivery_message.chat_id, delivery_message.message_id,
            remaining_ttl,
        )
        deliveries.pop(cb_dl_id, None)
        notify_delay = remaining_ttl - 600
        if notify_delay > 60:
            _spawn_bg(
                _notify_link_expiry(
                    ctx.bot, delivery_message.chat_id, title, info_url, token, notify_delay
                ),
                name=f"link_expiry_{delivery_message.chat_id}_{dl_id}",
            )
        if url:
            try:
                _save_session_safe(
                    delivery_message.chat_id, delivery_message.message_id, url, info,
                    user_id=query.from_user.id, ctx=ctx,
                )
            except Exception:
                pass
        return

    if action == "tg":
        # ── Доставка через Telegram ──────────────────────────────────────────────
        if not entry or not entry.path.exists():
            await query.answer("❌ Файл недоступен (истёк TTL). Скачайте заново.", show_alert=True)
            deliveries.pop(cb_dl_id, None)
            return

        # Кнопка для таких файлов не рисуется, но старое сообщение может её содержать
        if not _fits_telegram(entry.file_size):
            await query.answer(
                "❌ Файл больше лимита Telegram — заберите его по ссылке.",
                show_alert=True,
            )
            return

        entry = fileserver.claim(token)
        if not entry:
            await query.answer('⏳ Файл уже передаётся. Повторите позже.', show_alert=True)
            return

        result = DownloadResult(
            success=True,
            file_path=entry.path,
            title=title,
            file_size=entry.file_size,
            streamable=pd.get('streamable', False),
        )

        try:
            try:
                await query.edit_message_text(
                    f"📤 Отправляю <b>{_esc(title)}</b> ({_human_size(entry.file_size)})…",
                    parse_mode=ParseMode.HTML,
                )
                await ctx.bot.send_chat_action(query.message.chat_id, ChatAction.UPLOAD_DOCUMENT)
            except TelegramError:
                pass
            sent_message = await _deliver_file_with_progress(query.message.chat_id, result, ctx.bot, query.message, keep_file=True)
            feature_store.remember_file(query.from_user.id, pd.get('cache_key'), sent_message)
        except asyncio.CancelledError:
            db.update_download(dl_id, status="ready", error="delivery interrupted; retry available")
            raise
        except Exception as e:
            safe_error = _safe_error_text(e)
            logger.error("Telegram delivery failed: %s", safe_error)
            db.update_download(dl_id, status="ready", error=safe_error)
            await query.edit_message_text('❌ Не удалось отправить. Файл сохранён — повторите доставку.',
                                          reply_markup=InlineKeyboardMarkup(_build_delivery_buttons(dl_id, entry.file_size)))
            return
        finally:
            fileserver.release(token)

        fileserver.unregister(token, delete_file=True)
        deliveries.pop(cb_dl_id, None)
        pending = not db.all_delivered(dl_id)
        db.update_download(dl_id, status="ready" if pending else "done")
        _caption, _keyboard = _build_quality_menu(info)
        if pending:
            _caption = "В пачке остались файлы. Продолжить выдачу: /queue\n\n" + _caption
        try:
            await query.message.edit_text(
                f"✅ <b>{_esc(title)}</b>  {_human_size(entry.file_size)}\n\n" + _caption,
                parse_mode=ParseMode.HTML,
                reply_markup=_keyboard,
            )
            _schedule_delete(ctx.bot, query.message.chat_id, query.message.message_id)
        except TelegramError:
            pass
        if url:
            try:
                _save_session_safe(
                    query.message.chat_id, query.message.message_id, url, info,
                    user_id=query.from_user.id, ctx=ctx,
                )
            except Exception:
                pass


async def _handle_playlist_callback(query, ctx, data: str):
    parts = data.split(":")
    try:
        max_items = int(parts[1])
        quality = parts[2]
    except (IndexError, ValueError):
        await query.answer("❌ Некорректный запрос.", show_alert=True)
        return
    # SEC: callback_data is user-controllable, clamp max_items
    max_items = max(1, min(max_items, config.MAX_PLAYLIST_ITEMS))
    audio_only = quality == "audio"
    if quality not in {"best", "audio"} or not config.ALLOW_PLAYLISTS or (audio_only and not config.ALLOW_AUDIO):
        await query.answer("⚠️ Недопустимый или отключённый режим плейлиста.", show_alert=True)
        return

    user = query.from_user
    info, url = _restore_session(ctx, query.message.chat_id, query.message.message_id, user_id=user.id)
    if not info or not url:
        await query.edit_message_text("❌ Сессия истекла.")
        return
    user_options = features.options(ctx, query.message, user.id)
    playlist_items = ctx.user_data.get('_playlist_items', {}).get((query.message.chat_id, query.message.message_id), '')
    if playlist_items:
        playlist_items = media_options.playlist_indices(playlist_items, max_items)
    height = user_options['quality']
    max_height = 480 if height == 'auto' else int(height) if height.isdigit() else None
    dl_id = db.add_download(user.id, _redact_url_for_storage(url))
    feature_store.save_job(dl_id, user.id, url, {'data': data, 'options': user_options, 'playlist_items': playlist_items})
    db.update_download(
        dl_id,
        title=info.title,
        format_id="bestaudio" if audio_only else "best",
        quality="Аудио" if audio_only else "Лучшее качество",
        status="queued",
    )

    if not disk_has_capacity(config.DOWNLOAD_DIR):
        db.update_download(dl_id, status="error", error="insufficient free disk space")
        await query.edit_message_text(
            "⚠️ Недостаточно свободного места для загрузки плейлиста."
        )
        return

    tmp_dir = config.DOWNLOAD_DIR / f"user_{user.id}" / f"pl_{dl_id}"
    _active_dir = None
    status_msg = query.message
    try:
        cancel_flag = [False]
        ctx.bot_data.setdefault("_jobs_live", {})[dl_id] = (user.id, cancel_flag)
        cancel_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🛑 Отменить", callback_data="cancel")
        ]])

        status_msg = await query.edit_message_text(
            f"⬇️ Загружаю плейлист: <b>{_esc(info.title)}</b>\n"
            f"До {max_items} видео\n\n⏳ Это может занять несколько минут…",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_kb,
        )
        ctx.user_data.setdefault("_cancel_flags", {})[_session_key(status_msg.chat_id, status_msg.message_id)] = cancel_flag

        _active_dir = _mark_dir_active(tmp_dir)
        sem: asyncio.Semaphore = ctx.bot_data["_download_sem"]
        if sem.locked():
            await status_msg.edit_text(
                f"⏳ <b>Плейлист в очереди загрузок</b>\n"
                f"{_esc(info.title)}\n\n"
                f"Все {config.MAX_CONCURRENT_DOWNLOADS} слота заняты — загрузка начнётся автоматически.",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb,
            )
        async with _download_slot(sem, cancel_flag):
            if cancel_flag[0]:
                raise DownloadCancelledError("CANCELLED")
            db.update_download(dl_id, status="downloading")
            from worker_rpc import download_playlist
            results = await download_playlist(
                url=url,
                format_id="bestaudio" if audio_only else "best",
                output_dir=tmp_dir,
                max_items=max_items,
                playlist_items=playlist_items, max_height=max_height,
                audio_language=user_options['audio_language'], compatible=user_options['compatible'],
                cancel_flag=cancel_flag,
            )

        # Re-auth: проверяем, не забанили ли пользователя во время загрузки плейлиста
        if not (db.is_super_admin(user.id) or db.is_authorized(user.id)):
            logger.info("User %s was banned/revoked during playlist download %d", user.id, dl_id)
            db.update_download(
                dl_id, status="error", error="access revoked before delivery"
            )
            try:
                await status_msg.edit_text("🚫 Ваш доступ был отозван. Файлы не будут доставлены.")
            except TelegramError:
                await _send_transient(
                    ctx, query.message.chat_id,
                    "🚫 Ваш доступ был отозван. Файлы не будут доставлены.",
                )
            return

        sent, skipped = await _deliver_results_batch(query.message.chat_id, results, ctx, download_id=dl_id)

        expected = len(playlist_items.split(",")) if playlist_items else (
            min(max_items, info.playlist_count) if info.playlist_count else len(results))
        is_partial = skipped > 0 or sent < expected
        if is_partial:
            final_status = "partial"
        elif not db.all_delivered(dl_id):
            final_status = "ready"
        else:
            final_status = "done"
        db.update_download(dl_id, title=info.title, status=final_status)
        summary = f"✅ Плейлист обработан. Доступно: {sent}/{expected}"
        if skipped:
            summary += f" (пропущено {skipped} — лимит размера или ошибка; готовые файлы доступны в /queue)"
        # Редактируем статусное сообщение, а не шлём новое рядом с ним
        try:
            await status_msg.edit_text(summary)
            _schedule_delete(ctx.bot, status_msg.chat_id, status_msg.message_id, transient=True)
        except TelegramError:
            await _send_transient(ctx, query.message.chat_id, summary)

    except DownloadCancelledError:
        db.update_download(dl_id, status="cancelled", error="CANCELLED")
        try:
            await status_msg.edit_text("⛔ Загрузка плейлиста отменена.")
        except TelegramError:
            pass
    except asyncio.CancelledError:
        db.update_download(dl_id, status="cancelled", error="CANCELLED")
        raise
    except Exception as e:
        err_str = _safe_error_text(e)
        logger.error("Playlist error: %s", err_str)
        db.update_download(dl_id, status="error", error=err_str)
        if "rate-limit" in err_str.lower() or "ratelimit" in err_str.lower() or "429" in err_str:
            user_msg = (
                "⚠️ <b>YouTube ограничил скорость запросов</b>\n\n"
                "YouTube временно заблокировал скачивание (rate limit).\n"
                "Попробуйте снова через 30–60 минут.\n\n"
                "<i>Совет: начните с меньшего количества видео (5 вместо 10).</i>"
            )
        else:
            user_msg = f"❌ Ошибка при загрузке плейлиста:\n<code>{_esc(err_str[:300])}</code>"
        try:
            await status_msg.edit_text(user_msg, parse_mode=ParseMode.HTML)
            _schedule_delete(ctx.bot, status_msg.chat_id, status_msg.message_id, transient=True)
        except TelegramError:
            await _send_transient(
                ctx, query.message.chat_id, user_msg, parse_mode=ParseMode.HTML,
            )
    finally:
        ctx.bot_data.get("_jobs_live", {}).pop(dl_id, None)
        _unmark_dir_active(_active_dir)
        ctx.user_data.get("_cancel_flags", {}).pop(_session_key(status_msg.chat_id, status_msg.message_id), None)
        if not download_work_in_progress(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)


async def _deliver_file(chat_id: int, result: DownloadResult, bot: Bot, keep_file: bool = False):
    """Send compatible MP4 as video; retain the file whenever delivery fails."""
    from telegram.error import BadRequest
    fp = result.file_path
    caption = f"📁 {fp.stem[:200]}  ({_human_size(result.file_size)})"
    kind = 'video' if result.streamable and fp.suffix.lower() == '.mp4' else (
        'audio' if fp.suffix.lower() in ('.mp3', '.m4a') else 'document')

    async def send(value):
        kwargs = {'supports_streaming': True} if kind == 'video' else {}
        return await getattr(bot, 'send_' + kind)(chat_id, **{kind: value}, caption=caption, **kwargs)

    message = None
    if config.LOCAL_API_SERVER:
        try:
            message = await send(fp.resolve())
        except BadRequest:
            # Retry via multipart; an inaccessible local path must not lose the file.
            pass
    if message is None:
        try:
            with fp.open('rb') as fh:
                message = await send(InputFile(fh, filename=fp.name, read_file_handle=False))
        except BadRequest:
            if kind != 'video':
                raise
            with fp.open('rb') as fh:
                message = await bot.send_document(chat_id, document=InputFile(fh, filename=fp.name,
                                                  read_file_handle=False), caption=caption)
    if not keep_file:
        fp.unlink(missing_ok=True)
    return message


async def _deliver_file_with_progress(
    chat_id: int,
    result: DownloadResult,
    bot: Bot,
    status_msg: Message,
    keep_file: bool = False,
) -> None:
    """Обёртка над _deliver_file: каждые 3 с обновляет статусное сообщение
    с анимированным спиннером и таймером, чтобы пользователь видел прогресс."""
    total_str = _human_size(result.file_size)
    name_str = _esc((result.file_path.stem)[:80])

    stop_event = asyncio.Event()
    start_ts = time.monotonic()

    async def _spin() -> None:
        frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        i = 0
        while not stop_event.is_set():
            elapsed = int(time.monotonic() - start_ts)
            m, s = divmod(elapsed, 60)
            t_str = f"{m}м {s:02d}с" if m else f"{s}с"
            try:
                await status_msg.edit_text(
                    f"📤 {frames[i % len(frames)]} Отправляю <b>{name_str}</b>\n"
                    f"📦 {total_str}  •  ⏱ {t_str}",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass
            # Обновляем индикатор «загружает документ» (действует ~5 с)
            try:
                await bot.send_chat_action(chat_id, ChatAction.UPLOAD_DOCUMENT)
            except TelegramError:
                pass
            i += 1
            await asyncio.sleep(3.0)

    spin_task = asyncio.create_task(_spin())
    try:
        return await _deliver_file(chat_id, result, bot, keep_file=keep_file)
    finally:
        stop_event.set()
        spin_task.cancel()
        try:
            await spin_task
        except (asyncio.CancelledError, Exception):
            pass


# ── Команды администратора ───────────────────────────────────────────────────────

@require_admin
async def cmd_pending(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    rows = await db.aio(db.get_pending_users)
    if not rows:
        await update.message.reply_text("✅ Заявок на доступ нет.")
        return

    # По сообщению на заявку — при большой очереди ограничиваем пачку,
    # иначе бот сам себя упирает в rate-limit Telegram
    shown = rows[:20]
    if len(rows) > len(shown):
        await update.message.reply_text(
            f"⏳ Заявок: {len(rows)}. Показываю первые {len(shown)}."
        )
    for row in shown:
        uname = f"@{_esc(row['username'])}" if row['username'] else "(нет username)"
        text = (
            f"👤 <b>{_esc(row['full_name'])}</b> {uname}\n"
            f"🆔 <code>{row['user_id']}</code>\n"
            f"📅 Заявка: {row['created_at'][:16]}"
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Одобрить", callback_data=f"approve:{row['user_id']}"),
            InlineKeyboardButton("🚫 Отклонить", callback_data=f"deny:{row['user_id']}"),
        ]])
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


def _user_list_lines(rows) -> list[str]:
    lines = []
    for r in rows:
        uname = f"@{_esc(r['username'])}" if r['username'] else _esc(r['full_name'])
        admin_tag = " 👑" if r['user_id'] in config.ADMIN_IDS else ""
        lines.append(f"• {uname} <code>{r['user_id']}</code>{admin_tag}")
    return lines


@require_admin
async def cmd_users(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    rows = await db.aio(db.list_users, True)
    if not rows:
        await update.message.reply_text("Нет одобренных пользователей.")
        return

    header = f"👥 <b>Одобренные пользователи ({len(rows)}):</b>\n"
    body, dropped = _join_within_limit(
        _user_list_lines(rows), _TG_SAFE_BUDGET - len(header)
    )
    text = header + body
    if dropped:
        text += f"\n…и ещё {dropped} (список обрезан по лимиту Telegram)"
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


@require_admin
async def cmd_approve(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _admin_user_action(update, ctx, "approve")


@require_admin
async def cmd_deny(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _admin_user_action(update, ctx, "deny")


@require_admin
async def cmd_ban(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _admin_user_action(update, ctx, "ban")


@require_admin
async def cmd_unban(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _admin_user_action(update, ctx, "unban")


async def _admin_user_action(update: Update, ctx: ContextTypes.DEFAULT_TYPE, action: str):
    args = ctx.args
    if not args:
        await update.message.reply_text(f"Использование: /{action} <user_id>")
        return

    try:
        target_id = int(args[0])
    except ValueError:
        await update.message.reply_text("Некорректный user ID.")
        return

    # Защита суперадминов: нельзя банить/отклонять/разбанивать суперадмина
    if action in ("ban", "deny", "unban") and target_id in config.ADMIN_IDS:
        await update.message.reply_text("🚫 Нельзя выполнить это действие над суперадминистратором.")
        return

    if action == "approve":
        row = db.get_user(target_id)
        if row and row["is_banned"]:
            await update.message.reply_text(
                f"🚫 Пользователь {target_id} заблокирован. Сначала разблокируйте: /unban {target_id}"
            )
            return
        ok = db.approve_user(target_id, update.effective_user.id)
        msg = f"✅ Пользователь {target_id} одобрен." if ok else "Пользователь не найден."
        if ok:
            try:
                await ctx.bot.send_message(target_id, "✅ Ваш доступ одобрен! Отправьте /start.")
            except TelegramError:
                pass
    elif action == "deny":
        db.ban_user(target_id)
        msg = f"🚫 Пользователь {target_id} отклонён."
    elif action == "ban":
        ok = db.ban_user(target_id)
        msg = f"🔨 Пользователь {target_id} заблокирован." if ok else "Пользователь не найден."
    elif action == "unban":
        ok = db.unban_user(target_id)
        msg = f"✅ Пользователь {target_id} разблокирован." if ok else "Пользователь не найден."
    else:
        msg = "Неизвестное действие."

    await update.message.reply_text(msg)


@require_admin
async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    stats = db.get_global_stats()
    disk = shutil.disk_usage(str(config.DOWNLOAD_DIR))
    text = (
        "📊 <b>Глобальная статистика</b>\n\n"
        f"👥 Пользователей: {stats['total_users']}\n"
        f"⏳ Ожидают: {stats['pending_requests']}\n"
        f"📥 Загрузок: {stats['total_downloads']}\n"
        f"💾 Отправлено: {_human_size(stats['total_size_bytes'])}\n\n"
        f"🖥 Диск: {_human_size(disk.free)} свободно / {_human_size(disk.total)}"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


# ── Обработчик ошибок ────────────────────────────────────────────────────────────

async def error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    logger.error("Exception: %s", ctx.error, exc_info=ctx.error)


# ── Утилиты ──────────────────────────────────────────────────────────────────────

def _esc(text: str) -> str:
    return _html.escape(str(text))


_LOGIN_REQUIRED_HINTS = (
    "login required",
    "login_required",
    "cookies",
    "rate-limit reached",
    "rate limit reached",
    "not available",
    "requested content is not available",
    "private",
    "sign in",
)


def _login_required_text(err: str) -> str | None:
    """Если ошибка связана с авторизацией/куками — возвращает понятное сообщение,
    иначе None. Используется для Instagram, TikTok, Twitter/X и т.п."""
    low = err.lower()
    if not any(h in low for h in _LOGIN_REQUIRED_HINTS):
        return None
    return (
        "🔒 <b>Требуется авторизация</b>\n\n"
        "Этот контент недоступен без входа в аккаунт (Instagram, TikTok, Twitter/X и т.п.).\n\n"
        "<b>Как исправить:</b>\n"
        "1. Экспортируйте cookies из браузера в формате Netscape (расширение <i>Get cookies.txt</i>)\n"
        "2. Сохраните файл на сервер (например <code>/data/cookies.txt</code>)\n"
        "3. Добавьте в <code>.env</code>:\n"
        "   <code>COOKIES_FILE=/data/cookies.txt</code>\n"
        "4. Перезапустите бот: <code>docker compose up -d --build ytdlp-bot</code>"
    )


# Сильные ссылки на фоновые задачи: event loop хранит только слабую ссылку,
# без своей ссылки задача может быть собрана GC до выполнения (см. docs create_task).
_bg_tasks: set = set()


def _spawn_bg(coro, name: str) -> None:
    """create_task + удержание сильной ссылки до завершения задачи."""
    task = asyncio.create_task(coro, name=name)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


def _schedule_delete(
    bot, chat_id: int, message_id: int, delay: int = 0, *, transient: bool = False
) -> None:
    """Планирует удаление сообщения бота.

    transient=True — служебное сообщение (ошибка, предупреждение, итог пачки):
    удаляется по TRANSIENT_DELETE_SECONDS независимо от AUTO_DELETE_SECONDS,
    потому что результата оно не несёт и в чате только мешает.
    """
    secs = delay or (
        config.TRANSIENT_DELETE_SECONDS if transient else config.AUTO_DELETE_SECONDS
    )
    if secs <= 0:
        return

    async def _do_delete():
        await asyncio.sleep(secs)
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramError:
            pass  # уже удалено или нет прав

    _spawn_bg(_do_delete(), name=f"auto_delete_{chat_id}_{message_id}")


# ── Реестр сообщений бота (для /clean) ───────────────────────────────────────────
#
# Telegram разрешает боту удалять свои сообщения 48 часов, но только по
# message_id — узнать «все свои сообщения в чате» через API нельзя. Поэтому
# ведём кольцевой буфер id в chat_data (переживает перезапуск только в памяти —
# после рестарта чистить будет нечего, и это нормально).
KEY_BOT_MESSAGES = "_bot_messages"
_MAX_TRACKED_MESSAGES = 300


def _track_msg(ctx, message) -> None:
    """Запоминает отправленное ботом сообщение, чтобы /clean мог его удалить."""
    if message is None or isinstance(message, bool):
        return
    try:
        chat_data = ctx.chat_data
    except AttributeError:
        return
    if chat_data is None:
        return
    ids = chat_data.setdefault(KEY_BOT_MESSAGES, [])
    ids.append(message.message_id)
    if len(ids) > _MAX_TRACKED_MESSAGES:
        del ids[:-_MAX_TRACKED_MESSAGES]


async def _send_transient(ctx, chat_id: int, text: str, **kwargs):
    """Отправляет служебное сообщение, которое само исчезнет через минуту."""
    msg = await ctx.bot.send_message(chat_id, text, **kwargs)
    _track_msg(ctx, msg)
    _schedule_delete(ctx.bot, chat_id, msg.message_id, transient=True)
    return msg


def _schedule_link_expiry_cleanup(ctx, chat_id: int, message_id: int, delay: int) -> None:
    """Удаляет сообщение со ссылкой, когда TTL файла истёк (ссылка уже мертва)."""
    if not config.DELETE_EXPIRED_LINK_MESSAGES or delay <= 0:
        return
    bot = ctx.bot

    async def _do_delete():
        await asyncio.sleep(delay)
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramError:
            pass

    _spawn_bg(_do_delete(), name=f"link_expiry_cleanup_{chat_id}_{message_id}")


def _human_size(n) -> str:
    if not n:
        return "0 Б"
    size = float(int(n))
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if size < 1024:
            if unit == "Б":
                return f"{int(size)} Б"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} ПБ"


def _fmt_num(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}М"
    if n >= 1_000:
        return f"{n / 1_000:.1f}К"
    return str(n)


# ── Периодическая очистка (asyncio, без APScheduler) ─────────────────────────────

async def _check_disk_alert(bot: Bot) -> bool:
    """Отправляет алерт администраторам если диск заполнен выше порога.

    Возвращает True если алерт был отправлен (для rate-limiting).
    """
    if not config.DISK_ALERT_THRESHOLD or not config.ADMIN_IDS:
        return False
    disk = shutil.disk_usage(str(config.DOWNLOAD_DIR))
    pct = disk.used / disk.total * 100
    if pct < config.DISK_ALERT_THRESHOLD:
        return False
    msg = (
        f"⚠️ <b>Диск заполнен на {pct:.0f}%</b>\n\n"
        f"Свободно: <b>{_human_size(disk.free)}</b> / {_human_size(disk.total)}\n"
        f"Порог алерта: {config.DISK_ALERT_THRESHOLD}%"
    )
    for admin_id in config.ADMIN_IDS:
        try:
            await bot.send_message(admin_id, msg, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
    return True


async def _cleanup_loop(bot: Bot) -> None:
    """Фоновый цикл: очистка каждый час. Запускается через post_init."""
    _last_disk_alert = 0.0
    while True:
        await asyncio.sleep(3600)
        try:
            await _cleanup_job()
        except Exception as e:
            logger.error("Ошибка очистки: %s", e)
        # Алерт о диске — не чаще 1 раза в 4 часа
        try:
            now = time.monotonic()
            if now - _last_disk_alert >= 14400:
                alerted = await _check_disk_alert(bot)
                if alerted:
                    _last_disk_alert = now
        except Exception as e:
            logger.error("Disk alert check failed: %s", e)


async def _post_init(application) -> None:
    application.bot_data["_download_sem"] = asyncio.Semaphore(config.MAX_CONCURRENT_DOWNLOADS)
    application.bot_data["_metadata_sem"] = asyncio.Semaphore(
        max(2, config.MAX_CONCURRENT_DOWNLOADS * 2)
    )

    # Файловый HTTP-сервер: запускается если задан любой внешний URL раздачи.
    runtime.refresh_tunnel()
    enable_http = bool(config.PUBLIC_BASE_URL or config.DIRECT_BASE_URL or config.RELAY_BASE_URLS or runtime.QUICK_TUNNEL)
    if enable_http:
        await fileserver.start(port=config.HTTP_PORT)
        urls = []
        if config.PUBLIC_BASE_URL:
            urls.append(f"публичный адрес: {config.PUBLIC_BASE_URL}")
        if config.DIRECT_BASE_URL:
            urls.append(f"прямой IP: {config.DIRECT_BASE_URL}")
        for relay_idx, relay_url in enumerate(config.RELAY_BASE_URLS, 1):
            urls.append(f"relay {relay_idx}: {relay_url}")
        logger.info(
            "Файловый сервер запущен: порт %d | %s",
            config.HTTP_PORT, " | ".join(urls),
        )
    else:
        fileserver._restore_registry()
        _spawn_bg(fileserver._cleanup_loop(), name='delivery_cleanup')
        logger.info("URL раздачи файлов не заданы — файловый сервер отключён")

    _spawn_bg(runtime.monitor(application, enable_http), name='runtime_health')
    if application.bot_data.get('_features'):
        _spawn_bg(application.bot_data['_features'].monitor(application), name='subscriptions')

    task = asyncio.create_task(_cleanup_loop(application.bot))
    application.bot_data["_cleanup_task"] = task

    # Устанавливаем список команд (видны при вводе "/" в Telegram)
    try:
        await application.bot.set_my_commands([
            BotCommand("start", "Главное меню"),
            BotCommand("menu", "Все команды"),
            BotCommand("history", "История загрузок"),
            BotCommand('settings', 'Мои настройки загрузки'),
            BotCommand('queue', 'Очередь, доставка и повтор'),
            BotCommand('retry', 'Повторить загрузку по номеру'),
            BotCommand('search', 'Поиск видео на YouTube'),
            BotCommand('subscribe', 'Подписаться на новые выпуски'),
            BotCommand('subscriptions', 'Управление подписками'),
            BotCommand("status", "Статус бота"),
            BotCommand("cancel", "Отменить загрузку"),
            BotCommand("clean", "Очистить чат от сообщений бота"),
            BotCommand("help", "Справка"),
        ])
    except Exception as e:
        logger.warning("set_my_commands failed: %s", e)


async def _post_shutdown(application) -> None:
    background = list(_bg_tasks)
    for pending in background:
        pending.cancel()
    if background:
        await asyncio.gather(*background, return_exceptions=True)
    task = application.bot_data.get("_cleanup_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    # Останавливаем файловый сервер
    await fileserver.stop()
    shutdown_executor()
    db.close_connection()


async def _cleanup_job() -> None:
    """Каждый час: удаляет файлы старше FILE_TTL и данные."""
    removed = 0
    # Используем TTL из конфига (минимум 2 часа, чтобы не удалять активные загрузки)
    ttl = max(config.FILE_TTL_SECONDS, 7200)
    cutoff_ts = time.time() - ttl

    if config.DOWNLOAD_DIR.exists():
        for item in config.DOWNLOAD_DIR.iterdir():
            # Не удаляем директорию fileserver — её TTL управляется модулем fileserver
            if item.name == "fileserver":
                continue
            # mtime каталога user_<id> НЕ обновляется при записи внутрь
            # user_<id>/pl_7/, поэтому по одному mtime активную многочасовую
            # загрузку не отличить от заброшенной — сверяемся с реестром.
            if _is_dir_in_use(item):
                continue
            try:
                if item.stat().st_mtime < cutoff_ts:
                    if item.is_dir():
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        item.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                pass
        # Удаляем пустые user_* директории
        for item in config.DOWNLOAD_DIR.iterdir():
            if item.name.startswith("user_") and item.is_dir():
                try:
                    item.rmdir()  # rmdir only succeeds if empty
                except OSError:
                    pass

    ttl_hours = max(1, ttl // 3600)
    old_sessions = await db.aio(db.cleanup_old_sessions, ttl_hours)
    old_history = await db.aio(db.cleanup_old_history, 30)

    if removed or old_sessions or old_history:
        logger.info(
            "Очистка: файлов/папок=%d, сессий=%d, истории=%d",
            removed, old_sessions, old_history,
        )


# ── Запуск ───────────────────────────────────────────────────────────────────────

def main():
    if not config.BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN не задан!")
    if not config.ADMIN_IDS:
        raise RuntimeError("ADMIN_IDS не задан! (через запятую Telegram user ID)")

    # Маскируем токен в логах — должно быть первым делом
    _mask = _TokenMaskFilter(config.BOT_TOKEN)
    _fmt = _TokenMaskFormatter(
        config.BOT_TOKEN,
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.root.addFilter(_mask)
    for _h in logging.root.handlers:
        _h.addFilter(_mask)
        _h.setFormatter(_fmt)
    # httpx (используется python-telegram-bot) логирует URL с токеном —
    # добавляем фильтр напрямую на его логгер и все дочерние
    for _name in ("httpx", "httpcore", "telegram"):
        _lg = logging.getLogger(_name)
        _lg.addFilter(_mask)
        for _h2 in _lg.handlers:
            _h2.addFilter(_mask)
            _h2.setFormatter(_fmt)

    db.init_db()
    config.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    # Сбрасываем зависшие загрузки (pending/downloading) от прошлого запуска
    stale = db.cleanup_stale_downloads()
    if stale:
        logger.info("Сброшено зависших загрузок: %d", stale)

    # Синхронизируем права администраторов с текущим ADMIN_IDS в .env
    # Если кто-то убран из ADMIN_IDS — теряет флаг is_admin в БД
    db.sync_admin_ids(config.ADMIN_IDS)

    # Авто-одобрение администраторов
    for admin_id in config.ADMIN_IDS:
        row = db.get_user(admin_id)
        if row is None:
            db.upsert_user(admin_id, "", "Admin")
        db.approve_user(admin_id, admin_id)
        # approve_user намеренно не трогает is_banned — для админов из .env
        # снимаем бан явно (ADMIN_IDS — источник истины при старте)
        db.unban_user(admin_id)
        db.set_admin(admin_id, True)

    from telegram.request import HTTPXRequest

    builder = (
        Application.builder()
        .application_class(ManagedApplication)
        .concurrent_updates(8)
        .token(config.BOT_TOKEN)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
    )

    # Локальный Bot API сервер снимает лимит 50 МБ → до 2 ГБ
    if config.LOCAL_API_SERVER:
        base_url = f"{config.LOCAL_API_SERVER}/bot"
        base_file_url = f"{config.LOCAL_API_SERVER}/file/bot"
        # local_mode=True: PTB передаёт пути к файлам вместо их содержимого
        builder = builder.base_url(base_url).base_file_url(base_file_url).local_mode(True)
        logger.info("Используется локальный Bot API сервер: %s", config.LOCAL_API_SERVER)

    # Большие таймауты: файлы до 1.6 ГБ могут загружаться долго
    read_timeout = 300.0   # 5 минут на чтение ответа при отправке большого файла
    write_timeout = 300.0   # 5 минут на запись (upload)

    if config.PROXY_URL and not config.LOCAL_API_SERVER:
        request = HTTPXRequest(
            proxy=config.PROXY_URL,
            connect_timeout=20.0,
            read_timeout=read_timeout,
            write_timeout=write_timeout,
        )
        builder = builder.request(request).get_updates_request(HTTPXRequest(
            proxy=config.PROXY_URL,
            connect_timeout=20.0,
            read_timeout=30.0,
        ))
    else:
        builder = builder.request(HTTPXRequest(
            connect_timeout=20.0,
            read_timeout=read_timeout,
            write_timeout=write_timeout,
        ))

    app = builder.build()
    import sys
    features.Features(sys.modules[__name__]).install(app)

    # Команды
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("clean", cmd_clean))

    # Команды администратора
    app.add_handler(CommandHandler("pending", cmd_pending))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("approve", cmd_approve))
    app.add_handler(CommandHandler("deny", cmd_deny))
    app.add_handler(CommandHandler("ban", cmd_ban))
    app.add_handler(CommandHandler("unban", cmd_unban))
    app.add_handler(CommandHandler("stats", cmd_stats))

    # URL-сообщения
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url))

    # .torrent-файлы (документы) — только если торренты включены
    if config.ALLOW_TORRENTS:
        app.add_handler(MessageHandler(
            filters.Document.FileExtension("torrent")
            | filters.Document.MimeType("application/x-bittorrent"),
            handle_document,
        ))

    # Inline-кнопки
    app.add_handler(CallbackQueryHandler(handle_callback))

    # Inline-режим (@botname <url>)
    app.add_handler(InlineQueryHandler(handle_inline_query))

    app.add_error_handler(error_handler)

    logger.info("Бот запускается… Администраторы: %s", config.ADMIN_IDS)

    if config.WEBHOOK_URL:
        logger.info("Webhook-режим: %s → порт %d", config.WEBHOOK_URL, config.WEBHOOK_PORT)
        # Используем безопасный путь вместо BOT_TOKEN — токен не попадёт в логи прокси
        import hashlib as _hashlib
        _webhook_path = _hashlib.sha256(config.BOT_TOKEN.encode()).hexdigest()[:24]
        app.run_webhook(
            listen="0.0.0.0",
            port=config.WEBHOOK_PORT,
            url_path=_webhook_path,
            webhook_url=f"{config.WEBHOOK_URL}/{_webhook_path}",
            secret_token=config.WEBHOOK_SECRET_TOKEN or None,
            drop_pending_updates=True,
        )
    else:
        app.run_polling(drop_pending_updates=True, bootstrap_retries=5)


if __name__ == "__main__":
    main()
