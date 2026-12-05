"""Composio, which holds third-party OAuth grants for this deployment.

Composio owns OAuth apps that Google, Microsoft, Slack and the rest have
already verified, so a deployment can offer their services without
registering and verifying apps of its own. An *auth config* (``ac_…``)
names which app a user consents to; each grant becomes a *connected
account* (``ca_…``) that Composio keeps the tokens of and refreshes.

- :mod:`.client` — the SDK client and running its synchronous calls off the
  event loop; Composio's refusals that mean a grant is gone.
- :mod:`.accounts` — a grant's lifecycle: start one, read it back, end it.
- :mod:`.toolkits` — which tools an app offers, as Composio describes them.

Two features stand on this, granting through one flow
(:mod:`app.services.composio_grants`): mailboxes (:mod:`app.services.mail`)
and the Composio app Connectors (:mod:`app.services.connector.composio`).
Nothing here sees a user row or the database.
"""
