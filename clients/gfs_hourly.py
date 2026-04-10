"""
GFS hourly nowcast client — re-exports from clients/hrrr.py for honest naming.

This module provides GFS hourly temperature data via Open-Meteo's gfs_seamless
model. It is NOT real HRRR data despite the historical naming in hrrr.py.
"""

from clients.hrrr import (
    fetch_hrrr_nowcast as fetch_gfs_hourly_nowcast,
    hrrr_signal_edge as gfs_hourly_signal_edge,
    HRRR_MIN_EDGE as GFS_HOURLY_MIN_EDGE,
)

__all__ = ["fetch_gfs_hourly_nowcast", "gfs_hourly_signal_edge", "GFS_HOURLY_MIN_EDGE"]
