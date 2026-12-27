"""GoPOS sync utilities — inventory deduction.

NOTE: Sales sync moved to gopos_api.py (uses GoPos REST API).
This file retains deduct_inventory() which is called from gopos_api.py.
"""
import logging
import threading

from app.db import get_db

log = logging.getLogger(__name__)

# Manual /sync and the scheduled sync run in separate threads; two concurrent
# reverse-and-deduct passes for the same date would reverse twice.
_DEDUCT_LOCK = threading.Lock()


def deduct_inventory(date: str):
    """Deduct ingredients from inventory based on sales and recipes.
    Safe to call multiple times — reverses previous deduction for this date first.

    inventory_deductions stores what was ACTUALLY taken off (stock is clamped at
    0), so reversing never adds back more than was removed.
    """
    with _DEDUCT_LOCK:
        db = get_db()
        try:
            db.execute('BEGIN IMMEDIATE')
            _deduct(db, date)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    log.info(f'Inventory deducted for {date}')


def day_consumption(db, date: str) -> dict:
    """{ingredient_id: amount the recipes say this day's sales used}."""
    rows = db.execute('''
        SELECT r.ingredient_id, SUM(r.amount * s.quantity) AS total
        FROM sales s JOIN recipes r ON r.product_name = s.product_name
        WHERE s.date = ? GROUP BY r.ingredient_id
    ''', (date,)).fetchall()
    return {r['ingredient_id']: r['total'] or 0 for r in rows}


def _deduct(db, date: str):
    # A count on a LATER business day already reflects everything sold on `date`: leave those
    # ingredients (and their deduction rows) alone, or a re-sync would take the same sales twice.
    frozen = {r[0] for r in db.execute(
        'SELECT i.ingredient_id FROM stock_count_items i JOIN stock_counts c ON c.id = i.stock_count_id '
        'WHERE c.date > ?', (date,))}
    # A count ON `date` already includes what was sold before it (the last count wins).
    counted_at = {r['ingredient_id']: r['consumed_before'] or 0 for r in db.execute(
        'SELECT i.ingredient_id, i.consumed_before FROM stock_count_items i '
        'JOIN stock_counts c ON c.id = i.stock_count_id WHERE c.date = ? ORDER BY i.id', (date,))}

    # Reverse previous deduction for this date (if any)
    prev = db.execute(
        'SELECT ingredient_id, SUM(amount) as total '
        'FROM inventory_deductions WHERE date = ? GROUP BY ingredient_id',
        (date,)
    ).fetchall()
    for p in prev:
        if p['ingredient_id'] in frozen:
            continue
        db.execute(
            'UPDATE ingredients SET quantity = quantity + ? WHERE id = ?',
            (p['total'], p['ingredient_id'])
        )
        db.execute('DELETE FROM inventory_deductions WHERE date = ? AND ingredient_id = ?',
                   (date, p['ingredient_id']))

    # Deduct based on current sales
    for ing_id, used in day_consumption(db, date).items():
        if ing_id in frozen:
            continue
        total = max(0.0, used - counted_at.get(ing_id, 0))
        cur = db.execute('SELECT quantity FROM ingredients WHERE id = ?', (ing_id,)).fetchone()
        on_hand = max(0.0, cur['quantity'] or 0) if cur else 0.0
        applied = min(total, on_hand)
        db.execute('UPDATE ingredients SET quantity = quantity - ? WHERE id = ?', (applied, ing_id))
        db.execute(
            'INSERT INTO inventory_deductions (date, ingredient_id, amount) VALUES (?, ?, ?)',
            (date, ing_id, applied)
        )
