"""The previous schema cannot represent archived teams or account-only shares."""

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from config import settings
from tests.conftest import requires_database


@requires_database
def test_team_downgrade_does_not_reopen_archives_or_make_restricted_links_public():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    archives = scripts.get_revision("71ad04bc93ef").module
    recipients = scripts.get_revision("819d42f67be3").module
    with create_engine(settings.db_uri, poolclass=NullPool).connect() as conn:
        sql = conn.exec_driver_sql
        sql("SET LOCAL search_path TO pg_temp")
        sql("CREATE TEMP TABLE team (name varchar(100))")
        sql('CREATE TEMP TABLE "user" (id int PRIMARY KEY)')
        sql("CREATE TEMP TABLE session (id int PRIMARY KEY, project_id int)")
        sql("CREATE TEMP TABLE session_share (id int PRIMARY KEY, session_id int)")
        sql("INSERT INTO session VALUES (1, NULL), (2, NULL)")
        sql("INSERT INTO session_share VALUES (11, 1), (22, 2)")
        with Operations.context(MigrationContext.configure(conn)):
            archives.upgrade()
            recipients.upgrade()
            sql("UPDATE session SET team_task = true WHERE id = 2")
            # Even a link whose last recipient was removed must stay private.
            recipients.downgrade()
            assert sql("SELECT id FROM session_share").scalars().all() == [11]
            sql("INSERT INTO team (name, archived_at) VALUES ('Paused', now())")
            with pytest.raises(RuntimeError, match="archived"):
                archives.downgrade()
            sql("UPDATE team SET archived_at = NULL")
            archives.downgrade()
            assert sql("SELECT name FROM team").scalar_one() == "Paused"
