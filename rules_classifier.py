"""
rules_classifier.py — Модуль 3 пайплайна «Почтовик»
=====================================================
Классифицирует письма по правилам (без LLM).
Быстро, бесплатно, прозрачно.

Типы писем:
  TENDER_REQUEST  — запрос КП / заявка на поставку
  CONTRACT        — договор на подпись / согласование
  CLARIFICATION   — уточнение по существующей сделке
  SPAM            — мусор, служебные, нерелевантные
  UNKNOWN         — не удалось определить → идёт в LLM

Архитектура: email_loader → email_parser → [rules_classifier] → llm_classifier → ...
"""

import re
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Optional
from collections import Counter

from email_parser import ParsedEmail, parse_emails
from email_loader import load_emails

log = logging.getLogger("rules_classifier")


# ── Типы писем ────────────────────────────────────────────────────────────────
class EmailType(str, Enum):
    TENDER_REQUEST = "TENDER_REQUEST"
    CONTRACT       = "CONTRACT"
    CLARIFICATION  = "CLARIFICATION"
    SPAM           = "SPAM"
    UNKNOWN        = "UNKNOWN"


# ── Dataclass ResultClassification ───────────────────────────────────────────
@dataclass
class ResultClassification:
    uid: str
    email_type: EmailType
    confidence: str          # "high" / "medium" / "low"
    matched_rule: str        # какое правило сработало
    needs_llm: bool
    parsed: ParsedEmail


# ── Правила ───────────────────────────────────────────────────────────────────

SPAM_SENDERS = {"noreply@id.yandex.ru", "mailer-daemon@", "no-reply@"}

SPAM_SUBJECT_PATTERNS = [
    r"пароль.*(изменён|сменён|изменен)",
    r"подтвердите.*адрес",
    r"verification",
    r"^тест$",
    r"^test$",
]

TENDER_REQUEST_PATTERNS = [
    r"запрос\s+(предложений|кп|коммерческого)",
    r"заявка\s+на\s+поставку",
    r"прошу.*(рассмотреть|направить|выслать|предоставить)",
    r"направьте.*(кп|счет|предложение|спецификацию)",
    r"просим\s+предоставить",
    r"закупочная\s+процедура",
    r"запрос\s+по\s+поставке",
    r"поставка\s+.*для",
    r"КП\d+",
    r"коммерческое\s+предложение",
]

# Паттерны только для темы — слишком общие для тела письма
TENDER_SUBJECT_ONLY_PATTERNS = [
    r"тендер",
    r"конкурс",
    r"котировка",
]

CONTRACT_PATTERNS = [
    r"договор\s+на\s+поставку",
    r"договор\s+.*подпис",
    r"проект\s+договора",
    r"согласование\s+договора",
    r"заключение\s+договора",
    r"счет\s+на\s+оплату",
    r"спецификация\s+к\s+договору",
]

CLARIFICATION_PATTERNS = [
    r"спасибо\s+за\s+кп",
    r"не\s+на\s+все\s+позиции",
    r"уточните\s+(когда|срок|цену|позици)",  # только конкретные уточнения
    r"когда\s+сможете",
    r"не\s+подали\s+коммерцию",
    r"открою\s+для\s+вас.*окно",
    r"остальные\s+позиции",
    r"вопрос\s+по\s+(тех|договор|поставк)",
    # убрали: r"в\s+вашем\s+паспорте" — слишком широкий, ловит новые запросы
]


# ── Вспомогательные функции ───────────────────────────────────────────────────

def _match_any(text: str, patterns: list) -> Optional[str]:
    text_lower = text.lower()
    for pattern in patterns:
        if re.search(pattern, text_lower, re.IGNORECASE):
            return pattern
    return None


def _is_spam(parsed: ParsedEmail) -> Optional[str]:
    if "Пустое тело письма" in parsed.parse_errors:
        return "empty_body"
    sender = parsed.original_sender_email.lower()
    for s in SPAM_SENDERS:
        if s in sender:
            return f"spam_sender:{s}"
    pattern = _match_any(parsed.original_subject, SPAM_SUBJECT_PATTERNS)
    if pattern:
        return f"spam_subject:{pattern}"
    if not parsed.is_forward and not parsed.original_sender_email:
        return "not_forward_no_sender"
    return None


# ── Классификация ─────────────────────────────────────────────────────────────

def classify_email(parsed: ParsedEmail) -> ResultClassification:
    full_text = f"{parsed.original_subject} {parsed.original_body}"

    spam_rule = _is_spam(parsed)
    if spam_rule:
        return ResultClassification(parsed.uid, EmailType.SPAM, "high", spam_rule, False, parsed)

    contract_rule = _match_any(full_text, CONTRACT_PATTERNS)
    if contract_rule:
        return ResultClassification(parsed.uid, EmailType.CONTRACT, "high", f"contract:{contract_rule}", False, parsed)

    # CLARIFICATION проверяем ДО тендера — чтобы уточнения не попадали в тендеры
    clarification_rule = _match_any(full_text, CLARIFICATION_PATTERNS)
    if clarification_rule:
        return ResultClassification(parsed.uid, EmailType.CLARIFICATION, "medium", f"clarification:{clarification_rule}", False, parsed)

    tender_rule = _match_any(full_text, TENDER_REQUEST_PATTERNS)
    if tender_rule:
        return ResultClassification(parsed.uid, EmailType.TENDER_REQUEST, "high", f"tender:{tender_rule}", False, parsed)

    # Общие слова проверяем только в теме письма
    subject_rule = _match_any(parsed.original_subject, TENDER_SUBJECT_ONLY_PATTERNS)
    if subject_rule:
        return ResultClassification(parsed.uid, EmailType.TENDER_REQUEST, "medium", f"tender_subject:{subject_rule}", False, parsed)

    return ResultClassification(parsed.uid, EmailType.UNKNOWN, "low", "no_rule_matched", True, parsed)


def classify_emails(parsed_list: list) -> list:
    results = []
    counts = Counter()
    for parsed in parsed_list:
        result = classify_email(parsed)
        counts[result.email_type.value] += 1
        llm_marker = "→ LLM" if result.needs_llm else ""
        log.info("  uid=%-6s | %-20s | %-8s | %s %s",
                 result.uid, result.email_type.value, result.confidence,
                 result.matched_rule[:40], llm_marker)
        results.append(result)
    log.info("Итого: %s", dict(counts))
    return results


def print_classified(results: list) -> None:
    sep = "=" * 70
    print(f"\n{sep}")
    print(f"  РЕЗУЛЬТАТЫ КЛАССИФИКАЦИИ")
    print(f"{sep}")
    print(f"  {'uid':<8} {'тип':<22} {'уверен.':<10} {'правило'}")
    print(f"  {'-'*7} {'-'*21} {'-'*9} {'-'*30}")
    for r in results:
        llm = " ← LLM" if r.needs_llm else ""
        print(f"  {r.uid:<8} {r.email_type.value:<22} {r.confidence:<10} {r.matched_rule[:35]}{llm}")
    counts = Counter(r.email_type.value for r in results)
    print(f"\n  Итого:")
    for t, c in sorted(counts.items()):
        print(f"    {t:<22} {c} шт.")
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

    print("\n>>> ШАГ 1: Загрузка писем <<<")
    emails = load_emails(unseen_only=False)

    print("\n>>> ШАГ 2: Парсинг <<<")
    parsed = parse_emails(emails)

    print("\n>>> ШАГ 3: Классификация по правилам <<<")
    results = classify_emails(parsed)
    print_classified(results)