from __future__ import annotations

import re
from contextlib import contextmanager

import psycopg


class Database:
    def __init__(self, url: str):
        self.url = url

    @contextmanager
    def connection(self):
        # Neon's pooler rejects statement_timeout in startup `options`.
        with psycopg.connect(self.url, autocommit=True, connect_timeout=10) as connection:
            yield connection

    def rpc(self, name: str, *args):
        if not re.fullmatch(r"fiscal_dispatcher_[a-z_]+", name):
            raise ValueError("invalid RPC")
        placeholders = ",".join(["%s"] * len(args))
        with self.connection() as connection:
            with connection.transaction():
                connection.execute("set local statement_timeout = '15s'")
                return connection.execute(f"select public.{name}({placeholders})", args).fetchone()[0]
