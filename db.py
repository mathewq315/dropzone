"""Database access for DropZone: credentials, connections, and purchase logic."""
import json
import os
import re
import threading

import boto3
import psycopg
from psycopg.rows import dict_row

# On AWS these come from /etc/dropzone.env (written by the server's startup script).
# Locally, the defaults connect to a PostgreSQL database named "dropzone" on your laptop.
DB_HOST = os.environ.get("DB_HOST", "localhost")
DB_PORT = int(os.environ.get("DB_PORT", "5432"))
DB_NAME = os.environ.get("DB_NAME", "dropzone")
DB_SECRET_ARN = os.environ.get("DB_SECRET_ARN")  # set on AWS, unset for local development
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
# Seller pages: the seller password comes from its own Secrets Manager secret on AWS,
# or from SELLER_KEY when running locally. With neither set, the seller side is off.
SELLER_SECRET_ARN = os.environ.get("SELLER_SECRET_ARN")

# Purchase results
SUCCESS = "success"
SOLD_OUT = "sold_out"
NOT_OPEN = "not_open"
NOT_FOUND = "not_found"
DUPLICATE = "duplicate"
INVALID_EMAIL = "invalid_email"

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_creds = None
_creds_lock = threading.Lock()


def _load_credentials():
    """Return (username, password). On AWS they come from Secrets Manager, never from code."""
    if not DB_SECRET_ARN:
        return os.environ.get("DB_USER", os.environ.get("USER", "postgres")), os.environ.get("DB_PASSWORD", "")
    client = boto3.client("secretsmanager", region_name=AWS_REGION)
    secret = json.loads(client.get_secret_value(SecretId=DB_SECRET_ARN)["SecretString"])
    return secret["username"], secret["password"]


def load_seller_key():
    """Return the seller password, or None if the seller side isn't configured.

    On AWS, store it in Secrets Manager as "Other type of secret" with the key
    seller_key (a plain-text secret also works) and give the servers' IAM role
    secretsmanager:GetSecretValue on it."""
    if SELLER_SECRET_ARN:
        client = boto3.client("secretsmanager", region_name=AWS_REGION)
        raw = client.get_secret_value(SecretId=SELLER_SECRET_ARN)["SecretString"]
        try:
            value = json.loads(raw)
        except ValueError:
            return raw.strip() or None
        if isinstance(value, dict):
            return str(value.get("seller_key", "")).strip() or None
        return str(value).strip() or None
    return os.environ.get("SELLER_KEY", "").strip() or None


def _credentials(refresh=False):
    global _creds
    with _creds_lock:
        if _creds is None or refresh:
            _creds = _load_credentials()
        return _creds


def connect():
    """Open a connection. RDS rotates the password automatically, so if login fails
    with a cached password, fetch the current one from Secrets Manager and retry once."""
    for attempt in range(2):
        user, password = _credentials(refresh=attempt > 0)
        try:
            return psycopg.connect(
                host=DB_HOST,
                port=DB_PORT,
                dbname=DB_NAME,
                user=user,
                password=password,
                sslmode="require" if DB_SECRET_ARN else "prefer",
                connect_timeout=5,
                row_factory=dict_row,
            )
        except psycopg.OperationalError as e:
            if attempt == 0 and DB_SECRET_ARN and "password authentication failed" in str(e):
                continue
            raise


DROP_COLUMNS = """
    id, name, description, price_cents, total_units, units_remaining,
    opens_at <= now() AS is_open,
    to_char(opens_at AT TIME ZONE 'UTC', 'Mon FMDD "at" FMHH12:MI AM "UTC"') AS opens_label,
    (SELECT count(*) FROM orders o WHERE o.drop_id = drops.id) AS orders
"""


def list_drops():
    with connect() as conn:
        return conn.execute(f"SELECT {DROP_COLUMNS} FROM drops ORDER BY opens_at, id").fetchall()


def get_drop(drop_id):
    with connect() as conn:
        return conn.execute(f"SELECT {DROP_COLUMNS} FROM drops WHERE id = %s", (drop_id,)).fetchone()


class _Unavailable(Exception):
    """Raised inside the transaction when no unit could be claimed, so it rolls back."""


def purchase(drop_id, email, served_by=""):
    """Try to buy one unit of a drop for an email address. Returns one of the result constants.
    served_by is the hostname of the app server, saved with the order for the demo.

    Both steps run in one transaction:
      1. UPDATE takes a unit only if the drop is open and units remain. It row-locks the
         drop, so concurrent buyers wait in line and each sees the true remaining count.
      2. INSERT records the order. The UNIQUE (drop_id, email) constraint rejects a
         second order from the same email, and the rollback puts the unit back.
    """
    email = (email or "").strip().lower()
    if len(email) > 254 or not EMAIL_RE.match(email):
        return INVALID_EMAIL

    with connect() as conn:
        try:
            with conn.transaction():
                claimed = conn.execute(
                    "UPDATE drops SET units_remaining = units_remaining - 1 "
                    "WHERE id = %s AND opens_at <= now() AND units_remaining > 0 "
                    "RETURNING id",
                    (drop_id,),
                ).fetchone()
                if claimed is None:
                    raise _Unavailable
                conn.execute(
                    "INSERT INTO orders (drop_id, email, served_by) VALUES (%s, %s, %s)",
                    (drop_id, email, served_by),
                )
            return SUCCESS
        except _Unavailable:
            pass
        except psycopg.errors.UniqueViolation:
            return DUPLICATE

        # No unit was claimed: work out why, for a clear message.
        drop = conn.execute("SELECT opens_at <= now() AS is_open FROM drops WHERE id = %s", (drop_id,)).fetchone()

    if drop is None:
        return NOT_FOUND
    return SOLD_OUT if drop["is_open"] else NOT_OPEN


# ---------------------------------------------------------------------------
# Seller side: create drops, load stock, open a drop, and review its orders.
# ---------------------------------------------------------------------------

MAX_UNITS = 100_000


def create_drop(name, description, price_cents, units, opens_in_minutes=0):
    """Create a drop and return it. Raises ValueError with a readable message on bad input."""
    name = (name or "").strip()
    description = (description or "").strip()
    if not name or len(name) > 120:
        raise ValueError("Give the drop a name of up to 120 characters.")
    if len(description) > 500:
        raise ValueError("Keep the description under 500 characters.")
    if not isinstance(price_cents, int) or not 0 <= price_cents <= 10_000_000:
        raise ValueError("Enter a price between $0 and $100,000.")
    if not isinstance(units, int) or not 1 <= units <= MAX_UNITS:
        raise ValueError(f"Enter between 1 and {MAX_UNITS:,} units.")
    if not isinstance(opens_in_minutes, int) or not 0 <= opens_in_minutes <= 60 * 24 * 60:
        raise ValueError("Opening time must be between now and 60 days from now.")

    with connect() as conn:
        new_id = conn.execute(
            "INSERT INTO drops (name, description, price_cents, total_units, units_remaining, opens_at) "
            "VALUES (%s, %s, %s, %s, %s, now() + make_interval(mins => %s)) RETURNING id",
            (name, description, price_cents, units, units, opens_in_minutes),
        ).fetchone()["id"]
        return conn.execute(f"SELECT {DROP_COLUMNS} FROM drops WHERE id = %s", (new_id,)).fetchone()


def add_stock(drop_id, units):
    """Load more units into a drop. Returns the updated drop, or None if it doesn't exist.

    The UPDATE takes the same row lock as a purchase, so stock can be loaded safely
    while a drop is selling: buyers queue behind it and then see the new count."""
    if not isinstance(units, int) or not 1 <= units <= MAX_UNITS:
        raise ValueError(f"Enter between 1 and {MAX_UNITS:,} units.")
    with connect() as conn:
        row = conn.execute(
            "UPDATE drops SET total_units = total_units + %s, units_remaining = units_remaining + %s "
            "WHERE id = %s AND total_units + %s <= %s RETURNING id",
            (units, units, drop_id, units, MAX_UNITS),
        ).fetchone()
        if row is None:
            exists = conn.execute("SELECT 1 FROM drops WHERE id = %s", (drop_id,)).fetchone()
            if exists:
                raise ValueError(f"A drop can hold at most {MAX_UNITS:,} units in total.")
            return None
        return conn.execute(f"SELECT {DROP_COLUMNS} FROM drops WHERE id = %s", (drop_id,)).fetchone()


def open_now(drop_id):
    """Open an upcoming drop immediately. Returns the updated drop, or None if it doesn't exist."""
    with connect() as conn:
        row = conn.execute(
            "UPDATE drops SET opens_at = now() WHERE id = %s AND opens_at > now() RETURNING id", (drop_id,)
        ).fetchone()
        if row is None and conn.execute("SELECT 1 FROM drops WHERE id = %s", (drop_id,)).fetchone() is None:
            return None
        return conn.execute(f"SELECT {DROP_COLUMNS} FROM drops WHERE id = %s", (drop_id,)).fetchone()


def order_summary(drop_id, recent=100):
    """Orders for one drop: totals, a uniqueness check, which servers took them, and the latest orders."""
    with connect() as conn:
        drop = conn.execute(f"SELECT {DROP_COLUMNS} FROM drops WHERE id = %s", (drop_id,)).fetchone()
        if drop is None:
            return None
        totals = conn.execute(
            "SELECT count(*) AS orders, count(DISTINCT email) AS unique_emails FROM orders WHERE drop_id = %s",
            (drop_id,),
        ).fetchone()
        by_server = conn.execute(
            "SELECT coalesce(nullif(served_by, ''), 'unknown') AS server, count(*) AS orders "
            "FROM orders WHERE drop_id = %s GROUP BY 1 ORDER BY 2 DESC, 1",
            (drop_id,),
        ).fetchall()
        latest = conn.execute(
            "SELECT id, email, coalesce(nullif(served_by, ''), 'unknown') AS server, "
            "to_char(created_at AT TIME ZONE 'UTC', 'HH24:MI:SS.MS') AS at_utc "
            "FROM orders WHERE drop_id = %s ORDER BY id DESC LIMIT %s",
            (drop_id, recent),
        ).fetchall()
    return {"drop": drop, "totals": totals, "by_server": by_server, "latest": latest}
