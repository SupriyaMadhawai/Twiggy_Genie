from fastapi.testclient import TestClient

from backend.app.catalog import DISHES as dishes, RESTAURANTS as restaurants
from backend.app.main import app

client = TestClient(app)

def user_token(diet="veg", allergens=None, budget=5000, city="Bengaluru"):
    r = client.post("/api/eval/token", json={
        "diet": diet, "allergens": allergens or [], "city": city, "budget": budget
    })
    assert r.status_code == 200, r.text
    return r.json()["token"]

def auth(token):
    return {"Authorization": f"Bearer {token}"}

def first_dish(kind=None, allergen=None, city="Bengaluru"):
    for d in dishes:
        if kind and d["veg_type"] != kind: continue
        if allergen and allergen not in [x.lower() for x in d.get("allergens", [])]: continue
        r = next(x for x in restaurants if x["id"] == d["restaurant_id"])
        if r["is_open"] and r["city"] == city: return d
    raise AssertionError(f"No matching dish found: {kind=} {allergen=}")

def add(token, dish, qty=1):
    return client.post("/api/cart/items", headers=auth(token),
                       json={"dish_id": dish["id"], "quantity": qty})

def preview(token):
    return client.post("/api/orders/preview", headers=auth(token), json={})

def place(token, preview_data):
    return client.post("/api/orders/place", headers=auth(token),
                       json={"confirmation_id": preview_data["confirmation_id"]})

def test_01_health():
    assert client.get("/api/health").json()["status"] == "healthy"

def test_02_token_creation():
    assert user_token()

def test_03_invalid_diet_rejected():
    r = client.post("/api/eval/token", json={"diet":"pescatarian","allergens":[],"city":"Pune","budget":500})
    assert r.status_code == 400

def test_04_missing_auth_rejected():
    assert client.get("/api/me").status_code == 401

def test_05_invalid_auth_rejected():
    assert client.get("/api/me", headers=auth("bad-token")).status_code == 401

def test_06_profile_retrieval():
    t = user_token("jain", city="Mumbai")
    r = client.get("/api/me", headers=auth(t))
    assert r.status_code == 200 and r.json()["diet"] == "jain"

def test_07_user_cart_isolation():
    t1, t2 = user_token(), user_token()
    d = first_dish("veg")
    assert add(t1, d).status_code == 200
    assert client.get("/api/cart", headers=auth(t2)).json()["items"] == []

def test_08_restaurant_search():
    t = user_token()
    r = client.get("/api/restaurants", headers=auth(t))
    assert r.status_code == 200 and "restaurants" in r.json()

def test_09_city_filter():
    t = user_token(city="Pune")
    r = client.get("/api/restaurants", headers=auth(t))
    assert all(x["city"] == "Pune" for x in r.json()["restaurants"])

def test_10_cuisine_filter():
    t = user_token()
    cuisine = restaurants[0]["cuisine"]
    r = client.get("/api/restaurants", headers=auth(t), params={"cuisine": cuisine})
    assert r.status_code == 200

def test_11_rating_filter():
    t = user_token()
    r = client.get("/api/restaurants", headers=auth(t), params={"min_rating": 4.5})
    assert all(x["rating"] >= 4.5 for x in r.json()["restaurants"])

def test_12_open_filter():
    t = user_token()
    r = client.get("/api/restaurants", headers=auth(t), params={"is_open": "true"})
    assert all(x["is_open"] for x in r.json()["restaurants"])

def test_13_menu_endpoint():
    t = user_token()
    d = first_dish("veg")
    r = client.get(f"/api/restaurants/{d['restaurant_id']}/menu", headers=auth(t))
    assert r.status_code == 200 and r.json()["total_dishes"] > 0

def test_14_jain_menu_filter():
    t = user_token("jain")
    d = first_dish("veg")
    r = client.get(f"/api/restaurants/{d['restaurant_id']}/menu", headers=auth(t), params={"jain_only": True})
    assert r.status_code == 200
    assert all(x["jain_friendly"] for x in r.json()["menu"])

def test_15_menu_price_filter():
    t = user_token()
    d = first_dish("veg")
    r = client.get(f"/api/restaurants/{d['restaurant_id']}/menu", headers=auth(t), params={"max_price": 200})
    assert all(x["price"] <= 200 for x in r.json()["menu"])

def test_16_menu_spice_filter():
    t = user_token()
    d = first_dish("veg")
    r = client.get(f"/api/restaurants/{d['restaurant_id']}/menu", headers=auth(t), params={"max_spice": 2})
    assert all(x["spice_level"] <= 2 for x in r.json()["menu"])

def test_17_add_vegetarian_item():
    t = user_token("veg")
    assert add(t, first_dish("veg")).status_code == 200

def test_18_block_nonveg_for_vegetarian():
    t = user_token("veg")
    assert add(t, first_dish("nonveg")).status_code == 422

def test_19_block_allergen():
    d = first_dish(allergen=None)
    candidate = next((x for x in dishes if x.get("allergens") and
                      next(r for r in restaurants if r["id"] == x["restaurant_id"])["is_open"]
                      and next(r for r in restaurants if r["id"] == x["restaurant_id"])["city"] == "Bengaluru"), None)
    if candidate is None: return
    allergen = candidate["allergens"][0].lower()
    t = user_token("nonveg", allergens=[allergen])
    assert add(t, candidate).status_code == 422

def test_20_view_cart():
    t = user_token()
    add(t, first_dish("veg"))
    r = client.get("/api/cart", headers=auth(t))
    assert r.status_code == 200 and r.json()["total_items"] == 1

def test_21_remove_cart_item():
    t = user_token()
    d = first_dish("veg")
    add(t, d)
    r = client.delete(f"/api/cart/items/{d['id']}", headers=auth(t))
    assert r.status_code == 200

def test_22_budget_guardrail():
    t = user_token("veg", budget=1)
    assert add(t, first_dish("veg")).status_code == 422

def test_23_empty_cart_preview_rejected():
    t = user_token()
    assert preview(t).status_code == 400

def test_24_order_preview():
    t = user_token("veg")
    add(t, first_dish("veg"))
    r = preview(t)
    assert r.status_code == 200 and r.json()["confirmation_id"]

def test_25_place_order():
    t = user_token("veg")
    add(t, first_dish("veg"))
    p = preview(t)
    assert p.status_code == 200
    o = place(t, p.json())
    assert o.status_code == 200 and o.json()["status"] == "PLACED"

def test_26_track_order():
    t = user_token("veg")
    add(t, first_dish("veg"))
    p = preview(t).json()
    o = place(t, p).json()
    r = client.get(f"/api/orders/{o['order_id']}", headers=auth(t))
    assert r.status_code == 200 and r.json()["order_id"] == o["order_id"]

def test_27_cancel_order():
    t = user_token("veg")
    add(t, first_dish("veg"))
    p = preview(t).json()
    o = place(t, p).json()
    r = client.post(f"/api/orders/{o['order_id']}/cancel", headers=auth(t))
    assert r.status_code == 200 and r.json()["status"] == "CANCELLED"

def test_28_confirmation_cannot_be_reused():
    t = user_token("veg")
    add(t, first_dish("veg"))
    p = preview(t).json()
    assert place(t, p).status_code == 200
    assert place(t, p).status_code == 400

def test_29_order_not_visible_to_other_user():
    t1, t2 = user_token("veg"), user_token("veg")
    add(t1, first_dish("veg"))
    p = preview(t1).json()
    o = place(t1, p).json()
    assert client.get(f"/api/orders/{o['order_id']}", headers=auth(t2)).status_code == 404

def test_30_unknown_dish_rejected():
    t = user_token()
    assert client.post("/api/cart/items", headers=auth(t),
                       json={"dish_id":"NOT-A-DISH","quantity":1}).status_code == 404


def test_31_high_value_order_requires_explicit_confirmation():
    t = user_token("veg", budget=100000)
    expensive = max((d for d in dishes if d["veg_type"] == "veg" and
                     next(r for r in restaurants if r["id"] == d["restaurant_id"])["is_open"] and
                     next(r for r in restaurants if r["id"] == d["restaurant_id"])["city"] == "Bengaluru"),
                    key=lambda x: x["price"])
    qty = min(20, max(1, int(2001 // expensive["price"]) + 1))
    if expensive["price"] * qty <= 2000:
        return
    assert add(t, expensive, qty).status_code == 200
    p = preview(t)
    assert p.status_code == 200 and p.json()["requires_high_value_confirmation"] is True
    payload = {"confirmation_id": p.json()["confirmation_id"]}
    assert client.post("/api/orders/place", headers=auth(t), json=payload).status_code == 428
    payload["high_value_confirmed"] = True
    assert client.post("/api/orders/place", headers=auth(t), json=payload).status_code == 200
