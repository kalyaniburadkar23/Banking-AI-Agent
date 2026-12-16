"""Banking web app: FastAPI backend that runs the ADK agents and returns
text + structured UI blocks (cards, tables, receipts) built from MCP tool results.

Start with:  python run_web.py   ->  http://127.0.0.1:8080
"""
import json
import os
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import DatabaseSessionService  # noqa: E402
from google.genai import types  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from bank_agents.agent import root_agent  # noqa: E402

APP_NAME = "banking_web"
CUSTOMER_ID = os.getenv("DEFAULT_CUSTOMER_ID", "C001")
CUSTOMER_FACING = {"banking_assistant", "account_agent", "receipt_writer"}
UI_HINT = (
    "The app already shows the figures in visual cards, so answer in 1-2 short "
    "friendly sentences and do not repeat every number."
)
# Only render cards from these agents (skip the internal pre-check calls).
CARD_AUTHORS = {"account_agent", "transfer_executor"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.sessions = DatabaseSessionService(db_url=os.environ["SESSION_DB_URL"])
    app.state.runner = Runner(
        agent=root_agent, app_name=APP_NAME, session_service=app.state.sessions
    )
    yield


app = FastAPI(title="ADK Bank", lifespan=lifespan)


# ------------------------------------------------------------------ helpers
def unwrap(resp):
    """Turn an ADK MCP tool response into plain python data."""
    if not isinstance(resp, dict):
        return resp
    sc = resp.get("structuredContent")
    if sc is not None:
        if isinstance(sc, dict) and set(sc) == {"result"}:
            return sc["result"]
        return sc
    content = resp.get("content")
    if isinstance(content, list):
        items = []
        for c in content:
            text = c.get("text") if isinstance(c, dict) else None
            if text is None:
                continue
            try:
                items.append(json.loads(text))
            except ValueError:
                items.append(text)
        return items[0] if len(items) == 1 else items
    if set(resp) == {"result"}:
        return resp["result"]
    return resp


def as_list(data):
    if data is None:
        return []
    return data if isinstance(data, list) else [data]


def to_block(name: str, data):
    if name == "list_accounts":
        return {"type": "accounts", "items": as_list(data)}
    if name == "get_balance":
        if isinstance(data, dict) and data.get("status") == "rejected":
            return None
        return {"type": "accounts", "items": as_list(data)}
    if name == "list_transactions":
        return {"type": "transactions", "items": as_list(data)}
    if name == "get_daily_transfer_usage":
        return {"type": "limit", "data": data}
    if name == "transfer_funds":
        return {"type": "receipt", "data": data}
    return None


CONFIRM_RE = re.compile(r"\bYES\b")


# API
class ChatIn(BaseModel):
    session_id: str
    message: str


@app.post("/api/session")
async def new_session():
    sid = str(uuid.uuid4())
    await app.state.sessions.create_session(
        app_name=APP_NAME, user_id=CUSTOMER_ID, session_id=sid,
        state={"customer_id": CUSTOMER_ID, "ui_hint": UI_HINT},
    )
    return {"session_id": sid, "customer_id": CUSTOMER_ID}


@app.post("/api/chat")
async def chat(body: ChatIn):
    existing = await app.state.sessions.get_session(
        app_name=APP_NAME, user_id=CUSTOMER_ID, session_id=body.session_id
    )
    if existing is None:
        raise HTTPException(404, "Unknown session - refresh the page.")

    message = types.Content(role="user", parts=[types.Part(text=body.message)])
    texts, blocks = [], []
    try:
        async for event in app.state.runner.run_async(
            user_id=CUSTOMER_ID, session_id=body.session_id, new_message=message
        ):
            if event.author in CARD_AUTHORS:
                for fr in event.get_function_responses():
                    block = to_block(fr.name, unwrap(fr.response))
                    if block:
                        blocks.append(block)
            if event.is_final_response() and event.author in CUSTOMER_FACING:
                if event.content and event.content.parts:
                    t = "".join(p.text or "" for p in event.content.parts).strip()
                    if t:
                        texts.append(t)
    except Exception as exc:  # surface model / MCP / DB problems to the UI
        raise HTTPException(500, f"{type(exc).__name__}: {exc}")

    text = "\n\n".join(texts)
    return {"text": text, "blocks": blocks, "needs_confirm": bool(CONFIRM_RE.search(text))}


@app.get("/")
async def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")
