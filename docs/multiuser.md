# Multi-user CADBridge

`AUTH_MODE=oauth` enables individual identities, cloud connections, and isolated drawing caches.
The default `AUTH_MODE=static` preserves the existing single-credential deployment.

## What is implemented

- MCP protected-resource discovery and a `WWW-Authenticate` challenge pointing to it.
- JWT verification against a fixed issuer, JWKS URL, resource audience, expiry, and required scope.
  Only RS256/ES256 signatures are accepted. Google/Microsoft storage tokens are not MCP credentials.
- `/account`: browser sign-in, separate Google/Microsoft consent, folder selection by ID/path,
  and individual disconnect/sign-out. The server verifies folder access before saving a connection.
- Authorization-code flows with S256 PKCE, state validation, secure HttpOnly cookies, short-lived
  sessions, CSRF protection, and binding of each cloud callback to the signed-in person.
- Refresh tokens and optional client secrets encrypted with Fernet; atomic writes use mode 0600.
  The encryption key belongs in a secret manager, separately from the encrypted files.
- Per-request cloud clients and parsed drawing state. Disk caches are separated by the hash of
  issuer/subject and by connection identity. Changing or reconnecting an account creates a fresh cache namespace.
- `GET /connections/health`: authenticated, uncached checks of the caller's connections. A failed
  check returns 503; an unconnected user gets 409. `/healthz` remains public process liveness only.
- Source version and modification time in drawing file references, and individual identity hashes
  in HTTP audit logs. Logs do not contain OAuth callback query strings or credential values.

Global `LOCAL_ROOT`, service-account keys and application-only Microsoft credentials are **ignored**
in OAuth mode. A person without a connection cannot fall back to shared storage. Tool arguments
cannot select another person. Cloud account access is checked before serving a cached drawing.

## Deployment requirements

This implementation is intended for **one server process / one replica** with persistent encrypted
connection storage. Token rotation uses in-process per-user locks. Do not share the connection directory
between workers, replicas, or a running CLI and web-server writer. Distributed token storage and locking
are not implemented. Request-local parsing trades repeated parsing for simple isolation.

`CACHE_MAX_MB` applies per connection namespace, not across all users. Disconnect stops new requests;
in-flight requests may finish. Old cache files are not automatically erased on disconnect/reconnect:
use a retention policy or an encrypted ephemeral cache volume. Disconnect removes CADBridge's saved
credential; revoke the app grant at Google/Microsoft to revoke consent at the provider too.

Use `docker compose -f docker-compose.oauth.yml up --build` for the multi-user container layout after configuring `.env`. This new layout has not yet been built or deployed against real OAuth services.

The existing static-mode docker-compose file mounts secrets read-only. OAuth mode needs a **separate,
writable persistent connections volume** owned by the application user, plus the cache volume. Keep
secret-manager values out of images and repositories. Run one worker and terminate HTTPS at your proxy.
Do not log request query strings at the proxy, because callbacks carry short-lived authorization codes.

## 1. Configure your authorization server

Use an OAuth authorization server that supports authorization-code + PKCE, discovery, resource audience
binding, and issuing RS256/ES256 access tokens. Configure:

- Resource/audience: your exact `https://HOST/mcp` URL.
- Scope: `cadbridge:read` (or your configured `OAUTH_REQUIRED_SCOPE`).
- Required claims: `iss`, `sub`, `aud`, `iat`, `exp`, and a space-separated `scope` or `scp` claim.
- A browser portal OAuth client with exact callback `https://HOST/account/callback`.
- Client registration compatible with your Claude organization: a pre-registered Claude client,
  dynamic registration, or client-ID metadata support as appropriate for your authorization server.

CADBridge is a resource server, **not an authorization server**. It does not register Claude clients,
issue MCP tokens, or turn a Google Drive access token into a CADBridge login. The authorization server
must grant access to the same subject for the browser portal and Claude. If your IdP uses pairwise subjects,
configure a shared subject policy; otherwise the two clients may appear as different users.

## 2. Register cloud applications

For Google, enable Drive API and register a **Web application** OAuth client. Add callback
`https://HOST/account/callback/gdrive`; configure the consent screen and test users or verification
as required by Google. The requested scope is `https://www.googleapis.com/auth/drive.readonly`.
Google's scope grants broad read access; CADBridge further confines operations to the selected folder.

For Microsoft, register a **Web application** client and add callback
`https://HOST/account/callback/onedrive`. Enable the account types you need, including personal Microsoft
accounts if desired. Request delegated `Files.Read` and `offline_access`. The portal uses the signed-in
user's default OneDrive and a folder path. SharePoint library selection in the portal is not implemented;
the administrator CLI can specify a drive ID, subject to the user's granted permissions.

Register exact HTTPS callbacks; do not use wildcards. App registration and user consent must be completed
with your own accounts. No real provider registration or consent was performed during implementation.

## 3. Configure and start

Copy `.env.multiuser.example` to `.env`, replace placeholder URLs and client IDs, provide client secrets
through your secret manager, and generate a Fernet key using the command in that example. Preserve the key:
losing it makes existing connections unreadable. Automated encryption-key rotation is not implemented.

```bash
python -m cadbridge.server
```

The server refuses partial/invalid OAuth configuration. To omit browser onboarding and use the CLI instead,
leave all three portal fields unset: `OAUTH_CLIENT_ID`, `OAUTH_AUTHORIZATION_ENDPOINT`, `OAUTH_TOKEN_ENDPOINT`.

## 4. Connect each user

1. Open `https://HOST/account` and sign in with the CADBridge identity provider.
2. Enter a Google folder ID or OneDrive folder path, then complete provider consent.
3. Add `https://HOST/mcp` as a custom connector in Claude and sign in as the same person.
4. Ask: “List all drawings, including subfolders.” Each user should see only their configured folders.

The sample Google folder created for this project has ID `1Dtn0HmNtxxY_pO_1ISTQjC7GhBce4M49`.
Its expected recursive drawing count is three. The PDFs and bills remain document-connector inputs;
CADBridge exposes only DWG/DXF tools.

If a user has not linked a cloud account, MCP returns 409 with a connection instruction. The account
page must currently be opened separately; automatic in-chat onboarding/elicitation is not implemented.

## Optional administrator-assisted connection

For a locally operated installation, `python -m cadbridge.connect --help` provides browser OAuth with a
loopback callback. Register a Google **Desktop** OAuth client for `--google-client-json`; a Microsoft public
client must allow the loopback redirect URI. Do not use the Web client registration above for this path.
Use the actual, verified CADBridge authorization-server `sub`, not an assumed email address.

```bash
python -m cadbridge.connect --provider gdrive --subject VERIFIED_SUB \
  --google-client-json /secure/google-desktop-client.json --root GOOGLE_FOLDER_ID
python -m cadbridge.connect --provider onedrive --subject VERIFIED_SUB \
  --client-id MICROSOFT_PUBLIC_CLIENT_ID --root /Projects/Drawings
python -m cadbridge.connect --provider gdrive --subject VERIFIED_SUB --disconnect
```

The CLI needs the same issuer, encryption key and connection store as the server. Stop the server while
using the CLI to change its store. Never provide credentials through Claude chat or command-line arguments.

## Verification and remaining work

Automated tests cover signed-token rejection, discovery, real in-process HTTP MCP calls, concurrent user
isolation, guessing another user's file ID, cache separation, disconnect, encrypted storage, rotated refresh
tokens, PKCE/state, CSRF, browser sign-in, and cloud callback identity binding. Cloud token exchanges and APIs
are mocked in those tests; they are not proof of live OAuth interoperability.

Still required before a live multi-user demo: actual authorization-server/client registration, HTTPS hosting,
Google/Microsoft registration and consent, and an end-to-end Claude test with two real users. Native DWG
conversion still needs a converter and representative project DWGs. Revision comparison, sheet registers,
visual folder browsing, cross-document routing, and distributed deployment are future work.

References: [MCP authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization),
[Google OAuth desktop flow](https://developers.google.com/identity/protocols/oauth2/native-app),
[Microsoft authorization-code flow](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-auth-code-flow).
