"""Accounts, cart and order lifecycle."""
import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from . import catalog as cat
from .db import tx

HIGH_VALUE = 2000
TOKEN_DAYS = 30


class CommerceError(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status, self.detail = status, detail


def now():
    return datetime.now(timezone.utc)


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + ":" + digest.hex()


# ---------- accounts ----------
def create_user(profile, username=None, password=None):
    try:
        diet, implied = cat.normalize_profile_diet(profile["diet"])
        allergens = sorted(set(cat.canonical_allergens(profile.get("allergens"))) | set(implied))
    except ValueError as e:
        raise CommerceError(400, str(e))
    city = next((c for c in cat.CITIES if c.lower() == profile["city"].strip().lower()), None)
    if not city:
        raise CommerceError(400, f"City must be one of: {', '.join(cat.CITIES)}")
    uid = str(uuid4())
    with tx() as c:
        if username and c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise CommerceError(409, "Username already taken")
        c.execute("INSERT INTO users VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (uid, username, _hash_password(password) if password else None, diet,
                   json.dumps(allergens), city, profile.get("budget"), profile.get("address"),
                   profile.get("lat"), profile.get("lng"), now().isoformat()))
    return uid


def issue_token(uid):
    token = secrets.token_urlsafe(32)
    with tx() as c:
        c.execute("INSERT INTO tokens VALUES(?,?,?)",
                  (_sha(token), uid, (now() + timedelta(days=TOKEN_DAYS)).isoformat()))
    return token


def login(username, password):
    with tx() as c:
        row = c.execute("SELECT user_id,password_hash FROM users WHERE username=?", (username,)).fetchone()
    stored = row["password_hash"] if row and row["password_hash"] else "00" * 16 + ":"
    ok = secrets.compare_digest(_hash_password(password, bytes.fromhex(stored.split(":")[0])), stored)
    if not ok:
        raise CommerceError(401, "Wrong username or password")
    return issue_token(row["user_id"])


def revoke(token):
    with tx() as c:
        c.execute("DELETE FROM tokens WHERE token_hash=?", (_sha(token),))


def user_by_token(token):
    with tx() as c:
        row = c.execute("""SELECT u.*, t.expires_at AS token_expiry FROM tokens t
                           JOIN users u USING(user_id) WHERE t.token_hash=?""", (_sha(token),)).fetchone()
    if not row or now() >= datetime.fromisoformat(row["token_expiry"]):
        raise CommerceError(401, "Invalid or expired authentication token")
    user = {k: row[k] for k in ("user_id", "diet", "city", "budget", "address", "lat", "lng")}
    user["allergens"] = json.loads(row["allergens"])
    return user


def add_allergens(user, words):
    """Allergens can only be added from chat or MCP, never removed: changes only tighten safety."""
    try:
        merged = sorted(set(user["allergens"]) | set(cat.canonical_allergens(words)))
    except ValueError as e:
        raise CommerceError(400, str(e))
    with tx() as c:
        c.execute("UPDATE users SET allergens=? WHERE user_id=?", (json.dumps(merged), user["user_id"]))
    user["allergens"] = merged
    return merged


def set_budget(user, budget):
    with tx() as c:
        c.execute("UPDATE users SET budget=? WHERE user_id=?", (budget, user["user_id"]))
    user["budget"] = budget


# ---------- cart ----------
def _lines(c, user):
    rows = c.execute("SELECT dish_id,quantity FROM cart_items WHERE user_id=? ORDER BY id",
                     (user["user_id"],)).fetchall()
    out = []
    for row in rows:
        d = cat.DISH_BY_ID[row["dish_id"]]
        out.append({"dish_id": d["id"], "name": d["name"], "price": d["price"],
                    "quantity": row["quantity"], "item_total": d["price"] * row["quantity"],
                    "restaurant_id": d["restaurant_id"], "eta_minutes": cat.eta_minutes(d, user)})
    return out


def _summary(lines):
    rid = lines[0]["restaurant_id"] if lines else None
    return {"items": lines, "total_items": sum(x["quantity"] for x in lines),
            "subtotal": sum(x["item_total"] for x in lines), "restaurant_id": rid,
            "restaurant": cat.RESTAURANT_BY_ID[rid]["name"] if rid else None,
            "eta_minutes": max((x["eta_minutes"] for x in lines), default=None)}


def view_cart(user):
    with tx() as c:
        return _summary(_lines(c, user))


def _check_dish(dish_id, user):
    d = cat.DISH_BY_ID.get(dish_id)
    if not d:
        raise CommerceError(404, "Dish not found")
    r = cat.RESTAURANT_BY_ID[d["restaurant_id"]]
    if not cat.open_now(r):
        raise CommerceError(400, "Restaurant is closed and is not taking orders")
    if r["city"] != user["city"]:
        raise CommerceError(400, f"Restaurant is in {r['city']}; your delivery city is {user['city']}")
    reason = cat.block_reason(d, user)
    if reason:
        raise CommerceError(422, reason)
    return d


def _check_budget(total, user):
    if user["budget"] is not None and total > user["budget"]:
        raise CommerceError(422, f"Budget limit exceeded. Budget: {user['budget']:.0f}; total: {total:.0f}")


def set_quantity(user, dish_id, quantity, add=False):
    """Set (or add to) a cart line. quantity=0 removes it."""
    uid = user["user_id"]
    with tx() as c:
        lines = _lines(c, user)
        current = next((x["quantity"] for x in lines if x["dish_id"] == dish_id), 0)
        target = current + quantity if add else quantity
        if target == 0:
            if not current:
                raise CommerceError(404, "Item not found in cart")
            c.execute("DELETE FROM cart_items WHERE user_id=? AND dish_id=?", (uid, dish_id))
        else:
            if not 0 < target <= 20:
                raise CommerceError(422, "Quantity per dish must be between 1 and 20")
            d = _check_dish(dish_id, user)
            if lines and lines[0]["restaurant_id"] != d["restaurant_id"]:
                raise CommerceError(409, "Cart already contains items from another restaurant")
            total = sum(x["item_total"] for x in lines) + (target - current) * d["price"]
            _check_budget(total, user)
            c.execute("""INSERT INTO cart_items(user_id,dish_id,quantity) VALUES(?,?,?)
                         ON CONFLICT(user_id,dish_id) DO UPDATE SET quantity=excluded.quantity""",
                      (uid, dish_id, target))
        return _summary(_lines(c, user))


def clear_cart(user):
    with tx() as c:
        c.execute("DELETE FROM cart_items WHERE user_id=?", (user["user_id"],))


# ---------- orders ----------
def _snapshot(lines):
    return json.dumps(sorted([x["dish_id"], x["quantity"]] for x in lines))


def _validated(c, user):
    lines = _lines(c, user)
    if not lines:
        raise CommerceError(400, "Cart is empty")
    for x in lines:
        _check_dish(x["dish_id"], user)
    cart = _summary(lines)
    _check_budget(cart["subtotal"], user)
    return cart


def preview(user, max_total=None, max_eta=None):
    with tx() as c:
        cart = _validated(c, user)
        if max_total is not None and cart["subtotal"] > max_total:
            raise CommerceError(422, f"Total {cart['subtotal']} is above the requested limit {max_total:.0f}")
        if max_eta is not None and cart["eta_minutes"] > max_eta:
            raise CommerceError(422, f"ETA {cart['eta_minutes']} min is above the requested {max_eta} min")
        cid, expires = str(uuid4()), now() + timedelta(minutes=5)
        # A new preview retires older unused confirmations.
        c.execute("UPDATE confirmations SET used=1 WHERE user_id=?", (user["user_id"],))
        c.execute("""INSERT INTO confirmations(confirmation_id,user_id,cart_snapshot,total,expires_at)
                     VALUES(?,?,?,?,?)""",
                  (cid, user["user_id"], _snapshot(cart["items"]), cart["subtotal"], expires.isoformat()))
    high = cart["subtotal"] > HIGH_VALUE
    return {"restaurant": cart["restaurant"], "items": cart["items"], "total_amount": cart["subtotal"],
            "eta_minutes": cart["eta_minutes"], "delivery_address": user["address"],
            "confirmation_id": cid, "expires_at": expires.isoformat(),
            "requires_user_confirmation": True, "requires_high_value_confirmation": high,
            "next_step": "Show this preview to the user and wait for their explicit approval."
                         + (f" The total exceeds INR {HIGH_VALUE}; a second approval is required." if high else "")}


def place(user, confirmation_id, high_value_confirmed=False):
    needs_second = False
    with tx() as c:
        row = c.execute("SELECT * FROM confirmations WHERE confirmation_id=? AND user_id=?",
                        (confirmation_id, user["user_id"])).fetchone()
        if not row:
            raise CommerceError(400, "Invalid confirmation ID")
        if row["used"]:
            raise CommerceError(400, "Confirmation already used or replaced. Preview again.")
        if now() >= datetime.fromisoformat(row["expires_at"]):
            raise CommerceError(400, "Confirmation expired. Preview again.")
        cart = _validated(c, user)
        if _snapshot(cart["items"]) != row["cart_snapshot"]:
            raise CommerceError(400, "Cart changed. Please preview again.")
        # Above the threshold, one call is never enough, even with the flag already set.
        if cart["subtotal"] > HIGH_VALUE and not (high_value_confirmed and row["high_value_prompted"]):
            c.execute("UPDATE confirmations SET high_value_prompted=1 WHERE confirmation_id=?",
                      (confirmation_id,))
            needs_second = True
        else:
            oid = str(uuid4())
            c.execute("INSERT INTO orders VALUES(?,?,?,?,?,0,?)",
                      (oid, user["user_id"], cart["restaurant_id"], cart["subtotal"],
                       cart["eta_minutes"], now().isoformat()))
            c.executemany("INSERT INTO order_items VALUES(?,?,?,?,?)",
                          [(oid, x["dish_id"], x["name"], x["price"], x["quantity"]) for x in cart["items"]])
            c.execute("UPDATE confirmations SET used=1 WHERE confirmation_id=?", (confirmation_id,))
            c.execute("DELETE FROM cart_items WHERE user_id=?", (user["user_id"],))
    if needs_second:
        raise CommerceError(428, f"Order total INR {cart['subtotal']} exceeds INR {HIGH_VALUE}. Ask the user to "
                                 "approve this amount, then call again with high_value_confirmed=true.")
    return {"order_id": oid, "status": "PLACED", "total_amount": cart["subtotal"],
            "eta_minutes": cart["eta_minutes"]}


def _order_view(c, row):
    step = float(os.getenv("STATUS_STEP_SECONDS", "30"))
    steps = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
    elapsed = (now() - datetime.fromisoformat(row["created_at"])).total_seconds()
    status = "CANCELLED" if row["cancelled"] else steps[min(int(elapsed // step), 4)]
    items = [dict(i) for i in c.execute(
        "SELECT dish_id,name,price,quantity FROM order_items WHERE order_id=?", (row["order_id"],))]
    return {"order_id": row["order_id"], "status": status, "total_amount": row["total"],
            "restaurant": cat.RESTAURANT_BY_ID[row["restaurant_id"]]["name"],
            "eta_minutes": row["eta_minutes"], "created_at": row["created_at"], "items": items}


def _get_order(c, user, order_id):
    row = c.execute("SELECT * FROM orders WHERE order_id=? AND user_id=?",
                    (order_id, user["user_id"])).fetchone()
    if not row:
        raise CommerceError(404, "Order not found")
    return _order_view(c, row)


def get_order(user, order_id):
    with tx() as c:
        return _get_order(c, user, order_id)


def list_orders(user):
    with tx() as c:
        rows = c.execute("SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT 20",
                         (user["user_id"],)).fetchall()
        return [_order_view(c, r) for r in rows]


def cancel(user, order_id):
    with tx() as c:
        order = _get_order(c, user, order_id)
        if order["status"] not in ("PLACED", "ACCEPTED"):
            raise CommerceError(400, f"Order cannot be cancelled once it is {order['status']}")
        c.execute("UPDATE orders SET cancelled=1 WHERE order_id=?", (order_id,))
    return {"order_id": order_id, "status": "CANCELLED"}


def reorder(user, order_id):
    """Rebuild the cart from a past order. Every guardrail is re-applied; nothing is placed."""
    order = get_order(user, order_id)
    for item in order["items"]:
        _check_dish(item["dish_id"], user)
    _check_budget(sum(cat.DISH_BY_ID[i["dish_id"]]["price"] * i["quantity"] for i in order["items"]), user)
    clear_cart(user)
    for item in order["items"]:
        set_quantity(user, item["dish_id"], item["quantity"])
    return view_cart(user)
