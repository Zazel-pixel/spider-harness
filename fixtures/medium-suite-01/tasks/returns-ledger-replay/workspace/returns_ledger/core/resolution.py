"""Decide whether an incoming receipt replaces the stored version."""


def should_apply(previous, incoming):
    if previous is None:
        return True
    return incoming.revision > previous.revision
