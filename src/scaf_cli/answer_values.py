"""Compare stored answer values without Python's cross-type equality."""

from math import isnan

_SCALARS = (type(None), bool, int, float, str)


def exact_values_equal(left: object, right: object) -> bool:
    kind = type(left)
    if kind is not type(right):
        return False
    if kind is float and isnan(left) and isnan(right):
        return True
    if kind in _SCALARS:
        return left == right
    if kind in (list, tuple):
        return len(left) == len(right) and all(
            exact_values_equal(a, b) for a, b in zip(left, right)
        )
    if kind is dict:
        if any(type(key) not in _SCALARS for key in (*left, *right)):
            return False
        right_by_typed_key = {(type(key), key): value for key, value in right.items()}
        return len(left) == len(right) and all(
            (type(key), key) in right_by_typed_key
            and exact_values_equal(value, right_by_typed_key[type(key), key])
            for key, value in left.items()
        )
    return False
