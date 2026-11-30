from pathlib import Path
from datetime import date
import re


def protocol_title(text):
    text = " ".join(text.lower().split()).translate(str.maketrans(dict.fromkeys("\u00ad‐‑‒–—", "-")))
    month_names = (
        "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
    )
    months = "|".join(month_names)
    dates = []
    for match in re.finditer(
        rf"[«\"]?(\d{{1,2}})[»\"]?(?:\s*[./-]\s*|\s+)(\d{{1,2}}|{months})(?:\s*[./-]\s*|\s+)(\d{{4}}|\d{{2}})\b",
        text,
    ):
        day, month, year = match.groups()
        month = int(month) if month.isdigit() else month_names.index(month) + 1
        try:
            value = date(int(year) + (2000 if len(year) == 2 else 0), month, int(day))
        except ValueError:
            continue
        dates.append((match, value))
    for number in re.finditer(
        r"(?:№|\bno\.?|\bn[°º.]?|номер|протокол\s+)\s*((?=[\w/-]*\d)\w+(?:[/-]\w+)*)", text, re.I
    ):
        nearby = [
            (max(0, m.start() - number.end(), number.start() - m.end()), d)
            for m, d in dates
            if m.start() >= number.end() or m.end() <= number.start()
        ]
        if nearby:
            distance, value = min(nearby)
            if distance <= 90:
                identifier = safe_name(number.group(1).upper().replace("/", "-"), 50)
                return f"Протокол № {identifier} от {value:%d.%m.%Y}"


def safe_name(value: str, max_length: int = 85) -> str:
    text = re.sub(r'[\\/*?:"<>|;\x00-\x1f]', " ", str(value))
    return re.sub(r"\s+", " ", text).strip(" .")[:max_length].rstrip(" .")


def trim_stem_bytes(stem: str, max_bytes: int = 220) -> str:
    """Ограничивает длину будущего имени с учётом UTF-8 и суффиксов."""
    while len(stem.encode("utf-8")) > max_bytes:
        stem = stem[:-1]
    return stem.rstrip(" ._-") or "card"


def card_name(filename, fio, qualification, expiry, document_type, used):
    if fio:
        parts = [safe_name(fio, 65), safe_name(qualification or "", 55)]
        if expiry:
            parts.append(expiry.strftime("до_%d.%m.%Y"))
        base = "_".join(filter(None, parts))
    else:
        base = Path(filename).stem + "_без_ФИО"
    tail = "_" + safe_name(document_type, 50) if document_type else ""
    index = 1
    while True:
        suffix = (f"_{index}" if index > 1 else "") + tail
        name = trim_stem_bytes(base, 245 - len(suffix.encode("utf8"))) + suffix + ".pdf"
        if name.casefold() not in used:
            used.add(name.casefold())
            return name
        index += 1
