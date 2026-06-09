"""
llm_classifier.py — Модуль 5 пайплайна «Почтовик»
==================================================
Классифицирует письма через GigaChat (Sber).
Вызывается только для писем с email_type=UNKNOWN от rules_classifier,
или когда confidence="low".

Что делает:
  1. Формирует промпт с текстом письма
  2. Отправляет запрос в GigaChat API
  3. Парсит ответ → EmailType
  4. Возвращает ResultClassification с source="llm"

Авторизация: Client Secret → OAuth 2.0 → Bearer token (автообновление)

Архитектура: ... → rules_classifier → [llm_classifier] → field_extractor → ...
"""

import os
import logging
from dataclasses import dataclass

from rules_classifier import ResultClassification, EmailType, classify_emails
from email_parser import ParsedEmail, parse_emails
from email_loader import load_emails

log = logging.getLogger("llm_classifier")

# pip install gigachat
try:
    from gigachat import GigaChat
    from gigachat.models import Chat, Messages, MessagesRole
    GIGACHAT_AVAILABLE = True
except ImportError:
    GIGACHAT_AVAILABLE = False
    log.warning("gigachat не установлен. pip install gigachat")


# ── Промпт ────────────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """Ты — ассистент тендерного отдела компании Новахим (пожарное оборудование).
Твоя задача — классифицировать входящие письма по одному из типов.

Типы писем:
- TENDER_REQUEST — новый запрос КП или заявка на поставку. Заказчик впервые обращается и просит цены, спецификацию или предложение.
- CONTRACT — договор или проект договора на подпись/согласование, счёт на оплату, спецификация к договору. Даже если в теме есть слово "запрос" или "закупка" — если во вложении договор или ТЗ для подписания, это CONTRACT.
- CLARIFICATION — уточнение по уже существующей сделке: вопрос по отправленному КП, просьба уточнить позиции, продолжение переписки. Признаки: "спасибо за КП", "не на все позиции", "когда сможете", "уточните".
- SPAM — нерелевантное письмо, реклама, системные уведомления.

Отвечай ТОЛЬКО одним словом из списка выше: TENDER_REQUEST, CONTRACT, CLARIFICATION или SPAM.
Никаких объяснений, только одно слово."""

USER_PROMPT_TEMPLATE = """Классифицируй это письмо:

Тема: {subject}
От: {sender}
Вложения: {attachments}

Текст:
{body}"""


# ── Dataclass для LLM-результата ──────────────────────────────────────────────

@dataclass
class LLMClassification:
    uid: str
    email_type: EmailType
    confidence: str
    raw_response: str       # сырой ответ модели
    source: str = "llm"     # "llm" или "llm_fallback"
    error: str = ""
    parsed: ParsedEmail = None


# ── GigaChat клиент ───────────────────────────────────────────────────────────

def _get_client() -> "GigaChat":
    """Создаёт GigaChat клиент из переменной окружения."""
    credentials = os.getenv("GIGACHAT_CLIENT_SECRET")
    if not credentials:
        raise EnvironmentError(
            "Не задан GIGACHAT_CLIENT_SECRET. "
            "Добавь в .env: GIGACHAT_CLIENT_SECRET=твой_ключ"
        )
    # verify_ssl_certs=False — нужно для российских сертификатов
    return GigaChat(credentials=credentials, verify_ssl_certs=False)


def _parse_llm_response(raw: str) -> EmailType:
    """Парсит ответ модели в EmailType. Устойчив к мусору в ответе."""
    clean = raw.strip().upper()

    # Точное совпадение
    for email_type in EmailType:
        if email_type.value == clean:
            return email_type

    # Частичное совпадение (модель могла добавить лишнее)
    for email_type in EmailType:
        if email_type.value in clean:
            return email_type

    log.warning("Не удалось распарсить ответ LLM: %r — ставим UNKNOWN", raw)
    return EmailType.UNKNOWN


# ── Основная функция ──────────────────────────────────────────────────────────

def classify_with_llm(parsed: ParsedEmail) -> LLMClassification:
    """
    Классифицирует одно письмо через GigaChat.
    Никогда не бросает исключение — ошибки пишет в .error.
    """
    if not GIGACHAT_AVAILABLE:
        return LLMClassification(
            uid=parsed.uid,
            email_type=EmailType.UNKNOWN,
            confidence="low",
            raw_response="",
            source="llm_unavailable",
            error="gigachat не установлен",
            parsed=parsed,
        )

    # Формируем промпт
    body_preview = parsed.original_body[:1500]  # лимит токенов
    # Список вложений помогает различить CONTRACT (есть договор/ТЗ) от TENDER_REQUEST
    att_names = ", ".join(d["filename"] for d in parsed.documents) if parsed.documents else "нет"
    user_prompt = USER_PROMPT_TEMPLATE.format(
        subject=parsed.original_subject,
        sender=parsed.original_sender_email,
        attachments=att_names,
        body=body_preview,
    )

    try:
        client = _get_client()
        response = client.chat(Chat(
            messages=[
                Messages(role=MessagesRole.SYSTEM, content=SYSTEM_PROMPT),
                Messages(role=MessagesRole.USER, content=user_prompt),
            ]
        ))
        raw = response.choices[0].message.content.strip()
        email_type = _parse_llm_response(raw)

        log.info(
            "  ✓ uid=%-6s LLM → %-20s (raw: %r)",
            parsed.uid, email_type.value, raw[:30]
        )

        return LLMClassification(
            uid=parsed.uid,
            email_type=email_type,
            confidence="medium",  # LLM менее надёжен чем правила
            raw_response=raw,
            source="llm",
            parsed=parsed,
        )

    except Exception as e:
        log.error("Ошибка GigaChat uid=%s: %s", parsed.uid, e)
        return LLMClassification(
            uid=parsed.uid,
            email_type=EmailType.UNKNOWN,
            confidence="low",
            raw_response="",
            source="llm_error",
            error=str(e),
            parsed=parsed,
        )


def classify_unknown_with_llm(
    rule_results: list,
) -> list:
    """
    Принимает список ResultClassification от rules_classifier.
    Письма с UNKNOWN или needs_llm=True отправляет в GigaChat.
    Остальные возвращает без изменений.
    Возвращает итоговый список — смесь ResultClassification и LLMClassification.
    """
    final = []
    llm_count = 0

    for result in rule_results:
        if result.needs_llm or result.email_type == EmailType.UNKNOWN:
            log.info("  → uid=%s отправляем в LLM", result.uid)
            llm_result = classify_with_llm(result.parsed)
            llm_count += 1
            final.append(llm_result)
        else:
            final.append(result)

    log.info("LLM обработал писем: %d", llm_count)
    return final


# ── Вывод для отладки ─────────────────────────────────────────────────────────

def print_llm_results(results: list) -> None:
    sep = "=" * 70
    print(f"\n{sep}")
    print(f"  ФИНАЛЬНАЯ КЛАССИФИКАЦИЯ (rules + LLM)")
    print(f"{sep}")
    print(f"  {'uid':<8} {'тип':<22} {'уверен.':<10} {'источник':<15} {'детали'}")
    print(f"  {'-'*7} {'-'*21} {'-'*9} {'-'*14} {'-'*20}")

    for r in results:
        if isinstance(r, LLMClassification):
            source = r.source
            detail = f"raw={r.raw_response[:20]!r}" if r.raw_response else r.error[:20]
            confidence = r.confidence
            email_type = r.email_type.value
        else:
            source = "rules"
            detail = r.matched_rule[:20]
            confidence = r.confidence
            email_type = r.email_type.value

        print(f"  {r.uid:<8} {email_type:<22} {confidence:<10} {source:<15} {detail}")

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

    if not GIGACHAT_AVAILABLE:
        print("СТОП: установи gigachat: pip install gigachat")
        exit(1)

    if not os.getenv("GIGACHAT_CLIENT_SECRET"):
        print("СТОП: добавь в .env: GIGACHAT_CLIENT_SECRET=твой_ключ")
        exit(1)

    print("\n>>> ШАГ 1-3: Загрузка → Парсинг → Rules классификация <<<")
    emails = load_emails(unseen_only=False)
    parsed = parse_emails(emails)
    rule_results = classify_emails(parsed)

    print("\n>>> ШАГ 4: LLM классификация (только UNKNOWN) <<<")
    final_results = classify_unknown_with_llm(rule_results)
    print_llm_results(final_results)

    # Отдельный тест — прогоняем ВСЕ тендерные письма через LLM
    # чтобы проверить качество модели
    print("\n>>> ТЕСТ: прогоняем uid=4-10 через LLM напрямую <<<")
    tender_parsed = [r.parsed for r in rule_results if int(r.uid) >= 4]
    print(f"Отправляем {len(tender_parsed)} писем в GigaChat...\n")
    for p in tender_parsed:
        result = classify_with_llm(p)
        rule_type = next(r.email_type.value for r in rule_results if r.uid == p.uid)
        match = "✅" if result.email_type.value == rule_type else "❌"
        print(f"  uid={p.uid} | rules={rule_type:<20} | llm={result.email_type.value:<20} {match}")