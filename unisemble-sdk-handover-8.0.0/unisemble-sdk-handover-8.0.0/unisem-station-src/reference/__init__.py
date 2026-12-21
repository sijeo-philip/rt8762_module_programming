"""Reference station application for UnisemBLE (a demo, not the production app).

Layers:
  station_core.StationSession - the flow, with no GUI, driven through the SDK.
  demo_server.build_client    - an in-memory demo box behind the SDK's test transport.
  app.StationApp              - a thin Tkinter screen over the flow.
"""
from .station_core import Phase, StationSession, StationState

__all__ = ["StationSession", "StationState", "Phase"]
