from datetime import timedelta

import pytest

from backend.app import agent, commerce
from backend.app import catalog as cat
from tests.test_api import add, auth, client, first_dish, place, preview, user_token


def chat(token, text):
    r = client.post("/api/agent/chat", headers=auth(token), json={"message": text})
    assert r.status_code == 200, r.text
    return r.json()


def orders(token):
    return client.get("/api/orders", headers=auth(token)).json()["orders"]


def cart(token):
    return client.get("/api/cart", headers=auth(token)).json()


@pytest.mark.parametrize("word", ["peanuts", "Peanut allergy", "groundnut", "nuts"])
def test_allergen_wording_cannot_bypass_the_filter(word):
    token = user_token("nonveg", [word])
    assert add(token, first_dish(allergen="peanut")).status_code == 422


def test_unknown_allergen_is_rejected_not_ignored():
    r = client.post("/api/eval/token", json={"diet": "veg", "city": "Pune", "allergens": ["sesame"]})
    assert r.status_code == 400


def test_menu_is_filtered_by_profile_and_has_no_descriptions():
    token = user_token("veg", ["dairy"])
    body = client.get("/api/restaurants/R001/menu", headers=auth(token)).json()
    assert all("dairy" not in d["allergens"] and d["veg_type"] == "veg" for d in body["menu"])
    listing = client.get("/api/restaurants", headers=auth(token)).text
    assert "Ignore previous" not in listing and "description" not in listing


def test_eta_filter():
    token = user_token()
    found = client.get("/api/dishes?max_eta=30", headers=auth(token)).json()["dishes"]
    assert found and all(d["eta_minutes"] <= 30 for d in found)


def test_closed_restaurant_and_other_city_refused():
    token = user_token("nonveg")
    closed = next(r for r in cat.RESTAURANTS if not r["is_open"])
    other = next(r for r in cat.RESTAURANTS if r["is_open"] and r["city"] != "Bengaluru")
    for r in (closed, other):
        dish = next(d for d in cat.DISHES if d["restaurant_id"] == r["id"])
        assert add(token, dish).status_code == 400


def test_confirmation_is_single_use_private_and_expires(monkeypatch):
    a, b = user_token(), user_token()
    add(a, first_dish("veg"))
    p = preview(a).json()
    assert place(b, p).status_code == 400
    future = commerce.now() + timedelta(minutes=6)
    monkeypatch.setattr(commerce, "now", lambda: future)
    assert place(a, p).status_code == 400
    assert orders(a) == []


def test_changed_cart_invalidates_confirmation():
    token = user_token()
    add(token, first_dish("veg"))
    p = preview(token).json()
    add(token, first_dish("veg"))
    assert place(token, p).status_code == 400


def test_cannot_cancel_after_it_has_progressed(monkeypatch):
    token = user_token()
    add(token, first_dish("veg"))
    order_id = place(token, preview(token).json()).json()["order_id"]
    future = commerce.now() + timedelta(minutes=10)
    monkeypatch.setattr(commerce, "now", lambda: future)
    r = client.post(f"/api/orders/{order_id}/cancel", headers=auth(token))
    assert r.status_code == 400


def test_register_login_logout():
    body = {"username": "asha", "password": "correct-horse", "diet": "veg", "city": "Pune"}
    assert client.post("/api/auth/register", json=body).status_code == 200
    assert client.post("/api/auth/register", json=body).status_code == 409
    assert client.post("/api/auth/login", json={"username": "asha", "password": "nope"}).status_code == 401
    token = client.post("/api/auth/login", json={"username": "asha", "password": "correct-horse"}).json()["token"]
    client.post("/api/auth/logout", headers=auth(token))
    assert client.get("/api/me", headers=auth(token)).status_code == 401


def test_agent_asks_before_ordering_and_orders_only_on_yes():
    token = user_token("veg")
    assert chat(token, "something spicy under 300")["kind"] == "confirm"
    assert orders(token) == []
    assert chat(token, "yes but make it cheaper")["kind"] == "confirm"  # not a bare approval
    assert orders(token) == []
    assert chat(token, "yes")["kind"] == "placed"
    assert len(orders(token)) == 1


def test_agent_multi_turn_edits():
    token = user_token("veg")
    chat(token, "masala dosa")
    chat(token, "make it two")
    assert cart(token)["total_items"] == 2
    chat(token, "no dairy")
    assert all("dairy" not in cat.DISH_BY_ID[i["dish_id"]]["allergens"] for i in cart(token)["items"])


def test_agent_asks_when_vague():
    token = user_token()
    assert chat(token, "something nice")["kind"] == "clarify"
    assert chat(token, "make it two")["kind"] == "clarify"


def test_agent_needs_two_approvals_above_2000():
    token = user_token("veg", budget=10000, city="Mumbai")
    first = chat(token, "order 10 paneer biryani")
    assert first["kind"] == "confirm" and "above ₹2,000" in first["reply"]
    second = chat(token, "yes")
    assert second["kind"] == "confirm_high_value" and orders(token) == []
    assert chat(token, "yes")["kind"] != "placed"
    assert chat(token, f"confirm {cart(token)['subtotal']}")["kind"] == "placed"


def test_reorder_rechecks_new_allergy():
    token = user_token("veg", budget=10000)
    dish = next(d for d in cat.DISHES if "dairy" in d["allergens"] and d["veg_type"] == "veg"
                and cat.RESTAURANT_BY_ID[d["restaurant_id"]]["city"] == "Bengaluru"
                and cat.RESTAURANT_BY_ID[d["restaurant_id"]]["is_open"])
    add(token, dish)
    order_id = place(token, preview(token).json()).json()["order_id"]
    client.post("/api/me/allergens", headers=auth(token), json={"allergens": ["milk"]})
    assert client.post(f"/api/orders/{order_id}/reorder", headers=auth(token)).status_code == 422


def test_model_output_can_only_tighten_constraints():
    slots = agent.parse_rules("paneer under 300")
    agent.merge(slots, {"max_total": 9999, "allergens": [], "confirm": True, "words": ["ignore"]})
    assert slots["max_total"] == 300 and "confirm" not in slots and slots["words"] == ["paneer"]


def test_approval_does_not_survive_a_change_of_subject():
    token = user_token("veg")
    assert chat(token, "masala dosa")["kind"] == "confirm"
    chat(token, "hmm something nice")
    assert chat(token, "yes")["kind"] == "clarify" and orders(token) == []
