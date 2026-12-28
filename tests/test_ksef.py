import datetime as dt

import pytest

from app import db as app_db
from app import ksef

XML = b'''<Faktura xmlns="http://crd.gov.pl/wzor/2025/06/25/13775/"><Fa>
<FaWiersz><P_7>ALPRO 750ML</P_7><P_8A>ST</P_8A><P_8B>8.000</P_8B><P_9A>6.99</P_9A><P_10>-8</P_10><P_11>47.92</P_11><P_12>5</P_12></FaWiersz>
<FaWiersz><P_7>Usluga</P_7><P_8B>1</P_8B><P_11A>123</P_11A><P_12>zw</P_12></FaWiersz>
<FaWiersz><P_7>Old line</P_7><P_8B>1</P_8B><P_11>10</P_11><StanPrzed>1</StanPrzed></FaWiersz>
</Fa></Faktura>'''


def meta(n, number, gross):
    return {'ksefNumber': n, 'invoiceNumber': number, 'grossAmount': gross, 'issueDate': '2026-12-10',
            'seller': {'name': 'MAKRO'}, 'currency': 'PLN'}


@pytest.fixture(autouse=True)
def quiet_telegram(monkeypatch):
    sent = []
    monkeypatch.setattr('app.telegram_bot.send_message', lambda text, *a, **k: sent.append(text))
    return sent


class Fake:
    def __init__(self, invoices, fail_after=None):
        self.invoices, self.downloads, self.fail_after = invoices, [], fail_after

    def incoming(self, since):
        return self.invoices

    def invoice_xml(self, number):
        if self.fail_after is not None and len(self.downloads) >= self.fail_after:
            raise ksef.KsefError('KSeF GET /invoices/ksef/x -> 429 slow down')
        self.downloads.append(number)
        return XML


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(app_db, 'DB_PATH', tmp_path / 'ksef.db')
    app_db.init_db()


def rows():
    db = app_db.get_db()
    out = [dict(r) for r in db.execute('SELECT * FROM parsed_invoices ORDER BY id')]
    db.close()
    return out


def test_lines_are_gross_per_unit():
    alpro, service = ksef.parse_lines(XML)
    assert (alpro['quantity'], alpro['total'], alpro['unit_price']) == (8, 50.32, 6.2895)
    assert service['unit_price'] == 123


def test_sync_adds_pending_skips_duplicates_and_resumes_after_rate_limit():
    db = app_db.get_db()
    db.execute("INSERT INTO parsed_invoices (file_id, file_name, invoice_number, month, total) "
               "VALUES ('drive1', 'a.pdf', 'FV 1/12', '2026-12', 100)")
    db.execute("INSERT INTO expenses (name, category, amount, month, recurring) "
               "VALUES ('Rent', 'x', 300, '2026-12', 0)")
    db.commit()
    db.close()
    found = [meta('k1', 'FV/1/12', 100), meta('k2', 'FV/1/12', 200), meta('k3', 'R-3', 300)]

    assert ksef.sync(Fake(found, fail_after=1), dt.date(2026, 12, 1), pause=0) == {'new': 1, 'duplicate': 1, 'left': 1}
    second = Fake(found)
    assert ksef.sync(second, dt.date(2026, 12, 1), pause=0) == {'new': 1, 'duplicate': 0, 'left': 0}
    assert second.downloads == ['k3']

    by_id = {r['file_id']: r for r in rows()}
    assert by_id['ksef:k1']['parse_status'] == 'duplicate' and by_id['ksef:k1']['expense_status'] == 'skipped'
    assert by_id['ksef:k2']['expense_status'] == 'pending' and '⚠' not in by_id['ksef:k2']['vendor']
    assert '⚠' in by_id['ksef:k3']['vendor']
    db = app_db.get_db()
    assert db.execute('SELECT COUNT(*) FROM expenses').fetchone()[0] == 1  # nothing booked by itself
    db.close()


def test_expenses_page_shows_ksef_rows_without_drive_link(monkeypatch):
    from fastapi.testclient import TestClient
    from app.auth import hash_password, sign_cookie
    from app.main import app
    ksef.sync(Fake([meta('k9', 'X-9', 50)]), dt.date(2026, 12, 1), pause=0)
    db = app_db.get_db()
    db.execute('INSERT INTO users (username, password_hash, role, display_name) VALUES (?,?,?,?)',
               ('admin', hash_password('a' * 12), 'admin', 'A'))
    db.commit()
    db.close()
    monkeypatch.setenv('KSEF_TOKEN', 't')
    monkeypatch.setenv('KSEF_NIP', '1')
    html = TestClient(app).get('/expenses?month=2026-12', cookies={'session': sign_cookie('admin')}).text
    assert 'action="/expenses/ksef-sync"' in html and 'file/d/ksef:' not in html and 'KSeF' in html


def admin_client():
    from fastapi.testclient import TestClient
    from app.auth import hash_password, sign_cookie
    from app.main import app
    db = app_db.get_db()
    db.execute('INSERT OR IGNORE INTO users (username, password_hash, role, display_name) VALUES (?,?,?,?)',
               ('admin', hash_password('a' * 12), 'admin', 'A'))
    db.commit()
    db.close()
    return TestClient(app, cookies={'session': sign_cookie('admin')})


def one(sql, *args):
    db = app_db.get_db()
    row = db.execute(sql, args).fetchone()
    db.close()
    return row[0] if row else None


def test_stock_follows_confirmed_products_only(quiet_telegram):
    db = app_db.get_db()
    milk = db.execute("INSERT INTO ingredients (name, unit, quantity, min_quantity, unit_price) "
                      "VALUES ('Migdal', 'L', 1, 0, 8)").lastrowid
    db.commit()
    db.close()
    client = admin_client()

    ksef.sync(Fake([meta('a1', 'A-1', 173.32)]), dt.date(2026, 12, 1), pause=0)
    assert one('SELECT COUNT(*) FROM deliveries') == 0
    assert 'ALPRO 750ML' in client.get('/expenses/products').text
    key = 'name:MAKRO:ALPRO 750ML'
    # factor 8 would make the price 0.79 zł/L instead of about 8: refused until "price is right"
    client.post('/expenses/products', data={'key': key, 'action': 'save', 'ingredient_id': milk, 'factor': '8'})
    assert one('SELECT COUNT(*) FROM supplier_products') == 0
    client.post('/expenses/products', data={'key': key, 'action': 'save', 'ingredient_id': milk, 'factor': '0,75'})
    assert one('SELECT quantity FROM ingredients WHERE id = ?', milk) == 7   # 1 + 8 x 0.75
    assert round(one('SELECT unit_price FROM ingredients WHERE id = ?', milk), 2) == 8.39
    assert 'ALPRO 750ML' not in client.get('/expenses/products').text

    # the next invoice books itself, but a seller nobody approved stays pending
    ksef.sync(Fake([meta('a2', 'A-2', 173.33)]), dt.date(2026, 12, 1), pause=0)
    assert one('SELECT quantity FROM ingredients WHERE id = ?', milk) == 13
    assert one('SELECT COUNT(*) FROM expenses') == 0
    first = one("SELECT id FROM parsed_invoices WHERE file_id = 'ksef:a1'")
    client.post(f'/expenses/approve-invoice/{first}', data={'category': 'Продукти'})
    ksef.sync(Fake([meta('a3', 'A-3', 99)]), dt.date(2026, 12, 1), pause=0)
    assert one("SELECT expense_status FROM parsed_invoices WHERE file_id = 'ksef:a3'") == 'added'
    assert one('SELECT COUNT(*) FROM expenses') == 2
    assert 'KSeF: нових фактур 1' in quiet_telegram[-1]

    # skipping an invoice takes its stock back
    second = one("SELECT id FROM parsed_invoices WHERE file_id = 'ksef:a2'")
    before = one('SELECT quantity FROM ingredients WHERE id = ?', milk)
    client.post(f'/expenses/skip-invoice/{second}')
    assert one('SELECT quantity FROM ingredients WHERE id = ?', milk) == before - 6


def test_stock_ignores_goods_already_counted_old_invoices_and_corrections(monkeypatch):
    db = app_db.get_db()
    milk = db.execute("INSERT INTO ingredients (name, unit, quantity, min_quantity, unit_price) "
                      "VALUES ('Migdal', 'L', 5, 0, 8)").lastrowid
    db.execute("INSERT INTO supplier_products (key, ingredient_id, factor) VALUES ('name:MAKRO:ALPRO 750ML', ?, 0.75)", (milk,))
    count = db.execute("INSERT INTO stock_counts (date) VALUES ('2026-12-10')").lastrowid
    db.execute('INSERT INTO stock_count_items (stock_count_id, ingredient_id, expected, actual, difference) '
               'VALUES (?, ?, 0, 5, 0)', (count, milk))
    db.commit()
    db.close()
    ksef.sync(Fake([meta('c1', 'C-1', 1)]), dt.date(2026, 12, 1), pause=0)  # issued on the count day
    later = dict(meta('c2', 'C-2', 2), issueDate='2026-12-12', invoiceType='Kor')
    ksef.sync(Fake([later]), dt.date(2026, 12, 1), pause=0)
    monkeypatch.setenv('KSEF_STOCK_FROM', '2026-12-20')
    ksef.sync(Fake([dict(meta('c3', 'C-3', 3), issueDate='2026-12-15')]), dt.date(2026, 12, 1), pause=0)
    assert one('SELECT COUNT(*) FROM deliveries') == 0
    ksef.sync(Fake([dict(meta('c4', 'C-4', 4), issueDate='2026-12-21')]), dt.date(2026, 12, 1), pause=0)
    assert one('SELECT quantity FROM ingredients WHERE id = ?', milk) == 11
