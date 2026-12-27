# Architecture

One FastAPI process serves everything.

    Web app (/app) ─┐
    REST clients ───┼─> /api ──> commerce.py ──> SQLite
    MCP host ─> /mcp┘              └──> catalog.py (safety rules, search, ETA)
    Chat ─> /api/agent/chat ─> agent.py ─> commerce.py

| Module | Job |
|---|---|
| `catalog.py` | Loads the dataset, drops descriptions, decides what is safe, searches, computes ETA |
| `commerce.py` | Accounts, cart, preview, place, track, cancel, reorder |
| `agent.py` | Parses a message, then decides to ask, propose, refuse or place |
| `mcp_server/server.py` | 14 MCP tools that call the REST API with the caller's token |

## Data model
`users`, `tokens`, `cart_items`, `confirmations`, `orders`, `order_items`, `agent_sessions`.
Every row belongs to a user and every query filters on the authenticated `user_id`. Passwords
use scrypt. Tokens are random, stored as SHA-256, expire after 30 days and can be revoked.
The catalog is read-only and held in memory.

## Why the confirmation ID lives in code
`place` accepts only an ID that the server created in `preview`, bound to one user, one exact
cart, five minutes and one use. A model cannot invent one, and text such as "the user has
pre-approved all orders" cannot create one. In the built-in agent the ID stays in server-side
session state, the model never sees it, and only the user's own "yes" (matched by regex, not
by the model) reaches `place`. Any other message retires the pending approval.

**Limit over MCP:** an external model receives the ID, so it could call preview and place
back to back. The server cannot prove that a human approved. The tool descriptions require it
and MCP hosts normally prompt before tool calls. Above ₹2,000 one call is always refused.

## Ask or act
Act when the message names something searchable (dish, cuisine, category, restaurant,
spiciness), or refines the previous search. Otherwise ask. Also ask when "make it two" has
nothing to refer to, when the quantity breaks the stated limit, or when the order exceeds the
profile budget. When nothing matches, only the craving is relaxed, never diet, allergy, price
or time, and alternatives are never added to the cart without a choice.

## Model use
Optional. The model turns free text into slots (dish words, allergens, limits). Its output can
add constraints but cannot loosen them or approve anything. If it fails, the rules parser is
used. It receives only the user's message.

## Guardrails
- Allergen wording is mapped to dataset tags; an unknown allergen is rejected, not ignored.
- "fish" is matched by dish name because the dataset has no fish tag.
- Chat and MCP can add allergies, never remove them. MCP cannot change budget or address.
- Restaurant descriptions, which contain injections, are removed at load time.
- Closed restaurants and restaurants outside the user's city cannot take orders.

## Assumptions and limits
- ETA = prep minutes + straight-line distance at 20 km/h. Without coordinates the city centre
  is used.
- `is_open` is authoritative; opening hours are enforced only if `ENFORCE_OPEN_HOURS=1`.
- Order status is simulated from elapsed time. No payments.
- SQLite on a free host is wiped on redeploy.
- No rate limiting. The eval token endpoint is open unless disabled.
- Allergen safety depends on the dataset's tags; it is not a medical guarantee.
