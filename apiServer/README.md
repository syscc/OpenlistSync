# Optional standalone OAuth service

This directory is an independent OAuth helper; it is not imported by the main application and adds no dependencies to its default installation. It supports short-lived QR/callback sessions, status polling, one-time token claim, and refresh guarded by an HMAC `refresh_proof`. User tokens live only in memory until claimed. Restarting loses pending sessions.

## Configure and run

Use a dedicated virtual environment and install `requirements.txt`. Copy `.env.example` to a private environment file/configuration mechanism and replace all placeholders; never commit that private file. Export its values, then run from this directory with the project's Python environment:

```sh
python app.py  # run inside the dedicated virtual environment
```

The default listener is `127.0.0.1:8030`. Configure callback URL as `https://<your-host>/v1/aliyun/callback`, put the service behind an HTTPS reverse proxy, and keep the listener private. Set `AUTH_HOST` only when intentionally binding another interface. Register the callback with the OAuth provider. `AUTH_CLIENT_SECRET` and a random `AUTH_SIGNING_SECRET` (at least 32 characters) are server-only. Environment variables may be supplied by a private service manager configuration. Do not pass secrets on command lines or log them.

## Optional anonymous synchronization totals

Set `STATS_DB_PATH` to a dedicated writable SQLite file outside the source tree to enable `POST /v1/stats` and `GET /v1/stats` (Docker: mount `/data` for persistence). To run just the receiver without OAuth credentials, use `python sync_stats.py`; its default listener is `127.0.0.1:8031`. POST accepts up to 256 bytes of JSON containing non-negative 64-bit integer `files` and `bytes`, not booleans, and returns 204. GET returns decimal strings. Only the two cumulative counters are stored. Disable request/access logging for this route at any reverse proxy.

The main application does **not** send counters unless `anonymous_stats=true` is set in `[OpenlistSync]` or `OPENLISTSYNC_ANONYMOUS_STATS=true` is supplied (INI wins). When enabled, it sends only `{"files": N, "bytes": N}` to the fixed destination `https://taoapi.dr34m.cn/v1/stats`, asynchronously and without proxies, redirects or retries. Disabling the setting stops new reports without replay; a request already sent cannot be recalled. Running the receiver itself sends nothing.

## Client contract

- `POST /v1/aliyun/sessions` returns `session_id`, `poll_token`, `qr_code`, `authorization_url`, expiry, and polling interval.
- `GET /v1/aliyun/sessions/{session_id}` requires `X-Authorization-Session: <poll_token>` and returns pending/authorized/error status.
- `POST /v1/aliyun/sessions/{session_id}/claim` requires the same holder token and atomically returns the token result once.
- `GET /v1/aliyun/callback` validates the issued `state` before exchanging the code.
- `POST /v1/aliyun/token/refresh` requires `refresh_token` and its matching `refresh_proof`.

Responses are no-store. `AUTH_SESSION_TTL` defaults to 300 seconds and is clamped to 60–1800 seconds. `AUTH_MAX_SESSIONS` defaults to 10 active sessions across the instance. Restarting drops pending sessions. Refresh and code exchange do not follow HTTP redirects. Clients can continue using direct OAuth or configure a compatible external service.

The server uses the TCP peer, not untrusted forwarded headers, for its per-IP limit (10). Behind one reverse proxy, clients share this allowance; `AUTH_MAX_SESSIONS` caps the entire instance. Configure the proxy not to log callback query strings, authorization headers, request bodies or token responses. Scaling this in-memory service requires sticky routing or a shared atomic session store.

This component excludes trust manifests, application updates and application-managed HTTPS. A separate `Dockerfile` uses this directory as its build context; the main image does not include it. No image has been built or published for this change. For a container behind a local reverse proxy, explicitly provide `AUTH_HOST=0.0.0.0` inside the container, restrict the host port to loopback, and inject the secret environment at runtime (never into image layers).
