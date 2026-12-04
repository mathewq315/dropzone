"""DropZone: a small store for limited-edition product drops.

Buyer side:  /            drops that are open and upcoming, with a buy form
Seller side: /seller      create drops, load stock, open a drop, review orders
Test tools:  /api/...     JSON endpoints used by tests/oversell_test.py and tests/load_test.py
"""
import hashlib
import hmac
import socket
import threading
import time
from functools import wraps
from urllib.parse import urlsplit

import psycopg
from flask import Flask, jsonify, redirect, render_template, request, url_for

import db

app = Flask(__name__)

# Shown in the page footer so the demo can show which server handled each request.
SERVER_NAME = socket.gethostname()

STATUS_CODES = {
    db.SUCCESS: 201,
    db.SOLD_OUT: 409,
    db.DUPLICATE: 409,
    db.NOT_OPEN: 403,
    db.NOT_FOUND: 404,
    db.INVALID_EMAIL: 400,
}

MESSAGES = {
    db.SUCCESS: ("Order confirmed", "One unit is reserved for {email}."),
    db.SOLD_OUT: ("Sold out", "Every unit of this drop has been claimed. No order was placed."),
    db.DUPLICATE: ("Already ordered", "{email} already has an order for this drop. The limit is one per email."),
    db.NOT_OPEN: ("Not open yet", "This drop hasn’t opened. Check its opening time on the drops page."),
    db.NOT_FOUND: ("Drop not found", "There’s no drop with that ID."),
    db.INVALID_EMAIL: ("Check the email address", "Enter an email like name@example.com to place an order."),
}


@app.context_processor
def inject_server_name():
    return {"server_name": SERVER_NAME}


def drop_json(d):
    return {
        "id": d["id"],
        "name": d["name"],
        "price_cents": d["price_cents"],
        "total_units": d["total_units"],
        "units_remaining": d["units_remaining"],
        "orders": d["orders"],
        "is_open": d["is_open"],
        "opens": d["opens_label"],
    }


# ---------------------------------------------------------------------------
# Buyer side
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    # The load balancer calls this. It deliberately doesn't touch the database, so a
    # Multi-AZ failover doesn't make every server look unhealthy at the same time.
    return "ok", 200


@app.get("/")
def index():
    drops = db.list_drops()
    return render_template(
        "index.html",
        open_drops=[d for d in drops if d["is_open"]],
        upcoming=[d for d in drops if not d["is_open"]],
    )


@app.post("/buy/<int:drop_id>")
def buy(drop_id):
    email = request.form.get("email", "")
    result = db.purchase(drop_id, email, SERVER_NAME)
    title, detail = MESSAGES[result]
    return (
        render_template("result.html", result=result, title=title, detail=detail.format(email=email.strip().lower())),
        STATUS_CODES[result],
    )


@app.post("/api/buy")
def api_buy():
    """JSON version of buy, used by the oversell test: {"drop_id": 1, "email": "a@b.com"}"""
    data = request.get_json(silent=True) or {}
    try:
        drop_id = int(data.get("drop_id"))
    except (TypeError, ValueError):
        return jsonify(status="invalid_drop"), 400
    result = db.purchase(drop_id, data.get("email", ""), SERVER_NAME)
    return jsonify(status=result, server=SERVER_NAME), STATUS_CODES[result]


@app.get("/api/drops/<int:drop_id>")
def api_drop(drop_id):
    drop = db.get_drop(drop_id)
    if drop is None:
        return jsonify(status="not_found"), 404
    return jsonify(drop_json(drop))


# ---------------------------------------------------------------------------
# Seller access: HTTP Basic Auth in the browser (any username, the seller key as
# the password), or an X-Seller-Key header from the test scripts.
# ---------------------------------------------------------------------------

_seller_key = None
_seller_key_loaded = False
_seller_key_lock = threading.Lock()


def seller_key():
    """The seller password, loaded once per server. None means the seller side is off."""
    global _seller_key, _seller_key_loaded
    with _seller_key_lock:
        if not _seller_key_loaded:
            _seller_key = db.load_seller_key()  # an error here is retried on the next request
            _seller_key_loaded = True
        return _seller_key


def _supplied_key():
    if request.headers.get("X-Seller-Key"):
        return request.headers["X-Seller-Key"]
    auth = request.authorization
    return auth.password if auth and auth.password else None


def seller_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        is_api = request.path.startswith("/api/")
        try:
            key = seller_key()
        except Exception:
            app.logger.exception("Could not load the seller key")
            key = False
        if not key:
            message = "The seller side isn't configured on this server (no seller key)."
            if is_api:
                return jsonify(status="seller_disabled"), 503
            return render_template("result.html", result="error", title="Seller side is off", detail=message), 503

        supplied = _supplied_key()
        if supplied is None or not hmac.compare_digest(supplied.encode(), key.encode()):
            if is_api:
                return jsonify(status="unauthorized"), 401
            page = render_template(
                "result.html",
                result="error",
                title="Seller sign-in required",
                detail="Enter any username and the seller key as the password.",
            )
            return page, 401, {"WWW-Authenticate": 'Basic realm="DropZone seller", charset="UTF-8"'}

        # Browsers send saved Basic Auth credentials with every request, so refuse form
        # posts that come from another site (a simple guard against cross-site requests).
        if request.method == "POST" and not is_api:
            origin = request.headers.get("Origin") or request.headers.get("Referer")
            if origin and urlsplit(origin).netloc != request.host:
                return render_template(
                    "result.html", result="error", title="Request blocked",
                    detail="Seller changes have to come from the seller page itself.",
                ), 403
        return view(*args, **kwargs)

    return wrapped


def _int_field(value, label):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a whole number.")


def _price_to_cents(value):
    text = str(value or "0").strip().lstrip("$").replace(",", "")
    try:
        cents = round(float(text) * 100)
    except ValueError:
        raise ValueError("Enter the price as a number, like 180 or 179.99.")
    return int(cents)


# ---------------------------------------------------------------------------
# Seller side: pages
# ---------------------------------------------------------------------------

@app.get("/seller")
@seller_required
def seller_home():
    return render_template("seller.html", drops=db.list_drops(), notice=request.args.get("notice"), error=None, form={})


@app.post("/seller/drops")
@seller_required
def seller_create():
    form = request.form
    try:
        drop = db.create_drop(
            name=form.get("name", ""),
            description=form.get("description", ""),
            price_cents=_price_to_cents(form.get("price")),
            units=_int_field(form.get("units"), "Units"),
            opens_in_minutes=_int_field(form.get("opens_in") or 0, "Opens in"),
        )
    except ValueError as e:
        return render_template("seller.html", drops=db.list_drops(), notice=None, error=str(e), form=form), 400
    when = "and it's open now" if drop["is_open"] else f"opening {drop['opens_label']}"
    return redirect(url_for("seller_home", notice=f"Created drop {drop['id']}, {drop['name']}, with "
                                                  f"{drop['total_units']} units, {when}."))


@app.post("/seller/drops/<int:drop_id>/stock")
@seller_required
def seller_stock(drop_id):
    try:
        drop = db.add_stock(drop_id, _int_field(request.form.get("units"), "Units"))
    except ValueError as e:
        return render_template("seller.html", drops=db.list_drops(), notice=None, error=str(e), form={}), 400
    if drop is None:
        return redirect(url_for("seller_home", notice=f"There's no drop {drop_id}."))
    return redirect(url_for("seller_home", notice=f"{drop['name']} now has {drop['units_remaining']} of "
                                                  f"{drop['total_units']} units left."))


@app.post("/seller/drops/<int:drop_id>/open")
@seller_required
def seller_open(drop_id):
    drop = db.open_now(drop_id)
    if drop is None:
        return redirect(url_for("seller_home", notice=f"There's no drop {drop_id}."))
    return redirect(url_for("seller_home", notice=f"{drop['name']} is open now."))


@app.get("/seller/drops/<int:drop_id>")
@seller_required
def seller_orders(drop_id):
    summary = db.order_summary(drop_id)
    if summary is None:
        return redirect(url_for("seller_home", notice=f"There's no drop {drop_id}."))
    return render_template("seller_orders.html", **summary)


# ---------------------------------------------------------------------------
# Seller side: JSON API for the test scripts (send the key in X-Seller-Key)
# ---------------------------------------------------------------------------

@app.post("/api/seller/drops")
@seller_required
def api_seller_create():
    """{"name": "Test drop", "units": 50, "price_cents": 0, "opens_in_minutes": 0}"""
    data = request.get_json(silent=True) or {}
    try:
        drop = db.create_drop(
            name=data.get("name", ""),
            description=data.get("description", ""),
            price_cents=_int_field(data.get("price_cents", 0), "price_cents"),
            units=_int_field(data.get("units"), "units"),
            opens_in_minutes=_int_field(data.get("opens_in_minutes", 0), "opens_in_minutes"),
        )
    except ValueError as e:
        return jsonify(status="invalid", error=str(e)), 400
    return jsonify(drop_json(drop)), 201


@app.post("/api/seller/drops/<int:drop_id>/stock")
@seller_required
def api_seller_stock(drop_id):
    """{"units": 25} adds 25 units to the drop."""
    data = request.get_json(silent=True) or {}
    try:
        drop = db.add_stock(drop_id, _int_field(data.get("units"), "units"))
    except ValueError as e:
        return jsonify(status="invalid", error=str(e)), 400
    if drop is None:
        return jsonify(status="not_found"), 404
    return jsonify(drop_json(drop))


@app.post("/api/seller/drops/<int:drop_id>/open")
@seller_required
def api_seller_open(drop_id):
    drop = db.open_now(drop_id)
    if drop is None:
        return jsonify(status="not_found"), 404
    return jsonify(drop_json(drop))


@app.get("/api/seller/drops/<int:drop_id>/orders")
@seller_required
def api_seller_orders(drop_id):
    summary = db.order_summary(drop_id, recent=0)
    if summary is None:
        return jsonify(status="not_found"), 404
    return jsonify(
        drop=drop_json(summary["drop"]),
        orders=summary["totals"]["orders"],
        unique_emails=summary["totals"]["unique_emails"],
        by_server={row["server"]: row["orders"] for row in summary["by_server"]},
    )


@app.get("/api/work")
@seller_required
def api_work():
    """Load-test helper: spend ?ms= milliseconds (1 to 500) of CPU on this server.

    One laptop can't send enough ordinary page views to push t4g servers past the
    scaling target, so each load-test request does a fixed amount of CPU work instead.
    It needs the seller key, so the public can't use it."""
    try:
        ms = min(max(int(request.args.get("ms", 100)), 1), 500)
    except ValueError:
        ms = 100
    deadline = time.perf_counter() + ms / 1000
    digest = b"dropzone"
    while time.perf_counter() < deadline:
        digest = hashlib.sha256(digest).digest()
    return jsonify(server=SERVER_NAME, ms=ms)


@app.errorhandler(psycopg.OperationalError)
def database_unavailable(error):
    app.logger.exception("Database unavailable")
    if request.path.startswith("/api/"):
        return jsonify(status="db_unavailable"), 503
    return (
        render_template(
            "result.html",
            result="error",
            title="The store can’t reach its database",
            detail="Try again in a minute. If the database is failing over to its standby, this clears up on its own.",
        ),
        503,
    )
