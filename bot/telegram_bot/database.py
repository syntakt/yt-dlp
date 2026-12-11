import asyncio
import json
import os
import sqlite3
import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from config import DB_PATH, MAX_HISTORY_PER_USER
from safe_urls import canonical_url

logger = logging.getLogger(__name__)


def _harden_db_permissions() -> None:
    """Keep SQLite files private to the bot process owner."""
    try:
        DB_PATH.parent.chmod(0o700)
    except OSError as e:
        logger.warning("Could not chmod DB directory %s: %s", DB_PATH.parent, e)
    for path in (DB_PATH, DB_PATH.with_name(DB_PATH.name + "-wal"), DB_PATH.with_name(DB_PATH.name + "-shm")):
        if path.exists():
            try:
                path.chmod(0o600)
            except OSError as e:
                logger.warning("Could not chmod DB file %s: %s", path, e)


# Одно долгоживущее соединение вместо connect/close на каждый запрос.
#
# Прежняя схема на каждый вызов делала mkdir + chmod каталога + chmod трёх
# файлов БД + connect + PRAGMA + close + снова четыре chmod. При этом
# is_authorized()/is_super_admin()/upsert_user() дёргаются на КАЖДОЕ сообщение
# и каждый callback, и всё это синхронно в event loop.
#
# check_same_thread=False + _db_lock: соединение переиспользуется из потоков
# asyncio.to_thread (см. aio()), запросы сериализуются блокировкой.
_conn: Optional[sqlite3.Connection] = None
_conn_path: Optional[str] = None
_db_lock = threading.RLock()


def _connect() -> sqlite3.Connection:
    global _conn, _conn_path
    if _conn is not None and _conn_path == str(DB_PATH):
        return _conn
    if _conn is not None:
        # DB_PATH изменился (тесты подменяют его на временный файл)
        try:
            _conn.close()
        except sqlite3.Error:
            pass
        _conn = None
        _invalidate_auth_cache()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    _harden_db_permissions()
    old_umask = os.umask(0o077)
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=10, check_same_thread=False)
    finally:
        os.umask(old_umask)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    # WAL: читатели не блокируют писателей при параллельных загрузках
    conn.execute("PRAGMA journal_mode = WAL")
    _conn = conn
    _conn_path = str(DB_PATH)
    _harden_db_permissions()
    return conn


@contextmanager
def get_connection():
    """Контекстный менеджер: отдаёт общее соединение, коммитит/откатывает."""
    with _db_lock:
        conn = _connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def close_connection() -> None:
    """Закрывает общее соединение (при остановке бота и в тестах)."""
    global _conn, _conn_path
    with _db_lock:
        if _conn is not None:
            try:
                _conn.close()
            except sqlite3.Error:
                pass
            _conn = None
            _conn_path = None
    _invalidate_auth_cache()


async def aio(func, *args, **kwargs):
    """Выполняет синхронный запрос к БД в отдельном потоке.

    Нужна для тяжёлых запросов (сканирование таблиц в /status, /users, очистка),
    чтобы они не блокировали event loop. Лёгкие точечные запросы по индексу
    остаются синхронными — с постоянным соединением они занимают микросекунды.
    """
    return await asyncio.to_thread(func, *args, **kwargs)


# ── Кэш авторизации ───────────────────────────────────────────────────────────
#
# is_authorized()/is_super_admin() вызываются по нескольку раз на каждый апдейт.
# Кэш живёт секунды и СБРАСЫВАЕТСЯ при любом изменении прав (approve/ban/unban/
# set_admin), поэтому бан вступает в силу мгновенно, а не через TTL.
_AUTH_CACHE_TTL = 5.0
_auth_cache: dict[int, tuple[float, bool, bool]] = {}  # uid → (ts, approved, banned)


def _invalidate_auth_cache(user_id: Optional[int] = None) -> None:
    with _db_lock:
        if user_id is None:
            _auth_cache.clear()
        else:
            _auth_cache.pop(user_id, None)


def _auth_flags(user_id: int) -> tuple[bool, bool]:
    """Возвращает (is_approved, is_banned) с коротким кэшем."""
    with get_connection() as conn:
        now = time.monotonic()
        cached = _auth_cache.get(user_id)
        if cached and now - cached[0] < _AUTH_CACHE_TTL:
            return cached[1], cached[2]
        row = conn.execute(
            "SELECT is_approved, is_banned FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        approved = bool(row["is_approved"]) if row else False
        banned = bool(row["is_banned"]) if row else False
        if len(_auth_cache) > 10_000:
            _auth_cache.clear()
        _auth_cache[user_id] = (now, approved, banned)
        return approved, banned


def init_db() -> None:
    _invalidate_auth_cache()
    with get_connection() as conn:
        # journal_mode=WAL и busy_timeout выставляются в _connect()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id     INTEGER PRIMARY KEY,
                username    TEXT,
                full_name   TEXT,
                is_approved INTEGER NOT NULL DEFAULT 0,
                is_banned   INTEGER NOT NULL DEFAULT 0,
                is_admin    INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT NOT NULL,
                approved_at TEXT,
                approved_by INTEGER,
                notes       TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS download_history (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                url         TEXT NOT NULL,
                title       TEXT,
                format_id   TEXT,
                quality     TEXT,
                file_size   INTEGER,
                status      TEXT NOT NULL DEFAULT 'pending',
                error       TEXT,
                created_at  TEXT NOT NULL,
                finished_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS stats (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

        conn.execute("CREATE INDEX IF NOT EXISTS idx_history_user ON download_history(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_history_status ON download_history(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_history_created ON download_history(created_at)")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                chat_id         INTEGER NOT NULL,
                message_id      INTEGER NOT NULL,
                user_id         INTEGER NOT NULL DEFAULT 0,
                url             TEXT NOT NULL,
                video_info_json TEXT NOT NULL,
                created_at      TEXT,
                PRIMARY KEY (chat_id, message_id)
            )
        """)

        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_created ON sessions(created_at)")
        # Миграция: добавляем user_id в sessions если его нет (существующие БД)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()]
        if "user_id" not in cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS deliveries (
                token_key TEXT PRIMARY KEY,
                path TEXT NOT NULL,
                expires_at REAL NOT NULL,
                download_id INTEGER,
                context TEXT NOT NULL DEFAULT '{}',
                attempts INTEGER NOT NULL DEFAULT 0,
                bytes_sent INTEGER NOT NULL DEFAULT 0,
                completed INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_deliveries_download ON deliveries(download_id)")
        delivery_cols = {row[1] for row in conn.execute('PRAGMA table_info(deliveries)')}
        if 'ranges' not in delivery_cols:
            conn.execute("ALTER TABLE deliveries ADD COLUMN ranges TEXT NOT NULL DEFAULT '[]'")
        if 'delete_on_revoke' not in delivery_cols:
            # NULL is an active delivery. An explicit boolean records whether
            # to finish deleting or preserve the payload after revocation.
            conn.execute("ALTER TABLE deliveries ADD COLUMN delete_on_revoke INTEGER")
        from feature_store import init as init_features
        init_features(conn)
        if not conn.execute("SELECT 1 FROM stats WHERE key='public_urls_v2'").fetchone():
            for row in conn.execute('SELECT id,url FROM download_history').fetchall():
                conn.execute('UPDATE download_history SET url=? WHERE id=?',
                             (canonical_url(row['url']) or '<private-source>', row['id']))
            for row in conn.execute('SELECT chat_id,message_id,url,video_info_json FROM sessions').fetchall():
                public_url = canonical_url(row['url'])
                try:
                    value = json.loads(row['video_info_json'])
                    for key in ('url', 'webpage_url', 'thumbnail'):
                        value[key] = canonical_url(value.get(key, '')) or ''
                    for entry in value.get('playlist_entries', []):
                        entry['url'] = canonical_url(entry.get('url', '')) or ''
                except (ValueError, TypeError, AttributeError):
                    public_url = None
                if public_url:
                    conn.execute('UPDATE sessions SET url=?,video_info_json=? WHERE chat_id=? AND message_id=?',
                                 (public_url, json.dumps(value), row['chat_id'], row['message_id']))
                else:
                    conn.execute('DELETE FROM sessions WHERE chat_id=? AND message_id=?', (row['chat_id'], row['message_id']))
            conn.execute("INSERT INTO stats VALUES ('public_urls_v2','1')")
        # Миграция: request_notified_at — троттлинг уведомлений админам о заявке
        user_cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "request_notified_at" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN request_notified_at TEXT")
    logger.info("Database initialized at %s", DB_PATH)


# ── User management ────────────────────────────────────────────────────────────

def get_user(user_id: int) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()


def upsert_user(user_id: int, username: str, full_name: str) -> None:
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO users (user_id, username, full_name, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username  = excluded.username,
                full_name = excluded.full_name
        """, (user_id, username or "", full_name or "", datetime.now(timezone.utc).isoformat()))


def approve_user(user_id: int, approved_by: int) -> bool:
    """Одобряет пользователя. Бан НЕ снимает: снятие бана — только явный
    unban_user()/(/unban). Иначе устаревшая кнопка «Одобрить» в старом
    сообщении заявки тихо разбанивала бы пользователя, забаненного позже."""
    with get_connection() as conn:
        cur = conn.execute("""
            UPDATE users
               SET is_approved = 1,
                   approved_at = ?,
                   approved_by = ?
             WHERE user_id = ?
        """, (datetime.now(timezone.utc).isoformat(), approved_by, user_id))
        _invalidate_auth_cache(user_id)
        return cur.rowcount > 0


def ban_user(user_id: int) -> bool:
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE users SET is_banned = 1 WHERE user_id = ?", (user_id,)
        )
        _invalidate_auth_cache(user_id)
        return cur.rowcount > 0


def unban_user(user_id: int) -> bool:
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE users SET is_banned = 0 WHERE user_id = ?", (user_id,)
        )
        _invalidate_auth_cache(user_id)
        return cur.rowcount > 0


def set_admin(user_id: int, is_admin: bool) -> bool:
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE users SET is_admin = ? WHERE user_id = ?",
            (1 if is_admin else 0, user_id)
        )
        _invalidate_auth_cache(user_id)
        return cur.rowcount > 0


def list_users(approved: Optional[bool] = None, banned: bool = False) -> list:
    with get_connection() as conn:
        if approved is None:
            return conn.execute(
                "SELECT * FROM users WHERE is_banned = ? ORDER BY created_at DESC",
                (1 if banned else 0,)
            ).fetchall()
        return conn.execute(
            "SELECT * FROM users WHERE is_approved = ? AND is_banned = ? ORDER BY created_at DESC",
            (1 if approved else 0, 1 if banned else 0)
        ).fetchall()


def is_authorized(user_id: int) -> bool:
    approved, banned = _auth_flags(user_id)
    return approved and not banned


def is_super_admin(user_id: int) -> bool:
    """Суперадмин — из ADMIN_IDS в .env и не забанен."""
    from config import ADMIN_IDS
    if user_id not in ADMIN_IDS:
        return False
    _approved, banned = _auth_flags(user_id)
    return not banned


def mark_access_request_notified(user_id: int, cooldown_hours: int = 24) -> bool:
    """True если админам нужно отправить уведомление о заявке (и помечает отправку).

    Атомарно: UPDATE проходит только если с прошлого уведомления прошло больше
    cooldown_hours (или его не было). Повторные /start неодобренного пользователя
    не флудят администраторам."""
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=cooldown_hours)).isoformat()
    with get_connection() as conn:
        cur = conn.execute("""
            UPDATE users
               SET request_notified_at = ?
             WHERE user_id = ?
               AND (request_notified_at IS NULL OR request_notified_at < ?)
        """, (now.isoformat(), user_id, cutoff))
        return cur.rowcount > 0


# ── Download history ───────────────────────────────────────────────────────────

def add_download(user_id: int, url: str) -> int:
    with get_connection() as conn:
        cur = conn.execute("""
            INSERT INTO download_history (user_id, url, status, created_at)
            VALUES (?, ?, 'pending', ?)
        """, (user_id, url, datetime.now(timezone.utc).isoformat()))
        dl_id = cur.lastrowid
        # Удаляем старые записи сверх лимита на пользователя
        if MAX_HISTORY_PER_USER > 0:
            conn.execute("""
                DELETE FROM download_history
                 WHERE user_id = ?
                   AND status IN ('done', 'error', 'cancelled', 'partial')
                   AND id NOT IN (SELECT download_id FROM deliveries WHERE download_id IS NOT NULL)
                   AND id NOT IN (
                       SELECT id FROM download_history
                        WHERE user_id = ?
                        ORDER BY created_at DESC
                        LIMIT ?
                   )
            """, (user_id, user_id, MAX_HISTORY_PER_USER))
        return dl_id


def update_download(
    download_id: int,
    *,
    title: str = None,
    format_id: str = None,
    quality: str = None,
    file_size: int = None,
    status: str = None,
    error: str = None,
) -> None:
    fields, values = [], []
    for col, val in [
        ("title", title), ("format_id", format_id), ("quality", quality),
        ("file_size", file_size), ("status", status), ("error", error),
    ]:
        if val is not None:
            fields.append(f"{col} = ?")
            values.append(val)
    if status in ("done", "error", "cancelled", "partial"):
        fields.append("finished_at = ?")
        values.append(datetime.now(timezone.utc).isoformat())
    elif status:
        fields.append("finished_at = NULL")
    if not fields:
        return
    values.append(download_id)
    with get_connection() as conn:
        conn.execute(
            f"UPDATE download_history SET {', '.join(fields)} WHERE id = ?",
            values
        )


def get_user_history(user_id: int, limit: int = 10) -> list:
    with get_connection() as conn:
        return conn.execute("""
            SELECT * FROM download_history
             WHERE user_id = ?
             ORDER BY created_at DESC
             LIMIT ?
        """, (user_id, limit)).fetchall()


def save_delivery(token_key, path, expires_at, download_id, *, attempts=0, bytes_sent=0, completed=False, ranges=()):
    with get_connection() as conn:
        conn.execute("""INSERT INTO deliveries
            (token_key, path, expires_at, download_id, attempts, bytes_sent, completed, ranges)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(token_key) DO UPDATE SET attempts=excluded.attempts,
                bytes_sent=excluded.bytes_sent, completed=excluded.completed, ranges=excluded.ranges
                WHERE deliveries.delete_on_revoke IS NULL""",
                     (token_key, str(path), expires_at, download_id, attempts, bytes_sent, int(completed), json.dumps(ranges)))


def set_delivery_context(token_key, context):
    with get_connection() as conn:
        conn.execute('UPDATE deliveries SET context=? WHERE token_key=?', (context, token_key))


def list_deliveries(*, include_revoked=False):
    with get_connection() as conn:
        rows = conn.execute('SELECT * FROM deliveries WHERE delete_on_revoke IS NULL OR ?', (include_revoked,))
        return {row['token_key']: dict(row) for row in rows}


def deliveries_to_clean(now):
    with get_connection() as conn:
        return conn.execute('''SELECT token_key, path, delete_on_revoke FROM deliveries
                               WHERE expires_at<=? OR delete_on_revoke=1''',
                            (now,)).fetchall()


def get_delivery(download_id, user_id):
    with get_connection() as conn:
        row = conn.execute('''SELECT d.*, h.title FROM deliveries d
            JOIN download_history h ON h.id=d.download_id
            WHERE d.download_id=? AND h.user_id=? ORDER BY d.completed, d.token_key LIMIT 1''',
                           (download_id, user_id)).fetchone()
        return dict(row) if row else None


def delete_delivery(token_key):
    with get_connection() as conn:
        conn.execute('DELETE FROM deliveries WHERE token_key=?', (token_key,))


def revoke_delivery(token_key, *, delete_file, error=None):
    """Detach the job and persist the revocation before touching the payload."""
    with get_connection() as conn:
        if error:
            conn.execute("""UPDATE download_history SET status='error', error=?, finished_at=?
                            WHERE id=(SELECT download_id FROM deliveries
                                      WHERE token_key=? AND completed=0 AND delete_on_revoke IS NULL)
                              AND status NOT IN ('done','error','cancelled','partial')""",
                         (error, datetime.now(timezone.utc).isoformat(), token_key))
        conn.execute("""UPDATE deliveries SET download_id=NULL, context='{}', delete_on_revoke=?
                        WHERE token_key=? AND delete_on_revoke IS NULL""", (int(delete_file), token_key))


def all_delivered(download_id):
    with get_connection() as conn:
        return conn.execute('SELECT count(*) FROM deliveries WHERE download_id=? AND completed=0',
                            (download_id,)).fetchone()[0] == 0


# ── Sessions (persistent quality-selection state) ──────────────────────────────

def save_session(chat_id: int, message_id: int, url: str, video_info_json: str, user_id: int = 0) -> None:
    with get_connection() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO sessions (chat_id, message_id, user_id, url, video_info_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (chat_id, message_id, user_id, url, video_info_json, datetime.now(timezone.utc).isoformat()))


def get_session(chat_id: int, message_id: int, user_id: int) -> Optional[dict]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT url, video_info_json FROM sessions WHERE chat_id=? AND message_id=? AND user_id=?",
            (chat_id, message_id, user_id)
        ).fetchone()
        return dict(row) if row else None


def delete_session(chat_id: int, message_id: int, user_id: Optional[int] = None) -> None:
    """Удаляет сессию. user_id задан → удаляется только сессия этого владельца
    (в групповом чате чужая «Отмена» не должна стирать чужую сессию)."""
    with get_connection() as conn:
        if user_id is None:
            conn.execute(
                "DELETE FROM sessions WHERE chat_id=? AND message_id=?",
                (chat_id, message_id)
            )
        else:
            conn.execute(
                "DELETE FROM sessions WHERE chat_id=? AND message_id=? AND user_id=?",
                (chat_id, message_id, user_id)
            )


# ── Cleanup ────────────────────────────────────────────────────────────────────

def cleanup_stale_downloads() -> int:
    """Сбрасывает зависшие загрузки (pending/downloading) в error при старте бота."""
    with get_connection() as conn:
        cur = conn.execute("""
            UPDATE download_history
               SET status = 'error',
                   error = 'Прервано при перезапуске бота',
                   finished_at = ?
             WHERE status IN ('pending', 'queued', 'downloading', 'processing')
        """, (datetime.now(timezone.utc).isoformat(),))
        return cur.rowcount


def cleanup_old_sessions(max_age_hours: int = 24) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM sessions WHERE created_at < ?", (cutoff,))
        return cur.rowcount


def cleanup_old_history(max_age_days: int = 30) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM download_history WHERE created_at < ? "
                           "AND status IN ('done','error','cancelled','partial') "
                           "AND id NOT IN (SELECT download_id FROM deliveries WHERE download_id IS NOT NULL)", (cutoff,))
        return cur.rowcount


def clear_user_history(user_id: int) -> int:
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM download_history WHERE user_id = ? "
                           "AND status IN ('done','error','cancelled','partial') "
                           "AND id NOT IN (SELECT download_id FROM deliveries WHERE download_id IS NOT NULL)", (user_id,))
        return cur.rowcount


def get_global_stats() -> dict:
    with get_connection() as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users WHERE is_approved=1").fetchone()[0]
        total_downloads = conn.execute(
            "SELECT COUNT(*) FROM download_history WHERE status='done'"
        ).fetchone()[0]
        total_size = conn.execute(
            "SELECT COALESCE(SUM(file_size),0) FROM download_history WHERE status='done'"
        ).fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM users WHERE is_approved=0 AND is_banned=0"
        ).fetchone()[0]
        return {
            "total_users": total_users,
            "total_downloads": total_downloads,
            "total_size_bytes": total_size,
            "pending_requests": pending,
        }


def get_pending_users() -> list:
    """Возвращает список пользователей, ожидающих одобрения."""
    with get_connection() as conn:
        return conn.execute(
            "SELECT user_id, username, full_name, created_at FROM users "
            "WHERE is_approved=0 AND is_banned=0 ORDER BY created_at"
        ).fetchall()


def get_all_users_detailed() -> list[dict]:
    """Возвращает подробную информацию о всех пользователях с их статистикой загрузок."""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT u.user_id, u.username, u.full_name,
                   u.is_approved, u.is_banned, u.is_admin,
                   u.created_at, u.approved_at, u.approved_by,
                   COALESCE(d.downloads, 0) AS downloads,
                   COALESCE(d.total_bytes, 0) AS total_bytes,
                   d.last_download_at
              FROM users u
              LEFT JOIN (
                  SELECT user_id,
                         COUNT(*) AS downloads,
                         SUM(file_size) AS total_bytes,
                         MAX(created_at) AS last_download_at
                    FROM download_history
                   WHERE status = 'done'
                   GROUP BY user_id
              ) d ON u.user_id = d.user_id
             ORDER BY u.created_at DESC
        """).fetchall()
        return [dict(r) for r in rows]


def get_user_stats(user_id: int) -> dict:
    """Возвращает статистику по конкретному пользователю."""
    with get_connection() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM download_history WHERE user_id=? AND status='done'",
            (user_id,)
        ).fetchone()[0]
        size = conn.execute(
            "SELECT COALESCE(SUM(file_size), 0) FROM download_history WHERE user_id=? AND status='done'",
            (user_id,)
        ).fetchone()[0]
        return {"downloads": total, "total_bytes": size}


def sync_admin_ids(admin_ids: list) -> None:
    """Синхронизирует is_admin в БД с ADMIN_IDS из конфига.

    Снимает только флаг is_admin (не is_approved) у пользователей, которых нет
    в ADMIN_IDS. Ранее одобренный пользователь сохраняет доступ как обычный юзер.
    """
    with get_connection() as conn:
        if admin_ids:
            placeholders = ",".join("?" * len(admin_ids))
            conn.execute(
                f"UPDATE users SET is_admin = 0 "
                f"WHERE is_admin = 1 AND user_id NOT IN ({placeholders})",
                admin_ids,
            )
        else:
            conn.execute("UPDATE users SET is_admin = 0 WHERE is_admin = 1")
