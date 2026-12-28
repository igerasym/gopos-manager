"""Integration tests for the FastAPI app."""
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.db import init_db, get_db
from app.auth import hash_password, sign_cookie


@pytest.fixture(autouse=True)
def setup_db(tmp_path, monkeypatch):
    """Use a temporary database for each test."""
    db_path = tmp_path / 'test.db'
    # Patch DB_PATH in all modules that import it
    monkeypatch.setattr('app.db.DB_PATH', db_path)
    init_db()
    db = get_db()
    db.execute(
        'INSERT INTO users (username, password_hash, role, display_name) VALUES (?, ?, ?, ?)',
        ('admin', hash_password('admin'), 'admin', 'Admin')
    )
    db.commit()
    db.close()
    yield


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def admin_cookies():
    return {'session': sign_cookie('admin')}


def test_login_page(client):
    r = client.get('/login')
    assert r.status_code == 200
    assert 'Увійти' in r.text


def test_login_wrong_password(client):
    r = client.post('/login', data={'username': 'admin', 'password': 'wrong'})
    assert r.status_code == 200
    assert 'Невірний' in r.text


def test_login_success(client):
    r = client.post('/login', data={'username': 'admin', 'password': 'admin'}, follow_redirects=False)
    assert r.status_code == 302
    assert 'session' in r.cookies


def test_redirect_to_login_without_auth(client):
    r = client.get('/', follow_redirects=False)
    assert r.status_code == 302
    assert '/login' in r.headers['location']


def test_dashboard_with_auth(client, admin_cookies):
    r = client.get('/', cookies=admin_cookies)
    assert r.status_code == 200
    assert 'Дашборд' in r.text or 'Виручка' in r.text


def test_inventory_page(client, admin_cookies):
    r = client.get('/inventory', cookies=admin_cookies)
    assert r.status_code == 200
    assert 'Склад' in r.text


def test_recipes_page(client, admin_cookies):
    r = client.get('/recipes', cookies=admin_cookies)
    assert r.status_code == 200
    assert 'Кухня' in r.text


def test_users_page(client, admin_cookies):
    r = client.get('/users', cookies=admin_cookies)
    assert r.status_code == 200
    assert 'admin' in r.text


def test_sync_status_api(client, admin_cookies):
    r = client.get('/api/sync-status', cookies=admin_cookies)
    assert r.status_code == 200
    assert r.json()['status'] in ('none', 'done', 'running', 'error')


def test_add_ingredient(client, admin_cookies):
    r = client.post('/inventory/add', data={
        'name': 'Test Ingredient', 'unit': 'kg', 'quantity': '5', 'min_quantity': '1'
    }, cookies=admin_cookies, follow_redirects=False)
    assert r.status_code == 303
    # Verify it was added
    db = get_db()
    ing = db.execute('SELECT * FROM ingredients WHERE name = ?', ('Test Ingredient',)).fetchone()
    db.close()
    assert ing is not None
    assert ing['quantity'] == 5.0


def test_logout(client, admin_cookies):
    r = client.get('/logout', cookies=admin_cookies, follow_redirects=False)
    assert r.status_code == 302
    assert '/login' in r.headers['location']


def test_recipe_print_page_has_no_prices(client, admin_cookies):
    from app.db import get_db
    db = get_db()
    ing = db.execute("INSERT INTO ingredients (name, unit, quantity, min_quantity, unit_price) "
                     "VALUES ('Printflour', 'kg', 0, 0, 123.45)").lastrowid
    db.execute("INSERT INTO recipe_cards (product_name, category, description) VALUES ('Print Bun', 'Кухня', 'Bake')")
    db.execute("INSERT INTO recipes (product_name, ingredient_id, amount) VALUES ('Print Bun', ?, 0.25)", (ing,))
    db.commit()
    db.close()
    r = client.get('/recipes/print', params={'name': 'Print Bun'}, cookies=admin_cookies)
    assert r.status_code == 200
    assert 'Printflour' in r.text and '250' in r.text and 'Bake' in r.text
    assert '123' not in r.text


def test_stock_only_product_is_not_shown_as_tech_card(client, admin_cookies):
    from app.db import get_db
    db = get_db()
    ing = db.execute("INSERT INTO ingredients (name, unit, quantity, min_quantity, unit_price) "
                     "VALUES ('Cup stock', 'szt', 0, 0, 1)").lastrowid
    db.execute("INSERT INTO recipes (product_name, ingredient_id, amount) VALUES ('To-go cup', ?, 1)", (ing,))
    db.commit()
    for with_card in (False, True):
        if with_card:
            db.execute("INSERT INTO recipe_cards (product_name, category) VALUES ('To-go cup', 'Додатки')")
            db.commit()
        for url in ('/recipes', '/recipes/print'):
            # the ingredient picker may list 'Cup stock'; the product itself must not appear
            assert 'To-go cup' not in client.get(url, cookies=admin_cookies).text
    db.close()


def test_recipe_photo_upload_replace_delete(client, admin_cookies):
    import io
    from PIL import Image
    from app.services import photos
    db = get_db()
    db.execute("INSERT INTO recipe_cards (product_name, category) VALUES ('Photo Dish', 'Кухня')")
    db.commit()
    db.close()

    def current():
        db = get_db()
        name = db.execute("SELECT photo FROM recipe_cards WHERE product_name = 'Photo Dish'").fetchone()['photo']
        db.close()
        return name

    def upload(data):
        return client.post('/recipes/photo', data={'product_name': 'Photo Dish'}, cookies=admin_cookies,
                           files={'photo': ('x.png', data, 'image/png')}, follow_redirects=False)

    buf = io.BytesIO()
    Image.new('RGB', (3000, 1000), 'red').save(buf, 'PNG')
    assert upload(buf.getvalue()).status_code == 303
    first = current()
    served = client.get(f'/recipes/photo/{first}', cookies=admin_cookies)
    assert served.status_code == 200 and Image.open(io.BytesIO(served.content)).size == (1600, 533)
    assert client.get(f'/recipes/photo/{first}', follow_redirects=False).status_code != 200  # no login
    assert first in client.get('/recipes', cookies=admin_cookies).text

    assert upload(b'<svg onload=alert(1)>').status_code == 400
    assert current() == first
    assert upload(buf.getvalue()).status_code == 303
    second = current()
    assert second != first and photos.photo_path(first) is None
    client.post('/recipes/photo/delete', data={'product_name': 'Photo Dish'}, cookies=admin_cookies)
    assert current() == '' and photos.photo_path(second) is None
    assert photos.photo_path('../cafe.db') is None


def test_cup_size_only_on_drink_cards_and_actions_stay_on_their_page(client, admin_cookies):
    db = get_db()
    db.execute("INSERT OR REPLACE INTO recipe_cards (product_name, category) VALUES ('Zz Latte', 'Бар')")
    db.execute("INSERT OR REPLACE INTO recipe_cards (product_name, category) VALUES ('Zz Soup', 'Кухня')")
    db.commit()
    db.close()
    assert 'action="/recipes/cup"' not in client.get('/recipes', cookies=admin_cookies).text
    assert 'action="/recipes/cup"' in client.get('/recipes/bar', cookies=admin_cookies).text

    def post(referer):
        return client.post('/recipes/cup', data={'product_name': 'Zz Latte', 'cup_size': 'big'},
                           cookies=admin_cookies, headers={'referer': referer}, follow_redirects=False)

    assert post('http://testserver/recipes/bar').headers['location'] == '/recipes/bar'
    assert post('https://evil.example/x').headers['location'] == '/recipes'
