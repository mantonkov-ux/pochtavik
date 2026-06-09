"""
dashboard.py — Веб-дашборд «Почтовик»
======================================
Streamlit-интерфейс для визуализации работы пайплайна.
Показывает письма, классификацию, извлечённые поля в реальном времени.

Запуск:
    pip install streamlit
    streamlit run dashboard.py
"""

import os
import sys
import logging
from datetime import datetime

# Отключаем лишние логи в дашборде
logging.disable(logging.WARNING)

try:
    import streamlit as st
except ImportError:
    print("Установи streamlit: pip install streamlit")
    sys.exit(1)

# ── Конфигурация страницы ─────────────────────────────────────────────────────
st.set_page_config(
    page_title="Почтовик — Дашборд",
    page_icon="📬",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ── Стили ─────────────────────────────────────────────────────────────────────
st.markdown("""
<style>
    .metric-card {
        background: #f0f2f6;
        border-radius: 10px;
        padding: 15px;
        text-align: center;
    }
    .status-spam      { color: #888; }
    .status-tender    { color: #0066cc; font-weight: bold; }
    .status-contract  { color: #006633; font-weight: bold; }
    .status-clarif    { color: #cc6600; font-weight: bold; }
    .status-unknown   { color: #cc0000; }
    .confidence-high  { color: #006633; }
    .confidence-medium{ color: #cc6600; }
    .confidence-low   { color: #cc0000; }
</style>
""", unsafe_allow_html=True)


# ── Загрузка данных ───────────────────────────────────────────────────────────

@st.cache_data(ttl=60)  # кэш на 60 секунд
def load_pipeline_data(unseen_only: bool):
    """Запускает полный пайплайн и возвращает результаты."""
    try:
        from dotenv import load_dotenv
        load_dotenv(override=True)
    except ImportError:
        pass

    from email_loader import load_emails
    from email_parser import parse_emails
    from rules_classifier import classify_emails
    from field_extractor import extract_fields_batch

    emails = load_emails(unseen_only=unseen_only)
    parsed = parse_emails(emails)
    classified = classify_emails(parsed)
    fields_list = extract_fields_batch(classified)

    return emails, parsed, classified, fields_list


def get_type_emoji(email_type: str) -> str:
    return {
        "TENDER_REQUEST": "🎯",
        "CONTRACT":       "📄",
        "CLARIFICATION":  "💬",
        "SPAM":           "🗑️",
        "UNKNOWN":        "❓",
    }.get(email_type, "📧")


def get_confidence_color(conf: str) -> str:
    return {"high": "🟢", "medium": "🟡", "low": "🔴"}.get(conf, "⚪")


# ── Сайдбар ───────────────────────────────────────────────────────────────────

with st.sidebar:
    st.title("⚙️ Настройки")

    unseen_only = st.toggle("Только непрочитанные", value=False)

    st.divider()
    st.markdown("**Статус модулей:**")
    modules = {
        "email_loader": "📥 Загрузка",
        "email_parser": "🔍 Парсинг",
        "rules_classifier": "📋 Правила",
        "llm_classifier": "🤖 LLM",
        "deduplicator": "♻️ Дедупликация",
        "field_extractor": "🏷️ Поля",
    }
    for mod, label in modules.items():
        try:
            __import__(mod)
            st.success(label, icon="✅")
        except ImportError:
            st.error(label, icon="❌")

    st.divider()
    if st.button("🔄 Обновить данные", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

    st.caption(f"Последнее обновление: {datetime.now().strftime('%H:%M:%S')}")


# ── Заголовок ─────────────────────────────────────────────────────────────────

st.title("📬 Почтовик — Дашборд")
st.caption("AI-агент обработки тендерных писем · Новахим · Фаза 1 MVP")

# ── Загрузка данных с прогресс-баром ─────────────────────────────────────────

with st.spinner("Загружаем письма и запускаем пайплайн..."):
    try:
        emails, parsed, classified, fields_list = load_pipeline_data(unseen_only)
    except Exception as e:
        st.error(f"Ошибка загрузки: {e}")
        st.info("Проверь .env файл — нужны YANDEX_EMAIL и YANDEX_APP_PASSWORD")
        st.stop()

# ── Метрики верхнего уровня ───────────────────────────────────────────────────

from collections import Counter
type_counts = Counter(r.email_type.value for r in classified)

col1, col2, col3, col4, col5 = st.columns(5)
with col1:
    st.metric("📥 Всего писем", len(emails))
with col2:
    st.metric("🎯 Тендеры", type_counts.get("TENDER_REQUEST", 0))
with col3:
    st.metric("📄 Договоры", type_counts.get("CONTRACT", 0))
with col4:
    st.metric("💬 Уточнения", type_counts.get("CLARIFICATION", 0))
with col5:
    st.metric("🗑️ Спам", type_counts.get("SPAM", 0))

st.divider()

# ── Основные вкладки ──────────────────────────────────────────────────────────

tab1, tab2, tab3, tab4 = st.tabs([
    "📋 Все письма",
    "🎯 Тендеры и договоры",
    "🏷️ Извлечённые поля",
    "📊 Статистика",
])

# ── Вкладка 1: Все письма ─────────────────────────────────────────────────────

with tab1:
    st.subheader("Все письма в ящике")

    # Строим таблицу
    rows = []
    for result in classified:
        p = result.parsed
        emoji = get_type_emoji(result.email_type.value)
        conf_color = get_confidence_color(result.confidence)
        rows.append({
            "uid": p.uid,
            "Тип": f"{emoji} {result.email_type.value}",
            "Уверенность": f"{conf_color} {result.confidence}",
            "Тема": p.original_subject[:60] or "(нет темы)",
            "От": p.original_sender_email[:35] or p.parsed.from_address[:35] if hasattr(p, 'parsed') else "—",
            "Дата": p.received_at,
            "Docs": len(p.documents),
        })

    import pandas as pd
    df = pd.DataFrame(rows)
    st.dataframe(df, use_container_width=True, hide_index=True)


# ── Вкладка 2: Тендеры и договоры ────────────────────────────────────────────

with tab2:
    st.subheader("Тендерные письма")

    tender_results = [r for r in classified
                      if r.email_type.value in ("TENDER_REQUEST", "CONTRACT", "CLARIFICATION")]

    if not tender_results:
        st.info("Тендерных писем не найдено")
    else:
        for result in tender_results:
            p = result.parsed
            emoji = get_type_emoji(result.email_type.value)
            conf_color = get_confidence_color(result.confidence)

            with st.expander(
                f"{emoji} uid={p.uid} | {p.original_subject[:70]} | {conf_color} {result.confidence}",
                expanded=False
            ):
                col_a, col_b = st.columns(2)

                with col_a:
                    st.markdown("**📋 Классификация**")
                    st.write(f"Тип: **{result.email_type.value}**")
                    st.write(f"Правило: `{result.matched_rule[:50]}`")
                    st.write(f"Уверенность: {conf_color} {result.confidence}")

                    st.markdown("**👤 Контакт**")
                    st.write(f"Email: {p.original_sender_email}")
                    st.write(f"Имя: {p.original_sender_name or '—'}")
                    st.write(f"Компания: {p.original_sender_company or '—'}")

                with col_b:
                    st.markdown("**📎 Вложения**")
                    if p.documents:
                        for doc in p.documents:
                            ocr = " ⚠️ скан" if doc.get("needs_ocr") else ""
                            text_len = len(doc.get("text", ""))
                            text_info = f" ({text_len} симв.)" if text_len else ""
                            st.write(f"• {doc['filename']}{text_info}{ocr}")
                    else:
                        st.write("Нет документов")

                st.markdown("**📄 Текст письма**")
                st.text_area(
                    "Оригинал",
                    value=p.original_body[:800],
                    height=150,
                    key=f"body_{p.uid}",
                    disabled=True,
                )


# ── Вкладка 3: Извлечённые поля ───────────────────────────────────────────────

with tab3:
    st.subheader("Поля тендера (для Bitrix24)")

    tender_fields = [f for f in fields_list if f.extraction_source != "skipped"]

    if not tender_fields:
        st.info("Нет полей для отображения")
    else:
        # Таблица-сводка
        field_rows = []
        for f in tender_fields:
            field_rows.append({
                "uid": f.uid,
                "Товар": f.product_name[:40] or "—",
                "Кол-во": f.quantity or "—",
                "Компания": f.company_name[:35] or "—",
                "Телефон": f.contact_phone or "—",
                "Дедлайн": f.deadline or "—",
                "Источник": f.extraction_source,
                "Уверен.": get_confidence_color(f.extraction_confidence),
            })

        df_fields = pd.DataFrame(field_rows)
        st.dataframe(df_fields, use_container_width=True, hide_index=True)

        st.divider()
        st.subheader("Детали по письму")

        uid_options = [f.uid for f in tender_fields]
        selected_uid = st.selectbox("Выбери uid:", uid_options)

        selected = next((f for f in tender_fields if f.uid == selected_uid), None)
        if selected:
            col1, col2 = st.columns(2)
            with col1:
                st.markdown("**Основные поля**")
                st.write(f"🏷️ Товар: **{selected.product_name or '—'}**")
                st.write(f"📦 Количество: {selected.quantity or '—'}")
                st.write(f"📅 Дедлайн: {selected.deadline or '—'}")
                st.write(f"🏢 Компания: {selected.company_name or '—'}")
            with col2:
                st.markdown("**Контакт**")
                st.write(f"👤 {selected.contact_name or '—'}")
                st.write(f"📧 {selected.contact_email or '—'}")
                st.write(f"📞 {selected.contact_phone or '—'}")
                st.write(f"📍 {selected.delivery_address or '—'}")

            if selected.technical_requirements:
                st.markdown("**Техтребования из PDF**")
                st.text_area(
                    "PDF",
                    value=selected.technical_requirements[:600],
                    height=120,
                    disabled=True,
                    key=f"tech_{selected.uid}",
                )


# ── Вкладка 4: Статистика ─────────────────────────────────────────────────────

with tab4:
    st.subheader("Статистика пайплайна")

    col1, col2 = st.columns(2)

    with col1:
        st.markdown("**По типам писем**")
        type_data = pd.DataFrame([
            {"Тип": k, "Количество": v}
            for k, v in type_counts.items()
        ])
        st.bar_chart(type_data.set_index("Тип"))

    with col2:
        st.markdown("**По уверенности классификации**")
        conf_counts = Counter(r.confidence for r in classified)
        conf_data = pd.DataFrame([
            {"Уверенность": k, "Количество": v}
            for k, v in conf_counts.items()
        ])
        st.bar_chart(conf_data.set_index("Уверенность"))

    st.divider()
    st.markdown("**Статус извлечения полей**")
    src_counts = Counter(f.extraction_source for f in fields_list)
    for src, count in src_counts.items():
        st.write(f"• `{src}`: {count} писем")

    st.divider()
    st.markdown("**Письма с вложениями-документами**")
    docs_rows = []
    for p in parsed:
        if p.documents:
            for doc in p.documents:
                docs_rows.append({
                    "uid": p.uid,
                    "Файл": doc["filename"],
                    "Размер KB": round(doc["size"] / 1024, 1),
                    "Текст симв.": len(doc.get("text", "")),
                    "Скан": "⚠️" if doc.get("needs_ocr") else "✅",
                })
    if docs_rows:
        st.dataframe(pd.DataFrame(docs_rows), use_container_width=True, hide_index=True)
    else:
        st.info("Документов нет")