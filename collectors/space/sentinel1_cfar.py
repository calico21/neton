"""Re-export Sentinel-1 GRD quicklook CA-CFAR detector."""

from sar.sentinel1_cfar import (
    detect_targets_ca_cfar,
    fetch_and_detect_sentinel1_quicklook,
)

__all__ = ["detect_targets_ca_cfar", "fetch_and_detect_sentinel1_quicklook"]
