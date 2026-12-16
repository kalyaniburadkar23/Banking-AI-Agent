import os
from typing import Optional

from google.adk.agents import LlmAgent
from google.adk import Workflow
# from google.adk.agents import LlmAgent, ParallelAgent, SequentialAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.models import Gemini
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.genai import types
from pydantic import BaseModel
from google.adk.workflow import START, JoinNode

MODEL = os.getenv("MODEL", "gemini-3.8-flash")
MCP_URL = os.getenv("BANK_MCP_URL", "http://localhost:8000/mcp")

# Exponential backoff for Gemini calls: waits ~1s, 2s, 4s, 8s ... (max 30s) with jitter,
# retrying only on temporary errors (rate limit 429, timeouts, 5xx).
LLM = Gemini(
    model=MODEL,
    retry_options=types.HttpRetryOptions(
        attempts=int(os.getenv("LLM_RETRY_ATTEMPTS", "5")),
        initial_delay=float(os.getenv("LLM_RETRY_INITIAL_DELAY", "1.0")),
        max_delay=float(os.getenv("LLM_RETRY_MAX_DELAY", "30")),
        exp_base=2.0,
        jitter=1.0,
        http_status_codes=[408, 429, 500, 502, 503, 504],
    ),
)


def bank_tools(names: list[str]) -> McpToolset:
    """One MCP connection per agent, exposing only the tools that agent may use."""
    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(url=MCP_URL),
        tool_filter=names,
    )


class TransferPlan(BaseModel):
    from_account_id: int
    to_account_id: int
    amount: float
    memo: str = ""


# ------------------------------------------------------------ read-only agent
account_agent = LlmAgent(
    name="account_agent",
    model=MODEL,
    description="Answers questions about the customer's accounts: list, balances, recent transactions.",
    instruction="""You are a retail-banking account specialist.
        The authenticated customer id is {customer_id}. Always pass it as customer_id to tools.
        Use the tools to answer; never guess balances. Format money with the currency.
        You cannot move money - if asked, say the transfer assistant handles that.
        For questions about the daily transfer/debit limit, call get_daily_transfer_usage.
        {ui_hint?}""",
    tools=[bank_tools(["list_accounts", "get_balance", "list_transactions", "get_daily_transfer_usage"])],
)

# ---------------------------------------------------------- transfer workflow
transfer_planner = LlmAgent(
    name="transfer_planner",
    model=MODEL,
    description="Extracts the confirmed transfer details from the conversation.",
    instruction="""Extract the transfer the customer just confirmed in this conversation:
                source account id, destination account id, amount and an optional short memo.""",
    output_schema=TransferPlan,
    output_key="transfer_plan",
)

funds_check = LlmAgent(
    name="funds_check",
    model=MODEL,
    description="Verifies the source account has enough balance.",
    instruction="""Transfer plan: {transfer_plan}
                Customer id: {customer_id}
                Call get_balance for the source account. Reply with exactly one line:
                'PASS: balance <x> covers <amount>'  or  'FAIL: <reason>'.""",
    tools=[bank_tools(["get_balance"])],
    output_key="funds_check",
)

limit_check = LlmAgent(
    name="limit_check",
    model=MODEL,
    description="Verifies the transfer fits within today's remaining limit.",
    instruction="""Transfer plan: {transfer_plan}
                Customer id: {customer_id}
                Call get_daily_transfer_usage. Reply with exactly one line:
                'PASS: <remaining> remaining today'  or  'FAIL: <reason>'.""",
    tools=[bank_tools(["get_daily_transfer_usage"])],
    output_key="limit_check",
)

# pre_checks = ParallelAgent(
#     name="pre_checks",
#     description="Runs funds and limit checks concurrently.",
#     sub_agents=[funds_check, limit_check],
# )


transfer_executor = LlmAgent(
    name="transfer_executor",
    model=MODEL,
    description="Executes the transfer only when every pre-check passed.",
    instruction="""Transfer plan: {transfer_plan}
        Funds check: {funds_check}
        Limit check: {limit_check}
        Customer id: {customer_id}

        If either check starts with FAIL, do NOT call any tool; reply 'NOT EXECUTED: <reason>'.
        Otherwise call transfer_funds once with the plan's fields, customer_id and confirmed=true
        (this workflow only starts after the customer explicitly confirmed), then reply with the
        tool result as plain text.""",
            tools=[bank_tools(["transfer_funds"])],
            output_key="transfer_result",
)

receipt_writer = LlmAgent(
    name="receipt_writer",
    model=MODEL,
    description="Writes the final customer-facing message.",
    instruction="""Result: {transfer_result}
Write a short, friendly message for the customer. On success include the reference number,
amount and new source balance. On failure explain why in plain words and what they can do.
{ui_hint?}""",
)

# transfer_workflow = SequentialAgent(
#     name="transfer_workflow",
#     description="Handles a CONFIRMED money transfer: plan, check, execute, receipt.",
#     sub_agents=[transfer_planner, pre_checks, transfer_executor, receipt_writer],
# )


pre_checks_join = JoinNode(name="pre_checks_join")

transfer_workflow = Workflow(
    name="transfer_workflow",
    description="Handles confirmed bank transfers safely.",
    input_schema=str,
    edges=[
        (
            START,
            transfer_planner,
            (funds_check, limit_check),
            pre_checks_join,
            transfer_executor,
            receipt_writer,
        )
    ],
)


def set_demo_login(callback_context: CallbackContext) -> Optional[types.Content]:
    """Demo auth: pin the customer id in session state. Replace with real auth."""
    callback_context.state.setdefault(
        "customer_id", os.getenv("DEFAULT_CUSTOMER_ID", "C001")
    )
    callback_context.state.setdefault("ui_hint", "")
    return None

root_agent = LlmAgent(
    name="banking_assistant",
    model=MODEL,
    description="Front-desk banking assistant.",

    
    instruction="""You are a friendly banking assistant.
    Customer id: {customer_id}.

    IMPORTANT ROUTING RULES:

    1. For account balances, account lists and transaction history,
    delegate to account_agent.

    2. For money transfer requests:
    - Do NOT delegate the transfer request to account_agent.
    - Collect source account ID, destination account ID and amount.
    - Collect an optional memo.
    - If all details are available, repeat the details
        and ask the customer to reply YES.
    - Do not execute anything before explicit YES.
    - After the customer replies YES, invoke the
        transfer_workflow tool.
    - Pass the confirmed transfer details to the workflow.

    3. Never tell customers that you cannot process transfers.
    You are responsible for initiating the transfer workflow.

    4. Decline requests unrelated to banking.
    """,

    tools=[transfer_workflow],

    sub_agents=[account_agent],

    before_agent_callback=set_demo_login,
)

# root_agent = LlmAgent(
#     name="banking_assistant",
#     model=MODEL,
#     description="Front-desk banking assistant.",
#     instruction="""You are a friendly, concise banking assistant. Customer id: {customer_id}.

# - Balance / account / history questions -> delegate to account_agent.
# - Transfers: first make sure you know source account, destination account and amount
#   (delegate to account_agent if the customer needs to see their accounts). Then restate
#   the transfer in one sentence and ask them to reply YES to confirm.
#   Only after an explicit YES, delegate to transfer_workflow.
# - Never move money without explicit confirmation. Decline anything unrelated to banking.""",
#     sub_agents=[account_agent, transfer_workflow],
#     before_agent_callback=set_demo_login,
# )
