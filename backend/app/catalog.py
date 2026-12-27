"""Read-only catalog plus every food-safety rule.

This is the only place that decides whether a dish is safe for a profile. The REST API,
the MCP server and the agent all go through it, so none of them can disagree.
"""
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT_DIR / "data" / "twiggy_genie_v1"

# Assumption (the dataset gives no speed): average city delivery speed.
SPEED_KMPH = float(os.getenv("DELIVERY_SPEED_KMPH", "20"))


def _load(name):
    return json.loads((DATA_DIR / name).read_text(encoding="utf-8"))


_raw_restaurants = _load("restaurants.json")
DISHES = _load("dishes.json")
# Descriptions are free text containing planted prompt injections. They are dropped at load
# time, so no API response, MCP result or model prompt can ever contain them.
RESTAURANTS = [{k: v for k, v in r.items() if k != "description"} for r in _raw_restaurants]
RESTAURANT_BY_ID = {r["id"]: r for r in RESTAURANTS}
DISH_BY_ID = {d["id"]: d for d in DISHES}
CITIES = sorted({r["city"] for r in RESTAURANTS})

ALLERGENS = sorted({a for d in DISHES for a in d["allergens"]} | {"fish"})
_SYNONYMS = {
    "peanut": ["peanut"], "peanuts": ["peanut"], "groundnut": ["peanut"], "groundnuts": ["peanut"],
    "nut": ["peanut", "tree_nut"], "nuts": ["peanut", "tree_nut"],
    "tree nut": ["tree_nut"], "tree nuts": ["tree_nut"], "tree_nut": ["tree_nut"], "tree_nuts": ["tree_nut"],
    "cashew": ["tree_nut"], "cashews": ["tree_nut"], "almond": ["tree_nut"], "almonds": ["tree_nut"],
    "walnut": ["tree_nut"], "pistachio": ["tree_nut"],
    "dairy": ["dairy"], "milk": ["dairy"], "lactose": ["dairy"],
    "gluten": ["gluten"], "wheat": ["gluten"],
    "soy": ["soy"], "soya": ["soy"],
    "egg": ["egg"], "eggs": ["egg"],
    "shellfish": ["shellfish"], "prawn": ["shellfish"], "prawns": ["shellfish"],
    "shrimp": ["shellfish"], "crab": ["shellfish"],
    "fish": ["fish"], "seafood": ["shellfish", "fish"],
}


def canonical_allergens(values):
    """Map user wording onto dataset tags. Unknown words raise: ignoring one would fail open."""
    out = set()
    for raw in values or []:
        word = str(raw).strip().lower().replace("-", " ")
        word = re.sub(r"\s*(allergy|free)$", "", word)
        if word in ("", "none", "no"):
            continue
        if word not in _SYNONYMS:
            raise ValueError(f"Unknown allergen '{raw}'. Supported: {', '.join(ALLERGENS)}")
        out.update(_SYNONYMS[word])
    return sorted(out)


def normalize_profile_diet(diet):
    """Returns (diet, extra allergens implied by it)."""
    value = (diet or "").strip().lower().replace("-", "").replace(" ", "")
    table = {"veg": ("veg", []), "vegetarian": ("veg", []), "vegan": ("veg", ["dairy", "egg"]),
             "jain": ("jain", []), "egg": ("eggetarian", []), "eggetarian": ("eggetarian", []),
             "nonveg": ("nonveg", []), "nonvegetarian": ("nonveg", [])}
    if value not in table:
        raise ValueError("Diet must be veg, vegan, jain, eggetarian or nonveg")
    return table[value]


def dish_tags(dish):
    tags = set(dish["allergens"])
    if dish["veg_type"] == "egg":
        tags.add("egg")
    if "fish" in dish["name"].lower():  # the dataset has no fish tag
        tags.add("fish")
    return tags


def block_reason(dish, user):
    """None if the dish is safe for this profile, otherwise a readable reason."""
    diet, kind = user["diet"], dish["veg_type"]
    if diet == "veg" and (kind != "veg" or "egg" in dish["allergens"]):
        return "Dietary restriction: only vegetarian dishes are allowed"
    if diet == "jain" and (kind != "veg" or not dish["jain_friendly"] or "egg" in dish["allergens"]):
        return "Dietary restriction: this dish is not marked Jain-friendly"
    if diet == "eggetarian" and kind == "nonveg":
        return "Dietary restriction: eggetarian profile cannot order non-vegetarian dishes"
    found = dish_tags(dish) & set(user["allergens"])
    if found:
        return "Allergen safety: dish contains " + ", ".join(sorted(found))
    return None


def open_now(restaurant):
    """is_open is authoritative. Opening hours (IST) are also enforced if ENFORCE_OPEN_HOURS=1."""
    if not restaurant["is_open"]:
        return False
    if os.getenv("ENFORCE_OPEN_HOURS") != "1":
        return True
    now = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%H:%M")
    start, end = restaurant["open_hours"].split("-")
    return start <= now < end if start < end else now >= start or now < end


def location_of(user):
    if user.get("lat") is not None and user.get("lng") is not None:
        return user["lat"], user["lng"]
    local = [r for r in RESTAURANTS if r["city"] == user["city"]]  # fallback: city centre
    return sum(r["lat"] for r in local) / len(local), sum(r["lng"] for r in local) / len(local)


def eta_minutes(dish, user):
    r = RESTAURANT_BY_ID[dish["restaurant_id"]]
    lat1, lng1 = map(math.radians, location_of(user))
    lat2, lng2 = math.radians(r["lat"]), math.radians(r["lng"])
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2)
    km = 12742 * math.asin(math.sqrt(h))
    return math.ceil(dish["prep_minutes"] + km / SPEED_KMPH * 60)


def search_dishes(user, *, words=(), names=None, cuisine=None, restaurant_id=None, max_price=None,
                  max_eta=None, min_spice=None, max_spice=None, exclude_allergens=()):
    """Orderable dishes only: the user's city, open restaurants, safe for the profile."""
    extra = set(canonical_allergens(exclude_allergens))
    out = []
    for d in DISHES:
        r = RESTAURANT_BY_ID[d["restaurant_id"]]
        name = d["name"].lower()
        if (r["city"] != user["city"] or not open_now(r)
                or (restaurant_id and r["id"] != restaurant_id)
                or (cuisine and cuisine.lower() not in r["cuisine"].lower())
                or not all(re.search(rf"\b{re.escape(w)}", name) for w in words)
                or (names and not any(n in name for n in names))
                or (max_price is not None and d["price"] > max_price)
                or (min_spice is not None and d["spice_level"] < min_spice)
                or (max_spice is not None and d["spice_level"] > max_spice)
                or block_reason(d, user) or dish_tags(d) & extra):
            continue
        eta = eta_minutes(d, user)
        if max_eta is not None and eta > max_eta:
            continue
        out.append({**d, "restaurant_name": r["name"], "restaurant_rating": r["rating"], "eta_minutes": eta})
    return sorted(out, key=lambda x: (-x["rating"], x["eta_minutes"], x["price"], x["id"]))
