"""The count sheet is split into sections; bad input never loses a count."""
import pytest
from fastapi.testclient import TestClient

from app.auth import hash_password, sign_cookie
from app.db import get_db, init_db
from app.main import app
from app.routes.stock_count import count_sections


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr('app.db.DB_PATH', tmp_path / 'test.db')
    monkeypatch.setattr('app.routes.stock_count.warsaw_today', lambda: '2026-12-26')
    init_db()
    db = get_db()
    db.execute("INSERT INTO users (id, username, password_hash, role, display_name) VALUES (1, 'alina', ?, 'barista', 'Alina')",
               (hash_password('x'),))
    db.execute("INSERT INTO suppliers (id, name) VALUES (1, 'Makro'), (2, 'Mleczarnia')")
    rows = [  # id, name, unit, qty, kind, supplier
        (1, 'Mleko 3.2%', 'L', 5, 'raw', 2), (2, 'Awokado', 'szt', 10, 'raw', 1), (3, 'Pomidory Pelati', 'kg', 2, 'raw', 1),
        (4, 'Соус шакшука', 'kg', 0, 'raw', None), (5, 'Drip Bag Foundation', 'szt', 12, 'resale', None),
        (6, 'Koperek', 'kg', 1, 'raw', 1), (7, 'Sól', 'kg', 3, 'raw', None),
    ]
    db.executemany('INSERT INTO ingredients (id, name, unit, quantity, kind, supplier_id) VALUES (?, ?, ?, ?, ?, ?)', rows)
    db.execute("INSERT INTO recipes (product_name, ingredient_id, amount) VALUES ('Latte', 1, 0.25), ('Toast', 2, 1), "
               "('Shakshuka', 4, 0.35), ('Toast', 7, 0.002)")
    db.execute("INSERT INTO sub_recipes (id, ingredient_id, yield_amount, yield_unit) VALUES (1, 4, 7, 'kg')")
    db.execute("INSERT INTO sub_recipe_items (sub_recipe_id, ingredient_id, amount) VALUES (1, 3, 8.6)")
    db.commit()
    db.close()
    yield


def _client():
    c = TestClient(app, follow_redirects=False)
    c.cookies.set('session', sign_cookie('alina'))
    return c


def test_sections_and_their_members():
    db = get_db()
    secs = {k: [r['name'] for r in items] for k, _t, _h, items in count_sections(db)}
    assert secs['sub'] == ['Соус шакшука']
    assert secs['resale'] == ['Drip Bag Foundation']
    assert secs['other'] == ['Koperek']
    # raw = used by a recipe OR by a sub-recipe (Pomidory), grouped by supplier, no-supplier last
    assert secs['raw'] == ['Awokado', 'Pomidory Pelati', 'Mleko 3.2%', 'Sól']
    assert list(secs) == ['sub', 'raw', 'resale', 'other']


def test_every_ingredient_is_on_the_sheet_once():
    db = get_db()
    ids = [r['id'] for _k, _t, _h, items in count_sections(db) for r in items]
    assert sorted(ids) == list(range(1, 8))


def test_page_renders_sections_and_collapses_unused():
    html = _client().get('/inventory/count').text
    assert html.count('name="qty_') == 7
    assert 'Напівфабрикати' in html and 'Товари на продаж' in html
    assert 'data-section="other"' in html and 'count-section is-collapsed" data-section="other"' in html
    assert '>Makro<' in html and 'Без постачальника' in html


def test_bad_input_is_skipped_and_the_rest_is_saved():
    r = _client().post('/inventory/count', data={'qty_1': '4,5', 'qty_2': 'abc', 'qty_3': '-1', 'qty_6': ''})
    assert r.status_code in (302, 303)
    db = get_db()
    q = {i: v for i, v in db.execute('SELECT id, quantity FROM ingredients')}
    assert q[1] == 4.5            # comma decimal accepted
    assert q[2] == 10 and q[3] == 2 and q[6] == 1   # typo, negative and empty untouched
    assert db.execute('SELECT COUNT(*) FROM stock_count_items').fetchone()[0] == 1
