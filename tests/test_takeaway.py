"""Takeaway split stored at sync time and served to the Telegram bot (tool + /takeaway skill)."""
from unittest.mock import patch

import pytest

from app import gopos_api as ga
from app import telegram_skills as skills
from app import telegram_tools as tt
from app.db import init_db, get_db

TODAY = '2026-11-25'  # Wednesday


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setattr('app.db.DB_PATH', tmp_path / 'test.db')
    init_db()
    yield


def _it(name, paid=10):
    return {'item_id': 1, 'name': name, 'quantity': 1, 'status': 'ACTIVE',
            'sub_total_price': {'amount': paid}, 'total_price': {'amount': paid}}


def _order(oid, paid, *names):
    return {'id': oid, 'status': 'CLOSED', 'closed_at': '2026-11-05T12:00:00',
            'total_price': {'amount': paid}, 'total_price_net': {'amount': paid / 1.1},
            'items': [_it(n, paid / len(names)) for n in names]}


def _put(day, orders, revenue, t_orders, t_revenue, dl_orders=0, dl_revenue=0.0):
    db = get_db()
    db.execute('INSERT INTO daily_takeaway (date, orders, revenue, takeaway_orders, takeaway_revenue, '
               'delivery_orders, delivery_revenue) VALUES (?, ?, ?, ?, ?, ?, ?)',
               (day, orders, revenue, t_orders, t_revenue, dl_orders, dl_revenue))
    db.commit()
    db.close()


def test_sync_stores_the_takeaway_split():
    orders = [_order(1, 20, 'Latte', 'To-go cup'), _order(2, 40, 'Flat White', 'Brownie'),
              _order(3, 30, 'Cookie', 'To-go box')]
    with patch.object(ga, 'api_get', side_effect=[{'data': orders}, {'data': []}]), \
            patch.object(ga, 'get_item_tax_rates', return_value={1: 8}):
        ga.sync_orders_for_date('2026-11-05')
    row = get_db().execute("SELECT * FROM daily_takeaway WHERE date='2026-11-05'").fetchone()
    assert (row['orders'], row['revenue'], row['takeaway_orders'], row['takeaway_revenue']) == (3, 90.0, 2, 50.0)


def test_resync_replaces_the_day_instead_of_adding():
    for _ in range(2):
        with patch.object(ga, 'api_get', side_effect=[{'data': [_order(1, 20, 'Latte', 'To-go cup')]}, {'data': []}]), \
                patch.object(ga, 'get_item_tax_rates', return_value={1: 8}):
            ga.sync_orders_for_date('2026-11-05')
    assert get_db().execute('SELECT COUNT(*), SUM(orders) FROM daily_takeaway').fetchone()[:] == (1, 1)


def test_backfill_touches_only_the_takeaway_table():
    with patch.object(ga, 'fetch_closed_orders', return_value=[_order(1, 20, 'Latte', 'To-go cup')]):
        assert ga.backfill_takeaway('2026-11-01', '2026-11-02') == 2
    db = get_db()
    assert db.execute('SELECT COUNT(*) FROM daily_takeaway').fetchone()[0] == 2
    assert db.execute('SELECT COUNT(*) FROM sales').fetchone()[0] == 0
    with patch.object(ga, 'fetch_closed_orders', return_value=[]):  # empty answer: keep what we have
        assert ga.backfill_takeaway('2026-11-01', '2026-11-01') == 0
    assert db.execute('SELECT COUNT(*) FROM daily_takeaway').fetchone()[0] == 2


def test_tool_summary_math():
    _put('2026-11-23', 100, 3000.0, 48, 1100.0)
    _put('2026-11-24', 100, 3200.0, 50, 1300.0)
    r = tt.takeaway_summary({'date_from': '2026-11-23', 'date_to': '2026-11-24'}, TODAY)
    assert r['orders'] == 200 and r['takeaway_orders'] == 98
    assert r['takeaway_share_of_orders_pct'] == 49.0
    assert r['takeaway_revenue_zl'] == 2400.0 and r['dine_in_revenue_zl'] == 3800.0
    assert r['takeaway_share_of_revenue_pct'] == 38.7
    assert r['avg_check_takeaway_zl'] == 24.49 and r['avg_check_dine_in_zl'] == 37.25
    assert r['days_with_data'] == 2 and 'To-go cup' in r['note']
    assert r['delivery_orders'] == 0 and r['avg_check_delivery_zl'] is None


def test_tool_takes_delivery_out_of_dine_in():
    # 100 orders 3000 zł: 40 takeaway 1000 zł, 10 delivery 600 zł → 50 dine-in 1400 zł
    _put('2026-11-23', 100, 3000.0, 40, 1000.0, 10, 600.0)
    r = tt.takeaway_summary({'date_from': '2026-11-23', 'date_to': '2026-11-23'}, TODAY)
    assert r['delivery_orders'] == 10 and r['delivery_revenue_zl'] == 600.0
    assert r['delivery_share_of_revenue_pct'] == 20.0 and r['avg_check_delivery_zl'] == 60.0
    assert r['dine_in_revenue_zl'] == 1400.0 and r['avg_check_dine_in_zl'] == 28.0


def test_sync_stores_delivery_and_pick_up_orders():
    glovo = {**_order(1, 109, 'Salmon bagel.'), 'source': 'Glovo', 'type': 'DINE_IN'}
    pick_up = {**_order(2, 18, 'Cappuccino'), 'source': 'GoPOS', 'type': 'PICK_UP'}
    dine = {**_order(3, 40, 'Flat White'), 'source': 'GoPOS', 'type': 'DINE_IN'}
    with patch.object(ga, 'api_get', side_effect=[{'data': [glovo, pick_up, dine]}, {'data': []}]), \
            patch.object(ga, 'get_item_tax_rates', return_value={1: 8}):
        ga.sync_orders_for_date('2026-12-08')
    row = get_db().execute("SELECT * FROM daily_takeaway WHERE date='2026-12-08'").fetchone()
    assert (row['orders'], row['takeaway_orders'], row['takeaway_revenue']) == (3, 1, 18.0)
    assert (row['delivery_orders'], row['delivery_revenue']) == (1, 109.0)


def test_skill_shows_delivery_line():
    _put('2026-11-20', 100, 3000.0, 48, 1100.0, 5, 450.0)
    out = skills.takeaway_week(TODAY, False)
    assert '🛵 Доставка: 5 замовлень' in out and '15% виручки' in out


def test_tool_without_data_and_with_bad_dates():
    r = tt.run_tool('takeaway_summary', {'date_from': '2026-11-01', 'date_to': '2026-11-02'}, TODAY, False)
    assert r['no_data'] is True and 'orders' not in r
    assert 'error' in tt.run_tool('takeaway_summary', {'date_from': 'nope'}, TODAY, False)


def test_tool_is_available_without_finance():
    assert any(s['toolSpec']['name'] == 'takeaway_summary' for s in tt.tool_specs(False))


def test_skill_compares_two_weeks_and_warns_about_gaps():
    # today Wed 11-25: last complete week 11-18..11-24, week before 11-11..11-17
    for d in ('2026-11-18', '2026-11-19', '2026-11-20'):
        _put(d, 100, 3000.0, 48, 1100.0)
    _put('2026-11-12', 100, 3000.0, 40, 900.0)
    out = skills.takeaway_week(TODAY, False)
    assert '2026-11-18 – 2026-11-24' in out
    assert 'Замовлень: 48% (144 з 300)' in out and 'Чек: 23 zł на виніс vs 37 zł в залі' in out
    assert 'Тиждень до того: 40% замовлень' in out
    assert 'Дані лише за 3 з 7 днів' in out and 'стаканчик' in out


def test_skill_without_data():
    assert 'даних ще немає' in skills.takeaway_week(TODAY, False)


def test_skill_is_registered_for_every_chat():
    assert 'takeaway' in skills.available(False)


def test_cup_line_takes_the_size_of_its_drink():
    from app.gopos_api import order_lines

    def drink(name):
        price = {'amount': 20}
        return {'name': name, 'status': 'ACTIVE', 'quantity': 2, 'sub_total_price': price, 'total_price': price,
                'sub_items': [{'name': 'To-go cup', 'status': 'INCLUDED', 'quantity': 1,
                               'sub_total_price': {'amount': 1}, 'total_price': {'amount': 1}}]}

    own_cup = {'name': 'To-go cup', 'status': 'ACTIVE', 'quantity': 1}
    order = {'items': [drink('Latte'), drink('Espresso'), drink('Flat White'), own_cup]}
    lines = order_lines(order, {'Latte': 'big', 'Espresso': 'small'})
    cups = [(line['name'], line['quantity']) for line in lines if line['name'].startswith('To-go')]
    assert cups == [('To-go cup big', 2), ('To-go cup small', 2), ('To-go cup', 2), ('To-go cup', 1)]


def test_cup_size_is_set_on_the_card_and_survives_a_resave(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app import db as app_db
    from app.gopos_api import cup_sizes
    from app.routes.recipes import save_recipe_card, set_cup_size
    monkeypatch.setattr(app_db, 'DB_PATH', tmp_path / 'cups.db')
    req = SimpleNamespace(headers={})
    app_db.init_db()
    asyncio.run(save_recipe_card(req, 'Latte', 'Бар', '', ''))
    asyncio.run(set_cup_size(req, 'Latte', 'big'))
    asyncio.run(set_cup_size(req, 'Latte', 'huge'))  # unknown value is ignored
    asyncio.run(save_recipe_card(req, 'Latte', 'Бар', '300 ml', ''))
    assert cup_sizes() == {'Latte': 'big'}
