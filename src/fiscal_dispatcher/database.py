from __future__ import annotations

import re
from contextlib import contextmanager

import psycopg


class Database:
    def __init__(self, url: str):
        self.url = url

    @contextmanager
    def connection(self):
        with psycopg.connect(self.url, autocommit=True, connect_timeout=10,
                             options="-c statement_timeout=15000") as connection:
            yield connection

    def rpc(self, name: str, *args):
        if not re.fullmatch(r"fiscal_dispatcher_[a-z_]+", name):
            raise ValueError("invalid RPC")
        placeholders = ",".join(["%s"] * len(args))
        with self.connection() as connection:
            return connection.execute(f"select public.{name}({placeholders})", args).fetchone()[0]
