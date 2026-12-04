# DropZone

A small store for limited-edition product drops, built for the IST 615 final project.
Shoppers see open and upcoming drops and can buy one unit per email address. A seller
creates drops, loads stock, opens drops, and reviews orders on a password-protected page.
It runs on AWS as a three-tier app: an Application Load Balancer, Flask servers in an
Auto Scaling group, and RDS PostgreSQL (Multi-AZ).

## Files

| File | Purpose |
|---|---|
| `app.py` | Flask routes: store pages, JSON API, `/health` for the load balancer |
| `db.py` | Database connection (password from Secrets Manager) and the purchase transaction |
| `schema.sql` | Tables, constraints, and seed data |
| `init_db.py` | Loads or resets the schema (deletes existing data) |
| `templates/` | HTML pages (buyer: `index`, `result`; seller: `seller`, `seller_orders`) |
| `deploy/user-data.sh` | EC2 startup script that installs and runs the app |
| `tests/oversell_test.py` | Creates a 50-unit drop and sends 200 simultaneous purchases at it |
| `tests/load_test.py` | Sustained traffic for the scaling test; shows servers joining and leaving |

## Endpoints

Buyer side (public):

- `GET /` lists drops, with stock counts that refresh every 2 seconds; `POST /buy/<id>` buys one with a form field `email`
- `POST /api/buy` with JSON `{"drop_id": 1, "email": "a@b.com"}`
- `GET /api/drops/<id>` returns units remaining and order count
- `GET /health` returns `ok` without touching the database

Seller side (needs the seller key):

- `GET /seller` lists every drop with sold, left, and total; forms to create a drop, load stock, and open a drop now
- `GET /seller/drops/<id>` shows a drop's orders, which server took each one, and an oversell check
- `POST /api/seller/drops` with JSON `{"name": "Test", "units": 50, "price_cents": 0, "opens_in_minutes": 0}`
- `POST /api/seller/drops/<id>/stock` with JSON `{"units": 25}`; `POST /api/seller/drops/<id>/open`
- `GET /api/seller/drops/<id>/orders` returns order and unique-email counts, and orders per server
- `GET /api/work?ms=100` spends that much CPU time on the server, for the scaling test

In a browser, the seller pages ask for a username and password: use any username and the
seller key as the password. Scripts send the key in an `X-Seller-Key` header. The load
balancer listens on HTTP, so the key isn't encrypted in transit; a production store would
add an HTTPS listener with a certificate from AWS Certificate Manager.

## How overselling is prevented

A purchase is one transaction. `UPDATE drops ... WHERE units_remaining > 0` takes a unit
and row-locks the drop, so concurrent buyers wait in line. Then the order is inserted;
the `UNIQUE (drop_id, email)` constraint rejects repeat buyers, and the rollback returns
the unit. A `CHECK (units_remaining >= 0)` constraint backs this up in the database itself.

## Run locally (optional)

```
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
createdb dropzone
python init_db.py
SELLER_KEY=pick-a-password flask --app app run --port 8000
```

Then open http://localhost:8000 (store) or http://localhost:8000/seller (seller).

## Run on AWS

Fill in the three values at the top of `deploy/user-data.sh` and paste the script into
the launch template's user data. Each new server clones this repo, installs the
requirements, and starts Gunicorn on port 8000. To load the schema the first time, connect
to one server with Session Manager and run:

```
sudo bash -c 'set -a; . /etc/dropzone.env; set +a; cd /opt/dropzone && venv/bin/python init_db.py'
```

## Seller key on AWS

1. In Secrets Manager, store a new secret: **Other type of secret**, key `seller_key`,
   value a long random password. Name it `dropzone/seller` and copy its ARN.
2. Add that ARN to the servers' IAM role policy, next to the database secret, so
   `secretsmanager:GetSecretValue` is allowed on it.
3. Paste the ARN into `SELLER_SECRET_ARN` in `deploy/user-data.sh`, update the launch
   template with the new user data, and start an **instance refresh** on the Auto Scaling
   group so every server boots with the new code and settings.

The `orders` table gained a `served_by` column. To add it without deleting data, run
`ALTER TABLE orders ADD COLUMN served_by TEXT NOT NULL DEFAULT '';` once, or reset
everything with `init_db.py` as above.

## Tests

Both scripts use only the Python standard library and run from a laptop. Set the key
first so it doesn't show on screen during the demo: `export SELLER_KEY='...'`.

```
# Oversell: fresh 50-unit drop, 200 simultaneous attempts, expect exactly 50 orders
python3 tests/oversell_test.py http://YOUR-ALB-DNS-NAME
python3 tests/oversell_test.py http://YOUR-ALB-DNS-NAME --duplicates 20   # also repeat emails

# Scaling: 15 minutes of load, then 20 minutes of light traffic to watch scale-in
python3 tests/load_test.py http://YOUR-ALB-DNS-NAME --users 20 --minutes 15 --watch-after 20 --csv load.csv
```
