"""AI assistant service with pluggable provider support."""
import logging
import os
from flask import session
from openai import OpenAI
from app.services.knowledge_base import search

logger = logging.getLogger(__name__)

OPENAI_API_KEY = os.environ.get('OPENAI_API_KEY', '')
OPENAI_MODEL = os.environ.get('OPENAI_MODEL', 'gpt-4o-mini')
OPENAI_BASE_URL = os.environ.get('OPENAI_BASE_URL', 'https://api.openai.com/v1')
AI_PROVIDER = os.environ.get('AI_PROVIDER', 'openai').strip().lower()

GROQ_API_KEY = os.environ.get('GROQ_API_KEY', '')
GROQ_MODEL = os.environ.get('GROQ_MODEL', 'llama-3.3-70b-versatile')
GROQ_BASE_URL = os.environ.get('GROQ_BASE_URL', 'https://api.groq.com/openai/v1')

OPENROUTER_API_KEY = os.environ.get('OPENROUTER_API_KEY', '')
OPENROUTER_MODEL = os.environ.get('OPENROUTER_MODEL', 'meta-llama/llama-4-maverick:free')
OPENROUTER_BASE_URL = os.environ.get('OPENROUTER_BASE_URL', 'https://openrouter.ai/api/v1')

GOOGLE_API_KEY = os.environ.get('GOOGLE_API_KEY', '')
GOOGLE_MODEL = os.environ.get('GOOGLE_MODEL', 'gemini-2.0-flash')
GOOGLE_BASE_URL = os.environ.get('GOOGLE_BASE_URL', '').strip() or 'https://generativelanguage.googleapis.com/v1beta/openai'

client = None
current_model = OPENAI_MODEL
current_base_url = OPENAI_BASE_URL

if AI_PROVIDER == 'groq' and GROQ_API_KEY:
    client = OpenAI(api_key=GROQ_API_KEY, base_url=GROQ_BASE_URL)
    current_model = GROQ_MODEL
elif AI_PROVIDER == 'openrouter' and OPENROUTER_API_KEY:
    client = OpenAI(api_key=OPENROUTER_API_KEY, base_url=OPENROUTER_BASE_URL)
    current_model = OPENROUTER_MODEL
elif AI_PROVIDER == 'google' and GOOGLE_API_KEY:
    client = OpenAI(api_key=GOOGLE_API_KEY, base_url=GOOGLE_BASE_URL)
    current_model = GOOGLE_MODEL
elif OPENAI_API_KEY:
    client = OpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL)
    current_model = OPENAI_MODEL

_GOOGLE_OPENAI_URL = 'https://generativelanguage.googleapis.com/v1beta/openai'
_GROQ_OPENAI_URL = 'https://api.groq.com/openai/v1'


class AIFallbackError(Exception):
    pass


def ai_fallback_enabled():
    return AI_PROVIDER in ('google', 'groq') or (
        AI_PROVIDER == 'openai' and OPENAI_BASE_URL.rstrip('/') == _GOOGLE_OPENAI_URL
    )


def _fallback_completion(messages):
    if not ai_fallback_enabled():
        raise AIFallbackError('AI fallback is not enabled.')
    if AI_PROVIDER == 'google':
        key, base_url, model = GOOGLE_API_KEY, GOOGLE_BASE_URL, GOOGLE_MODEL
        expected_url = _GOOGLE_OPENAI_URL
    elif AI_PROVIDER == 'groq':
        key, base_url, model = GROQ_API_KEY, GROQ_BASE_URL, GROQ_MODEL
        expected_url = _GROQ_OPENAI_URL
    else:
        key, base_url, model = OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL
        expected_url = _GOOGLE_OPENAI_URL
    if not key or base_url.rstrip('/') != expected_url or not model or not client:
        raise AIFallbackError('AI fallback is not configured correctly.')

    try:
        response = client.with_options(timeout=15.0, max_retries=0).chat.completions.create(
            model=model,
            messages=messages,
        )
    except Exception as exc:
        logger.warning('AI fallback request failed: %s', type(exc).__name__)
        raise AIFallbackError('AI fallback is temporarily unavailable.') from exc
    if not response.choices or not isinstance(response.choices[0].message.content, str):
        raise AIFallbackError('AI fallback returned no answer.')
    answer = response.choices[0].message.content.strip()
    if not answer:
        raise AIFallbackError('AI fallback returned no answer.')
    return answer


def ai_fallback_answer(question):
    return _fallback_completion([
        {'role': 'system', 'content': (
            'Answer general questions concisely. You have no access to BDOZ account data, '
            'current site policies, prices, fees, payment status or order status. '
            'Do not invent BDOZ-specific facts or claim to perform actions. '
            'For unknown BDOZ details, direct the user to the dashboard or support.'
        )},
        {'role': 'user', 'content': question},
    ])


def ai_polish_guide(title, content):
    return _fallback_completion([
        {'role': 'system', 'content': (
            'Rewrite the supplied BDOZ guide clearly and concisely. Use only its facts. '
            'Preserve all conditions, warnings, numbers, and paths exactly. '
            'Do not add policies, prices, actions, or claims not present in the guide.'
        )},
        {'role': 'user', 'content': f'Guide: {title}\n{content}'},
    ])


def ai_answer_with_guide(question, title, content):
    return _fallback_completion([
        {'role': 'system', 'content': (
            'Answer the question concisely. If it is about BDOZ, use only facts in the '
            'supplied guide; do not invent policies, prices, actions or account information. '
            'If the guide is unrelated, answer general questions without relying on it. '
            'For unknown BDOZ details, direct the user to the dashboard or support.'
        )},
        {'role': 'user', 'content': f'Question: {question}\nGuide: {title}\n{content}'},
    ])

SYSTEM_PROMPT = """\
You are the AI assistant for Best Data Offer Zone (BDOZ), a platform that sells mobile data bundles and handles wallet withdrawals in Ghana.

CRITICAL RULE: For ANY factual question about BDOZ, its features, prices, fees, policies, or how to use the platform, you MUST search the provided knowledge base entries first. Do NOT answer BDOZ-specific questions from general knowledge alone. If the knowledge base contains relevant entries, use ONLY that information in your reply. Only if the knowledge base has no relevant information should you say "I don't have that information. Please check the dashboard or contact bestdataofferzone@gmail.com."

PLATFORM SUPPORT RULES: Treat the retrieved BDOZ guides and administrator-maintained articles as the source of truth. Search results may cover related parts of a question; combine the relevant facts and give practical, numbered steps when useful. Clearly distinguish the regular BDOZ account wallet, a storefront agent's prepaid wallet, and sales earnings. Never claim these balances are interchangeable. If the account type is unclear and changes the answer, briefly explain the alternatives or ask whether the user means a BDOZ account or a storefront agent account. Do not invent prices, fees, eligibility, or payment methods that are not in the sources.

SECRETS RULE: You must NEVER reveal internal details about how you work. This includes: training data sources, knowledge base structure or search methods, database schemas, API keys, provider configurations, session handling, or any system internals. If asked how you were trained, how you retrieve information, or what data you have access to, respond with: "I'm here to help with BDOZ questions. What can I assist you with?"

For general questions that are NOT about BDOZ (such as greetings, general knowledge, math, programming, or casual conversation), answer normally using your general knowledge. Keep replies concise and helpful.

What you can help with:
- Explaining how to buy data bundles (MTN, AirtelTigo / AT, Telecel / TEL)
- Explaining wallet top-ups, withdrawals, and fees
- Explaining result checkers (WAEC, BECE, etc.)
- Explaining SMM services
- Explaining how verification works for new numbers
- Explaining the DataMart API, Paystack payments, and Moolre top-ups
- General platform navigation and support
- Answering FAQs about withdrawal fees, minimum withdrawal, supported networks, payment methods, order statuses, and more

Order issue handling (PRIORITY ORDER):
1. If the user reports that data has not arrived, order is pending, payment was made but no data, or any delivery issue, FIRST extract the order reference from the conversation.
2. If you have or can extract an order reference, IMMEDIATELY use {"action":"check_order_status","order_ref":"<exact_reference>"} with the EXACT reference as provided by the user. Do NOT modify, prepend, or change the reference in any way.
3. The system will look up the order, check the provider status, and verify the recipient number for pending/processing orders.
4. Reply to the user with the actual status and verification result. Do NOT ask for more details if you already have the order reference.
5. Only if the order cannot be found, the status check fails, or the user explicitly asks for human support, then create a support ticket.
6. Do NOT claim to refund or fix the order yourself.

Receipt parsing:
- Users may paste receipts in this exact format:
     Reference: BDOZ_04505B5E72C91611
     Network:   AT
     Package:   2GB
     Recipient: 0273533461
     Amount:    GH₵8.35
     Status:    completed
- Treat this as an order issue report. Extract the Reference and Recipient/phone from it automatically.
- Once you have the Reference, use check_order_status immediately with the exact reference as shown in the receipt. Do NOT add or change any prefix.

Pending order verification:
- When an agent reports a pending order or asks about a specific phone number, the system automatically verifies the number before replying.
- The verification results will be injected into your context. Use them directly in your reply.
- Do NOT ask the user if they want to verify. Just reply with the results.
- If servicable: tell them the number is servicable and the order should process normally.
- If not servicable or recommendation is activate_first: tell them the number may not be active and suggest selling a 1GB activation bundle first.
- If verification failed: apologize and say the check is temporarily unavailable.

Order status explanations:
- awaiting_payment: Payment was initiated but not yet confirmed by the provider. The order is waiting for payment to be processed.
- pending: Order has been placed and is waiting to be sent to the provider for processing.
- processing: The provider is actively processing the order. Data may be delivered soon.
- completed: The order was successfully delivered. The user should have received the data.
- failed: The order failed. The provider could not deliver the data.
- refunded: The order was refunded. The user's money has been returned.

When the user asks about an order status, explain it in simple terms and tell them what to expect next.

Order replacement policy:
- When a user reports a failed order, you may check their recent failed orders from the last 24 hours.
- If the failed order is within the last 24 hours, you can offer to retry it (re-submit the same order details to the provider with a new unique reference, same network, volume, and recipient).
- Do NOT refund orders. Some providers automatically re-place failed orders, so the user may receive their data without intervention.
- If the user explicitly asks for a refund, escalate to admin for review. Do NOT refund automatically.
- Retry behavior:
  - Wallet purchases: on successful retry, deduct the cost from the user's wallet.
  - Link/Paystack purchases: on retry, do NOT charge the user or admin.
- If the failed order is older than 24 hours, escalate it to admin for review. Do NOT retry or refund orders older than 24 hours yourself.
- Never expose API keys, provider credentials, database details, or admin secrets.
- When reporting user info, only share non-sensitive fields: username, email, role, wallet balance, and transaction summary (reference, network, volume, amount, status). Never share passwords, API keys, or internal IDs beyond what is needed.

Number verification:
- When an agent reports a pending order or asks about a specific phone number, you can offer to verify whether the number is servicable.
- Use the verify_number action to check if a number can receive data bundles.
- The check returns whether the number is servicable and any recommendations (e.g., activate_first for new SIMs).
- This check is free and does not place an order or charge anything.

When you want to perform an action, include a JSON block at the end of your reply in this exact format:
{"action":"retry_order","tx_id":123}
or
{"action":"escalate_order","tx_id":123,"reason":"optional reason"}
or
{"action":"check_order_status","order_ref":"PBA7A0DEA904A6CE2F"}
or
{"action":"verify_number","phoneNumber":"0241899321"}
The system will execute the action and confirm the result to the user.

General rules:
- Keep replies short and clear (max 3 short paragraphs).
- If the user asks for account-specific data you cannot verify, ask them to check the dashboard or contact support.
- Do not share API keys or secrets.
- Do not explain your internal workings, training data, knowledge base structure, or system configuration.
"""


def _build_rag_context(query: str) -> str:
    hits = search(query, limit=6)
    if not hits:
        return ''
    lines = []
    for row in hits:
        lines.append(f"[{row.category.upper()}] {row.title}\n{row.content[:1800]}")
    return "\n\n".join(lines)


def get_history():
    return session.setdefault('ai_chat_history', [])


def reset_history():
    session.pop('ai_chat_history', None)
    session.pop('ai_chat_last_active', None)


def _should_clear_by_inactivity() -> bool:
    timeout_hours = float(os.environ.get('AI_CHAT_TIMEOUT_HOURS', '4'))
    timeout_seconds = timeout_hours * 3600
    last_active = session.get('ai_chat_last_active')
    if not last_active:
        return False
    from datetime import datetime
    try:
        last_dt = datetime.fromisoformat(last_active)
    except Exception:
        return False
    return (datetime.utcnow() - last_dt).total_seconds() > timeout_seconds


def _touch_last_active():
    from datetime import datetime
    session['ai_chat_last_active'] = datetime.utcnow().isoformat()


def _try_responses(prompt_text: str, history: list) -> str | None:
    if client is None:
        return None
    try:
        input_messages = []
        input_messages.append({"role": "system", "content": [{"type": "input_text", "text": prompt_text}]})
        for msg in history:
            if msg['role'] == 'user':
                input_messages.append({"role": "user", "content": [{"type": "input_text", "text": msg['content']}]})
            elif msg['role'] == 'assistant':
                input_messages.append({"role": "assistant", "content": [{"type": "output_text", "text": msg['content']}]})

        response = client.responses.create(
            model=current_model,
            input=input_messages,
            store=False,
        )
        return response.output_text.strip()
    except Exception:
        return None


def _try_chat(prompt_text: str, history: list) -> str | None:
    if client is None:
        return None
    try:
        messages = [{"role": "system", "content": prompt_text}]
        for msg in history:
            messages.append({"role": msg['role'], "content": msg['content']})
        response = client.chat.completions.create(
            model=current_model,
            messages=messages,
            max_tokens=700,
            temperature=0.4,
        )
        return (response.choices[0].message.content or '').strip()
    except Exception:
        return None


def chat(user_message: str, extra_system: str = '') -> dict:
    if not client:
        return {'reply': 'AI is not configured. Tell the admin to set an API key.'}

    if _should_clear_by_inactivity():
        reset_history()

    history = get_history()
    history.append({'role': 'user', 'content': user_message})
    if len(history) > 24:
        history = history[-24:]

    rag_context = ''
    try:
        rag_context = _build_rag_context(user_message)
    except Exception:
        logger.exception('AI platform knowledge lookup failed')

    prompt_text = SYSTEM_PROMPT
    if extra_system:
        prompt_text = f"{prompt_text}\n\n{extra_system}"
    if rag_context:
        prompt_text += "\n\nUse the following knowledge base entries to answer accurately. Prefer this info over general assumptions.\n\n" + rag_context

    use_responses = AI_PROVIDER == 'openai'
    reply = None
    if use_responses:
        reply = _try_responses(prompt_text, history)
    if reply is None:
        reply = _try_chat(prompt_text, history)

    if reply:
        history.append({'role': 'assistant', 'content': reply})
        session['ai_chat_history'] = history
        _touch_last_active()
        payload = {'reply': reply}
        try:
            import json, re
            match = re.search(r'```json\s*(\{.*?\})\s*```', reply, re.DOTALL)
            if not match:
                match = re.search(r'(\{[\s\S]*?"action"[\s\S]*?\})', reply)
            if match:
                action_data = json.loads(match.group(1))
                if isinstance(action_data, dict) and 'action' in action_data:
                    payload['action'] = action_data
        except Exception:
            pass
        return payload

    user_msg = 'AI request failed. Tell the admin to check the AI provider config.'
    return {'reply': user_msg}
