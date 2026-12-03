# Best Data Offer Zone — Full Documentation

## Overview

Best Data Offer Zone (BDOZ) is a Flask-based mobile data bundle reseller platform. The admin purchases data from a provider (ElsBee or DataMart) and marks it up. Agents and subagents resell it to customers via purchase links or their own dashboards.

**Live URL:** https://bestdataofferzone.shop  
**Tech Stack:** Flask, SQLAlchemy, PostgreSQL (prod) / SQLite (dev), Paystack, ElsBee API, DataMart API

### PMU in-app bundle checkout

Active or executive PMU members sign in to PMU and open **Data bundles**. The
BDOZ link `/buy/pmu` directs members to that screen (via PMU sign-in when
needed); purchases stay inside PMU. Card checkout uses Paystack Inline; mobile
money uses a phone prompt and, where needed, an OTP. Some payment providers may
require an additional authentication step that the app cannot control.

BDOZ uses the first admin's active API price and active base cost; bundles below
cost, without a base cost, or on disabled networks are unavailable. The displayed
total adds the existing 3% Paystack fee. Prices are rechecked before payment.
BDOZ's Paystack account receives the payment. The PMU backend identifies the
signed-in member; BDOZ independently verifies eligibility before creating each
order. A PMU ID alone proves eligibility, not identity; only the authenticated
PMU backend can access the checkout API. Verification is subject to PMU's
300-per-source-IP-per-hour limit and fails closed if unavailable.

Deployment, after backing up the BDOZ database:

1. Deploy both updated applications. After backing up the BDOZ database, open
   `/admin/repair-order-retry-columns` and use **Repair PMU checkout and
   storefront commerce tables** to create or upgrade `pmu_purchases`, including
   its unique request and transaction indexes. Confirm the page reports PMU
   checkout schema ready before enabling purchases. If repair fails, check the
   application error log; duplicate existing values can prevent index creation.
   `RUN_MIGRATIONS=1` creates the table on new installations but does not
   upgrade an existing version of it.
2. Privately configure two distinct random secrets of at least 32 characters:
   PMU `member_verification_api_key` must match BDOZ `PMU_PARTNER_API_KEY`;
   PMU `bdoz_checkout_partner_key` must match BDOZ `PMU_CHECKOUT_PARTNER_KEY`.
   Do not reuse the keys or put them in browser code, URLs, logs or source files.
   The checkout key grants access to the private partner API and must be kept
   exclusively on the two servers. Restart both applications after configuration.
3. Configure BDOZ's Paystack secret and the signed Paystack webhook at
   `https://bestdataofferzone.shop/webhook/paystack`, enable required card and
   Ghana mobile-money channels, and configure active API and base prices and
   delivery providers. PMU needs PHP cURL and outbound HTTPS to BDOZ; BDOZ needs
   outbound HTTPS to PMU, Paystack and the delivery providers. The host must
   route the BDOZ domain to the Flask application rather than a directory listing.
4. Before real purchases, test the full flow with test credentials, including
   successful and unsuccessful payments, delayed webhooks and provider timeouts.
   A production integration has not been verified by the local tests.

Payments settle only after a signed success event or server-side verification
confirms the exact recorded pesewa amount, reference and GHS currency. Each
purchase is linked to its PMU member ID. Initialization and provider timeouts
are not automatically retried; members should check order history and contact
BDOZ support rather than pay again. In **All Orders → Manage PMU purchases**,
an administrator must independently confirm uncertain provider outcomes.
Admins can retry a paid, failed PMU order only after confirming the prior
delivery failed; refunded orders cannot be retried. The original customer
reference stays unchanged. Provider-confirmed status updates are recorded
without issuing a refund. Uncertain retries remain on hold and require provider
reconciliation after at least five minutes.
PMU allows separate purchases for the same recipient and network even when an
earlier order is active. Each purchase can be charged and delivered separately;
request IDs and payment settlement still prevent the same purchase from being
submitted twice. Existing on-hold orders are not automatically resubmitted.
After payment, an explicitly rejected provider submission (such as an
insufficient provider balance) is marked failed with payment still recorded as
paid, and needs refund review. An ambiguous response, timeout, or missing
provider reference remains on hold; do not retry without confirming the outcome.
This change does not retroactively resolve existing on-hold purchases.
Only after the external customer refund is actually completed may the admin
record its reference there; the record action does not initiate a refund.

---

## User Roles

### Admin
- Owns the platform
- Sets all base/cost prices (base, agent, api, customer tiers)
- Approves new agent/subagent accounts — **approval email sent automatically**
- Shares a single wallet with all other admins (first admin's wallet)
- Manages withdrawals, announcements, audit logs, analytics
- Can buy data directly from the dashboard at cost price
- Configures which provider (ElsBee or DataMart) handles each network

### Agent
- Registered user (no referrer = agent)
- Buys data at admin's **agent price** from their wallet
- Sets their own **customer prices** for resale (must be ≥ agent price)
- Earns commission (`customer_price − cost`) on every Paystack purchase link sale
- Gets **GH₵5.00 one-time referral bonus** when a referred subagent makes their first purchase
- Has a public purchase link: `/buy/<username>`

### Subagent
- Referred by an agent (has a parent agent)
- Same earning model as agents
- Their parent agent gets the GH₵5 referral bonus on their first purchase

### Customer
- Anonymous — no account needed
- Buys via an agent/subagent's public purchase link
- Pays via Paystack (mobile money)

---

## Registration & Authentication

### Registration Flow
1. User visits `/register`, enters username, email, password, optional referrer
2. Email OTP (6-digit) sent for verification
3. Account created as **agent** (no referrer) or **subagent** (referred)
4. Status: `is_approved = False` → awaits admin approval
5. Admin receives email notification
6. Admin approves → user receives **approval email** with login link

### Login
- Email + password
- Optional 2FA via email OTP (per-user setting)
- 3 failed attempts → account locked (reset password to unlock)
- Login history tracked (IP, user agent)

### Security
- Passwords hashed with werkzeug
- HMAC-SHA256/SHA512 on all webhooks
- Rate limiting: API (60 req/min), login (3 attempts)
- Session-based auth via Flask-Login

---

## Pricing System

### Price Tiers (set by admin)

| Tier | Who pays it | Description |
|------|-------------|-------------|
| `base` | Admin cost | Actual cost from provider (ElsBee or DataMart) |
| `agent` | Agents & subagents | Admin's markup — what agents pay |
| `api` | API users | Markup for API access |
| `customer` | Direct admin sales | Admin's own resale price |

### Agent/Subagent Customer Prices
- Must be **≥ their cost** (admin's agent price) — enforced at save and order time
- Below-cost prices are hidden from the purchase link automatically
- Shown on their public purchase link

### Price Management
- Admin: `/prices` — manage all 4 tiers, sync live from ElsBee or DataMart
- Agent/Subagent: `/prices` — manage only `customer` prices
- Bulk save supported

---

## Provider System

Orders are routed to the provider selected for each network in admin settings. Supported providers are ElsBee, DataMart, DataBossHub, BrownDataHub and DataSika.

### Configuration
Set in admin panel at `/admin/provider-settings`. Stored in `SiteConfig`:
```
provider_MTN = 'elsbee' | 'datamart' | 'databosshub' | 'browndatahub' | 'datasika'
provider_AT  = same providers
provider_TEL = same providers
```

For DataSika, set `DATASIKA_API_KEY` in the server environment before selecting it. BDOZ resolves the DataSika product ID from its live catalog using the selected network and bundle size. Each purchase sends its unique BDOZ order reference as the required `Idempotency-Key`; status checks use DataSika's `terminal` flag and keep held-for-review orders on hold while they are reviewed. Keep the existing background poll running for asynchronous delivery updates.

### DataMart Network Names
DataMart uses different internal network identifiers:
| Internal | DataMart |
|---|---|
| MTN | YELLO |
| AT | AT_PREMIUM |
| TEL | TELECEL |

### DataMart Order ID
When an order is placed with DataMart, they return a numeric **Track ID** (e.g. `1667046`). This is stored in `tx.datawax_order` and used for all status polling. The external `BDOZ_` reference is sent as `ref` in the payload so DataMart can display it on their dashboard.

### Syncing Base Prices
- **From ElsBee:** Admin → Prices → "Sync from ElsBee"
- **From DataMart:** Admin → Prices → "Sync from DataMart"
- **From DataSika:** Admin → Prices → "Sync from DataSika"

---

## Buying Data

### Method 1: Dashboard (Wallet Purchase)
- Logged-in user buys from their dashboard
- Charged at **cost price** (admin's agent price) from their wallet
- No commission earned on wallet purchases
- Reference format: `BDOZ_XXXXXXXX`

### Method 2: Purchase Link (Paystack) — Safe Flow
- Anonymous customer visits `/buy/<username>`
- Selects bundle, enters recipient number, clicks Pay
- **Server creates transaction first** (`status='awaiting_payment'`) with a `PB...` reference
- Paystack opens using that same server-generated reference
- Customer pays via Paystack mobile money
- Paystack webhook fires → finds transaction by reference → places order via configured provider → credits commission
- Reference format: `PBXXXXXXXXXXXXXXXX`

> **Why this order matters:** The data order is only placed AFTER Paystack confirms payment. If payment fails, no data is sent and the provider wallet is not deducted.

### Method 3: API
- Developers call `POST /api/v1/buy` with API key
- Uses admin's `api` price tier
- Rate limited to 60 req/min
- Reference format: `API_XXXXXXXX`

### Method 4: Bulk Order
- Admin/agent buys for multiple recipients at once
- `/bulk-order` — enter numbers line by line or comma-separated
- Charged at cost price per number

---

## Order Lifecycle

```
awaiting_payment → pending → processing → completed
                           ↘ failed
                           ↘ refunded
```

`on_hold` means the order's recipient number is waiting to be verified by the provider. Provider status updates continue to be checked and automatically move the order to its latest status.

| Status | Meaning |
|--------|---------|
| `awaiting_payment` | Transaction created, waiting for Paystack payment confirmation |
| `pending` | Payment confirmed, provider order placed, awaiting processing |
| `processing` | Provider sending data to network |
| `on_hold` | Recipient number is waiting to be verified by the provider |
| `completed` | Data delivered to recipient |
| `failed` | Network issue, invalid number, etc. |
| `refunded` | Order was manually refunded by admin |

### Status Updates
1. **Paystack webhook** (`POST /webhook/paystack`) — confirms payment, places provider order
2. **ElsBee webhook** (`POST /webhook`) — real-time status push from ElsBee
3. **DataMart webhook** (`POST /webhook/datamart`) — real-time status push from DataMart
4. **Background poll** (`GET /webhook/poll`) — Render cron every 2 minutes, queries both providers and rotates through active storefront orders

### On Completion
- Delivery email sent to admin + buyer
- Seller's commission credited to wallet

### On Failure
- **Wallet orders**: Full amount refunded to buyer's wallet
- **Paystack orders**: Cost absorbed by provider wallet. Admin issues manual Paystack refund if needed. Agent keeps commission.

---

## Commission & Earnings

### How Agents Earn
- **Purchase link (Paystack)**: Earn `customer_price − cost` per completed order
- **Wallet purchases**: No commission — charged at cost price directly
- **Referral bonus**: GH₵5.00 one-time when a referred subagent makes their first purchase

### Commission Crediting
- Credited when provider marks order as `completed` (via webhook or poll)
- Also credited in Paystack webhook as a fallback
- Idempotent — duplicate credits prevented via `Earning` record check

---

## Wallet System

### Admin Wallet
- All admins share the **first admin's wallet** (central treasury)
- Top-ups, purchases, withdrawals all use this shared wallet

### Agent/Subagent Wallet
- Each has their own individual wallet
- Funded via Paystack top-up
- Deducted on wallet purchases (at cost price)
- Credited with commission on Paystack link sales

### Admin Dashboard Wallet Cards
- **Wallet Balance** — admin's shared wallet
- **Total Orders** — order count
- **Agents & Subagents Wallet** — sum of all agent and subagent wallet balances combined

### Top-Up Flow
1. User visits `/wallet/topup`
2. Pays via Paystack
3. Paystack webhook confirms → wallet credited
4. Confirmation email sent

---

## Withdrawal System

### Flow
1. User submits withdrawal request (min GH₵20.00)
2. Amount deducted from wallet immediately
3. Admin reviews pending requests at `/admin/withdrawals`
4. Admin approves (manual MoMo) or via Paystack transfer
5. User receives confirmation email
6. If rejected → amount refunded to wallet

### Withdrawal Notice
Admin can set a notice message shown to agents/subagents on the withdrawal page:
- Set at `/admin/withdrawals` → "Withdrawal Notice" input
- Displayed as a yellow 📢 banner on the withdrawal page
- Leave blank and save to clear

---

## Purchase Link

### URL Format
`/buy/<username>` or `/buy/<username-with-hyphens>`

### Safe Payment Flow
1. Customer selects bundle and enters recipient number
2. JS calls `/buy/<username>/init` → server creates transaction, returns `PB...` reference
3. Paystack opens with that reference
4. On payment success → webhook fires → provider order placed
5. Customer redirected to success page

### Seller Controls
- Toggle link on/off: `/wallet/toggle-link`
- Set operating hours: `/wallet/set-hours`
- Below-cost bundles automatically hidden from customers

---

## Order Tracking (`/track`)

Customers and agents can track orders by:
- **Reference ID** — e.g. `BDOZ_XXXX` or `PBXXXX`
- **Phone number** — shows last 20 orders for that recipient

When tracking by reference, the page queries the provider saved with the order for a live status update and refreshes the transaction if it has moved forward.

---

## Leaderboard (`/leaderboard`)

- Ranks **agents only** (not subagents)
- Ranked by **total sales** (wallet + purchase link orders combined)
- Weekly and monthly views
- **Agents/subagents see:** Rank, Agent, Sales, Orders
- **Admin sees:** Rank, Agent, Sales, Earnings, Orders

---

## REST API

**Base URL:** `https://bestdataofferzone.shop/api/v1`  
**Auth:** `X-API-KEY: <key>` header or `?api_key=<key>` query param

### Endpoints

#### `POST /api/v1/buy`
```json
Request:  { "network": "MTN", "volume": "1GB", "customer_number": "0501234567" }
Response: { "status": 1, "message": "Order placed", "reference": "API_XXX", "order_id": "123" }
```

#### `GET /api/v1/balance`
```json
Response: { "status": 1, "balance": 250.50 }
```

#### `GET /api/v1/transactions`
```json
Response: { "status": 1, "transactions": [...] }  // Last 20
```

#### `GET /api/v1/order-status?ref=<reference>`
```json
Response: { "status": "completed", "reference": "API_XXX" }
```

**Rate limit:** 60 requests/minute

---

## Admin Features

### Storefront Applications (`/storefront/application`)
- Approved agents can apply for one storefront with a requested BDOZ subdomain, optional custom domain, and business/contact details.
- BDOZ admins review applications at `/admin/storefront-applications`; rejections require a reason and can be resubmitted.
- Owners can customize the approved shop name, tagline, description, landing-page headline and subtitle, logo (PNG/JPEG/WebP, up to 5 MB), dark/light style, brand colors, sidebar background/text colors, separate sidebar shop-name and contact-section backgrounds, email/WhatsApp contact links, one of three landing layouts (Aurora Glow, Centered Spotlight, or Minimal Clean), and one of three dashboard designs (Aurora Cards, Clean Workspace, or Compact Workspace). **Settings & colors** is near the top of the owner sidebar, and the dashboard header links directly to **Shop colors & design**; the color pickers are the first section in settings. Settings save from the dedicated dashboard settings route. MySQL storefront databases need `storefronts.logo_data` expanded to `MEDIUMTEXT` before accepting logos larger than the legacy 48 KB limit. An administrator can visit `/admin/repair-order-retry-columns` and choose **Expand storefront logo storage for 5 MB uploads**, or deploy with `RUN_MIGRATIONS=1`; the settings page now reports this requirement instead of failing with a 500 error.
- The shop-owner overview shows the BDOZ top-up wallet and the separate storefront earnings wallet as distinct balances. Shop-agent dashboards also show separate prepaid bulk-order and sales-earnings balances; Paystack top-ups fund only prepaid balance.
- Regular BDOZ agents and subagents buy data from their BDOZ top-up wallet in the dashboard. Storefront agents use a separate Paystack-funded prepaid balance for catalog bulk orders; customer-sale earnings are separate.
- Data checkout pages show delivery expectations for the selected network and link to order tracking. These are manually maintained estimates, not live provider statuses; update the shared checkout notice when conditions change. The PMU partner checkout is hosted separately.
- Administrators select Off, Christmas, Happy New Month, or Happy New Year for the BDOZ landing page and dashboard. Active BDOZ dashboard themes also style the sidebar, header, greeting, and summary cards; the normal dashboard is unchanged when Off. Each storefront owner independently selects a theme for their own landing page and owner/agent dashboards under shop settings, with separate seasonal colours and a choice of Glow, Framed, or Centered designs. Seasonal colours initially use the shop's existing colours. Both controls provide a preview, an optional custom greeting, and optional start and end dates; dates are inclusive in Ghana time and the theme is off outside the scheduled dates. Leave both dates blank to keep the selection active until changed. Off is the default. Active themes show translucent falling confetti, hidden when reduced motion is requested. They attempt to play an original instrumental automatically, subject to browser autoplay restrictions; visitors can use the music icon to play or pause it, and their choice is saved in browser storage for that domain. The icon animates while playing unless reduced motion is requested.
- BDOZ AI chat uses read-only local account lookups: it answers supported account questions from the signed-in user's personal wallet, up to five personal BDOZ orders, wallet top-ups, withdrawal requests and support tickets. Ask “check TOPUP_…” or an eligible order reference for its stored status; this is not a live payment or provider check. Ask “price of MTN 1GB” for the current personal wallet-purchase price and “what about 2GB?” for the same network; the price context contains only the network and user ID and is cleared by Clear chat or an unrelated question. Customer-link and storefront prices can differ. Withdrawal fee and limit questions use current BDOZ settings. Approved, active BDOZ agents can ask about their own storefront's earnings balance and stored order statuses. The assistant is available only through the BDOZ login, not the separate storefront-agent login. The support link opens a form that users must submit themselves; chat messages are not automatically sent to support. The assistant searches built-in or admin-maintained guides and handles some common spelling mistakes. Admins can update articles under AI Knowledge; keep them current when site policies change. It does not check live provider status, create tickets, verify numbers, retry orders, or change balances. Personal order lookups exclude public customer-link, PMU, legacy unattributed orders, and shared administrator orders because they cannot be reliably attributed to the signed-in customer; shared admin wallet top-ups are also excluded. Admins can use the regular orders and wallet dashboards.

  **Optional AI fallback:** For Groq, configure `AI_PROVIDER=groq`, `GROQ_API_KEY`, `GROQ_MODEL`, and `GROQ_BASE_URL=https://api.groq.com/openai/v1`. For Google, configure `AI_PROVIDER=google`, `GOOGLE_API_KEY`, `GOOGLE_MODEL`, and optionally `GOOGLE_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai`. Alternatively, `AI_PROVIDER=openai` with that exact `OPENAI_BASE_URL`, `OPENAI_API_KEY`, and `OPENAI_MODEL` uses the Google-compatible endpoint. Choose a model available to the API key. Restart after changing settings. For other providers or when disabled, unanswered questions stay local. Account lookups remain local. Groq receives eligible general questions, optionally with a matching built-in guide; for questions blocked by the privacy filter, only the matching built-in guide may be sent for rewriting. Google receives only the guide when rewriting it. If rewriting fails, the user sees the original guide and a notice. Administrator-added guides remain local. Locally unanswered eligible questions may also be sent to the provider for a generated answer; no database records or previous chat history are sent. A basic filter blocks some personal, account, payment, code and credential patterns, but cannot detect every sensitive message: users must not include sensitive information. The provider may produce incorrect answers and cannot check accounts or current BDOZ policies. Provider errors for unanswered questions are shown to the user.
- The assistant responds to simple greetings and offers status-specific order troubleshooting. Chat history is stored in browser session storage, separated by signed-in BDOZ account; **Clear chat** removes that browser history and the server-side price context. Browser session history can remain when the same account signs back in during that browser session. Helpful/not-helpful feedback is optional. Only when the user checks the sharing box is the question saved for BDOZ administrators; the answer and account ID are not saved with feedback. Admins can see counts and the most-shared questions on AI Knowledge. Clearing chat does not delete already submitted feedback. Feedback expires after 30 days and is deleted on the next scheduled cleanup; configure the cleanup job below.

  Read-only refers to account lookups; submitted feedback is saved separately. To avoid showing cached account-specific assistant history after an account switch, the service worker no longer caches page navigations; pages require a network connection. Static assets may still be cached.

  **Existing deployment setup:** Back up the database, deploy the update, activate the app's Python environment, and run `python -m flask --app run migrate-ai-feedback` from the application root. Restart the application. Schedule `python -m flask --app run cleanup-ai-feedback` at least every five minutes using the app's virtualenv and working directory; this is required to remove expired feedback when no one uses the assistant. Expired entries are also removed when feedback is submitted or an admin opens AI Knowledge. See [StormerHost deployment](STORMERHOST_DEPLOY.md) for cPanel instructions and a phpMyAdmin alternative.
- Storefront bundle cost uses the first BDOZ administrator's active API price; bundles without an active API price or on disabled networks are unavailable. Shop owners can set an exact per-bundle agent price and a customer-price suggestion, both constrained by that API price. Existing saved prices are not automatically changed; the owner must update prices below the API price before customer sales can resume. Agents can set an exact customer price at or above the owner-set agent price; completed sale margins are split between owner and agent using these snapshots. Existing agent price markups are preserved when an owner changes the agent price. Agents can choose Classic Cards, Aurora Glow, or Minimal Clean for their public shop landing page.
- Completed customer orders credit the shop owner's storefront wallet with the owner margin and the agent's earnings wallet with the agent margin. Agents can request earnings withdrawals for owner or administrator review, according to the shop payout setting.
- Owner and agent dashboards use the BDOZ Inter font, a left navigation sidebar with a hamburger toggle on desktop and mobile, and owner-configured email/WhatsApp contact links. Dashboard overviews show the latest six shop orders with an all-orders link, polished responsive summary cards, and reduced-motion-aware transitions. Store colors use the saved primary color for actions, accent color for the header, background color for storefront pages, and selected sidebar background/text colors for dashboard navigation; shop owners can separately color the shop-name and contact-link sections without changing the main sidebar background.
- Owner dashboard pages include user management, Wallet Purchase, withdrawals, audit log, analytics, order and bundle status, support tickets, announcements, promo codes, and bundle prices. Agent pages include order tracking, transactions, wallets, top-ups, withdrawals, prices, bulk orders, leaderboard, support, promo claims, earnings, and profile.
- Shop owners can publish or remove up to 10 business flyers from **Business flyers** in the owner dashboard. Each requires a valid PNG, JPEG, or WebP image up to 2 MB and 20 million pixels, a note of up to 240 characters, and an HTTP(S) business or social link. The image can be previewed before publishing. The landing page displays two flyers per row at their original aspect ratios; additional flyers appear under **View more flyers**, and each image can be opened at full size. If an older image is unavailable, remove it and upload a valid copy. Flyers appear only on that shop's landing page. Existing agent purchase links remain available. Install the updated requirements, including Pillow, when deploying. On an existing installation, run `RUN_MIGRATIONS=1` or use `/admin/repair-order-retry-columns` and **Create missing storefront commerce tables** to create the flyer table.
- Storefront order details and reference lookup show a responsive delivery progress indicator and recorded timeline. The order-details tracker refreshes while the order is active; attention states are shown separately rather than implying delivery. The BDOZ dashboard delivery tracker also displays its latest recorded status and refreshes periodically. Actual fulfillment and provider updates depend on the existing polling and webhook configuration.
- Owners can place catalog orders from **Wallet Purchase** (formerly All Orders), paying the BDOZ API price with their BDOZ wallet or Paystack; the page retains customer order history. Owner purchases do not count as shop sales or earn storefront margin. Confirmed failed wallet orders are refunded to the BDOZ wallet and can be retried; a failed delivery already paid through Paystack can be retried without another charge. If the provider response is uncertain, the payment stays held and retry is blocked until an administrator checks the provider and reconciles the order in storefront commerce.
- Owner order submissions are held while provider acceptance is unconfirmed; only an explicit rejection or confirmed provider failure is treated as retryable. Older failed orders without reliable failure evidence require BDOZ to independently check the provider. On the storefront commerce administration page, an administrator can use **Allow owner retry** only after confirming the prior attempt was not accepted or delivered. If a previously refunded order is actually processing, review the payment separately rather than retrying or automatically changing its status. Interrupted submissions remain on hold and require provider reconciliation; no automatic retry is made.
- Customer storefront Paystack submissions are marked On Hold with payment retained before contacting the provider. A timeout, ambiguous response, or missing provider order ID requires provider reconciliation; only an explicit rejection is marked Failed. A recent active order for the same recipient and network can also prevent submission.
- In **All Orders**, administrators can manage PMU purchases and storefront orders using their dedicated links. Storefront status changes follow the existing wallet-refund and earnings rules; a confirmed failed Paystack-funded storefront order marked Paid or Refund Required may be retried only while payment is retained and no refund request exists. Shop-agent prepaid orders and refunded Paystack orders cannot be retried by this admin action. For API orders, admin retries require provider failure confirmation and retained payment, and do not charge the wallet again. A retry with an uncertain result must be reconciled with the provider before another attempt. The separate shop-owner retry rules remain unchanged.
- The **Change status** action in All Orders opens a status dialog for API, PMU and storefront orders without leaving the page and does not request an external reference for ordinary status changes. Active PMU and storefront status changes require paid/retained payment and a previously recorded provider order reference; uncertain submissions must be reconciled first.
- The dialog's **Refunded** option records an already-completed external refund for eligible failed PMU and storefront Paystack orders after explicit confirmation; it does not send money or require a refund reference. For an eligible active storefront owner or agent wallet order, it records confirmed non-delivery as Failed and applies the existing one-time wallet refund. Delivery remains Failed for wallet orders and externally refunded storefront orders; their payment state records the refund separately. Orders already refunded or requiring reconciliation cannot be refunded again.
- A failed storefront Paystack order still marked Paid can also have a completed external refund recorded; the administrator must confirm the refund was already paid. Recording it changes the payment state to Refunded and never initiates a payment.
- BDOZ wallet-funded order retries check and reserve the retry price before contacting the provider. Insufficient or missing wallets block the retry; an explicit rejection restores the reservation, while an uncertain provider response keeps it on hold until an administrator confirms the outcome. Failed orders without a recorded wallet refund require payment review before retrying, to avoid charging twice. Existing negative balances are not automatically adjusted and require account review.
- In storefront commerce, BDOZ administrators may retry a failed owner-wallet order after confirming non-delivery with the provider. A refunded owner-wallet payment is charged again only if sufficient balance is available; a retained payment is reused without another charge. Refunded Paystack payments and orders with refund requests are not retried through this action. Uncertain submissions remain on hold for reconciliation.
- Owners can post agent announcements, reply to support tickets, review shop activity, generate limited-use network/volume promo codes, and manually credit an active agent's prepaid wallet. Manual credits do not debit either owner wallet and are recorded in wallet activity and the storefront audit log. Store agents can only redeem owner-generated bundle codes; successful redemption creates a tracked free-delivery order. If fulfillment later fails, the claim is marked failed and its promo-code use is restored.
- Pending-setup storefronts show a branded preview but cannot accept orders until an administrator activates them after confirming URL and HTTPS readiness from the storefront applications page. Visitors can sign up for separate shop-only agent accounts; BDOZ and storefront registration both reject an email already used by the other account type, ignoring case. Shop-agent credentials do not authenticate on BDOZ, and BDOZ credentials do not authenticate as shop agents.
- Shop owners approve or decline membership requests. An agent path is generated from the applicant's name and becomes public at `/buy/<agent-name>` below the shop subdomain after approval. Shop agents have separate logins and can view their own orders.
- Store owners can log in from their shop URL with their BDOZ owner credentials and manage shop branding and agent requests there. Owners with BDOZ email OTP enabled must also verify the code.
- Approved storefronts remain in setup mode until a BDOZ administrator activates them. Pending shops are listed directly on the admin dashboard and can be activated there after confirming the shop URL and HTTPS are working; the storefront applications page also provides the activation control. Confirming a requested custom domain marks it verified and enables host routing. Owners receive the live storefront URL when activation succeeds.
- Customers can buy without creating a shop account: the storefront's **Buy data now** buttons and login/signup buyer link open the owner's storefront checkout at `/buy/owner` on that shop's own verified custom domain or subdomain. It displays the bundles enabled by the owner at the customer prices set for that shop. Active agents' public purchase links use `/buy/<agent-name>`.
- Storefront pages use the shop owner's uploaded storefront logo as the browser-tab icon when a logo is set; BDOZ pages outside the shop subdomain or verified custom domain retain the BDOZ icon.
- The storefront landing header shows the uploaded shop logo beside the business name, or the shop's initial if no logo has been uploaded. The BDOZ page loader uses the existing BDOZ logo and displays a text fallback if the image cannot be loaded.
- Owner-direct storefront orders are recorded without agent attribution; their full price-minus-cost margin is credited to the shop owner's storefront wallet. Existing MySQL storefront databases need the `storefront_orders.storefront_agent_id` field changed to nullable; deploy with `RUN_MIGRATIONS=1` or use `/admin/repair-order-retry-columns` and choose **Enable owner-direct storefront orders**.
- BDOZ administrators can suspend or resume storefront sales from the main dashboard or storefront applications page. Suspension blocks new purchases while preserving the owner’s BDOZ login, storefront data, and existing order history.
- The main admin dashboard storefront controls show at most one active shop and up to nine recently created suspended shops. An administrator may permanently delete storefront data only when no shop agents have ever been registered; the owner’s BDOZ account is retained, and deletion is recorded in the global admin audit log.
- If existing storefront databases lack appearance, price, or landing-design columns, deploy the update and use `/admin/repair-order-retry-columns` to **Add missing storefront design and pricing fields**, or run the configured startup migrations before using the new settings.
- Owners can add or remove active BDOZ bundles from the shop catalog. Active shop agents can set customer prices for those bundles; prices below the current BDOZ agent/base/customer cost floor are rejected. Published agent pages show only bundles with an active customer price.
- Owners can add every currently available BDOZ bundle to the shop catalog in one action; existing bundles and their saved prices are preserved, and removed bundles are reactivated.
- Bundle pricing is managed from the owner's Bundle Prices page. The Bundle Status page lists MTN, AT, and Telecel availability; marking a network out of stock keeps its bundles visible to customers with an out-of-stock tag and blocks new customer, agent bulk, and promo-code orders for that network.
- The storefront landing page includes business flyers, shopping benefits, a three-step guide, FAQs, and direct order-help links. The saved landing layout and dark/light style apply across the storefront. Shop pages use the shop's own name and colors without BDOZ or payment-provider branding; checkout, order tracking, refunds, and settlement remain on the existing payment and fulfillment workflows.
- Agent bundle catalogs group plans into collapsed network cards. Customers can search by network or bundle size, sort by size or price, and see the checkout total including the payment fee before choosing a plan.
- Customers can order from an active shop agent and pay by card or Ghanaian Mobile Money through the BDOZ Paystack account. Payment is confirmed server-side before provider fulfillment; storefront and BDOZ order trackers show timestamped delivery-status events as statuses progress. Only completed orders credit the shop's separate wallet with the customer price margin split; shop owners and agents can review order history and status timelines.
- When an MTN MoMo payer initiates a customer order and has at least two orders awaiting payment from the last 30 minutes across main-site and storefront checkouts, an SMS explains how to review MTN approvals. Reminders are limited to one per payer every five minutes and are not retried on SMS failure. Only MoMo orders initiated after this feature is deployed are counted. Back up the database and deploy the reminder tables using **Create MoMo reminder tables** on `/admin/repair-order-retry-columns`, `flask --app run migrate-momo-reminders`, `RUN_MIGRATIONS=1`, or by importing `momo_reminders_mysql.sql` into the application's MySQL database in phpMyAdmin. Failures are logged without interrupting payment.
- The admin SMS broadcast page has a **Data customers** audience combining unique valid Ghanaian data-recipient numbers from all main-site and storefront data orders with recorded MoMo payer numbers. It includes all order statuses, including unpaid and failed orders. Payer history is incomplete: only MTN payers recorded by the MoMo reminder feature are available. Preview the audience and ensure recipients have agreed to receive the message before sending; the audience is recalculated at send time. Existing MoMo reminder tables must be deployed first.
- The admin SMS broadcast page can export the same Data customers audience as an Excel workbook with `Name`, `Email`, `Mobile`, `Date`, `Custom1`, and `Custom2` columns. Mobile numbers use the `233` format; the other fields are blank because they cannot be reliably associated with each number. Additional numbers entered on the form are not included. Install the updated `requirements.txt` on the server before using the export.
- New SMS broadcasts are stored per recipient and processed by the existing scheduled order poll, up to 25 recipients per run by default (`SMS_BROADCAST_BATCH` accepts 1–100). The admin page shows pending, sending, provider-accepted, and unconfirmed counts and lists unconfirmed numbers for the latest broadcast. Provider acceptance is not delivery confirmation. Errors or interrupted attempts are marked unconfirmed and never retried automatically: check the provider before resending to avoid duplicates. Broadcasts created before this queue was deployed cannot be recovered or tracked. Back up the database, deploy the update, then use **Create SMS broadcast queue tables** on `/admin/repair-order-retry-columns` or run `RUN_MIGRATIONS=1`. Keep the scheduled poll running.
- Receipt email is optional at customer checkout. A valid email is saved with the order when provided; if omitted, Paystack receives a generated non-customer mailbox only to satisfy its email requirement, and the customer should keep the order reference to track delivery. Existing MySQL storefront databases are migrated automatically when `RUN_MIGRATIONS=1`; otherwise an administrator can use `/admin/repair-order-retry-columns` and choose **Allow optional storefront receipt email**.
- If checkout reports the shop is still being set up, a BDOZ administrator must activate it from the admin dashboard or storefront applications page. If it says the shop is paused, an administrator must resume it; payment-configuration errors require BDOZ support to review the shop setup.
- Failed paid orders can request a refund to a Ghanaian MoMo number. Administrators record the completed external refund at `/admin/storefront-commerce`; the application does not send refunds automatically.
- Shop owners can request withdrawal of available earnings to Ghanaian MoMo. Funds are reserved while a request is pending. Administrators record completed external payouts or reject the request and release the funds, with each action recorded in the shop payout ledger and admin audit log.
- The storefront checkout always uses BDOZ Paystack. Administrators manually issue and record the actual payout/refund before marking it complete.
- Active storefront order statuses are checked automatically by the existing `/webhook/poll` scheduled job, subject to its configured cooldown (240 seconds by default). Each eligible poll checks up to three shop orders by default; set `STOREFRONT_POLL_BATCH` to a value from 1 to 10 to change the batch size. The existing admin sync button remains available for an immediate manual check.
- ElsBee, DataMart and BrownDataHub delivery webhooks also trigger a provider status check for matching active storefront orders. The provider API response, not the webhook payload alone, determines the new status. DataBossHub storefront statuses use polling. Configure the relevant provider webhook and keep the scheduled poll running as a fallback.
- Owner and agent overviews show a delivery summary with the oldest active order, latest completed order, recorded delivery duration and last refresh time. Owners see shop orders; agents see only their own. The summary refreshes every minute from recorded statuses, not directly from the provider. The duration is historical, not an estimate; provider updates still depend on the configured poll and webhooks. Status emails are queued for the shop owner and the relevant active shop agent and delivered by the scheduled `/webhook/poll` job (up to five per poll, with failed deliveries retried after 15 minutes). Configure Brevo or Resend credentials and keep the poll running; delivery failures are logged. Deploy the new `storefront_order_emails` table before using this feature with `RUN_MIGRATIONS=1` or the admin repair page's **Create missing storefront commerce tables** action. Existing order events are not emailed retroactively.
- Email delivery is at-least-once: a provider timeout after accepting a message or a worker interruption can result in a duplicate email. Email failure never changes the order's payment or delivery status.
- Confirmed failed shop-agent bulk orders are refunded to the agent's prepaid wallet using the recorded debit; refund failures are logged and marked for review.
- Wildcard DNS/reverse-proxy configuration and domain verification remain external launch requirements.
- Set `STOREFRONT_BASE_DOMAIN` to the wildcard-DNS storefront domain (defaults to `bestdataofferzone.shop`). New storefront tables are created by the existing one-time `RUN_MIGRATIONS=1` startup migration.
- If startup migrations cannot be run, use `/admin/repair-order-retry-columns` after deploying the update and choose **Create missing storefront commerce tables** to add the shop, agent, catalog, order, delivery-status history, refund, payout, wallet, audit, support, announcement, and promo tables.
- Administrators manage shop balances, payout requests, and paid-order refunds at `/admin/storefront-commerce`, linked from the storefront applications page.

### User Management (`/admin/users`)
- View all users with roles, status, wallet balance
- Approve pending accounts (sends approval email)
- Activate / deactivate accounts
- Manually top up or deduct wallet balance
- Delete users

### Order Management (`/admin/orders`)
- View all orders with filters (network, status, source, date range)
- Administrators see storefront customer, agent, and owner orders in the same chronological bundle list with source **API**, the storefront owner's username, and shop name. The API filter includes those orders; the Storefront filter narrows the list to them.
- **Order Health & Lookup** searches BDOZ and storefront references or recipient numbers, displays recorded timelines, and checks active orders against the provider. Provider warnings show three or more currently failed orders updated within the last hour; pending age alone is not treated as failure.
- Revenue, cost, profit summary cards
- Manual refund, refresh statuses, retry stuck orders
- Retry failed/refunded API bundle orders; already-refunded orders are charged at the current API price, while orders whose charge was retained reuse the existing charge
- Shop owners can retry failed/refunded API orders from their own and their linked agents' order lists
- Export CSV

### Price Management (`/prices`)
- Set base, agent, api, customer prices
- Sync live prices from ElsBee or DataMart
- Bulk save

### Provider Settings (`/admin/provider-settings`)
- Switch each network (MTN, AT, TEL) between the configured bundle providers
- Changes take effect immediately for new orders

### Withdrawal Management (`/admin/withdrawals`)
- View pending + history
- Approve manually or via Paystack transfer
- Reject with reason (amount refunded)
- Set withdrawal notice for agents

### Analytics (`/admin/analytics`)
- Revenue, cost, profit (week/month)
- Top agents by sales + earnings (agents only)
- Top networks by volume
- Daily revenue chart (30 days)

### Announcements (`/admin/announcements`)
- Site-wide banners with type (info/warning/success/error)
- Optional expiry date, toggle on/off

### Audit Log (`/admin/audit-log`)
- Full history of admin actions with IP address

### Broadcast (`/admin/broadcast`)
- Send email to all agents, all subagents, or everyone
- Target: `all` | `agent` | `subagent`

---

## Checker Products (`/checker`)

- Sell WAEC/BECE result checkers via DataMart API
- Admin sets prices at `/admin/checker-prices`
- Buyer pays from wallet → serial number + PIN returned
- Failed purchases refunded immediately

---

## Webhooks

### Paystack (`POST /webhook/paystack`)
- Confirms payment for purchase link orders and top-ups
- Places provider order after payment confirmed
- Credits seller commission (idempotent)
- Falls back to matching by `reference` field if `paystack_ref` not found
- Signature: HMAC-SHA512 with `PAYSTACK_SECRET_KEY`

### ElsBee (`POST /webhook`)
- Real-time order status updates from ElsBee
- Handles refunds on failure, commission on completion
- Signature: HMAC-SHA256 with `DATABOSS_API_KEY`

### DataMart webhook (`POST /webhook`)
- Real-time order status updates from DataMart
- Uses the **same URL** as ElsBee — the handler auto-detects DataMart payloads by event name (`order.completed`, `order.failed`, etc.)
- Matches transaction by your external `BDOZ_`/`PB` ref first, then by track ID
- False `failed` statuses ignored for orders still in `pending`/`processing`
- Register URL in DataMart dashboard: `https://bestdataofferzone.shop/webhook`

### Background Poll
- On cPanel, schedule `poll_orders.py` with the application's virtualenv Python. The process reads the application's `.env` and requires `DATABASE_URL`; web-server environment variables are not automatically available to cron.
- The standalone script uses the shared poller for provider orders with a provider reference, storefront orders and queued status emails. It uses `POLL_BATCH` (default 8), `POLL_PAUSE_SECONDS` (default 0.5) and `STOREFRONT_POLL_BATCH` (default 3). The cron schedule, rather than the web endpoint cooldown, controls its frequency.
- The script prevents overlapping standalone runs. Do not schedule the web poll at the same time: its lock is independent.
- Orders without a provider reference need manual reconciliation. The poll does not resubmit orders.

---

## Environment Variables

```env
SECRET_KEY=
DATABASE_URL=                    # PostgreSQL URL (prod) or sqlite:///dev.db (dev)

MAIL_USERNAME=                   # Gmail address
MAIL_PASSWORD=                   # Gmail app password
SUPPORT_EMAIL=                   # Email that receives failure/support alerts

PAYSTACK_PUBLIC_KEY=
PAYSTACK_SECRET_KEY=

DATABOSS_API_KEY=                # ElsBee API key (also used as poll secret)
DATAMART_API_KEY=                # DataMart API key
DATAMART_WEBHOOK_SECRET=         # Secret for verifying DataMart webhook signatures
DATASIKA_API_KEY=                # DataSika Developer API key; required when DataSika is selected
DATASIKA_BASE_URL=https://nrsfvhztpzwkadwciizp.supabase.co/functions/v1

REZOLV_API_KEY=                  # Support ticket system
REZOLV_WEBHOOK_SECRET=

APP_URL=https://bestdataofferzone.shop
```

---

## CLI / Utility Scripts

Run these in the Render shell or locally:

| Script | Command | Description |
|--------|---------|-------------|
| `fix_order.py` | `python fix_order.py <ref>` | Set a specific failed order to completed |
| `fix_order.py` | `python fix_order.py --all-failed` | Set ALL failed orders to completed |
| `add_admin.py` | `python add_admin.py` | Create an admin user |
| `setup_admin.py` | `python setup_admin.py` | Initial admin setup |
| `set_customer_prices.py` | `python set_customer_prices.py` | Bulk-set customer prices |
| `fix_prices_floor.py` | `python fix_prices_floor.py` | Raise prices below cost floor |

### Flask Commands
| Command | Description |
|---------|-------------|
| `flask fix-prices-floor` | Raise any agent/subagent customer prices below their cost to the cost floor |
| `flask backfill-profits` | Credit missing profits to sellers for completed Paystack orders |
| `flask process-awaiting` | Place provider orders for all stuck `awaiting_payment` transactions |

---

## Database Models

| Model | Description |
|-------|-------------|
| `User` | All users (admin, agent, subagent) |
| `Wallet` | One wallet per user, balance in GH₵ |
| `BundlePrice` | Price tiers per user/network/volume |
| `Transaction` | All orders (data + topups) |
| `CheckerTransaction` | WAEC/BECE checker purchases |
| `Earning` | Commission records per transaction |
| `WithdrawalRequest` | Withdrawal requests |
| `SiteConfig` | Key-value site settings (maintenance, withdrawal_notice, provider_MTN, etc.) |
| `Announcement` | Site-wide banners |
| `AuditLog` | Admin action history |
| `LoginHistory` | User login events |
| `Notification` | In-app notifications |
| `OTPCode` | Email OTP codes for 2FA |
| `SupportTicket` | User support tickets |
| `TicketReply` | Replies in a support ticket thread |
| `CheckerPrice` | Admin-set prices for WAEC/BECE checkers |

### Key Transaction Fields
| Field | Description |
|---|---|
| `status` | `awaiting_payment` / `on_hold` / `pending` / `processing` / `completed` / `failed` / `refunded` |
| `provider` | Provider identifier that fulfilled the order |
| `datawax_order` | Provider's order ID/reference used for status polling |
| `payment_method` | `wallet`, `api`, or `paystack` |
| `wallet_refunded` | Whether the order's wallet charge was refunded; API retries use this to avoid duplicate charges |
| `original_reference` | Initial provider reference retained so status callbacks can resolve retried orders |
| `price_type` | `direct` / `customer` / `agent` / `base` |
| `sold_by` | `user_id` of the agent who sold (Paystack orders only) |

---

## Transaction Status Reference

| Status | Color | Meaning |
|--------|-------|---------|
| `awaiting_payment` | Purple | Waiting for Paystack payment |
| `on_hold` | Yellow | Recipient number is waiting for provider verification |
| `pending` | Amber | Payment confirmed, provider processing |
| `processing` | Blue | Data being sent to network |
| `completed` | Green | Data delivered |
| `failed` | Red | Order failed |

---

## Deployment (Render)

- **Service type:** Web Service
- **Build command:** `pip install -r requirements.txt`
- **Start command:** `gunicorn run:app` (see `Procfile`)
- **Cron job:** `GET /webhook/poll?secret=<POLL_SECRET>` every 2 minutes
- **Database:** PostgreSQL (Render managed)
- **Order retry migration:** Run once with `RUN_MIGRATIONS=1` to add transaction retry/refund columns, then remove the variable for normal starts.
- **StormerHost browser repair:** If startup migrations cannot be run, an admin can visit `/admin/repair-order-retry-columns` directly, verify the admin email/password, confirm a database backup, and add missing retry/storefront appearance columns or create only the two storefront application tables.

---

## Known Issues & Fixes Applied

| Issue | Cause | Fix |
|---|---|---|
| DataMart orders stuck on "processing" | `datawax_order` stored external `BDOZ_` ref instead of DataMart's numeric track ID | `place_order` now checks `trackId` and `id` fields in response |
| DataMart "delivered" not updating status | `"delivered"` was not in the status map | Added `"delivered"` → `completed` mapping in both poll and webhook |
| Track order returns 500 | Track page always called ElsBee API even for DataMart orders | Now routes to correct provider based on `tx.provider` |
| Broadcast email returns 500 | `NameError` — `last_error_msg` referenced but variable named `last_error` | Variable name corrected |
| Track page always 500 on load | Duplicate `{% endblock %}` content in `track.html` broke Jinja2 rendering | Duplicate content removed |
| All pending orders changed to failed | Poll was marking orders failed when DataMart returned error for wrong ref | Poll now never marks orders failed — only webhooks can do that |
| DataMart webhook not firing delivery emails | Webhook URL was set to `/webhook` (ElsBee endpoint) instead of `/webhook/datamart` | Main `/webhook` now handles both ElsBee and DataMart payloads auto-detected by event name |
| Manual status change modal not working | Modal HTML was inside `{% block scripts %}` instead of `{% block page_content %}` | Moved modal to correct block |

---

*Last updated: April 2026*
