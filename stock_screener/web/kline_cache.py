"""Process-local cache shared by the stock and index chart routes."""
from collections import OrderedDict
from concurrent.futures import Future
from copy import deepcopy
from threading import Lock
from time import monotonic


class KlineLRU:
    def __init__(self, capacity=50, variants_per_symbol=8, clock=monotonic):
        self.capacity = capacity
        self.variants_per_symbol = variants_per_symbol
        self.clock = clock
        self._symbols = OrderedDict()
        self._pending = {}
        self._lock = Lock()

    def get(self, instrument, variant, load, *, ttl):
        key = instrument, variant
        with self._lock:
            variants = self._symbols.get(instrument)
            entry = variants.get(variant) if variants is not None else None
            if entry and entry[0] > self.clock():
                self._symbols.move_to_end(instrument)
                variants.move_to_end(variant)
            else:
                entry = None
                pending = self._pending.get(key)
                owner = pending is None
                if owner:
                    pending = self._pending[key] = Future()

        if entry:
            return deepcopy(entry[1]), True
        if not owner:
            return deepcopy(pending.result()), True

        try:
            payload = load()
            lifetime = ttl(payload)
            with self._lock:
                if lifetime > 0:
                    variants = self._symbols.setdefault(instrument, OrderedDict())
                    variants[variant] = (self.clock() + lifetime, payload)
                    variants.move_to_end(variant)
                    self._symbols.move_to_end(instrument)
                    if len(variants) > self.variants_per_symbol:
                        variants.popitem(last=False)
                    if len(self._symbols) > self.capacity:
                        self._symbols.popitem(last=False)
            pending.set_result(payload)
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._pending[key]
        return deepcopy(payload), False


chart_kline_cache = KlineLRU()
