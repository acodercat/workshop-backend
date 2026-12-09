"""Schema validation for the /api/connectors surface."""

import pytest
from pydantic import ValidationError

from app.models.mcp_server import MCPServerAuthType
from app.schemas.mcp_server import ConnectorCreate, ConnectorResponse, ConnectorUpdate


class TestResponseHidesCredential:
    def test_credential_not_exposed(self):
        assert "encrypted_credential" not in ConnectorResponse.model_fields
        assert "credential" not in ConnectorResponse.model_fields


class TestCreateAuthValidation:
    def test_none_needs_no_credential(self):
        connector = ConnectorCreate(name="gh", url="https://mcp.gh.dev/x")
        assert connector.auth_type == MCPServerAuthType.NONE

    def test_bearer_requires_credential(self):
        with pytest.raises(ValidationError):
            ConnectorCreate(name="gh", url="https://x/y", auth_type="BEARER")

    def test_header_requires_name_and_value(self):
        with pytest.raises(ValidationError):
            ConnectorCreate(
                name="gh",
                url="https://x/y",
                auth_type="HEADER",
                credential="k",
            )
        ok = ConnectorCreate(
            name="gh",
            url="https://x/y",
            auth_type="HEADER",
            credential="k",
            header_name="X-Api-Key",
        )
        assert ok.header_name == "X-Api-Key"

    @pytest.mark.parametrize("header_name", ["Host", "content-length", "X Api Key", "X-Key:"])
    def test_header_name_must_be_one_a_connector_may_set(self, header_name):
        with pytest.raises(ValidationError):
            ConnectorCreate(
                name="gh",
                url="https://x/y",
                auth_type="HEADER",
                credential="k",
                header_name=header_name,
            )

    @pytest.mark.parametrize(
        "credential", ["sk-secret\n", " sk-secret", "sk-\r\nX-Evil: 1", "sk-secret\u200b"]
    )
    def test_a_credential_that_cannot_be_sent_is_refused(self, credential):
        # The HTTP client would refuse it only at send time: a line break with
        # the secret quoted in an error that reached our logs, a zero-width
        # space as an "unreachable server". The 422 names no value.
        with pytest.raises(ValidationError) as info:
            ConnectorCreate(name="gh", url="https://x/y", auth_type="BEARER", credential=credential)
        assert "sk-" not in info.value.errors()[0]["msg"]


class TestCreateSourceValidation:
    """A Connector comes from exactly one source: the catalog or a custom URL."""

    def test_catalog_id_alone_is_valid(self):
        connector = ConnectorCreate(catalog_id=3)
        assert connector.catalog_id == 3 and connector.name is None and connector.url is None

    def test_neither_source_rejected(self):
        with pytest.raises(ValidationError):
            ConnectorCreate()

    def test_url_without_name_rejected(self):
        with pytest.raises(ValidationError):
            ConnectorCreate(url="https://mcp.gh.dev/x")

    @pytest.mark.parametrize(
        "extra",
        [
            {"name": "gh"},
            {"url": "https://mcp.gh.dev/x"},
            {"auth_type": "BEARER", "credential": "tok"},
            {"oauth_scope": "read"},
        ],
    )
    def test_catalog_id_rejects_fields_the_entry_owns(self, extra):
        # Silently ignoring them would let a caller think they overrode the
        # official definition.
        with pytest.raises(ValidationError):
            ConnectorCreate(catalog_id=3, **extra)


class TestUpdateAuthValidation:
    def test_auth_untouched_when_type_omitted(self):
        update = ConnectorUpdate(name="renamed")  # no auth_type → no credential needed
        assert update.auth_type is None

    def test_bearer_change_requires_credential(self):
        with pytest.raises(ValidationError):
            ConnectorUpdate(auth_type="BEARER")

    def test_credential_without_auth_type_rejected(self):
        # Silently ignoring a credential rotation would be a footgun.
        with pytest.raises(ValidationError):
            ConnectorUpdate(credential="newtok")
