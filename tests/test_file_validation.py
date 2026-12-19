from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError

from app.common.filenames import (
    InvalidFilenameError,
    fit_filename,
    numbered_name,
    numbered_names_prefix,
    validate_input_filename,
)
from app.errors import FileNotUploadedError, FileRetentionFailedError
from app.schemas.session import FileRef, MessageCreate
from app.services import file_storage
from config import settings


@pytest.mark.parametrize(
    "filename",
    [
        None,
        "",
        ".",
        "..",
        "../evil.pdf",
        "nested/evil.pdf",
        "/tmp/evil.pdf",
        "nested\\evil.pdf",
        "evil\0.pdf",
    ],
)
def test_validate_input_filename_rejects_path_like_names(filename):
    with pytest.raises(InvalidFilenameError, match="Invalid filename"):
        validate_input_filename(filename)


def test_validate_input_filename_accepts_basename():
    assert validate_input_filename("report.final.pdf") == "report.final.pdf"


@pytest.mark.parametrize(
    ("filename", "fitted"),
    [
        ("report.pdf", "report.pdf"),
        ("a" * 300 + ".pdf", "a" * 251 + ".pdf"),
        ("a" * 300, "a" * 255),
        # An "extension" too long to be one is cut like any other text.
        ("a." + "b" * 300, ("a." + "b" * 300)[:255]),
    ],
)
def test_fit_filename_keeps_the_extension(filename, fitted):
    assert fit_filename(filename) == fitted
    assert len(fit_filename(filename)) <= 255


@pytest.mark.parametrize(
    ("filename", "taken", "named"),
    [
        ("a.md", set(), "a.md"),
        ("a.md", {"a.md"}, "a (2).md"),
        ("a.md", {"a.md", "a (2).md"}, "a (3).md"),
        ("README", {"README"}, "README (2)"),
        ("a.tar.gz", {"a.tar.gz"}, "a.tar (2).gz"),
        ("a" * 250 + ".md", {"a" * 250 + ".md"}, "a" * 248 + " (2).md"),
    ],
)
def test_numbered_name_numbers_before_the_extension(filename, taken, named):
    assert numbered_name(filename, taken) == named
    assert len(named) <= 255


@pytest.mark.parametrize("filename", ["a.md", "a" * 252 + ".md", "b" * 300])
def test_every_numbered_name_starts_with_the_prefix_looked_among(filename):
    # A long name's copies are cut: looking among names that start with the
    # whole stem missed them, and the next copy took a name already taken.
    prefix = numbered_names_prefix(filename)
    taken = {filename}
    for _ in range(12):
        taken.add(numbered_name(filename, taken))
    assert all(name.startswith(prefix) for name in taken)


@pytest.mark.parametrize(
    "filename",
    ["../evil.pdf", "nested/evil.pdf", "/tmp/evil.pdf", "nested\\evil.pdf"],
)
def test_file_ref_rejects_unsafe_filename(filename):
    with pytest.raises(ValidationError):
        FileRef(file_key="documents/key", filename=filename)


@pytest.fixture
def s3(monkeypatch):
    """One mock standing in for both the ops and the signing client."""
    client = MagicMock()
    client.generate_presigned_url.return_value = "https://files.test/signed"
    monkeypatch.setattr(file_storage, "_ops_client", lambda: client)
    monkeypatch.setattr(file_storage, "_signing_client", lambda: client)
    return client


def _presign_call(client: MagicMock) -> tuple[str, dict, int]:
    call = client.generate_presigned_url.call_args
    return call.args[0], call.kwargs["Params"], call.kwargs["ExpiresIn"]


def test_generate_upload_url_rejects_unsafe_filename_before_signing(s3):
    with pytest.raises(InvalidFilenameError):
        file_storage.generate_upload_url("../evil.pdf", 1, file_storage.SESSION_FILE_POLICY)

    s3.generate_presigned_url.assert_not_called()


def test_generate_upload_url_signs_a_put_with_the_content_type(s3):
    response = file_storage.generate_upload_url("report.pdf", 1, file_storage.SESSION_FILE_POLICY)

    method, params, expires_in = _presign_call(s3)
    assert method == "put_object"
    # Signed in, so the browser must PUT exactly these headers: the
    # Content-Type becomes the object's stored type, and the tag marks it an
    # orphan until something references it.
    assert params == {
        "Bucket": file_storage.SESSION_FILE_POLICY.bucket_name,
        "Key": response.file_key,
        "ContentType": "application/pdf",
        "Tagging": "lifecycle=orphan",
    }
    assert response.headers == {
        "Content-Type": "application/pdf",
        "x-amz-tagging": "lifecycle=orphan",
    }
    assert expires_in == response.expires_in == file_storage.UPLOAD_URL_TTL_SECONDS
    assert response.upload_url == "https://files.test/signed"
    assert response.file_key.startswith("session-files/")
    assert response.file_key.endswith("/report.pdf")


def test_generate_overwrite_url_keeps_the_key_and_leaves_it_kept(s3):
    response = file_storage.generate_overwrite_url(
        "session-files/a/deck (edited).pptx",
        1,
        file_storage.SESSION_FILE_POLICY,
    )

    _, params, _ = _presign_call(s3)
    # No orphan tag: the object is already kept, and a tagged PUT would
    # hand it to the lifecycle rule.
    assert "Tagging" not in params
    assert params["Key"] == response.file_key == "session-files/a/deck (edited).pptx"
    assert response.headers == {"Content-Type": params["ContentType"]}
    assert params["ContentType"].endswith("presentationml.presentation")


def test_generate_overwrite_url_refuses_past_the_cap(s3):
    with pytest.raises(file_storage.FileTooLargeError):
        file_storage.generate_overwrite_url(
            "session-files/a/x.docx",
            file_storage.SESSION_FILE_POLICY.max_bytes + 1,
            file_storage.SESSION_FILE_POLICY,
        )

    s3.generate_presigned_url.assert_not_called()


def test_generate_upload_url_accepts_any_extension(s3):
    # Uploads are no longer gated on extension. An unknown one still mints a
    # URL; it just carries the inert generic Content-Type, which is what
    # later keeps a browser from rendering it.
    response = file_storage.generate_upload_url(
        "notes.sqlite3", 1, file_storage.SESSION_FILE_POLICY
    )

    assert response.content_type == "application/octet-stream"
    assert _presign_call(s3)[1]["ContentType"] == "application/octet-stream"
    assert response.file_key.endswith("/notes.sqlite3")


def test_generate_upload_url_refuses_a_file_over_the_cap(s3):
    policy = file_storage.SESSION_FILE_POLICY
    with pytest.raises(file_storage.FileTooLargeError):
        file_storage.generate_upload_url("big.zip", policy.max_bytes + 1, policy)

    s3.generate_presigned_url.assert_not_called()


def test_generate_inline_url_signs_inline_disposition_not_attachment(s3):
    # The whole point of the inline URL: it must render in an iframe, not
    # trigger a save-as. The response Content-Type is the stored one.
    url, expires_in = file_storage.generate_inline_url(
        file_storage.SESSION_FILE_POLICY, "session-files/x/page.html"
    )

    method, params, signed_expiry = _presign_call(s3)
    assert method == "get_object"
    assert params == {
        "Bucket": file_storage.SESSION_FILE_POLICY.bucket_name,
        "Key": "session-files/x/page.html",
        "ResponseContentDisposition": "inline",
    }
    assert (url, expires_in) == ("https://files.test/signed", signed_expiry)
    assert expires_in == file_storage._DOWNLOAD_URL_TTL_SECONDS


def test_generate_inline_url_refuses_unvetted_extension(s3):
    # The inline gate is an allow-list precisely because uploads are open:
    # anything nobody vetted downloads instead of rendering as active
    # content on the storage origin. A deny-list would need to predict
    # every scriptable type a browser might execute.
    with pytest.raises(file_storage.InlinePreviewNotAllowedError):
        file_storage.generate_inline_url(
            file_storage.SESSION_FILE_POLICY, "session-files/x/page.xhtml"
        )
    s3.generate_presigned_url.assert_not_called()


def test_generate_inline_url_refuses_svg(s3):
    # An SVG served inline on the storage origin is stored XSS (SVG can
    # carry <script>). Refused before signing, case-insensitively.
    with pytest.raises(file_storage.InlinePreviewNotAllowedError):
        file_storage.generate_inline_url(
            file_storage.SESSION_FILE_POLICY, "session-files/x/diagram.SVG"
        )
    s3.generate_presigned_url.assert_not_called()


def test_generate_download_url_signs_attachment_with_the_given_name(s3):
    url, expires_in = file_storage.generate_download_url(
        file_storage.SESSION_FILE_POLICY, "session-files/x/page.html", "报告 1.html"
    )

    method, params, signed_expiry = _presign_call(s3)
    assert method == "get_object"
    assert params["Key"] == "session-files/x/page.html"
    assert params["ResponseContentDisposition"] == (
        "attachment; filename*=UTF-8''%E6%8A%A5%E5%91%8A%201.html"
    )
    assert (url, expires_in, signed_expiry) == (
        "https://files.test/signed",
        file_storage._DOWNLOAD_URL_TTL_SECONDS,
        file_storage._DOWNLOAD_URL_TTL_SECONDS,
    )


def test_generate_download_url_honours_a_longer_expiry(s3):
    week = 7 * 24 * 3600
    _, expires_in = file_storage.generate_download_url(
        file_storage.SESSION_FILE_POLICY, "k.pdf", "k.pdf", expires_in=week
    )
    assert expires_in == _presign_call(s3)[2] == week


def test_presigned_urls_are_signed_for_the_public_endpoint(monkeypatch):
    # SigV4 signs the host, so a browser URL must be minted by a client on
    # the host the browser fetches — path-style, since RustFS is.
    monkeypatch.setattr(file_storage.settings, "s3_endpoint", "http://127.0.0.1:9000")
    monkeypatch.setattr(file_storage.settings, "s3_public_endpoint", "https://files.example.com")
    url, _ = file_storage.generate_download_url(
        file_storage.SESSION_FILE_POLICY, "session-files/x/a.pdf", "a.pdf"
    )

    bucket = file_storage.SESSION_FILE_POLICY.bucket_name
    assert url.startswith(f"https://files.example.com/{bucket}/session-files/x/a.pdf?")
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url


def test_head_size_reads_the_content_length(s3):
    s3.head_object.return_value = {"ContentLength": 42}

    assert file_storage.head_size(file_storage.SESSION_FILE_POLICY, "k") == 42
    s3.head_object.assert_called_once_with(
        Bucket=file_storage.SESSION_FILE_POLICY.bucket_name, Key="k"
    )


def test_head_size_maps_a_404_to_object_not_found(s3):
    # A HEAD 404 has no body, so botocore reports only the status code.
    s3.head_object.side_effect = ClientError({"Error": {"Code": "404"}}, "HeadObject")

    with pytest.raises(file_storage.FileObjectNotFoundError) as caught:
        file_storage.head_size(file_storage.SESSION_FILE_POLICY, "missing")
    assert caught.value.file_key == "missing"


def test_head_size_lets_a_missing_bucket_propagate(s3):
    # A deployment fault, not a missing upload — though its HEAD 404 looks
    # the same as a missing key's.
    s3.head_object.side_effect = ClientError({"Error": {"Code": "404"}}, "HeadObject")
    s3.head_bucket.side_effect = ClientError({"Error": {"Code": "404"}}, "HeadBucket")

    with pytest.raises(ClientError) as caught:
        file_storage.head_size(file_storage.SESSION_FILE_POLICY, "k")
    assert caught.value.operation_name == "HeadBucket"


def test_upload_stores_the_policy_content_type(s3):
    file_storage.upload(file_storage.SKILL_POLICY, "user_skills/u/a.zip", b"PK")

    s3.put_object.assert_called_once_with(
        Bucket=file_storage.SKILL_POLICY.bucket_name,
        Key="user_skills/u/a.zip",
        Body=b"PK",
        ContentType="application/zip",
    )


async def test_confirmed_sizes_reports_a_missing_upload(s3):
    s3.head_object.side_effect = ClientError({"Error": {"Code": "404"}}, "HeadObject")

    with pytest.raises(FileNotUploadedError, match="was not uploaded"):
        await file_storage.confirmed_sizes(file_storage.SESSION_FILE_POLICY, ["missing"])


async def test_confirmed_sizes_keeps_the_order_given(s3):
    sizes = {"a": 1, "b": 2}
    s3.head_object.side_effect = lambda Bucket, Key: {"ContentLength": sizes[Key]}

    assert await file_storage.confirmed_sizes(file_storage.SESSION_FILE_POLICY, ["b", "a"]) == [
        2,
        1,
    ]


async def test_retain_removes_the_tag_from_each_key(s3):
    await file_storage.retain(file_storage.SESSION_FILE_POLICY, ["a", "b"])

    bucket = file_storage.SESSION_FILE_POLICY.bucket_name
    assert sorted(call.kwargs["Key"] for call in s3.delete_object_tagging.call_args_list) == [
        "a",
        "b",
    ]
    assert {call.kwargs["Bucket"] for call in s3.delete_object_tagging.call_args_list} == {bucket}


async def test_retain_reports_a_missing_upload(s3):
    s3.delete_object_tagging.side_effect = ClientError(
        {"Error": {"Code": "NoSuchKey"}}, "DeleteObjectTagging"
    )

    with pytest.raises(FileNotUploadedError, match="was not uploaded"):
        await file_storage.retain(file_storage.SESSION_FILE_POLICY, ["missing"])


async def test_retain_turns_a_storage_failure_into_a_retryable_error(s3):
    s3.delete_object_tagging.side_effect = ClientError(
        {"Error": {"Code": "InternalError"}}, "DeleteObjectTagging"
    )

    with pytest.raises(FileRetentionFailedError):
        await file_storage.retain(file_storage.SESSION_FILE_POLICY, ["k"])


def test_file_ref_rejects_declared_size_above_cap():
    with pytest.raises(ValidationError):
        FileRef(
            file_key="documents/key",
            filename="report.pdf",
            size_bytes=settings.max_file_bytes + 1,
        )


def test_message_create_rejects_more_than_max_files():
    files = [
        FileRef(
            file_key=f"documents/key-{index}",
            filename="report.pdf",
            size_bytes=1,
        )
        for index in range(settings.max_message_files + 1)
    ]

    with pytest.raises(ValidationError):
        MessageCreate(content="hello", files=files)


def test_message_create_requires_declared_file_sizes():
    with pytest.raises(ValidationError, match="Each file must include size_bytes"):
        MessageCreate(
            content="hello",
            files=[FileRef(file_key="documents/key", filename="report.pdf")],
        )


def test_message_create_skills_defaults_to_empty_list():
    """Omitting ``skills`` is the common case (no chips in the composer);
    it must not raise and must produce ``[]`` so the worker's reminder
    gate stays off."""
    assert MessageCreate(content="hello").skills == []


def test_message_create_accepts_skills_list():
    body = MessageCreate(content="hi", skills=["deploy", "pdf-processing"])
    assert body.skills == ["deploy", "pdf-processing"]


def test_message_create_rejects_too_many_skills():
    with pytest.raises(ValidationError):
        MessageCreate(content="hi", skills=[f"skill-{index}" for index in range(21)])


def _stored(s3: MagicMock, data: bytes) -> MagicMock:
    """Storage answering a read with ``data``; returns the body it hands over."""
    body = MagicMock()
    body.__enter__.return_value.read.return_value = data
    s3.get_object.return_value = {"Body": body, "ContentLength": len(data)}
    return body


def test_a_bounded_download_reads_an_object_within_the_bound(s3):
    _stored(s3, b"12345")

    assert file_storage.download(file_storage.SESSION_FILE_POLICY, "k", max_bytes=5) == b"12345"


def test_a_bounded_download_refuses_a_larger_object_unread_and_closes_it(s3):
    body = _stored(s3, b"123456")

    with pytest.raises(file_storage.FileTooLargeError):
        file_storage.download(file_storage.SESSION_FILE_POLICY, "k", max_bytes=5)

    body.__enter__.return_value.read.assert_not_called()
    body.__exit__.assert_called_once()
