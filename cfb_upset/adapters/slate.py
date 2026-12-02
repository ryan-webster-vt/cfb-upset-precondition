"""Daily slate reader: ESPN schedule plus live Open-Meteo forecasts.

The reader is intentionally thin. ``EspnAdapter`` owns payload parsing and
opening-odds policy; this module only adds the live weather pass and the
explicit ``unavailable`` marker required by R10. Every failure is local to one
game so one bad venue cannot blank the slate.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime

from cfb_upset.adapters.espn import EspnAdapter
from cfb_upset.adapters.weather import WeatherAdapter
from cfb_upset.config import Settings, get_settings
from cfb_upset.contracts import SlateGame, WeatherInfo
from cfb_upset.ids import Clock, SystemClock
from cfb_upset.store.repositories import Repositories


class SlateReader:
    """Read one day's FBS-vs-FBS slate, with explicit weather gaps."""

    def __init__(
        self,
        *,
        espn: EspnAdapter | None = None,
        weather: WeatherAdapter | None = None,
        clock: Clock | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.clock = clock or SystemClock()
        self.espn = espn or EspnAdapter(clock=self.clock)
        self.weather = weather or WeatherAdapter(clock=self.clock)

    async def read(
        self,
        on: date | None = None,
        *,
        fbs_team_ids: set[str] | None = None,
        include_weather: bool = True,
    ) -> list[SlateGame]:
        games = await self.espn.fetch_slate(on=on, fbs_team_ids=fbs_team_ids)
        if not include_weather or not games:
            return games
        return await self.attach_weather(games)

    async def attach_weather(self, games: list[SlateGame]) -> list[SlateGame]:
        """Attach a forecast to every game; failures become ``unavailable``."""

        now = self.clock.now()
        forecasts = await asyncio.gather(
            *(self._forecast(game, now=now) for game in games),
            return_exceptions=True,
        )
        result: list[SlateGame] = []
        for game, forecast in zip(games, forecasts, strict=True):
            if isinstance(forecast, BaseException):
                weather = unavailable_weather(
                    f"forecast failed: {type(forecast).__name__}", now=now, kickoff=game.kickoff_utc
                )
            else:
                weather = forecast
            result.append(game.model_copy(update={"weather": weather}))
        return result

    async def _forecast(self, game: SlateGame, *, now: datetime) -> WeatherInfo:
        venue = game.venue
        if venue is None or venue.lat is None or venue.lon is None:
            return unavailable_weather(
                "venue coordinates unavailable", now=now, kickoff=game.kickoff_utc
            )
        try:
            return await self.weather.fetch_forecast(
                lat=venue.lat,
                lon=venue.lon,
                kickoff=game.kickoff_utc,
                indoor=bool(venue.indoor),
                now=now,
            )
        except Exception as exc:  # one venue must not blank the slate
            return unavailable_weather(f"forecast failed: {exc}", now=now, kickoff=game.kickoff_utc)


def unavailable_weather(reason: str, *, now: datetime, kickoff: datetime) -> WeatherInfo:
    lead = max(0.0, min(168.0, (kickoff - now).total_seconds() / 3600.0))
    return WeatherInfo(
        source="open_meteo_forecast",
        known_at=now.astimezone(UTC),
        lead_hours=lead,
        unavailable_reason=reason,
    )


def fbs_team_ids(repositories: Repositories) -> set[str]:
    """Return the stored FBS team ids for a hard slate filter."""

    return {team.team_id for team in repositories.teams.list(fbs_only=True)}


__all__ = ["SlateReader", "fbs_team_ids", "unavailable_weather"]
