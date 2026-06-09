"""
field_extractor.py — Модуль 6 пайплайна «Почтовик»
===================================================
Извлекает структурированные поля тендера из письма.
Комбинирует regex (быстро, бесплатно) и GigaChat (для сложных случаев).

Архитектура: ... → llm_classifier → [field_extractor] → bitrix_client → ...
"""

import re
import os
import logging
from dataclasses import dataclass, field
from typing import Optional

from email_parser import ParsedEmail, parse_emails
from email_loader import load_emails
from rules_classifier import classify_emails, EmailType

log = logging.getLogger("field_extractor")

try:
    from gigachat import GigaChat
    from gigachat.models import Chat, Messages, MessagesRole
    GIGACHAT_AVAILABLE = True
except ImportError:
    GIGACHAT_AVAILABLE = False


# ── Dataclass TenderFields ────────────────────────────────────────────────────

@dataclass
class TenderFields:
    uid: str
    product_name: str = ""
    quantity: str = ""
    deadline: str = ""
    company_name: str = ""
    contact_name: str = ""
    contact_phone: str = ""
    contact_email: str = ""
    tender_type: str = ""
    delivery_address: str = ""
    technical_requirements: str = ""
    extraction_source: str = "regex"
    extraction_confidence: str = "low"
    raw_text_used: str = ""


# ── Regex-извлечение ──────────────────────────────────────────────────────────

def _extract_phone(text):
    pattern = re.search(
        r"(\+7|8)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}",
        text
    )
    return pattern.group(0).strip() if pattern else ""


def _extract_deadline(text):
    patterns = [
        r"до\s+(\d{1,2}[.\-/]\d{1,2}[.\-/]\d{2,4})",
        r"срок[^\n]{0,30}(\d{1,2}[.\-/]\d{1,2}[.\-/]\d{2,4})",
        r"предоставить[^\n]{0,30}до\s+(\d{1,2}[.\-/]\d{1,2}[.\-/]\d{2,4})",
        r"ответ[^\n]{0,20}до\s+(\d{1,2}[.\-/]\d{1,2})",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            candidate = match.group(1).strip()
            parts = re.split(r"[.\-/]", candidate)
            if len(parts) >= 2:
                try:
                    day, month = int(parts[0]), int(parts[1])
                    if 1 <= day <= 31 and 1 <= month <= 12:
                        return candidate
                except ValueError:
                    continue
    return ""


def _extract_quantity(text):
    patterns = [
        r"[Кк]оличество[:\s]+(\d+[\d\s]*\s*(?:шт\.?|штук|единиц|компл\.?|комплект|кг|тонн))",
        r"\b(\d{1,4})\s*(шт\.?|штук|единиц|компл\.?|комплект)\b",
        r"(?:поставк|объём|партия)[^\n]{0,30}(\d+[\d\s]*)\s*(кг|тонн|литр|л\.)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            groups = [g for g in match.groups() if g]
            return " ".join(groups).strip() if groups else match.group(0).strip()
    return ""


def _extract_company_from_text(text):
    patterns = [
        r"(ООО|АО|ПАО|ЗАО|ИП)\s*[«\"][^»\"]{3,60}[»\"]",
        r"(ООО|АО|ПАО|ЗАО)\s+([А-ЯЁ][А-ЯЁа-яё\s\-]{2,40})",
        r"[Зз]аказчик[:\s]+([А-ЯЁ][^\n]{5,60})",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(0).strip()[:100]
    return ""


def _extract_product_from_subject(subject):
    clean = subject.strip()
    prefixes = [
        r"^заявка\s+ООО\s+\S+\s+\d+\s*",
        r"^КП\d+\s+",
        r"^запрос\s+предложений\s+на\s+выполнение\s+работ\s+по\s+",
        r"^запрос\s+по\s+закупочной\s+процедуре\s+",
        r"^запрос\s+по\s+поставке?\s+",
        r"^запрос\s+по\s+",
        r"^запрос\s+",
        r"^заявка\s+на\s+поставку\s+",
        r"^поставка\s+",
        r"^договор\s+на\s+поставку\s+",
        r"^договор\s+",
        r"^для\s+",
    ]
    for prefix in prefixes:
        clean = re.sub(prefix, "", clean, flags=re.IGNORECASE).strip()
    clean = re.sub(r"\s+для\s+объектов?.+$", "", clean, flags=re.IGNORECASE).strip()
    clean = re.sub(r"\s+по\s+опросному.+$", "", clean, flags=re.IGNORECASE).strip()
    clean = re.sub(r"\s+для\s+создания.+$", "", clean, flags=re.IGNORECASE).strip()
    return clean[:150] if clean else subject[:150]


def extract_by_regex(parsed):
    full_text = parsed.original_body + "\n"
    pdf_texts = []
    for doc in parsed.documents:
        if doc.get("text") and not doc.get("needs_ocr"):
            pdf_texts.append("[" + doc["filename"] + "]: " + doc["text"])
    if pdf_texts:
        full_text += "\n".join(pdf_texts)

    fields = TenderFields(uid=parsed.uid)
    fields.raw_text_used = full_text[:500]
    fields.contact_email = parsed.original_sender_email
    fields.contact_name = parsed.original_sender_name
    fields.product_name = _extract_product_from_subject(parsed.original_subject)
    fields.quantity = _extract_quantity(full_text)
    fields.deadline = _extract_deadline(full_text)
    fields.contact_phone = _extract_phone(full_text)
    fields.company_name = _extract_company_from_text(full_text)

    if pdf_texts:
        fields.technical_requirements = pdf_texts[0][:500]
        fields.extraction_source = "regex+pdf"
    else:
        fields.extraction_source = "regex"

    filled = sum(1 for f in [
        fields.product_name, fields.quantity, fields.deadline,
        fields.company_name, fields.contact_phone
    ] if f)
    fields.extraction_confidence = "high" if filled >= 3 else "medium" if filled >= 2 else "low"
    return fields


# ── LLM-извлечение ────────────────────────────────────────────────────────────

EXTRACTION_SYSTEM_PROMPT = """Ты — ассистент тендерного отдела. Извлеки поля из письма.
Отвечай ТОЛЬКО в формате JSON, без markdown-блоков, без объяснений.

Формат ответа:
{
  "product_name": "название товара или услуги",
  "quantity": "количество и единица измерения или пусто",
  "deadline": "дедлайн подачи КП в формате ДД.ММ.ГГГГ или пусто",
  "company_name": "название компании заказчика или пусто",
  "contact_phone": "телефон или пусто",
  "delivery_address": "адрес поставки или пусто"
}

Если поле не найдено — оставь пустую строку."""

EXTRACTION_USER_TEMPLATE = """Извлеки поля из этого письма:

Тема: {subject}
От: {sender}
Вложения: {attachments}

Текст письма:
{body}

{pdf_section}"""


def extract_by_llm(parsed):
    if not GIGACHAT_AVAILABLE:
        return extract_by_regex(parsed)

    credentials = os.getenv("GIGACHAT_CLIENT_SECRET")
    if not credentials:
        return extract_by_regex(parsed)

    att_names = ", ".join(d["filename"] for d in parsed.documents) if parsed.documents else "нет"
    pdf_section = ""
    for doc in parsed.documents:
        if doc.get("text") and not doc.get("needs_ocr"):
            pdf_section += "\n[Содержимое " + doc["filename"] + "]:\n" + doc["text"][:800] + "\n"

    user_prompt = EXTRACTION_USER_TEMPLATE.format(
        subject=parsed.original_subject,
        sender=parsed.original_sender_email,
        attachments=att_names,
        body=parsed.original_body[:1500],
        pdf_section=pdf_section[:1000] if pdf_section else "",
    )

    try:
        import json
        client = GigaChat(credentials=credentials, verify_ssl_certs=False)
        response = client.chat(Chat(messages=[
            Messages(role=MessagesRole.SYSTEM, content=EXTRACTION_SYSTEM_PROMPT),
            Messages(role=MessagesRole.USER, content=user_prompt),
        ]))
        raw = response.choices[0].message.content.strip()
        raw = re.sub(r"```json|```", "", raw).strip()
        data = json.loads(raw)

        fields = TenderFields(uid=parsed.uid)
        fields.product_name = data.get("product_name", "") or _extract_product_from_subject(parsed.original_subject)
        fields.quantity = data.get("quantity", "")
        fields.deadline = data.get("deadline", "")
        fields.company_name = data.get("company_name", "")
        fields.contact_phone = data.get("contact_phone", "")
        fields.delivery_address = data.get("delivery_address", "")
        fields.contact_email = parsed.original_sender_email
        fields.contact_name = parsed.original_sender_name
        fields.extraction_source = "llm+pdf" if pdf_section else "llm"
        fields.extraction_confidence = "medium"
        if pdf_section:
            fields.technical_requirements = pdf_section[:500]

        log.info("  ✓ uid=%-6s LLM: товар=%r кол=%r дедлайн=%r",
                 parsed.uid, fields.product_name[:30], fields.quantity, fields.deadline)
        return fields

    except Exception as e:
        log.error("Ошибка LLM uid=%s: %s — fallback regex", parsed.uid, e)
        result = extract_by_regex(parsed)
        result.extraction_source = "regex_fallback"
        return result


# ── Основная функция ──────────────────────────────────────────────────────────

def extract_fields(parsed, email_type):
    if email_type == EmailType.SPAM:
        return TenderFields(uid=parsed.uid, extraction_source="skipped")
    regex_result = extract_by_regex(parsed)
    if regex_result.extraction_confidence == "low" and GIGACHAT_AVAILABLE:
        log.info("  uid=%s confidence=low → LLM", parsed.uid)
        return extract_by_llm(parsed)
    return regex_result


def extract_fields_batch(classified):
    results = []
    for result in classified:
        fields = extract_fields(result.parsed, result.email_type)
        log.info(
            "  uid=%-6s | %-20s | товар: %-30s | кол: %-10s | src: %s",
            fields.uid, result.email_type.value,
            fields.product_name[:30],
            fields.quantity[:10] if fields.quantity else "—",
            fields.extraction_source,
        )
        results.append(fields)
    return results


def print_fields(fields_list, skip_spam=True):
    sep = "=" * 70
    for f in fields_list:
        if skip_spam and f.extraction_source == "skipped":
            continue
        print("\n" + sep)
        print("  ПОЛЯ ТЕНДЕРА — uid=" + f.uid + "  |  source=" + f.extraction_source + "  |  confidence=" + f.extraction_confidence)
        print(sep)
        print("  Товар:         " + (f.product_name or "—"))
        print("  Количество:    " + (f.quantity or "—"))
        print("  Дедлайн:       " + (f.deadline or "—"))
        print("  Компания:      " + (f.company_name or "—"))
        print("  Контакт:       " + (f.contact_name or "—"))
        print("  Email:         " + (f.contact_email or "—"))
        print("  Телефон:       " + (f.contact_phone or "—"))
        print("  Адрес:         " + (f.delivery_address or "—"))
        if f.technical_requirements:
            preview = f.technical_requirements[:200].replace("\n", " ")
            print("  Техтребования: " + preview + "...")
    print("\n" + sep + "\n")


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

    print("\n>>> ШАГ 1-3: Загрузка → Парсинг → Классификация <<<")
    emails = load_emails(unseen_only=False)
    parsed = parse_emails(emails)
    classified = classify_emails(parsed)

    print("\n>>> ШАГ 4: Извлечение полей тендера <<<")
    fields_list = extract_fields_batch(classified)

    print("\n>>> РЕЗУЛЬТАТЫ <<<")
    print_fields(fields_list)