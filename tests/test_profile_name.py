import pytest
from pydantic import ValidationError

from app.schemas.auth import RegisterRequest
from app.schemas.user import ProfileUpdate


def _register(name: str) -> RegisterRequest:
    return RegisterRequest(
        email="alice@example.com",
        password="example123",
        code="123456",
        invite_code="ABCD2345",
        name=name,
    )


# 40 UTF-8 bytes: 40 ASCII letters, 13 CJK characters, 10 four-byte ones.
@pytest.mark.parametrize("name", ["a" * 40, "李" * 13 + "a", "𠮷🙂" * 5])
def test_display_name_limit_counts_utf8_bytes(name: str) -> None:
    assert _register(f" {name} ").name == name
    assert ProfileUpdate(name=f" {name} ").name == name
    with pytest.raises(ValidationError):
        _register(name + "a")
    with pytest.raises(ValidationError):
        ProfileUpdate(name=name + "a")


@pytest.mark.parametrize("name", ["", " \t　 "])
def test_display_name_cannot_be_blank(name: str) -> None:
    with pytest.raises(ValidationError):
        _register(name)
    with pytest.raises(ValidationError):
        ProfileUpdate(name=name)


def test_profile_name_can_be_omitted_but_not_cleared() -> None:
    assert ProfileUpdate().model_dump(exclude_unset=True) == {}
    with pytest.raises(ValidationError) as exc:
        ProfileUpdate(name=None)
    assert exc.value.errors()[0]["loc"] == ("name",)


def test_avatar_update_does_not_require_or_write_a_name() -> None:
    assert ProfileUpdate(avatar_revision=1).model_dump(exclude_unset=True) == {"avatar_revision": 1}
