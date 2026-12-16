import asyncio
import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()
ADMIN = os.getenv("PG_ADMIN_URL", "postgresql://postgres:123456@localhost:5432/postgres")
APP = os.getenv("DATABASE_URL", "postgresql://postgres:123456@localhost:5432/bankdb")


async def main():
    admin = await asyncpg.connect(ADMIN)
    if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname='bankdb'"):
        await admin.execute("CREATE DATABASE bankdb")
    await admin.close()
    conn = await asyncpg.connect(APP)
    await conn.execute(open("db/bankdb.sql", encoding="utf-8").read())
    await conn.close()
    print("Database ready.")


asyncio.run(main())
