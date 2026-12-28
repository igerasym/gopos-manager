"""Incoming invoices from KSeF (Polish national e-invoice system), API 2.0, read-only.

Needs KSEF_TOKEN (permission InvoiceRead) and KSEF_NIP in the environment. New invoices land in
`parsed_invoices` as pending: a person approves them on the Expenses page, nothing else changes.
`file_id` is 'ksef:<KSeF number>'. Docs: https://github.com/CIRFMF/ksef-docs
"""
import base64
import datetime as dt
import json
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET

import requests

from app.db import get_db
from app.services import intake

log = logging.getLogger(__name__)

API = 'https://api.ksef.mf.gov.pl/v2'
# KSeF allows 16 invoice downloads a minute and 64 an hour; the rest wait for the next run
DOWNLOAD_PAUSE = 4.0
MAX_PER_RUN = 60
_LOCK = threading.Lock()


class KsefError(Exception):
    pass


def configured() -> bool:
    return bool(os.getenv('KSEF_TOKEN') and os.getenv('KSEF_NIP'))


class Client:
    def __init__(self):
        self.http = requests.Session()
        self.auth = {}

    def _call(self, method: str, path: str, **kwargs):
        kwargs.setdefault('timeout', 60)
        kwargs.setdefault('headers', self.auth)
        r = self.http.request(method, API + path, **kwargs)
        if r.status_code >= 300:
            # never include the request: it carries the token
            raise KsefError(f'KSeF {method} {path} -> {r.status_code} {r.text[:200]}')
        return r

    def login(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        certs = self._call('GET', '/security/public-key-certificates').json()
        cert = next(c for c in certs if 'KsefTokenEncryption' in c['usage'])
        key = x509.load_der_x509_certificate(base64.b64decode(cert['certificate'])).public_key()
        ch = self._call('POST', '/auth/challenge').json()
        ts = ch.get('timestampMs') or int(
            dt.datetime.fromisoformat(ch['timestamp'].replace('Z', '+00:00')).timestamp() * 1000)
        secret = key.encrypt(f"{os.environ['KSEF_TOKEN']}|{ts}".encode(), padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        body = {'challenge': ch['challenge'], 'encryptedToken': base64.b64encode(secret).decode(),
                'contextIdentifier': {'type': 'Nip', 'value': os.environ['KSEF_NIP']}}
        if 'publicKeyId' in cert:
            body['publicKeyId'] = cert['publicKeyId']
        started = self._call('POST', '/auth/ksef-token', json=body).json()
        temp = {'Authorization': 'Bearer ' + started['authenticationToken']['token']}
        for _ in range(30):
            status = self._call('GET', f"/auth/{started['referenceNumber']}", headers=temp).json()['status']
            if status['code'] != 100:
                break
            time.sleep(1)
        if status['code'] != 200:
            raise KsefError(f"KSeF login failed: {status['code']} {status.get('description')}")
        tokens = self._call('POST', '/auth/token/redeem', headers=temp).json()
        self.auth = {'Authorization': 'Bearer ' + tokens['accessToken']['token']}

    def incoming(self, since: dt.date) -> list:
        """Metadata of invoices where we are the buyer, stored in KSeF since `since`."""
        query = {'subjectType': 'Subject2', 'dateRange': {
            'dateType': 'PermanentStorage', 'from': f'{since.isoformat()}T00:00:00+00:00'}}
        found, page = [], 0
        while True:
            r = self._call('POST', '/invoices/query/metadata', json=query,
                           params={'pageOffset': page, 'pageSize': 250, 'sortOrder': 'Asc'}).json()
            found += r['invoices']
            if not r.get('hasMore'):
                return found
            page += 1

    def invoice_xml(self, ksef_number: str) -> bytes:
        return self._call('GET', f'/invoices/ksef/{ksef_number}').content


def _num(text) -> float:
    try:
        return float(str(text).replace(',', '.'))
    except (TypeError, ValueError):
        return 0.0


def parse_lines(xml: bytes) -> list:
    """[{'name', 'quantity', 'unit', 'unit_price', 'total', 'vat'}], prices GROSS per invoice unit.

    FA(3): P_7 name, P_8A unit, P_8B quantity, P_11 line net after discounts (P_11A line gross for
    invoices priced gross), P_12 VAT rate ('23', '5', 'zw', 'np', ...)."""
    root = ET.fromstring(xml)
    lines = []
    for row in root.iter():
        if row.tag.split('}')[-1] != 'FaWiersz':
            continue
        f = {e.tag.split('}')[-1]: (e.text or '').strip() for e in row}
        if f.get('StanPrzed') == '1':   # correction invoices repeat the old line: keep only the new one
            continue
        rate = re.match(r'\d+', f.get('P_12', ''))
        vat = int(rate.group()) if rate else 0
        if f.get('P_11A'):
            total = _num(f['P_11A'])
        else:
            total = _num(f.get('P_11')) * (1 + vat / 100)
        quantity = _num(f.get('P_8B'))
        unit_price = total / quantity if quantity else 0.0
        if f.get('P_7'):
            lines.append({'name': f['P_7'], 'gtin': f.get('GTIN', ''), 'quantity': quantity, 'unit': f.get('P_8A', ''),
                          'unit_price': round(unit_price, 4), 'total': round(total, 2), 'vat': vat})
    return lines


def _norm(number: str) -> str:
    return re.sub(r'[^0-9A-Z]', '', (number or '').upper())


def _already_have(db, meta: dict) -> bool:
    """The same invoice already came in from Google Drive: same number and same amount."""
    number, gross = _norm(meta.get('invoiceNumber')), meta.get('grossAmount') or 0
    return any(_norm(r['invoice_number']) == number and abs((r['total'] or 0) - gross) < 0.05
               for r in db.execute("SELECT invoice_number, total FROM parsed_invoices WHERE invoice_number != ''"))


def _similar_amount(db, month: str, gross: float) -> bool:
    """Something with this exact amount is already booked or waiting in that month (manual entry,
    or a PDF whose number was misread): worth a look before approving."""
    for table, column in (('expenses', 'amount'), ('parsed_invoices', 'total')):
        if db.execute(f'SELECT 1 FROM {table} WHERE month = ? AND ABS({column} - ?) < 0.01', (month, gross)).fetchone():
            return True
    return False


def _store(db, meta: dict, items: list, status: str):
    from app.gdrive_invoices import classify_vendor

    seller = (meta.get('seller') or {}).get('name') or '—'
    nip = (meta.get('seller') or {}).get('nip') or seller
    category, name = classify_vendor(seller, '')
    month = meta['issueDate'][:7]
    gross = meta.get('grossAmount') or 0
    currency = meta.get('currency') or 'PLN'
    correction = (meta.get('invoiceType') or '').startswith('Kor')
    # a correction repeats the lines with new values: booking them would add the goods twice
    if correction or currency != 'PLN':
        items = [dict(i, no_stock=True) for i in items]
    known = db.execute('SELECT category, name FROM ksef_sellers WHERE nip = ?', (nip,)).fetchone()
    if known:
        category, name = known['category'], known['name']
    similar = status == 'pending' and _similar_amount(db, month, gross)
    # booked without asking only for a seller a person has approved before, with nothing unusual
    auto = status == 'pending' and known and not similar and not correction and currency == 'PLN'
    if currency != 'PLN':
        name += f' ({currency}, перевірте суму)'
    if correction:
        name += ' (коригувальна)'
    if similar:
        name += ' ⚠ схожа сума вже є'
    cur = db.execute('''
        INSERT OR IGNORE INTO parsed_invoices
        (file_id, file_name, invoice_number, folder, month, vendor, category, total, items_json,
         parse_status, expense_status, seller_nip, issue_date)
        VALUES (?, ?, ?, 'KSeF', ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (f"ksef:{meta['ksefNumber']}", f"{seller} {meta.get('invoiceNumber', '')}", meta.get('invoiceNumber', ''),
          month, name, category, gross, json.dumps(items, ensure_ascii=False),
          'duplicate' if status == 'duplicate' else 'parsed', 'skipped' if status == 'duplicate' else 'pending',
          nip, meta['issueDate']))
    if not cur.rowcount:
        return None
    invoice_id = cur.lastrowid
    if auto:
        expense = db.execute(
            'INSERT INTO expenses (name, category, amount, month, recurring, note) VALUES (?, ?, ?, ?, 0, ?)',
            (name, category, gross, month, f"Фактура #{meta.get('invoiceNumber', '')}"))
        db.execute("UPDATE parsed_invoices SET expense_status = 'added', expense_id = ? WHERE id = ?",
                   (expense.lastrowid, invoice_id))
    return {'id': invoice_id, 'auto': bool(auto), 'total': gross}


def _notify(new: int, report: dict, to_confirm: int):
    from html import escape
    lines = [f"🧾 <b>KSeF: нових фактур {new}</b> на {report['total']:,.2f} zł",
             f"у витрати додано самі: {report['auto']}, чекають підтвердження: {new - report['auto']}",
             f"на склад: {report['stock']} позицій, нових товарів без прив'язки: {to_confirm}"]
    if report['suspicious']:
        lines.append('⚠ дивна ціна, на склад не додано: ' + escape(', '.join(report['suspicious'][:5])))
    if report['alerts']:
        lines += ['', '<b>Зміна цін</b>'] + report['alerts'][:10]
    try:
        from app.telegram_bot import send_message
        send_message('\n'.join(lines))
    except Exception as e:
        log.warning(f'KSeF summary not sent: {type(e).__name__}')


def default_since() -> dt.date:
    """KSEF_FROM (YYYY-MM-DD) or the 1st of the previous month."""
    if os.getenv('KSEF_FROM'):
        return dt.date.fromisoformat(os.environ['KSEF_FROM'])
    return (dt.date.today().replace(day=1) - dt.timedelta(days=1)).replace(day=1)


def sync(client=None, since: dt.date = None, pause: float = DOWNLOAD_PAUSE) -> dict:
    """Fetch new incoming invoices. Returns {'new', 'duplicate', 'left'}; 'left' waits for the next run."""
    result = {'new': 0, 'duplicate': 0, 'left': 0}
    if not _LOCK.acquire(blocking=False):
        return result
    try:
        if client is None:
            client = Client()
            client.login()
        found = client.incoming(since or default_since())
        db = get_db()
        report = {'total': 0.0, 'auto': 0, 'stock': 0, 'suspicious': [], 'alerts': []}
        try:
            known = {r['file_id'] for r in db.execute("SELECT file_id FROM parsed_invoices WHERE folder = 'KSeF'")}
            todo = []
            for meta in found:
                if f"ksef:{meta['ksefNumber']}" in known:
                    continue
                if _already_have(db, meta):
                    _store(db, meta, [], 'duplicate')
                    result['duplicate'] += 1
                else:
                    todo.append(meta)
            db.commit()
            for i, meta in enumerate(todo):
                if i >= MAX_PER_RUN:
                    result['left'] = len(todo) - i
                    break
                if i:
                    time.sleep(pause)
                try:
                    items = parse_lines(client.invoice_xml(meta['ksefNumber']))
                except KsefError as e:
                    if '-> 429' not in str(e):
                        raise
                    result['left'] = len(todo) - i
                    break
                stored = _store(db, meta, items, 'pending')
                if stored:
                    booked = intake.apply_invoice(db, stored['id'])
                    report['total'] += stored['total']
                    report['auto'] += stored['auto']
                    report['stock'] += booked['added']
                    report['suspicious'] += booked['suspicious']
                    report['alerts'] += booked['alerts']
                    result['new'] += 1
                db.commit()   # one by one: a later failure keeps what is already fetched
            if result['new']:
                _notify(result['new'], report, len(intake.unconfirmed_products(db)))
        finally:
            db.close()
        log.info(f'KSeF sync: {result}')
        return result
    finally:
        _LOCK.release()
