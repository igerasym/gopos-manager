"""GoPos item → sales money fields (sub_total_price = BEFORE discount, total_price = AFTER)."""
from unittest.mock import patch

from app import gopos_api as ga


def _it(item_id, before, paid, qty=1, name='X'):
    return {'item_id': item_id, 'name': name, 'quantity': qty, 'status': 'ACTIVE',
            'sub_total_price': {'amount': before}, 'total_price': {'amount': paid}}


def test_full_price_item_23pct():
    a = ga.item_amounts(_it(1, 20, 20), {}, {1: 23})
    assert a == {'total_money': 20, 'net_total': 16.26, 'discount': 0, 'net_profit': 20}


def test_staff_100pct_discount():
    # real Staff order: Cappuccino 22 zł → paid 0
    a = ga.item_amounts(_it(1, 22, 0), {}, {1: 8})
    assert a == {'total_money': 0, 'net_total': 0, 'discount': 22, 'net_profit': 22}


def test_cookie_countdown_half_price():
    a = ga.item_amounts(_it(2, 16, 8), {}, {2: 5})
    assert a['total_money'] == 8 and a['discount'] == 8 and a['net_profit'] == 16
    assert a['net_total'] == round(8 / 1.05, 2)


def test_unknown_item_uses_order_net_ratio():
    order = {'total_price': {'amount': 100}, 'total_price_net': {'amount': 81.30}}
    a = ga.item_amounts(_it(999, 50, 50), order, {})
    assert a['net_total'] == 40.65


def test_sync_orders_for_date_writes_fixed_fields(tmp_path, monkeypatch):
    from app.db import init_db, get_db
    monkeypatch.setattr('app.db.DB_PATH', tmp_path / 'test.db')
    init_db()
    orders = {'data': [{'total_price': {'amount': 22}, 'total_price_net': {'amount': 20.37},
                        'items': [_it(1, 22, 22, name='Cappuccino'), _it(1, 22, 0, name='Cappuccino')]}]}
    with patch.object(ga, 'api_get', side_effect=[orders, {'data': []}]), \
            patch.object(ga, 'get_item_tax_rates', return_value={1: 8}):
        ga.sync_orders_for_date('2026-11-05')
    r = get_db().execute("SELECT * FROM sales WHERE product_name = 'Cappuccino'").fetchone()
    assert (r['quantity'], r['total_money'], r['discount'], r['net_profit']) == (2, 22, 22, 44)
    assert r['net_total'] == round(22 / 1.08, 2)
    assert r['net_total'] < r['total_money']  # the old bug made net > paid


def test_resync_does_not_touch_inventory():
    with patch.object(ga, 'sync_orders_for_date') as s, patch.object(ga, '_deduct_inventory') as d, \
            patch.object(ga, '_start_sync_log', return_value=1), patch.object(ga, '_finish_sync_log'):
        assert ga.resync_sales('2026-10-30', '2026-11-01') == 3
    assert s.call_count == 3 and not d.called


def test_unknown_items_take_order_residual_net():
    # 23% known coffee 20 zł (net 16.26) + unknown 8%-food 10.80 zł (net 10.00); order net 26.26
    order = {'total_price': {'amount': 30.80}, 'total_price_net': {'amount': 26.26},
             'items': [_it(1, 20, 20), _it(999, 10.80, 10.80), {'status': 'REMOVED', 'item_id': 1}]}
    rows = ga.order_item_amounts(order, {1: 23})
    assert len(rows) == 2
    assert [a['net_total'] for _, a in rows] == [16.26, 10.0]
    assert round(sum(a['net_total'] for _, a in rows), 2) == 26.26


def _sub(name, item_id, before, paid=None, qty=1, status='ACTIVE'):
    return {'item_id': item_id, 'name': name, 'quantity': qty, 'status': status,
            'sub_total_price': {'amount': before}, 'total_price': {'amount': before if paid is None else paid}}


def _parent(name, item_id, before, paid, subs, qty=1):
    return {**_it(item_id, before, paid, qty=qty, name=name), 'sub_items': subs}


def test_modifiers_become_their_own_lines():
    # real order 45844: Cappuccino 17 + To-go cup 1 (INCLUDED) = 18; real order 45905: Matcha Latte ×2
    # with "Milk coconut" ×1 per drink = 2 milks, 4 zł, parent total 48
    order = {'items': [
        _parent('Cappuccino', 3, 18, 18, [_sub('To-go cup', 27, 1, status='INCLUDED')]),
        _parent('Matcha Latte', 15, 48, 48, [_sub('Milk coconut', 24, 4)], qty=2),
        _parent('Latte', 6, 21, 21, [_sub('Iced', 132, 2), _sub('Decaf', 133, 0),
                                     _sub('Syrop', 50, 1, status='REMOVED')]),
    ]}
    lines = [(ln['name'], ln['quantity'], ln['total_price']['amount']) for ln in ga.order_lines(order)]
    assert lines == [('Cappuccino', 1, 17.0), ('To-go cup', 1, 1.0),
                     ('Matcha Latte', 2, 44.0), ('Milk coconut', 2, 4.0),
                     ('Latte', 1, 19.0), ('Iced', 1, 2.0), ('Decaf', 1, 0.0)]  # the removed syrup is gone


def test_discount_on_the_drink_covers_its_modifiers():
    # Staff: Cappuccino 17 + oat milk 2 = 19 before, paid 0 → both lines paid 0, discount 17 and 2
    order = {'total_price': {'amount': 0}, 'total_price_net': {'amount': 0},
             'items': [_parent('Cappuccino', 3, 19, 0, [_sub('Milk oatmeal', 24, 2)])]}
    rows = ga.order_item_amounts(order, {3: 23, 24: 23})
    assert [(it['name'], a['total_money'], a['discount']) for it, a in rows] == \
        [('Cappuccino', 0, 17), ('Milk oatmeal', 0, 2)]
    # half price: the paid amount is shared by price before discount
    order['items'] = [_parent('Cappuccino', 3, 20, 10, [_sub('Milk oatmeal', 24, 2)])]
    rows = ga.order_item_amounts(order, {3: 23, 24: 23})
    assert [a['total_money'] for _, a in rows] == [9.0, 1.0]


def test_modifier_vat_is_its_own_rate():
    # Syrnyky 8 % + To-go box 23 %: net = 41/1.08 + 1/1.23
    order = {'items': [_parent('Syrnyky Raspberry', 70, 42, 42, [_sub('To-go box', 218, 1, status='INCLUDED')])]}
    rows = ga.order_item_amounts(order, {70: 8, 218: 23})
    assert [a['net_total'] for _, a in rows] == [round(41 / 1.08, 2), round(1 / 1.23, 2)]


def test_sync_writes_modifier_rows_and_keeps_the_day_total(tmp_path, monkeypatch):
    from app.db import init_db, get_db
    monkeypatch.setattr('app.db.DB_PATH', tmp_path / 'test.db')
    init_db()
    orders = {'data': [{'id': 1, 'type': 'PICK_UP', 'total_price': {'amount': 39},
                        'total_price_net': {'amount': 31.71},
                        'items': [_parent('Cappuccino', 3, 20, 20, [_sub('Milk oatmeal', 24, 2),
                                                                    _sub('To-go cup', 27, 1, status='INCLUDED')]),
                                  _parent('Cappuccino', 3, 19, 19, [_sub('Iced', 132, 2)])]}]}
    with patch.object(ga, 'api_get', side_effect=[orders, {'data': []}]), \
            patch.object(ga, 'get_item_tax_rates', return_value={3: 23, 24: 23, 27: 23, 132: 23}):
        ga.sync_orders_for_date('2026-12-08')
    db = get_db()
    got = {r['product_name']: (r['quantity'], r['total_money'])
           for r in db.execute("SELECT * FROM sales WHERE date = '2026-12-08'")}
    assert got == {'Cappuccino': (2, 34.0), 'Milk oatmeal': (1, 2.0), 'To-go cup': (1, 1.0), 'Iced': (1, 2.0)}
    assert db.execute("SELECT SUM(total_money) FROM sales").fetchone()[0] == 39


def test_writeoff_logs_the_modifiers_of_a_written_off_drink(tmp_path, monkeypatch):
    from app.db import init_db, get_db
    monkeypatch.setattr('app.db.DB_PATH', tmp_path / 'test.db')
    init_db()
    order = {'promotions': [{'name': 'write-off'}],
             'items': [_parent('Latte', 6, 21, 0, [_sub('Milk oatmeal', 24, 2)])]}
    assert ga.sync_writeoffs_for_date('2026-12-08', [order]) == 2
    rows = {r['product_name']: r['quantity'] for r in get_db().execute('SELECT * FROM wastage')}
    assert rows == {'Latte': 1, 'Milk oatmeal': 1}
