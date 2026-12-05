# WhatsApp bridge

WhatsApp is reached through a **bridge**: a [WAHA](https://waha.devlike.pro)
server running beside the backend. It holds one *session* per linked account —
the account's keys and its connection to WhatsApp — and the backend's adapter
(`app/integrations/im/whatsapp/`) is its client. Nothing in the backend speaks
WhatsApp's protocol.

A deployment offers WhatsApp only when its `.env` has both
`im_whatsapp_bridge_url` and `im_whatsapp_bridge_api_key`. Like the IM gateway,
the bridge belongs on **one** deployment — the one whose gateway is on.

## Set up

```bash
cd deploy/whatsapp-bridge

# One key: the backend keeps it, the bridge keeps only its hash.
KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
HASH=$(python3 -c "import hashlib,sys; print(hashlib.sha512(sys.argv[1].encode()).hexdigest())" "$KEY")
umask 077 && echo "WAHA_API_KEY=sha512:$HASH" > .env

docker compose up -d
```

Then in the backend's `.env` (the key itself, not the hash), and restart the
backend and its background process:

```
im_whatsapp_bridge_url=http://127.0.0.1:3080
im_whatsapp_bridge_api_key=<the value of $KEY>
```

Check it: `curl -s -H "X-Api-Key: $KEY" http://127.0.0.1:3080/api/server/version`
answers with the version and `"engine":"GOWS"`; without the header, 401.

## What to know

- **`sessions/` is the accounts.** It holds every linked device's keys. Back it
  up with the database; without it every user has to scan again. It is not in
  git.
- **Only on loopback.** WAHA listens on all of the container's interfaces and
  has no setting for that; the compose file publishes it on `127.0.0.1` only.
  Do not run it with host networking on a machine others can reach.
- **The bridge sees the whole account.** A linked device is sent every chat.
  Sessions are created with message, chat, group and label storage off, and
  the adapter takes only the user's "Message yourself" chat — but the messages
  do pass through this process.
- **Upgrading** is changing the image tag in `compose.yaml` and
  `docker compose up -d`. Read WAHA's changelog first: the tag is pinned
  because a new one is a new implementation of a protocol WhatsApp changes
  without notice. Sessions survive an upgrade.
- **A machine that cannot reach WhatsApp directly** can send the bridge through
  a proxy: add `WHATSAPP_PROXY_SERVER: host:port` under `environment:` in
  `compose.yaml` (the container sees only what is listed there, not the
  shell's environment) and `docker compose up -d`.
- **Sessions nothing names are forgotten.** The gateway's hourly sweep deletes
  a session that is neither an account's nor a live QR attempt's — one left
  when a user scanned and walked away — after finding it so twice in a row.
  It touches only names the backend makes (32 hex digits), so other sessions
  on the same bridge are left alone.
- **Stopping it** (`docker compose down`) takes every WhatsApp account's
  channel down; the gateway shows them as retrying and picks them up when the
  bridge is back.
