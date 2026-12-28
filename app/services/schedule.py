"""Planned shifts from the "Shifts - The Frame" Google Sheet (all tabs, read-only).

Layout: a month block starts with 'December  2026' in column B and day numbers from column D;
below it one row per person: name in column B, under each day the hours or a mark
('опл', 'гп'); the column after the last day is the month total (ignored, we add up ourselves).
"""
import io
import os
import re
import time
from datetime import date

SHEET_ID = '15K2c9BO2VzIA-_sdSiY9ZoRe8wbS2c5bdQvfk94FqyY'
CACHE_S = 300
_MONTHS = ('january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september',
           'october', 'november', 'december')
_cache = [0.0, None]   # fetched_at, {date: [(name, hours | None, mark)]}


def parse(rows: list) -> dict:
    """{'YYYY-MM-DD': [(name, hours or None, mark)]}; a month with a header but no entries
    still has its days, with empty lists."""
    days, month = {}, None
    for row in rows:
        label = row[1].strip() if len(row) > 1 else ''
        header = re.fullmatch(r'([A-Za-z]+)\s+(\d{4})', label)
        if header and header[1].lower() in _MONTHS:
            month = (int(header[2]), _MONTHS.index(header[1].lower()) + 1)
            continue
        if not month or not label:
            continue
        for day in range(1, 32):
            try:
                key = date(*month, day).isoformat()
            except ValueError:
                break
            entries = days.setdefault(key, [])
            value = row[day + 2].strip() if len(row) > day + 2 else ''
            if not value:
                continue
            number = value.replace(' ', '').replace(',', '.')
            if re.fullmatch(r'\d+(\.\d+)?', number):
                entries.append((label, float(number), ''))
            else:
                entries.append((label, None, value[:80]))
    return days


def merge(tabs: list) -> dict:
    """Month blocks from every tab. A tab without the layout adds nothing; if the same person has
    the same day on two tabs, the tab further left wins."""
    days = {}
    for rows in tabs:
        for day, entries in parse(rows).items():
            have = days.setdefault(day, [])
            names = {e[0] for e in have}
            have.extend(e for e in entries if e[0] not in names)
    return days


def _tabs(xlsx: bytes) -> list:
    from openpyxl import load_workbook
    book = load_workbook(io.BytesIO(xlsx), read_only=True, data_only=True)
    return [[['' if c is None else str(c) for c in row] for row in ws.iter_rows(values_only=True)]
            for ws in book.worksheets]


def load() -> dict:
    if _cache[1] is None or time.time() - _cache[0] > CACHE_S:
        from app.gdrive_invoices import get_drive_service
        data = get_drive_service().files().export(
            fileId=os.getenv('SHIFTS_SHEET_ID', SHEET_ID),
            mimeType='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet').execute()
        _cache[:] = [time.time(), merge(_tabs(data))]
    return _cache[1]
