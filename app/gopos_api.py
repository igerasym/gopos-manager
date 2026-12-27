"""GoPos API client — replaces Playwright scraping."""
import logging
import os
import threading
from datetime import datetime, timedelta
from typing import Optional

import requests
from dotenv import load_dotenv
from pathlib import Path

from app.db import get_db

load_dotenv(Path(__file__).parent.parent / '.env')
log = logging.getLogger(__name__)

# API credentials (from .env)
GOPOS_CLIENT_ID = os.getenv('GOPOS_CLIENT_ID', '')
GOPOS_CLIENT_SECRET = os.getenv('GOPOS_CLIENT_SECRET', '')
GOPOS_ORG_ID = os.getenv('GOPOS_ORG_ID', '')
GOPOS_BASE_URL = 'https://app.gopos.io'

_token: Optional[str] = None
_token_expires: Optional[datetime] = None

# Business day: orders closed before 05:00 belong to the previous day. GoPOS
# closed_at is Warsaw local time. Used by the full sync AND the webhook.
BUSINESS_DAY_START_HOUR = 5


def business_date(closed_at: str) -> str:
    """'2026-11-06T01:30:00' -> '2026-11-05' (closed after midnight = previous day)."""
    dt = datetime.fromisoformat(closed_at)
    if dt.tzinfo is not None:
        from zoneinfo import ZoneInfo
        dt = dt.astimezone(ZoneInfo('Europe/Warsaw')).replace(tzinfo=None)
    if dt.hour < BUSINESS_DAY_START_HOUR:
        dt -= timedelta(days=1)
    return dt.strftime('%Y-%m-%d')


def warsaw_today() -> str:
    """Current business day in Warsaw (the container runs in UTC)."""
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo('Europe/Warsaw')).replace(tzinfo=None)
    if now.hour < BUSINESS_DAY_START_HOUR:
        now -= timedelta(days=1)
    return now.strftime('%Y-%m-%d')


def month_bounds(month: str) -> tuple:
    """'2026-12' -> ('2026-12-01', '2027-01-01'): first day and the first day after."""
    year, mon = int(month[:4]), int(month[5:7])
    nxt = f'{year + 1}-01-01' if mon == 12 else f'{year}-{mon + 1:02d}-01'
    return f'{month}-01', nxt


def get_token() -> str:
    """Get OAuth2 token (cached until expiry)."""
    global _token, _token_expires

    if _token and _token_expires and datetime.now() < _token_expires:
        return _token

    r = requests.post(f'{GOPOS_BASE_URL}/oauth/token', data={
        'grant_type': 'organization',
        'client_id': GOPOS_CLIENT_ID,
        'client_secret': GOPOS_CLIENT_SECRET,
        'organization_id': GOPOS_ORG_ID,
    }, timeout=15)
    r.raise_for_status()
    data = r.json()
    _token = data['access_token']
    # Token typically expires in 1 hour, refresh 5 min early
    expires_in = data.get('expires_in', 3600)
    _token_expires = datetime.now() + timedelta(seconds=expires_in - 300)
    log.info('GoPos API token obtained')
    return _token


def api_get(path: str, params: dict = None) -> dict:
    """Make authenticated GET request to GoPos API."""
    token = get_token()
    url = f'{GOPOS_BASE_URL}/api/v3/{GOPOS_ORG_ID}/{path}'
    r = requests.get(url, headers={'Authorization': f'Bearer {token}'}, params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def api_get_all(path: str, params: dict = None) -> list:
    """Get all pages from a paginated endpoint.

    GoPOS pages are 0-based (verified: page=0 and page=1 return different items;
    starting at 1 silently dropped the first 20 catalog items). The API rejects
    page >= 50 with 422, so stop before that.
    """
    params = dict(params or {})
    all_data = []
    page = 0
    while page < 50:
        params['page'] = page
        data = api_get(path, params)
        items = data.get('data', [])
        if not items:
            break
        all_data.extend(items)
        page += 1
    return all_data


# ─── Products & Categories ───


def sync_products():
    """Sync all products and categories from GoPos to pos_products table."""
    db = get_db()

    # Get categories
    cats_data = api_get('categories')
    categories = {c['id']: c['name'] for c in cats_data.get('data', [])}
    log.info(f'GoPos categories: {categories}')

    # Get all products
    items = api_get_all('items')
    log.info(f'GoPos products: {len(items)}')

    # Ensure pos_products table exists
    db.execute('''
        CREATE TABLE IF NOT EXISTS pos_products (
            product_name TEXT PRIMARY KEY,
            pos_kind TEXT NOT NULL DEFAULT 'unclassified',
            resale_ingredient_id INTEGER,
            category TEXT,
            classified_at TEXT,
            classified_by TEXT,
            gopos_item_id INTEGER,
            gopos_price REAL,
            gopos_group_id INTEGER,
            FOREIGN KEY (resale_ingredient_id) REFERENCES ingredients(id)
        )
    ''')

    now = datetime.now().isoformat()
    new_count = 0
    updated_count = 0

    for item in items:
        name = item.get('name', '').strip()
        if not name:
            continue

        category = categories.get(item.get('category_id'), None)
        price = item.get('price', {}).get('amount', 0)
        item_id = item.get('id')

        existing = db.execute('SELECT pos_kind, category FROM pos_products WHERE product_name = ?', (name,)).fetchone()

        if existing:
            # Update category and price from API (don't override manual pos_kind)
            db.execute('''
                UPDATE pos_products SET category = ?, gopos_item_id = ?, gopos_price = ?, gopos_group_id = ?
                WHERE product_name = ?
            ''', (category, item_id, price, item.get('item_group_id'), name))
            updated_count += 1
        else:
            # Auto-classify based on category
            pos_kind = _guess_pos_kind(category)
            db.execute('''
                INSERT INTO pos_products (product_name, pos_kind, category, classified_at, classified_by, gopos_item_id, gopos_price, gopos_group_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', (name, pos_kind, category, now, 'api', item_id, price, item.get('item_group_id')))
            new_count += 1

    db.commit()
    db.close()
    global _tax_rates_cache
    _tax_rates_cache = None  # catalog changed → re-read VAT rates on next order sync
    log.info(f'Products sync: {new_count} new, {updated_count} updated')
    return {'new': new_count, 'updated': updated_count, 'total': len(items)}


def _guess_pos_kind(category: str) -> str:
    """Guess pos_kind from GoPos category."""
    if not category:
        return 'unclassified'
    resale_categories = {'Beans', 'Ice Cream', 'Soft Drinks', 'Brewware'}
    if category in resale_categories:
        return 'resale'
    elif category in {'Coffee', 'Kitchen', 'Bakery', 'Bar'}:
        return 'prepared'
    return 'unclassified'


# ─── Sales Sync ───

_tax_rates_cache: Optional[dict] = None


def get_item_tax_rates(refresh: bool = False) -> dict:
    """{catalog item_id: VAT rate in %} — from GoPos items.tax_id → taxes.rate. Cached per process."""
    global _tax_rates_cache
    if _tax_rates_cache is None or refresh:
        rates = {t['id']: t.get('rate', 0) or 0 for t in api_get('taxes').get('data', [])}
        _tax_rates_cache = {i['id']: rates.get(i.get('tax_id'), 0) for i in api_get_all('items')}
    return _tax_rates_cache


def item_amounts(item: dict, order: dict, tax_rates: dict) -> dict:
    """Money fields for one order item, in the same meaning the sales table always had
    (and the old GoPos export used):

      total_money — paid, gross (incl. VAT), after discount
      net_total   — paid, net (excl. VAT)
      discount    — how much was discounted (gross)
      net_profit  — gross price before discount (legacy name, kept for consistency)

    NB: in the GoPos API `sub_total_price` is the price BEFORE discount and
    `total_price` the price AFTER it.
    """
    paid = (item.get('total_price') or {}).get('amount', 0)
    before = (item.get('sub_total_price') or {}).get('amount', 0)
    rate = tax_rates.get(item.get('item_id'))
    if rate is not None:
        net = paid / (1 + rate / 100)
    else:  # unknown catalog item: use the order's own net/gross ratio
        o_gross = (order.get('total_price') or {}).get('amount', 0)
        o_net = (order.get('total_price_net') or {}).get('amount', 0)
        net = paid * (o_net / o_gross) if o_gross else paid
    return {
        'total_money': paid,
        'net_total': round(net, 2),
        'discount': max(before - paid, 0),
        'net_profit': max(before, paid),
    }


# Modifier statuses that were sold with the parent item: ACTIVE = picked by the barista (milk,
# Iced, Decaf, syrup), INCLUDED = added automatically (To-go cup / box on a takeaway order).
SUB_ITEM_SOLD = ('ACTIVE', 'INCLUDED')


def _money(item: dict, key: str) -> float:
    return (item.get(key) or {}).get('amount', 0) or 0


# Sales line of the cup by the drink's size: GoPOS has one 'To-go cup' modifier for every size, so
# the size comes from the drink it is attached to. No size (and the cup rung up on its own) = medium,
# which keeps the GoPOS name. Each line name has its own recipe (cup + lid).
CUP_MARKER = 'to-go cup'
CUP_LINES = {'big': 'To-go cup big', 'small': 'To-go cup small'}


def cup_sizes() -> dict:
    """{product_name: 'big' | 'small'} as set in the tech cards."""
    db = get_db()
    try:
        return {r['product_name']: r['cup_size'] for r in db.execute(
            "SELECT product_name, cup_size FROM recipe_cards WHERE cup_size != ''")}
    finally:
        db.close()


def order_lines(order: dict, sizes: Optional[dict] = None) -> list:
    """The order's ACTIVE items with their modifiers (GoPOS `sub_items`) split out as lines of
    their own, so "Cappuccino + Milk oatmeal + To-go cup" becomes three sales lines.

    GoPOS puts modifiers inside the parent: the parent's prices INCLUDE them, a modifier's
    `quantity` is per one parent (Matcha Latte ×2 with "Milk coconut" ×1 = 2 milks, total 4 zł).
    The parent's paid amount is shared by the price before discount of each part, so a discount
    on the drink (Staff, write-off) covers its modifiers too and the lines add up to the parent.
    Each line is an item-like dict: name, item_id, quantity, status, sub_total_price, total_price.
    """
    lines = []
    for it in order.get('items') or []:
        if it.get('status') != 'ACTIVE':
            continue
        qty = it.get('quantity', 1) or 1
        subs = [s for s in it.get('sub_items') or [] if s.get('status') in SUB_ITEM_SOLD]
        if not subs:
            lines.append(it)
            continue
        before, paid = _money(it, 'sub_total_price'), _money(it, 'total_price')
        sub_before = sum(_money(s, 'sub_total_price') for s in subs)
        parts = [(it, max(before - sub_before, 0), qty)]
        parts += [(s, _money(s, 'sub_total_price'), (s.get('quantity', 1) or 1) * qty) for s in subs]
        for src, part_before, part_qty in parts:
            part_paid = round(paid * part_before / before, 2) if before else 0
            name = src.get('name')
            if src is not it and (name or '').lower() == CUP_MARKER:
                name = CUP_LINES.get((sizes or {}).get(it.get('name')), name)
            lines.append({'name': name, 'item_id': src.get('item_id'), 'quantity': part_qty,
                          'status': 'ACTIVE', 'sub_total_price': {'amount': round(part_before, 2)},
                          'total_price': {'amount': part_paid}})
    return lines


def order_item_amounts(order: dict, tax_rates: dict, sizes: Optional[dict] = None) -> list:
    """[(line, amounts)] for the order's ACTIVE items and their modifiers (`order_lines`), with net
    values that add up to the order's own total_price_net: lines whose VAT rate is unknown
    (variants/modifiers not in the catalog) share whatever net is left after the known lines,
    pro rata to what was paid.
    """
    active = order_lines(order, sizes)
    rows = [(it, item_amounts(it, order, tax_rates)) for it in active]
    unknown = [(it, a) for it, a in rows if it.get('item_id') not in tax_rates]
    order_net = (order.get('total_price_net') or {}).get('amount')
    if unknown and order_net is not None:
        known_net = sum(a['net_total'] for it, a in rows if it.get('item_id') in tax_rates)
        unknown_paid = sum(a['total_money'] for _, a in unknown)
        residual = max(order_net - known_net, 0)
        for _, a in unknown:
            a['net_total'] = round(residual * a['total_money'] / unknown_paid, 2) if unknown_paid else 0
    return rows


def sync_orders_for_date(date_str: str, orders: Optional[list] = None) -> int:
    """Sync all closed orders for a given date into sales table.

    Uses closed_at filter with the business day (05:00 → next day 05:00, the same
    cutoff as business_date()). The day's rows are REPLACED, not merged, so orders
    voided/refunded after the webhook counted them drop out.
    Returns number of products imported. `orders`: the day's orders already fetched (with at
    least items,items.product), so a full day sync reads GoPOS once; None = fetch them here.
    """
    all_orders = fetch_closed_orders(date_str, 'items,items.product') if orders is None else orders

    log.info(f'Got {len(all_orders)} orders for {date_str}')

    tax_rates = get_item_tax_rates()
    sizes = cup_sizes()

    # Aggregate sales by product name
    sales_agg = {}  # product_name → {quantity, total_money, net_total, discount, net_profit}
    for order in all_orders:
        for item, a in order_item_amounts(order, tax_rates, sizes):
            name = item.get('name')
            if not name:
                continue

            s = sales_agg.setdefault(name, {'quantity': 0, 'total_money': 0, 'net_total': 0,
                                            'discount': 0, 'net_profit': 0})
            s['quantity'] += item.get('quantity', 1)
            for k, v in a.items():
                s[k] += v

    # Replace the whole day atomically. processed_orders is rewritten too, so a
    # late/retried webhook for any of these orders is ignored.
    db = get_db()
    if not all_orders:
        had = db.execute('SELECT COUNT(*) FROM sales WHERE date = ?', (date_str,)).fetchone()[0]
        if had:
            # An empty answer for a day that already has sales is far more likely an
            # API hiccup than a day with zero orders: keep what we have.
            db.close()
            log.warning(f'GoPos returned no orders for {date_str} but DB has {had} rows; kept')
            return 0
    try:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM sales WHERE date = ?', (date_str,))
        db.execute('DELETE FROM processed_orders WHERE date = ?', (date_str,))
        for product_name, s in sales_agg.items():
            db.execute('''
                INSERT INTO sales (date, product_name, quantity, total_money, net_total, discount, net_profit)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (date_str, product_name, s['quantity'], s['total_money'],
                  round(s['net_total'], 2), s['discount'], s['net_profit']))
        db.executemany(
            'INSERT OR REPLACE INTO processed_orders (order_id, date) VALUES (?, ?)',
            [(str(o['id']), date_str) for o in all_orders if o.get('id') is not None])
        _save_takeaway(db, date_str, all_orders)
        mark_refreshed(db)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    log.info(f'Imported {len(sales_agg)} products for {date_str} ({len(all_orders)} orders)')
    return len(sales_agg)


# ─── High-level sync functions ───

# One read of a day's orders serves both the sales sync (items) and the write-off log (promotions).
DAY_SYNC_INCLUDE = 'items,items.product,promotions'


def _sync_day(date_str: str) -> int:
    """Sales, stock deduction and write-offs for one business day, reading GoPOS once."""
    orders = fetch_closed_orders(date_str, DAY_SYNC_INCLUDE)
    count = sync_orders_for_date(date_str, orders)
    _deduct_inventory(date_str)
    sync_writeoffs_for_date(date_str, orders)
    return count


def sync_today():
    """Sync today's sales + products."""
    sync_id = _start_sync_log('API sync today')
    try:
        sync_products()
        today = warsaw_today()
        count = _sync_day(today)
        _finish_sync_log(sync_id, 'done', f'Synced {today}: {count} products via API')
        return count
    except Exception as e:
        _finish_sync_log(sync_id, 'error', str(e)[:200])
        raise


# Wall-clock time (Warsaw, 'HH:MM') of the last successful intraday refresh; None until the
# first one after a restart. Read by the Telegram chat to say how fresh today's numbers are.
LAST_INTRADAY_SYNC: Optional[str] = None
LAST_INTRADAY_DAY: Optional[str] = None   # business day that refresh belongs to
_intraday_lock = threading.Lock()


def sync_intraday() -> Optional[int]:
    """Refresh TODAY's sales only, so dashboard and bot are not empty until the evening sync.

    The webhook that should deliver orders live is not reliably connected, and the full sync
    runs once a day (19:00 UTC). This replaces today's rows in `sales` from the API. It does not
    deduct stock or log write-offs (the evening sync does both, and re-syncing the day is
    idempotent), and it skips silently when a previous run is still going.
    """
    global LAST_INTRADAY_SYNC, LAST_INTRADAY_DAY
    if not _intraday_lock.acquire(blocking=False):
        return None
    try:
        day = warsaw_today()
        count = sync_orders_for_date(day)
        from zoneinfo import ZoneInfo
        LAST_INTRADAY_SYNC = datetime.now(ZoneInfo('Europe/Warsaw')).strftime('%H:%M')
        LAST_INTRADAY_DAY = day
        return count
    finally:
        _intraday_lock.release()


REFRESHED_KEY = 'sales_refreshed_at'


def mark_refreshed(db) -> None:
    """Remember (in the DB, so it survives restarts) that sales data was just refreshed.

    Call it inside the transaction that writes sales: a full/intraday sync and every order that
    arrives by webhook. Never raises: a label must not break a sync."""
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo('UTC')).strftime('%Y-%m-%d %H:%M:%S')
        db.execute('INSERT INTO app_state (key, value) VALUES (?, ?) '
                   'ON CONFLICT(key) DO UPDATE SET value = excluded.value', (REFRESHED_KEY, now))
    except Exception as e:  # table missing on an old DB, locked, ...
        log.warning(f'mark_refreshed failed: {e}')


def last_refreshed_utc(db=None) -> Optional[datetime]:
    """UTC time of the last mark_refreshed(), or None."""
    own = db is None
    try:
        db = db or get_db()
        row = db.execute('SELECT value FROM app_state WHERE key = ?', (REFRESHED_KEY,)).fetchone()
    except Exception:
        return None
    finally:
        if own and db is not None:
            db.close()
    try:
        return datetime.strptime(row[0], '%Y-%m-%d %H:%M:%S') if row else None
    except ValueError:
        return None


def today_refreshed_at() -> Optional[str]:
    """Warsaw 'HH:MM' of the last refresh of today's sales, or None if unknown.

    The hourly refresh keeps it in RAM; after a restart, fall back to the last finished
    sync_log row for today (the 19:00 UTC full sync writes 'Synced <date>: ...').
    """
    today = warsaw_today()
    from zoneinfo import ZoneInfo
    stored = last_refreshed_utc()
    if stored:
        local = stored.replace(tzinfo=ZoneInfo('UTC')).astimezone(ZoneInfo('Europe/Warsaw'))
        if business_date(local.strftime('%Y-%m-%dT%H:%M:%S')) == today:
            return local.strftime('%H:%M')
    if LAST_INTRADAY_SYNC and LAST_INTRADAY_DAY == today:
        return LAST_INTRADAY_SYNC
    try:
        db = get_db()
        row = db.execute(
            "SELECT finished_at FROM sync_log WHERE status = 'done' AND message LIKE ? "
            "ORDER BY id DESC LIMIT 1", (f'Synced {today}:%',)).fetchone()
        db.close()
    except Exception:
        return None
    if not row or not row[0]:
        return None
    from zoneinfo import ZoneInfo
    utc = datetime.strptime(row[0], '%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo('UTC'))
    return utc.astimezone(ZoneInfo('Europe/Warsaw')).strftime('%H:%M')


def sync_date(date_str: str):
    """Sync a single date."""
    sync_id = _start_sync_log(f'API sync {date_str}')
    try:
        sync_products()
        count = _sync_day(date_str)
        _finish_sync_log(sync_id, 'done', f'Synced {date_str}: {count} products via API')
        return count
    except Exception as e:
        _finish_sync_log(sync_id, 'error', str(e)[:200])
        raise


def sync_range(date_from: str, date_to: str):
    """Sync a range of dates."""
    sync_id = _start_sync_log(f'API sync {date_from} → {date_to}')
    try:
        sync_products()
        start = datetime.strptime(date_from, '%Y-%m-%d')
        end = datetime.strptime(date_to, '%Y-%m-%d')
        total = 0
        current = start
        while current <= end:
            date_str = current.strftime('%Y-%m-%d')
            total += _sync_day(date_str)
            current += timedelta(days=1)
        _finish_sync_log(sync_id, 'done', f'Synced {date_from} → {date_to}: {total} products via API')
        return total
    except Exception as e:
        _finish_sync_log(sync_id, 'error', str(e)[:200])
        raise


def resync_sales(date_from: str, date_to: str) -> int:
    """Re-import sales money fields for a date range WITHOUT touching inventory.

    Safe to re-run: rows are upserted per (date, product). Unlike sync_range() it does
    not call deduct_inventory, so stock is not deducted a second time.
    """
    sync_id = _start_sync_log(f'API resync sales {date_from} → {date_to}')
    try:
        current = datetime.strptime(date_from, '%Y-%m-%d')
        end = datetime.strptime(date_to, '%Y-%m-%d')
        days = 0
        while current <= end:
            sync_orders_for_date(current.strftime('%Y-%m-%d'))
            days += 1
            current += timedelta(days=1)
        _finish_sync_log(sync_id, 'done', f'Resynced sales {date_from} → {date_to}: {days} days via API')
        return days
    except Exception as e:
        _finish_sync_log(sync_id, 'error', str(e)[:200])
        raise


def _deduct_inventory(date_str: str):
    """Deduct ingredients from inventory based on sales and recipes."""
    from app.gopos_sync import deduct_inventory
    deduct_inventory(date_str)


# Write-off promotion names from GoPos (case-insensitive)
WRITEOFF_PROMOTION_NAMES = {'write-off'}


def sync_writeoffs_for_date(date_str: str, orders: Optional[list] = None):
    """Extract write-off orders from GoPos for the given date and log them in wastage.

    GoPos write-offs are orders where a promotion named 'write-off' was applied,
    dropping total_price to 0. `orders`: the day's orders already fetched WITH promotions
    (see DAY_SYNC_INCLUDE); None = fetch them here.

    Wastage rows are keyed by (date, product_name, source='gopos') — so re-running
    is safe: DELETE + INSERT in one transaction, same as the sales sync.
    """
    all_orders = fetch_closed_orders(date_str, DAY_SYNC_INCLUDE) if orders is None else orders

    sizes = cup_sizes()

    # Find write-off orders
    writeoff_agg = {}  # product_name → quantity
    for order in all_orders:
        promo_names = {(p.get('name') or '').strip().lower() for p in order.get('promotions') or []}
        if not promo_names.intersection(WRITEOFF_PROMOTION_NAMES):
            continue
        for item in order_lines(order, sizes):  # modifiers (milk, Iced, ...) of a written-off drink count too
            name = (item.get('name') or '').strip()
            if not name:
                continue
            paid = (item.get('total_price') or {}).get('amount', 0)
            # Only count items that were actually zeroed out (total_price = 0 or discounted to 0)
            if paid > 0:
                continue
            qty = item.get('quantity', 1)
            writeoff_agg[name] = writeoff_agg.get(name, 0) + qty

    if not writeoff_agg:
        log.info(f'No write-offs for {date_str}')
        return 0

    db = get_db()
    try:
        db.execute('BEGIN IMMEDIATE')
        db.execute("DELETE FROM wastage WHERE date = ? AND source = 'gopos'", (date_str,))
        for product_name, qty in writeoff_agg.items():
            db.execute(
                "INSERT INTO wastage (date, product_name, quantity, reason, source) VALUES (?, ?, ?, 'write-off', 'gopos')",
                (date_str, product_name, qty)
            )
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    log.info(f'Write-offs for {date_str}: {len(writeoff_agg)} products')
    return len(writeoff_agg)


def _start_sync_log(message=''):
    db = get_db()
    cur = db.execute(
        'INSERT INTO sync_log (started_at, status, message) VALUES (?, ?, ?)',
        (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'running', message)
    )
    sync_id = cur.lastrowid
    db.commit()
    db.close()
    return sync_id


def _finish_sync_log(sync_id, status='done', message=''):
    db = get_db()
    db.execute(
        'UPDATE sync_log SET finished_at = ?, status = ?, message = ? WHERE id = ?',
        (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), status, message, sync_id)
    )
    db.commit()
    db.close()


def fetch_closed_orders(date_str: str, include: str) -> list:
    """All closed orders of a business day (05:00 → next day 05:00)."""
    next_day = (datetime.strptime(date_str, '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')
    result = []
    page = 0
    while page < 50:  # GoPos rejects page >= 50 (422)
        orders = api_get('orders', {
            'closed_at_from': f'{date_str}T{BUSINESS_DAY_START_HOUR:02d}:00:00',
            'closed_at_to': f'{next_day}T{BUSINESS_DAY_START_HOUR:02d}:00:00',
            'status': 'CLOSED',
            'include': include,
            'size': 100,
            'page': page,
        }).get('data', [])
        if not orders:
            break
        result.extend(orders)
        page += 1
    return result


def shift_staff(orders: list) -> list:
    """Who worked, from the employee logged in on each order.

    Returns [{'name', 'orders', 'first', 'last'}] sorted by first order time,
    'first'/'last' = HH:MM of the first/last closed order.
    """
    staff = {}
    for o in orders:
        name = (o.get('employee') or {}).get('name') or '—'
        t = (o.get('closed_at') or '')[11:16]
        s = staff.setdefault(name, {'name': name, 'orders': 0, 'first': t, 'last': t})
        s['orders'] += 1
        if t and (not s['first'] or t < s['first']):
            s['first'] = t
        if t > s['last']:
            s['last'] = t
    return sorted(staff.values(), key=lambda s: s['first'] or '99:99')


# How an order left the café: 'delivery', 'takeaway' or 'dine_in'.
# - Delivery: an order from a delivery platform (`source` Glovo, Wolt, ...: everything rung up on
#   the POS has source 'GoPOS'), or bill type DELIVERY ("Dostawa"). Glovo orders arrive as DINE_IN.
# - Takeaway: bill type PICK_UP ("Na wynos", in use since 2026-12-07), or a To-go cup / box on the
#   order, as an item or as a modifier (until 2026-12-07 every order was DINE_IN and the cup was the
#   only sign). A pastry in a bag on a dine-in bill without a box still counts as dine-in.
TAKEAWAY_ITEM_MARKERS = ('to-go cup', 'to-go box')
TAKEAWAY_ORDER_TYPES = ('PICK_UP', 'TAKE_AWAY', 'TAKEAWAY')
DELIVERY_ORDER_TYPES = ('DELIVERY',)
POS_SOURCES = ('', 'GOPOS')


def delivery_source(order: dict) -> Optional[str]:
    """The delivery platform ('Glovo', 'Wolt', ...) or 'Dostawa' for a delivery bill; None otherwise."""
    src = (order.get('source') or '').strip()
    if src.upper() not in POS_SOURCES:
        return src
    if (order.get('type') or '').upper() in DELIVERY_ORDER_TYPES:
        return 'Dostawa'
    return None


def _has_takeaway_marker(order: dict) -> bool:
    for it in order.get('items') or []:
        if it.get('status') != 'ACTIVE':
            continue
        names = [it.get('name') or (it.get('product') or {}).get('name') or '']
        names += [s.get('name') or '' for s in it.get('sub_items') or [] if s.get('status') in SUB_ITEM_SOLD]
        if any(m in n.lower() for n in names for m in TAKEAWAY_ITEM_MARKERS):
            return True
    return False


def order_channel(order: dict) -> str:
    if delivery_source(order):
        return 'delivery'
    if (order.get('type') or '').upper() in TAKEAWAY_ORDER_TYPES or _has_takeaway_marker(order):
        return 'takeaway'
    return 'dine_in'


def is_takeaway(order: dict) -> bool:
    return order_channel(order) == 'takeaway'


def takeaway_stats(orders: list) -> dict:
    """Dine-in / takeaway / delivery split of closed orders (needs items included).

    Returns {'orders', 'revenue', 'takeaway_orders', 'takeaway_revenue', 'delivery_orders',
    'delivery_revenue', 'delivery_sources': {platform: orders}}, revenue = paid, gross.
    Dine-in = everything else.
    """
    r = {'orders': 0, 'revenue': 0.0, 'takeaway_orders': 0, 'takeaway_revenue': 0.0,
         'delivery_orders': 0, 'delivery_revenue': 0.0, 'delivery_sources': {}}
    for o in orders:
        paid = (o.get('total_price') or {}).get('amount', 0)
        r['orders'] += 1
        r['revenue'] += paid
        channel = order_channel(o)
        if channel == 'takeaway':
            r['takeaway_orders'] += 1
            r['takeaway_revenue'] += paid
        elif channel == 'delivery':
            r['delivery_orders'] += 1
            r['delivery_revenue'] += paid
            src = delivery_source(o)
            r['delivery_sources'][src] = r['delivery_sources'].get(src, 0) + 1
    return r


def _save_takeaway(db, date_str: str, orders: list):
    """Store the day's dine-in / takeaway / delivery split (needs the orders loaded with their items)."""
    t = takeaway_stats(orders)
    db.execute(
        'INSERT OR REPLACE INTO daily_takeaway (date, orders, revenue, takeaway_orders, takeaway_revenue, '
        'delivery_orders, delivery_revenue) VALUES (?, ?, ?, ?, ?, ?, ?)',
        (date_str, t['orders'], round(t['revenue'], 2), t['takeaway_orders'], round(t['takeaway_revenue'], 2),
         t['delivery_orders'], round(t['delivery_revenue'], 2)))


def backfill_takeaway(date_from: str, date_to: str) -> int:
    """Fill daily_takeaway for past days from GoPOS. Touches nothing else (sales, stock). Returns days."""
    cur = datetime.strptime(date_from, '%Y-%m-%d')
    end = datetime.strptime(date_to, '%Y-%m-%d')
    days = 0
    while cur <= end:
        d = cur.strftime('%Y-%m-%d')
        orders = fetch_closed_orders(d, 'items,items.product')
        if orders:  # an empty answer is more likely an API hiccup than a day without orders
            db = get_db()
            try:
                _save_takeaway(db, d, orders)
                db.commit()
            finally:
                db.close()
            days += 1
        cur += timedelta(days=1)
    return days


def discounted_items(orders: list) -> dict:
    """Items sold under each discount: {discount_name_lower: {item_name: {'qty', 'value', 'unit_price'}}}.

    Only items whose price was actually reduced count. 'value' = zł given away
    (sub_total_price − total_price; in GoPos sub_total is the pre-discount price).
    """
    result = {}
    for o in orders:
        names = {(p.get('name') or '').strip().lower() for p in o.get('promotions') or []}
        names.discard('')
        if not names:
            continue
        for it in o.get('items', []):
            if it.get('status') != 'ACTIVE':
                continue
            full = (it.get('sub_total_price') or {}).get('amount', 0)
            paid = (it.get('total_price') or {}).get('amount', 0)
            if paid >= full:
                continue
            item_name = it.get('name') or (it.get('product') or {}).get('name') or '?'
            for n in names:
                e = result.setdefault(n, {}).setdefault(
                    item_name, {'qty': 0, 'value': 0.0,
                                'unit_price': (it.get('base_unit_price') or {}).get('amount', 0)})
                e['qty'] += it.get('quantity', 1)
                e['value'] += full - paid
    return result


def _mask_token(text) -> str:
    """The webhook URL carries ?token=<secret>: never let it reach a log line."""
    import re
    return re.sub(r'(token=)[^&\s"\']*', r'\1***', str(text))


def register_webhook(callback_url: str):
    """Register a webhook in GoPos to receive real-time notifications."""
    token = get_token()
    url = f'{GOPOS_BASE_URL}/api/v3/{GOPOS_ORG_ID}/webhooks'

    # Check if webhook already registered
    r = requests.get(url, headers={'Authorization': f'Bearer {token}'}, timeout=15)
    if r.status_code == 200:
        existing = r.json().get('data', [])
        for wh in existing:
            if wh.get('url') == callback_url:
                log.info(f'Webhook already registered: {_mask_token(callback_url)}')
                return wh

    # Register new webhook
    payload = {
        'url': callback_url,
        'name': 'The Frame Manager sync',
        'resource_type': 'ORDER',
    }
    r = requests.post(url, headers={
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
    }, json=payload, timeout=15)

    if r.status_code in (200, 201):
        log.info(f'Webhook registered: {_mask_token(callback_url)}')
        return r.json()
    else:
        log.warning(f'Webhook registration failed: {r.status_code} {_mask_token(r.text[:200])}')
        return None
