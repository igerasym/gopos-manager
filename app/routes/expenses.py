"""Expenses routes (admin only)."""
import csv
import io
import json
import logging
import re
import threading
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from app import ksef
from app.db import get_db
from app.gopos_api import month_bounds, warsaw_today
from app.services import intake
from app.services.recipes import parse_num
from app.services.pack_pricing import price_and_factor, price_per_unit, save_mapping

log = logging.getLogger(__name__)

templates = Jinja2Templates(directory=Path(__file__).parent.parent / 'templates')

router = APIRouter()

CATEGORIES = ['Оренда', 'Зарплати', 'Бухгалтерія', 'Комунальні', 'Побут', 'Податки і ZUS', 'Логістика', 'Продукти', 'Інше']


@router.get('/expenses', response_class=HTMLResponse)
async def expenses_page(request: Request, month: str = ''):
    current_month = month or warsaw_today()[:7]
    db = get_db()

    # All expenses for this month grouped by name
    expenses_raw = db.execute('''
        SELECT * FROM expenses WHERE month = ? ORDER BY amount DESC
    ''', (current_month,)).fetchall()

    # Group by name (vendor) — sum amounts for same name
    grouped = {}
    for e in expenses_raw:
        key = e['name']
        if key not in grouped:
            grouped[key] = {
                'name': key,
                'category': e['category'],
                'amount': 0,
                'count': 0,
                'items': [],
            }
        grouped[key]['amount'] += e['amount']
        grouped[key]['count'] += 1
        grouped[key]['items'].append(dict(e))

    expenses = sorted(grouped.values(), key=lambda x: x['amount'], reverse=True)

    # Totals by category
    by_category = db.execute('''
        SELECT category, SUM(amount) as total
        FROM expenses WHERE month = ?
        GROUP BY category ORDER BY total DESC
    ''', (current_month,)).fetchall()

    total = sum(r['total'] for r in by_category)

    # Revenue for this month from sales
    month_start, month_end = month_bounds(current_month)

    revenue_row = db.execute('''
        SELECT COALESCE(SUM(total_money), 0) as revenue
        FROM sales WHERE date >= ? AND date < ?
    ''', (month_start, month_end)).fetchone()
    revenue = revenue_row['revenue']

    net_profit = revenue - total

    # Available months
    months = db.execute('''
        SELECT DISTINCT month FROM expenses ORDER BY month DESC
    ''').fetchall()

    db.close()

    # Load parsed invoices from DB for this month
    pending_invoices = []
    all_invoices = []
    pending_items_counts = {}
    expense_to_invoice = {}  # expense_id -> {file_id, file_name, ...}
    try:
        db2 = get_db()
        pending_invoices = db2.execute(
            "SELECT * FROM parsed_invoices WHERE month = ? AND expense_status = 'pending' AND parse_status = 'parsed' AND total != 0 ORDER BY vendor",
            (current_month,)
        ).fetchall()
        all_invoices = db2.execute(
            "SELECT * FROM parsed_invoices WHERE month = ? ORDER BY expense_status, vendor",
            (current_month,)
        ).fetchall()
        # Count pending items per invoice
        rows = db2.execute('''
            SELECT parsed_invoice_id, COUNT(*) as cnt
            FROM invoice_items_pending
            WHERE status = 'pending'
            GROUP BY parsed_invoice_id
        ''').fetchall()
        pending_items_counts = {r['parsed_invoice_id']: r['cnt'] for r in rows}
        # Build expense -> invoice map
        for inv in all_invoices:
            if inv['expense_id']:
                expense_to_invoice[inv['expense_id']] = {
                    'file_id': inv['file_id'],
                    'file_name': inv['file_name'],
                    'invoice_number': inv['invoice_number'],
                }
        db2.close()
    except Exception as e:
        log.warning(f"Could not load parsed invoices: {e}")

    # Attach invoice info to expense items in groups
    for group in expenses:
        for item in group['items']:
            inv = expense_to_invoice.get(item['id'])
            item['invoice'] = inv

    return templates.TemplateResponse(request, 'expenses.html', context={
        'expenses': expenses, 'by_category': by_category,
        'total': total, 'current_month': current_month,
        'months': months, 'categories': CATEGORIES,
        'revenue': revenue, 'net_profit': net_profit,
        'pending_invoices': pending_invoices,
        'all_invoices': all_invoices,
        'pending_items_counts': pending_items_counts,
        'ksef_enabled': ksef.configured(),
    })


@router.post('/expenses/add')
async def add_expense(
    name: str = Form(...), category: str = Form('Інше'),
    amount: Optional[str] = Form(''), month: str = Form(''),
    note: str = Form(''),
):
    month = month or warsaw_today()[:7]
    try:
        amt = float(amount) if amount else 0.0
    except (ValueError, TypeError):
        amt = 0.0
    db = get_db()
    db.execute(
        'INSERT INTO expenses (name, category, amount, month, recurring, note) VALUES (?, ?, ?, ?, 0, ?)',
        (name, category, amt, month, note)
    )
    db.commit()
    db.close()
    return RedirectResponse(f'/expenses?month={month}', status_code=303)


@router.post('/expenses/update/{expense_id}')
async def update_expense(
    expense_id: int,
    amount: Optional[str] = Form(None),
    name: Optional[str] = Form(None),
    category: Optional[str] = Form(None),
):
    db = get_db()
    row = db.execute('SELECT month FROM expenses WHERE id = ?', (expense_id,)).fetchone()
    m = row['month'] if row else ''

    updates = []
    params = []
    if amount is not None:
        try:
            amt = float(amount) if amount else 0.0
        except (ValueError, TypeError):
            amt = 0.0
        updates.append('amount = ?')
        params.append(amt)
    if name:
        updates.append('name = ?')
        params.append(name)
    if category:
        updates.append('category = ?')
        params.append(category)

    if updates:
        params.append(expense_id)
        db.execute(f'UPDATE expenses SET {", ".join(updates)} WHERE id = ?', params)
        db.commit()
    db.close()
    return RedirectResponse(f'/expenses?month={m}', status_code=303)


@router.post('/expenses/delete/{expense_id}')
async def delete_expense(expense_id: int):
    db = get_db()
    row = db.execute('SELECT month FROM expenses WHERE id = ?', (expense_id,)).fetchone()
    m = row['month'] if row else ''
    db.execute('DELETE FROM expenses WHERE id = ?', (expense_id,))
    db.commit()
    db.close()
    return RedirectResponse(f'/expenses?month={m}', status_code=303)


# ── Invoice parsing endpoints ──

@router.post('/expenses/parse-invoice/{file_id}')
async def parse_invoice(file_id: str):
    """Parse a single invoice from Google Drive using AWS Textract."""
    try:
        from app.gdrive_invoices import download_file, parse_invoice_textract, classify_vendor

        file_bytes = download_file(file_id)
        result = parse_invoice_textract(file_bytes)
        result['file_id'] = file_id

        # Auto-classify
        category, expense_name = classify_vendor(result.get('vendor', ''), '')
        result['category'] = category
        result['expense_name'] = expense_name

        # Save to parsed_invoices
        db = get_db()
        db.execute('''
            INSERT OR IGNORE INTO parsed_invoices
            (file_id, file_name, invoice_number, vendor, category, total, items_json, parse_status, expense_status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'parsed', 'pending')
        ''', (file_id, '', result.get('invoice_number', ''),
              expense_name or result.get('vendor', ''), category,
              result.get('total', 0),
              json.dumps(result.get('items', []), ensure_ascii=False)))
        db.commit()
        db.close()

        return JSONResponse(result)
    except Exception as e:
        log.error(f"Invoice parse error: {e}")
        return JSONResponse({'error': str(e)}, status_code=500)


@router.post('/expenses/llm-classify/{invoice_id}')
async def llm_classify_invoice(invoice_id: int):
    """Use LLM to classify invoice and map items to ingredients."""
    db = get_db()
    inv = db.execute('SELECT * FROM parsed_invoices WHERE id = ?', (invoice_id,)).fetchone()
    if not inv:
        db.close()
        return JSONResponse({'error': 'Invoice not found'}, status_code=404)

    items = json.loads(inv['items_json']) if inv['items_json'] else []

    # Get all ingredients
    ingredients = [dict(r) for r in db.execute('SELECT id, name, unit FROM ingredients ORDER BY name').fetchall()]

    # Get existing mappings
    existing = {r['invoice_name']: r['ingredient_id']
                for r in db.execute('SELECT invoice_name, ingredient_id FROM ingredient_mappings').fetchall()}

    try:
        from app.llm import classify_invoice, map_items_to_ingredients

        # Classify vendor
        classification = classify_invoice(inv['vendor'] or '', inv['file_name'] or '', items)

        # Map items
        mappings = map_items_to_ingredients(items, ingredients, existing)

        # Save pending items for review
        db.execute('DELETE FROM invoice_items_pending WHERE parsed_invoice_id = ?', (invoice_id,))
        for m in mappings:
            db.execute('''
                INSERT INTO invoice_items_pending
                (parsed_invoice_id, invoice_name, quantity, unit_price, status, ingredient_id, suggested_ingredient, confidence)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', (invoice_id, m['invoice_name'], m.get('quantity', 0), m.get('unit_price', 0),
                  m['action'], m.get('ingredient_id'), m.get('suggested_name', ''), m.get('confidence', 0)))

        # Update invoice with LLM classification
        db.execute(
            'UPDATE parsed_invoices SET category = ?, vendor = ? WHERE id = ?',
            (classification['category'], classification['expense_name'] or inv['vendor'], invoice_id)
        )
        db.commit()
        db.close()
        return JSONResponse({
            'classification': classification,
            'mappings': mappings,
        })
    except Exception as e:
        log.error(f"LLM classify error: {e}")
        db.close()
        return JSONResponse({'error': str(e)[:200]}, status_code=500)


@router.post('/expenses/approve-invoice/{invoice_id}')
async def approve_invoice(invoice_id: int, category: str = Form('Продукти')):
    """Approve a parsed invoice — add it to expenses."""
    db = get_db()
    inv = db.execute('SELECT * FROM parsed_invoices WHERE id = ?', (invoice_id,)).fetchone()
    if not inv:
        db.close()
        return RedirectResponse('/expenses', status_code=303)

    month = inv['month'] or warsaw_today()[:7]
    vendor = inv['vendor'] or inv['file_name']
    amount = inv['total']

    # Claim the invoice first: a double click / repeated POST must not add a
    # second expense. Only the request that flips 'pending' proceeds.
    claimed = db.execute(
        "UPDATE parsed_invoices SET expense_status = 'adding' WHERE id = ? AND expense_status = 'pending'",
        (invoice_id,)).rowcount
    if not claimed:
        db.close()
        return RedirectResponse('/expenses', status_code=303)

    # Add to expenses
    cur = db.execute(
        'INSERT INTO expenses (name, category, amount, month, recurring, note) VALUES (?, ?, ?, ?, 0, ?)',
        (vendor, category, amount, month, f"Фактура #{inv['invoice_number'] or inv['file_name']}")
    )
    expense_id = cur.lastrowid

    # Update invoice status
    db.execute(
        'UPDATE parsed_invoices SET expense_status = ?, expense_id = ?, category = ? WHERE id = ?',
        ('added', expense_id, category, invoice_id)
    )

    # KSeF: the next invoices of an approved seller are booked without asking; their stock and
    # prices go through confirmed products only (services/intake.py)
    from_ksef = inv['file_id'].startswith('ksef:')
    if from_ksef and inv['seller_nip']:
        db.execute('INSERT OR REPLACE INTO ksef_sellers (nip, category, name) VALUES (?, ?, ?)',
                   (inv['seller_nip'], category, vendor.split(' ⚠')[0].split(' (коригувальна)')[0]))

    # Record price history for matched items
    items = json.loads(inv['items_json']) if inv['items_json'] and not from_ksef else []
    price_alerts = []

    for item in items:
        if not item.get('name') or not item.get('unit_price'):
            continue
        mapping = db.execute(
            'SELECT ingredient_id FROM ingredient_mappings WHERE invoice_name = ?',
            (item['name'],)
        ).fetchone()
        if mapping and mapping['ingredient_id']:
            ing_id = mapping['ingredient_id']
            old_price_row = db.execute(
                'SELECT unit_price FROM ingredients WHERE id = ?', (ing_id,)
            ).fetchone()
            old_price = old_price_row['unit_price'] if old_price_row else 0
            # invoice price is per invoice unit: convert to the ingredient's unit
            new_price = price_per_unit(db, item['name'], ing_id, item['unit_price'], item.get('quantity'))
            if old_price and not (0.2 <= new_price / old_price <= 5.0):
                # same guard as the automatic import: a 12x jump is a pack size, not a price change
                log.warning(f'Skipping price update for ingredient {ing_id}: {old_price} -> {new_price}')
                continue

            db.execute(
                'INSERT INTO ingredient_price_history (ingredient_id, price, invoice_id) VALUES (?, ?, ?)',
                (ing_id, new_price, invoice_id)
            )
            db.execute('UPDATE ingredients SET unit_price = ? WHERE id = ?', (new_price, ing_id))
            # Recalculate any sub-recipes (напівфабрикати) that use this ingredient
            from app.services.recipes import recalc_sub_recipes_for_ingredient
            recalc_sub_recipes_for_ingredient(db, ing_id)

            from app.gdrive_invoices import check_price_alerts
            alert = check_price_alerts(ing_id, new_price, old_price)
            if alert:
                price_alerts.append(alert)

    db.commit()
    db.close()

    if price_alerts:
        try:
            from app.telegram_bot import send_message
            send_message("⚠️ <b>Зміна цін</b>\n\n" + "\n".join(price_alerts))
        except Exception as e:
            log.warning(f'Price alert not sent: {type(e).__name__}')

    return RedirectResponse(f'/expenses?month={month}', status_code=303)


@router.post('/expenses/skip-invoice/{invoice_id}')
async def skip_invoice(invoice_id: int):
    """Skip a parsed invoice."""
    db = get_db()
    inv = db.execute('SELECT month FROM parsed_invoices WHERE id = ?', (invoice_id,)).fetchone()
    month = inv['month'] if inv else ''
    db.execute("UPDATE parsed_invoices SET expense_status = 'skipped' WHERE id = ?", (invoice_id,))
    intake.reverse_invoice(db, invoice_id)
    db.commit()
    db.close()
    return RedirectResponse(f'/expenses?month={month}', status_code=303)


@router.post('/expenses/ksef-sync')
def ksef_sync(month: str = Form('')):
    """Fetch new KSeF invoices in the background: downloads are rate limited and take minutes."""
    def run():
        try:
            ksef.sync()
        except Exception as e:
            from app.telegram_bot import alert_admin
            alert_admin('KSeF sync', e)
    if ksef.configured():
        threading.Thread(target=run, daemon=True).start()
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}', month):
        month = ''
    return RedirectResponse(f'/expenses?month={month}', status_code=303)


@router.get('/expenses/products', response_class=HTMLResponse)
async def products_page(request: Request, msg: str = ''):
    db = get_db()
    products = intake.unconfirmed_products(db)
    ingredients = db.execute('SELECT id, name, unit, unit_price FROM ingredients ORDER BY name').fetchall()
    db.close()
    return templates.TemplateResponse(request, 'ksef_products.html', context={
        # 20 at a time: every row carries the whole ingredient list
        'products': products[:20], 'left': len(products), 'ingredients': ingredients, 'msg': msg[:300],
    })


@router.post('/expenses/products')
async def confirm_product(request: Request):
    form = await request.form()
    key = form.get('key', '')
    db = get_db()
    product = next((p for p in intake.unconfirmed_products(db) if p['key'] == key), None)
    msg = ''
    if product and form.get('action') == 'skip':
        intake.confirm_product(db, key, None, 1)
        msg = f"Не веду на складі: {product['name']}"
    elif product:
        ing_id = parse_num(form.get('ingredient_id'))
        factor = parse_num(form.get('factor'))
        ing = db.execute('SELECT id, name, unit, unit_price FROM ingredients WHERE id = ?', (ing_id,)).fetchone()
        sure = form.get('sure') == '1'
        if not ing or not factor or not 0 < factor <= 100000:
            msg = 'Виберіть інгредієнт і вкажіть, скільки його в одній одиниці фактури.'
        else:
            per_unit = (product.get('unit_price') or 0) / factor
            if not sure and not intake.plausible(per_unit, ing['unit_price']):
                msg = (f"{product['name']}: виходить {per_unit:.2f} zł за {ing['unit']}, а зараз "
                       f"{ing['unit_price']:.2f}. Перевірте кількість в упаковці або поставте «ціна правильна».")
            else:
                done = intake.confirm_product(db, key, ing['id'], factor, price_confirmed=sure)
                msg = f"Збережено: {product['name']} → {ing['name']}, додано на склад позицій: {done['added']}"
    db.commit()
    db.close()
    return RedirectResponse(f'/expenses/products?msg={quote(msg)}', status_code=303)


@router.get('/expenses/scan-drive')
async def scan_drive(month: str = ''):
    """Scan Google Drive folder — save new files to DB (without Textract parsing)."""
    current_month = month or warsaw_today()[:7]
    try:
        from app.gdrive_invoices import list_invoices_for_month

        files = list_invoices_for_month(current_month)

        db = get_db()
        parsed_ids = set(
            r['file_id'] for r in db.execute('SELECT file_id FROM parsed_invoices').fetchall()
        )

        supported = ['application/pdf', 'image/jpeg', 'image/png', 'image/tiff']
        new_files = []
        for f in files:
            if f['id'] not in parsed_ids and f['mimeType'] in supported:
                # Save to DB with parse_status=pending (not yet parsed by Textract)
                db.execute('''
                    INSERT OR IGNORE INTO parsed_invoices
                    (file_id, file_name, folder, month, parse_status, expense_status)
                    VALUES (?, ?, ?, ?, 'pending', 'pending')
                ''', (f['id'], f['name'], f.get('path', ''), current_month))
                new_files.append(f['name'])

        if new_files:
            db.commit()
        db.close()

        return JSONResponse({
            'total': len(files),
            'new_count': len(new_files),
            'new_files': new_files[:20],
        })
    except Exception as e:
        return JSONResponse({'error': str(e)[:200]}, status_code=500)


@router.post('/expenses/process-invoices')
async def process_all_invoices(month: str = Form('')):
    """Start invoice processing in background — returns immediately."""
    current_month = month or warsaw_today()[:7]

    import threading
    def run_processing():
        import asyncio
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            _process_invoices_sync(current_month)
        except Exception as e:
            log.error(f"Background processing failed: {e}")
        finally:
            loop.close()

    threading.Thread(target=run_processing, daemon=True).start()
    return RedirectResponse(f'/expenses?month={current_month}', status_code=303)


def _process_invoices_sync(current_month: str):
    """Sync processing of all pending invoices — delegates to service."""
    from app.services.invoice_processing import process_invoices_for_month
    process_invoices_for_month(current_month)


@router.post('/expenses/items/confirm/{item_id}')
async def confirm_item_mapping(item_id: int, action: str = Form(...), ingredient_id: Optional[int] = Form(None), new_name: Optional[str] = Form(''), pack_factor: Optional[float] = Form(None)):
    """Confirm a single item mapping: match existing / create new / skip."""
    db = get_db()
    item = db.execute('SELECT * FROM invoice_items_pending WHERE id = ?', (item_id,)).fetchone()
    if not item:
        db.close()
        return JSONResponse({'error': 'Item not found'}, status_code=404)

    invoice_name = item['invoice_name']
    final_ingredient_id = None
    factor_used = None

    if action == 'match' and ingredient_id:
        final_ingredient_id = ingredient_id
        # Update price
        if item['unit_price'] > 0:
            old_row = db.execute('SELECT unit_price FROM ingredients WHERE id = ?', (ingredient_id,)).fetchone()
            old_price = old_row['unit_price'] if old_row else 0
            # what the person typed, else the model's guess kept on the pending row, else the stored one
            suggested = pack_factor if pack_factor and pack_factor > 0 else item['pack_factor']
            if pack_factor and pack_factor > 0:
                factor_used = pack_factor                      # typed by a person: take it as is
                new_price = item['unit_price'] / factor_used
            else:
                new_price, factor_used = price_and_factor(db, invoice_name, ingredient_id, item['unit_price'], suggested)
            db.execute('UPDATE ingredients SET unit_price = ? WHERE id = ?', (new_price, ingredient_id))
            db.execute(
                'INSERT INTO ingredient_price_history (ingredient_id, price, invoice_id) VALUES (?, ?, ?)',
                (ingredient_id, new_price, item['parsed_invoice_id'])
            )
            # Recalculate any sub-recipes (напівфабрикати) that use this ingredient
            from app.services.recipes import recalc_sub_recipes_for_ingredient
            recalc_sub_recipes_for_ingredient(db, ingredient_id)
            # Price alert
            try:
                from app.gdrive_invoices import check_price_alerts
                from app.telegram_bot import send_message
                alert = check_price_alerts(ingredient_id, new_price, old_price)
                if alert:
                    send_message("⚠️ <b>Зміна ціни</b>\n\n" + alert)
            except Exception as e:
                log.warning(f'Price alert not sent: {type(e).__name__}')

    elif action == 'new' and new_name:
        # Create new ingredient
        cur = db.execute(
            'INSERT INTO ingredients (name, unit, quantity, min_quantity, unit_price) VALUES (?, ?, 0, 0, ?)',
            (new_name, 'szt', item['unit_price'])
        )
        final_ingredient_id = cur.lastrowid

    # Save mapping
    save_mapping(db, invoice_name, final_ingredient_id, action, pack_factor=factor_used)
    # Update pending item
    db.execute(
        'UPDATE invoice_items_pending SET status = ?, ingredient_id = ? WHERE id = ?',
        ('confirmed', final_ingredient_id, item_id)
    )
    db.commit()
    db.close()
    return JSONResponse({'ok': True})


@router.get('/expenses/items/{invoice_id}')
async def get_invoice_items(invoice_id: int):
    """Get pending items for an invoice + ingredients list for autocomplete."""
    db = get_db()
    items = db.execute('''
        SELECT ip.*, i.name as ingredient_name
        FROM invoice_items_pending ip
        LEFT JOIN ingredients i ON ip.ingredient_id = i.id
        WHERE ip.parsed_invoice_id = ?
        ORDER BY ip.status, ip.confidence DESC
    ''', (invoice_id,)).fetchall()
    # Ingredients for autocomplete
    ingredients = db.execute('SELECT id, name FROM ingredients ORDER BY name').fetchall()
    db.close()
    return JSONResponse({
        'items': [dict(r) for r in items],
        'ingredients': [{'id': r['id'], 'name': r['name']} for r in ingredients],
    })


@router.get('/export/expenses.csv')
async def export_expenses_csv(month: str = ''):
    """Download expenses as CSV for the given month."""
    current_month = month or warsaw_today()[:7]
    db = get_db()
    rows = db.execute(
        'SELECT name, category, amount, month, note FROM expenses WHERE month = ? ORDER BY category, amount DESC',
        (current_month,)
    ).fetchall()
    db.close()

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['Місяць', 'Категорія', 'Назва', 'Сума (zł)', 'Примітка'])
    for r in rows:
        w.writerow([r['month'], r['category'], r['name'], round(r['amount'], 2), r['note'] or ''])
    buf.seek(0)
    fname = f'expenses_{current_month}.csv'
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type='text/csv; charset=utf-8-sig',
        headers={'Content-Disposition': f'attachment; filename="{fname}"'},
    )


@router.get('/suppliers/history', response_class=HTMLResponse)
async def supplier_history(request: Request, vendor: str = ''):
    """Invoice history grouped by vendor with totals and trend."""
    db = get_db()

    # All approved invoices grouped by vendor
    vendors = db.execute('''
        SELECT vendor, COUNT(*) as count,
               SUM(total) as total_sum,
               MIN(month) as first_month,
               MAX(month) as last_month
        FROM parsed_invoices
        WHERE expense_status = 'added' AND vendor != ''
        GROUP BY vendor ORDER BY total_sum DESC
    ''').fetchall()

    invoices = []
    if vendor:
        invoices = db.execute('''
            SELECT pi.id, pi.file_name, pi.invoice_number, pi.month, pi.total,
                   pi.category, pi.vendor, pi.file_id,
                   e.amount as expense_amount
            FROM parsed_invoices pi
            LEFT JOIN expenses e ON pi.expense_id = e.id
            WHERE pi.expense_status = 'added' AND pi.vendor = ?
            ORDER BY pi.month DESC, pi.total DESC
        ''', (vendor,)).fetchall()

    db.close()
    return templates.TemplateResponse(request, 'supplier_history.html', context={
        'vendors': vendors, 'selected_vendor': vendor, 'invoices': invoices,
    })
