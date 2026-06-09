"""
email_loader.py — Модуль 1 пайплайна «Почтовик»
================================================
Читает письма из Яндекс.Почты через IMAP и возвращает
список объектов EmailMessage (dataclass).

Запуск в Google Colab:
    !pip install imap-tools python-dotenv
    # Загрузи .env через левую панель Files или заполни os.environ вручную

Архитектура: email_loader → email_parser → deduplicator → ...
"""

import os
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

# pip install imap-tools python-dotenv
from imap_tools import MailBox, AND, MailMessage

# ── Логгер ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("email_loader")


# ── Dataclass EmailMessage (контракт с email_parser) ─────────────────────────
@dataclass
class EmailMessage:
    """
    Единица данных, которую email_loader передаёт дальше по пайплайну.
    Соответствует модели EmailMessage из DATA_CONTRACTS.md.
    """
    uid: str                        # Уникальный ID письма на сервере IMAP
    message_id: str                 # Заголовок Message-ID (для дедупликации)
    subject: str                    # Тема письма (уже декодирована)
    from_address: str               # Отправитель: "Имя <email@domain.ru>"
    to_address: str                 # Получатель
    date: datetime                  # Дата получения
    body_text: str                  # Текст письма (plain text)
    body_html: str                  # HTML-версия (может быть пустой)
    attachments: list[dict]         # [{"filename": str, "size": int, "payload": bytes}]
    raw_headers: dict               # Все заголовки письма (для отладки)
    folder: str = "INBOX"           # Откуда взято письмо
    fetched_at: datetime = field(default_factory=datetime.utcnow)


# ── Конфигурация ──────────────────────────────────────────────────────────────
def _load_config() -> dict:
    """
    Читает настройки из переменных окружения.
    В Colab можно задать через:
        import os
        os.environ["YANDEX_EMAIL"] = "toai@gk-nx.ru"
        os.environ["YANDEX_APP_PASSWORD"] = "xxxx xxxx xxxx xxxx"
    """
    email = os.getenv("YANDEX_EMAIL")
    password = os.getenv("YANDEX_APP_PASSWORD")

    if not email or not password:
        raise EnvironmentError(
            "Не заданы YANDEX_EMAIL или YANDEX_APP_PASSWORD. "
            "Задай их через os.environ или загрузи .env файл."
        )

    return {
        "email": email,
        "password": password,
        "imap_host": "imap.yandex.ru",
        "folder": os.getenv("IMAP_FOLDER", "INBOX"),
        "fetch_limit": int(os.getenv("FETCH_LIMIT", "10")),
    }


# ── Преобразование MailMessage → EmailMessage ─────────────────────────────────
def _convert(msg: MailMessage, folder: str) -> EmailMessage:
    """Конвертирует объект imap_tools в наш dataclass."""
    attachments = [
        {
            "filename": att.filename,
            "size": len(att.payload),
            "payload": att.payload,   # bytes — передаём дальше в email_parser
        }
        for att in msg.attachments
    ]

    return EmailMessage(
        uid=str(msg.uid),
        message_id=msg.headers.get("message-id", [""])[0],
        subject=msg.subject or "(без темы)",
        from_address=msg.from_,
        to_address=", ".join(msg.to),
        date=msg.date or datetime.utcnow(),
        body_text=msg.text or "",
        body_html=msg.html or "",
        attachments=attachments,
        raw_headers=dict(msg.headers),
        folder=folder,
    )


# ── Основная функция ──────────────────────────────────────────────────────────
def load_emails(unseen_only: bool = True) -> list[EmailMessage]:
    """
    Подключается к Яндекс.Почте и возвращает список EmailMessage.

    Args:
        unseen_only: True  — только непрочитанные (режим продакшн)
                     False — все письма (режим отладки)

    Returns:
        Список объектов EmailMessage, готовых для email_parser.

    ⚠️  Письма НЕ помечаются как прочитанные здесь!
        Флаг \\Seen выставляется только после успешной записи в audit.db
        (двухфазный коммит — см. ARCHITECTURE_BASELINE_V0.1.md).
    """
    config = _load_config()
    folder = config["folder"]
    limit = config["fetch_limit"]
    criteria = AND(seen=False) if unseen_only else AND(all=True)

    log.info("Подключаемся к %s как %s ...", config["imap_host"], config["email"])

    messages: list[EmailMessage] = []

    try:
        # mark_seen=False — не трогаем флаг \Seen на сервере
        with MailBox(config["imap_host"]).login(
            config["email"], config["password"], initial_folder=folder
        ) as mb:
            log.info("Соединение установлено. Папка: %s", folder)

            fetched = mb.fetch(
                criteria,
                mark_seen=False,   # ⚠️ важно: не помечаем прочитанными
                bulk=True,         # загружаем пакетом — быстрее
                limit=limit if limit > 0 else None,
            )

            for raw_msg in fetched:
                try:
                    em = _convert(raw_msg, folder)
                    messages.append(em)
                    log.info(
                        "  ✓ uid=%-6s | от: %-30s | тема: %s",
                        em.uid,
                        em.from_address[:30],
                        em.subject[:60],
                    )
                except Exception as e:
                    log.warning("Не удалось обработать письмо uid=%s: %s", raw_msg.uid, e)

    except Exception as e:
        log.error("Ошибка IMAP-соединения: %s", e)
        raise

    log.info("Загружено писем: %d", len(messages))
    return messages


# ── Вспомогательная функция для Colab/отладки ─────────────────────────────────
def print_summary(messages: list[EmailMessage]) -> None:
    """Красиво печатает список писем — удобно для проверки в Colab."""
    if not messages:
        print("Писем не найдено.")
        return

    print(f"\n{'='*70}")
    print(f"  Загружено писем: {len(messages)}")
    print(f"{'='*70}")

    for i, msg in enumerate(messages, 1):
        att_info = f", вложений: {len(msg.attachments)}" if msg.attachments else ""
        print(f"\n[{i}] uid={msg.uid}")
        print(f"  От:    {msg.from_address}")
        print(f"  Кому:  {msg.to_address}")
        print(f"  Дата:  {msg.date.strftime('%d.%m.%Y %H:%M')}")
        print(f"  Тема:  {msg.subject}{att_info}")
        if msg.body_text:
            preview = msg.body_text[:200].replace("\n", " ")
            print(f"  Текст: {preview}...")

    print(f"\n{'='*70}\n")


# ── Детальный просмотр одного письма ─────────────────────────────────────────
def print_detail(msg: EmailMessage) -> None:
    """Печатает полное содержимое одного письма — для анализа перед парсером."""
    sep = "=" * 70
    print(f"\n{sep}")
    print(f"  ДЕТАЛЬНЫЙ ПРОСМОТР — uid={msg.uid}")
    print(sep)
    print(f"  От:      {msg.from_address}")
    print(f"  Кому:    {msg.to_address}")
    print(f"  Дата:    {msg.date.strftime('%d.%m.%Y %H:%M')}")
    print(f"  Тема:    {msg.subject}")
    print(f"  Message-ID: {msg.message_id}")

    # Вложения
    if msg.attachments:
        print(f"\n  📎 Вложения ({len(msg.attachments)}):")
        for i, att in enumerate(msg.attachments, 1):
            size_kb = att["size"] / 1024
            print(f"    [{i}] {att['filename']}  ({size_kb:.1f} KB)")
    else:
        print("\n  📎 Вложений нет")

    # Тело письма
    print(f"\n  📄 Текст письма:")
    if msg.body_text.strip():
        # Печатаем первые 1000 символов
        preview = msg.body_text.strip()[:1000]
        print(preview)
        if len(msg.body_text.strip()) > 1000:
            print(f"\n  ... (всего {len(msg.body_text)} символов, показано 1000)")
    else:
        print("  (текстовая часть пуста — возможно только HTML)")

    # HTML-версия (только если нет текста)
    if not msg.body_text.strip() and msg.body_html.strip():
        print(f"\n  🌐 HTML-версия (первые 500 символов):")
        import re
        clean = re.sub(r'<[^>]+>', ' ', msg.body_html)  # убираем теги
        clean = re.sub(r'\s+', ' ', clean).strip()[:500]
        print(clean)

    print(f"\n{sep}\n")


# ── Точка входа (для локального запуска) ──────────────────────────────────────
if __name__ == "__main__":
    # Локально: загружаем .env
    try:
        from dotenv import load_dotenv
        load_dotenv()
        log.info(".env загружен")
    except ImportError:
        log.warning("python-dotenv не установлен, используем системные переменные")

    emails = load_emails(unseen_only=False)
    print_summary(emails)

    # Детальный просмотр тендерных писем (uid 4–10)
    print("\n\n>>> ДЕТАЛЬНЫЙ ПРОСМОТР ТЕНДЕРНЫХ ПИСЕМ <<<")
    for msg in emails:
        if int(msg.uid) >= 4:  # пропускаем служебные
            print_detail(msg)