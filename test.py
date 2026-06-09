import re, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv
load_dotenv()

from email_loader import load_emails
from email_parser import _get_body, _split_fwd

emails = load_emails(unseen_only=False)

# Берём uid=9
msg9 = next(m for m in emails if m.uid == "9")
body = _get_body(msg9)
wrapper, original = _split_fwd(body)

# Печатаем первые 300 символов в repr — видим все спецсимволы
print("=== REPR первых 300 символов original ===")
print(repr(original[:300]))

# Ищем паттерн 1
pattern1 = re.search(
    r'((?:[А-ЯЁA-Z][а-яёa-zA-Z]+(?:\s+[А-ЯЁA-Z]?[а-яёa-zA-Z]+){1,3}))'
    r'\s*\(\s*([^@\s]+@[^@\s]+\.[^)\s]+)\s*\)',
    original
)

if pattern1:
    print("\nПаттерн 1 сработал!")
    print("Имя:  ", repr(pattern1.group(1)))
    print("Email:", repr(pattern1.group(2)))
else:
    print("\nПаттерн 1 НЕ сработал")
    idx = original.find("Oleg")
    if idx >= 0:
        print("Фрагмент вокруг 'Oleg':", repr(original[idx:idx+60]))
    else:
        print("Слово 'Oleg' вообще не найдено в тексте!")