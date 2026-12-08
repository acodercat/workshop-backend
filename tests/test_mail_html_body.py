"""A mail's HTML body made safe to show (``app/integrations/mail/html_body.py``)."""

from app.integrations.mail.html_body import referenced_images, safe_html

_PNG = "data:image/png;base64,iVBORw0KGgo="


def test_what_could_run_or_navigate_is_taken_out() -> None:
    shown = safe_html(
        '<meta http-equiv="refresh" content="0;url=https://e.example">'
        '<script>alert(1)</script><form><input name="p"></form>'
        '<p onclick="steal()">Hi</p><iframe src="https://e.example"></iframe>',
        {},
    )
    assert shown is not None
    assert shown.html == "<p>Hi</p>"


def test_the_markup_a_mail_is_laid_out_with_stays() -> None:
    shown = safe_html(
        "<style>td{color:#333}</style>"
        '<table cellpadding="4" bgcolor="#fff"><tr><td class="c" style="padding:8px">x</td>'
        "</tr></table>",
        {},
    )
    assert shown is not None
    assert "<style>td{color:#333}</style>" in shown.html
    assert 'cellpadding="4" bgcolor="#fff"' in shown.html
    assert '<td class="c" style="padding:8px">' in shown.html


def test_embedded_images_are_written_in_and_a_missing_one_dropped() -> None:
    html = '<img src="cid:logo@1"><img src="cid:gone@2">'
    assert referenced_images(html) == {"logo@1", "gone@2"}
    shown = safe_html(html, {"logo@1": _PNG})
    assert shown is not None
    assert shown.html == f'<img src="{_PNG}"><img>'


def test_data_urls_are_kept_for_images_only() -> None:
    shown = safe_html(f'<img src="{_PNG}"><a href="data:text/html,x">open</a>', {})
    assert shown is not None
    assert shown.html == f'<img src="{_PNG}"><a rel="noopener noreferrer">open</a>'


def test_a_remote_image_is_noted_for_the_page_to_hold_back() -> None:
    def remote(html: str) -> bool:
        shown = safe_html(html, {})
        assert shown is not None
        return shown.remote_images

    assert remote('<img src="https://t.example/p.gif">')
    assert remote('<div style="background:url(https://t.example/bg.png)">x</div>')
    assert remote("<style>p{background:url('http://t.example/a.png')}</style><p>x</p>")
    assert not remote('<a href="https://e.example">a link</a>')
    assert not remote(f'<img src="{_PNG}">')


def test_nothing_left_or_too_long_is_no_html() -> None:
    assert safe_html("<script>x</script>", {}) is None
    assert safe_html("<p>x</p>" * 200_000, {}) is None
