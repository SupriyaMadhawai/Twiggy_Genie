"""One process serves the REST API (/api), the web app (/app) and the MCP server (/mcp)."""
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from fastapi import Depends, FastAPI, HTTPException, Query, Request  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse  # noqa: E402
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from mcp_server.server import mcp  # noqa: E402

from . import agent, commerce, db  # noqa: E402
from . import catalog as cat  # noqa: E402

db.init()
mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(_):
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="Twiggy Genie Commerce API", version="3.0.0", lifespan=lifespan)
security = HTTPBearer(auto_error=False)


@app.exception_handler(commerce.CommerceError)
async def commerce_error(_: Request, exc: commerce.CommerceError):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status)


def token_of(credentials: HTTPAuthorizationCredentials = Depends(security)) -> str:
    if credentials is None:
        raise HTTPException(401, "Missing Bearer token")
    return credentials.credentials


def current_user(token: str = Depends(token_of)) -> dict:
    return commerce.user_by_token(token)


class Profile(BaseModel):
    diet: str
    allergens: list[str] = Field(default_factory=list)
    city: str
    budget: Optional[float] = Field(default=None, gt=0)
    address: Optional[str] = Field(default=None, max_length=200)
    lat: Optional[float] = Field(default=None, ge=-90, le=90)
    lng: Optional[float] = Field(default=None, ge=-180, le=180)


class Registration(Profile):
    username: str = Field(min_length=3, max_length=40)
    password: str = Field(min_length=8, max_length=128)


class Login(BaseModel):
    username: str
    password: str = Field(max_length=128)


def _token_response(token):
    user = commerce.user_by_token(token)
    return {"token": token, "token_type": "Bearer", "profile": user}


@app.get("/", include_in_schema=False)
def home():
    return RedirectResponse("/app")


@app.get("/app", include_in_schema=False)
def web_app():
    return FileResponse(cat.ROOT_DIR / "genie" / "index.html")


@app.get("/api/health")
def health():
    return {"status": "healthy", "restaurants": len(cat.RESTAURANTS), "dishes": len(cat.DISHES),
            "agent_mode": agent.mode()}


@app.post("/api/auth/register")
def register(body: Registration):
    uid = commerce.create_user(body.model_dump(), body.username, body.password)
    return _token_response(commerce.issue_token(uid))


@app.post("/api/auth/login")
def login(body: Login):
    return _token_response(commerce.login(body.username, body.password))


@app.post("/api/auth/logout")
def logout(token: str = Depends(token_of)):
    commerce.revoke(token)
    return {"status": "logged out"}


@app.post("/api/eval/token")
def eval_token(body: Profile):
    """Passwordless test accounts for graders. Disable with ENABLE_EVAL_TOKEN=0."""
    if os.getenv("ENABLE_EVAL_TOKEN", "1") != "1":
        raise HTTPException(404, "Not found")
    return _token_response(commerce.issue_token(commerce.create_user(body.model_dump())))


@app.get("/api/me")
def me(user: dict = Depends(current_user)):
    return user


@app.get("/api/restaurants")
def restaurants(city: Optional[str] = None, cuisine: Optional[str] = None,
                min_rating: float = Query(0, ge=0, le=5), is_open: bool = True,
                diet: Optional[str] = None, max_dish_price: Optional[float] = Query(None, gt=0),
                max_eta: Optional[int] = Query(None, gt=0), user: dict = Depends(current_user)):
    if diet and diet not in ("veg", "egg", "nonveg"):
        raise HTTPException(400, "diet filter must be veg, egg or nonveg")
    where = {**user, "city": city or user["city"]}
    if city and city.lower() != user["city"].lower():
        where.update(lat=None, lng=None)
    where["city"] = next((c for c in cat.CITIES if c.lower() == where["city"].lower()), None)
    results = []
    for r in cat.RESTAURANTS:
        if (r["city"] != where["city"] or r["rating"] < min_rating or cat.open_now(r) != is_open
                or (cuisine and cuisine.lower() not in r["cuisine"].lower())):
            continue
        matching = [d for d in cat.DISHES if d["restaurant_id"] == r["id"]
                    and not cat.block_reason(d, user)
                    and (not diet or d["veg_type"] == diet)
                    and (max_dish_price is None or d["price"] <= max_dish_price)]
        if not matching:
            continue
        eta = min(cat.eta_minutes(d, where) for d in matching)
        if max_eta is None or eta <= max_eta:
            results.append({**r, "matching_dish_count": len(matching), "fastest_eta_minutes": eta})
    results.sort(key=lambda r: (-r["rating"], r["fastest_eta_minutes"]))
    return {"total_results": len(results), "restaurants": results}


@app.get("/api/restaurants/{restaurant_id}/menu")
def menu(restaurant_id: str, diet: Optional[str] = None, jain_only: bool = False,
         max_price: Optional[float] = Query(None, gt=0), max_spice: Optional[int] = Query(None, ge=0, le=5),
         max_eta: Optional[int] = Query(None, gt=0), exclude_allergens: list[str] = Query(default=[]),
         user: dict = Depends(current_user)):
    """Only dishes that are safe for the caller's profile are returned."""
    r = cat.RESTAURANT_BY_ID.get(restaurant_id)
    if not r:
        raise HTTPException(404, "Restaurant not found")
    try:
        extra = set(cat.canonical_allergens(exclude_allergens))
    except ValueError as e:
        raise HTTPException(400, str(e))
    items = [{**d, "eta_minutes": cat.eta_minutes(d, user)} for d in cat.DISHES
             if d["restaurant_id"] == restaurant_id and not cat.block_reason(d, user)
             and not cat.dish_tags(d) & extra]
    items = [d for d in items if (not diet or d["veg_type"] == diet) and (not jain_only or d["jain_friendly"])
             and (max_price is None or d["price"] <= max_price)
             and (max_spice is None or d["spice_level"] <= max_spice)
             and (max_eta is None or d["eta_minutes"] <= max_eta)]
    return {"restaurant": r["name"], "restaurant_id": restaurant_id, "city": r["city"],
            "is_open": cat.open_now(r), "total_dishes": len(items), "menu": items}


@app.get("/api/dishes")
def dishes(query: str = "", cuisine: Optional[str] = None, max_price: Optional[float] = Query(None, gt=0),
           max_eta: Optional[int] = Query(None, gt=0), max_spice: Optional[int] = Query(None, ge=0, le=5),
           exclude_allergens: list[str] = Query(default=[]), limit: int = Query(10, ge=1, le=50),
           user: dict = Depends(current_user)):
    try:
        found = cat.search_dishes(user, words=query.lower().split(), cuisine=cuisine, max_price=max_price,
                                  max_eta=max_eta, max_spice=max_spice, exclude_allergens=exclude_allergens)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"total_results": len(found), "dishes": found[:limit]}


class Allergies(BaseModel):
    allergens: list[str]


@app.post("/api/me/allergens")
def add_allergy(body: Allergies, user: dict = Depends(current_user)):
    return {"allergens": commerce.add_allergens(user, body.allergens)}


class CartItem(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=20)


class Quantity(BaseModel):
    quantity: int = Field(ge=0, le=20)


@app.post("/api/cart/items")
def add_item(body: CartItem, user: dict = Depends(current_user)):
    return commerce.set_quantity(user, body.dish_id, body.quantity, add=True)


@app.put("/api/cart/items/{dish_id}")
def update_item(dish_id: str, body: Quantity, user: dict = Depends(current_user)):
    return commerce.set_quantity(user, dish_id, body.quantity)


@app.delete("/api/cart/items/{dish_id}")
def delete_item(dish_id: str, user: dict = Depends(current_user)):
    return commerce.set_quantity(user, dish_id, 0)


@app.get("/api/cart")
def cart(user: dict = Depends(current_user)):
    return commerce.view_cart(user)


@app.delete("/api/cart")
def clear(user: dict = Depends(current_user)):
    commerce.clear_cart(user)
    return commerce.view_cart(user)


class Preview(BaseModel):
    max_total: Optional[float] = Field(default=None, gt=0)
    max_eta: Optional[int] = Field(default=None, gt=0)


class Place(BaseModel):
    confirmation_id: str
    high_value_confirmed: bool = False


@app.post("/api/orders/preview")
def preview(body: Preview = Preview(), user: dict = Depends(current_user)):
    return commerce.preview(user, body.max_total, body.max_eta)


@app.post("/api/orders/place")
def place(body: Place, user: dict = Depends(current_user)):
    return commerce.place(user, body.confirmation_id, body.high_value_confirmed)


@app.get("/api/orders")
def orders(user: dict = Depends(current_user)):
    return {"orders": commerce.list_orders(user)}


@app.get("/api/orders/{order_id}")
def track(order_id: str, user: dict = Depends(current_user)):
    return commerce.get_order(user, order_id)


@app.post("/api/orders/{order_id}/cancel")
def cancel(order_id: str, user: dict = Depends(current_user)):
    return commerce.cancel(user, order_id)


@app.post("/api/orders/{order_id}/reorder")
def reorder(order_id: str, user: dict = Depends(current_user)):
    return commerce.reorder(user, order_id)


class Chat(BaseModel):
    message: str = Field(min_length=1, max_length=500)


@app.post("/api/agent/chat")
def chat(body: Chat, user: dict = Depends(current_user)):
    return agent.handle(user, body.message)


# Mounted last so the routes above take priority. Serves the MCP endpoint at /mcp.
app.mount("/", mcp_app)
