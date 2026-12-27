"""A stock count must not be followed by deducting the sales it already reflects."""
import pytest
from fastapi.testclient import TestClient

from app.auth import hash_password, sign_cookie
from app.db import get_db, init_db
from app.gopos_sync import deduct_inventory
from app.main import app

DAY, NEXT = '2026-12-27', '2026-12-28'


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr('app.db.DB_PATH', tmp_path / 'test.db')
    monkeypatch.setattr('app.routes.stock_count.warsaw_today', lambda: DAY)
    monkeypatch.setattr('app.gopos_api.GOPOS_CLIENT_ID', '')
    init_db()
    db = get_db()
    db.execute("INSERT INTO users (id, username, password_hash, role, display_name) VALUES (1,'alina',?,'barista','A')",
               (hash_password('x'),))
    db.execute("INSERT INTO ingredients (id, name, unit, quantity) VALUES (1,'Mleko','L',100), (2,'Kawa','kg',100)")
    db.execute("INSERT INTO recipes (product_name, ingredient_id, amount) VALUES ('Latte',1,1), ('Latte',2,1)")
    db.commit()
    db.close()


def _sell(day, qty):
    db = get_db()
    db.execute('DELETE FROM sales WHERE date = ?', (day,))
    db.execute("INSERT INTO sales (date, product_name, quantity) VALUES (?, 'Latte', ?)", (day, qty))
    db.commit()
    db.close()


def _count(**fields):
    c = TestClient(app, follow_redirects=False)
    c.cookies.set('session', sign_cookie('alina'))
    assert c.post('/inventory/count', data=fields).status_code == 303


def _qty():
    db = get_db()
    out = [r[0] for r in db.execute('SELECT quantity FROM ingredients ORDER BY id')]
    db.close()
    return out


def test_only_sales_after_a_midday_count_are_deducted():
    _sell(DAY, 10)
    _count(qty_1='50')           # 10 lattes were already sold when milk was counted
    _sell(DAY, 25)               # 15 more during the afternoon
    deduct_inventory(DAY)
    assert _qty() == [35, 75]    # milk: 50 - 15; coffee was not counted: the whole day
    deduct_inventory(DAY)        # re-running changes nothing
    assert _qty() == [35, 75]


def test_count_after_the_evening_sync_keeps_uncounted_items():
    _sell(DAY, 10)
    deduct_inventory(DAY)        # 90 / 90
    _count(qty_1='50')
    deduct_inventory(DAY)
    assert _qty() == [50, 90]    # coffee must not be deducted a second time


def test_next_day_count_freezes_the_previous_day():
    _sell(DAY, 10)
    deduct_inventory(DAY)
    db = get_db()
    db.execute("INSERT INTO stock_counts (id, date) VALUES (9, ?)", (NEXT,))
    db.execute("INSERT INTO stock_count_items (stock_count_id, ingredient_id, actual) VALUES (9, 1, 70)")
    db.execute('UPDATE ingredients SET quantity = 70 WHERE id = 1')
    db.commit()
    db.close()
    _sell(DAY, 14)               # late orders arrive with the morning re-sync
    deduct_inventory(DAY)
    assert _qty() == [70, 86]    # counted milk untouched, coffee follows the sales


def test_count_before_opening_deducts_the_whole_day():
    _count(qty_1='50')
    _sell(DAY, 10)
    deduct_inventory(DAY)
    assert _qty()[0] == 40
