"""Compatibility facade for the reliable codec, not an experimental transform.

The old LZ/context representation was ambiguous and had no inverse. Until a
replacement passes round-trip and benchmark tests, this API uses zlib only.
The archive engine does not apply this facade before entropy encoding.
"""

from archon.core.entropy_coder import EntropyCoder


class HybridModeler:
    def __init__(self, config=None):
        self.config = config or {}
        self.coder = EntropyCoder()
        self.mixing_weights = {"zlib": 1.0}
        self.input_bytes = 0
        self.output_bytes = 0
        self.calls = 0

    def process(self, data: bytes) -> bytes:
        encoded = self.coder.encode(data, {"coder": "zlib"})
        self.calls += 1
        self.input_bytes += len(data)
        self.output_bytes += len(encoded)
        return encoded

    def restore(self, data: bytes, original_size: int) -> bytes:
        return self.coder.decode(data, original_size, {"coder": "zlib"})

    def get_compression_metrics(self):
        return {
            "codec": "zlib",
            "input_bytes": self.input_bytes,
            "output_bytes": self.output_bytes,
            "compression_ratio_estimate": (
                self.output_bytes / self.input_bytes if self.input_bytes else 0.0
            ),
        }

    def get_detailed_statistics(self):
        return {
            "compression_stats": {"calls": self.calls, **self.get_compression_metrics()},
            "efficiency_metrics": self.get_compression_metrics(),
            "mixing_weights": self.mixing_weights.copy(),
            "experimental_enabled": False,
        }

    def adaptive_mixing(self, recent_performance):
        raise NotImplementedError("Experimental adaptive mixing is disabled")
