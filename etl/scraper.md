# Guessbnb — the ETL script

`scraper.py` reads `listings.csv`, pulls each listing's photo gallery from its Airbnb
page, uploads the photos straight to Cloudflare R2, and writes one `listings` row plus
one `photos` row per picture into SQLite. Photos pass through memory and touch no disk —
that is the default, and `SAVE_LOCAL = True` is the only thing that changes it.

```
listings.csv ──► the Airbnb page ──► photos in RAM ──► R2
      │                                                │
      └── the CSV's own columns ───────────────────────┴──► data/guessbnb.db
                                     (listings + photos, image_url = the public address)
```

Listings are not taken in the order they sit in the CSV but **drawn at random from the
whole file** — a game must not end up built on whatever order the source happened to
sort them in.

It is one path, interruptible with `Ctrl-C` at any moment and started again: what is
already written is skipped. `SAMPLE_SEED` decides which batch counts as "the same one".

**The dataset is not in this repository** — neither the CSV nor the bucket. *Where the
data comes from* in the README explains why. Everything below describes the pipeline and
the run I did with it; you bring your own CSV.

---

## What you need

- Python 3.11 and a virtual environment of your own — the README's *Setup* creates one;
  `.venv` is gitignored, so nothing here is installed until you do
- `listings.csv` — an input you supply. Set its path in `LISTINGS_CSV`. The format
  `parse_row()` expects is recognisable by its columns: `id`, `name`, `price`,
  `listing_url`, `picture_url`, `neighbourhood_cleansed`, `bathrooms_text`,
  `review_scores_rating`. The Prague export this was written against had 11,804 rows,
  10,342 of them priced, and every figure quoted below comes from that run.
- access to R2: the bucket, its endpoint and its public domain, an access key and a
  secret key, and **public bucket** switched on (without it every photo in the game 404s)
- an internet connection (Airbnb and R2)

Run it **from the repository root, as a module**: `python -m etl.scraper`. It imports
`src.models` and `src.repositories` so that it shares the application's models and its
schema instead of keeping a second copy of either, and plain `python etl/scraper.py`
would fail with `ModuleNotFoundError: No module named 'src'` — Python puts the *script's*
directory on `sys.path`, not the repository root.

---

## 1) Setup

```powershell
# PowerShell, from the repository root
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r etl\requirements.txt
python -c "import boto3, requests, pydantic; print('ok')"
```

```bash
# Git Bash, from the repository root
python3.11 -m venv .venv
source .venv/bin/activate            # .venv\Scripts\activate on Windows
pip install -r requirements.txt -r etl/requirements.txt
python -c "import boto3, requests, pydantic; print('ok')"
```

Both files: `etl/requirements.txt` holds only `boto3` and `requests`, and the script still
needs `pydantic` and `aiosqlite` from the application's own requirements because it
imports `src/`.

---

## 2) The four environment variables

The script reads four of them. None of them belongs in the code or in git — an R2 S3
endpoint is `https://<account-id>.r2.cloudflarestorage.com`, so an endpoint literal in a
source file is also a Cloudflare account ID literal in a public repository. `.env` is
gitignored but the script never loads it, so set the variables in the shell you run from:

```powershell
# PowerShell – per window only, set them again each time
$env:R2_PUBLIC_BASE = "https://pub-…r2.dev"
$env:R2_ENDPOINT = "https://<account-id>.r2.cloudflarestorage.com"
$env:R2_ACCESS_KEY_ID = "abcd1234..."
$env:R2_SECRET_ACCESS_KEY = "secret..."
```

```bash
# Git Bash
export R2_PUBLIC_BASE="https://pub-…r2.dev"
export R2_ENDPOINT="https://<account-id>.r2.cloudflarestorage.com"
export R2_ACCESS_KEY_ID="abcd1234..."
export R2_SECRET_ACCESS_KEY="secret..."
```

`require_r2()` checks them before the first photo is downloaded. Without
`R2_PUBLIC_BASE` a run would otherwise complete looking healthy while writing thousands of
photo addresses that point nowhere — which surfaces in the game, an upload and an hour
later. `DRY_RUN = True` needs neither `R2_ENDPOINT` nor the keys, because it sends nothing
anywhere; it does still need `R2_PUBLIC_BASE`, because that is what a photo's address is
built from even on a dry run.

The bucket (`R2_BUCKET`) and the folder the photos sit under (`R2_PREFIX = CITY`) are
still constants at the top of [scraper.py](scraper.py), in the `--- Cloudflare R2 ---`
section; the endpoint and the public domain became environment variables when this
script went public.

The address stored in the database is `R2_PUBLIC_BASE/R2_PREFIX/<external_id>/<order>.jpg`,
i.e. `…/Prague/643856540801546198/1.jpg`. R2 has no directories — the "folder" is only a
key prefix — but the console does display `Prague` as a folder with one subfolder per
listing under it.

---

## 3) Test: what the scraper finds on one page

No keys, no writes, no upload — just the regex and Airbnb:

```bash
python -m etl.scraper test https://www.airbnb.com/rooms/1571705115265609740
```

Expect a count and the addresses (22 for that listing). Try the other URL shapes too; the
regex is meant to catch all three:

| listing shape | run | should print |
|---|---|---|
| new (`/hosting/Hosting-…`) | `python -m etl.scraper test https://www.airbnb.com/rooms/1571705115265609740` | ~22 |
| new (`/miso/Hosting-…`) | `python -m etl.scraper test https://www.airbnb.com/rooms/1090345216121505149` | ~8 |
| older (`/pictures/<uuid>.jpg`) | `python -m etl.scraper test https://www.airbnb.com/rooms/25810946` | ~14 |

Nothing containing `UserProfile`, `user/`, `Favicons` or `AirbnbPlatformAssets` may appear
among them — those are host avatars and Airbnb's own icons.

`Found 0 photos of this listing` means the page was never read (see *When something goes
wrong*).

---

## 4) Test: a dry run

In [scraper.py](scraper.py) set:

```python
LIMIT = 3
DRY_RUN = True
```

```bash
# a dry run sends nothing anywhere, so no keys and no endpoint – but it does need
# R2_PUBLIC_BASE, because that is how a photo's address is assembled
export R2_PUBLIC_BASE="https://pub-…r2.dev"
python -m etl.scraper
```

This confirms the CSV parses, a page loads and photos download. Each photo is printed with
its size and type, because that is the only output such a run has — nothing is written to
disk:

```
0 listings already have photos in the database; those will be skipped.
Currency: the CSV is already in crowns; what reaches the database is always CZK.
Random sample: 3 of 10342 playable rows, seed=812447 (to resume this batch, set SAMPLE_SEED to it)
Start: limit=3, dry_run=True, city=Prague, country=Czechia
    1. 149 kB image/jpeg
    2. 149 kB image/jpeg
    3. 149 kB image/jpeg
    ...
Dry run: nothing reached the database or R2. Summary: inserted=3, already in db=0, no photos=0, invalid=0
```

Around 150 kB per photo is right (`?im_w=1200`); 1.8 MB means the original is being
downloaded because `/im` is missing from the path. An empty `data/guessbnb.db` is created
but stays empty, and `photos/` is never created. Set `SAVE_LOCAL = True` if you want the
pictures on disk as well.

The parenthetical on the seed line appears only when `SAMPLE_SEED` is `None`. As committed
the file pins it to `1`, so runs repeat the same draw.

---

## 5) Test: five listings for real

```python
LIMIT = 5
DRY_RUN = False
```

```bash
python -m etl.scraper
```

What it prints:

```
0 listings already have photos in the database; those will be skipped.
Currency: the CSV is already in crowns; what reaches the database is always CZK.
Random sample: 5 of 10342 playable rows, seed=412903 (to resume this batch, set SAMPLE_SEED to it)
Start: limit=5, dry_run=False, city=Prague, country=Czechia
  1090345216121505149: 8 photos, 996 CZK / night, 4 left in the batch
  643856540801546198: 4 photos, 2,283 CZK / night, 3 left in the batch
  ...
Summary: inserted=5, already in db=0, no photos=0, invalid=0
```

Which listings those are is decided by the draw each time. The seed is printed precisely
so that after an interruption you can copy it into `SAMPLE_SEED` and finish the same batch.

**Before doing anything else, open one stored address in a browser:**

```bash
python -c "import sqlite3; print(sqlite3.connect('data/guessbnb.db').execute('select image_url from photos limit 1').fetchone()[0])"
```

That address must show a picture in the browser. If it answers 403/404, **stop** and switch
the public bucket on in R2 (bucket → Settings → Public bucket → Domain); otherwise the
database quietly collects thousands of dead links. Then check the upload itself in the R2
console — under `Prague` there should be `<external_id>/<order>.jpg`.

---

## 6) Checking what landed in the database

```bash
python -c "import sqlite3 as s; c=s.connect('data/guessbnb.db'); [print(q, c.execute(q).fetchall()) for q in ['select count(*) from listings','select count(*) from photos','select min(price),max(price) from listings']]"
```

And the photos-per-listing breakdown — no listing without a photo, no gaps in
`display_order`:

```bash
python -c "import sqlite3 as s; c=s.connect('data/guessbnb.db'); print(c.execute('select count(*) from listings l where not exists (select 1 from photos p where p.listing_id=l.id)').fetchone()); print(c.execute('select listing_id,count(*),min(display_order),max(display_order) from photos group by listing_id limit 5').fetchall())"
```

Expected: `0` listings without a photo; for every listing `min=1` and `max=<photo count>`;
prices in the hundreds-to-thousands of crowns, not `0.99` — that would mean the currency
was parsed wrong.

Finally the exact read the game performs — one random listing that has photos:

```bash
python -c "import sqlite3 as s; c=s.connect('data/guessbnb.db'); r=c.execute('select l.id,l.name,l.price from listings l join photos p on p.listing_id=l.id group by l.id order by random() limit 1').fetchone(); print(r, c.execute('select count(*) from photos where listing_id=?',(r[0],)).fetchone()[0], 'photos')"
```

---

## 7) The full run

Measure on twenty first — set `LIMIT = 20` and read how long it took:

```bash
time python -m etl.scraper     # PowerShell: Measure-Command { python -m etl.scraper }
```

Rough budget for 10,342 priced rows at ~160 kB per photo. It is an upper bound: it assumes
every priced listing is used and every one yields its full `MAX_PHOTOS`, and many have
fewer, so in practice it is faster. Per listing it takes `3 s + 0.9 s × photos` (the page,
the photos, the delays):

| `MAX_PHOTOS` | photos | R2 size | time |
|---|---|---|---|
| 3 | ≤ 31,000 | ≤ 5 GB | ~16 h |
| 4 | ≤ 41,000 | ≤ 7 GB | ~19 h |
| 8 | ≤ 83,000 | ≤ 13 GB | ~29 h |

Three or four pictures are enough for a guessing round; eight is left over. So:

```python
LIMIT = 0          # 0 = the whole CSV
MAX_PHOTOS = 4
DRY_RUN = False
LISTING_DELAY = 2.0
```

```bash
python -m etl.scraper
```

Or run it in stretches — `Ctrl-C` is always safe, written listings stay and are skipped
next time:

```python
LIMIT = 500              # 500 random ones today
SAMPLE_SEED = 412903     # from the previous run's output, to finish that same batch
```

`LIMIT` is the size of a **random batch**, not a bookmark of where you stopped. Without a
seed every run draws different listings from elsewhere in the file (anything already in
the database is skipped, which is why `inserted` often lands a few below `LIMIT`); with the
seed from the previous output it draws the same rows again, so the rest of the batch fills
in. `LIMIT = 0` is the whole remainder in one go.

You can watch it from a second window:

```bash
python -c "import sqlite3 as s,time
while True: c=s.connect('data/guessbnb.db'); print(c.execute('select count(*) from listings').fetchone()[0], c.execute('select count(*) from photos').fetchone()[0]); c.close(); time.sleep(60)"
```

---

## Settings

Everything is at the top of [scraper.py](scraper.py); there are no command-line arguments.
The values below are the ones committed, which are the last city I ran — Berlin — while the
figures elsewhere in this file come from the Prague run.

| knob | committed value | meaning |
|---|---|---|
| `LISTINGS_CSV` | `listings.csv` | where the CSV is, relative to where you run this |
| `SAVE_LOCAL` | `False` | `True` also keeps the picture on disk; otherwise it lives in RAM and in R2 only |
| `PHOTO_DIR` | `photos` | folder for `SAVE_LOCAL = True` and nothing else |
| `CITY` | `Berlin` | the CSV has no city column, so this is the value written |
| `COUNTRY` | `Germany` | the country on the card; the CSV has no such column either. A new city means a value here as well |
| `CSV_CURRENCY` | `EUR` | the currency of that CSV's `price` column. `CZK` = take as read, anything else = convert. **The database always holds CZK** |
| `USD_TO_CZK` / `EUR_TO_CZK` / `GBP_TO_CZK` | `23.1` / `24.36` / `29.22` | each read only when `CSV_CURRENCY` names it |
| `RATE_DATE` | `2026-10-31` | when that rate was taken, so the number is not undated |
| `MAX_PHOTOS` | `8` | ceiling per listing |
| `LIMIT` | `500` | size of the random batch, `0` = all of them |
| `SAMPLE_SEED` | `1` | `None` = a fresh draw every run, a number = always the same one (that is how an interrupted batch is resumed) |
| `DRY_RUN` | `False` | `True` = download only, no R2 and no writes |
| `IM_WIDTH` | `1200` | the resolution asked of Airbnb's CDN |
| `LISTING_DELAY` | `2.0` | pause between listings, seconds |
| `PHOTO_DELAY` | `0.5` | pause between photos |
| `R2_BUCKET` / `R2_PREFIX` | `guessbnb` / `CITY` | constants here: which bucket, and the key prefix its photos sit under (empty = no prefix) |
| `R2_PUBLIC_BASE` / `R2_ENDPOINT` | **environment** | the address stored in `photos.image_url`, and where the upload goes. Not in the file — see section 2 |

The database is `data/guessbnb.db` and the schema is
[src/repositories/schema.py](src/repositories/schema.py). Note that the schema only ever
creates tables (`CREATE TABLE IF NOT EXISTS`), so a schema change **never** reaches an
existing database — the scraper would then meet the new columns with `table listings has no
column named …`. Whether that means re-running the import is decided like this:

* **a new column whose value is the same for every existing row** → one `ALTER`, and the
  import does not need repeating:

  ```bash
  python -c "import sqlite3; c=sqlite3.connect('data/guessbnb.db'); c.execute(\"ALTER TABLE listings ADD COLUMN country TEXT NOT NULL DEFAULT 'Czechia'\"); c.commit()"
  ```

  SQLite only allows `NOT NULL` on an added column with a default, and fills that default
  into the existing rows immediately — no `UPDATE` needed. That is how `country` was added:
  500 listings and 3,239 photos stayed in the database. The column then sits last in the
  table and carries the `DEFAULT`, which is the only difference from a freshly created one.
* **anything else** (a rename, a type, a `CHECK`) → delete `data/` and start again (the
  *Reset everything* command at the end of this section).

After an `ALTER` even the next run needs no re-import: those 500 rows are already there, so
the scraper skips them (`already in db=500`) and tops up with new listings only. A bigger
sample comes from a new `SAMPLE_SEED` (or a larger `LIMIT`), not from another run with the
same seed.

Which CSV columns feed `listings`, and why those:

| DB column | from CSV | note |
|---|---|---|
| `external_id` | `id` | **the only correct join key** — `name` is not unique: 354 names in that CSV belong to at least two different listings |
| `city`, `country` | **not from the CSV** | the CSV has neither (`country_code` is absent too); these are the `CITY` and `COUNTRY` constants at the top |
| `neighbourhood` | `neighbourhood_cleansed` | the CSV's own `neighbourhood` column is always empty |
| `latitude`, `longitude` | `latitude`, `longitude` | for the map; weak as a price hint (62 % of listings sit within 2 km of the centre) |
| `room_type` | `room_type` | Entire home/apt 2,920 / Private room 1,683 / Shared room 690 (by median price) |
| `beds`, `bathrooms` | `beds`, `bathrooms_text` | `bathrooms_text` is free text; "Half-bath" = 0.5 |
| `accommodates`, `bedrooms`, `property_type`, `rating`, `reviews_count`, `price` | same names | were already in the table |

The remaining CSV columns barely matter: `rating`, `minimum_nights` and superhost (+9 %)
move the price very little, and `instant_bookable`, `squared_spaces` and `license` are
entirely empty in that export.

Under `R2_PREFIX` a photo is a plain number in both R2 and the database:
`<external_id>/<order>.<ext>` → `Prague/643856540801546198/1.jpg`. The extension and the
`Content-Type` come from the file's magic bytes, not from the extension in Airbnb's URL —
the CDN returns a JPEG on an address ending `.png`, and a wrong `Content-Type` makes the
browser download the picture instead of displaying it.

**Reset everything** — this deletes the database, plus `photos/` if you ran with
`SAVE_LOCAL = True`:

```bash
rm -rf data photos          # PowerShell: Remove-Item -Recurse -Force data, photos
```

---

## When something goes wrong

| what you see | what it means |
|---|---|
| `Missing: R2_PUBLIC_BASE, …` | the shell you launched from has no `R2_*` set. The message names exactly which ones |
| `page answers 403` / `page failed` | Airbnb is blocking. Raise `LISTING_DELAY` (2 → 5), use a smaller `LIMIT`, try another time. The CSV's own photo is used regardless, so the listing is not lost |
| `Found 0 photos of this listing` in `test` | the page was never read (403, or the listing is too new). Try `curl -I` on that URL |
| `photo will not download (404)` | the CDN no longer has that picture; it is skipped |
| `I do not know what currency the price column is in` | the CSV is in a currency `CSV_CURRENCY` does not name — set it to whatever `price` actually is (CZK/USD/EUR/GBP) |
| `skipped (name: string_too_long)` | that row does not fit the DDL; the scraper counts it in `invalid` and carries on. One bad row does not pay for the whole batch |
| `NoSuchBucket` | wrong `R2_BUCKET` or `R2_ENDPOINT` (the account ID inside the endpoint) |
| `InvalidAccessKeyId` / `SignatureDoesNotMatch` | wrong or revoked keys in R2 |
| `AccessDenied` on upload | the token has no write right on the bucket (the policy needs `s3:PutObject`) |
| 403/404 in the browser | public bucket is off, or `R2_PUBLIC_BASE` is not the domain R2 shows |
| `unable to open database file` | you did not run it from the repository root |
| `ModuleNotFoundError: No module named 'src'` | you ran `python etl/scraper.py` instead of `python -m etl.scraper` |
| `UnicodeEncodeError` on a listing name | the `sys.stdout.reconfigure(...)` at the top of the file has gone; the Windows console cannot print the emoji some names carry |

---

## What this was tested against

None of this is a test suite — there are no tests for the ETL, and `pytest` does not reach
this directory. What follows is the record of how it was checked while it was written, on
real data against a temporary database and a stand-in R2 that recorded every `put_object`:
the regex against all three URL shapes, host avatars and icons excluded,
photos stored in order with `display_order` 1..N, deduplication by content, upload from RAM
only (with `SAVE_LOCAL = False` the `photos/` folder is never created), correct
`Content-Type`, resuming after an interrupt, prices and `rating=None`. The new columns
(`neighbourhood`, `latitude`, `longitude`, `room_type`, `beds`, `bathrooms`) passed
`parse_row()` for all 10,342 priced rows without a single exception, including writing into
the new schema, reading back through `listing_repository`, and a `CHECK` refusing
out-of-range coordinates while accepting `NULL`. Over a random selection the same seed
returned the same 500 positions and a different seed only ~20 of them (about the 24 you
would expect from 500 of 10,342), `LIMIT = 0` returned all 10,342, and a whole `run()` over
simulated photos drew and wrote a batch including the new columns; a second pass with the
same seed added nothing.

`country` went through the same route: a fresh database has it in `pragma table_info`,
`NOT NULL` refuses a `None`, and a full `run()` wrote 500 rows with `country = 'Czechia'`
and **exactly the same prices** as before the currency work (min 549, median 2,666, max
243,815 CZK) — `CSV_CURRENCY = "CZK"` multiplies by one. The `USD` branch multiplies by
23.1 (`$180` → 4,158 CZK) and an unknown currency (`"XXX"`) stops the script with a message,
so a mislabelled file never reaches the data. The `ALTER` route above was walked on a real
database: after it `db.connect()`, a read through `listing_repository` and one more listing
written by the scraper all worked.

What that development run produced is not in this repository either, but it is what closed
the last open item in this section: the real upload, and a public address that loads a
picture. It wrote 12,777 `photos.image_url` values under the bucket's public domain, and
the game served its galleries from them.

A few last things about the data. The CSV has no `city` or `country` column (hence
`CITY = "Prague"` and `COUNTRY = "Czechia"`; for New York both change), and `Hosting-<id>`
in a photo URL is the **photo set's** id, not the listing's — a page can carry photos under
a different number without any redirect, and usually carries a *similar listings* block as
well, which is why nothing is filtered on that id.

On prices: the amounts in `price` are **crowns** despite the leading `$` that all 10,342
priced rows start with (`$996.00` is 996 CZK — the same row's `price_quote_raw` reads
`1 night x Kč 995.98`, and "Kč" or "CZK" appears in 10,353 of the 11,804 rows). So the
character in the string says nothing and `parse_price()` does not trust it: the currency is
**declared** in `CSV_CURRENCY`, and the database always receives crowns — `CZK` multiplies
by one, `USD` by `USD_TO_CZK`, and on any other value the script refuses to start rather
than guess. The rate is hardcoded and dated, because a price in the CSV is itself only a
quote for one arbitrary future window (this export quotes `2027-09-16`) — a rate pinned to
the exact day would be false precision. New York is therefore not a schema change but
`CSV_CURRENCY = "USD"` plus `CITY` and `COUNTRY`; **before the first import** read `price`
and `price_quote_raw` in the first rows to see which currency they name, and after the
import compare the median — for New York around $180 × 23 ≈ 4,000 CZK, so neither 180 nor
4,000,000.

That CSV also holds 84 prices above 20,000 CZK and 18 above 100,000 (the largest 1,158,408
CZK a night), and `CHECK (price > 0)` does not stop them. Random sampling will not remove
them either: a random fifty typically contains ~4 above 20,000 and ~1 above 100,000. Such a
row wrecks a guessing round. The game itself is protected — `select_game_listings` draws
only inside `PRICE_BAND` (500–20,000 CZK, `src/config.py`), so a castle never reaches a
round — but anything that reads the table directly should put its own ceiling on it, either
a filter in `parse_row()` that refuses such a row or a `CHECK` in
[schema.py](src/repositories/schema.py).

---

## Rules for using it

Fetching Airbnb listing pages is against their terms of use even though `robots.txt` does
not specifically disallow `/rooms/<id>`. This is documented here rather than glossed over:
the script is a one-off ETL that produced a dataset for a student project, not a service
and not infrastructure, and the dataset it produced is deliberately not distributed with
this repository. Keep `LISTING_DELAY` at 2 s or above, do not strip the User-Agent down to
nothing, do not parallelise the requests, and treat the whole thing as disposable — if the
source stops cooperating, the answer is to stop, not to fight it.
