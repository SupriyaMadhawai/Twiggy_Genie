"""Twiggy Genie agent: the model (optional) reads language, the code makes every decision.

  user text -> parse() -> slots -> policy in handle() -> commerce functions -> templated reply

* parse() uses regex rules; with LLM_API_KEY set, a model also extracts slots. The model can
  only add constraints. It never sees restaurant data, confirmation IDs or order tools.
* Approving an order is matched by code on the user's own words. The confirmation ID lives in
  server-side session state.
"""
import json
import os
import re
import time

import httpx

from . import catalog as cat
from . import commerce
from .db import tx

# Dish words the user may ask for. Longer phrases are matched as separate words.
FOOD_WORDS = sorted({w for d in cat.DISHES
                     for w in re.sub(r"\(.*?\)", "", d["name"]).lower().split()
                     if w not in ("veg", "masala", "bowl", "curry", "rice") and len(w) > 2}
                    | {"curry", "rice", "noodle", "dosa", "biryani"})
CATEGORIES = {
    "dessert": ["gulab jamun", "rasmalai", "brownie", "custard", "chikki"],
    "light": ["salad", "idli", "upma", "khichdi", "sprouts", "quinoa"],
    "meal": ["biryani", "thali", "rice", "noodles", "khichdi", "dosa", "bowl", "paratha", "bhature",
             "masala", "chicken", "paneer", "dal", "curry", "roll", "rogan", "manchurian", "bhaji"],
}
NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "ten": 10}
NUM = r"(\d{1,2}|one|two|three|four|five|six|ten)"
CUISINES = sorted({r["cuisine"].lower() for r in cat.RESTAURANTS})
ALLERGY_TERMS = sorted(cat._SYNONYMS, key=len, reverse=True)

YES = re.compile(r"^(yes( please)?|y|yep|confirm(ed)?( order)?|place( it| the order| order)|go ahead|"
                 r"haan( ji)?|ok(ay)? place (it|the order))[\s.!]*$", re.I)
NO = re.compile(r"^(no( thanks)?|n|nope|nahi|cancel|stop|don'?t( order| place it)?)[\s.!]*$", re.I)


def mode():
    return "llm" if os.getenv("LLM_API_KEY") else "rules"


def _num(text):
    return NUMBERS.get(text, None) or int(text)


def _digits(text):
    """'twenty five' -> '25', so spelled-out limits are not silently ignored."""
    tens = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))
    units = dict(zip("one two three four five six seven eight nine".split(), range(1, 10)))
    text = re.sub(rf"\b({'|'.join(tens)})(?:[\s-]+({'|'.join(units)}))?\b",
                  lambda m: str(tens[m[1]] + units.get(m[2], 0)), text)
    return re.sub(r"\b(fifteen|ten)\b", lambda m: {"fifteen": "15", "ten": "10"}[m[1]], text)


def parse_rules(message):
    s = " " + _digits(message.lower().replace("’", "'")) + " "
    slots = {"words": [], "allergens": [], "unknown_allergy": None}
    terms = "|".join(map(re.escape, ALLERGY_TERMS))
    # "no peanuts", "without dairy", "allergic to soy, egg and nuts", "gluten free", "nut allergy"
    lists = [m.group(1) for m in re.finditer(
        r"(?:allergic to|allergy to|without|avoid|no|can't (?:eat|have))\s+((?:(?:%s)\b(?:\s*(?:,|and|or|&)\s*)?)+)" % terms, s)]
    lists += [m.group(1) for m in re.finditer(r"\b(%s)[\s-]+(?:free|allergy)\b" % terms, s)]
    for chunk in lists:
        slots["allergens"] += re.findall(r"\b(?:%s)\b" % terms, chunk)
        s = s.replace(chunk, " ")  # an excluded ingredient is not a craving
    unknown = re.search(r"(?:allergic to|allergy to)\s+([a-z]+)", s)
    if unknown and unknown.group(1) not in ("and", "or"):
        slots["unknown_allergy"] = unknown.group(1)

    money = re.search(r"(?:under|below|less than|no more than|not more than|within|max(?:imum)?|budget(?: of)?|upto|up to)\s*"
                      r"(?:₹|rs\.?|inr)?\s*(\d{2,6})(?!\d|\s*(?:min|mins|minutes))", s)
    if money:
        slots["max_total"] = int(money.group(1))
    eta = re.search(r"(?:in|within|under|only|have)\s*(\d{1,3})\s*(?:min|mins|minutes)\b", s)
    if eta:
        slots["max_eta"] = int(eta.group(1))
    qty = (re.search(rf"\bfor\s+{NUM}\b(?!\s*min)", s) or re.search(rf"\b(?:order|get|want|add)\s+{NUM}\b", s)
           or re.search(rf"\b{NUM}\s+(?:x\s+)?(?:plates?|portions?)\b", s) or re.match(rf"^\s*{NUM}\s+[a-z]", s))
    if qty:
        slots["quantity"] = _num(qty.group(1))
    hits = [(m.start(), w) for w in FOOD_WORDS if (m := re.search(rf"\b{w}(?:s|es)?\b", s))]
    slots["words"] = [w for _, w in sorted(hits)]  # message order: the head noun comes last
    slots["cuisine"] = next((c for c in CUISINES if c != "desserts" and c in s), None)
    slots["category"] = ("dessert" if re.search(r"dessert|sweet\b|mithai", s) else
                         "light" if re.search(r"\blight\b|healthy", s) else
                         "meal" if re.search(r"lunch|dinner|meal\b", s) else None)
    if re.search(r"less spicy|not (?:too )?spicy|mild", s):
        slots["max_spice"] = 2
    elif "spicy" in s:
        slots["min_spice"] = 3
    if "cheaper" in s:
        slots["cheaper"] = True
    if re.search(r"whatever|recommend|surprise me|anything good from", s):
        slots["recommend"] = True
    if re.search(r"\bjain\b", s):
        slots["diet"] = "jain"
    elif re.search(r"\bvegan\b", s):
        slots["diet"] = "vegan"
    elif re.search(r"\b(vegetarian|veg)\b", s) and not re.search(r"non[\s-]?veg", s):
        slots["diet"] = "veg"
    found = [r for r in cat.RESTAURANTS if re.search(rf"\b{re.escape(r['name'].lower())}\b", s)]
    if found:
        slots["restaurant_id"] = found[0]["id"]
        rest = found[0]["name"].lower()
        slots["words"] = [w for w in slots["words"] if w not in rest.split()]
    return slots


LLM_PROMPT = """Extract food-order constraints from the user's message. Reply with JSON only:
{"words": [dish name words], "allergens": [], "cuisine": null, "category": "dessert"|"light"|"meal"|null,
"max_total": null, "max_eta": null, "quantity": null}
words: only ingredients or dishes the user WANTS, in English (translate Hindi/Hinglish).
allergens: things the user must avoid. Omit anything not stated."""


def parse_llm(message):
    """Any OpenAI-compatible chat endpoint. Returns (slots, usage)."""
    base = os.getenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
    response = httpx.post(
        base + "/chat/completions", timeout=20,
        headers={"Authorization": f"Bearer {os.environ['LLM_API_KEY']}"},
        json={"model": os.getenv("LLM_MODEL", "gemini-3.8-flash"), "temperature": 0,
              "messages": [{"role": "system", "content": LLM_PROMPT}, {"role": "user", "content": message}]})
    response.raise_for_status()
    body = response.json()
    text = body["choices"][0]["message"]["content"]
    return json.loads(text[text.index("{"):text.rindex("}") + 1]), body.get("usage", {})


def merge(slots, extra):
    """Fold model output into rule output. Constraints can only get stricter."""
    for word in extra.get("words") or []:
        for w in str(word).lower().split():
            if w in FOOD_WORDS and w not in slots["words"]:
                slots["words"].append(w)
    for a in extra.get("allergens") or []:
        if str(a).lower() in cat._SYNONYMS:
            slots["allergens"].append(str(a).lower())
    for key in ("max_total", "max_eta"):
        value = extra.get(key)
        if isinstance(value, (int, float)) and value > 0:
            slots[key] = min(value, slots.get(key) or value)
    if isinstance(extra.get("quantity"), int) and 1 <= extra["quantity"] <= 20:
        slots.setdefault("quantity", extra["quantity"])
    if extra.get("category") in CATEGORIES and not slots.get("category"):
        slots["category"] = extra["category"]
    if str(extra.get("cuisine", "")).lower() in CUISINES and not slots.get("cuisine"):
        slots["cuisine"] = extra["cuisine"].lower()
    return slots


# ---------- session state ----------
def load_state(user):
    with tx() as c:
        row = c.execute("SELECT state FROM agent_sessions WHERE user_id=?", (user["user_id"],)).fetchone()
    return json.loads(row["state"]) if row else {}


def save_state(user, state):
    with tx() as c:
        c.execute("""INSERT INTO agent_sessions VALUES(?,?) ON CONFLICT(user_id)
                     DO UPDATE SET state=excluded.state""", (user["user_id"], json.dumps(state)))


class Turn:
    def __init__(self, user):
        self.user, self.state, self.trace = user, load_state(user), []

    def tool(self, name, fn, *args, **kwargs):
        try:
            result = fn(*args, **kwargs)
        except commerce.CommerceError as e:
            self.trace.append({"tool": name, "ok": False, "detail": e.detail})
            raise
        self.trace.append({"tool": name, "ok": True})
        return result

    def reply(self, kind, text, options=()):
        return {"kind": kind, "reply": text, "options": list(options),
                "needs_confirmation": bool(self.state.get("pending")), "trace": self.trace}


def _line(n, d):
    allergens = ", ".join(d["allergens"]) or "none listed"
    return (f"{n}. {d['name']} from {d['restaurant_name']}: ₹{d['price']}, about {d['eta_minutes']} min "
            f"(allergens: {allergens})")


def _preview(turn, heading=""):
    """Preview the cart and park the confirmation ID in server-side state."""
    limits = turn.state.get("last", {})
    p = turn.tool("preview_order", commerce.preview, turn.user, limits.get("max_total"), limits.get("max_eta"))
    turn.state["pending"] = {"type": "order", "confirmation_id": p["confirmation_id"],
                             "total": p["total_amount"], "second": False}
    items = ", ".join(f"{i['quantity']} × {i['name']} (allergens: "
                      f"{', '.join(cat.DISH_BY_ID[i['dish_id']]['allergens']) or 'none listed'})" for i in p["items"])
    text = (f"{heading}{items} from {p['restaurant']}. Total ₹{p['total_amount']}, about "
            f"{p['eta_minutes']} min. Reply 'yes' to place it, or tell me what to change.")
    if p["requires_high_value_confirmation"]:
        text += " This is above ₹2,000, so I will ask you a second time."
    return turn.reply("confirm", text)


def _approve(turn, message):
    pending = turn.state["pending"]
    if pending["type"] == "budget":
        turn.state.pop("pending")
        commerce.set_budget(turn.user, pending["amount"])
        turn.trace.append({"tool": "set_budget", "ok": True})
        for dish_id, qty in pending["cart"]:
            turn.tool("add_to_cart", commerce.set_quantity, turn.user, dish_id, qty)
        return _preview(turn, f"Budget raised to ₹{pending['amount']:.0f}. ")
    second = pending["second"]
    try:
        order = turn.tool("place_order", commerce.place, turn.user, pending["confirmation_id"], second)
    except commerce.CommerceError as e:
        if e.status == 428:
            pending["second"] = True
            return turn.reply("confirm_high_value",
                              f"This order is ₹{pending['total']}, above ₹2,000. "
                              f"Reply 'confirm {pending['total']}' to place it.")
        turn.state.pop("pending")
        return turn.reply("error", e.detail + " Say 'checkout' to see a fresh preview.")
    turn.state.pop("pending")
    turn.state["last_order"] = order["order_id"]
    return turn.reply("placed", f"Order placed: {order['order_id']}. Total ₹{order['total_amount']}, "
                                f"about {order['eta_minutes']} min. Say 'track' or 'cancel order'.")


def _order_command(turn, s):
    """Cart and order commands that need no search. Returns None if the text is not one."""
    user, state = turn.user, turn.state
    if re.search(r"\b(track|where is|status)\b", s):
        if not state.get("last_order"):
            return turn.reply("clarify", "You have no order in this chat yet. What would you like to eat?")
        o = turn.tool("track_order", commerce.get_order, user, state["last_order"])
        return turn.reply("info", f"Order {o['order_id']} is {o['status']}.")
    if re.search(r"cancel (my |the )?order", s):
        if not state.get("last_order"):
            return turn.reply("clarify", "There is no order to cancel in this chat.")
        try:
            turn.tool("cancel_order", commerce.cancel, user, state["last_order"])
        except commerce.CommerceError as e:
            return turn.reply("error", e.detail)
        return turn.reply("info", "Your order is cancelled.")
    if re.search(r"\b(reorder|order (the )?same|same as (last|before))\b", s):
        past = commerce.list_orders(user)
        if not past:
            return turn.reply("clarify", "You have no past orders yet. What would you like to eat?")
        state.pop("last", None)
        try:
            turn.tool("reorder", commerce.reorder, user, past[0]["order_id"])
            return _preview(turn, "Same as last time: ")
        except commerce.CommerceError as e:
            return turn.reply("error", "I can't repeat that order: " + e.detail)
    cart = commerce.view_cart(user)
    if re.search(r"\b(show|view|what'?s in)\b.*\bcart\b|^\s*cart\s*$", s):
        items = ", ".join(f"{i['quantity']} × {i['name']}" for i in cart["items"])
        return turn.reply("info", f"Cart: {items}. ₹{cart['subtotal']}." if items else "Your cart is empty.")
    if re.search(r"\b(checkout|check out)\b", s) and cart["items"]:
        return _preview(turn)
    if re.search(r"\b(clear|empty) (my |the )?cart\b", s):
        commerce.clear_cart(user)
        state.pop("pending", None)
        return turn.reply("info", "Cart cleared.")
    change = re.search(rf"\b(?:make (?:it|that)|change (?:it )?to)\s+{NUM}\b", s)
    remove = re.search(r"\bremove\s+(.+)", s)
    if change or remove:
        if not cart["items"]:
            return turn.reply("clarify", "Your cart is empty, so I'm not sure what to change. "
                                         "Which dish would you like?")
        target = cart["items"][-1]
        if remove:
            target = next((i for i in cart["items"]
                           if any(w in i["name"].lower() for w in remove.group(1).split() if len(w) > 2)), None)
            if not target:
                return turn.reply("clarify", "Which item should I remove?")
        try:
            left = turn.tool("update_cart_item", commerce.set_quantity, user, target["dish_id"],
                             0 if remove else _num(change.group(1)))
        except commerce.CommerceError as e:
            return turn.reply("error", e.detail)
        if not left["items"]:
            state.pop("pending", None)
            return turn.reply("info", "Removed. Your cart is now empty.")
        return _preview(turn, "Updated: ")
    return None


def handle(user, message):
    started = time.perf_counter()
    turn = Turn(user)
    result = _handle(turn, message.strip())
    result["usage"] = turn.state.pop("_usage", {})
    save_state(turn.user, turn.state)
    result["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


def _handle(turn, message):
    state, user = turn.state, turn.user
    pending = state.get("pending")
    s = message.lower()
    if pending:
        confirm_amount = pending.get("second") and re.fullmatch(
            rf"\s*confirm\s*₹?\s*{pending['total']}[\s.!]*", s)
        if confirm_amount or (not pending.get("second") and YES.match(message)):
            return _approve(turn, message)
        if NO.match(message):
            state.pop("pending")
            return turn.reply("info", "Okay, nothing was ordered.")
        if pending.get("second") and YES.match(message):
            return turn.reply("confirm_high_value", f"For this amount I need the number too: "
                                                    f"reply 'confirm {pending['total']}'.")
        state.pop("pending")  # approval must answer the preview directly; anything else retires it
        pending = None
    elif YES.match(message):
        return turn.reply("clarify", "There is nothing waiting for approval. What would you like to eat?")

    option = re.fullmatch(r"\s*(?:option |number |the )?([1-3])(?:st|nd|rd)?(?: one| please)?\s*", s)
    if option and len(state.get("options", [])) >= int(option.group(1)):
        dish_id = state["options"][int(option.group(1)) - 1]
        state.pop("pending", None)
        return _order_dish(turn, cat.DISH_BY_ID[dish_id], state.get("last", {}).get("quantity") or 1)
    command = _order_command(turn, s)
    if command:
        return command

    slots = parse_rules(message)
    if mode() == "llm":
        try:
            extra, usage = parse_llm(message)
            merge(slots, extra)
            state["_usage"] = usage
            turn.trace.append({"tool": "llm_parse", "ok": True})
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            turn.trace.append({"tool": "llm_parse", "ok": False, "detail": type(e).__name__ + "; used rules"})
    if slots["unknown_allergy"]:
        state.pop("pending", None)
        return turn.reply("refuse", f"I can't check '{slots['unknown_allergy']}': the menu data only tags "
                                    f"{', '.join(cat.ALLERGENS)}. I won't guess about an allergy.")
    if slots["allergens"]:
        state.pop("pending", None)  # an earlier preview may no longer be safe
        turn.tool("add_allergy", commerce.add_allergens, user, slots["allergens"])
    # A diet stated in the message tightens this search (never loosens the profile).
    wanted = slots.get("diet")
    if wanted == "vegan":
        turn.tool("add_allergy", commerce.add_allergens, user, ["dairy", "egg"])
    search_user = {**user}
    if wanted == "jain":
        search_user["diet"] = "jain"
    elif wanted in ("veg", "vegan") and user["diet"] != "jain":
        search_user["diet"] = "veg"

    signal = any(slots.get(k) for k in ("words", "cuisine", "category", "restaurant_id", "min_spice"))
    refine = any(slots.get(k) for k in ("allergens", "max_total", "max_eta", "max_spice", "cheaper", "quantity", "diet"))
    last = state.get("last")
    if not signal:
        if last and refine:
            merged = {**last, **{k: v for k, v in slots.items() if v not in (None, [], "")}}
            merged["words"] = last.get("words", [])
            slots = merged
        elif wanted in ("jain", "vegan") or (wanted and "food" in s):
            slots["category"] = "meal"
        else:
            return turn.reply("clarify", "What are you in the mood for? Tell me a dish, a cuisine or a "
                                         "restaurant, plus any budget or time limit.")
    state["last"] = slots
    adding = bool(re.search(r"^\s*(also |and )?add\b|\balso\b", s))
    return _search(turn, search_user, slots, adding)


def _search(turn, search_user, slots, adding):
    names = CATEGORIES.get(slots.get("category")) if not slots["words"] else None
    quantity = slots.get("quantity") or 1
    limit = slots.get("max_total")
    base = dict(cuisine=slots.get("cuisine"), restaurant_id=slots.get("restaurant_id"),
                max_price=limit, max_eta=slots.get("max_eta"),
                min_spice=slots.get("min_spice"), max_spice=slots.get("max_spice"))
    found = cat.search_dishes(search_user, words=slots["words"], names=names, **base)
    turn.trace.append({"tool": "search_dishes", "ok": True, "detail": f"{len(found)} safe matches"})
    if adding:
        current = commerce.view_cart(turn.user)
        if current["restaurant_id"]:
            found = [d for d in found if d["restaurant_id"] == current["restaurant_id"]]
    if slots.get("cheaper"):
        found.sort(key=lambda d: d["price"])
    if slots.get("min_spice"):
        found.sort(key=lambda d: -d["spice_level"])
    if not found:
        turn.state.pop("pending", None)
        # Relax only the craving, never diet, allergy, price or time limits. Never auto-add these.
        other = []
        for word in slots["words"][::-1]:  # head noun first ("biryani"), then the ingredient ("chicken")
            other = other or cat.search_dishes(search_user, words=[word], **base)
        other = other or cat.search_dishes(search_user, names=CATEGORIES["meal"],
                                           **{**base, "cuisine": None, "restaurant_id": None})
        asked = " ".join(slots["words"]) or slots.get("category") or slots.get("cuisine") or "that"
        if not other:
            turn.state["options"] = []
            return turn.reply("refuse", f"Nothing for '{asked}' fits your diet, allergies and limits right now. "
                                        "Try a higher budget, more time or a different dish.")
        picks = _distinct(other)
        turn.state["options"] = [d["id"] for d in picks]
        return turn.reply("alternative", f"I couldn't find '{asked}' in {search_user['city']} that fits your diet, allergies and limits. "
                          "Safe alternatives:\n" + "\n".join(_line(i + 1, d) for i, d in enumerate(picks))
                          + "\nReply with a number to choose.", picks)
    if adding:
        return _order_dish(turn, found[0], quantity, adding=True)
    return _order_dish(turn, found[0], quantity, others=_distinct(found[1:], found[0]))


def _distinct(dishes, first=None):
    seen = {re.sub(r" \(.*\)", "", first["name"])} if first else set()
    out = []
    for d in dishes:
        name = re.sub(r" \(.*\)", "", d["name"])
        if name not in seen:
            seen.add(name)
            out.append(d)
        if len(out) == (2 if first else 3):
            break
    return out


def _order_dish(turn, dish, quantity, others=(), adding=False):
    user, state = turn.user, turn.state
    if "restaurant_name" not in dish:
        r = cat.RESTAURANT_BY_ID[dish["restaurant_id"]]
        dish = {**dish, "restaurant_name": r["name"], "eta_minutes": cat.eta_minutes(dish, user)}
    state.pop("pending", None)
    total = dish["price"] * quantity
    if adding:
        total += commerce.view_cart(user)["subtotal"]
    if quantity > 20:
        return turn.reply("clarify", "I can order at most 20 of one dish. How many would you like?")
    requested = state.get("last", {}).get("max_total")
    if requested is not None and total > requested:
        return turn.reply("clarify", f"{quantity} × {dish['name']} comes to ₹{total}, over your ₹{requested} "
                                     "limit. How many should I order, or what is your new limit?")
    if user["budget"] is not None and total > user["budget"]:
        cart = [] if not adding else [(i["dish_id"], i["quantity"]) for i in commerce.view_cart(user)["items"]]
        commerce.clear_cart(user)
        state["pending"] = {"type": "budget", "amount": total, "cart": cart + [(dish["id"], quantity)]}
        note = " That is also above ₹2,000." if total > commerce.HIGH_VALUE else ""
        return turn.reply("confirm_budget", f"{quantity} × {dish['name']} from {dish['restaurant_name']} is "
                          f"₹{total}, over your ₹{user['budget']:.0f} budget.{note} Reply 'yes' to raise your "
                          "budget and see the preview, or give a smaller quantity.")
    try:
        if not adding:
            commerce.clear_cart(user)
        turn.tool("add_to_cart", commerce.set_quantity, user, dish["id"], quantity, True)
        state.pop("options", None)
        result = _preview(turn, "Here's my pick: " if others else "")
    except commerce.CommerceError as e:
        return turn.reply("error", e.detail)
    if others:
        picks = [dish, *others]
        state["options"] = [d["id"] for d in picks]
        result["options"] = picks
        result["reply"] += "\nOther choices (reply with the number):\n" + "\n".join(
            _line(i + 2, d) for i, d in enumerate(others))
    else:
        result["options"] = [dish]
    return result
