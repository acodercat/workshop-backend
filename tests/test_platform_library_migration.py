"""Exercise the real revision against a transaction-local copy of its inputs."""

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.pool import NullPool

from config import settings
from tests.conftest import requires_database


@requires_database
def test_platform_key_migration_roundtrip_and_duplicate_guard():
    revision = ScriptDirectory.from_config(Config("alembic.ini")).get_revision("b91c7d63ea52")
    assert revision.down_revision == "f4d8a2c9b761"
    with create_engine(settings.db_uri, poolclass=NullPool).connect() as conn:
        # Don't downgrade the scratch database or change its Alembic version.
        conn.exec_driver_sql("SET LOCAL search_path TO pg_temp")
        conn.exec_driver_sql(
            "CREATE TEMP TABLE library_file (file_key text, is_platform_owned boolean, "
            "deleted_at timestamptz) ON COMMIT DROP"
        )
        conn.exec_driver_sql(
            "INSERT INTO library_file VALUES ('key', true, now()), "
            "('key', false, NULL), ('key', false, NULL)"
        )
        duplicate = "INSERT INTO library_file VALUES ('key', true, NULL)"
        with Operations.context(MigrationContext.configure(conn)):
            revision.module.upgrade()
            with pytest.raises(IntegrityError, match="uq_library_file_platform_file_key"):
                with conn.begin_nested():
                    conn.exec_driver_sql(duplicate)

            revision.module.downgrade()
            conn.exec_driver_sql(duplicate)
            with pytest.raises(DBAPIError, match="Duplicate platform uploads"):
                with conn.begin_nested():
                    revision.module.upgrade()
            assert conn.exec_driver_sql("SELECT count(*) FROM library_file").scalar_one() == 4
