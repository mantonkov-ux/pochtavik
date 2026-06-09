"""
deduplicator.py — Модуль 4 пайплайна «Почтовик»
=================================================
Проверяет не обрабатывали ли мы письмо раньше.
Использует SQLite базу данных (файл processed.db).

Логика:
  - При первом запуске создаёт таблицу processed_emails
  - Для каждого письма проверяет message_id в базе
  - Если уже есть — помечает как дубликат, пропускаем
  - Если новое — пропускаем дальше по пайплайну
  - После успешной обработки (двухфазный коммит) — записываем в базу

Двухфазный коммит:
  1. Письмо обработано и записано в Bitrix24
  2. ТОЛЬКО ТОГДА вызываем mark_processed(message_id)
  ⚠️ Не помечаем как обработанное до успешной записи в Б24!

Архитектура: email_loader → email_parser → rules_classifier → [deduplicator] → ...
"""

import sqlite3
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from email_parser import ParsedEmail

log = logging.getLogger("deduplicator")

# Путь к базе данных — рядом со скриптами
DB_PATH = os.getenv("DEDUP_DB_PATH", "processed.db")


# ── Dataclass DuplicateSearch ─────────────────────────────────────────────────
@dataclass
class DuplicateSearch:
    """
    Результат проверки на дубликат.
    Соответствует модели DuplicateSearch из DATA_CONTRACTS.md.
    """
    uid: str
    message_id: str
    is_duplicate: bool
    first_seen_at: str      # когда впервые обработали (пусто если новое)
    parsed: ParsedEmail


# ── Инициализация БД ──────────────────────────────────────────────────────────

def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    """
    Создаёт/открывает SQLite базу и таблицу processed_emails.
    Возвращает соединение.
    """
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed_emails (
            message_id   TEXT PRIMARY KEY,
            uid          TEXT NOT NULL,
            subject      TEXT,
            sender_email TEXT,
            email_type   TEXT,
            processed_at TEXT NOT NULL,
            bitrix_deal_id TEXT DEFAULT NULL
        )
    """)
    conn.commit()
    log.info("БД инициализирована: %s", os.path.abspath(db_path))
    return conn


# ── Основные функции ──────────────────────────────────────────────────────────

def check_duplicate(parsed: ParsedEmail, conn: sqlite3.Connection) -> DuplicateSearch:
    """
    Проверяет есть ли письмо в базе по message_id.
    Возвращает DuplicateSearch с результатом.
    """
    if not parsed.message_id:
        # Нет message_id — не можем проверить, считаем новым
        log.warning("uid=%s: нет message_id — пропускаем проверку дубликата", parsed.uid)
        return DuplicateSearch(
            uid=parsed.uid,
            message_id="",
            is_duplicate=False,
            first_seen_at="",
            parsed=parsed,
        )

    row = conn.execute(
        "SELECT processed_at FROM processed_emails WHERE message_id = ?",
        (parsed.message_id,)
    ).fetchone()

    if row:
        log.info("  ⟳ uid=%-6s ДУБЛИКАТ — уже обработано %s", parsed.uid, row[0])
        return DuplicateSearch(
            uid=parsed.uid,
            message_id=parsed.message_id,
            is_duplicate=True,
            first_seen_at=row[0],
            parsed=parsed,
        )

    log.info("  ✓ uid=%-6s НОВОЕ письмо", parsed.uid)
    return DuplicateSearch(
        uid=parsed.uid,
        message_id=parsed.message_id,
        is_duplicate=False,
        first_seen_at="",
        parsed=parsed,
    )


def mark_processed(
    parsed: ParsedEmail,
    email_type: str,
    conn: sqlite3.Connection,
    bitrix_deal_id: str = None,
) -> bool:
    """
    Помечает письмо как обработанное в БД.

    ⚠️ ВЫЗЫВАТЬ ТОЛЬКО после успешной записи в Bitrix24!
    Это второй шаг двухфазного коммита.

    Возвращает True если успешно записано.
    """
    if not parsed.message_id:
        log.warning("uid=%s: нет message_id — не можем записать в БД", parsed.uid)
        return False

    try:
        conn.execute(
            """INSERT OR IGNORE INTO processed_emails
               (message_id, uid, subject, sender_email, email_type, processed_at, bitrix_deal_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                parsed.message_id,
                parsed.uid,
                parsed.original_subject[:200],
                parsed.original_sender_email,
                email_type,
                datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                bitrix_deal_id,
            )
        )
        conn.commit()
        log.info("  ✓ uid=%s записан в БД как обработанный", parsed.uid)
        return True
    except Exception as e:
        log.error("Ошибка записи в БД uid=%s: %s", parsed.uid, e)
        return False


def check_duplicates(parsed_list: list, conn: sqlite3.Connection) -> list:
    """Проверяет список писем на дубликаты. Возвращает список DuplicateSearch."""
    results = []
    new_count = 0
    dup_count = 0

    for parsed in parsed_list:
        result = check_duplicate(parsed, conn)
        if result.is_duplicate:
            dup_count += 1
        else:
            new_count += 1
        results.append(result)

    log.info("Проверка дубликатов: новых=%d, дубликатов=%d", new_count, dup_count)
    return results


def get_stats(conn: sqlite3.Connection) -> dict:
    """Возвращает статистику по обработанным письмам."""
    total = conn.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
    by_type = conn.execute(
        "SELECT email_type, COUNT(*) FROM processed_emails GROUP BY email_type"
    ).fetchall()
    return {"total": total, "by_type": dict(by_type)}


# ── Вывод для отладки ─────────────────────────────────────────────────────────

def print_dedup_results(results: list) -> None:
    sep = "=" * 70
    print(f"\n{sep}")
    print(f"  РЕЗУЛЬТАТЫ ДЕДУПЛИКАЦИИ")
    print(f"{sep}")
    print(f"  {'uid':<8} {'статус':<15} {'first_seen':<22} {'message_id'}")
    print(f"  {'-'*7} {'-'*14} {'-'*21} {'-'*30}")

    for r in results:
        status = "ДУБЛИКАТ" if r.is_duplicate else "НОВОЕ"
        mid = r.message_id[:35] if r.message_id else "(нет)"
        print(f"  {r.uid:<8} {status:<15} {r.first_seen_at or '':<22} {mid}")

    new_count = sum(1 for r in results if not r.is_duplicate)
    dup_count = sum(1 for r in results if r.is_duplicate)
    print(f"\n  Итого: новых={new_count}, дубликатов={dup_count}")
    print(f"{sep}\n")


# ── Точка входа ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    try:
        from dotenv import load_dotenv
        load_dotenv(override=True)
    except ImportError:
        pass

    import logging
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    from email_loader import load_emails
    from email_parser import parse_emails
    from rules_classifier import classify_emails

    print("\n>>> ШАГ 1-3: Загрузка → Парсинг → Классификация <<<")
    emails = load_emails(unseen_only=False)
    parsed = parse_emails(emails)
    classified = classify_emails(parsed)

    print("\n>>> ШАГ 4: Дедупликация <<<")
    conn = init_db()
    parsed_list = [r.parsed for r in classified]
    results = check_duplicates(parsed_list, conn)
    print_dedup_results(results)

    # Демо: помечаем первые 3 новых письма как обработанные
    print(">>> ДЕМО: помечаем uid=4,5,6 как обработанные <<<")
    for r in results:
        if not r.is_duplicate and int(r.uid) in [4, 5, 6]:
            email_type = next(
                (c.email_type.value for c in classified if c.uid == r.uid), "UNKNOWN"
            )
            mark_processed(r.parsed, email_type, conn, bitrix_deal_id=f"DEMO-{r.uid}")

    print("\n>>> ВТОРОЙ ЗАПУСК — uid=4,5,6 теперь дубликаты <<<")
    results2 = check_duplicates(parsed_list, conn)
    print_dedup_results(results2)

    # Статистика
    stats = get_stats(conn)
    print(f"  Статистика БД: всего={stats['total']}, по типам={stats['by_type']}")

    conn.close()

    # Удаляем демо-базу
    if os.path.exists("processed.db"):
        os.remove("processed.db")
        print("\n  (демо-база удалена)")