"""Locale-aware email templates.

Each helper here returns ``(subject, html_body)`` ready to pass to
:func:`app.services.email.client.send_html_email`. HTML is held in
source (rather than fetched from an SMTP provider's template store)
so the operator notices read the same whichever provider sends them.
"""

import html
from typing import Literal, cast

Locale = Literal["zh-CN", "en-US"]


# Credits top-up notification: a one-way notice that an admin added
# credits to the account, carrying the amount added and the resulting
# balance.
_CREDITS_TOPPED_UP_SUBJECT = {
    "zh-CN": "【HKGAI Office】已为您的账号充值 {credits} credits",
    "en-US": "[HKGAI Office] {credits} credits added to your account",
}


_CREDITS_TOPPED_UP_BODY_ZH = """<div style="max-width:480px;margin:0 auto;padding:48px 32px;font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;color:#0a0a0a;background:#ffffff;line-height:1.6;">
  <div style="font-size:13px;font-weight:500;color:#0a0a0a;letter-spacing:0.5px;margin-bottom:48px;">HKGAI Office</div>
  <div style="font-size:20px;font-weight:600;color:#0a0a0a;margin-bottom:24px;line-height:1.4;">账号充值成功</div>
  <p style="font-size:15px;color:#374151;margin:0 0 16px;">您好 {name}，</p>
  <p style="font-size:15px;color:#374151;margin:0 0 32px;">您的 HKGAI Office 账号已成功充值 {credits} credits，当前余额 {balance} credits。</p>
  <div style="border-top:1px solid #e5e7eb;padding-top:32px;">
    <p style="font-size:13px;color:#6b7280;margin:0;">如有任何疑问，请直接回复管理员或联系您的对接人。</p>
  </div>
  <div style="margin-top:48px;font-size:12px;color:#9ca3af;line-height:1.7;">香港生成式人工智能研发中心</div>
</div>"""


_CREDITS_TOPPED_UP_BODY_EN = """<div style="max-width:480px;margin:0 auto;padding:48px 32px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#0a0a0a;background:#ffffff;line-height:1.6;">
  <div style="font-size:13px;font-weight:500;color:#0a0a0a;letter-spacing:0.5px;margin-bottom:48px;">HKGAI Office</div>
  <div style="font-size:20px;font-weight:600;color:#0a0a0a;margin-bottom:24px;line-height:1.4;">Credits added</div>
  <p style="font-size:15px;color:#374151;margin:0 0 16px;">Hi {name},</p>
  <p style="font-size:15px;color:#374151;margin:0 0 32px;">Your HKGAI Office account has been credited with {credits} credits. Your current balance is {balance} credits.</p>
  <div style="border-top:1px solid #e5e7eb;padding-top:32px;">
    <p style="font-size:13px;color:#6b7280;margin:0;">Questions? Just reply to this email or reach out to your contact.</p>
  </div>
  <div style="margin-top:48px;font-size:12px;color:#9ca3af;line-height:1.7;">Hong Kong Generative AI Research &amp; Development Center</div>
</div>"""


_CREDITS_TOPPED_UP_BODY = {
    "zh-CN": _CREDITS_TOPPED_UP_BODY_ZH,
    "en-US": _CREDITS_TOPPED_UP_BODY_EN,
}


def render_credits_topped_up(
    *, name: str, credits_added: int, balance: int, locale: str
) -> tuple[str, str]:
    """Returns ``(subject, html_body)`` for the credits top-up notice.

    A one-way notice that an admin added credits to the account, carrying
    the amount added and the resulting balance (both thousands-grouped).
    ``name`` is HTML-escaped before interpolation; the amounts are
    integers, so they need no escaping. Falls back to ``zh-CN`` for
    unknown locales.
    """
    # ``cast`` because membership in the map is what makes it a ``Locale``,
    # and an ``in`` test over a dict does not narrow a ``str``.
    resolved: Locale = cast("Locale", locale) if locale in _CREDITS_TOPPED_UP_SUBJECT else "zh-CN"
    credits_str = f"{credits_added:,}"
    return (
        _CREDITS_TOPPED_UP_SUBJECT[resolved].format(credits=credits_str),
        _CREDITS_TOPPED_UP_BODY[resolved].format(
            name=html.escape(name),
            credits=credits_str,
            balance=f"{balance:,}",
        ),
    )
