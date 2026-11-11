"""DropZone: a small store for limited-edition product drops."""
import socket

import psycopg
from flask import Flask, jsonify, render_template, request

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
    result = db.purchase(drop_id, email)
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
    result = db.purchase(drop_id, data.get("email", ""))
    return jsonify(status=result, server=SERVER_NAME), STATUS_CODES[result]


@app.get("/api/drops/<int:drop_id>")
def api_drop(drop_id):
    drop = db.get_drop(drop_id)
    if drop is None:
        return jsonify(status="not_found"), 404
    return jsonify(
        id=drop["id"],
        name=drop["name"],
        total_units=drop["total_units"],
        units_remaining=drop["units_remaining"],
        orders=drop["orders"],
    )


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
