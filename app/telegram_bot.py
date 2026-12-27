"""Telegram bot for The Frame Manager: sending, daily report, admin alerts.

Incoming messages (questions, slash commands) are handled in telegram_chat.py.
"""
import logging
import os
from pathlib import Path
from urllib.request import urlopen, Request
import json
import sqlite3
import time
from html import escape

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / '.env')
log = logging.getLogger(__name__)

TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
# One or more recipients, comma-separated: TELEGRAM_CHAT_ID=111111,222222
CHAT_IDS = [c.strip() for c in os.getenv('TELEGRAM_CHAT_ID', '').split(',') if c.strip()]
# Who gets debug info and error alerts. Defaults to the first TELEGRAM_CHAT_ID (the owner).
ADMIN_CHAT_ID = os.getenv('TELEGRAM_ADMIN_CHAT_ID', '').strip() or (CHAT_IDS[0] if CHAT_IDS else '')
API = f'https://api.telegram.org/bot{TOKEN}'


def _send_one(text: str, cid: str):
    try:
        data = json.dumps({
            'chat_id': cid,
            'text': text,
            'parse_mode': 'HTML',
            'disable_web_page_preview': True,
        }).encode()
        req = Request(f'{API}/sendMessage', data=data, headers={'Content-Type': 'application/json'})
        urlopen(req, timeout=10)
    except Exception as e:
        # One failing recipient (e.g. blocked the bot) must not stop the others
        log.error(f'Telegram send to {cid} failed: {e}')


def send_message(text: str, chat_id: str = ''):
    """Send a message to chat_id, or to every TELEGRAM_CHAT_ID recipient if not given."""
    if not TOKEN:
        log.warning('Telegram bot token not set')
        return
    recipients = [chat_id] if chat_id else CHAT_IDS
    if not recipients:
        log.warning('Telegram chat ID not set')
        return
    for cid in recipients:
        _send_one(text, cid)


def send_admin(text: str):
    """Debug / technical message — admin only, never the other recipients."""
    if ADMIN_CHAT_ID:
        send_message(text, ADMIN_CHAT_ID)


def alert_admin(where: str, exc: BaseException):
    """Log an exception and tell the admin, instead of swallowing it silently."""
    log.error(f'{where} failed: {exc!r}')
    send_admin(f'🔧 <b>{escape(where)} failed</b>\n<code>{escape(repr(exc))[:600]}</code>')


TOP_N = 7
# GoPOS discount names (case-insensitive) that mark staff drinks / spoiled items
STAFF_DISCOUNTS = {'staff'}
WRITEOFF_DISCOUNTS = {'write-off'}
# Evening half price on bakery, from EVENING_FROM (Warsaw time)
EVENING_DISCOUNTS = {'50% cookie countdown'}
EVENING_FROM = '16:00'
BAKERY_CATEGORY = 'Bakery'
# The evening discount covers buns only (cakes, banana bread etc. keep longer)
BUNS = {'Bułka z makiem', 'Bułka z owocami', 'Cynamonka', 'Kardamonka'}
DRINK_CATEGORY = 'Coffee'
# Add-ons in the Coffee category (milk swaps, cups) cost less than this and aren't drinks
MIN_DRINK_PRICE = 5


def _merge(discounts: dict, names: set) -> dict:
    """Combine item stats of several discount names into one {item: {'qty','value',...}}."""
    merged = {}
    for n in names:
        for item, e in discounts.get(n, {}).items():
            m = merged.setdefault(item, {'qty': 0, 'value': 0.0, 'unit_price': e['unit_price']})
            m['qty'] += e['qty']
            m['value'] += e['value']
    return merged


def _is_drink(name: str, e: dict, categories: dict) -> bool:
    return categories.get(name) == DRINK_CATEGORY and e['unit_price'] >= MIN_DRINK_PRICE


def _item_list(items: dict) -> str:
    """'Cappuccino ×2, Brownie' — biggest first."""
    parts = []
    for name, e in sorted(items.items(), key=lambda kv: -kv[1]['qty']):
        q = int(e['qty']) if float(e['qty']).is_integer() else e['qty']
        parts.append(escape(name) + (f' ×{q}' if q != 1 else ''))
    return ', '.join(parts)


def _full_price_evening_buns(orders: list) -> dict:
    """Buns sold from EVENING_FROM with no price reduction: {item: {'qty'}}.
    closed_at is Warsaw local time."""
    result = {}
    for o in orders:
        if (o.get('closed_at') or '')[11:16] < EVENING_FROM:
            continue
        for it in o.get('items') or []:
            name = it.get('name') or (it.get('product') or {}).get('name')
            # GoPOS has a second product per bun with a trailing dot ('Kardamonka.')
            if it.get('status') != 'ACTIVE' or (name or '').rstrip('.') not in BUNS:
                continue
            paid = (it.get('total_price') or {}).get('amount', 0)
            if paid < (it.get('sub_total_price') or {}).get('amount', 0):
                continue
            result.setdefault(name, {'qty': 0})['qty'] += it.get('quantity', 1)
    return result


def _bakery_lines(orders: list, discounts: dict, categories: dict) -> list:
    """Evening bakery block: sold at 50%, buns sold at full price after 16:00, bakery written off."""
    written_off = {n: e for n, e in _merge(discounts, WRITEOFF_DISCOUNTS).items()
                   if categories.get(n) == BAKERY_CATEGORY}
    rows = [('50% off', _merge(discounts, EVENING_DISCOUNTS)),
            (f'Buns at full price after {EVENING_FROM}', _full_price_evening_buns(orders)),
            ('Written off', written_off)]
    if not any(items for _, items in rows):
        return []
    lines = ['', '🥐 <b>Bakery:</b>']
    for label, items in rows:
        qty = sum(e['qty'] for e in items.values())
        lines.append(f'  {label}: {qty:g}' + (f' — {_item_list(items)}' if items else ''))
    return lines


def _takeaway_line(t: dict) -> str:
    """'48% of orders, 38% of revenue (avg check 30 vs 45 zł)' from gopos_api.takeaway_stats.
    Dine-in = orders that are neither takeaway nor delivery."""
    n, rev = t['orders'], t['revenue']
    tn, trev = t['takeaway_orders'], t['takeaway_revenue']
    out = f'{100 * tn / n:.0f}% of orders, {100 * trev / rev:.0f}% of revenue' if rev else f'{100 * tn / n:.0f}% of orders'
    dn = n - tn - t.get('delivery_orders', 0)
    drev = rev - trev - t.get('delivery_revenue', 0)
    if tn and dn:
        out += f' (avg check {trev / tn:.0f} vs {drev / dn:.0f} zł dine-in)'
    return out


def _delivery_line(t: dict) -> str:
    """'2 orders, 218 zł (Glovo 2)' from gopos_api.takeaway_stats."""
    n = t['delivery_orders']
    out = f'{n} order{"s" if n != 1 else ""}, {t["delivery_revenue"]:,.0f} zł'
    sources = t.get('delivery_sources') or {}
    if sources:
        out += ' (' + ', '.join(f'{escape(s)} {c}' for s, c in sorted(sources.items(), key=lambda kv: -kv[1])) + ')'
    return out


def daily_report():
    """Generate and send daily sales report."""
    from app.db import get_db
    from app.gopos_api import warsaw_today

    today = warsaw_today()
    db = get_db()

    totals = db.execute('''
        SELECT COALESCE(SUM(total_money), 0) as revenue,
               COALESCE(SUM(quantity), 0) as items,
               COUNT(DISTINCT product_name) as products
        FROM sales WHERE date = ?
    ''', (today,)).fetchone()

    top = db.execute('''
        SELECT product_name, SUM(quantity) as qty, SUM(total_money) as rev
        FROM sales WHERE date = ?
        GROUP BY product_name ORDER BY rev DESC LIMIT ?
    ''', (today, TOP_N)).fetchall()

    try:  # pos_products is created by the first GoPOS product sync, not init_db
        categories = {r['product_name']: r['category']
                      for r in db.execute('SELECT product_name, category FROM pos_products')}
    except sqlite3.OperationalError:
        categories = {}

    try:
        last_sync = db.execute(
            'SELECT started_at, finished_at, status, message FROM sync_log ORDER BY id DESC LIMIT 1'
        ).fetchone()
    except sqlite3.OperationalError:
        last_sync = None

    db.close()

    # Build message
    lines = [
        f'☕ <b>The Frame — {today}</b>',
        '',
        f'💰 Revenue: <b>{totals["revenue"]:,.0f} zł</b>',
        f'📦 Items sold: {int(totals["items"])}',
        f'🍽 Products: {totals["products"]}',
    ]

    # Shift + discounts — live from GoPOS; the report must still go out if this fails
    staff, discounts, orders, gopos_error, takeaway = None, {}, None, None, None
    t0 = time.monotonic()
    try:
        from app import gopos_api
        orders = gopos_api.fetch_closed_orders(today, 'employee,promotions,items,items.product')
        staff = gopos_api.shift_staff(orders)
        discounts = gopos_api.discounted_items(orders)
        takeaway = gopos_api.takeaway_stats(orders)
    except Exception as e:
        log.warning(f'GoPOS shift/discount lookup failed: {e}')
        gopos_error = e
    gopos_secs = time.monotonic() - t0

    if staff:
        lines.append('')
        lines.append('👤 <b>Shift:</b>')
        for s in staff:
            lines.append(f'  {escape(s["name"])} — {s["first"]}–{s["last"]}, {s["orders"]} orders')

    if takeaway and takeaway['orders'] and takeaway['takeaway_orders']:
        lines.append('')
        lines.append(f'🥤 <b>Takeaway:</b> {_takeaway_line(takeaway)}')

    if takeaway and takeaway.get('delivery_orders'):
        if not takeaway['takeaway_orders']:
            lines.append('')
        lines.append(f'🛵 <b>Delivery:</b> {_delivery_line(takeaway)}')

    staff_items = _merge(discounts, STAFF_DISCOUNTS)
    if staff_items:
        drinks = {n: e for n, e in staff_items.items() if _is_drink(n, e, categories)}
        n_drinks = int(sum(e['qty'] for e in drinks.values()))
        value = sum(e['value'] for e in staff_items.values())
        lines.append('')
        lines.append(f'☕ <b>Staff drinks:</b> {n_drinks} — {value:,.0f} zł')
        if drinks:
            lines.append(f'  {_item_list(drinks)}')
        other = {n: e for n, e in staff_items.items()
                 if n not in drinks and categories.get(n) != DRINK_CATEGORY}
        if other:
            lines.append(f'  + {_item_list(other)}')

    writeoff = _merge(discounts, WRITEOFF_DISCOUNTS)
    if writeoff:
        qty = int(sum(e['qty'] for e in writeoff.values()))
        value = sum(e['value'] for e in writeoff.values())
        lines.append('')
        lines.append(f'🗑 <b>Write-off:</b> {qty} pcs — {value:,.0f} zł')
        lines.append(f'  {_item_list(writeoff)}')

    lines += _bakery_lines(orders or [], discounts, categories)

    if top:
        lines.append('')
        lines.append(f'🏆 <b>Top {TOP_N}:</b>')
        for i, t in enumerate(top, 1):
            lines.append(f'  {i}. {t["product_name"]} — {int(t["qty"])} pcs ({t["rev"]:,.0f} zł)')

    text = '\n'.join(lines)
    debug = _debug_footer(totals['revenue'], orders, gopos_error, gopos_secs, last_sync, discounts)
    if not CHAT_IDS:
        send_message(text)  # logs 'chat ID not set'
    for cid in CHAT_IDS:
        send_message(text + debug if cid == ADMIN_CHAT_ID else text, cid)
    log.info('Daily report sent to Telegram')


def _debug_footer(db_revenue, orders, gopos_error, gopos_secs, last_sync, discounts) -> str:
    """Admin-only tail, shown ONLY when something is wrong; empty string when all is healthy."""
    problems = []
    if gopos_error is not None:
        problems.append(f'GoPOS: <b>FAILED</b> after {gopos_secs:.1f}s — {escape(repr(gopos_error))[:200]}')
    else:
        paid = sum((o.get('total_price') or {}).get('amount', 0) for o in orders)
        diff = db_revenue - paid
        if abs(diff) >= 1:
            problems.append(f'⚠️ DB vs GoPOS: {db_revenue:,.0f} vs {paid:,.0f} zł (Δ {diff:+,.0f}) — '
                            f'webhook/sync missed something')
    if last_sync and last_sync['status'] != 'done':
        problems.append(f'last sync: <b>{escape(str(last_sync["status"]))}</b> @ '
                        f'{last_sync["finished_at"] or last_sync["started_at"]} — '
                        f'{escape((last_sync["message"] or "")[:150])}')
    if not problems:
        return ''
    return '\n\n🔧 <b>debug</b>\n' + '\n'.join(f'  {p}' for p in problems)
