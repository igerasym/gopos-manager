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
