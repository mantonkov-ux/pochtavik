"""
bitrix_client.py — Модуль 7 пайплайна «Почтовик»
=================================================
Создаёт сделки в Bitrix24 CRM через Webhook API.

Что делает:
  1. Проверяет не существует ли уже сделка с таким email/темой
  2. Создаёт сделку с полями из TenderFields
  3. Добавляет комментарий с текстом письма
  4. Возвращает ID созданной сделки

Архитектура: ... → field_extractor → [bitrix_client] → logger → DONE

Вебхук: https://gk-nx.bitrix24.ru/rest/102/cn6k6lq07x1sbk03/
"""

import os
import json
import logging
import requests
from dataclasses import dataclass
from typing import Optional

from field_extractor import TenderFields, extract_fields_batch
from rules_classifier import classify_emails, EmailType
from email_parser import parse_emails
from email_loader import load_emails

log = logging.getLogger("bitrix_client")


# ── Dataclass BitrixResult ────────────────────────────────────────────────────

@dataclass
class BitrixResult:
    """
    Результат операции с Bitrix24.
    Соответствует модели BitrixExecutionResult из DATA_CONTRACTS.md.
    """
    uid: str
    success: bool
    deal_id: Optional[str] = None       # ID созданной сделки
    deal_url: str = ""                  # Ссылка на сделку в Б24
    error: str = ""
    action: str = ""                    # "created" / "skipped" / "error"


# ── Конфигурация ──────────────────────────────────────────────────────────────

def _get_webhook() -> str:
    webhook = os.getenv("BITRIX24_WEBHOOK")
    if not webhook:
        raise EnvironmentError(
            "Не задан BITRIX24_WEBHOOK. "
            "Добавь в .env: BITRIX24_WEBHOOK=https://gk-nx.bitrix24.ru/rest/102/xxx/"
        )
    return webhook.rstrip("/")


def _call(method: str, params: dict) -> dict:
    """Вызывает метод Bitrix24 REST API."""
    webhook = _get_webhook()
    url = f"{webhook}/{method}"
    try:
        response = requests.post(url, json=params, timeout=15)
        response.raise_for_status()
        data = response.json()
        if "error" in data:
            raise ValueError(f"Bitrix24 error: {data['error']} — {data.get('error_description', '')}")
        return data
    except requests.RequestException as e:
        raise ConnectionError(f"Ошибка соединения с Bitrix24: {e}")


# ── Маппинг полей → Bitrix24 ──────────────────────────────────────────────────

def _build_deal_fields(fields: TenderFields, email_type: str) -> dict:
    """
    Формирует словарь полей сделки для crm.deal.add.
    Маппинг стандартных полей Bitrix24 CRM.
    """
    # Определяем стадию сделки по типу письма
    stage_map = {
        "TENDER_REQUEST": "NEW",          # Новая
        "CONTRACT":       "PREPAYMENT_INVOICE",  # Счёт на предоплату
        "CLARIFICATION":  "EXECUTING",    # В работе
        "UNKNOWN":        "NEW",
    }
    stage = stage_map.get(email_type, "NEW")

    # Название сделки
    title_parts = []
    if fields.product_name:
        title_parts.append(fields.product_name[:50])
    if fields.company_name:
        title_parts.append(fields.company_name[:30])
    title = " | ".join(title_parts) if title_parts else "Тендер из почты"

    deal = {
        "TITLE":          title,
        "TYPE_ID":        "GOODS",        # Продажа товаров
        "STAGE_ID":       stage,
        "SOURCE_ID":      "EMAIL",
        "COMMENTS":       _build_comment(fields, email_type),
    }

    # Контактные поля если есть
    if fields.contact_email:
        deal["CONTACT_ID"] = None         # Заполним после поиска/создания контакта

    # Дедлайн
    if fields.deadline:
        deal["CLOSEDATE"] = fields.deadline

    return deal


def _build_comment(fields: TenderFields, email_type: str) -> str:
    """Формирует комментарий к сделке с деталями письма."""
    lines = [
        f"[B]Источник:[/B] Автоматически из почты toai@gk-nx.ru",
        f"[B]Тип письма:[/B] {email_type}",
        f"[B]Товар:[/B] {fields.product_name or '—'}",
        f"[B]Количество:[/B] {fields.quantity or '—'}",
        f"[B]Дедлайн КП:[/B] {fields.deadline or '—'}",
        "",
        f"[B]Контакт:[/B] {fields.contact_name or '—'}",
        f"[B]Email:[/B] {fields.contact_email or '—'}",
        f"[B]Телефон:[/B] {fields.contact_phone or '—'}",
        f"[B]Компания:[/B] {fields.company_name or '—'}",
    ]
    if fields.technical_requirements:
        lines += ["", "[B]Техтребования из PDF:[/B]", fields.technical_requirements[:500]]
    return "\n".join(lines)


# ── Поиск существующей сделки ─────────────────────────────────────────────────

def _find_existing_deal(fields: TenderFields) -> Optional[str]:
    """
    Ищет существующую сделку по email контакта.
    Возвращает ID сделки если найдена, иначе None.
    """
    if not fields.contact_email:
        return None
    try:
        result = _call("crm.deal.list", {
            "filter": {"CONTACT_EMAIL": fields.contact_email},
            "select": ["ID", "TITLE"],
        })
        deals = result.get("result", [])
        if deals:
            log.info("  Найдена существующая сделка ID=%s для %s",
                     deals[0]["ID"], fields.contact_email)
            return str(deals[0]["ID"])
    except Exception as e:
        log.warning("  Поиск сделки не удался: %s", e)
    return None


# ── Создание сделки ───────────────────────────────────────────────────────────

def create_deal(fields: TenderFields, email_type: str, check_duplicates: bool = True) -> BitrixResult:
    """
    Создаёт сделку в Bitrix24.

    Args:
        fields: извлечённые поля тендера
        email_type: тип письма из классификатора
        check_duplicates: True — проверяем нет ли уже сделки

    Returns:
        BitrixResult с ID созданной сделки или ошибкой
    """
    if email_type == "SPAM":
        log.debug("uid=%s SPAM — пропускаем", fields.uid)
        return BitrixResult(uid=fields.uid, success=True, action="skipped")

    # Проверка дубликата
    if check_duplicates:
        existing_id = _find_existing_deal(fields)
        if existing_id:
            deal_url = f"https://gk-nx.bitrix24.ru/crm/deal/details/{existing_id}/"
            log.info("  uid=%s — сделка уже существует ID=%s", fields.uid, existing_id)
            return BitrixResult(
                uid=fields.uid,
                success=True,
                deal_id=existing_id,
                deal_url=deal_url,
                action="skipped_duplicate",
            )

    # Создаём сделку
    deal_fields = _build_deal_fields(fields, email_type)

    try:
        result = _call("crm.deal.add", {"fields": deal_fields})
        deal_id = str(result.get("result", ""))

        if not deal_id:
            raise ValueError("Bitrix24 вернул пустой ID сделки")

        deal_url = f"https://gk-nx.bitrix24.ru/crm/deal/details/{deal_id}/"
        log.info("  ✓ uid=%-6s Сделка создана ID=%s — %s", fields.uid, deal_id, deal_url)

        return BitrixResult(
            uid=fields.uid,
            success=True,
            deal_id=deal_id,
            deal_url=deal_url,
            action="created",
        )

    except Exception as e:
        log.error("  ✗ uid=%s Ошибка создания сделки: %s", fields.uid, e)
        return BitrixResult(
            uid=fields.uid,
            success=False,
            error=str(e),
            action="error",
        )


def create_deals_batch(
    classified: list,
    fields_list: list,
    dry_run: bool = True,
) -> list:
    """
    Создаёт сделки для всех тендерных писем.

    Args:
        classified: список ResultClassification
        fields_list: список TenderFields
        dry_run: True — только показываем что создали бы, не трогаем Б24

    Returns:
        Список BitrixResult
    """
    results = []
    type_map = {r.uid: r.email_type.value for r in classified}

    for fields in fields_list:
        email_type = type_map.get(fields.uid, "UNKNOWN")

        if email_type == "SPAM" or fields.extraction_source == "skipped":
            results.append(BitrixResult(uid=fields.uid, success=True, action="skipped"))
            continue

        if dry_run:
            # Dry run — показываем что создали бы
            deal_fields = _build_deal_fields(fields, email_type)
            log.info(
                "  [DRY RUN] uid=%-6s | %-20s | Сделка: %s",
                fields.uid, email_type, deal_fields["TITLE"][:50]
            )
            results.append(BitrixResult(
                uid=fields.uid,
                success=True,
                action="dry_run",
                deal_url=f"(не создана — dry_run режим)",
            ))
        else:
            result = create_deal(fields, email_type)
            results.append(result)

    return results


# ── Вспомогательные функции ───────────────────────────────────────────────────

def get_deal_fields_schema() -> dict:
    """Возвращает схему полей сделки из Bitrix24 (для отладки)."""
    try:
        result = _call("crm.deal.fields", {})
        return result.get("result", {})
    except Exception as e:
        log.error("Ошибка получения схемы полей: %s", e)
        return {}


def print_results(results: list) -> None:
    sep = "=" * 70
    print(f"\n{sep}")
    print(f"  РЕЗУЛЬТАТЫ BITRIX24")
    print(sep)
    print(f"  {'uid':<8} {'действие':<25} {'ID сделки':<12} {'статус'}")
    print(f"  {'-'*7} {'-'*24} {'-'*11} {'-'*20}")

    for r in results:
        status = "✅" if r.success else "❌"
        deal_id = r.deal_id or "—"
        print(f"  {r.uid:<8} {r.action:<25} {deal_id:<12} {status} {r.error[:30] if r.error else r.deal_url[:40]}")

    created = sum(1 for r in results if r.action == "created")
    skipped = sum(1 for r in results if "skipped" in r.action)
    errors  = sum(1 for r in results if r.action == "error")
    dry     = sum(1 for r in results if r.action == "dry_run")

    print(f"\n  Итого: создано={created}, пропущено={skipped}, ошибок={errors}, dry_run={dry}")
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

    print("\n>>> ШАГ 1-4: Загрузка → Парсинг → Классификация → Поля <<<")
    emails = load_emails(unseen_only=False)
    parsed = parse_emails(emails)
    classified = classify_emails(parsed)
    fields_list = extract_fields_batch(classified)

    # Шаг 1: смотрим схему полей Б24
    print("\n>>> ШАГ 5а: Проверяем подключение к Bitrix24 <<<")
    try:
        schema = get_deal_fields_schema()
        print(f"  ✓ Подключение OK — полей в схеме: {len(schema)}")
        # Показываем несколько ключевых полей
        for key in ["TITLE", "STAGE_ID", "SOURCE_ID", "COMMENTS"]:
            if key in schema:
                print(f"  • {key}: {schema[key].get('title', '—')}")
    except Exception as e:
        print(f"  ✗ Ошибка подключения: {e}")

    # Шаг 2: dry run — показываем что создали бы
    print("\n>>> ШАГ 5б: DRY RUN — что создали бы в Bitrix24 <<<")
    results = create_deals_batch(classified, fields_list, dry_run=True)
    print_results(results)

    # Шаг 3: спрашиваем создавать ли реально
    print("Создать сделки реально? (yes/no): ", end="")
    answer = input().strip().lower()

    if answer == "yes":
        print("\n>>> ШАГ 5в: Создаём сделки в Bitrix24 <<<")
        results_real = create_deals_batch(classified, fields_list, dry_run=False)
        print_results(results_real)
    else:
        print("  Отменено — сделки не созданы.")