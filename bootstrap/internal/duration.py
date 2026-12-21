"""Format whole seconds for human-facing output."""


def format_duration(seconds: int) -> str:
    """Show at most the two largest nonzero units without rounding."""
    parts = []
    for size, unit in ((86400, 'd'), (3600, 'h'), (60, 'm'), (1, 's')):
        amount, seconds = divmod(seconds, size)
        if amount:
            parts.append(f'{amount}{unit}')
            if len(parts) == 2:
                break
    return ' '.join(parts) or '0s'
