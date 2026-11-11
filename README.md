# DropZone

A small store for limited-edition product drops, built for the IST 615 final project.
Shoppers see open and upcoming drops and can buy one unit per email address.
It runs on AWS as a three-tier app: an Application Load Balancer, Flask servers in an
Auto Scaling group, and RDS PostgreSQL (Multi-AZ).

## Files

| File | Purpose |
|---|---|
| `app.py` | Flask routes: store pages, JSON API, `/health` for the load balancer |
| `db.py` | Database connection (password from Secrets Manager) and the purchase transaction |
| `schema.sql` | Tables, constraints, and seed data |
| `init_db.py` | Loads or resets the schema (deletes existing data) |
| `templates/` | HTML pages |
| `deploy/user-data.sh` | EC2 startup script that installs and runs the app |
| `tests/oversell_test.py` | Sends 200 simultaneous purchases at a 50-unit drop |

## Endpoints

- `GET /` lists drops; `POST /buy/<id>` buys one with a form field `email`
- `POST /api/buy` with JSON `{"drop_id": 1, "email": "a@b.com"}`
- `GET /api/drops/<id>` returns units remaining and order count
- `GET /health` returns `ok` without touching the database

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
flask --app app run --port 8000
```

Then open http://localhost:8000.

## Run on AWS

Fill in the three values at the top of `deploy/user-data.sh` and paste the script into
the launch template's user data. Each new server clones this repo, installs the
requirements, and starts Gunicorn on port 8000. To load the schema the first time, connect
to one server with Session Manager and run:

```
sudo bash -c 'set -a; . /etc/dropzone.env; set +a; cd /opt/dropzone && venv/bin/python init_db.py'
```
