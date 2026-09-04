"""Shared user-facing helpers."""


def display_name(full_name: str | None, email: str) -> str:
    """What teammates see for a user: their name, or their email until they have one."""
    return full_name or email
