"""
email_parser.py — Модуль 2 пайплайна «Почтовик»
================================================
Принимает список EmailMessage от email_loader,
извлекает структурированные поля из Fwd-писем.

Что делает:
  1. Вырезает оригинальное письмо из Fwd-обёртки
  2. Извлекает: заказчик, email, имя контакта, тему, текст запроса
  3. Фильтрует вложения — только документы (pdf/docx/xls/xlsx), без картинок
  4. Читает текст из PDF-вложений (pdfplumber), помечает сканы needs_ocr=True
  5. Возвращает список объектов ParsedEmail

Архитектура: email_loader → [email_parser] → deduplicator → ...
"""

import re
import io
import logging
from dataclasses import dataclass, field
from typing import Optional

from email_loader import EmailMessage, load_emails, print_summary

# pdfplumber — читаем текстовые PDF (pip install pdfplumber)
try:
    import pdfplumber
    PDFPLUMBER_AVAILABLE = True
except ImportError:
    PDFPLUMBER_AVAILABLE = False

log = logging.getLogger("email_parser")

DOCUMENT_EXTENSIONS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".zip", ".rar"}

FWD_MARKERS = [
    "Пересылаемое сообщение",
    "Forwarded message",
    "-------- Original",
    "---------- Forwarded",
    "From:",
]


@dataclass
class ParsedEmail:
    uid: str
    message_id: str
    received_at: str
    original_subject: str
    original_sender_email: str
    original_sender_name: str
    original_sender_company: str
    original_body: str
    wrapper_body: str
    # documents: список словарей с ключами filename, size, payload, text, needs_ocr
    documents: list
    images_count: int = 0
    is_forward: bool = True
    parse_errors: list = field(default_factory=list)


# ── Вспомогательные функции ───────────────────────────────────────────────────

def _strip_html(html: str) -> str:
    text = re.sub(r'<br\s*/?>', '\n', html, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'&nbsp;', ' ', text)
    text = re.sub(r'&amp;', '&', text)
    text = re.sub(r'&lt;', '<', text)
    text = re.sub(r'&gt;', '>', text)
    text = re.sub(r'\r\n', '\n', text)
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def _get_body(msg: EmailMessage) -> str:
    if msg.body_text and len(msg.body_text.strip()) > 50:
        return msg.body_text.strip()
    if msg.body_html:
        return _strip_html(msg.body_html)
    return ""


def _split_fwd(body: str) -> tuple:
    for marker in FWD_MARKERS:
        pattern = rf'[-\u2013\u2014]*\s*{re.escape(marker)}.*'
        match = re.search(pattern, body, flags=re.IGNORECASE | re.DOTALL)
        if match:
            wrapper = body[:match.start()].strip()
            original = body[match.start():].strip()
            return wrapper, original
    return "", body


def _clean_email(raw: str) -> str:
    return re.sub(r'[():<>\s]', '', raw)


def _extract_sender(original_text: str) -> tuple:
    email_addr = ""
    name = ""
    company = ""

    pattern1 = re.search(
        r'((?:[А-ЯЁA-Z][а-яёa-zA-Z]+(?:\s+[А-ЯЁA-Z]?[а-яёa-zA-Z]+){1,3}))'
        r'\s*\(\s*([^@\s]+@[^@\s]+\.[^)\s]+)\s*\)',
        original_text
    )
    if pattern1:
        candidate_name = pattern1.group(1).strip()
        candidate_email = _clean_email(pattern1.group(2))
        if "@" not in candidate_name:
            name = candidate_name
        email_addr = candidate_email

    if not email_addr:
        pattern2 = re.search(
            r'[Ff]rom:\s*(.+?)\s*<([^@\s]+@[^@\s]+\.[^>\s]+)>',
            original_text
        )
        if pattern2:
            name = pattern2.group(1).strip()
            email_addr = _clean_email(pattern2.group(2))

    if not email_addr:
        pattern3 = re.search(r'[\(\s<]([^@\s]+@[^@\s]+\.[^@\s,;>)\s]+)', original_text)
        if pattern3:
            email_addr = _clean_email(pattern3.group(1))

    if email_addr and "@" in email_addr:
        company = email_addr.split("@")[1]

    return email_addr, name, company


def _extract_original_subject(subject: str) -> str:
    cleaned = re.sub(r'^(Fwd?:|Re:|Fw:)\s*', '', subject, flags=re.IGNORECASE).strip()
    return cleaned or subject


def _extract_pdf_text(pdf_bytes: bytes) -> tuple:
    """
    Извлекает текст из PDF байтов.
    Возвращает (text, needs_ocr).
    needs_ocr=True если PDF является сканом (текст не найден).
    """
    if not PDFPLUMBER_AVAILABLE:
        return "", False

    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            pages_text = []
            for page in pdf.pages[:5]:  # максимум 5 страниц
                text = page.extract_text()
                if text:
                    pages_text.append(text.strip())

            full_text = "\n".join(pages_text).strip()
            needs_ocr = len(full_text) < 50  # мало текста — скорее всего скан
            return full_text[:3000], needs_ocr

    except Exception as e:
        log.warning("Не удалось прочитать PDF: %s", e)
        return "", True


def _filter_attachments(attachments: list) -> tuple:
    """
    Разделяет вложения на документы и картинки.
    Для PDF-документов извлекает текст через pdfplumber.
    Возвращает (documents_list, images_count).
    """
    documents = []
    images_count = 0

    for att in attachments:
        filename = att.get("filename", "").lower()

        if not filename or re.match(r'^image\d*$', filename.split(".")[0]):
            images_count += 1
            continue

        ext = "." + filename.rsplit(".", 1)[-1] if "." in filename else ""

        if ext in DOCUMENT_EXTENSIONS:
            enriched = dict(att)
            if ext == ".pdf" and "payload" in att:
                pdf_text, needs_ocr = _extract_pdf_text(att["payload"])
                enriched["text"] = pdf_text
                enriched["needs_ocr"] = needs_ocr
            else:
                enriched["text"] = ""
                enriched["needs_ocr"] = False
            documents.append(enriched)
        else:
            images_count += 1

    return documents, images_count


# ── Основная функция парсинга ─────────────────────────────────────────────────

def parse_email(msg: EmailMessage) -> ParsedEmail:
    errors = []
    body = _get_body(msg)

    if not body:
        errors.append("Пустое тело письма")
        return ParsedEmail(
            uid=msg.uid,
            message_id=msg.message_id,
            received_at=msg.date.strftime("%Y-%m-%d %H:%M"),
            original_subject=_extract_original_subject(msg.subject),
            original_sender_email="",
            original_sender_name="",
            original_sender_company="",
            original_body="",
            wrapper_body="",
            documents=[],
            is_forward=False,
            parse_errors=errors,
        )

    wrapper, original = _split_fwd(body)
    is_forward = bool(original and wrapper != "")
    sender_email, sender_name, sender_company = _extract_sender(original or body)

    if not sender_email:
        errors.append("Не удалось извлечь email отправителя")

    documents, images_count = _filter_attachments(msg.attachments)

    return ParsedEmail(
        uid=msg.uid,
        message_id=msg.message_id,
        received_at=msg.date.strftime("%Y-%m-%d %H:%M"),
        original_subject=_extract_original_subject(msg.subject),
        original_sender_email=sender_email,
        original_sender_name=sender_name,
        original_sender_company=sender_company,
        original_body=(original or body)[:3000],
        wrapper_body=wrapper[:500],
        documents=documents,
        images_count=images_count,
        is_forward=is_forward,
        parse_errors=errors,
    )


def parse_emails(messages: list) -> list:
    results = []
    for msg in messages:
        parsed = parse_email(msg)
        status = "✓" if not parsed.parse_errors else "⚠"
        log.info(
            "  %s uid=%-6s | %s | заказчик: %-30s | docs: %d",
            status, parsed.uid, parsed.original_subject[:40],
            parsed.original_sender_email[:30], len(parsed.documents),
        )
        if parsed.parse_errors:
            for err in parsed.parse_errors:
                log.warning("    └─ %s", err)
        results.append(parsed)

    log.info("Распарсено писем: %d, с ошибками: %d",
             len(results), sum(1 for r in results if r.parse_errors))
    return results


# ── Вывод для отладки ─────────────────────────────────────────────────────────

def print_parsed(parsed_list: list, uids: list = None) -> None:
    for p in parsed_list:
        if uids and int(p.uid) not in uids:
            continue

        sep = "=" * 70
        print(f"\n{sep}")
        print(f"  PARSED — uid={p.uid}  |  is_forward={p.is_forward}")
        print(sep)
        print(f"  Тема:         {p.original_subject}")
        print(f"  Email:        {p.original_sender_email}")
        print(f"  Контакт:      {p.original_sender_name}")
        print(f"  Компания:     {p.original_sender_company}")
        print(f"  Получено:     {p.received_at}")

        if p.documents:
            print(f"\n  Документы ({len(p.documents)}):")
            for d in p.documents:
                ocr_flag = " СКАН (needs_ocr)" if d.get("needs_ocr") else ""
                text_len = len(d.get("text", ""))
                text_info = f", текст: {text_len} симв." if text_len else ""
                print(f"    * {d['filename']}  ({d['size']/1024:.1f} KB){text_info}{ocr_flag}")
                if d.get("text") and not d.get("needs_ocr"):
                    preview = d["text"][:200].replace("\n", " ")
                    print(f"      >> {preview}...")

        if p.images_count:
            print(f"  Картинок отфильтровано: {p.images_count}")

        if p.parse_errors:
            print(f"\n  Ошибки парсинга:")
            for e in p.parse_errors:
                print(f"    * {e}")

        print(f"\n  Текст оригинала (первые 400 символов):")
        preview = p.original_body[:400].replace("\n", " ")
        print(f"  {preview}")
        print()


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

    if not PDFPLUMBER_AVAILABLE:
        print("ВНИМАНИЕ: pdfplumber не установлен. Запусти: pip install pdfplumber")

    print("\n>>> ШАГ 1: Загрузка писем (email_loader) <<<")
    emails = load_emails(unseen_only=False)
    print_summary(emails)

    print("\n>>> ШАГ 2: Парсинг (email_parser) <<<")
    parsed = parse_emails(emails)

    print("\n>>> ШАГ 3: Результаты парсинга (uid 4–10) <<<")
    print_parsed(parsed, uids=list(range(4, 11)))