"""Tests for action buttons in HTML emails."""

import re

import pytest

from gramps_webapi.api.emails import email_confirm_email, email_reset_pw, email_welcome


@pytest.mark.parametrize(
    "render_email, path, extra_args, label",
    [
        (email_reset_pw, "password/reset", {}, "Reset Password"),
        (email_confirm_email, "email/confirm", {}, "Confirm Email"),
        (
            email_welcome,
            "password/reset",
            {"inviter": "Tree Owner", "days": 7},
            "Choose password",
        ),
    ],
    ids=["reset-password", "confirm-email", "choose-password"],
)
def test_html_action_button(render_email, path, extra_args, label):
    base_url = "https://example.com"
    token = "example.token.value"
    url = f"{base_url}/api/users/-/{path}/?jwt={token}"
    _, html_body = render_email(
        base_url=base_url, user_name="Example User", token=token, **extra_args
    )

    button = re.search(r'<a\b[^>]*\bclass="button"[^>]*>.*?</a>', html_body)
    assert button is not None
    assert f'href="{url}"' in button[0]
    style = re.search(r' style="([^"]+)"', button[0])
    assert style is not None
    assert "color:#ffffff !important" in style[1].split("; ")
    assert "background-color:#6D4C41" in style[1].split("; ")
    assert f'<span style="color:#ffffff">{label}</span>' in button[0]

    fallback = (
        "<p>If the button does not work, copy this link into your browser:<br>"
        f'<span style="word-break: break-all">{url}</span></p>'
    )
    assert html_body[button.end() :].lstrip().startswith(fallback)
    assert html_body.count(url) == 2
