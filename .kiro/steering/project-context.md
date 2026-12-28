---
inclusion: auto
---

# The Frame Manager — Project Context

## What is this
Internal management app for **The Frame Cafe** (Warsaw, Jana Kazimierza 32). FastAPI + SQLite + Jinja2 templates. Deployed on AWS EC2 (us-west-2, 52.39.186.224).

## Owner
Anna Hulvanska (NIP: 9512616602). The user (Yaroslav) is the developer/co-owner. Communicates in Ukrainian, UI in Ukrainian, ingredient names in Polish (as on Makro invoices).

## Tech Stack
- Python 3.11, FastAPI, Uvicorn, Jinja2, SQLite (`data/cafe.db`)
- GoPos REST API for sales sync (replaced Playwright in May 2026)
- APScheduler (`app/main.py`): daily job at **19:00 UTC** (sync → daily report → invoices), **04:30 UTC** full
  re-sync of yesterday (evening orders + their stock deduction), monthly report on the 1st at 06:30 UTC
- Google Drive API + AWS Bedrock Claude for invoice parsing
- Telegram bot for alerts
- Docker container, nginx reverse proxy
- No JS frameworks — vanilla JS only
- Any server/LLM/invoice text inserted via `innerHTML` must go through `esc()` (`app/static/app.js`):
  invoice item names come from vendor PDFs and are untrusted. Bump `app.js?v=` in `base.html` when it changes.

## Deployment
- EC2 instance: us-west-2, 52.39.186.224, AWS account 923917779583 — **shared with catchmyactions.com**
  (containers `app-app-1`, `app-postgres-1`). Never touch those; cafe is `cafe-manager-cafe-1` only.
- SSH as `ec2-user`. Agent key: `~/.ssh/kiro-cma-deploy` on Yaroslav's Mac (use `-o IdentitiesOnly=yes`).
  Port 22 is open only to the owner's IP.
- Repo on host: `~/cafe-manager` (live checkout, untracked `.env` + `data/` mounted into the container).
  Docker container published on **127.0.0.1:8000** only; host nginx (`/etc/nginx/conf.d/cafe.conf`) proxies port 80 to it.
  `SESSION_SECRET` must be set in `.env`: compose and app startup refuse an unset/default value.
- **Auto-deploy**: merge to `main` → within ~5 min live. `deploy/auto-deploy.sh` (installed as
  `~/bin/cafe-auto-deploy.sh`, systemd user timer `cafe-autodeploy.timer`) builds in `~/cafe-build`,
  swaps only `cafe`, health-checks `:8000` (302 = up), auto-rollback, Telegram alert to admin.
  Log `~/cafe-deploy.log`. Shares `~/.deploy.lock` with the CatchMyAction deployer (2 GB RAM — never two builds).
  Do NOT deploy by hand with `docker compose up --build` after a merge — let the timer do it.
- Disk is tight (~85% of 20 GB): keep only 2 rollback images, delete backups you no longer need.
- Docker image: ~380MB (python:3.11-slim + deps, no Chromium). Image contains `app/` and `scripts/` only.
- Run code in prod context: `docker compose exec -T cafe python -c "..."` (cwd `/app`, `.env` loaded).
- **Never push DB to prod** — prod DB is source of truth. Back up before bulk writes:
  sqlite `backup()` into `/app/data/backups/` (host `~/cafe-manager/data/backups/`).
  DB runs in **WAL mode** (since 2026-11-06): never back up by copying `cafe.db` alone — use `backup()`,
  or copy it together with `cafe.db-wal`/`-shm`.
- Admin password on prod: stored in `.env` (not in git)

## GoPos Integration
- POS system: app.gopos.io
- **API-based sync** (replaced Playwright scraping in May 2026)
- OAuth2: grant_type=organization, client_id + client_secret + organization_id=9388
- Credentials in env: GOPOS_CLIENT_ID, GOPOS_CLIENT_SECRET, GOPOS_ORG_ID
- `gopos_api.py` — token management, products sync, orders sync, inventory deduction
- `GET /api/v3/{org}/orders?include=items,items.product` — daily sales with product names
- `GET /api/v3/{org}/items` — product catalog with categories, prices, item_group_id
- `GET /api/v3/{org}/categories` — GoPos categories (Coffee, Kitchen, Bakery, Bar, Beans, Ice Cream, Soft Drinks, Brewware)
- Variant groups via `item_group_id` — e.g. "Americano" + "Americano Double" = group 14 (Iced / Decaf are
  modifiers since 2026-12-08, see below)
- Business day = 05:00 → next day 05:00 Warsaw (`BUSINESS_DAY_START_HOUR`, `business_date()`, `warsaw_today()`);
  the container runs in UTC, so never use bare `datetime.now()` for a business date.
  All routes now use `warsaw_today()`. Still UTC: the `DEFAULT (date('now'))` column defaults
  (deliveries, ingredient_price_history, wastage) — pass the date explicitly on insert — and the
  technical timestamps in `sync_log`.
- Daily job 19:00 UTC: sync_products() + sync_orders_for_date(today) + deduct_inventory()
- 04:30 UTC: `sync_date(yesterday)` — the 19:00 sync misses everything sold later that evening.
- **Intraday refresh** (`sync_intraday`, added 2026-11-25): hourly at :15, Warsaw 07:15–22:15, replaces
  TODAY's rows in `sales` only (no stock deduction, no write-offs: the evening sync does both). Before this,
  prod had no rows for the current day until 19:00 UTC, because the GoPos webhook was NOT delivering (zero
  hits in the app and nginx logs, `processed_orders` only filled by the full syncs). `gopos_api.LAST_INTRADAY_SYNC`
  holds the last refresh time (Warsaw 'HH:MM', RAM only, bound to `LAST_INTRADAY_DAY`); read it through
  `today_refreshed_at()`, which ignores a time from a previous business day and falls back to the last
  finished `sync_log` row for today after a restart. The dashboard and the Telegram chat show it.
  **The time is also stored in the DB** (`app_state.sales_refreshed_at`, UTC), written by every sales sync and
  every webhook order (`gopos_api.mark_refreshed`, inside the same transaction), so a restart or deploy no
  longer makes the label fall back to the 04:30 UTC night sync. `attention.data_freshness()` (header label,
  bot, attention block) takes the newest of RAM, the stored mark and the last finished sync.
  The bot's prompt gets the Warsaw clock as well as the business day: between 00:00 and 05:00 it answers
  "today" for the previous calendar date and says so. Model `**bold**` is converted to Telegram `<b>`.
  A failing refresh alerts the admin once per outage. If the webhook is ever connected, the refresh stays
  harmless (the day is replaced idempotently).
- `sync_orders_for_date` **replaces** the day (DELETE + INSERT in one transaction) and rewrites
  `processed_orders` for it. An empty API answer for a day that already has rows is treated as an API
  hiccup and the day is kept.
- A full day sync (`sync_today` / `sync_date` / `sync_range` → `_sync_day`) reads the day's orders from GoPOS
  ONCE with `DAY_SYNC_INCLUDE = 'items,items.product,promotions'` and hands the same list to
  `sync_orders_for_date(day, orders)` and `sync_writeoffs_for_date(day, orders)`. Called alone (intraday
  refresh, scripts), each still fetches for itself.
- Real-time: GoPos webhook `POST /api/webhook/gopos?token=<GOPOS_WEBHOOK_TOKEN>` adds each closed order
  to `sales` once: `processed_orders(order_id)` is written in the same transaction, so retries/replays
  are ignored. `resource_id` is the order **uid (UUID)**; digits are accepted too. `processed_orders` always
  stores the numeric `id` from the fetched order (same key as the full sync). ITEM/CATEGORY events trigger at most one catalog sync per 5 min.
  If `GOPOS_WEBHOOK_TOKEN` is unset the webhook is accepted without auth (logged warning) — set it and
  re-register the GoPOS webhook URL with `?token=`.
- **GoPOS blocks a webhook immediately when we answer 400/401/403/404/422** (GoPOS support, 2026-11-25).
  So the endpoint answers 200 `{"status":"ignored"}` to anything it cannot use; only a wrong token gets 403.
  Check state in the GoPOS panel: Logi → Webhooki (green dot = active, red = blocked) and Logi → Żądania
  (each delivery: delivered, waiting for retry, or failed, with our response). Webhooks are managed via
  `GET/POST /api/v3/{org}/webhooks` (`register_webhook()` in gopos_api.py). As of 2026-11-25 there is one,
  id 1, `http://52.39.186.224/api/webhook/gopos` without a token, resource_type ORDER, **disabled by GoPOS on
  2026-11-06 08:01 after one HTTP 400**: PR #8 (deployed that night) accepted digits-only ids, and GoPOS sends
  the uid. Orders have `id` (int, e.g. 44607) and `uid` (UUID); `GET orders/<id>` and `orders/<uid>` both work.
  **2026-11-26 00:05 Warsaw:** fix #21 deployed, `GOPOS_WEBHOOK_TOKEN` added to prod `.env` (backup
  `.env.bak.webhook-20261125`), container restarted, new webhook **id 2** "The Frame Manager sync (token)"
  registered with `?token=`. Delete id 1 once id 2 shows deliveries in Logs → Requests. The URL is plain HTTP,
  so the token travels unencrypted; moving the webhook to HTTPS is the next hardening step.
  Never log the webhook URL: it carries the token (`_mask_token()` in gopos_api.py).
- Missing days are NOT auto-detected on start (only products are synced on startup).
- No Playwright, no Chromium, no swap needed

### GoPos API gotchas (verified 2026-11)
- **`sub_total_price` = price BEFORE discount, `total_price` = AFTER** (counter-intuitive). Staff drink: sub 22, total 0.
- Pages are **0-based** (`page=0` is the first page; `api_get_all` used to start at 1 and dropped 20 catalog items
  until 2026-11-06). Max **page < 50** per query (page 50 → 422). Fetch per business day — `fetch_closed_orders(date, include)`.
- Order item names need `include=items,items.product`; items carry `item_id` → catalog `items.tax_id` →
  `GET taxes` (23/8/5/0%). ~30 items/day have an item_id NOT in the catalog (variants) → `order_item_amounts()`
  gives them the order's residual net so per-order net matches `total_price_net` exactly.
- Useful includes: `employee` (who was logged in on the POS), `promotions` (discount name + `used` amount),
  `tax_items` (exact net/tax/gross per VAT rate per receipt).
- Discount (promotion) names: `Staff` (staff drinks), `write-off` (spoiled goods), `Owner`, `Friends/Staff`,
  `50% Cookie Countdown` (end-of-day half price), `Apology treat`, `15`.
- Employees: Alina, Alya, Nastia + shared account **`Barista`** (can't attribute those orders to a person).
- `work_times` (clock-in) exists but is barely used (last entry Aug 2026) — don't rely on it for shifts.
- **Modifiers are `sub_items` of the order item** (menu restructured 2026-12-07). Groups: `Milk` (Milk almond /
  coconut / oatmeal 2 zł, lactose-free 1 zł), `Extras` (Syrop, Honey, Extra Espresso), `Podanie` (Iced +2 zł),
  `Kawa` (Decaf 0 zł; room for e.g. Geisha), `Opakowanie` (To-go cup) / `Opakowanie box` (To-go box), added
  automatically (status `INCLUDED`) on Na wynos / Dostawa bills. Picked modifiers are `ACTIVE`, removed ones
  other statuses. The parent's prices INCLUDE its modifiers; a modifier's `quantity` is PER ONE parent
  (Matcha Latte ×2 + "Milk coconut" ×1 = 2 milks, total 4 zł). `base_unit_price` is not reliable for variants.
  `gopos_api.order_lines(order)` splits every active item into the drink plus one line per sold modifier
  (the parent's paid amount shared by price before discount, so Staff / write-off covers the modifiers too)
  and everything that reads order items for money (`order_item_amounts` → full sync, webhook; write-offs)
  goes through it. So `sales` has rows like "Cappuccino" (without the milk surcharge), "Milk oatmeal",
  "To-go cup", "Iced", "Decaf", and the day total still equals GoPOS paid. Stock deduction works per
  product name as before: recipes for "Milk oatmeal" etc. already exist.
  Variants removed 2026-12-08: Iced / Decaf of Cappuccino, Cappuccino big, Latte, Flat White, Americano
  (also Double Decaf; Double stays), Iced of Batch Brew big. Espresso Tonic / Espresso orange Decaf and all
  Matcha Iced variants are still variants. So recipes "Latte Iced" / "Batch Brew big Iced" get no more sales;
  the iced drink is now "Latte" + "Iced". Known gaps: no recipe yet for "Iced" / "Decaf"; a plant-milk
  modifier does not take the regular milk out of the drink's recipe, so regular milk is over-deducted.
- Bakery VAT changed to 8 % on 2026-12-07 and GoPOS appended "." to those names ("Brownie."): sales from
  that day carry the new names. Never strip the dot in GoPOS (it is how GoPOS records the VAT change).
- **Dine-in / takeaway / delivery** (`gopos_api.order_channel`, `takeaway_stats`, table `daily_takeaway`):
  delivery = `source` other than `GoPOS` (Glovo, Wolt; a Glovo order arrives as `type: DINE_IN`) or
  `type: DELIVERY` ("Dostawa" bill); takeaway = `type: PICK_UP` ("Na wynos", in use since 2026-12-07) or a
  To-go cup / box on the order, as item or modifier; dine-in = the rest. Until 2026-12-07 every order was
  `DINE_IN`, so for older days the cup/box marker is the only sign (a pastry in a bag without a box = dine-in).
  `daily_takeaway.delivery_orders / delivery_revenue` (added 2026-12-08) are 0 for days before the
  backfill; refill with `scripts/backfill_takeaway.py`. Daily report shows 🛵 Delivery (count, zł, per
  platform), `/takeaway` and the `takeaway_summary` tool give delivery too, the monthly report a 🛵 line.
  Measured Oct 28-Nov 24 2026 (marker only): 48 % of orders but 38 % of revenue are takeaway (avg check 30 zł
  vs 45 zł dine-in). 2026-12-07/08: 34 PICK_UP of 85 / 72 orders, 1 Glovo order.
- Net per sales row: the catalog VAT rate per line. It differs from the receipts' `total_price_net` by a few
  zł a day (3-10 zł, already before the modifiers); exact VAT is in `tax_items` (monthly report).
- `sync_date()` / `sync_range()` also DEDUCT INVENTORY. To re-import money fields only, use
  **`resync_sales(from, to)`** (no inventory side effects). History was resynced 2026-05-25 → 2026-11-05.

### Stock deduction
- `deduct_inventory(date)` reverses that date's previous deduction, then deducts again, in one
  `BEGIN IMMEDIATE` transaction under a process lock. `inventory_deductions.amount` is what was ACTUALLY
  taken off (stock is clamped at 0), so re-runs don't inflate stock. Stock counts (since 2026-12-27):
  the count stores `stock_count_items.consumed_before` (what that day's sales had used by then), deletes
  that day's deductions for the counted items only, and later runs subtract just the sales after the
  count. A re-sync of an earlier day leaves items counted on a later day untouched.
- **Resale goods are never deducted on sale** (found 2026-12-27): deduction follows `recipes` only and no
  resale product has recipe rows, so their stock changes only through deliveries and counts.
- **Data fix 2026-12-27** (backup `data/backups/cafe-20261227-184615-datafix.db`): bag products linked and
  1 kg bags got their own ingredients, Gera 250g 124.23 → 33.21 and Nyagishiru 250g 149 → 35 (both held the
  1 kg price), recipes added for Decaf variants and Extra Espresso. "… Copy" products were test entries,
  removed from GoPOS by the owner: do not give them recipes.

## Response compression
The app gzips responses itself (`GZipMiddleware` in `app/main.py`): the host nginx does not, and it is shared with
CatchMyAction, so compression stays in the app. `/recipes` went from ~546 KB to ~24 KB on the wire.

## Database Schema
- **sales**: date, product_name, quantity, total_money, net_total, discount, net_profit. UNIQUE(date, product_name).
  Meaning (same as the old GoPos export, fixed for API data in Nov 2026):
  `total_money` = paid gross (incl. VAT, after discount) — this is "Revenue";
  `net_total` = paid net (excl. VAT); `discount` = discount amount gross;
  `net_profit` = gross price BEFORE discount (legacy name — it is NOT profit).
- **ingredients**: name, unit, quantity, min_quantity, unit_price (BRUTTO), supplier_id
- **recipes**: product_name, ingredient_id, amount. UNIQUE(product_name, ingredient_id)
- **recipe_cards**: product_name (PK), category, portion_weight, description
- **sub_recipes**: ingredient_id (UNIQUE), yield_amount, yield_unit, description
- **sub_recipe_items**: sub_recipe_id, ingredient_id, amount
- **deliveries**: date, ingredient_id, quantity, price, note, supplier_id
- **inventory_deductions**: date, ingredient_id, amount (idempotent)
- **expenses**: name, category, amount, month, recurring (legacy, always 0 now), note
- **parsed_invoices**: file_id (UNIQUE), file_name, invoice_number, folder, month, vendor, category, total, items_json, status (pending/approved/skipped), expense_id
- **ingredient_mappings**: invoice_name (UNIQUE), ingredient_id, action (match/skip/new)
- **invoice_items_pending**: parsed_invoice_id, invoice_name, quantity, unit_price, status, ingredient_id, suggested_ingredient, confidence
- **vendor_rules**: vendor_pattern (UNIQUE), category, expense_name
- **ingredient_price_history**: ingredient_id, price, date, invoice_id, note
- **expenses_dismissed**: name, month (legacy, can be removed)
- **suppliers**: name (UNIQUE), contact, note
- **users**: username (UNIQUE), password_hash, role, display_name
- **stock_counts** / **stock_count_items**: for inventory checks
- **sync_log**: started_at, finished_at, status, message

## Key Design Decisions
- All prices stored in **BRUTTO** (with VAT)
- Inventory units: kg/L for weight/volume, szt for pieces
- Recipe display: convert kg→g, L→ml for readability (app/services/units.py)
- Inventory deductions are idempotent — reversed before re-applying
- Recipe costs calculated dynamically from ingredient unit_price × recipe amount
- Auto-match resale: if ingredient name = product name in sales → COGS calculated without recipe
- Cost/price info visible only to admin role
- Shared helpers, use them instead of re-deriving: `auth.is_admin(user_or_request)`,
  `gopos_api.month_bounds('YYYY-MM')` (first day, first day after), `gopos_api.fetch_closed_orders(day, include)`
  (the only GoPOS order pagination), `services.wastage.price_rows()` (one wastage pricing for page, CSV and bot).
- Kept on purpose though nothing in the app calls them: `gopos_api.resync_sales()` and `register_webhook()` are
  run by hand (`docker compose exec -T cafe python -c ...`).

## Expenses System (Simplified)
- **All expenses come from invoices** (Google Drive → Textract → approve) or manual entry
- No recurring/fixed/variable types anymore — just flat list per month
- P&L on expenses page: Revenue - All Expenses = Net Profit + Рентабельність %
- Categories: Оренда, Зарплати, Бухгалтерія, Комунальні, Побут, Податки і ZUS, Логістика, Продукти, Інше
- Inline edit amount (click on sum, Escape/click outside to cancel)
- Delete via form submit (works with auth cookies)

## Google Drive Invoice Integration
- Service account: `cafe-invoices@theframemanager.iam.gserviceaccount.com`
- Credentials: `data/google-credentials.json` (on prod, gitignored)
- Folder ID: `1f9UJ0-BskYgC_dppr7G8bLQrECg67fH6`
- Folder naming: "Фактури (травень 2026)" — matched by Ukrainian month name + year
- Recursive scan of subfolders
- `list_invoices_for_month(month)` — strict match: month name + year in path
- Multi-page PDF handling: convert to images via pdfplumber, parse each page with Textract
- Deduplication: by file_id (UNIQUE) + invoice_number check
- Status flow: pending → approved (added to expenses) / skipped

## Vendor Rules (Auto-classification)
- 20 default rules in code (Makro→Продукти, PGE→Комунальні, etc.)
- Table `vendor_rules` for custom rules
- `classify_vendor(vendor, file_name)` → returns (category, expense_name)
- Applied automatically during invoice parsing

## Price Alerts
- When ingredient price changes ≥10% on invoice approve → Telegram alert
- `ingredient_price_history` table tracks all price changes
- Format: "📈 Mleko 3.2%: 3.85 → 4.50 zł/L (+17%)"

## Invoice → Expenses Flow
1. PDF uploaded to Google Drive folder for current month
2. Daily sync (21:00) or manual "⚡ Обробити нові" button
3. Textract parses PDF → extracts vendor, items, total, invoice_number
4. Vendor auto-classified via rules
5. Saved as `parsed_invoices` with status=pending
6. UI shows pending invoices with [✓ Додати] + category selector + [✗ Skip]
7. On approve → creates expense record, links invoice
8. On approve → checks ingredient_mappings, updates prices, sends alerts
9. Telegram notification with summary

### Invoice prices are per INVOICE unit — convert (found 2026-11-26)
An invoice line prices one invoice unit (a carton of 12 × 1 L, a 15 kg crate, a 10 L can); an ingredient is
priced per kg / L / szt. Until 2026-11 the line price was stored as printed, so "Mleko 3.2%" cost 39.48 zł/L
(a carton), oranges 113.99 zł/kg (a crate), fresh orange juice 285 zł/L, and every milk drink was 1–9 zł
too expensive in COGS. Now `app/services/pack_pricing.py` converts: price per unit = invoice price ÷ pack
factor (ingredient units per invoice unit), in all three paths that set `ingredients.unit_price` from an invoice
(auto import, "approve", confirm of a pending item). Candidates per line, best first: the mapping's stored
`ingredient_mappings.pack_factor` (a real pack size, never 1), the model's conversion (`converted_qty / quantity`;
the prompt shows each ingredient's current price so it can pick a fit; a low-confidence line keeps it on
`invoice_items_pending.pack_factor`), then 1. **The first candidate whose price per unit lies within 0.4x–2.5x
of the ingredient's current price wins**, because one name is sold both ways ("LAC.MLEKO UHT 3,2% 1L" is a
carton at 39–50 zł and single litres at 4.42 zł). No fit → the first candidate, and the 0.2x–5x guard (auto
import and approve) skips an implausible jump. A manual confirm also takes a typed `pack_factor`.
**The size in the name ("200 G", "15KG") is NOT read**: a dry run on prod showed Makro prices many such lines
per kg (butter "200 G" at 42.49 zł/kg would have become 212 zł/kg). Mappings are written only through
`save_mapping()`, which keeps an existing factor. Fix a factor by hand:
`UPDATE ingredient_mappings SET pack_factor = 12 WHERE invoice_name = '...'` (back up first).
**Prod fix 2026-11-26** (backup `data/backups/cafe-20261126-085142-packfix.db`): factors stored for 26 mapped
names, prices set: Mleko 3.2% 39.48 → 3.29 zł/L (cartons of 12), Pomarańcza 113.99 → 7.60 zł/kg (15 kg crates),
Olej rzepakowy 66.35 → 6.635 zł/L (10 L cans); the orange-juice sub-recipe recalculated to 19.00 zł/L.
Known gap: every other mapping has no stored factor and keeps the old behaviour until one is set; a prod dry
run found about 30 more ingredients whose price looks per-pack. Also found: some mappings are plainly wrong
(turkey fillet mapped to a micro-greens line, balsamic vinegar to a 5 L spirit vinegar), so review mappings
before trusting a price.

## LLM Setup (active)
- **Primary:** Claude Haiku 4.5 (`us.anthropic.claude-haiku-4-5-20251001-v1:0`) on Bedrock us-west-2
- **Fallback:** AWS Textract `analyze_expense` (used only if Claude fails)
- **Cost:** ~$1-2/month for 50-80 invoices
- **Future option:** Nova 2 Lite ($0.17/1M input vs Claude $1/1M, ~6x cheaper) — try later if cost matters
- **Vision-based parsing:** PDF → images via pdfplumber → Claude vision → JSON
- Single LLM call extracts: vendor, invoice_number, date, total, total_printed, items[]. The prompt
  (`app/llm.py: INVOICE_PROMPT`) gets the page images (200 dpi) AND the PDF text layer, so digits are
  copied from text, not read off pixels. Which total to take is spelled out in it ("Do zapłaty" /
  "Kwota należności ogółem", never a section or net total).
- **Checks after parsing** (`app/invoice_validation.py: check_invoice`): total must appear in the PDF
  text, match `total_printed`, and the line totals must roughly add up (25 % slack with a text layer,
  15 % for scans: Makro lines differ from the total by 5-10 % because of deposits and discounts).
  On a failure there is ONE retry with the problems fed back; if it still fails the invoice is saved
  as pending, NOT auto-added to expenses, and the admin gets a Telegram "Check this invoice" message.
  Found by reading PDFs by hand (2026-11): an electricity bill of 1 581,77 stored as 581.77, Makro
  totals 400-600 zł too low. On the 253 invoices parsed before this change the checks flag ~17 %
  (the old prompt read worse), so expect fewer on new ones.
- Then second call for classification + ingredient mapping
- IAM role `CatchMyActions-EC2-Role` has `AmazonBedrockFullAccess` and `AmazonTextractFullAccess`
- Note: Claude 3 Haiku and 3.5 Haiku are marked Legacy by Anthropic for new accounts — use Haiku 4.5
- **Monthly report summary:** Claude Haiku 4.5 (same default as invoices, env
  `MONTHLY_REPORT_MODEL_ID`), ~5k tokens/month, well under $0.01. It was Sonnet 4.5 until 2026-11-06;
  Sonnet 4.5 is Legacy (EOL 2027-04-08) and nothing in the repo calls it any more. Its Marketplace
  agreement can be cancelled by the owner. Sonnet 4 is not enabled in this account.
- ⚠️ **The first call to any not-yet-used Bedrock model auto-creates an AWS Marketplace agreement**
  (Anthropic) on account 923917779583. Ask the owner BEFORE calling a new model, even for a quick test.

## Telegram Bot (`app/telegram_bot.py`)
- Token and chat ids in `.env` on prod: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` = comma-separated
  (Yaroslav first, his partner 380004220 second). Each recipient gets it in their own DM.
- **Admin vs functional**: `ADMIN_CHAT_ID` = `TELEGRAM_ADMIN_CHAT_ID` or the first id. Partner gets only
  functional messages; admin also gets technical ones. Use `send_message()` for functional, `send_admin()` /
  `alert_admin(where, exc)` for technical. Never `except: pass` in jobs — call `alert_admin`.
- Daily report also has 🥐 Bakery: items under `50% Cookie Countdown`, buns (`BUNS` in `telegram_bot.py`; the discount covers only them) sold at full price from 16:00
  (Warsaw), and written-off Bakery. Items under any other discount are not counted as full price.
- Daily report: revenue, items, 👤 Shift (employee per order), 🥤 Takeaway share (only when there is any), ☕ Staff drinks (Coffee items ≥5 zł under
  `Staff` discount), 🗑 Write-off, 🏆 Top 7. Blocks appear only when non-empty. Admin gets a 🔧 debug
  footer ONLY when something is wrong (GoPos failed, DB revenue ≠ GoPos paid, last sync not `done`) —
  the owner explicitly doesn't want healthy debug noise.
- Monthly report (`app/monthly_report.py`): last month vs month before — calendar-adjusted like-for-like
  (prev weekday averages × current calendar), weekdays + weekend trend, hours, categories, movers, new/gone,
  discounts by type, POS accounts, VAT by rate (from `tax_items`), expenses/P&L if invoices exist; plus an
  AI summary written ONLY from precomputed numbers (model must not compute its own %).
  Manual: `docker compose exec -T cafe python3 scripts/monthly_report.py 2026-10 --admin|--print`.
- Invoice summaries (functional) / parse errors (admin), price change alerts ≥10% (functional),
  deploy alerts (admin).
- **Shift schedule**: Google Sheet "Shifts - The Frame" (first tab, shared with the service account), read by
  `services/schedule.py` for the bot's `schedule` tool. Env `SHIFTS_SHEET_ID` overrides the sheet. Keep the layout
  (month header in column B, days from column D, one row per person).
- **Chat data tools** include `recipe` (all chats; cost only for finance), `invoices` and `invoice_lines`
  (finance only; they read `parsed_invoices`, the bot never calls KSeF itself).
- **Interactive chat** (`app/telegram_chat.py`, tools in `app/telegram_tools.py`): a daemon thread started
  in `app/main.py` lifespan long-polls `getUpdates` (outbound only, no webhook; the app must stay a single
  uvicorn process or two pollers fight over updates, 409). Only private chats listed in `TELEGRAM_CHAT_ID` are
  served; anyone else is ignored silently. Replies go only to the asking chat. Per-chat memory is RAM-only
  (last 3 exchanges, 30 min idle), 30 questions/chat/hour. Message and answer text is never logged (chat id,
  tool names, token counts, seconds only). Bedrock Converse with the app's Haiku 4.5 (no new Marketplace
  agreement) calls read-only tools (sales_summary, daily_revenue, weekday_averages, top_products,
  product_sales, takeaway_summary, low_stock, stock_item, wastage_summary; finance-only: expenses_summary, food_cost).
  Every number must come from a tool. Finance tools and wastage costs go to `TELEGRAM_FINANCE_CHAT_IDS`;
  by default that is every allowed chat (both owners), set it to narrow. The admin chat also gets a footer
  with tools called and token counts. Env: `TELEGRAM_CHAT_ENABLED=0` switches it off,
  `TELEGRAM_CHAT_MODEL_ID`, `TELEGRAM_CHAT_HOURLY_LIMIT`.
  **Skills** (`app/telegram_skills.py`): slash commands answered without the model, from the same tools
  (instant, free, same numbers every time): /today /yesterday (vs same weekday last week) /week (last 7
  complete days vs the 7 before) /takeaway /top /order (low stock grouped by supplier; `/stock` is an alias) /wastage
  /costs (food cost 30 days, finance only) /help. They are registered in Telegram's menu with setMyCommands
  at startup, per chat, so a finance-only skill never shows up for a non-finance chat. To add one: a function
  in `telegram_skills.py`, an entry in `SKILLS`, a test.
  Dine-in / takeaway / delivery (described under GoPOS): `daily_takeaway` (one row per business day)
  is written by `sync_orders_for_date` on every sync, so it refreshes hourly for today and fully in the
  evening. Tool `takeaway_summary`, skill `/takeaway` (last 7 complete days vs the 7 before). Past days:
  `python3 scripts/backfill_takeaway.py FROM TO` (reads GoPOS, touches nothing but that table).
  Shift: asked in plain words ("хто на зміні?"), the `shift_staff` tool reads LIVE from the GoPos API who
  was logged in on the POS per order (deliberately no `/shift` command: free-form questions are the interface) (employee name, order count, first/last order time; 5-min cache). That is not a rota: nothing in the
  system knows the schedule, and orders under the shared `Barista` account cannot be tied to a person.
  Not available yet: sales by hour, a staff schedule, discounts by type (they need the GoPos API).
  To add a tool: write a read-only function in `telegram_tools.py`, validate inputs, cap rows, register it in
  `TOOLS` (mark finance=True if it shows costs/profit) and add a test.

## KSeF (`app/ksef.py`)
- Incoming invoices via KSeF API 2.0 with a read-only token: `KSEF_TOKEN`, `KSEF_NIP` in `.env`, optional
  `KSEF_FROM` (default: 1st of the previous month). Daily job + "⬇ KSeF" button on Expenses.
- Rows in `parsed_invoices` with `file_id='ksef:<number>'`; no LLM. Line prices are converted to GROSS.
  Same number + amount as a Drive invoice = stored as duplicate.
- Expenses: booked automatically only for a seller approved once before (`ksef_sellers`), never for a
  correction, a non-PLN invoice or an amount already present that month.
- Stock and prices (`services/intake.py`): only products confirmed once at `/expenses/products`
  (`supplier_products`, keyed by GTIN else seller+name, with units per invoice unit). Nothing before
  `KSEF_STOCK_FROM` or on/before a stock count of that ingredient is added. ✗ on an invoice takes its stock back.
  With KSeF configured the Drive/PDF flow no longer creates deliveries.
- Rate limits: 64 invoice downloads an hour, so at most 60 per run; the rest come next run.

## Pages & Features

- Tech card photo: `recipe_cards.photo` + files in `data/recipe_photos/` (not in DB backups), re-encoded to
  JPEG by `services/photos.py`. Served only to logged-in users via `/recipes/photo/<name>`.

- Admin only (`ADMIN_ONLY_RE` in `auth.py`): deleting ingredients; editing, adding to or deleting a saved
  stock count. The count page keeps a draft in the browser's localStorage until the count is saved.

- Takeaway cups: the drink's tech card sets `recipe_cards.cup_size` (big / medium / small). On sync and
  webhook the `To-go cup` modifier is stored as `To-go cup big` / `To-go cup small` (`gopos_api.CUP_LINES`);
  medium and a cup rung up on its own stay `To-go cup`. Each of those three names has a recipe (cup + lid),
  kept off the Recipes page and PDFs by `STOCK_ONLY_PRODUCTS`. Don't delete those rows.

### Tech card PDF (/recipes/print?name=..., without name = all)
- Printable page without prices; the browser saves it as PDF. Includes sub-recipe composition.

### Dashboard (/) — admin only
- Date range filter with presets
- KPI cards: Revenue, COGS, Gross Profit, Food Cost %
- ABC analysis (A/B/C badges)
- Top 5 by revenue + quantity
- Daily revenue trend
- Dates use the Warsaw business day (`warsaw_today()`, 05:00 cutoff), never bare `datetime.now()`.
  With no date params it opens on today, or on yesterday while today has no sales yet.
- Period comparison: one day vs the same weekday a week earlier; several days vs the previous
  period of equal length; a day still in progress shows "день ще триває" instead of a percentage.
- Low stock alerts
- Sync button (only visible on dashboard)

### Expenses (/expenses) — admin only
- Month selector
- P&L summary: Revenue − Expenses = Profit (рентабельність %)
- Categories breakdown with percentages
- Manual add form (name, category, amount, note)
- Pending invoices section (approve/skip)
- All expenses list (sorted by amount desc, inline edit)
- Google Drive invoices section (parsed status, "⚡ Обробити нові")

### Inventory (/inventory)
- Add Ingredient / Add Delivery forms
- Current Stock table with inline editing
- Supplier filter, search
- Delete with confirmation

### Recipes (/recipes, /recipes/bar)
- /recipes = all except Бар category
- /recipes/bar = Бар category only
- Collapsible tech cards with ingredients, costs, selling price
- Inline add/edit ingredients
- Sub-recipes (напівфабрикати): Соус шакшука, Лосось солений, Паста з авокадо, Сирники тісто, Цибуля карамель, Sok pomarańczowy

### Stock Count (/inventory/count)
- Full inventory check with expected vs actual
- The sheet is split into sections (`count_sections()` in `app/routes/stock_count.py`): Напівфабрикати
  (sub-recipe outputs), Сировина для рецептів (used by a recipe or a sub-recipe, grouped by supplier),
  Товари на продаж (`kind='resale'`), and a collapsed "Не використовується в рецептах". Search opens
  collapsed sections; each section shows "✓ filled of total". Only filled fields change stock; a typo,
  a negative number or NaN is skipped (comma decimals accepted), never a 500 that loses the count.
- As of 2026-12-26 no count had ever been saved on prod: 151 of 200 ingredients showed 0 and some were
  inflated by old invoice imports (eggs 30 184 szt from one 32 040-egg auto delivery on 2026-09-30).
- **Sub-recipe stock is not modelled (known gap, 2026-12-26).** A sale deducts only the product's direct
  recipe lines. A sub-recipe output (Соус шакшука, Паста з авокадо, Сирники тісто...) is deducted, but
  nothing ever adds to it (there is no "produce a batch" action), so it sits at 0 and the clamp records 0
  deducted. Its raw inputs (Łosoś filet, Twaróg, Pomidory Pelati, Mascarpone...) are never deducted at all,
  because no recipe uses them directly. COGS is right: a sub-recipe's `unit_price` is recalculated from
  its items. Fix options: explode sub-recipes into raw at deduction time, or add a production action.

### Wastage (/wastage) — admin, chef, barista (costs admin-only)
- Table `wastage`: date, ingredient_id (manual) or product_name (GoPos), quantity, reason, source, user_id.
- `source='gopos'`: filled by `sync_writeoffs_for_date` from orders carrying the `write-off` promotion
  (DELETE+INSERT per day). Stock is already deducted via `sales`, so these rows are only a log.
  Cost = quantity x recipe cost of the product at current ingredient prices (`get_cost_lookup`, same
  as COGS). A product with no recipe shows "—" and is listed in the "без техкарти" warning, never
  as 0.00.
- `source='manual'`: ingredient + quantity + reason; saving deducts stock, deleting restores it.

## Auth & Roles
- Cookie-based auth with HMAC-signed sessions
- Roles: admin (full), chef (inventory+recipes), barista (inventory+recipes). Any other role (e.g. the
  legacy DB default `staff`) gets NO access — `can_access` used to treat unknown roles as admin.
  `/users` only accepts roles from `ROLE_ACCESS`.
- Dashboard, Expenses, Users, Sync — admin only

## Current Data (as of May 2026)
- Sales: March-May 2026 (3,481 records, 156 products)
- Recipes: 53 products with tech cards (160 recipe lines)
- Ingredients: 118 items
- Sub-recipes: 6 (напівфабрикати)
- Expenses: March + April data
- Revenue: Mar=113.5k, Apr=108.9k zł
- Avg daily: ~3,630 zł
- Weekends +49% vs weekdays

## Business Insights
- Food cost ~37% (target: 28-35%)
- Rent 13% of revenue (target: <10%)
- Salaries ~24% (normal for cafe)
- 103 products without recipe (66%) — biggest gap in food cost tracking
- Batch Brew = most profitable drink (low cost, high volume)
- Plant milk surcharge too low (2 zł vs 4-5 zł cost)

## Seasonal Drinks (May 2026)
- Signature Coffee Purple Bloom Matcha (matcha + lavender syrup + lavender powder + milk)
- Signature Coffee Sunset Espresso Tonic (espresso + lavender syrup + OJ + tonic)
- Signature Coffee Cherry Ice Latte (espresso + cherry syrup + milk)

## Sep vs Oct 2026 snapshot (for context)
- Revenue Sep 130.2k → Oct 137.1k zł (+5.3%) but calendar-adjusted ≈ 0%; avg ticket flat ~37.5 zł.
- Lunch 10–15 up, mornings (<10) −10%, Mondays −14%, weekends weakening in the 2nd half of October.
- Autumn signatures (Pumpkin Spice Latte, Mulled Filter, Napar) ~9k; iced summer drinks collapsed.
- VAT on sales ~20k/month, ~85% of it at 23% (worth checking coffee VAT rates with the accountant).
- October invoices not uploaded to Drive yet → no October P&L.

## What's Next (backlog)
- Telegram chat: more tools (hours, staff, discounts via GoPos API), Telegram-side finance for the partner
- Staff hygiene (not code): personal POS logins instead of `Barista`; record every write-off via `write-off`
- VAT payable = sales VAT − invoice VAT (needs VAT split from invoices)
- Try Nova 2 Lite to reduce LLM costs (~6x cheaper than Claude Haiku 4.5)
- Auto-delivery creation on invoice approve
- Waste tracking
- Stock forecast
- Order generator from low stock
- Print tech cards as PDF
- Shift checklists
