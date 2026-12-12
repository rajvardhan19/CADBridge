# CADBridge

**Multi-user OAuth mode is now available in the code:** see [setup and current limitations](docs/multiuser.md) and [configuration example](.env.multiuser.example). The original shared-token mode remains the default. Live multi-user deployment and cloud sign-in still require app registration and end-to-end validation.

CADBridge is a remote [MCP](https://modelcontextprotocol.io) server that lets Claude **read AutoCAD
drawings (DWG and DXF)** stored in **OneDrive / SharePoint**, **Google Drive**, or a **local folder**, and
answer questions about them: layers, text, title blocks, block counts, dimensions, geometry, extents,
and a rendered preview image.

It is **read-only**. It never creates, changes, moves or deletes anything in your drive, and it can only
see one configured folder per storage provider.

```
Claude ──HTTPS──▶ your proxy / host ──▶ CADBridge /mcp ──▶ OneDrive · SharePoint · Google Drive · local folder
                                          │
                                          ├─ DWG → DXF (ODA File Converter or LibreDWG)
                                          └─ ezdxf: parse, analyse, render
```

**Contents:** [Tools](#tools) · [Install](#install) · [Configuration](#configuration) ·
[Run locally](#run-locally) · [Docker](#docker) · [Deploy with HTTPS](#deploy-with-https) ·
[OneDrive / SharePoint](#onedrive--sharepoint-setup) · [Google Drive](#google-drive-setup) ·
[DWG support](#dwg-support) · [Add to Claude](#add-cadbridge-to-claude) · [Example prompts](#example-prompts) ·
[Troubleshooting](#troubleshooting) · [Security model](#security-model) · [v2 plan: per-user sign-in](#v2-plan-per-user-sign-in) ·
[Development](#development) · [Verification status](#verification-status)

---

## Tools

Every tool is annotated `readOnlyHint: true`, `destructiveHint: false`. Every tool takes `provider`
(defaults to `DEFAULT_PROVIDER`; the allowed values are the providers configured on the server). Tools
that read a drawing take `file_id`, which is the `id` returned by `list_drawings`.

| Tool | What it returns |
|---|---|
| `list_drawings(provider, folder?, recursive?, name_contains?)` | `.dwg`/`.dxf` files: id, name, path, size, modified time |
| `get_drawing_summary(provider, file_id)` | DXF/AutoCAD version, units, extents, layer count, block count, entity counts by type, paper-space layouts |
| `list_layers(provider, file_id)` | name, color, true color, linetype, on/off, frozen, locked, plot, entity count per layer |
| `extract_text(provider, file_id, layer?, contains?, include_block_definitions?)` | TEXT, MTEXT, multileader text and attribute values, with layer, layout and position |
| `list_blocks(provider, file_id, name_contains?, include_anonymous?)` | block names, insert counts (total and per layout), attribute tags, attribute values of the first inserts (title blocks), dynamic-block instances folded into their block |
| `get_entities(provider, file_id, layer?, entity_type?, layout?)` | compact geometry: type, layer, key coordinates, length/area where meaningful, block name for inserts |
| `get_dimensions(provider, file_id, layer?)` | DIMENSION entities: measured value, text override, displayed text, style, definition points |
| `render_preview(provider, file_id, layers?, layout?, max_size?)` | PNG image (longest side ≤ 2000 px) plus a short JSON caption |

**Paging and size.** Every list-style tool is paginated: `limit` defaults to 200 and is capped at 1000,
and every response includes `total`, `has_more` and `next_offset`. Responses are compact JSON (with a
matching output schema). Long strings and long vertex lists are truncated and flagged, and a page that
would exceed `RESPONSE_MAX_CHARS` is shortened with `truncated: true`. Paging stays correct when that happens.

---

## Install

Requirements: Python 3.11+ (or Docker). For DWG files, also the ODA File Converter or LibreDWG (see
[DWG support](#dwg-support)); without one, only DXF works.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Built on the official MCP Python SDK 2.x (`mcp.server.mcpserver.MCPServer`, the 2.x name for FastMCP),
streamable HTTP transport at `/mcp`, `ezdxf` for DXF, `matplotlib` for previews, `httpx` for Graph and
Drive, `pydantic` for configuration and output schemas.

## Configuration

All configuration comes from environment variables (a `.env` file in the working directory is also
read). Copy [`.env.example`](.env.example) to `.env`; every variable is documented there. Blank values
count as "not set". Secrets are only ever read from the environment and are masked in logs and errors.

| Variable | Default | Purpose |
|---|---|---|
| `CADBRIDGE_API_TOKEN` | **required** | Bearer token clients must send (≥ 32 chars). Comma-separate two tokens to rotate. |
| `DEFAULT_PROVIDER` | `local` | `local`, `onedrive` or `gdrive` |
| `LOCAL_ROOT` | — | Folder for the `local` provider |
| `MS_TENANT_ID`, `MS_CLIENT_ID`, `MS_CLIENT_SECRET` | — | Entra app (client-credentials flow) |
| `ONEDRIVE_DRIVE_ID` (or `ONEDRIVE_SITE_ID`) | — | Drive / document library to read |
| `ONEDRIVE_ROOT_FOLDER` | `/` | Folder inside the drive CADBridge is confined to |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | — | Path to the service-account key file |
| `GDRIVE_ROOT_FOLDER_ID` | — | Folder shared with the service account |
| `DWG_CONVERTER` | `none` | `oda`, `libredwg` or `none` |
| `ODA_CONVERTER_PATH` / `LIBREDWG_DWG2DXF_PATH` | `ODAFileConverter` / `dwg2dxf` | Converter executables |
| `CONVERTER_TIMEOUT_SECONDS` | `120` | Converter time limit |
| `MAX_FILE_SIZE_MB` | `100` | Largest drawing accepted |
| `CACHE_DIR`, `CACHE_MAX_MB` | system temp, `2048` | On-disk LRU cache of converted/downloaded DXF |
| `RATE_LIMIT_PER_MINUTE`, `RATE_LIMIT_BURST` | `120`, `30` | Per-token rate limit (`0` disables) |
| `HOST`, `PORT` | `127.0.0.1`, `8000` | Listen address (the Docker image sets `HOST=0.0.0.0`) |
| `ALLOWED_HOSTS` | — | Host names to accept (turns on DNS-rebinding protection) |
| `CORS_ALLOW_ORIGINS` | — | CORS is **off** unless origins are listed (Claude does not need it) |
| `MCP_STATELESS` | `true` | Stateless streamable HTTP (scales horizontally); `false` for MCP sessions |

A provider is enabled when all of its settings are present. The server refuses to start, with a plain
message, if the token is missing or short, if `DEFAULT_PROVIDER` isn't configured, or if `LOCAL_ROOT` or
`CACHE_DIR` aren't usable.

## Run locally

```bash
cp .env.example .env
# edit .env: CADBRIDGE_API_TOKEN=<long random string>, LOCAL_ROOT=/path/to/drawings, DEFAULT_PROVIDER=local
python -c "import secrets; print(secrets.token_urlsafe(48))"   # a good token

python -m cadbridge.server          # or: cadbridge
curl http://127.0.0.1:8000/healthz  # {"status":"ok"}
```

**Smoke test.** [`scripts/smoke_test.py`](scripts/smoke_test.py) checks the server over real HTTP:
health check, 401 without or with a wrong token, the tool list and read-only annotations, every tool,
the PNG preview, path-traversal refusal, and (local mode) pagination, block counting and the
no-DWG-converter error.

```bash
python scripts/smoke_test.py                     # starts its own server on sample drawings
python scripts/smoke_test.py --url http://127.0.0.1:8000/mcp --token "$CADBRIDGE_API_TOKEN"
python scripts/smoke_test.py --url https://cadbridge.example.com/mcp --token ... --provider onedrive
```

Want sample drawings? `python -m cadbridge.samples ./drawings` writes a few DXF files (layers, text, a title block, dimensions, 450 lines).

**MCP Inspector (optional).** `npx @modelcontextprotocol/inspector`, choose *Streamable HTTP*, URL
`http://localhost:8000/mcp`, and put the token in the Authentication / Bearer Token field (or add the header
`Authorization: Bearer <token>`).

## Docker

```bash
cp .env.example .env       # set CADBRIDGE_API_TOKEN, LOCAL_ROOT, ...
docker compose up --build
python scripts/smoke_test.py --url http://127.0.0.1:8000/mcp --token "<your token>"
```

The image runs as a non-root user (uid 10001). The compose file adds a read-only root filesystem,
drops all Linux capabilities, sets `no-new-privileges`, mounts the drawings folder **read-only**, keeps the
cache in a named volume, and publishes the port on `127.0.0.1` only.

* `LOCAL_ROOT` in `.env` is your host folder; compose mounts it at `/data/drawings` and points the server there.
* For Google Drive, put the key at `./secrets/gdrive-sa.json`; compose mounts `./secrets` read-only and sets the in-container path.
* Images: `docker build -t cadbridge .` (DXF only) or `docker build -t cadbridge:libredwg --target libredwg .`
  (adds LibreDWG, compiled from the GNU source release). For ODA, see [`docker/oda.Dockerfile`](docker/oda.Dockerfile).
* If you run the image with `--read-only` yourself, give `/var/cache/cadbridge` a volume or tmpfs and `/tmp` a tmpfs
  (the server refuses to start with a clear message otherwise).

## Deploy with HTTPS

Claude connects from Anthropic's servers, so CADBridge must be reachable from the **public internet over
HTTPS on port 443**, at a URL ending in `/mcp` (for example `https://cadbridge.example.com/mcp`).
URLs with other ports (like `:8443`) are not accepted. TLS is terminated by your host or reverse proxy; CADBridge
itself speaks plain HTTP.

General steps for any container host (Google Cloud Run, Azure Container Apps, Fly.io, Render, or a VM):

1. Build and push the image (`docker build -t <registry>/cadbridge:1.0.0 . && docker push ...`).
2. Put configuration in the host's **secret store / environment settings**, never in the image:
   `CADBRIDGE_API_TOKEN`, provider settings, `MS_CLIENT_SECRET`, and the Google key file (mount it as a secret file
   and point `GOOGLE_SERVICE_ACCOUNT_JSON` at it).
3. Expose container port 8000 (the image honours `PORT` if the host sets it, as Cloud Run does). Health check: `GET /healthz`.
4. Give it ~1–2 GB of memory; large drawings and DWG conversion are memory-hungry. Leave `MCP_STATELESS=true`
   if the host runs several instances.
5. Optionally set `ALLOWED_HOSTS=cadbridge.example.com`.
6. Verify: a request without the token must get **401**; then run the smoke test against the public URL.

Example (Cloud Run): `gcloud run deploy cadbridge --image <registry>/cadbridge:1.0.0 --port 8000 --memory 2Gi
--allow-unauthenticated --set-secrets CADBRIDGE_API_TOKEN=cadbridge-token:latest,MS_CLIENT_SECRET=cadbridge-ms-secret:latest
--set-env-vars DEFAULT_PROVIDER=onedrive,...`. Here `--allow-unauthenticated` means Cloud Run lets the request in and
CADBridge's bearer token does the authentication.

**Your own server** with Caddy (automatic HTTPS):

```
cadbridge.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

With nginx, disable buffering for the MCP endpoint (`proxy_buffering off;`), because responses may be
streamed as server-sent events. Set `FORWARDED_ALLOW_IPS` to your proxy's address.

**Quick test before deploying:** `cloudflared tunnel --url http://localhost:8000` gives you a temporary
`https://….trycloudflare.com` address; use `https://….trycloudflare.com/mcp` in Claude. Don't leave it running for real use.

## OneDrive / SharePoint setup

CADBridge uses Microsoft Graph with an Entra ID app registration and the **client-credentials** (app-only) flow.
This works for OneDrive for Business and SharePoint document libraries in a work or school tenant.
Consumer OneDrive (personal Microsoft accounts) cannot be reached app-only; use the new [delegated multi-user mode](docs/multiuser.md) instead (live account verification pending).

1. **Register the app.** Microsoft Entra admin center → *App registrations* → *New registration*. Single tenant;
   no redirect URI needed.
2. Copy the **Directory (tenant) ID** and **Application (client) ID**. Under *Certificates & secrets*, create a client
   secret and copy its **Value** (not the Secret ID). Note its expiry date and plan to rotate it.
3. **Permissions, least privilege first.** *API permissions* → *Add* → *Microsoft Graph* → **Application permissions**
   → **`Sites.Selected`** → *Grant admin consent*. On its own, `Sites.Selected` gives access to nothing;
   an admin then grants the app **read** access to just the site that holds your drawings:

   ```http
   POST https://graph.microsoft.com/v1.0/sites/{site-id}/permissions
   Content-Type: application/json

   {"roles": ["read"],
    "grantedToIdentities": [{"application": {"id": "<client-id>", "displayName": "CADBridge"}}]}
   ```

   (Run it in Graph Explorer as an admin with `Sites.FullControl.All`, or use PnP PowerShell:
   `Grant-PnPAzureADAppSitePermission -AppId <client-id> -DisplayName CADBridge -Site <site-url> -Permissions Read`.)
   Find the site id with `GET https://graph.microsoft.com/v1.0/sites/{hostname}:/sites/{site-path}`.
   `Files.Read.All` also works, but it lets the app read **every file in the tenant**, so avoid it.
   Microsoft also offers finer-grained `*.SelectedOperations.Selected` permissions; check its current documentation
   if you need folder-level grants.
4. **Find the drive id.** For a SharePoint library: `GET /sites/{site-id}/drives` and copy the library's `id`
   (looks like `b!…`). For a user's OneDrive: `GET /users/{user-principal-name}/drive` (or `GET /me/drive` in Graph
   Explorer while signed in as that user). A personal OneDrive is itself a SharePoint site (`…-my.sharepoint.com/personal/…`),
   so the `Sites.Selected` grant must target that site; confirm with your admin that this works in your tenant.
   Alternatively set `ONEDRIVE_SITE_ID` instead, and CADBridge uses the site's default library.
5. **Configure:**
   ```
   MS_TENANT_ID=…  MS_CLIENT_ID=…  MS_CLIENT_SECRET=…
   ONEDRIVE_DRIVE_ID=b!…
   ONEDRIVE_ROOT_FOLDER=/Projects/Drawings
   DEFAULT_PROVIDER=onedrive
   ```
6. Restart and run `python scripts/smoke_test.py --url … --token … --provider onedrive`; `list_drawings` should show your files.

Sovereign clouds: set `MS_GRAPH_BASE_URL` and `MS_AUTHORITY_HOST` (for example `https://graph.microsoft.us/v1.0`).

## Google Drive setup

1. In the Google Cloud Console, create (or pick) a project and **enable the Google Drive API**
   (*APIs & Services* → *Library*).
2. *IAM & Admin* → *Service accounts* → create one (it needs no IAM roles). *Keys* → *Add key* → *JSON* and download it.
   Keep the file out of git (`secrets/` is git-ignored). If key creation is blocked, your organization's policy
   `iam.disableServiceAccountKeyCreation` is on; ask your admin.
3. In Google Drive, **share the drawings folder with the service account's email** (`…@….iam.gserviceaccount.com`) as
   **Viewer**. For a shared drive, share the folder, or add the service account to the shared drive as a Viewer.
4. Copy the folder id from its URL: `https://drive.google.com/drive/folders/<FOLDER_ID>`.
5. Configure `GOOGLE_SERVICE_ACCOUNT_JSON=/path/key.json`, `GDRIVE_ROOT_FOLDER_ID=<FOLDER_ID>`, `DEFAULT_PROVIDER=gdrive`.

CADBridge requests only the `drive.readonly` scope. Shortcuts, Google Docs/Sheets, folders and trashed files are
never downloaded.

## DWG support

DWG is a closed format, so CADBridge converts DWG to DXF with an external tool, then caches the result on disk
(keyed by provider, file id and the file's modified time and size), so later questions about the same drawing are fast.

| `DWG_CONVERTER` | Tool | Notes |
|---|---|---|
| `oda` | [ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter) | Free; you download it and accept the Open Design Alliance license. Broadest DWG version coverage. Linux builds are Qt apps: CADBridge sets `QT_QPA_PLATFORM=offscreen`; [`docker/oda.Dockerfile`](docker/oda.Dockerfile) also wraps it in `xvfb-run`. |
| `libredwg` | [GNU LibreDWG](https://www.gnu.org/software/libredwg/) `dwg2dxf` | Free software (GPLv3). Reads R13–2018 well; versions before R13 are experimental. Built into the `libredwg` Docker target. |
| `none` | — | DWG requests return a message asking for DXF. |

Converters run as subprocesses with an argument list (no shell), a fixed temporary file name, a timeout
(`CONVERTER_TIMEOUT_SECONDS`, with the whole process group killed on expiry), a concurrency cap, and a minimal
environment that does **not** include CADBridge's secrets. A file whose extension lies (a DXF named `.dwg`, or the
reverse) is detected from its content.

## Add CADBridge to Claude

You don't upload anything to Claude. CADBridge runs on your host, and you add its **URL** in Claude as a custom connector.
Use Claude on the web or desktop; connectors can't be added from mobile.

**Pro / Max:** *Customize → Connectors* (or, in a chat, *+ → Connectors → Manage connectors*) → **+** → *Add custom connector*.
**Team / Enterprise:** an Owner adds it under *Organization settings → Connectors*; members then connect and enable it.

1. **Name:** `CADBridge`. **URL:** `https://cadbridge.example.com/mcp`.
2. **Authentication.** CADBridge v1 uses a fixed bearer token, so use the dialog's **Request headers** section
   (not the OAuth client fields): header `Authorization`, value **`Bearer <your CADBRIDGE_API_TOKEN>`**.
   Claude sends the value exactly as typed, so include the word `Bearer`. Claude stores the value and doesn't show it again.
   Authentication settings can't be edited later; to change the token, remove the connector and add it again.
3. Click *Add*, then enable CADBridge in a chat from *+ → Connectors*.

> **Important: Request headers availability.** According to Anthropic's documentation, request headers for
> custom connectors are in beta for a limited set of organizations. If your *Add custom connector* dialog has no
> **Request headers** section, Claude on the web and desktop can't send CADBridge's token yet, and the OAuth fields
> there won't help (v1 has no OAuth server). Until you have access, or when using the shared-token mode, you can:
> * use **Claude Code**: `claude mcp add --transport http cadbridge https://cadbridge.example.com/mcp --header "Authorization: Bearer <token>"`
> * or call CADBridge from the **Claude API's MCP connector**, which accepts a bearer token.
>
> Free plans are limited to one custom connector. On Team/Enterprise only Owners (and, on Enterprise, roles with
> *Manage access to Libraries*) can add connectors. With a shared header, everyone who uses the connector sends the same credential.

## Example prompts

* *List the drawings in the Projects folder.* (add "including subfolders" for `recursive`)
* *Show me all layers in Site-Plan-A.dwg and how many objects are on each. Which layers are frozen or off?*
* *Extract all text from the title block of Floor-2.dwg: sheet number, title, drawn by, date.*
* *Count the door blocks in each drawing in this folder.*
* *What units and overall extents does Elevation-North.dxf use? How many dimensions are there, and which have overridden text?*
* *Render a preview of Elevation-North.dxf showing only the WALLS and DOORS layers.*
* *Find every text that mentions "FIRE" across the drawings in /Tower.*

## Troubleshooting

| Symptom | Fix |
|---|---|
| Connector won't add | The URL must be public HTTPS on port 443, reachable from the internet, and end in `/mcp`. Check `curl https://…/healthz`. |
| No *Request headers* section in Claude | Your organization doesn't have the beta yet; see [Add to Claude](#add-cadbridge-to-claude). |
| 401 / auth errors | The header value must be `Bearer <token>` and the token must match `CADBRIDGE_API_TOKEN` exactly (no quotes, no spaces). |
| 429 Too Many Requests | Per-token rate limit; raise `RATE_LIMIT_PER_MINUTE` / `RATE_LIMIT_BURST`. |
| 421 / "Invalid Host header" | `ALLOWED_HOSTS` doesn't include the host name clients use. |
| No files listed | Check `ONEDRIVE_ROOT_FOLDER` / `GDRIVE_ROOT_FOLDER_ID`, that the app/service account has access (Sites.Selected grant, or the folder shared with the service-account email), and try `recursive: true`. |
| "app is not allowed to read the configured drive" | The `Sites.Selected` grant for the site is missing, or admin consent wasn't given. |
| "Microsoft sign-in failed (invalid_client)" | Wrong or expired `MS_CLIENT_SECRET` (use the secret's *Value*). |
| DWG fails but DXF works | No converter, or it can't read that DWG version. Check `DWG_CONVERTER`, that the executable is on `PATH`, and the logs (`converter_failed`, `converter_timeout`). Saving as DXF from AutoCAD always works. |
| Server won't start: "CACHE_DIR … is not writable" | Point `CACHE_DIR` at a writable folder; in read-only containers mount a volume or tmpfs there. |
| Preview has no text (`text_omitted: true`) | The host has no fonts; install `fonts-dejavu-core` (the Docker image includes it). |
| Responses stall behind nginx | Add `proxy_buffering off;`. |
| First answer is slow | The first request downloads (and converts) the drawing; later ones hit the cache. |
| An error mentions a request id | Search the JSON logs for that `request_id`; it shows the exception type and stack frames. |

## Security model

**What v1 protects, and how:**

* **One shared credential.** Every request except `GET /healthz` needs `Authorization: Bearer <token>`. Tokens are
  compared as SHA-256 digests with `hmac.compare_digest` (constant time, no early exit across tokens); tokens must be
  at least 32 characters; two comma-separated tokens allow zero-downtime rotation. Requests are rate-limited per token.
  The auth layer is pluggable (`cadbridge.auth.Authenticator`) so OAuth can replace it.
* **Read-only, by design and by scope.** The code has no write paths. Tests assert the cloud providers send only `GET`
  requests to Graph and Drive (the only `POST` is to the OAuth token endpoint). Credentials are read-only too:
  `Sites.Selected` with the `read` role, and Google's `drive.readonly` scope.
* **Confinement to one folder.** Every provider proves a file lies inside its configured root before reading it,
  whatever id is passed. *Local:* ids are relative paths; `..` is rejected, symlinks are resolved and must stay inside the
  root, and the final open uses `O_NOFOLLOW`. *OneDrive:* ids must look like Graph ids; the item's parent chain is walked
  **by id** up to the root folder inside the configured drive; items from other drives and `remoteItem` shortcuts are
  refused. *Google Drive:* ids must look like Drive ids; a parent chain must reach the root folder id; shortcuts are
  refused. Anything outside the root is reported exactly like a missing file. Pagination links are only followed back to
  the Graph host.
* **Drawing content is untrusted.** Text, attribute values and layer and block names are returned as data; the server
  instructions and tool descriptions tell the model never to follow instructions found in them. Control and bidi
  characters are stripped and long values truncated.
* **Converters are sandboxed** as described in [DWG support](#dwg-support).
* **Resource limits:** max file size (checked from metadata and again while streaming), response size budget, page caps,
  directory-scan cap, render entity cap, MCP request-body cap, converter timeout and concurrency.
* **Logs** are JSON lines with request id, tool, provider, file id, status and duration. They never include tokens,
  headers, secrets or drawing content; exception messages are not logged (only type and stack frames).
* **Container:** non-root, read-only root filesystem, no capabilities, `no-new-privileges`, drawings mounted read-only.
* **CORS** is disabled unless configured; DNS-rebinding protection is available via `ALLOWED_HOSTS`.

**What v1 does not do. Know these before you deploy:**

* **Anyone with the token sees everything in the configured folder.** There are no per-user permissions: whoever can
  use the connector can read every drawing in the folder. Scope the folder tightly and share the connector only with
  people who should see those drawings.
* **No per-user audit trail.** Logs identify the token, not the person.
* **The cache holds copies of drawings** (as DXF) in `CACHE_DIR` (directory `0700`, files `0600`). Treat that disk as
  sensitive: use an encrypted volume, or tmpfs if you prefer no persistence.
* **Rotate** the token and cloud secrets regularly, and immediately if one leaks.
* **Have someone review the code** before you put confidential drawings through it.

## v2 plan: per-user sign-in

The initial multi-user implementation now exists; [the multi-user guide](docs/multiuser.md) is the source of truth for implemented behavior and remaining work. The roadmap below describes the broader target.

Goal: each person signs in with their own Microsoft or Google account and sees only what they're already allowed to
open in the drive.

1. **CADBridge becomes an OAuth 2.1 protected resource** per the MCP authorization spec. It publishes
   `/.well-known/oauth-protected-resource` that points at an authorization server (Entra ID, Google, or your own IdP
   in front of them) and answers `401` with a `WWW-Authenticate` resource-metadata hint. Claude then runs the OAuth flow
   (dynamic client registration or a Client ID Metadata Document; Claude's callback is
   `https://claude.ai/api/mcp/auth_callback`).
2. **A new `Authenticator`** (in place of `StaticTokenAuthenticator`) validates access tokens: signature via the IdP's
   JWKS, issuer, audience = CADBridge, expiry and scopes. It returns a `Principal` carrying the user's identity.
   The MCP SDK's `TokenVerifier`/`AuthSettings` can do most of this.
3. **Providers act as the user.** OneDrive uses the on-behalf-of flow to get a delegated Graph token
   (`Files.Read` / `Sites.Read.All` delegated); Google uses the user's delegated token with `drive.readonly`.
   Drive permissions then apply per user, and the configured root folder becomes an optional extra limit.
4. **Cache safety across users.** `load()` already fetches metadata through the provider before every cache hit. With
   per-user tokens, that metadata call is also the permission check, so a cached copy is only served to users who can
   open the file. Rate limits and logs key on the user's id.

## Development

```bash
pip install -e ".[dev]"
pytest -q                          # tools, pagination, cache, auth/HTTP, multi-user isolation, providers, converters
python scripts/smoke_test.py       # end-to-end over HTTP
```

Layout:

```
src/cadbridge/
  server.py        app factory: middleware (CORS opt-in → request id/access log → bearer auth + rate limit), /healthz, /mcp
  config.py        settings from environment, provider detection, fail-fast validation
  auth.py          Authenticator protocol, StaticTokenAuthenticator, AuthMiddleware
  ratelimit.py     token bucket per principal
  middleware.py    request ids and access log
  logs.py          JSON logging that never records secrets or content
  service.py       providers + converter + cache + parsed-drawing LRU; single-flight loading
  cache.py         on-disk LRU of DXF keyed by provider/file id/version
  models.py        response models (output schemas)
  samples.py       sample drawing generator
  providers/       base.py (interface, path rules), local.py, onedrive.py, gdrive.py, _http.py (retries, tokens)
  cad/             dwg.py (format/version sniffing), converter.py, loader.py, analysis.py, render.py
  tools/           list_drawings, drawing tools, render_preview
tests/             pytest suite; cloud providers run against fake Graph/Drive APIs (httpx.MockTransport)
scripts/smoke_test.py
```

## Verification status

**Verified by automated tests or by running it:**

* All tools, pagination, truncation, caching (including invalidation on modified-time change and LRU eviction), auth,
  rate limiting and config validation, via the pytest suite (191 tests, Python 3.11 and 3.13).
* The HTTP transport end to end with the smoke test, with both the classic `initialize` handshake and the newer
  protocol negotiation, in stateless and stateful modes.
* OneDrive and Google Drive logic, including every confinement case, against **mocked** Graph and Drive APIs.
* The Docker image and docker-compose stack (non-root, read-only filesystem, no capabilities), with the smoke test
  passing against the container.
* **Real DWG conversion with LibreDWG 0.13.3** in the container: every tool passed on AutoCAD-made sample DWGs from
  R13, R14, 2000, 2004, 2007, 2010, 2013 and 2018 (the samples shipped in LibreDWG's source).

**Not verified:**

* Real Microsoft Graph and Google Drive accounts. The request and response shapes follow the public API docs, but the
  providers have only run against mocks. Run the smoke test against your tenant before relying on them.
* The ODA File Converter, which wasn't available here; ODA support is tested only with a fake executable that follows
  ODA's command-line format, and `docker/oda.Dockerfile` hasn't been built.
* Adding the connector in Claude, including the Request headers beta and the `claude mcp add` command.
* Deployment to a specific cloud host, and DWG files from your own projects. LibreDWG output sometimes needs ezdxf's
  recovery mode (reported in `get_drawing_summary` as `recovery`), and some DWGs it can't convert at all.
