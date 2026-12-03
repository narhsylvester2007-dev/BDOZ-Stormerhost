from datetime import date, datetime, timezone
import re

from flask import current_app

from app.models import SiteConfig


THEMES = ('off', 'christmas', 'new_month', 'new_year')
STOREFRONT_DESIGNS = ('glow', 'framed', 'centered')
COLOR_PATTERN = re.compile(r'#[0-9a-fA-F]{6}')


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


def load_storefront_style(shop):
    key = f'storefront_seasonal_theme_{shop.id}'
    keys = [key + '_color', key + '_accent', key + '_design']
    values = {row.key: row.value for row in SiteConfig.query.filter(SiteConfig.key.in_(keys)).all()}
    defaults = {'color': shop.primary_color, 'accent': shop.accent_color}
    style = {}
    for field, fallback in (('color', '#2563eb'), ('accent', '#0f172a')):
        default = defaults[field]
        if not isinstance(default, str) or not COLOR_PATTERN.fullmatch(default):
            current_app.logger.warning('Invalid storefront %s color for shop %s', field, shop.id)
            default = fallback
        value = values.get(key + '_' + field, default)
        if not COLOR_PATTERN.fullmatch(value):
            current_app.logger.error('Invalid seasonal %s color for shop %s', field, shop.id)
            value = default
        style[field] = value.lower()
    design = values.get(key + '_design', 'glow')
    if design not in STOREFRONT_DESIGNS:
        current_app.logger.error('Invalid seasonal design for shop %s', shop.id)
        design = 'glow'
    style['design'] = design
    return style


def validate_storefront_style(form, current):
    style = {
        'color': form.get('seasonal_color', current['color']).strip().lower(),
        'accent': form.get('seasonal_accent', current['accent']).strip().lower(),
        'design': form.get('seasonal_design', current['design']),
    }
    if not COLOR_PATTERN.fullmatch(style['color']) or not COLOR_PATTERN.fullmatch(style['accent']):
        raise ValueError('Choose valid seasonal colors.')
    if style['design'] not in STOREFRONT_DESIGNS:
        raise ValueError('Choose a valid seasonal design.')
    return style


def save_storefront_style(shop_id, style):
    key = f'storefront_seasonal_theme_{shop_id}'
    for field in ('color', 'accent', 'design'):
        SiteConfig.set(key + '_' + field, style[field])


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
