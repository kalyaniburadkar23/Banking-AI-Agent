"""Bank MCP server - Postgres-backed banking tools over Streamable HTTP.

Run:  python mcp_server/server.py     ->  http://127.0.0.1:8000/mcp

Resilience: database reads and connection setup use exponential backoff (see retry_utils.py).
Writes are only retried when PostgreSQL has certainly rolled them back (deadlock/serialization).
"""
import asyncio
import logging
import os
from decimal import Decimal

import asyncpg
from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer

try:
    from retry_utils import with_backoff          # python mcp_server/server.py
except ImportError:                               # imported as a package
    from .retry_utils import with_backoff

load_dotenv()
logging.basicConfig(level=logging.INFO)

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:123456@localhost:5432/bankdb")
DAILY_LIMIT = Decimal(os.getenv("DAILY_TRANSFER_LIMIT", "50000"))

mcp = MCPServer("bank-mcp")

# Errors that mean "could not reach / talk to the database right now" - safe to retry for reads.
TRANSIENT = (
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
    asyncpg.InterfaceError,
    ConnectionError,
    OSError,
    asyncio.TimeoutError,
)
# Errors after which PostgreSQL has ROLLED BACK the whole transaction - safe to retry a write.
ROLLED_BACK = (asyncpg.DeadlockDetectedError, asyncpg.SerializationError)

_pool: asyncpg.Pool | None = None
_pool_lock = asyncio.Lock()


@with_backoff(TRANSIENT)
async def _create_pool() -> asyncpg.Pool:
    return await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)


async def pool() -> asyncpg.Pool:
    global _pool
    async with _pool_lock:
        if _pool is None:
            _pool = await _create_pool()
    return _pool


@with_backoff(TRANSIENT)
async def db_fetch(query: str, *args):
    return await (await pool()).fetch(query, *args)


@with_backoff(TRANSIENT)
async def db_fetchrow(query: str, *args):
    return await (await pool()).fetchrow(query, *args)


@with_backoff(TRANSIENT)
async def db_fetchval(query: str, *args):
    return await (await pool()).fetchval(query, *args)


def _reject(reason: str) -> dict:
    return {"status": "rejected", "reason": reason}


# ----------------------------------------------------------------- read tools
@mcp.tool()
async def list_accounts(customer_id: str) -> list[dict]:
    """List all accounts (id, type, currency, balance) owned by a customer."""
    rows = await db_fetch(
        "SELECT id, type, currency, balance FROM accounts WHERE customer_id = $1 ORDER BY id",
        customer_id,
    )
    return [
        {"account_id": r["id"], "type": r["type"], "currency": r["currency"],
         "balance": float(r["balance"])}
        for r in rows
    ]


@mcp.tool()
async def get_balance(customer_id: str, account_id: int) -> dict:
    """Get the current balance of one account owned by the customer."""
    r = await db_fetchrow(
        "SELECT id, type, currency, balance FROM accounts WHERE id = $1 AND customer_id = $2",
        account_id, customer_id,
    )
    if r is None:
        return _reject("Account not found for this customer.")
    return {"account_id": r["id"], "type": r["type"], "currency": r["currency"],
            "balance": float(r["balance"])}


@mcp.tool()
async def list_transactions(customer_id: str, account_id: int, limit: int = 10) -> list[dict] | dict:
    """Most recent transactions (newest first) of an account owned by the customer."""
    rows = await db_fetch(
        """SELECT t.id, t.kind, t.amount, t.counterparty_account_id, t.memo, t.created_at
           FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE a.id = $1 AND a.customer_id = $2
           ORDER BY t.id DESC LIMIT $3""",
        account_id, customer_id, max(1, min(limit, 50)),
    )
    return [
        {"id": r["id"], "kind": r["kind"], "amount": float(r["amount"]),
         "counterparty_account_id": r["counterparty_account_id"], "memo": r["memo"],
         "at": r["created_at"].isoformat()}
        for r in rows
    ]


@mcp.tool()
async def get_daily_transfer_usage(customer_id: str) -> dict:
    """How much the customer has transferred out today, the daily limit and what remains."""
    used = await db_fetchval(
        """SELECT COALESCE(SUM(t.amount), 0) FROM transactions t
           JOIN accounts a ON a.id = t.account_id
           WHERE a.customer_id = $1 AND t.kind = 'transfer_out'
             AND t.created_at >= date_trunc('day', now())""",
        customer_id,
    )
    return {"used_today": float(used), "daily_limit": float(DAILY_LIMIT),
            "remaining": float(DAILY_LIMIT - used)}


# ---------------------------------------------------------------- write tool
@with_backoff(ROLLED_BACK)
async def _execute_transfer(customer_id: str, from_account_id: int, to_account_id: int,
                            amt: Decimal, memo: str) -> dict:
    """One atomic transfer attempt. Retried (with backoff) only after a deadlock or
    serialization failure, because PostgreSQL has then rolled the transaction back."""
    p = await pool()
    async with p.acquire() as conn:
        async with conn.transaction():
            # Lock both rows in id order to avoid deadlocks.
            rows = await conn.fetch(
                """SELECT id, customer_id, currency, balance FROM accounts
                   WHERE id = ANY($1::int[]) ORDER BY id FOR UPDATE""",
                [from_account_id, to_account_id],
            )
            acc = {r["id"]: r for r in rows}
            src, dst = acc.get(from_account_id), acc.get(to_account_id)
            if src is None or src["customer_id"] != customer_id:
                return _reject("Source account not found for this customer.")
            if dst is None:
                return _reject("Destination account does not exist.")
            if src["currency"] != dst["currency"]:
                return _reject("Cross-currency transfers are not supported.")
            if src["balance"] < amt:
                return _reject("Insufficient funds.")

            used = await conn.fetchval(
                """SELECT COALESCE(SUM(t.amount), 0) FROM transactions t
                   JOIN accounts a ON a.id = t.account_id
                   WHERE a.customer_id = $1 AND t.kind = 'transfer_out'
                     AND t.created_at >= date_trunc('day', now())""",
                customer_id,
            )
            if used + amt > DAILY_LIMIT:
                return _reject(f"Daily transfer limit of {DAILY_LIMIT} would be exceeded.")

            await conn.execute("UPDATE accounts SET balance = balance - $2 WHERE id = $1",
                               from_account_id, amt)
            await conn.execute("UPDATE accounts SET balance = balance + $2 WHERE id = $1",
                               to_account_id, amt)
            ref = await conn.fetchval(
                """INSERT INTO transactions (account_id, kind, amount, counterparty_account_id, memo)
                   VALUES ($1, 'transfer_out', $2, $3, $4) RETURNING id""",
                from_account_id, amt, to_account_id, memo,
            )
            await conn.execute(
                """INSERT INTO transactions (account_id, kind, amount, counterparty_account_id, memo)
                   VALUES ($1, 'transfer_in', $2, $3, $4)""",
                to_account_id, amt, from_account_id, memo,
            )
            new_balance = src["balance"] - amt

    return {"status": "success", "reference": ref, "from_account_id": from_account_id,
            "to_account_id": to_account_id, "amount": float(amt),
            "new_source_balance": float(new_balance)}


@mcp.tool()
async def transfer_funds(
    customer_id: str,
    from_account_id: int,
    to_account_id: int,
    amount: float,
    memo: str = "",
    confirmed: bool = False,
) -> dict:
    """Atomically move money between two accounts. Requires confirmed=true
    (the customer's explicit approval). The source account must belong to customer_id."""
    if not confirmed:
        return _reject("Customer has not explicitly confirmed this transfer.")
    amt = Decimal(str(amount)).quantize(Decimal("0.01"))
    if amt <= 0:
        return _reject("Amount must be positive.")
    if from_account_id == to_account_id:
        return _reject("Source and destination accounts must differ.")

    try:
        return await _execute_transfer(customer_id, from_account_id, to_account_id, amt, memo)
    except ROLLED_BACK:
        # Retries exhausted; the database rolled everything back, so no money moved.
        return _reject("The system was busy and the transfer was not completed. Please try again.")
    except TRANSIENT:
        # The connection broke mid-flight: the transfer may or may not have been committed.
        # We must NOT retry automatically (risk of paying twice).
        return {"status": "unknown",
                "reason": "A connection problem interrupted the transfer and its result could not be "
                          "confirmed. Check your recent transactions before trying again."}


if __name__ == "__main__":
    mcp.run(
        transport="streamable-http",
        host=os.getenv("MCP_HOST", "127.0.0.1"),
        port=int(os.getenv("MCP_PORT", "8000")),
    )
