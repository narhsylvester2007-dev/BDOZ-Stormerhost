def normalize_email(email):
    """Normalize email addresses consistently for BDOZ and storefront accounts."""
    email = (email or '').strip()
    if '@' not in email:
        return email.lower()
    local, domain = email.split('@', 1)
    local = local.lower()
    domain = domain.lower()
    if domain == 'gmail.com':
        local = local.replace('.', '')
        if '+' in local:
            local = local.split('+', 1)[0]
    return local + '@' + domain
