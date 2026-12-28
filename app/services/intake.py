"""Stock intake from KSeF invoice lines.

Only products a person confirmed once (`supplier_products`) touch stock and prices. A product is
remembered by barcode (GTIN), else by seller + line name. `factor` = how many ingredient units
(kg / L / szt) one invoice unit holds.
"""
import json
import os
import re

# a price per ingredient unit this far from the current one means the factor is wrong
PRICE_LOW, PRICE_HIGH = 0.2, 5.0
STOCK_CATEGORIES = ('Продукти', 'Інше')   # utilities, rent etc. are never offered as products


def product_key(seller_nip: str, item: dict) -> str:
    gtin = (item.get('gtin') or '').strip()
    if re.fullmatch(r'\d{8,14}', gtin):
        return f'gtin:{gtin}'
    return f"name:{seller_nip}:{item.get('name', '').strip()}"


def plausible(per_unit: float, current: float) -> bool:
    return not current or not per_unit or PRICE_LOW <= per_unit / current <= PRICE_HIGH


def _counted_since(db, ingredient_id: int, date: str) -> bool:
    """A stock count on or after the invoice date already includes these goods."""
    return db.execute(
        'SELECT 1 FROM stock_count_items i JOIN stock_counts c ON c.id = i.stock_count_id '
        'WHERE i.ingredient_id = ? AND c.date >= ?', (ingredient_id, date)).fetchone() is not None


def apply_invoice(db, invoice_id: int) -> dict:
    """Book the confirmed lines of one invoice. Safe to repeat: a line is booked once.
    Returns {'added': n, 'suspicious': [names], 'alerts': [price change texts]}."""
    out = {'added': 0, 'suspicious': [], 'alerts': []}
    inv = db.execute('SELECT * FROM parsed_invoices WHERE id = ?', (invoice_id,)).fetchone()
    if not inv or inv['parse_status'] != 'parsed' or inv['expense_status'] == 'skipped':
        return out
    date = inv['issue_date'] or ''
    stock_from = os.getenv('KSEF_STOCK_FROM', '')
    for line_no, item in enumerate(json.loads(inv['items_json'] or '[]')):
        quantity = item.get('quantity') or 0
        if item.get('no_stock') or quantity <= 0:
            continue
        product = db.execute('SELECT * FROM supplier_products WHERE key = ?',
                             (product_key(inv['seller_nip'], item),)).fetchone()
        if not product or not product['ingredient_id']:
            continue
        ing = db.execute('SELECT id, unit_price FROM ingredients WHERE id = ?', (product['ingredient_id'],)).fetchone()
        if not ing or db.execute('SELECT 1 FROM deliveries WHERE invoice_id = ? AND line_no = ?',
                                 (invoice_id, line_no)).fetchone():
            continue
        per_unit = (item.get('unit_price') or 0) / product['factor']
        if not plausible(per_unit, ing['unit_price']) and not product['price_confirmed']:
            out['suspicious'].append(item['name'])
            continue
        if per_unit > 0:
            _update_price(db, ing['id'], ing['unit_price'], round(per_unit, 4), invoice_id, date, out)
        if date < stock_from or _counted_since(db, ing['id'], date):
            continue
        amount = round(quantity * product['factor'], 4)
        db.execute(
            'INSERT INTO deliveries (date, ingredient_id, quantity, price, note, invoice_id, line_no) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (date, ing['id'], amount, item.get('total') or 0, f'KSeF {inv["invoice_number"]}', invoice_id, line_no))
        db.execute('UPDATE ingredients SET quantity = quantity + ? WHERE id = ?', (amount, ing['id']))
        out['added'] += 1
    return out


def _update_price(db, ingredient_id, old, new, invoice_id, date, out):
    # an older invoice must not overwrite the price from a newer one
    newer = db.execute('SELECT 1 FROM ingredient_price_history WHERE ingredient_id = ? AND date > ?',
                       (ingredient_id, date)).fetchone()
    if newer or abs((old or 0) - new) < 0.005:
        return
    db.execute('INSERT INTO ingredient_price_history (ingredient_id, price, date, invoice_id) VALUES (?, ?, ?, ?)',
               (ingredient_id, new, date, invoice_id))
    db.execute('UPDATE ingredients SET unit_price = ? WHERE id = ?', (new, ingredient_id))
    from app.services.recipes import recalc_sub_recipes_for_ingredient
    recalc_sub_recipes_for_ingredient(db, ingredient_id)
    from app.gdrive_invoices import check_price_alerts
    alert = check_price_alerts(ingredient_id, new, old or 0)
    if alert:
        out['alerts'].append(alert)


def reverse_invoice(db, invoice_id: int):
    """Take back the stock an invoice added (the invoice was skipped)."""
    for d in db.execute('SELECT id, ingredient_id, quantity FROM deliveries WHERE invoice_id = ?',
                        (invoice_id,)).fetchall():
        db.execute('UPDATE ingredients SET quantity = quantity - ? WHERE id = ?', (d['quantity'], d['ingredient_id']))
        db.execute('DELETE FROM deliveries WHERE id = ?', (d['id'],))


def _size_from_name(name: str, unit: str):
    """'... 750ML' -> 0.75 for an ingredient in L; None when the name says nothing usable."""
    m = re.search(r'(\d+(?:[.,]\d+)?)\s*(KG|G|ML|L)\b', name.upper())
    if not m:
        return None
    value, kind = float(m[1].replace(',', '.')), m[2]
    if unit == 'kg' and kind in ('KG', 'G'):
        return value if kind == 'KG' else value / 1000
    if unit == 'L' and kind in ('L', 'ML'):
        return value if kind == 'L' else value / 1000
    return None


def _suggest(db, item: dict) -> dict:
    """Prefill from the old name mapping. A size read from the name is offered only when the price
    it gives is close to the current one (Makro prices many '200 G' lines per kg)."""
    row = db.execute(
        'SELECT m.ingredient_id, m.pack_factor, i.unit, i.unit_price FROM ingredient_mappings m '
        'JOIN ingredients i ON i.id = m.ingredient_id WHERE m.invoice_name = ?', (item['name'],)).fetchone()
    if not row:
        return {'ingredient_id': None, 'factor': None}
    factor = row['pack_factor']
    if not factor:
        price, current = item.get('unit_price') or 0, row['unit_price'] or 0
        for f in (_size_from_name(item['name'], row['unit']), 1.0):
            if f and price and current and 0.6 <= price / f / current <= 1.6:
                factor = f
                break
    return {'ingredient_id': row['ingredient_id'], 'factor': factor}


def unconfirmed_products(db) -> list:
    """Products seen on KSeF invoices that nobody has confirmed or dismissed yet, newest first."""
    known = {r['key'] for r in db.execute('SELECT key FROM supplier_products')}
    found = {}
    marks = ','.join('?' * len(STOCK_CATEGORIES))
    for inv in db.execute(
            "SELECT id, seller_nip, vendor, items_json, issue_date FROM parsed_invoices WHERE folder = 'KSeF' "
            f"AND parse_status = 'parsed' AND expense_status != 'skipped' AND category IN ({marks}) "
            'ORDER BY issue_date DESC, id DESC', STOCK_CATEGORIES).fetchall():
        for item in json.loads(inv['items_json'] or '[]'):
            key = product_key(inv['seller_nip'], item)
            # free lines (delivery, samples at 0 zł) are not worth asking about
            if item.get('no_stock') or (item.get('quantity') or 0) <= 0 or not item.get('unit_price') \
                    or key in known or key in found:
                continue
            found[key] = dict(item, key=key, vendor=inv['vendor'], date=inv['issue_date'], **_suggest(db, item))
    return list(found.values())


def confirm_product(db, key: str, ingredient_id, factor, price_confirmed: bool = False) -> dict:
    """Remember a product (ingredient_id None = not a stock item) and book it on stored invoices."""
    db.execute(
        'INSERT OR REPLACE INTO supplier_products (key, ingredient_id, factor, price_confirmed) VALUES (?, ?, ?, ?)',
        (key, ingredient_id, factor or 1, int(price_confirmed)))
    total = {'added': 0, 'suspicious': [], 'alerts': []}
    if ingredient_id:
        for row in db.execute("SELECT id FROM parsed_invoices WHERE folder = 'KSeF' ORDER BY issue_date, id").fetchall():
            for k, v in apply_invoice(db, row['id']).items():
                total[k] += v
    return total
