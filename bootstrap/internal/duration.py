"""Format whole seconds for human-facing output."""


def format_duration(seconds: int) -> str:
    """Render non-negative seconds in hours, minutes, and seconds."""
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = ((hours, 'h'), (minutes, 'm'), (seconds, 's'))
    return ' '.join(f'{amount}{unit}' for amount, unit in parts if amount) or '0s'
