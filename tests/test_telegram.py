"""Telegram recipients: comma-separated TELEGRAM_CHAT_ID fan-out."""
import json
from unittest.mock import patch

from app import telegram_bot as tb


def _sent_ids(mock_urlopen):
    return [json.loads(c.args[0].data)['chat_id'] for c in mock_urlopen.call_args_list]


def test_broadcast_to_all_recipients():
    with patch.object(tb, 'TOKEN', 'x'), patch.object(tb, 'CHAT_IDS', ['111', '222']), \
            patch.object(tb, 'urlopen') as m:
        tb.send_message('hi')
    assert _sent_ids(m) == ['111', '222']


def test_explicit_chat_id_only_that_chat():
    with patch.object(tb, 'TOKEN', 'x'), patch.object(tb, 'CHAT_IDS', ['111', '222']), \
            patch.object(tb, 'urlopen') as m:
        tb.send_message('hi', '333')
    assert _sent_ids(m) == ['333']


def test_one_failure_does_not_stop_others():
    with patch.object(tb, 'TOKEN', 'x'), patch.object(tb, 'CHAT_IDS', ['111', '222']), \
            patch.object(tb, 'urlopen', side_effect=[Exception('blocked'), None]) as m:
        tb.send_message('hi')
    assert _sent_ids(m) == ['111', '222']


def test_get_shift_staff_aggregates_by_employee():
    from app import gopos_api
    pages = [
        {'data': [
            {'employee': {'name': 'Alina'}, 'closed_at': '2026-11-05T07:41:00'},
            {'employee': {'name': 'Nastia'}, 'closed_at': '2026-11-05T13:02:00'},
            {'employee': {'name': 'Alina'}, 'closed_at': '2026-11-05T12:10:00'},
        ]},
        {'data': [{'employee': None, 'closed_at': '2026-11-05T18:55:00'}]},
        {'data': []},
    ]
    with patch.object(gopos_api, 'api_get', side_effect=pages):
        staff = gopos_api.shift_staff(gopos_api.fetch_closed_orders('2026-11-05', 'employee'))
    assert staff == [
        {'name': 'Alina', 'orders': 2, 'first': '07:41', 'last': '12:10'},
        {'name': 'Nastia', 'orders': 1, 'first': '13:02', 'last': '13:02'},
        {'name': '—', 'orders': 1, 'first': '18:55', 'last': '18:55'},
    ]


def _item(name, base, paid, qty=1, status='ACTIVE'):
    return {'name': name, 'quantity': qty, 'status': status,
            'base_unit_price': {'amount': base},
            'sub_total_price': {'amount': base * qty}, 'total_price': {'amount': paid}}


SAMPLE_ORDERS = [
    {'employee': {'name': 'Alina'}, 'closed_at': '2026-11-05T08:01:00',
     'promotions': [{'name': 'Staff'}],
     'items': [_item('Cappuccino', 18, 0, qty=2), _item('Milk oatmeal', 3, 0), _item('Brownie', 14, 0)]},
    {'employee': {'name': 'Alina'}, 'closed_at': '2026-11-05T17:56:00',
     'promotions': [{'name': 'write-off'}],
     'items': [_item('Bułka z makiem', 12, 0, qty=3)]},
    {'employee': {'name': 'Alina'}, 'closed_at': '2026-11-05T12:00:00', 'promotions': [],
     'items': [_item('Latte', 20, 20)]},
    {'employee': {'name': 'Alina'}, 'closed_at': '2026-11-05T12:30:00',
     'promotions': [{'name': '50% Cookie Countdown'}],
     'items': [_item('Cookie', 16, 8), _item('Latte', 20, 20)]},
]


def test_discounted_items_counts_only_reduced_items():
    from app import gopos_api
    d = gopos_api.discounted_items(SAMPLE_ORDERS)
    assert d['staff']['Cappuccino'] == {'qty': 2, 'value': 36, 'unit_price': 18}
    assert d['write-off']['Bułka z makiem']['qty'] == 3
    assert 'Latte' not in d['50% cookie countdown']  # full price item in a discounted order


def test_daily_report_blocks_and_survives_api_failure(tmp_path, monkeypatch):
    from app import gopos_api
    from app.db import init_db, get_db
    monkeypatch.setattr('app.db.DB_PATH', tmp_path / 'test.db')
    init_db()
    db = get_db()
    db.executemany('INSERT INTO pos_products (product_name, category) VALUES (?, ?)',
                   [('Cappuccino', 'Coffee'), ('Milk oatmeal', 'Coffee'), ('Brownie', 'Bakery')])
    db.commit()
    db.close()

    with patch.object(tb, 'send_message') as send, \
            patch.object(gopos_api, 'fetch_closed_orders', return_value=SAMPLE_ORDERS):
        tb.daily_report()
    text = send.call_args.args[0]
    assert 'Alina — 08:01–17:56, 4 orders' in text
    assert '☕ <b>Staff drinks:</b> 2 — 53 zł' in text  # 36 coffee + 3 milk + 14 brownie
    assert '  Cappuccino ×2' in text and '  + Brownie' in text and 'Milk oatmeal' not in text
    assert '🗑 <b>Write-off:</b> 3 pcs — 36 zł' in text and 'Bułka z makiem ×3' in text

    with patch.object(tb, 'send_message') as send, \
            patch.object(gopos_api, 'fetch_closed_orders', side_effect=Exception('down')):
        tb.daily_report()
    text = send.call_args.args[0]
    assert send.called and 'Shift' not in text and 'Staff' not in text


def _report_db(tmp_path, monkeypatch):
    from app.db import init_db
    monkeypatch.setattr('app.db.DB_PATH', tmp_path / 'test.db')
    init_db()


def test_report_debug_footer_only_for_admin(tmp_path, monkeypatch):
    from app import gopos_api
    _report_db(tmp_path, monkeypatch)
    with patch.object(tb, 'CHAT_IDS', ['111', '222']), patch.object(tb, 'ADMIN_CHAT_ID', '111'), \
            patch.object(tb, 'send_message') as send, \
            patch.object(gopos_api, 'fetch_closed_orders', return_value=SAMPLE_ORDERS + [
                # GoPOS has 50 zł the (empty) DB doesn't → mismatch → footer shown
                {'closed_at': '2026-11-05T15:00:00', 'total_price': {'amount': 50}, 'items': []}]):
        tb.daily_report()
    sent = {c.args[1]: c.args[0] for c in send.call_args_list}
    assert set(sent) == {'111', '222'}
    assert '🔧 <b>debug</b>' in sent['111'] and 'DB vs GoPOS' in sent['111']
    assert '🔧' not in sent['222'] and 'DB vs GoPOS' not in sent['222']
    assert sent['111'].startswith(sent['222'])  # same report, admin just has the tail


def test_report_debug_shows_gopos_failure(tmp_path, monkeypatch):
    from app import gopos_api
    _report_db(tmp_path, monkeypatch)
    with patch.object(tb, 'CHAT_IDS', ['111']), patch.object(tb, 'ADMIN_CHAT_ID', '111'), \
            patch.object(tb, 'send_message') as send, \
            patch.object(gopos_api, 'fetch_closed_orders', side_effect=RuntimeError('422')):
        tb.daily_report()
    assert 'GoPOS: <b>FAILED</b>' in send.call_args.args[0]


def test_alert_admin_goes_to_admin_only():
    with patch.object(tb, 'TOKEN', 'x'), patch.object(tb, 'CHAT_IDS', ['111', '222']), \
            patch.object(tb, 'ADMIN_CHAT_ID', '111'), patch.object(tb, 'urlopen') as m:
        tb.alert_admin('Daily GoPOS sync', ValueError('<boom>'))
    assert _sent_ids(m) == ['111']
    body = json.loads(m.call_args.args[0].data)['text']
    assert 'Daily GoPOS sync failed' in body and '&lt;boom&gt;' in body


def test_invoice_errors_admin_only_summary_to_all():
    from app.services import invoice_processing as ip
    with patch.object(tb, 'send_message') as send, patch.object(tb, 'send_admin') as admin:
        ip._send_summary_notification('2026-11', [{'vendor': 'A', 'total': 10}], [], ['x.pdf: bad'])
    assert 'Чекають підтвердження: 1' in send.call_args.args[0]
    assert 'x.pdf: bad' in admin.call_args.args[0]
    assert 'x.pdf' not in send.call_args.args[0]


def test_no_debug_footer_when_healthy(tmp_path, monkeypatch):
    from app import gopos_api
    _report_db(tmp_path, monkeypatch)  # empty DB: 0 zł revenue, no sync_log rows
    with patch.object(tb, 'CHAT_IDS', ['111']), patch.object(tb, 'ADMIN_CHAT_ID', '111'), \
            patch.object(tb, 'send_message') as send, \
            patch.object(gopos_api, 'fetch_closed_orders', return_value=[]):
        tb.daily_report()
    assert 'debug' not in send.call_args.args[0]


def test_debug_footer_on_failed_sync():
    footer = tb._debug_footer(100, [{'total_price': {'amount': 100}}], None, 1.0,
                              {'status': 'error', 'finished_at': '2026-11-05 19:00', 'started_at': '',
                               'message': '401 token'}, {})
    assert 'last sync: <b>error</b>' in footer and 'DB vs GoPOS' not in footer


def _order(paid, *names, status='ACTIVE'):
    return {'total_price': {'amount': paid}, 'closed_at': '2026-11-05T12:00:00', 'promotions': [],
            'items': [_item(n, paid / max(len(names), 1), paid / max(len(names), 1), status=status) for n in names]}


TAKEAWAY_ORDERS = [
    _order(20, 'Latte', 'To-go cup'),      # takeaway
    _order(40, 'Flat White', 'Brownie'),   # dine-in
    _order(30, 'Cookie', 'To-go box'),     # takeaway (box, no cup)
    _order(50, 'Latte', 'Brownie'),        # dine-in
    _order(10, 'Latte', 'To-go cup', status='REMOVED'),  # a removed cup does not count
]


def test_takeaway_stats_uses_cup_and_box_markers():
    from app import gopos_api
    assert gopos_api.is_takeaway(TAKEAWAY_ORDERS[0]) and gopos_api.is_takeaway(TAKEAWAY_ORDERS[2])
    assert not gopos_api.is_takeaway(TAKEAWAY_ORDERS[1]) and not gopos_api.is_takeaway(TAKEAWAY_ORDERS[4])
    t = gopos_api.takeaway_stats(TAKEAWAY_ORDERS)
    assert t == {'orders': 5, 'revenue': 150.0, 'takeaway_orders': 2, 'takeaway_revenue': 50.0,
                 'delivery_orders': 0, 'delivery_revenue': 0.0, 'delivery_sources': {}}


def test_order_channel_reads_bill_type_source_and_cup_modifier():
    from app import gopos_api
    cup_mod = _order(18, 'Cappuccino')
    cup_mod['items'][0]['sub_items'] = [{'name': 'To-go cup', 'status': 'INCLUDED', 'quantity': 1}]
    assert gopos_api.order_channel(cup_mod) == 'takeaway'               # cup as a modifier
    assert gopos_api.order_channel({**_order(18, 'Cappuccino'), 'type': 'PICK_UP'}) == 'takeaway'
    glovo = {**_order(109, 'Salmon bagel.', 'To-go box'), 'source': 'Glovo', 'type': 'DINE_IN'}
    assert gopos_api.order_channel(glovo) == 'delivery'                  # platform wins over the box
    assert gopos_api.delivery_source(glovo) == 'Glovo'
    dostawa = {**_order(50, 'Shakshuka.'), 'source': 'GoPOS', 'type': 'DELIVERY'}
    assert gopos_api.delivery_source(dostawa) == 'Dostawa'
    assert gopos_api.order_channel({**_order(40, 'Latte'), 'source': 'GoPOS', 'type': 'DINE_IN'}) == 'dine_in'
    t = gopos_api.takeaway_stats([glovo, glovo, dostawa, cup_mod])
    assert (t['delivery_orders'], t['delivery_revenue'], t['takeaway_orders']) == (3, 268.0, 1)
    assert t['delivery_sources'] == {'Glovo': 2, 'Dostawa': 1}


def test_delivery_line_and_dine_in_excludes_delivery():
    t = {'orders': 10, 'revenue': 400.0, 'takeaway_orders': 4, 'takeaway_revenue': 100.0,
         'delivery_orders': 2, 'delivery_revenue': 140.0, 'delivery_sources': {'Glovo': 2}}
    assert tb._delivery_line(t) == '2 orders, 140 zł (Glovo 2)'
    # dine-in: 4 orders paying 160 zł → avg 40
    assert tb._takeaway_line(t) == '40% of orders, 25% of revenue (avg check 25 vs 40 zł dine-in)'


def test_takeaway_line_format():
    t = {'orders': 5, 'revenue': 150.0, 'takeaway_orders': 2, 'takeaway_revenue': 50.0}
    assert tb._takeaway_line(t) == '40% of orders, 33% of revenue (avg check 25 vs 33 zł dine-in)'
    # nothing but takeaway: no division by zero on the dine-in side
    assert tb._takeaway_line({'orders': 2, 'revenue': 50.0, 'takeaway_orders': 2, 'takeaway_revenue': 50.0}) \
        == '100% of orders, 100% of revenue'


def test_daily_report_has_takeaway_line_only_when_there_is_takeaway(tmp_path, monkeypatch):
    from app import gopos_api
    _report_db(tmp_path, monkeypatch)
    with patch.object(tb, 'send_message') as send, \
            patch.object(gopos_api, 'fetch_closed_orders', return_value=TAKEAWAY_ORDERS):
        tb.daily_report()
    assert '🥤 <b>Takeaway:</b> 40% of orders' in send.call_args.args[0]

    with patch.object(tb, 'send_message') as send, \
            patch.object(gopos_api, 'fetch_closed_orders', return_value=[TAKEAWAY_ORDERS[1]]):
        tb.daily_report()
    assert 'Takeaway' not in send.call_args.args[0] and 'Delivery' not in send.call_args.args[0]

    glovo = {**_order(109, 'Salmon bagel.'), 'source': 'Glovo'}
    with patch.object(tb, 'send_message') as send, \
            patch.object(gopos_api, 'fetch_closed_orders', return_value=[TAKEAWAY_ORDERS[1], glovo]):
        tb.daily_report()
    assert '🛵 <b>Delivery:</b> 1 order, 109 zł (Glovo 1)' in send.call_args.args[0]


def test_bakery_block_splits_half_price_full_price_and_written_off():
    from app import gopos_api
    from app.telegram_bot import _bakery_lines
    categories = {'Kardamonka': 'Bakery', 'Bułka z makiem': 'Bakery', 'Latte': 'Coffee', 'Banana Bread': 'Bakery'}

    def order(closed, promo, *items):
        return {'closed_at': closed, 'promotions': [{'name': promo}] if promo else [], 'items': list(items)}

    orders = [
        order('2026-12-26T15:59:00', None, _item('Kardamonka', 14, 14)),
        order('2026-12-26T16:00:00', None, _item('Kardamonka', 14, 28, qty=2), _item('Latte', 18, 18), _item('Banana Bread', 16, 16)),
        order('2026-12-26T16:30:00', '50% Cookie Countdown', _item('Bułka z makiem', 14, 7)),
        order('2026-12-26T17:00:00', '15', _item('Kardamonka', 14, 11.9)),
        order('2026-12-26T18:00:00', 'write-off', _item('Bułka z makiem', 14, 0), _item('Latte', 18, 0)),
    ]
    text = '\n'.join(_bakery_lines(orders, gopos_api.discounted_items(orders), categories))
    assert '50% off: 1 — Bułka z makiem' in text
    assert 'Buns at full price after 16:00: 2 — Kardamonka ×2' in text
    assert 'Written off: 1 — Bułka z makiem' in text and 'Latte' not in text
    assert _bakery_lines(orders[:1], {}, categories) == []
