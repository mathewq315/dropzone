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


def purchase(drop_id, email):
    """Try to buy one unit of a drop for an email address. Returns one of the result constants.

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
                conn.execute("INSERT INTO orders (drop_id, email) VALUES (%s, %s)", (drop_id, email))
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
