import os

import requests
from flask import current_app


PMU_VERIFICATION_URL = 'https://primemechatronunit.site/api/v1/partners/members/verify'


class MembershipVerificationError(Exception):
    """PMU membership verification could not be completed."""


def verify_pmu_member(member_id):
    """Return membership eligibility, or raise when verification is unavailable."""
    key = os.environ.get('PMU_PARTNER_API_KEY', '').strip()
    if len(key) < 32:
        current_app.logger.error('PMU membership verification key is missing or invalid.')
        raise MembershipVerificationError('Membership verification is not configured.')
    if not isinstance(member_id, str) or not member_id.strip() or len(member_id.strip()) > 100:
        raise ValueError('Enter a valid member ID.')
    try:
        response = requests.post(
            PMU_VERIFICATION_URL,
            headers={'Authorization': f'Bearer {key}'},
            json={'memberId': member_id.strip()},
            timeout=10,
            allow_redirects=False,
        )
    except requests.RequestException:
        current_app.logger.warning('PMU membership verification could not be reached.')
        raise MembershipVerificationError('Membership verification is temporarily unavailable.')

    if response.status_code != 200:
        current_app.logger.warning('PMU membership verification returned HTTP %s.', response.status_code)
        raise MembershipVerificationError('Membership verification is temporarily unavailable.')
    try:
        data = response.json()
    except ValueError:
        current_app.logger.warning('PMU membership verification returned invalid JSON.')
        raise MembershipVerificationError('Membership verification is temporarily unavailable.')
    if not isinstance(data, dict) or type(data.get('eligible')) is not bool:
        current_app.logger.warning('PMU membership verification returned an invalid response.')
        raise MembershipVerificationError('Membership verification is temporarily unavailable.')
    return data['eligible']
