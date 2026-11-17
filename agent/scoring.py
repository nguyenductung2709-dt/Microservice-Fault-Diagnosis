"""Deterministic answer keys for localization and mechanism families.

These rules score what a diagnosis names, not whether its evidence is sound.
Free-text mechanisms from the agent are judged separately (judge.py); human
review overrides both.
"""

import re

SERVICES = ('frontend', 'search', 'geo', 'rate', 'profile', 'reservation', 'user', 'recommendation', 'review', 'attractions')

# Ground-truth component -> (owning service, names that identify the component itself).
COMPONENTS = {
    'frontend': ('frontend', ('frontend',)),
    'memcached-profile': ('profile', ('memcached-profile', 'profile cache', 'profile memcached')),
    'mongodb-profile': ('profile', ('mongodb-profile', 'profile-db-hop', 'profile database', 'profile mongodb', 'profile db')),
    'memcached-rate': ('rate', ('memcached-rate', 'rate-memc-hop', 'rate cache', 'rate memcached')),
    'search': ('search', ('search',)),
    'reservation': ('reservation', ('reservation',)),
    'geo': ('geo', ('geo',)),
}

# Mechanisms that share observable evidence are scored as one family.
MECHANISM_FAMILIES = {'database_latency': 'dependency_latency', 'dependency_latency': 'dependency_latency',
                      'cache_churn': 'cache_churn', 'cpu_throttling': 'cpu_throttling',
                      'workload_composition': 'workload_composition', 'no_user_impact': 'none',
                      'call_amplification': 'call_amplification', 'lock_contention': 'local_waiting',
                      'extra_computation': 'extra_computation'}

_NAME = re.compile(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*')


def first_service(text):
    """The first application service named in free text, or None."""
    for token in _NAME.findall((text or '').lower()):
        for part in (token, *token.split('-')):
            if part in SERVICES:
                return part
    return None


def localization(expected_component, localized_service):
    """Return (service_correct, component_correct), or (None, None) when no component is expected."""
    if not expected_component:
        return None, None
    service, names = COMPONENTS[expected_component]
    text = (localized_service or '').lower()
    return first_service(text) == service, any(name in text for name in names)


def mechanism_family(label):
    return MECHANISM_FAMILIES.get(label, label)
