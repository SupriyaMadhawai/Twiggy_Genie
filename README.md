# 🌿 Twiggy Genie

Food ordering by chat or by MCP, with diet, allergy and budget rules enforced in code.

## Run

    python -m venv .venv
    .venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
    pip install -r requirements.txt
    uvicorn backend.app.main:app --port 8000

On Windows, double-clicking `run_backend.bat` does the same.

| URL | What |
|---|---|
| http://127.0.0.1:8000/app | Web app |
| http://127.0.0.1:8000/docs | REST API reference |
| http://127.0.0.1:8000/mcp | MCP endpoint (Streamable HTTP) |

## Model (optional)
Without a key, the chat uses a rules parser. To use a model, copy `.env.example` to `.env`
and set `LLM_API_KEY`. `/api/health` shows `agent_mode`.

## Connect an MCP client
Get a token:

    curl -X POST http://127.0.0.1:8000/api/eval/token -H "Content-Type: application/json" \
      -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":1000}'

Point the client at `/mcp` with the header `Authorization: Bearer <token>`. With the server
running, `python scripts/mcp_check.py` runs a full order through the official MCP client.

## Test and evaluate

    python -m pytest -q
    python evaluations/run_eval.py

Results and failures: [evaluations/README.md](evaluations/README.md).
Design decisions and limits: [ARCHITECTURE.md](ARCHITECTURE.md).


