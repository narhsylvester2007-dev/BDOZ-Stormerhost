"""Knowledge base search service for AI assistant RAG."""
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
    'for', 'from', 'how', 'i', 'in', 'is', 'it', 'me', 'my', 'of', 'on',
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
}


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
        token for token in re.findall(r'[a-z0-9]+', (text or '').lower())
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
        SimpleNamespace(**entry, is_active=True)
        for entry in _DEFAULT_ENTRIES
    )
    scored = []
    seen_titles = set()
    query_phrase = ' '.join(re.findall(r'[a-z0-9]+', query.lower()))
    for row in rows:
        title = (row.title or '').lower()
        title_tokens = _tokens(title)
        keyword_tokens = _tokens(row.keywords or '')
        content_tokens = _tokens(row.content or '')
        matched = expanded_tokens & (
            title_tokens | keyword_tokens | content_tokens
        )
        if not matched:
            continue
        score = (
            4 * len(expanded_tokens & title_tokens)
            + 3 * len(expanded_tokens & keyword_tokens)
            + len(expanded_tokens & content_tokens)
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
