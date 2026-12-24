# InstaStoryGo

**Public Instagram media, transparently.** — profile information and media from
the connected API for eligible Business and Creator accounts.

Brand tokens: `#F26B38` sunset orange, `#E94B83` coral, `#28202D` charcoal,
`#F6DDF8` lavender, `#FFE5D8` soft orange, `#F4F3F6` light grey, `#716A76`
secondary text. They live at the top of `app/static/css/app.css`.
The logo is inline SVG in `_header.html`; replace it there when the final
artwork is available.

Instagram profile viewer built with FastAPI, server-rendered Jinja and vanilla
JavaScript. Every profile comes from a real Instagram source; when a request
cannot be served, the app returns a specific error instead of inventing data.

The profile page uses one media gallery for posts, Reels, Stories, Highlights
and reposts. Carousel albums remain one post and keep their children grouped
under the Instagram parent media ID. The modal supports carousel navigation,
video playback and source-backed media details when the API returns them.
Stories and Highlights appear only when a configured provider returns them;
Meta Graph Business Discovery does not expose them for other accounts. Download
links are limited to API-provided HTTPS Instagram/Meta CDN media URLs.

## Three ways to connect Instagram

Meta runs three separate setups. They are not interchangeable:

| Setup | Credentials | Can read |
| --- | --- | --- |
| **Unified Login** (Facebook Login for Business) | Meta app ID + secret + `config_id` | Instagram accounts **shared with the app** |
| **Instagram Login** | Instagram app ID + secret, account authorises via OAuth | The **connected account** only |
| **Facebook Login** | Facebook user token + IG business account id | **Other** public Business/Creator accounts via Business Discovery |

Business Discovery is documented as available for the Facebook Login setup
only. The OAuth setups have no equivalent endpoint, so this app does not pretend
otherwise: lookups outside the authorised accounts return `login_scope` or
`not_assigned` with an explanation.

## Option 0 — Unified Login (recommended by Meta)

Requires a Meta app **owned by a business portfolio**, the *Manage messaging &
content on Instagram* use case, and Facebook Login for Business. Create a
configuration in **API setup with Unified login**, then set its redirect URL to
exactly:

```
https://instastorygo.com/auth/callback
```

```env
PROVIDER=unified_login
IG_UNIFIED_APP_ID=<Meta app id>
IG_UNIFIED_APP_SECRET=<Meta app secret>
IG_UNIFIED_CONFIG_ID=<configuration id>
IG_UNIFIED_REDIRECT_URI=https://instastorygo.com/auth/callback
OAUTH_SETUP_KEY=<random string>
BASE_URL=https://instastorygo.com
```

Start the flow at `https://<host>/auth/start?key=<OAUTH_SETUP_KEY>`. The user
signs in with Instagram or Facebook, picks a business portfolio and the
Instagram account to share, and Meta redirects to `/auth/callback` with a code.
The server exchanges that code at `graph.facebook.com/<version>/oauth/access_token`
for a Business Integration System User access token, stores it in
`data/unified_login.db` (mode 0600) and redirects to the shared account.

- The token is never sent to the browser; only the username is.
- `GET /me/assigned_instagram_accounts` defines what the app may read. Any other
  username returns `403 not_assigned`.
- `IG_UNIFIED_ACCESS_TOKEN` can be supplied instead of OAuth when a token is
  managed externally.

## Option 0b — Dual lookup (Unified Login + Business Discovery)

When both credential sets are present, `PROVIDER=auto` builds a dual provider:

| Requested username | Provider used |
| --- | --- |
| Shared with the Unified Login app | Unified Login |
| Any other public Business/Creator account | Business Discovery |
| Personal or private account | `422` or `403`, never fabricated |

```env
PROVIDER=dual
# Unified Login: accounts shared with the app
IG_UNIFIED_APP_ID=...
IG_UNIFIED_APP_SECRET=...
IG_UNIFIED_CONFIG_ID=...
IG_UNIFIED_ACCESS_TOKEN=...
# Business Discovery: public professional accounts
IG_ACCESS_TOKEN=...          # Facebook user token
IG_BUSINESS_ACCOUNT_ID=...   # IG id of a Page-linked professional account
```

Business Discovery requires `instagram_basic`, `instagram_manage_insights` and
`pages_read_engagement`, with Advanced Access for accounts you do not own. It
returns public profile fields and recent media only. Stories, highlights and
personal accounts remain unavailable, and no value is ever substituted.

`/api/health` reports each provider separately:

```json
{"provider":"dual","providers":{"unified_login":"valid","graph":"valid"}}
```

If a username is not assigned and Business Discovery is not configured, the
Unified Login `not_assigned` error is returned unchanged.

## Option A — Instagram Login (no Facebook Page)

1. Create a Meta app at <https://developers.facebook.com/>.
2. Add the **Instagram** product and open **API setup with Instagram login**.
3. Register a redirect URI that matches `IG_LOGIN_REDIRECT_URI`, for example
   `https://your-host/oauth/instagram/callback`.
4. Set:

```env
PROVIDER=instagram_login
IG_LOGIN_APP_ID=<app id>
IG_LOGIN_APP_SECRET=<app secret>
IG_LOGIN_REDIRECT_URI=https://your-host/oauth/instagram/callback
OAUTH_SETUP_KEY=<random string>
BASE_URL=https://your-host
```

5. Restart and open:

```
https://your-host/oauth/instagram/start?key=<OAUTH_SETUP_KEY>
```

6. Authorise the professional account. The app exchanges the code for a
   short-lived token, exchanges that for a 60-day token, stores it in
   `data/instagram_login.db` (mode 0600) and redirects to the profile page.

`IG_LOGIN_ACCESS_TOKEN` can be set instead of running OAuth, for example when
another service already holds a long-lived token.

### What Instagram Login can and cannot do

- Reads the connected account: username, name, account type, biography,
  website, profile picture, follower/following/media counts and recent media.
- Cannot read other accounts, stories or highlights.
- Tokens expire after 60 days and can be refreshed while valid. Call
  `provider.refresh()` (or extend the OAuth route) before expiry.

## Option B — Facebook Login + Business Discovery

```
GET https://graph.facebook.com/{version}/{ig-user-id}
    ?fields=business_discovery.username({target}){...}
```

Requirements:

- A Business or Creator account linked to a Facebook Page, with permissions
  `instagram_basic`, `instagram_manage_insights`, `pages_read_engagement`.
- Targets must be public Business/Creator accounts. Personal and private
  accounts are not returned.
- Stories and highlight albums are not exposed.

```env
PROVIDER=graph
IG_ACCESS_TOKEN=<facebook user token>
IG_BUSINESS_ACCOUNT_ID=<instagram user id of that account>
```

`python scripts/graph_setup.py --write` resolves the account id from a token.

## Third-party provider

`app/providers/thirdparty.py` is an opt-in adapter for a **licensed** vendor.
It activates only with `THIRD_PARTY_API_URL` and `THIRD_PARTY_API_KEY`, requires
a username in every response, and verifies exact-username lookups. No vendor is
bundled, nothing is scraped, and no login session is spoofed.

## Provenance

Every result carries `source`, `source_label`, `retrieved_at`,
`verification_status` (`verified`, `mismatch` or `unverified` for name-search
hits) and the canonical `profile_url`. Every attempt is appended to
`data/lookups.db` with the requested username, returned username, source,
timestamp, verification status, profile URL and status.

## Errors

| Situation | HTTP | Message |
| --- | --- | --- |
| Account does not exist | 404 | Account not found. |
| Private or inaccessible | 403 | Profile data unavailable. |
| Personal/unsupported account type | 422 | Account type not supported by this source. |
| Other account under Instagram Login | 403 | Instagram Login access is limited to the connected account… |
| Account not shared with a Unified Login app | 403 | This app can only access Instagram accounts shared with it… |
| Expired or invalid token | 502 | Instagram authentication required. Check the server access token. |
| Upstream rate limit | 429 | Instagram API rate limit reached. Try again shortly. |
| Upstream error or timeout | 502 | Unable to retrieve profile. |
| Provider not configured | 503 | Instagram API not configured. |
| Name search without a capable provider | 400 | Search by username only… |
| OAuth state/code failure | 400 | Instagram authorization failed. Start the connection again. |
| Setup key missing or wrong | 403 | Instagram connection setup is locked. Provide the setup key. |

## HTTP API

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | English landing page |
| `GET` | `/{lang}/` | Landing page (`en`, `es`, `de`, `fr`, `it`) |
| `GET` | `/{username}/` | Profile page with provenance |
| `GET` | `/api/search?q=` | Resolve a username (or name search when supported) |
| `GET` | `/api/profile/{username}` | Full profile JSON |
| `GET` | `/api/download?u=&name=` | Attachment download, allowlisted CDN hosts |
| `GET` | `/api/health` | Provider, `configured`, `connected`, `token_status` |
| `GET` | `/auth/start` | Begin Unified or Instagram Login authorisation |
| `GET` | `/auth/callback` | Exchange code, store token, redirect |
| `POST` | `/auth/disconnect` | Delete the stored token |
| `GET` | `/oauth/instagram/start` | Instagram Login alias |
| `GET` | `/oauth/instagram/callback` | Instagram Login alias |
| `POST` | `/oauth/instagram/disconnect` | Instagram Login alias |
| `GET` | `/robots.txt`, `/sitemap.xml` | Crawler metadata |

## Pages

- `/{lang}/` — homepage with search
- `/{lang}/faq/` — FAQ in all five languages
- `/trust/`, `/about/`, `/privacy/`, `/terms/`, `/contact/` — information pages
- `/{slug}/` — public profile viewer

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `PROVIDER` | `auto` | `auto`, `dual`, `unified_login`, `instagram_login`, `graph` or `third_party` |
| `IG_UNIFIED_APP_ID` | empty | Meta app id for Unified Login |
| `IG_UNIFIED_APP_SECRET` | empty | Meta app secret (server-side only) |
| `IG_UNIFIED_CONFIG_ID` | empty | Login configuration id |
| `IG_UNIFIED_REDIRECT_URI` | `{BASE_URL}/auth/callback` | Must match the Meta configuration |
| `IG_UNIFIED_ACCESS_TOKEN` | empty | Pre-issued system user token |
| `IG_UNIFIED_API_BASE` | `https://graph.facebook.com` | API host |
| `IG_UNIFIED_VERSION` | `v23.0` | Graph version |
| `IG_LOGIN_APP_ID` | empty | Instagram app id |
| `IG_LOGIN_APP_SECRET` | empty | Instagram app secret (server-side only) |
| `IG_LOGIN_REDIRECT_URI` | `{BASE_URL}/oauth/instagram/callback` | OAuth redirect |
| `IG_LOGIN_ACCESS_TOKEN` | empty | Pre-issued long-lived token |
| `IG_LOGIN_API_BASE` | `https://graph.instagram.com` | API host |
| `IG_LOGIN_AUTH_BASE` | `https://api.instagram.com` | OAuth host |
| `IG_LOGIN_VERSION` | `v23.0` | Graph version |
| `OAUTH_SETUP_KEY` | empty | Required to start/replace an OAuth connection |
| `CONTACT_EMAIL` | empty | Address published on `/contact/` |
| `IG_ACCESS_TOKEN` | empty | Facebook Login token |
| `IG_BUSINESS_ACCOUNT_ID` | empty | Instagram user id for Business Discovery |
| `IG_API_VERSION` | `v21.0` | Graph API version |
| `IG_GRAPH_BASE` | `https://graph.facebook.com` | Graph API base |
| `THIRD_PARTY_API_URL` | empty | Licensed provider base URL |
| `THIRD_PARTY_API_KEY` | empty | Licensed provider key |
| `THIRD_PARTY_NAME_SEARCH` | `false` | Enable name search when supported |
| `CACHE_TTL_PROFILE` | `900` | Cache lifetime for successful lookups |
| `RATE_LIMIT_PER_MINUTE` | `60` | Per-IP limit on search/profile |
| `REQUEST_TIMEOUT` | `15` | Upstream timeout in seconds |
| `BASE_URL` | `https://instastorygo.com` | Canonical URLs, OAuth redirect and cookies; localhost is for local development only |
| `DATA_DIR` | `data` | Cache, audit log and token database |
| `DATABASE_URL` | empty | PostgreSQL URL; SQLite files are used when empty |
| `TOKEN_ENCRYPTION_KEY` | empty | Fernet key for Instagram tokens; connect is refused without it |
| `META_APP_ID` / `META_APP_SECRET` | empty | Instagram OAuth app for `/app/instagram` |
| `META_REDIRECT_URI` | `/app/instagram/callback` | Exact registered workspace OAuth redirect |
| `META_GRAPH_API_VERSION` | `v27.0` | Graph API version for workspace Instagram sync |
| `META_TOKEN_ENCRYPTION_KEY` | empty | Fernet-compatible secret material used to encrypt stored Instagram tokens |
| `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` | empty / OpenAI / `gpt-4o-mini` | OpenAI-compatible provider for the agents |
| `RAZORPAY_KEY_ID` / `RAZORPAY_KEY_SECRET` | empty | Payments; without them plan changes are refused |
| `RAZORPAY_WEBHOOK_SECRET` | empty | Webhook signature verification |
| `RAZORPAY_PLAN_IDS` | empty | JSON map of plan name to Razorpay plan id for mandates, e.g. `{"creator_pro":"plan_..."}` |
| `RAZORPAY_BASE_URL` | `https://api.razorpay.com/v1` | Override for sandbox or a stub server |
| `ISG_SCHEDULER` | `1` | Daily sync, competitor refresh and expiry jobs |
| `ISG_JOB_INTERVAL` | `300` | Scheduler poll interval in seconds |
| `ISG_RUN_LIVE_TESTS` | empty | Set to `1` to allow live network tests |

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

`.env` loads automatically; real environment variables win.

## Tests

```bash
python -m unittest discover -s tests -v
```

The suite runs without network access: provider parsing for all three setups,
dual-provider fallback and registry selection, OAuth state and token exchange,
scope limits, all error categories, provenance, audit records, deduplication and
download host restrictions. It also covers billing plans and periods, payment
verification and refunds, job scheduling, AI conversation history, notification
deduplication, and the Razorpay mandate lifecycle against a stub provider.
`TEST_DATABASE_URL` adds the PostgreSQL run.

Live checks are opt-in: they need `ISG_RUN_LIVE_TESTS=1` **and** credentials.
Without the opt-in they skip, so a stray token cannot make the suite fail on DNS.

```bash
ISG_RUN_LIVE_TESTS=1 IG_UNIFIED_ACCESS_TOKEN=... python -m unittest tests.test_live_unified -v
ISG_RUN_LIVE_TESTS=1 IG_UNIFIED_ACCESS_TOKEN=... IG_ACCESS_TOKEN=... \
  IG_BUSINESS_ACCOUNT_ID=... python -m unittest tests.test_live_dual -v
ISG_RUN_LIVE_TESTS=1 IG_LOGIN_ACCESS_TOKEN=... python -m unittest tests.test_live_login -v
ISG_RUN_LIVE_TESTS=1 IG_ACCESS_TOKEN=... IG_BUSINESS_ACCOUNT_ID=... \
  python -m unittest tests.test_live_graph -v
ISG_RUN_LIVE_TESTS=1 LLM_API_KEY=... python -m unittest tests.test_live_llm -v
```

PostgreSQL integration tests need a disposable database:

```bash
TEST_DATABASE_URL=postgresql://user:pass@host/db python -m unittest tests.test_postgres -v
```

`python scripts/verify_live.py <username>` performs one real lookup and prints
the provider, source, timestamp, verification status and profile URL.

## Verification levels

Each area is marked with the strongest level actually reached. Live checks need
real credentials and are never simulated.

| Area | Level | Notes |
| --- | --- | --- |
| Provider parsing, provenance, errors | Code + Mock-tested | Recorded fixtures and stub servers |
| OAuth state and token exchange | Code + Mock-tested | Live run needs Meta app credentials |
| Instagram sync and insights | Code + Mock-tested | 401/403/190 revokes the account; 429 is reported, not skipped |
| Competitor discovery | Code + Mock-tested | Per-account errors are stored and shown |
| AI rules engine | Code + Mock-tested | Works with no provider key |
| AI LLM execution | Code + Mock-tested | OpenAI-compatible stub; live run is opt-in |
| Conversation history | Code + Mock-tested | Scoped per owner and agent |
| Notifications and renewal jobs | Code + Mock-tested | Deduplicated per owner |
| Payments and refunds | Code + Mock-tested | Signed webhooks, provider confirmation required |
| Razorpay mandates | Code + Mock-tested | Create, activate, charge, halt, cancel against a stub |
| PostgreSQL adapter | Live-verified | Runs against a real PostgreSQL instance when `TEST_DATABASE_URL` is set |

No area is claimed as live-verified without a recorded run against the real
provider.

## Security

- Access tokens are sent only in the `Authorization` header, never in query
  strings, and are never logged. `httpx`/`httpcore` logging stays at WARNING.
- `data/instagram_login.db` and `data/unified_login.db` are created with 0600
  permissions.
- OAuth uses a signed-cookie-style `state` value with `HttpOnly`, `SameSite=Lax`
  and `Secure` when `BASE_URL` is https.
- With `OAUTH_SETUP_KEY` set, only the key holder can start or replace a
  connection. Set it in any public deployment.
- Media downloads are proxied only for `https` URLs on `.cdninstagram.com` or
  `.fbcdn.net`, and redirects are not followed.
- Usernames are validated with `^[A-Za-z0-9._]{1,30}$`; reserved words cannot
  shadow `/api`, `/oauth`, `/static` or `/data`.

## Deployment

```bash
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

Run behind TLS, set `BASE_URL` and `OAUTH_SETUP_KEY`, and keep `.env` out of
version control. The cache, audit log, rate limiter and token store are local to
the process; use one worker or move them to shared storage before scaling out.

```bash
docker build -t insta-stories-viewer .
docker run -p 8000:8000 --env-file .env -v "$PWD/data:/data" insta-stories-viewer
```

The image honours `$PORT` and stores state in `/data`, which is what Railway
expects. See [docs/DEPLOY_RAILWAY.md](docs/DEPLOY_RAILWAY.md) for the full
Railway walkthrough: volume, variables, domain, Meta redirect URI and costs.

## Legal

Not affiliated with Instagram or Meta. Media belongs to its owners. The app
reads only data the operator is authorised to access through Meta's APIs.

## Data deletion requests

Visitors can request removal of matching lookup-history and cached profile
records by emailing the address on `/data-deletion/` with the Instagram username
and InstaStoryGo page URL. After reviewing a request, an operator can remove the
app's local records with:

```bash
python -m scripts.delete_lookup_data <username> --data-dir <data-directory>
```

The command requires both `cache.db` and `lookups.db` to exist and removes only
matching lookup rows and cached profile entries. It does not revoke OAuth
connections or delete information held by Meta, a configured third-party
provider, the host, or the user's browser.
