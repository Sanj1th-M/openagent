"""Regression tests for the retained link-only flight search and Linux focus scan."""

from __future__ import annotations

import sys
from types import SimpleNamespace

from actions import flight_finder
from core import appidentity


def test_flight_finder_returns_search_url_when_page_text_is_unavailable(monkeypatch):
    url = "https://www.google.com/travel/flights?q=Flights+from+Kochi+to+Delhi"
    spoken = []
    monkeypatch.setattr(flight_finder, "_parse_date", lambda _value: "2026-12-29")
    monkeypatch.setattr(
        flight_finder,
        "_search_flights_browser",
        lambda *_args: ("", url),
    )

    result = flight_finder.flight_finder(
        {"origin": "Kochi", "destination": "Delhi", "date": "tomorrow", "save": True},
        speak=spoken.append,
    )

    assert url in result
    assert "automatic flight-result retrieval" in result
    assert "report saving are unavailable" in result
    assert spoken and "automatic" in spoken[0]


def test_linux_foreground_scan_skips_broken_atspi_application(monkeypatch):
    class BrokenApplication:
        def __iter__(self):
            raise RuntimeError("application disappeared during enumeration")

    class ActiveState:
        def contains(self, state):
            return state == "active"

    active_window = SimpleNamespace(getState=lambda: ActiveState())
    active_application = SimpleNamespace(
        __iter__=lambda self: iter([active_window]),
        get_process_id=lambda: 4242,
    )

    class ActiveApplication:
        def __iter__(self):
            return iter([active_window])

        def get_process_id(self):
            return 4242

    pyatspi = SimpleNamespace(
        Registry=SimpleNamespace(
            getDesktop=lambda _index: [BrokenApplication(), ActiveApplication()]
        ),
        STATE_ACTIVE="active",
    )
    monkeypatch.setattr(appidentity, "_OS", "Linux")
    monkeypatch.setitem(sys.modules, "Xlib", None)
    monkeypatch.setitem(sys.modules, "pyatspi", pyatspi)

    assert appidentity.foreground_pid() == 4242
