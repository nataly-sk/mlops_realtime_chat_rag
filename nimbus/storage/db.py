import os
import psycopg
from psycopg.rows import dict_row

async def connect():
    return await psycopg.AsyncConnection.connect(
        os.getenv("DATABASE_URL", "postgresql://postgres:nimbus-local@db/nimbus"),
        autocommit=True, row_factory=dict_row,
    )
