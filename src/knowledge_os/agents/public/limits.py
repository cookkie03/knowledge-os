"""Request limits of the public server (ADR 19).

Counters live in memory: a restart clears them, and only the owner can cause
one. Each limit counts per key in fixed windows, which allows at most twice
the limit across the border of two windows.
"""

import ipaddress
import time

# Keys remembered in one window. When full, unknown keys are refused, so a
# flood from many addresses cannot use up the memory.
MAX_KEYS = 10000


class Limiter:
    """At most `limit` events per key in each window of `seconds`."""

    def __init__(self, limit, seconds, clock=time.monotonic):
        self.limit = limit
        self.seconds = seconds
        self.clock = clock
        self.window_end = 0
        self.counts = {}

    # Count one event; False when the key is over its limit.
    def allow(self, key):
        now = self.clock()
        if now >= self.window_end:
            self.counts.clear()
            self.window_end = now + self.seconds
        if key not in self.counts and len(self.counts) >= MAX_KEYS:
            return False
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key] <= self.limit


# The key of a caller's address. One IPv6 customer owns a whole /64 network,
# so counting single IPv6 addresses would limit nobody.
def address_key(request):
    host = request.client.host if request.client else ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "unknown"
    if address.version == 4:
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(ipaddress.ip_network((address, 64), strict=False))
