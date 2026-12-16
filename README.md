# Banking Agent - Google ADK + MCP + Postgres (no Docker)

| Piece | Tech |
|---|---|
| Agents / orchestration | Google ADK - `LlmAgent` router, `SequentialAgent` + `ParallelAgent` workflow |
| Tools | Custom MCP server (MCPServer, Streamable HTTP) used via ADK `McpToolset` |
| Sessions | ADK `DatabaseSessionService` on Postgres |
| Data | Local Postgres (customers, accounts, transactions) via asyncpg |
| Responses | Gemini-generated (`MODEL` in `.env`) |

## Setup (Windows PowerShell, in the project folder)

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env        # then put your GOOGLE_API_KEY in .env
```

## Database (pgAdmin)

1. pgAdmin > Databases > Create > Database... > name `bankdb`
2. Open `bankdb` > Tools > Query Tool > open `db/bankdb.sql` > Execute (F5)
3. Check: `SELECT * FROM accounts;` returns 1001, 1002, 2001.

(Prefer no pgAdmin? `python load_db.py` does steps 1-2.)
Postgres user/password are set in `.env` (default `postgres` / `123456`).

## Run (two PowerShell windows, both with the venv activated)

```powershell
python mcp_server\server.py     # window 1 - leave open
python main.py                  # window 2 - chat
```

Try: `show my accounts`, `last 5 transactions on 1001`,
`transfer 2000 from 1001 to 2001 for rent` -> `YES`.
Resume a chat: `python main.py <session_id>`.

Web app (cards, tables, receipts): `python run_web.py` -> http://127.0.0.1:8080
(MCP server must be running in the other window.)

Dev UI (debug only): copy `.env` to `bank_agents\.env`, then
`adk web --session_service_uri "postgresql+asyncpg://postgres:123456@localhost:5432/bankdb"`

## Production hardening (not in the demo)
- Real authentication; derive customer identity on the MCP server from a verified token.
- Hard human confirmation (ADK tool confirmation) before `transfer_funds`.
- Idempotency keys, audit logging, integer minor units for money.
