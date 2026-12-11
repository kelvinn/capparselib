"""Throwaway helper used to prove the CI fix workflow. Not part of the library."""


def clamp(value, low, high):
    """Return value limited to the range low..high, inclusive."""
    if value < low:
        return low
    if value > high:
        return high
    return value
