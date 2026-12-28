"""Shared private command boundary for owner ingress and automated RU senders."""

import re


def owner_approval(text: str) -> bool:
    return re.fullmatch(r"/gate_test [0-9a-f]{64}", text) is not None
