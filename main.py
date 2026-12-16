import asyncio
import os
import sys
import uuid

from dotenv import load_dotenv

load_dotenv()

from google.adk.runners import Runner  
from google.adk.sessions import DatabaseSessionService  
from google.genai import types  

from bank_agents.agent import root_agent  

APP_NAME = "banking_app"
CUSTOMER_FACING = {"banking_assistant", "account_agent", "receipt_writer"}


async def main() -> None:
    customer_id = os.getenv("DEFAULT_CUSTOMER_ID", "C001")
    session_service = DatabaseSessionService(db_url=os.environ["SESSION_DB_URL"])
    runner = Runner(agent=root_agent, app_name=APP_NAME, session_service=session_service)

    session_id = sys.argv[1] if len(sys.argv) > 1 else str(uuid.uuid4())
    session = await session_service.get_session(
        app_name=APP_NAME, user_id=customer_id, session_id=session_id
    )
    if session is None:
        session = await session_service.create_session(
            app_name=APP_NAME, user_id=customer_id, session_id=session_id,
            state={"customer_id": customer_id},
        )
    print(f"Session: {session_id}  (customer {customer_id}) - type 'exit' to quit\n")

    while True:
        text = (await asyncio.to_thread(input, "you > ")).strip()
        if text.lower() in {"exit", "quit"}:
            break
        if not text:
            continue
        message = types.Content(role="user", parts=[types.Part(text=text)])
        async for event in runner.run_async(
            user_id=customer_id, session_id=session_id, new_message=message
        ):
            if event.is_final_response() and event.author in CUSTOMER_FACING:
                if event.content and event.content.parts and event.content.parts[0].text:
                    print(f"bank > {event.content.parts[0].text}\n")


if __name__ == "__main__":
    asyncio.run(main())
