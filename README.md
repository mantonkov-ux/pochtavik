# 📬 Почтовик

**AI-агент автоматической обработки тендерных писем**

Проект стажировки **Новахим** · Университет ИИ · Фаза 1 MVP · 2026

---

## Что делает

Агент читает входящую почту тендерного отдела, классифицирует письма,
извлекает ключевые поля и создаёт сделки в Bitrix24 CRM — без участия человека.

```
Яндекс.Почта → Парсинг → Классификация → Извлечение полей → Bitrix24
```

---

## Архитектура пайплайна

```
email_loader        читает письма через IMAP (imap-tools)
     ↓
email_parser        парсит Fwd-письма, читает PDF-вложения
     ↓
rules_classifier    классифицирует по правилам (без LLM)
     ↓
deduplicator        проверяет дубликаты (SQLite)
     ↓
llm_classifier      GigaChat для сложных случаев
     ↓
field_extractor     извлекает поля тендера (regex + LLM)
     ↓
bitrix_client       создаёт сделки в Bitrix24 CRM
```

---

## Типы писем

| Тип | Описание |
|-----|----------|
| `TENDER_REQUEST` | Запрос КП, заявка на поставку |
| `CONTRACT` | Договор на поставку |
| `CLARIFICATION` | Уточнение по существующей сделке |
| `SPAM` | Нерелевантные письма |

---

## Быстрый старт

### 1. Установка

```bash
git clone https://github.com/mantonkov-ux/pochtavik.git
cd pochtavik
pip install -r requirements.txt
```

### 2. Настройка `.env`

Скопируй `.env.example` в `.env` и заполни:

```env
# Яндекс.Почта
YANDEX_EMAIL=your@email.ru
YANDEX_APP_PASSWORD=xxxx xxxx xxxx xxxx

# GigaChat (опционально)
GIGACHAT_CLIENT_SECRET=your_client_secret

# Bitrix24 (опционально)
BITRIX24_WEBHOOK=https://your.bitrix24.ru/rest/1/xxx/

# Лимит писем (0 = без лимита)
FETCH_LIMIT=10
```

### 3. Запуск дашборда

```bash
streamlit run dashboard.py
```

Откроется браузер с интерфейсом:

![Дашборд Почтовик](docs/dashboard_screenshot.png)

### 4. Запуск пайплайна

```bash
# Только просмотр (без записи в Б24)
python bitrix_client.py

# Полный пайплайн
python email_loader.py
python email_parser.py
python rules_classifier.py
python field_extractor.py
python bitrix_client.py
```

---

## Структура проекта

```
pochtavik/
├── email_loader.py        # Модуль 1 — загрузка писем
├── email_parser.py        # Модуль 2 — парсинг + PDF
├── rules_classifier.py    # Модуль 3 — классификация по правилам
├── deduplicator.py        # Модуль 4 — дедупликация SQLite
├── llm_classifier.py      # Модуль 5 — GigaChat классификация
├── field_extractor.py     # Модуль 6 — извлечение полей тендера
├── bitrix_client.py       # Модуль 7 — интеграция Bitrix24
├── dashboard.py           # Streamlit дашборд
├── requirements.txt       # Зависимости
├── .env.example           # Шаблон переменных окружения
└── README.md
```

---

## Технологии

| Технология | Зачем |
|------------|-------|
| `imap-tools` | Чтение почты через IMAP |
| `pdfplumber` | Извлечение текста из PDF |
| `GigaChat` | LLM классификация (152-ФЗ) |
| `SQLite` | Дедупликация, audit log |
| `Streamlit` | Веб-дашборд |
| `Bitrix24 REST API` | Создание сделок в CRM |

---

## Авторы

**Михаил Фадеев** — разработка модулей

Проект **«Почтовик»** · Стажировка Терра Интерн · Тимлид: Дмитрий Кравченко
