"""A statement as Postgres receives it, for the tests that assert on the SQL
a query builds rather than run it against a database."""

from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import ClauseElement


def compiled_sql(statement: ClauseElement) -> str:
    """``statement`` compiled for Postgres, with its parameters inlined."""
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
