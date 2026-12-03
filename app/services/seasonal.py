from datetime import date, datetime, timezone

from flask import current_app

from app.models import SiteConfig


THEMES = ('off', 'christmas', 'new_month', 'new_year')


def _date(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError('Dates must use YYYY-MM-DD.')
    return parsed


def validate_settings(form):
    theme = form.get('theme', '')
    greeting = form.get('greeting', '').strip()
    start = form.get('start_date', '').strip()
    end = form.get('end_date', '').strip()
    if theme not in THEMES:
        raise ValueError('Invalid seasonal theme.')
    if len(greeting) > 160:
        raise ValueError('The greeting must be 160 characters or fewer.')
    if bool(start) != bool(end):
        raise ValueError('Enter both a start date and an end date, or leave both blank.')
    if start:
        try:
            start_day, end_day = _date(start), _date(end)
        except ValueError:
            raise ValueError('Enter valid dates in YYYY-MM-DD format.') from None
        if start_day > end_day:
            raise ValueError('The start date must not be after the end date.')
    return {'theme': theme, 'greeting': greeting, 'start_date': start, 'end_date': end}


def save_settings(key, settings):
    SiteConfig.set(key, settings['theme'])
    SiteConfig.set(key + '_greeting', settings['greeting'])
    SiteConfig.set(key + '_start', settings['start_date'])
    SiteConfig.set(key + '_end', settings['end_date'])


def load_settings(key, today=None):
    keys = [key, key + '_greeting', key + '_start', key + '_end']
    values = {row.key: row.value for row in SiteConfig.query.filter(SiteConfig.key.in_(keys)).all()}
    settings = {
        'theme': values.get(key, 'off'),
        'greeting': values.get(key + '_greeting', ''),
        'start_date': values.get(key + '_start', ''),
        'end_date': values.get(key + '_end', ''),
    }
    try:
        validate_settings(settings)
    except ValueError as error:
        current_app.logger.error('Invalid seasonal settings for %s: %s', key, error)
        settings['active_theme'] = 'off'
        return settings
    active = settings['theme']
    if settings['start_date']:
        # Ghana observes UTC year-round.
        today = today or datetime.now(timezone.utc).date()
        if not _date(settings['start_date']) <= today <= _date(settings['end_date']):
            active = 'off'
    settings['active_theme'] = active
    return settings
