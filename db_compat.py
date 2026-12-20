"""Small compatibility layer so the existing Flask app can use Supabase PostgreSQL.

Only the legacy MySQL metadata commands used by this application are translated here.
Application data queries use PostgreSQL through psycopg 3.
"""
import os
import re

import psycopg
from psycopg.rows import dict_row

Error = psycopg.Error


class CompatCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, operation, params=None):
        query = operation.strip().replace("`", "")

        # MySQL SHOW COLUMNS -> PostgreSQL information_schema.
        match = re.fullmatch(r"SHOW COLUMNS FROM ([A-Za-z_][A-Za-z0-9_]*)", query, re.I)
        if match:
            query = (
                'SELECT column_name AS "Field" '
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s "
                "ORDER BY ordinal_position"
            )
            params = (match.group(1).lower(),)

        # MySQL SHOW TABLES LIKE -> PostgreSQL to_regclass.
        match = re.fullmatch(r"SHOW TABLES LIKE '([^']+)'", query, re.I)
        if match:
            query = "SELECT to_regclass(%s) IS NOT NULL"
            params = ("public." + match.group(1).lower(),)

        # MySQL SHOW KEYS ... PRIMARY -> PostgreSQL key metadata.
        match = re.fullmatch(
            r"SHOW KEYS FROM ([A-Za-z_][A-Za-z0-9_]*) WHERE Key_name='PRIMARY'",
            query,
            re.I,
        )
        if match:
            query = (
                "SELECT NULL::text, NULL::text, NULL::text, NULL::text, "
                "kcu.column_name "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "ON tc.constraint_name = kcu.constraint_name "
                "AND tc.table_schema = kcu.table_schema "
                "AND tc.table_name = kcu.table_name "
                "WHERE tc.table_schema = 'public' AND tc.table_name = %s "
                "AND tc.constraint_type = 'PRIMARY KEY' "
                "ORDER BY kcu.ordinal_position"
            )
            params = (match.group(1).lower(),)

        if params is None:
            self._cursor.execute(query)
        else:
            self._cursor.execute(query, params)
        return self

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class CompatConnection:
    def __init__(self, connection):
        self._connection = connection

    def cursor(self, dictionary=False):
        if dictionary:
            return CompatCursor(self._connection.cursor(row_factory=dict_row))
        return CompatCursor(self._connection.cursor())

    def __getattr__(self, name):
        return getattr(self._connection, name)


def connect(database_url=None):
    dsn = database_url or os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError(
            "DATABASE_URL is missing. Add the Supabase Session Pooler connection "
            "string to the Render environment variables."
        )
    return CompatConnection(psycopg.connect(dsn, sslmode="require"))
