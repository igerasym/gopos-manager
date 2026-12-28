"""Read-only data tools for the Telegram chat bot.

Every tool only SELECTs, caps its rows and returns a small JSON-able dict. Cost, profit and
expense figures are `finance` tools: only chats listed as finance chats can use them (the web
app shows prices and costs to admins only, the bot keeps the same line).

Product names, ingredient names and the like come from POS and vendor invoices, so they are
untrusted text; the chat module tells the model to treat tool output as data.
"""
import json
import re
from datetime import date

from app.db import get_db

MAX_DAYS = 400          # longest range a tool will aggregate
MAX_DAILY_ROWS = 62     # day-by-day output cap
MAX_PRODUCTS = 15
WEEKDAYS_UA = ['понеділок', 'вівторок', 'середа', 'четвер', "п'ятниця", 'субота', 'неділя']

_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_MONTH_RE = re.compile(r'^\d{4}-\d{2}$')


def _day(value, name='date') -> str:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ValueError(f'{name} must be YYYY-MM-DD')
    date.fromisoformat(value)  # rejects 2026-02-31
    return value


def _range(args: dict, today: str) -> tuple:
    d_from = _day(args.get('date_from') or today, 'date_from')
    d_to = _day(args.get('date_to') or d_from, 'date_to')
    if d_from > d_to:
        raise ValueError('date_from is after date_to')
    if (date.fromisoformat(d_to) - date.fromisoformat(d_from)).days >= MAX_DAYS:
        raise ValueError(f'range is longer than {MAX_DAYS} days')
    return d_from, d_to


def _month(args: dict, today: str) -> str:
    m = args.get('month') or today[:7]
    if not isinstance(m, str) or not _MONTH_RE.match(m) or not 1 <= int(m[5:]) <= 12:
        raise ValueError('month must be YYYY-MM')
    return m


def _limit(args: dict, default: int, cap: int) -> int:
    try:
        n = int(args.get('limit', default))
    except (TypeError, ValueError):
        n = default
    return max(1, min(n, cap))


def _r(x, nd=2):
    return round(float(x or 0), nd)


def _freshness(d_to: str, today: str) -> dict:
    """Extra fields when a range reaches the running business day: its figures are partial."""
    if d_to < today:
        return {}
    from app import gopos_api
    return {
        'includes_today_still_running': True,
        'today_last_refreshed_warsaw': gopos_api.today_refreshed_at(),
        'note': 'The business day is still running (it ends at 05:00 Warsaw). Its sales are '
                'refreshed about once an hour 07:15-22:15 and by the 20:00/21:00 full sync; the '
                'morning re-sync (about 05:30-06:30) makes the day final. Say the figures are as of '
                'the refresh time and are not the final day total.',
    }


# ── tools ──

def sales_summary(args: dict, today: str) -> dict:
    d_from, d_to = _range(args, today)
    db = get_db()
    try:
        r = db.execute('''
            SELECT COALESCE(SUM(total_money),0) revenue, COALESCE(SUM(net_total),0) net,
                   COALESCE(SUM(discount),0) discounts, COALESCE(SUM(quantity),0) items,
                   COUNT(DISTINCT date) days
            FROM sales WHERE date BETWEEN ? AND ?''', (d_from, d_to)).fetchone()
    finally:
        db.close()
    return {
        'date_from': d_from, 'date_to': d_to,
        'revenue_gross_zl': _r(r['revenue']), 'revenue_net_of_vat_zl': _r(r['net']),
        'discounts_zl': _r(r['discounts']), 'items_sold': _r(r['items'], 0),
        'days_with_sales': r['days'],
        'avg_revenue_per_sales_day_zl': _r(r['revenue'] / r['days']) if r['days'] else None,
        **_freshness(d_to, today),
    }


def daily_revenue(args: dict, today: str) -> dict:
    d_from, d_to = _range(args, today)
    db = get_db()
    try:
        rows = db.execute('''
            SELECT date, SUM(total_money) revenue, SUM(quantity) items
            FROM sales WHERE date BETWEEN ? AND ? GROUP BY date ORDER BY date''',
                          (d_from, d_to)).fetchall()
    finally:
        db.close()
    truncated = len(rows) > MAX_DAILY_ROWS
    rows = rows[-MAX_DAILY_ROWS:]
    return {
        'days': [{'date': r['date'], 'weekday': WEEKDAYS_UA[date.fromisoformat(r['date']).weekday()],
                  'revenue_zl': _r(r['revenue']), 'items': _r(r['items'], 0)} for r in rows],
        'truncated_to_last_days': MAX_DAILY_ROWS if truncated else None,
        **_freshness(d_to, today),
    }


def weekday_averages(args: dict, today: str) -> dict:
    d_from, d_to = _range(args, today)
    db = get_db()
    try:
        rows = db.execute('''
            SELECT date, SUM(total_money) revenue FROM sales
            WHERE date BETWEEN ? AND ? GROUP BY date''', (d_from, d_to)).fetchall()
    finally:
        db.close()
    buckets = {i: [] for i in range(7)}
    for r in rows:
        buckets[date.fromisoformat(r['date']).weekday()].append(r['revenue'] or 0)
    return {'date_from': d_from, 'date_to': d_to, 'weekdays': [
        {'weekday': WEEKDAYS_UA[i], 'days': len(v), 'avg_revenue_zl': _r(sum(v) / len(v)) if v else None}
        for i, v in buckets.items()]}


def top_products(args: dict, today: str) -> dict:
    d_from, d_to = _range(args, today)
    by = args.get('by', 'revenue')
    if by not in ('revenue', 'quantity'):
        raise ValueError("by must be 'revenue' or 'quantity'")
    order = 'SUM(total_money)' if by == 'revenue' else 'SUM(quantity)'
    n = _limit(args, 7, MAX_PRODUCTS)
    db = get_db()
    try:
        rows = db.execute(f'''
            SELECT product_name, SUM(quantity) qty, SUM(total_money) revenue
            FROM sales WHERE date BETWEEN ? AND ?
            GROUP BY product_name ORDER BY {order} DESC LIMIT ?''', (d_from, d_to, n)).fetchall()
    finally:
        db.close()
    return {'date_from': d_from, 'date_to': d_to, 'ranked_by': by, 'products': [
        {'product': r['product_name'], 'quantity': _r(r['qty'], 0), 'revenue_zl': _r(r['revenue'])}
        for r in rows], **_freshness(d_to, today)}


def product_sales(args: dict, today: str) -> dict:
    d_from, d_to = _range(args, today)
    name = str(args.get('product') or '').strip()
    if not name:
        raise ValueError('product is required')
    db = get_db()
    try:
        rows = db.execute('''
            SELECT product_name, SUM(quantity) qty, SUM(total_money) revenue, SUM(discount) discount
            FROM sales WHERE date BETWEEN ? AND ? AND instr(lower(product_name), lower(?)) > 0
            GROUP BY product_name ORDER BY SUM(total_money) DESC LIMIT 10''',
                          (d_from, d_to, name)).fetchall()
    finally:
        db.close()
    return {'date_from': d_from, 'date_to': d_to, 'matches': [
        {'product': r['product_name'], 'quantity': _r(r['qty'], 0), 'revenue_zl': _r(r['revenue']),
         'discount_zl': _r(r['discount'])} for r in rows], **_freshness(d_to, today)}


def takeaway_summary(args: dict, today: str) -> dict:
    """Dine-in / takeaway / delivery split for a range (see gopos_api.order_channel)."""
    d_from, d_to = _range(args, today)
    db = get_db()
    try:
        r = db.execute('''
            SELECT COALESCE(SUM(orders),0) orders, COALESCE(SUM(revenue),0) revenue,
                   COALESCE(SUM(takeaway_orders),0) t_orders, COALESCE(SUM(takeaway_revenue),0) t_revenue,
                   COALESCE(SUM(delivery_orders),0) dl_orders, COALESCE(SUM(delivery_revenue),0) dl_revenue,
                   COUNT(*) days
            FROM daily_takeaway WHERE date BETWEEN ? AND ?''', (d_from, d_to)).fetchone()
    finally:
        db.close()
    n_days = (date.fromisoformat(d_to) - date.fromisoformat(d_from)).days + 1
    out = {
        'date_from': d_from, 'date_to': d_to, 'days_with_data': r['days'], 'days_in_range': n_days,
        'note': 'Takeaway = bill type "Na wynos" (since 2026-12-07) or a To-go cup/box on the order. '
                'Delivery = an order from a delivery platform (Glovo, Wolt) or a "Dostawa" bill. '
                'Dine-in = the rest. Before 2026-12-07 a pastry taken away without a cup counted as dine-in.',
        **_freshness(d_to, today),
    }
    if not r['orders']:
        out['no_data'] = True
        return out
    d_orders = r['orders'] - r['t_orders'] - r['dl_orders']
    d_rev = r['revenue'] - r['t_revenue'] - r['dl_revenue']
    out.update({
        'orders': r['orders'], 'takeaway_orders': r['t_orders'],
        'takeaway_share_of_orders_pct': _r(100 * r['t_orders'] / r['orders'], 1),
        'takeaway_revenue_zl': _r(r['t_revenue']), 'dine_in_revenue_zl': _r(d_rev),
        'takeaway_share_of_revenue_pct': _r(100 * r['t_revenue'] / r['revenue'], 1) if r['revenue'] else None,
        'avg_check_takeaway_zl': _r(r['t_revenue'] / r['t_orders']) if r['t_orders'] else None,
        'avg_check_dine_in_zl': _r(d_rev / d_orders) if d_orders else None,
        'delivery_orders': r['dl_orders'], 'delivery_revenue_zl': _r(r['dl_revenue']),
        'delivery_share_of_revenue_pct': _r(100 * r['dl_revenue'] / r['revenue'], 1) if r['revenue'] else None,
        'avg_check_delivery_zl': _r(r['dl_revenue'] / r['dl_orders']) if r['dl_orders'] else None,
    })
    return out


def low_stock(args: dict, today: str) -> dict:
    db = get_db()
    try:
        rows = db.execute('''
            SELECT i.name, i.quantity, i.unit, i.min_quantity, s.name AS supplier
            FROM ingredients i LEFT JOIN suppliers s ON i.supplier_id = s.id
            WHERE i.min_quantity > 0 AND i.quantity <= i.min_quantity
            ORDER BY s.name, i.name LIMIT 60''').fetchall()
    finally:
        db.close()
    return {'items_below_minimum': [
        {'ingredient': r['name'], 'on_hand': _r(r['quantity'], 3), 'unit': r['unit'],
         'minimum': _r(r['min_quantity'], 3), 'supplier': r['supplier']} for r in rows]}


def stock_item(args: dict, today: str) -> dict:
    name = str(args.get('ingredient') or '').strip()
    if not name:
        raise ValueError('ingredient is required')
    db = get_db()
    try:
        rows = db.execute('''
            SELECT name, quantity, unit, min_quantity FROM ingredients
            WHERE instr(lower(name), lower(?)) > 0 ORDER BY name LIMIT 10''', (name,)).fetchall()
    finally:
        db.close()
    return {'matches': [{'ingredient': r['name'], 'on_hand': _r(r['quantity'], 3), 'unit': r['unit'],
                         'minimum': _r(r['min_quantity'], 3)} for r in rows]}


def wastage_summary(args: dict, today: str, finance: bool = False) -> dict:
    month = _month(args, today)
    from app.gopos_api import month_bounds
    from app.services.wastage import price_rows
    start, end = month_bounds(month)
    db = get_db()
    try:
        rows = db.execute('''
            SELECT w.quantity, w.reason, w.source,
                   COALESCE(i.name, w.product_name, '—') AS label,
                   COALESCE(i.unit, '—') AS unit,
                   w.quantity * COALESCE(i.unit_price, 0) AS cost
            FROM wastage w LEFT JOIN ingredients i ON w.ingredient_id = i.id
            WHERE w.date >= ? AND w.date < ?''', (start, end)).fetchall()
    finally:
        db.close()
    rows = price_rows(rows)   # same pricing as the /wastage page
    by_reason, by_item = {}, {}
    for r in rows:
        br = by_reason.setdefault(r['reason'], {'records': 0, 'cost': 0.0})
        br['records'] += 1
        br['cost'] += r['cost']
        bi = by_item.setdefault(r['label'], {'quantity': 0.0, 'unit': r['unit'], 'cost': 0.0})
        bi['quantity'] += r['quantity']
        bi['cost'] += r['cost']
    top = sorted(by_item.items(), key=lambda kv: (-kv[1]['cost'], -kv[1]['quantity']))[:10]
    out = {
        'month': month, 'records': len(rows),
        'by_reason': [{'reason': k, 'records': v['records'],
                       **({'cost_zl': _r(v['cost'])} if finance else {})} for k, v in by_reason.items()],
        'top_items': [{'item': k, 'quantity': _r(v['quantity']), 'unit': v['unit'],
                       **({'cost_zl': _r(v['cost'])} if finance else {})} for k, v in top],
    }
    if finance:
        out['total_cost_zl'] = _r(sum(r['cost'] for r in rows))
        out['note'] = 'cost counts only items with a known recipe or ingredient price'
    return out


def expenses_summary(args: dict, today: str) -> dict:
    month = _month(args, today)
    db = get_db()
    try:
        cats = db.execute('''
            SELECT category, SUM(amount) total FROM expenses WHERE month = ?
            GROUP BY category ORDER BY total DESC''', (month,)).fetchall()
        rev = db.execute('SELECT COALESCE(SUM(total_money),0) FROM sales WHERE substr(date,1,7) = ?',
                         (month,)).fetchone()[0]
    finally:
        db.close()
    total = sum(c['total'] for c in cats)
    return {'month': month, 'revenue_gross_zl': _r(rev), 'expenses_total_zl': _r(total),
            'by_category': [{'category': c['category'], 'amount_zl': _r(c['total'])} for c in cats],
            'note': 'expenses come from approved invoices and manual entries; a month still in '
                    'progress may be incomplete'}


def food_cost(args: dict, today: str) -> dict:
    d_from, d_to = _range(args, today)
    from app.services.recipes import get_cost_lookup
    cost = get_cost_lookup()
    db = get_db()
    try:
        rows = db.execute('''
            SELECT product_name, SUM(quantity) qty, SUM(total_money) revenue
            FROM sales WHERE date BETWEEN ? AND ? GROUP BY product_name''', (d_from, d_to)).fetchall()
    finally:
        db.close()
    revenue = sum(r['revenue'] or 0 for r in rows)
    priced_rev = cogs = 0.0
    no_recipe = []
    for r in rows:
        unit = cost.get(r['product_name'], 0) or 0
        if unit > 0:
            cogs += unit * (r['qty'] or 0)
            priced_rev += r['revenue'] or 0
        elif (r['revenue'] or 0) > 0:
            no_recipe.append((r['product_name'], r['revenue']))
    no_recipe.sort(key=lambda x: -x[1])
    return {
        'date_from': d_from, 'date_to': d_to, 'revenue_gross_zl': _r(revenue),
        'cogs_zl': _r(cogs),
        'food_cost_pct_of_priced_revenue': _r(cogs / priced_rev * 100, 1) if priced_rev else None,
        'recipe_coverage_pct_of_revenue': _r(priced_rev / revenue * 100, 1) if revenue else None,
        'biggest_products_without_recipe': [{'product': n, 'revenue_zl': _r(v)} for n, v in no_recipe[:5]],
    }


_shift_cache: dict = {}      # business day -> (fetched_at, staff list)
SHIFT_CACHE_S = 300


def shift_staff(args: dict, today: str) -> dict:
    """Who rang up orders on a business day, live from the GoPOS API.

    This is who was LOGGED IN on the POS, not a rota: the planned schedule is the `schedule` tool.
    The shared 'Barista' account hides which person it was. Past days are cached for
    5 minutes so repeated questions do not hit the GoPOS API.
    """
    import time
    from app import gopos_api
    day = _day(args.get('date') or today, 'date')
    if day > today:
        raise ValueError('date is in the future')
    hit = _shift_cache.get(day)
    if hit and time.time() - hit[0] < SHIFT_CACHE_S:
        staff, orders_total = hit[1]
    else:
        try:
            orders = gopos_api.fetch_closed_orders(day, 'employee')
        except Exception as e:
            return {'error': f'GoPOS API is not reachable right now ({type(e).__name__})'}
        staff = gopos_api.shift_staff(orders)
        orders_total = len(orders)
        _shift_cache[day] = (time.time(), (staff, orders_total))
    from zoneinfo import ZoneInfo
    from datetime import datetime
    return {
        'date': day, 'orders_total': orders_total,
        'now_warsaw': datetime.now(ZoneInfo('Europe/Warsaw')).strftime('%H:%M'),
        'staff': [{'name': s['name'], 'orders': s['orders'], 'first_order': s['first'],
                   'last_order': s['last']} for s in staff],
        'note': 'This is who was logged in on the POS when orders were closed, not the planned schedule. '
                'Orders under the shared "Barista" account cannot be tied to a person. '
                'Someone with orders in the last hour or two is most likely on shift now.',
        **{('freshness_note' if k == 'note' else k): v for k, v in _freshness(day, today).items()},
    }


def schedule(args: dict, today: str) -> dict:
    """Planned shifts from the team's Google Sheet: who works which day and for how many hours."""
    from app.services import schedule as sheet
    d_from, d_to = _range(args, today)
    if (date.fromisoformat(d_to) - date.fromisoformat(d_from)).days >= MAX_DAILY_ROWS:
        raise ValueError(f'range is longer than {MAX_DAILY_ROWS} days')
    name = _text(args, 'name')
    try:
        days = sheet.load()
    except Exception as e:
        return {'error': f'the schedule sheet is not reachable right now ({type(e).__name__})'}
    out, totals = [], {}
    for day in sorted(d for d in days if d_from <= d <= d_to):
        people = []
        for who, hours, mark in days[day]:
            if name and not _has(who, name):
                continue
            people.append({'name': who, **({'hours': hours} if hours is not None else {'mark': mark})})
            t = totals.setdefault(who, {'shifts': 0, 'hours': 0.0})
            if hours is not None:
                t['shifts'] += 1
                t['hours'] = _r(t['hours'] + hours)
        out.append({'date': day, 'weekday': WEEKDAYS_UA[date.fromisoformat(day).weekday()], 'people': people})
    return {
        'date_from': d_from, 'date_to': d_to, 'days': out, 'totals_by_person': totals,
        'note': 'Planned schedule from the team sheet: hours per day, no start or end times. A day with '
                'no people means nothing is filled in yet. Marks are written by hand: "гп" is the '
                'general cleaning, "опл" means paid.',
    }


MAX_RECIPES = 3
MAX_INVOICES = 15
MAX_INVOICE_LINES = 40


def _has(haystack, needle: str) -> bool:
    """Case-insensitive literal substring: SQLite's LIKE ignores case only for ASCII."""
    return needle.casefold() in str(haystack or '').casefold()


def _text(args: dict, key: str) -> str:
    value = args.get(key) or ''
    if not isinstance(value, str) or len(value) > 80:
        raise ValueError(f'{key} must be a short text')
    return value.strip()


def recipe(args: dict, today: str, finance: bool = False) -> dict:
    """Tech cards by dish name; without a match (or without a name) the list of dishes."""
    from app.routes.recipes import STOCK_ONLY_PRODUCTS
    from app.services.recipes import get_recipe_map_with_costs
    wanted = _text(args, 'name')
    db = get_db()
    try:
        cards = [c for c in db.execute(
            'SELECT product_name, category, portion_weight, description FROM recipe_cards ORDER BY product_name')
            if c['product_name'] not in STOCK_ONLY_PRODUCTS]
        found = [c for c in cards if wanted and _has(c['product_name'], wanted)]
        exact = [c for c in found if c['product_name'].rstrip('.').casefold() == wanted.rstrip('.').casefold()]
        found = exact or found
        if not found:
            return {'no_match_for': wanted or None,
                    'dishes_with_a_tech_card': [f"{c['product_name']} ({c['category']})" for c in cards]}
        recipe_map, cost_map = get_recipe_map_with_costs()
        subs = {r['ingredient_id']: r for r in db.execute(
            'SELECT id, ingredient_id, yield_amount, yield_unit FROM sub_recipes')}
        out = []
        for c in found[:MAX_RECIPES]:
            rows = recipe_map.get(c['product_name'], [])
            card = {'dish': c['product_name'], 'category': c['category'], 'portion': c['portion_weight'],
                    'ingredients': [f"{r['ingredient']}: {r['display_amount']} {r['display_unit']}" for r in rows],
                    'how_to_make': c['description']}
            made = {}
            for r in rows:
                sub = subs.get(r['ingredient_id'])
                if sub:
                    made[r['ingredient']] = {
                        'yield': f"{sub['yield_amount']} {sub['yield_unit']}",
                        'ingredients': [f"{i['name']}: {i['amount']} {i['unit']}" for i in db.execute(
                            'SELECT i.name, s.amount, i.unit FROM sub_recipe_items s '
                            'JOIN ingredients i ON i.id = s.ingredient_id WHERE s.sub_recipe_id = ?', (sub['id'],))]}
            if made:
                card['semi_finished'] = made
            if finance:
                card['cost_zl'] = _r(cost_map.get(c['product_name']))
            out.append(card)
    finally:
        db.close()
    return {'recipes': out, 'more_matches': [c['product_name'] for c in found[MAX_RECIPES:]]}


def invoices(args: dict, today: str) -> dict:
    """Vendor invoices of a month, optionally one vendor or only those waiting for approval."""
    month, vendor = _month(args, today), _text(args, 'vendor')
    db = get_db()
    try:
        rows = db.execute(
            "SELECT vendor, file_name, invoice_number, issue_date, total, category, expense_status, folder "
            "FROM parsed_invoices WHERE month = ? AND parse_status = 'parsed' ORDER BY issue_date DESC, id DESC",
            (month,)).fetchall()
    finally:
        db.close()
    if vendor:   # the seller's legal name is in file_name, the expense name in vendor
        rows = [r for r in rows if _has(r['vendor'], vendor) or _has(r['file_name'], vendor)]
    if args.get('waiting_only'):
        rows = [r for r in rows if r['expense_status'] == 'pending']
    status = {'added': 'in expenses', 'pending': 'waiting for approval', 'skipped': 'skipped'}
    return {
        'month': month, 'count': len(rows), 'total_zl': _r(sum(r['total'] or 0 for r in rows)),
        'waiting_for_approval': sum(1 for r in rows if r['expense_status'] == 'pending'),
        'newest': [{'vendor': r['vendor'], 'number': r['invoice_number'], 'date': r['issue_date'] or None,
                    'total_zl': _r(r['total']), 'status': status.get(r['expense_status'], r['expense_status']),
                    'source': 'KSeF' if r['folder'] == 'KSeF' else 'Google Drive'}
                   for r in rows[:MAX_INVOICES]],
    }


def invoice_lines(args: dict, today: str) -> dict:
    """What was bought: lines of recent invoices matching a product text and/or an invoice number."""
    product, number = _text(args, 'product'), _text(args, 'invoice_number')
    if not product and not number:
        raise ValueError('give product or invoice_number')
    db = get_db()
    try:
        rows = db.execute(
            "SELECT vendor, invoice_number, issue_date, month, items_json FROM parsed_invoices "
            "WHERE parse_status = 'parsed' AND expense_status != 'skipped' "
            "ORDER BY month DESC, issue_date DESC, id DESC LIMIT 500").fetchall()
    finally:
        db.close()
    lines = []
    for r in rows:
        if number and not _has(r['invoice_number'], number):
            continue
        for item in json.loads(r['items_json'] or '[]'):
            if product and not _has(item.get('name'), product):
                continue
            lines.append({'date': r['issue_date'] or r['month'], 'vendor': r['vendor'], 'invoice': r['invoice_number'],
                          'name': item.get('name'), 'quantity': item.get('quantity'),
                          'price_per_piece_zl': _r(item.get('unit_price'))})
    return {'found': len(lines), 'lines': lines[:MAX_INVOICE_LINES],
            'note': 'names are as printed by the vendor (mostly Polish); KSeF prices include VAT; '
                    'a price is per invoice unit (a pack, a crate), not per kg'}


# ── registry ──

_DATE_PROPS = {
    'date_from': {'type': 'string', 'description': 'first day, YYYY-MM-DD (business day, starts 05:00)'},
    'date_to': {'type': 'string', 'description': 'last day inclusive, YYYY-MM-DD; defaults to date_from'},
}


def _spec(name, description, props, required=()):
    return {'toolSpec': {'name': name, 'description': description, 'inputSchema': {'json': {
        'type': 'object', 'properties': props, 'required': list(required)}}}}


TOOLS = {
    'sales_summary': (_spec('sales_summary', 'Revenue, discounts, items sold and average per sales day for a date range.', _DATE_PROPS, ['date_from']), sales_summary, False),
    'daily_revenue': (_spec('daily_revenue', 'Revenue and items per day (with weekday) for a date range, at most 62 days.', _DATE_PROPS, ['date_from']), daily_revenue, False),
    'weekday_averages': (_spec('weekday_averages', 'Average daily revenue per weekday over a date range (shows which weekdays are strong or weak).', _DATE_PROPS, ['date_from', 'date_to']), weekday_averages, False),
    'top_products': (_spec('top_products', 'Best-selling products in a date range, ranked by revenue or quantity.', {**_DATE_PROPS, 'by': {'type': 'string', 'enum': ['revenue', 'quantity']}, 'limit': {'type': 'integer', 'description': 'max 15, default 7'}}, ['date_from']), top_products, False),
    'product_sales': (_spec('product_sales', 'Sales of products whose name contains the given text, for a date range.', {**_DATE_PROPS, 'product': {'type': 'string'}}, ['date_from', 'product']), product_sales, False),
    'shift_staff': (_spec('shift_staff', 'Who worked on a business day: the employees logged in on the POS, with their order counts and first/last order times (live from GoPOS). Use for "who is on shift".', {'date': {'type': 'string', 'description': 'YYYY-MM-DD, default today'}}), shift_staff, False),
    'takeaway_summary': (_spec('takeaway_summary', 'Dine-in vs takeaway vs delivery (Glovo, Wolt): orders, revenue, share and average check for each, for a date range. Use it for "how many deliveries".', _DATE_PROPS, ['date_from']), takeaway_summary, False),
    'low_stock': (_spec('low_stock', 'Ingredients at or below their minimum stock level right now.', {}), low_stock, False),
    'stock_item': (_spec('stock_item', 'Current stock of ingredients whose name contains the given text.', {'ingredient': {'type': 'string'}}, ['ingredient']), stock_item, False),
    'wastage_summary': (_spec('wastage_summary', 'Write-offs / spoilage for a month: records by reason and the top written-off items.', {'month': {'type': 'string', 'description': 'YYYY-MM, default current month'}}), wastage_summary, False),
    'schedule': (_spec('schedule', 'The planned shift schedule (rota) from the team sheet: who is planned to work on which day and how many hours, past or future. Use it for "who works tomorrow", "when does X work", "how many hours did X have this month". At most 62 days.', {**_DATE_PROPS, 'name': {'type': 'string', 'description': 'part of a person\'s name, Latin letters as in the sheet, e.g. "Nastya"'}}, ['date_from']), schedule, False),
    'recipe': (_spec('recipe', 'Tech card of a dish or drink: ingredients with amounts, how to make it, semi-finished parts. Names are as in the POS (mostly English, e.g. "Tuna Melt", "Shakshuka"). Call without a name to list all dishes.', {'name': {'type': 'string', 'description': 'part of the dish name'}}), recipe, False),
    'invoices': (_spec('invoices', 'Vendor invoices of a month (from KSeF and Google Drive): count, sum, which wait for approval, newest ones.', {'month': {'type': 'string', 'description': 'YYYY-MM, default current month'}, 'vendor': {'type': 'string', 'description': 'part of the vendor name, e.g. "makro"'}, 'waiting_only': {'type': 'boolean'}}), invoices, True),
    'invoice_lines': (_spec('invoice_lines', 'Products bought on invoices, newest first: find a product (Polish name, e.g. "mleko", "łosoś") and what was paid, or list the lines of one invoice by its number.', {'product': {'type': 'string'}, 'invoice_number': {'type': 'string'}}), invoice_lines, True),
    'expenses_summary': (_spec('expenses_summary', 'Expenses by category for a month, with that month\'s revenue.', {'month': {'type': 'string', 'description': 'YYYY-MM, default current month'}}), expenses_summary, True),
    'food_cost': (_spec('food_cost', 'Cost of goods sold and food cost % for a date range, from recipes and ingredient prices, with recipe coverage.', _DATE_PROPS, ['date_from']), food_cost, True),
}


def tool_specs(finance: bool) -> list:
    return [spec for spec, _fn, fin in TOOLS.values() if finance or not fin]


def run_tool(name: str, args, today: str, finance: bool) -> dict:
    """Execute one tool. Never raises: errors go back to the model as {'error': ...}."""
    entry = TOOLS.get(name)
    if not entry or (entry[2] and not finance):
        return {'error': f'unknown tool {name}'}
    try:
        fn = entry[1]
        args = args if isinstance(args, dict) else {}
        if fn in (wastage_summary, recipe):
            return fn(args, today, finance=finance)
        return fn(args, today)
    except ValueError as e:
        return {'error': str(e)[:200]}
    except Exception as e:  # a broken tool must not kill the chat; the type is enough
        return {'error': f'tool failed: {type(e).__name__}'}
