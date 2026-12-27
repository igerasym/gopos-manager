"""Recipes routes."""
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.db import get_db
from app.services.recipes import get_recipe_map_with_costs, get_selling_prices, parse_num
from app.services.units import from_display, to_display

templates = Jinja2Templates(directory=Path(__file__).parent.parent / 'templates')

router = APIRouter()

# Not dishes: their recipe rows only take items off stock (cup + lid per cup sold),
# so they are not shown as tech cards.
STOCK_ONLY_PRODUCTS = {'To-go cup', 'To-go cup big', 'To-go cup small'}
CUP_SIZE_LABELS = {'big': 'великий', '': 'середній', 'small': 'малий'}


@router.get('/recipes', response_class=HTMLResponse)
async def recipes_page(request: Request):
    return await _render_recipes(request, 'recipes.html', exclude_categories=['Бар'])


@router.get('/recipes/bar', response_class=HTMLResponse)
async def bar_page(request: Request):
    return await _render_recipes(request, 'recipes.html', only_categories=['Бар'])


async def _render_recipes(request, template, exclude_categories=None, only_categories=None):
    db = get_db()

    cards = db.execute('''
        SELECT rc.product_name, rc.category, rc.portion_weight, rc.description, rc.cup_size
        FROM recipe_cards rc ORDER BY rc.category, rc.product_name
    ''').fetchall()

    cards = [c for c in cards if c['product_name'] not in STOCK_ONLY_PRODUCTS]

    # Filter by category
    all_cards = list(cards)  # unfiltered
    if only_categories:
        cards = [c for c in cards if c['category'] in only_categories]
    elif exclude_categories:
        cards = [c for c in cards if c['category'] not in exclude_categories]

    recipe_map, cost_map = get_recipe_map_with_costs()
    # Orphans = products with recipes but NO card at all (not just filtered out)
    all_card_names = {c['product_name'] for c in all_cards}
    orphan_products = sorted(set(recipe_map.keys()) - all_card_names - STOCK_ONLY_PRODUCTS) if not only_categories else []
    price_map = get_selling_prices()

    ingredients = db.execute('SELECT id, name, unit FROM ingredients ORDER BY name').fetchall()
    products = db.execute('SELECT DISTINCT product_name FROM sales ORDER BY product_name').fetchall()
    categories = db.execute('SELECT DISTINCT category FROM recipe_cards WHERE category != "" ORDER BY category').fetchall()
    db.close()
    return templates.TemplateResponse(request, template, context={
        'cards': cards, 'recipe_map': recipe_map, 'cost_map': cost_map,
        'price_map': price_map,
        'orphan_products': orphan_products,
        'ingredients': ingredients, 'products': products,
        'categories': categories, 'cup_sizes': CUP_SIZE_LABELS,
    })


@router.get('/recipes/print', response_class=HTMLResponse)
async def print_cards(request: Request, name: str = ''):
    """Printable tech cards (the browser saves them as PDF). No prices: it goes to the kitchen.
    Without `name`: all cards."""
    db = get_db()
    cards = db.execute(
        'SELECT product_name, category, portion_weight, description, cup_size FROM recipe_cards '
        "WHERE ? = '' OR product_name = ? ORDER BY category, product_name", (name, name)).fetchall()
    cards = [c for c in cards if c['product_name'] not in STOCK_ONLY_PRODUCTS]
    subs = {}
    for sub in db.execute('SELECT id, ingredient_id, yield_amount, yield_unit, description FROM sub_recipes'):
        rows = []
        for r in db.execute(
                'SELECT i.name AS ingredient, i.unit, sri.amount FROM sub_recipe_items sri '
                'JOIN ingredients i ON i.id = sri.ingredient_id WHERE sri.sub_recipe_id = ? ORDER BY i.name',
                (sub['id'],)):
            amount, unit = to_display(r['amount'], r['unit'])
            rows.append({'ingredient': r['ingredient'], 'display_amount': amount, 'display_unit': unit})
        subs[sub['ingredient_id']] = dict(sub, rows=rows)
    db.close()
    recipe_map, _ = get_recipe_map_with_costs()
    return templates.TemplateResponse(request, 'recipe_print.html', context={
        'cards': cards, 'recipe_map': recipe_map, 'subs': subs, 'cup_sizes': CUP_SIZE_LABELS,
    })


@router.post('/recipes/add')
async def add_recipe(
    product_name: str = Form(...), ingredient_id: int = Form(...),
    amount: float = Form(...),
):
    db = get_db()
    db.execute(
        'INSERT OR REPLACE INTO recipes (product_name, ingredient_id, amount) '
        'VALUES (?, ?, ?)', (product_name, ingredient_id, amount)
    )
    db.commit()
    db.close()
    return RedirectResponse('/recipes', status_code=303)


@router.post('/recipes/card')
async def save_recipe_card(
    product_name: str = Form(...),
    category: str = Form(''),
    portion_weight: str = Form(''),
    description: str = Form(''),
):
    db = get_db()
    db.execute(
        'INSERT INTO recipe_cards (product_name, category, portion_weight, description) VALUES (?, ?, ?, ?) '
        'ON CONFLICT(product_name) DO UPDATE SET category = excluded.category, '
        'portion_weight = excluded.portion_weight, description = excluded.description',
        (product_name, category, portion_weight, description)
    )
    db.commit()
    db.close()
    return RedirectResponse('/recipes', status_code=303)


@router.post('/recipes/cup')
async def set_cup_size(product_name: str = Form(...), cup_size: str = Form('')):
    if cup_size in CUP_SIZE_LABELS:
        db = get_db()
        db.execute('UPDATE recipe_cards SET cup_size = ? WHERE product_name = ?', (cup_size, product_name))
        db.commit()
        db.close()
    return RedirectResponse('/recipes', status_code=303)


@router.post('/recipes/delete/{recipe_id}')
async def delete_recipe(recipe_id: int):
    db = get_db()
    db.execute('DELETE FROM recipes WHERE id = ?', (recipe_id,))
    db.commit()
    db.close()
    return RedirectResponse('/recipes', status_code=303)


@router.post('/recipes/update/{recipe_id}')
async def update_recipe(request: Request, recipe_id: int):
    form = await request.form()

    if 'display_amount' in form:
        display_amount = parse_num(form.get('display_amount'))
        base_unit = form.get('base_unit', '')
        amount = from_display(display_amount, base_unit) if display_amount is not None else None
    else:
        amount = parse_num(form.get('amount'))
    if amount is None or amount <= 0:  # '1,5' is fine; empty/junk/zero leaves the line as it was
        return RedirectResponse('/recipes', status_code=303)

    db = get_db()
    db.execute('UPDATE recipes SET amount = ? WHERE id = ?', (amount, recipe_id))
    db.commit()
    db.close()
    return RedirectResponse('/recipes', status_code=303)
