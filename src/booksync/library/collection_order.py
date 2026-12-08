"""Base-62 keys and minimal-neighbour repair for server-side list edits."""

from bisect import bisect_left

ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def keys_between(left: str | None, right: str | None, count: int) -> list[str] | None:
    if left is not None and right is not None and left >= right:
        return None
    for width in range(max(6, len(left or ""), len(right or "")), 129):

        def number(key):
            value = 0
            for char in (key or "").ljust(width, "0"):
                value = value * 62 + ALPHABET.index(char)
            return value

        lower, upper = number(left), number(right) if right is not None else 62**width
        step = (upper - lower) // (count + 1)
        if not step:
            continue
        # Fixed-sized end steps keep the common append/prepend keys short.
        if left is None or right is None:
            step = min(step, 62**2)
        start = (
            upper - step * count if left is None and right is not None else lower + step
        )
        result = []
        for value in range(start, start + count * step, step):
            chars = []
            for _ in range(width):
                value, digit = divmod(value, 62)
                chars.append(ALPHABET[digit])
            result.append("".join(reversed(chars)).rstrip("0"))
        return result
    return None


def stable_members(current: list, desired: list) -> set:
    """Recover a longest increasing subsequence of existing member indices."""
    indices = {key: i for i, key in enumerate(current)}
    tails, ends, previous = [], [], {}
    for key in desired:
        if key not in indices:
            continue
        value = indices[key]
        slot = bisect_left(tails, value)
        previous[key] = ends[slot - 1] if slot else None
        if slot == len(tails):
            tails.append(value)
            ends.append(key)
        else:
            tails[slot], ends[slot] = value, key
    keep = set()
    key = ends[-1] if ends else None
    while key is not None:
        keep.add(key)
        key = previous[key]
    return keep


def position_member(session, collection, ordered, index, book_id):
    """Place one member; expand the smallest local window only if keys tie or fill."""
    from booksync.sync.collections import set_member

    left = ordered[index - 1].position if index else None
    right = ordered[index].position if index < len(ordered) else None
    keys = keys_between(left, right, 1)
    if keys:
        return set_member(session, collection, book_id, "add", keys[0])[1]
    # Try each neighbouring window in increasing size, preserving everything
    # outside it. At most the collection's 5000 members can need repair.
    for size in range(1, len(ordered) + 1):
        for start in range(max(0, index - size), min(index, len(ordered) - size) + 1):
            end = start + size
            keys = keys_between(
                ordered[start - 1].position if start else None,
                ordered[end].position if end < len(ordered) else None,
                size + 1,
            )
            if keys is None:
                continue
            targets = [row.book_id for row in ordered[start:end]]
            targets.insert(index - start, book_id)
            changed = False
            for target, position in zip(targets, keys, strict=True):
                changed = (
                    set_member(session, collection, target, "add", position)[1]
                    or changed
                )
            return changed
    raise AssertionError("A bounded collection always has space after rekeying")
