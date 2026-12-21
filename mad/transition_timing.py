"""Shared timeline and source clocks for MAD dissolves."""


def transition_frames(left, right, fps, rate):
    """The incoming clip owns the transition. Do not double-count paired edits."""
    if left['start'] + left['length'] != right['start']:
        return 0
    frames = right.get('transition_in') or left.get('transition_out', 0)
    seconds = frames / fps if frames else (.28 if right['effect'] == 'dissolve' else 0.)
    return max(0, min(round(seconds * rate), int(min(left['length'], right['length']) * rate / fps / 2)))


def safe_tail(clip, shot, fps, source_rate, rate, requested):
    """Only borrow frames inside the same detected shot, after the selected out-point."""
    if not shot or shot.get('source') != clip['source'] or clip['frame'] < shot['start'] or clip['speed'] <= 0:
        return 0
    available = (shot['end'] - clip['frame']) / source_rate / clip['speed'] - clip['length'] / fps
    return min(requested, max(0, int(available * rate + 1e-7)))


def tail_timing(length, rate, tail, handle):
    """Start and extra time multiplier of the local slowdown, in seconds."""
    span = min(length / 2, max(.4, 2 * tail / rate))
    return length - span, (tail - handle) / (rate * span + handle)
