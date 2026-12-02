"""Knowledge base search service for AI assistant RAG."""
import math
import re
import time
from types import SimpleNamespace

from app.models import KnowledgeBase

_CACHE_TTL = 300
_cached_at = 0
_cached_rows = []

_DEFAULT_ENTRIES = (
    {
        'category': 'guide',
        'title': 'Register and sign in to BDOZ',
        'content': (
            'Open /register to create an account with a username, email and '
            'password. Follow the email verification steps and wait for admin '
            'approval if required. Sign in at /login using your email and '
            'password. If two-factor authentication is enabled, enter the '
            'code sent to your email. Never share your password or OTP.'
        ),
        'keywords': 'register, registration, signup, sign up, account, login, sign in, approval, otp, verify email',
    },
    {
        'category': 'guide',
        'title': 'Reset a forgotten password',
        'content': (
            'Open /forgot-password and enter your account email. Follow the '
            'password-reset instructions sent to you. Check your spam folder '
            'and contact support if the email does not arrive. Never share '
            'your password or verification code with anyone.'
        ),
        'keywords': 'forgot, forgotten, reset, change, password, login, sign in, locked',
    },
    {
        'category': 'guide',
        'title': 'Request a BDOZ withdrawal',
        'content': (
            'Sign in and open Withdraw at /withdraw. Enter the amount, mobile '
            'money number and network, then follow the email OTP confirmation '
            'steps. Agents and subagents withdraw from their commission '
            'balance, not their data top-up wallet. Check the withdrawal page '
            'for the current minimum, limits, fee and request status; these may '
            'change. Storefront earnings have a separate payout process.'
        ),
        'keywords': 'withdraw, withdrawal, withdraw money, cashout, cash out, commission, payout, minimum, limit, fee, otp',
    },
    {
        'category': 'guide',
        'title': 'Contact support about a problem',
        'content': (
            'Sign in and open Support at /support. Submit a ticket with a '
            'subject and a description of the problem. For an order or '
            'payment issue include the reference and relevant details, but '
            'never send your password, OTP, API key or payment PIN. You can '
            'return to Support to view the ticket and reply.'
        ),
        'keywords': 'support, help, ticket, complaint, contact, problem, issue, customer service',
    },
    {
        'category': 'guide',
        'title': 'Understand order and payment statuses',
        'content': (
            'Awaiting payment means payment confirmation is still pending. '
            'Pending or processing means the order is not yet complete; on '
            'hold means it needs further processing or review. Completed is '
            'the recorded completed status; failed means the order failed. '
            'A refund depends on the order and payment method, so check the '
            'order history and contact support before paying or ordering again.'
        ),
        'keywords': 'order, payment, status, awaiting payment, pending, processing, on hold, completed, failed, refunded, meaning',
    },
    {
        'category': 'guide',
        'title': 'Buy an exam result checker',
        'content': (
            'Sign in and open /checker. Choose an available checker and enter '
            'the requested phone number. The displayed price is charged to '
            'the applicable BDOZ wallet. A successful purchase shows the '
            'serial number and PIN; keep the PIN private. Check the page for '
            'available products and prices.'
        ),
        'keywords': 'checker, exam, results, result, waec, bece, wassce, serial, pin, buy',
    },
    {
        'category': 'guide',
        'title': 'Use the BDOZ API',
        'content': (
            'Sign in and open /api-docs for the API documentation and your '
            'API key. The documentation explains how to buy bundles, check '
            'balances and order status, and configure webhooks. Keep API keys '
            'and webhook secrets private; regenerating a key replaces it.'
        ),
        'keywords': 'api, developer, integration, endpoint, api key, webhook, documentation, developer',
    },
    {
        'category': 'guide',
        'title': 'Buy data for multiple recipients',
        'content': (
            'Sign in and open Bulk Order in the dashboard. Select an available '
            'network and bundle, enter recipient numbers as requested, review '
            'the displayed cost and submit. Storefront agents use their '
            'separate shop prepaid wallet for shop bulk purchases.'
        ),
        'keywords': 'bulk, multiple, many, recipients, numbers, batch, buy, bundle, data',
    },
    {
        'category': 'guide',
        'title': 'Browse social media and subscription services',
        'content': (
            'Open /smm to browse available social media services and their '
            'displayed options and prices. Open /subscriptions for the '
            'subscription services page and follow the contact instructions '
            'shown there. Availability and prices can change.'
        ),
        'keywords': 'smm, social media, followers, subscription, subscriptions, services',
    },
    {
        'category': 'guide',
        'title': 'Buy data as a PMU member',
        'content': (
            'Eligible active or executive PMU members sign in to PMU and open '
            'Data bundles. The BDOZ link /buy/pmu directs members there. Choose '
            'an available bundle and follow the displayed payment steps. '
            'Check your order history and contact support if payment or '
            'delivery is uncertain instead of paying again.'
        ),
        'keywords': 'pmu, member, membership, data bundles, eligibility, checkout',
    },
    {
        'category': 'guide',
        'title': 'Change profile details and enable two-factor authentication',
        'content': (
            'Sign in and open /profile to update your username, email or phone '
            'number, change your password, or enable email two-factor '
            'authentication. When two-factor authentication is enabled you '
            'must enter an emailed code at sign-in. Keep your email accessible '
            'and never share your password or verification codes.'
        ),
        'keywords': 'profile, update, change, email, username, phone, password, security, two factor, 2fa, authentication',
    },
    {
        'category': 'guide',
        'title': 'Payment taken but wallet top-up not credited',
        'content': (
            'Allow time for the payment to be verified and check your wallet '
            'and transaction history. If the credit is still missing, contact '
            'support at /support with the payment reference, amount and time. '
            'Do not pay again until the first payment has been checked; never '
            'share your payment PIN, password or OTP.'
        ),
        'keywords': 'topup, top up, deposit, payment, paid, deducted, debited, missing, not credited, wallet, balance',
    },
    {
        'category': 'guide',
        'title': 'Data order not received or delayed',
        'content': (
            'Check the order reference and recipient number in your order '
            'history or tracking page. The assistant shows stored personal '
            'BDOZ statuses, not a live provider check. If delivery remains '
            'uncertain, contact support at /support with the reference, '
            'recipient, bundle and payment details. Avoid placing the order '
            'again until its outcome is confirmed.'
        ),
        'keywords': 'data, bundle, order, delivery, delayed, not received, not delivered, missing, no data',
    },
    {
        'category': 'guide',
        'title': 'Invite subagents using a referral link',
        'content': (
            'Agents can open My Subagents at /my-subagents and share their '
            'registration referral link. A person registering through the '
            'link can become their subagent, subject to email verification '
            'and admin approval. Check My Subagents and your earnings history '
            'for recorded activity; eligibility and rewards depend on the '
            'applicable referral rules.'
        ),
        'keywords': 'referral, refer, invite, subagent, subagents, registration, link, bonus, reward',
    },
    {
        'category': 'guide',
        'title': 'Manage a BDOZ customer purchase link',
        'content': (
            'Agents and subagents can share their customer purchase link '
            'from the dashboard or wallet. Set customer bundle prices in My '
            'Prices. In /wallet you can enable or disable the link and set '
            'opening hours. Customers use the link to choose an available '
            'bundle and pay online; the seller must keep prices valid.'
        ),
        'keywords': 'purchase link, customer link, seller link, share, disable, enable, opening hours, price, sales',
    },
    {
        'category': 'guide',
        'title': 'View earnings and sales commissions',
        'content': (
            'Agents and subagents can open /earnings to view their earnings '
            'history. Customer-link sales and referral activity can generate '
            'earnings under the applicable rules. Commission is separate '
            'from the BDOZ top-up wallet and storefront prepaid funds. Use '
            '/withdraw for the current BDOZ withdrawal options.'
        ),
        'keywords': 'earnings, commission, profit, sale, referral, income, earnings history',
    },
    {
        'category': 'guide',
        'title': 'Check available data bundles and prices',
        'content': (
            'Sign in and use the dashboard to see the networks, bundles and '
            'prices currently available to your account. Public customers '
            'can see available bundles and prices on their seller or shop '
            'checkout link. Prices and availability can change, so check '
            'the relevant page before paying.'
        ),
        'keywords': 'network, mtn, telecel, airteltigo, at, bundle, package, data, price, cost, available, availability',
    },
    {
        'category': 'guide',
        'title': 'Buy data using your BDOZ wallet',
        'content': (
            'For a regular BDOZ agent or subagent purchase, sign in and open the '
            'dashboard. Select a network and bundle, enter the recipient phone '
            'number, then submit the buy-data form. The purchase is charged to '
            'your BDOZ top-up wallet at your account price. If the balance is '
            'low, open Wallet / Top Up, add funds using one of the payment methods '
            'shown, then return to the dashboard. Customer purchases through a '
            'public agent link are a different flow and use online checkout.'
        ),
        'keywords': (
            'wallet, prepaid, top up, topup, buy, purchase, data, bundle, '
            'agent, subagent, balance, checkout'
        ),
    },
    {
        'category': 'guide',
        'title': 'Use a storefront agent prepaid wallet',
        'content': (
            'A storefront agent prepaid wallet is separate from the BDOZ account '
            'wallet and from the agent earnings wallet. Sign in to the shop '
            'agent dashboard, open Top up prepaid, and pay by card or Mobile '
            'Money through Paystack; only verified payments are credited. Then '
            'open Bulk order, choose an available shop bundle, enter up to 50 '
            'valid recipient numbers, and submit. The prepaid balance is charged '
            'at the current BDOZ catalog cost for each recipient. Storefront prepaid '
            'funds are not the customer checkout method; customers pay online '
            'through the shop purchase page. Earnings are separate and are '
            'withdrawable according to the shop payout process.'
        ),
        'keywords': (
            'storefront, shop agent, prepaid, wallet, topup, top up, bulk, '
            'bulk order, own order, balance, earnings, paystack, mobile money'
        ),
    },
    {
        'category': 'guide',
        'title': 'Top up your BDOZ account wallet',
        'content': (
            'To add funds to your BDOZ account wallet, sign in and open Wallet '
            'or Top Up from the dashboard. Follow the payment options and amount '
            'shown on that page, then wait for payment verification before '
            'relying on the credited balance. This BDOZ wallet is separate from '
            'a storefront agent prepaid wallet and from withdrawable earnings.'
        ),
        'keywords': (
            'wallet, topup, top up, add funds, balance, paystack, moolre, prepaid'
        ),
    },
    {
        'category': 'guide',
        'title': 'Buy data from a storefront without an account',
        'content': (
            'Customers do not need a BDOZ or shop-agent account to buy through '
            'a storefront. Open the shop owner checkout at /buy/owner or an '
            'agent checkout at /buy/<agent-name>, choose an available bundle, '
            'enter the recipient number, and pay through the checkout options '
            'shown. The shop owner controls owner-checkout customer prices; an '
            'agent checkout uses that agent’s active customer price.'
        ),
        'keywords': (
            'storefront, shop, buy, purchase, customer, no account, direct link, '
            'owner, agent, price, paystack'
        ),
    },
    {
        'category': 'guide',
        'title': 'Apply for a BDOZ storefront',
        'content': (
            'An approved BDOZ agent can sign in and open My Storefront in the '
            'dashboard, or visit /storefront/application while signed in. Submit '
            'the shop name, requested subdomain, business information, and '
            'contact details. BDOZ reviews the application; approval does not '
            'make the shop live immediately because activation and domain/HTTPS '
            'checks must still be completed by an administrator.'
        ),
        'keywords': (
            'storefront, apply, application, shop, subdomain, agent, approval, '
            'activate, domain, account'
        ),
    },
    {
        'category': 'guide',
        'title': 'Set BDOZ customer prices and share a purchase link',
        'content': (
            'BDOZ agents and subagents can manage customer bundle prices from '
            'My Prices in their dashboard. Their public link lets customers '
            'purchase without signing in; customers use the online checkout. '
            'Do not confuse customer prices or public-link payments with the '
            'agent’s own wallet purchases, which use the account price and '
            'wallet balance.'
        ),
        'keywords': (
            'my prices, customer prices, agent, subagent, link, wallet, markup, buy'
        ),
    },
    {
        'category': 'guide',
        'title': 'Track a BDOZ or storefront order',
        'content': (
            'Keep the order reference after placing a purchase. Use the dashboard '
            'transactions or order history to check BDOZ orders. Storefront '
            'customers can use the order tracking link on their shop and enter '
            'the order reference. If asking the BDOZ AI about an order, include '
            'the exact reference so it can check the order status.'
        ),
        'keywords': (
            'order, track, status, reference, pending, processing, delivery, transaction'
        ),
    },
    {
        'category': 'faq',
        'title': 'Wallet balance and earnings are different',
        'content': (
            'A BDOZ top-up wallet pays for your own BDOZ data purchases. A '
            'storefront agent prepaid wallet pays for that shop agent’s bulk '
            'orders. Earnings from customer sales are tracked separately and '
            'are subject to the applicable withdrawal process. Funds in one '
            'balance should not be assumed available in another.'
        ),
        'keywords': (
            'wallet, balance, prepaid, earnings, withdrawal, topup, difference'
        ),
    },
)

_STOP_WORDS = {
    'a', 'about', 'am', 'an', 'and', 'are', 'as', 'at', 'be', 'can', 'do',
    'for', 'from', 'had', 'has', 'have', 'how', 'i', 'in', 'is', 'it', 'me', 'my', 'of', 'on',
    'or', 'please', 'the', 'to', 'what', 'when', 'where', 'with', 'you',
    'your',
}

_QUERY_ALIASES = {
    'prepaid': {'shop', 'storefront', 'bulk', 'topup'},
    'topup': {'wallet', 'funds', 'deposit'},
    'purchase': {'buy', 'order', 'checkout'},
    'buy': {'purchase', 'order'},
    'customer': {'buyer', 'public', 'link'},
    'storefront': {'shop', 'subdomain'},
    'earnings': {'commission', 'profit', 'withdrawal'},
    'track': {'status', 'reference', 'delivery'},
    'signup': {'register', 'registration'},
    'signin': {'login'},
    'cashout': {'withdrawal', 'withdraw'},
    'withdraw': {'withdrawal'},
    'password': {'reset', 'forgot'},
    'ticket': {'support'},
    'exam': {'checker'},
}

_BROAD_TERMS = {'account', 'buy', 'data', 'order', 'payment', 'price', 'purchase', 'service'}


def _get_active_rows():
    global _cached_at, _cached_rows
    now = time.time()
    if now - _cached_at > _CACHE_TTL or not _cached_rows:
        _cached_rows = KnowledgeBase.query.filter_by(is_active=True).all()
        _cached_at = now
    return _cached_rows


def invalidate_cache():
    global _cached_at, _cached_rows
    _cached_at = 0
    _cached_rows = []


def _tokens(text):
    return {
        token[:-1] if len(token) > 3 and token.endswith('s')
        and not token.endswith(('ss', 'us', 'is')) else token
        for token in re.findall(r'[a-z0-9]+', (text or '').lower())
        if len(token) > 2 and token not in _STOP_WORDS
    }


def search(query: str, limit: int = 6) -> list:
    """Rank active admin and built-in platform guidance by query relevance."""
    if not query:
        return []
    query_tokens = _tokens(query)
    if not query_tokens:
        return []

    expanded_tokens = set(query_tokens)
    for token in query_tokens:
        expanded_tokens.update(_QUERY_ALIASES.get(token, ()))
        if token.endswith('s') and len(token) > 3:
            expanded_tokens.add(token[:-1])
        elif len(token) > 3:
            expanded_tokens.add(token + 's')

    rows = list(_get_active_rows())
    rows.extend(
        SimpleNamespace(**entry, is_active=True, is_builtin=True)
        for entry in _DEFAULT_ENTRIES
    )
    indexed_rows = [
        (row, _tokens(row.title or ''), _tokens(row.keywords or ''), _tokens(row.content or ''))
        for row in rows
    ]
    document_counts = {
        token: sum(token in (title | keywords) for _, title, keywords, _ in indexed_rows)
        for token in query_tokens
    }
    weights = {
        token: 1 + math.log((len(indexed_rows) + 1) / (document_counts[token] + 1))
        for token in query_tokens
    }
    scored = []
    seen_titles = set()
    query_phrase = ' '.join(re.findall(r'[a-z0-9]+', query.lower()))
    for row, title_tokens, keyword_tokens, content_tokens in indexed_rows:
        title = (row.title or '').lower()
        matched = expanded_tokens & (
            title_tokens | keyword_tokens | content_tokens
        )
        if not matched:
            continue
        direct_matches = query_tokens & (title_tokens | keyword_tokens | content_tokens)
        if (query_tokens & _BROAD_TERMS and direct_matches <= _BROAD_TERMS
                and query_tokens - direct_matches):
            continue
        score = (
            8 * sum(weights[token] for token in query_tokens & title_tokens)
            + 7 * sum(weights[token] for token in query_tokens & keyword_tokens)
            + len(query_tokens & content_tokens)
            + 2 * len((expanded_tokens - query_tokens) & (title_tokens | keyword_tokens))
        )
        if query_phrase and query_phrase in title:
            score += 8
        normalized_title = title.strip()
        if normalized_title in seen_titles:
            continue
        seen_titles.add(normalized_title)
        scored.append((score, len(matched), row))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [row for _, _, row in scored[:max(1, limit)]]


def get_by_category(category: str, limit: int = 20) -> list:
    rows = _get_active_rows()
    filtered = [r for r in rows if r.category == category]
    filtered.sort(key=lambda r: r.updated_at, reverse=True)
    return filtered[:limit]


def get_all_categories():
    rows = _get_active_rows()
    cats = sorted({r.category for r in rows if r.category})
    return cats
