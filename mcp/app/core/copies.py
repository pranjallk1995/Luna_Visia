"""Whether an image is already stored: the same bytes, the same picture saved differently, or one that looks alike.

The same picture resized, re-compressed, brightened, or refitted to 3:2 keeps a near-identical
pixel hash: a 16x16 difference hash of its greyscale, 256 bits. Measured on the owner's library
on 29 November 2026: such copies differed in at most 8 bits, while the closest two different
images of 31,878 pairs differed in 18. SigLIP 2 embeddings cannot decide this alone: copies
scored 0.905 to 0.999, and different images up to 0.974. So the hash decides "same picture",
and the embedding only lists images that look alike (0.93 or more), such as a crop, for a person
or an assistant to judge.
"""

from __future__ import annotations

import io

import numpy as np
from PIL import Image

HASH_SIDE = 16
# Bits of 256 within which two pixel hashes are the same picture (copies: at most 8; different images: 18 or more).
SAME_PICTURE_BITS = 12
# Cosine similarity of SigLIP 2 embeddings from which an image is listed as looking alike.
LOOKS_ALIKE = 0.93
ALIKE_LIMIT = 5
# A flat or nearly flat image (a plain colour, a blank page) has a hash of almost all zeros or ones, which every
# such image shares: below this much detail, only identical bytes count as the same picture.
MIN_DETAIL_BITS = 24


def pixel_hash(data: bytes) -> bytes:
    """A 256-bit difference hash of an image's greyscale: which neighbouring pixels get brighter, row by row."""
    with Image.open(io.BytesIO(data)) as image:
        image.seek(0)
        grey = image.convert("L").resize((HASH_SIDE + 1, HASH_SIDE), Image.LANCZOS)
        pixels = np.asarray(grey, dtype=np.int16)
    return np.packbits(pixels[:, 1:] > pixels[:, :-1]).tobytes()


def detailed(value: bytes) -> bool:
    """Whether a pixel hash has enough detail to tell its picture from others."""
    ones = int(np.unpackbits(np.frombuffer(value, np.uint8)).sum())
    return MIN_DETAIL_BITS <= ones <= HASH_SIDE * HASH_SIDE - MIN_DETAIL_BITS


def same_picture(first: bytes, second: bytes) -> bool:
    """Whether two pixel hashes are one picture saved differently; never for flat images."""
    return detailed(first) and detailed(second) and hash_distance(first, second) <= SAME_PICTURE_BITS


def hash_distance(first: bytes, second: bytes) -> int:
    """How many of the 256 bits two pixel hashes differ in."""
    return int(np.unpackbits(np.frombuffer(first, np.uint8) ^ np.frombuffer(second, np.uint8)).sum())
