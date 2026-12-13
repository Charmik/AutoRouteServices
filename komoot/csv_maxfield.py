"""Raise csv's field size limit to the platform max, once, on import.

The stdlib default caps a single CSV field at 131072 bytes, which trips on large
fields like route polylines/geometry. Importing this module lifts that cap.

On 64-bit platforms sys.maxsize == 2**63-1, the true max the C long behind
csv.field_size_limit can hold; we shrink only if a narrower platform rejects it.
"""

import csv
import sys

_lim = sys.maxsize
while True:
    try:
        csv.field_size_limit(_lim)
        break
    except OverflowError:
        _lim //= 10
