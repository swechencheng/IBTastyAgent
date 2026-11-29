"""IBKR integration layer using ib_async."""

from .ib_patches import apply_ib_async_patches

# Before any order traffic: ib_async misreads some order messages (see ib_patches).
apply_ib_async_patches()
