"""P7.1 slate reader: parsing, FBS filter, odds timing, weather gaps."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path

from cfb_upset.adapters.espn import EspnAdapter
from cfb_upset.adapters.slate import SlateReader, unavailable_weather
from cfb_upset.contracts import WeatherInfo
from cfb_upset.ids import FrozenClock

FIXTURE = Path(__file__).parents[1] / "fixtures" / "espn" / "scoreboard_20261128.json"
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def _payload() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_parse_slate_keeps_broadcast_and_pre_kickoff_odds() -> None:
    adapter = EspnAdapter(clock=FrozenClock(NOW))
    games = adapter.parse_slate(_payload(), slate_date=date(2026, 11, 28))

    assert len(games) == 3
    game = next(item for item in games if item.game_id == "401858311")
    assert game.home.school == "Miami"
    assert game.away.school == "Boston College"
    assert game.broadcast == "ESPN"
    assert game.odds is not None
    assert game.odds.known_at < game.kickoff_utc
    assert game.provenance["kickoff_utc"].source == "espn"


def test_parse_slate_filters_to_known_fbs_team_ids() -> None:
    adapter = EspnAdapter(clock=FrozenClock(NOW))
    games = adapter.parse_slate(_payload(), fbs_team_ids={"52", "103", "hokies"})

    # No fixture team id is in that synthetic set: the hard filter excludes all.
    assert games == []

    all_games = adapter.parse_slate(_payload(), slate_date=date(2026, 11, 28))
    wanted = {all_games[0].home.team_id, all_games[0].away.team_id}
    only_first = adapter.parse_slate(
        _payload(),
        slate_date=date(2026, 11, 28),
        fbs_team_ids=wanted,
    )
    assert [game.game_id for game in only_first] == [all_games[0].game_id]


def test_parse_slate_marks_missing_odds_unavailable() -> None:
    payload = _payload()
    payload["events"] = [payload["events"][0]]
    payload["events"][0]["competitions"][0]["odds"] = []

    game = EspnAdapter(clock=FrozenClock(NOW)).parse_slate(payload, slate_date=date(2026, 11, 28))[
        0
    ]

    assert game.odds is None
    assert game.provenance["odds"].source == "unavailable"


def test_attach_weather_degrades_per_game() -> None:
    class FakeWeather:
        async def fetch_forecast(self, *, lat, lon, kickoff, indoor=False, now=None):
            if indoor:
                return unavailable_weather("indoor venue", now=NOW, kickoff=kickoff)
            return WeatherInfo(
                temperature_c=9.0,
                wind_kph=12.0,
                source="open_meteo_forecast",
                known_at=NOW,
                lead_hours=5.0,
            )

    adapter = EspnAdapter(clock=FrozenClock(NOW))
    games = adapter.parse_slate(_payload(), slate_date=date(2026, 11, 28))
    reader = SlateReader(espn=adapter, weather=FakeWeather(), clock=FrozenClock(NOW))

    enriched = asyncio.run(reader.attach_weather(games))

    assert all(game.weather is not None for game in enriched)
    assert all(game.weather.source == "open_meteo_forecast" for game in enriched)
    assert all(game.weather.known_at == NOW for game in enriched)


def test_unavailable_weather_is_explicit() -> None:
    weather = unavailable_weather("venue coordinates unavailable", now=NOW, kickoff=NOW)

    assert weather.unavailable_reason == "venue coordinates unavailable"
    assert weather.known_at == NOW
    assert weather.temperature_c is None
