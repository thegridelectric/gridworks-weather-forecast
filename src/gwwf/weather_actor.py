"""WeatherActor — gwwf's emission actor and the command consumer.

Boots from the gridworks-weather DB: each bundle loads back as a
validated record reconstructed FROM the canonical channel rows (its
axioms fire on load — the service-side half of the bundle contract),
scheduler state restores from the DB (last observation per station,
stored products), and emissions persist as they happen: sent forecasts
from the publish hook, the source products through a caching fetch
wrapper, last-observation state on publish. An EMPTY record set is a
legal boot state — the actor is the create command's consumer, so it
necessarily runs before any records exist; no records means an idle
scheduler, never a boot failure. Plant time comes from one `Clock`
(`clock.py`): the wall, or the time coordinator's steps through gwbase's
`on_simulated_time`, each answered with `sim.ready` after the tick. No
tick runs until the broker channel is up and the startup delay has
passed: rabbit discards a broadcast no queue is bound for, and a journal
starting with the actor binds its queue a moment later. The
scheduler is built on the main loop's thread, at the first tick and
after each applied create, from the records and the clock's now; a
stream with no published state at or before now emits on that first
tick, then on its grid.

Records enter by `gw.weather.create.cmd` over the bus: the actor
validates through the snapshot, inserts (insert-only — records are
durable identities, never upserted), broadcasts the record once, and
replies `gw.weather.cmd.ack` / `gw.weather.cmd.nack` direct to the
sender, correlated by the hash of the command bytes as published. An
applied create marks the scheduler stale, so minted records start
emitting at the next tick without a restart. A build that fails is
tried again ``BUILD_RETRY_S`` later, and the scheduler it would have
replaced runs until one succeeds.

History enters by `gw.weather.archive.cmd` over the bus: the actor
checks the command against its records and the archive Method table,
runs the long pull, acks, and replays the window as observations on
the station's radio channel from a worker thread, one message per
`ARCHIVE_SEND_INTERVAL_S`, so the keeper's loop is never swamped. A
refusal or a failed pull is a nack; a failure mid-replay is a glitch.

Each forecast channel's Method names its adapter (the `ADAPTERS`
table): the NWS gridpoint hourly product serves temperature and wind,
the Open-Meteo product irradiance; bindings sharing an acquisition
(method + SourceLocator) share one fetch. Observations come from the
NWS station feed, keyed by the station record's IcaoId. A station with
no network identifier at all is a model gridpoint: its observed series
are the pinned Open-Meteo model's nearest-in values at its coordinates,
the hour that starts at the slot from the most recent run, one reading
per channel, laid out as the archive lays history. A station with
another network identifier but no IcaoId has no observation stream.
Fetchers and adapters are injectable for harnesses. One forecast stream per
bundle, one observation stream per station the bundles' observed
channels name. Broadcast radio channels: observations go out on the
station alias, forecasts on the bundle Name, records on their own
name (the bundle tail-less); glitches un-channeled.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping
from typing import Any, Callable, NamedTuple

from gwbase.gridworks_actor import GridworksActor
from gwbase.sema.enums import GwGNodeClass
from gwbase.sema.types.gridworks_header import GridworksHeader
from gwbase.transport_encoding import DirectRoutingEnvelope, RoutingEnvelope
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from gwwf.archive import (
    ARCHIVE_CMD,
    ARCHIVE_METHODS,
    HistoryPull,
    observations_for,
    plan_archive,
    readings_for,
)
from gwwf.clock import Clock, TimestepClock, build_clock
from gwwf.config import GwwfSettings
from gwwf.create import CREATE_CMD, command_hash
from gwwf.db.session import session_factory_from
from gwwf.db.store import (
    P,
    active_seasonal_template,
    insert_record,
    latest_forecast_slot,
    load_bundles,
    load_last_observation,
    load_product,
    load_stations,
    load_weather_channels,
    save_last_observation,
    save_product,
    store_forecast,
)
from gwwf.nws import (
    HourlyForecastProduct,
    fetch_hourly_product,
    fetch_latest_observation,
    gridpoint_from_locator,
)
from gwwf.open_meteo import (
    IrradianceHourlyProduct,
    HistorySeries,
    coordinates_from_locator,
    SECONDS_PER_SLICE,
    fetch_irradiance_product,
    fetch_nearest_in,
)
from gwwf.grid import iso_to_s, s_to_iso
from gwwf.record_broadcast import radio_channel_for, record_name
from gwwf.scheduler import (
    EmissionScheduler,
    ForecastStream,
    ObservationStream,
    ProductSource,
    SeriesBinding,
    WeatherMessage,
)
from gwwf.sema.codec import default_codec
from gwwf.sema.enums import LogLevel, Quantity
from gwwf.sema.types import (
    Glitch,
    WeatherArchiveCmd,
    WeatherChannelGt,
    WeatherCmdAck,
    WeatherCmdNack,
    WeatherCreateCmd,
    WeatherForecast,
    WeatherForecastBundleGt,
    WeatherForecastChannelGt,
    WeatherObservation,
    WeatherStationGt,
)
from gwwf.units import UNIT_SCALE

GLITCH_NODE = "scheduler"
TICK_S = 1.0
BUILD_RETRY_S = 30
ARCHIVE_SEND_INTERVAL_S = 0.05


class ProductAdapter(NamedTuple):
    """How one Method is acquired: ``fetch_for`` builds the fetch from
    the forecast channel record (the SourceLocator is the adapter's
    own encoding) and the clock's ``now``, ``kind`` is the product type
    the cache restores, ``series`` picks each quantity's list out of
    the product."""

    fetch_for: Callable[
        [WeatherForecastChannelGt, Callable[[], int]], Callable[[int], Any]
    ]
    kind: Callable[..., Any]
    series: Mapping[Quantity, Callable[[Any], list[int]]]


def _nws_fetch_for(
    channel: WeatherForecastChannelGt, now: Callable[[], int]
) -> Callable[[int], Any]:
    if channel.source_locator is None:
        raise ValueError(f"{channel.name}: no SourceLocator on the record")
    gridpoint = gridpoint_from_locator(channel.source_locator)

    def fetch(slices: int) -> HourlyForecastProduct:
        return fetch_hourly_product(gridpoint=gridpoint, slices=slices)

    return fetch


def _open_meteo_fetch_for(
    channel: WeatherForecastChannelGt, now: Callable[[], int]
) -> Callable[[int], Any]:
    if channel.source_locator is None:
        raise ValueError(f"{channel.name}: no SourceLocator on the record")
    latitude, longitude = coordinates_from_locator(channel.source_locator)

    def fetch(slices: int) -> IrradianceHourlyProduct:
        return fetch_irradiance_product(
            latitude=latitude,
            longitude=longitude,
            slices=slices,
            now_s=now(),
        )

    return fetch


ADAPTERS: dict[str, ProductAdapter] = {
    "api.weather.gov.gridpoint.hourly": ProductAdapter(
        fetch_for=_nws_fetch_for,
        kind=HourlyForecastProduct,
        series={
            Quantity.Temperature: lambda p: p.temperature_f,
            Quantity.WindSpeed: lambda p: p.wind_speed_mph,
        },
    ),
    "open.meteo.gfs.seamless.hourly": ProductAdapter(
        fetch_for=_open_meteo_fetch_for,
        kind=IrradianceHourlyProduct,
        series={Quantity.Irradiance: lambda p: p.irradiance_w_m2},
    ),
}


def is_model_gridpoint(station: WeatherStationGt) -> bool:
    """A station with no network identifier is a model gridpoint: it
    observes nothing itself, so its series are a model's at its
    coordinates."""
    return (
        station.icao_id is None
        and station.ghcn_id is None
        and station.wunderground_id is None
    )


def gridpoint_observation(
    station: WeatherStationGt,
    channels: list[WeatherChannelGt],
    series: Mapping[Quantity, HistorySeries],
    slot_s: int,
) -> WeatherObservation:
    """A model gridpoint's observation at ``slot_s``: one reading per
    channel from the model's value for the hour that starts at the slot
    (an instantaneous quantity at the slot, an hour-mean quantity over
    the hour from it), timed at the slot, Interpolated false. It is the
    message the archive replay emits for the same grid point, so the
    live stream continues a backfill with no seam."""
    return WeatherObservation(
        station_alias=station.alias,
        observation_time=s_to_iso(slot_s),
        interpolated=False,
        reading_list=readings_for(channels, series, slot_s),
    )


class WeatherActor(GridworksActor):
    """Emits the weather streams on the DB records' schedule."""

    def __init__(
        self,
        settings: GwwfSettings,
        *,
        fetch_observation: Callable[[WeatherStationGt], WeatherObservation]
        | None = None,
        adapters: Mapping[str, ProductAdapter] | None = None,
        archive_methods: Mapping[str, HistoryPull] | None = None,
        clock: Clock | None = None,
    ) -> None:
        super().__init__(
            settings=settings,
            g_node_class=GwGNodeClass.WeatherForecastService,
            my_super_alias=settings.my_super_alias,
            my_time_coordinator_alias=settings.my_time_coordinator_alias,
        )
        self._sessions = session_factory_from(settings)
        self._fetch_observation_override = fetch_observation
        self._adapters: dict[str, ProductAdapter] = {**ADAPTERS, **(adapters or {})}
        self._archive_methods: dict[str, HistoryPull] = {
            **ARCHIVE_METHODS,
            **(archive_methods or {}),
        }
        self.clock = clock if clock is not None else build_clock(settings.clock_source)
        # The scheduler is built on the main loop's thread, at the first
        # tick and again after every accepted create, from the records
        # and the clock's now. None until the first build succeeds.
        self.scheduler: EmissionScheduler | None = None
        self.scheduler_stale = threading.Event()
        self.scheduler_stale.set()
        # Plant time before which a failed build is not tried again.
        self.build_retry_at_s: int | None = None
        # Monotonic time before which no tick runs; set at start.
        self.announce_startup_delay_s = settings.announce_startup_delay_s
        self.emit_from_mono: float = 0.0
        self.main_thread = threading.Thread(target=self.main, daemon=True)

    # ------------------------------------------------------------------
    # Scheduler construction (from the DB records)
    # ------------------------------------------------------------------

    def _build_scheduler(self, now_s: int) -> EmissionScheduler:
        observation_streams: list[ObservationStream] = []
        forecast_streams: list[ForecastStream] = []
        with self._sessions() as session:
            stations = {s.alias: s for s in load_stations(session)}
            # Every observed channel, bundled or not: a gridpoint station
            # minted for its own series has no bundle.
            observed: dict[str, list[WeatherChannelGt]] = {}
            for channel in load_weather_channels(session):
                observed.setdefault(channel.station_alias, []).append(channel)
            for bundle in load_bundles(session):
                forecast_streams.append(self._forecast_stream(session, bundle, now_s))
            for station_alias, channels in observed.items():
                station = stations[station_alias]
                if self._fetch_observation_override is None and station.icao_id is None:
                    if not is_model_gridpoint(station):
                        self.logger.warning(
                            "%s: no IcaoId, so no observation stream; its channels "
                            "are forecast only",
                            station_alias,
                        )
                        continue
                observation_streams.append(
                    self._observation_stream(session, station, channels)
                )
        return EmissionScheduler(
            observation_streams=observation_streams,
            forecast_streams=forecast_streams,
            publish=self._publish_stream,
            raise_glitch=self._raise_glitch,
            now_s=now_s,
            on_observation_published=self._observation_published,
        )

    def _observation_stream(
        self,
        session: Session,
        station: WeatherStationGt,
        channels: list[WeatherChannelGt],
    ) -> ObservationStream:
        stored = load_last_observation(session, station.alias)
        override = self._fetch_observation_override
        if override is None and station.icao_id is not None:
            fetch = self._nws_observation_fetch(station.icao_id, station, channels)
        elif override is None:
            assert is_model_gridpoint(station)  # _build_scheduler skips the rest
            fetch = self._gridpoint_observation_fetch(station, channels)
        else:

            def fetch() -> WeatherObservation:
                return override(station)

        return ObservationStream(
            station=station,
            channels=channels,
            fetch=fetch,
            initial_observation=stored.observation if stored else None,
            initial_published_slot=stored.published_slot if stored else None,
        )

    def _forecast_stream(
        self, session: Session, bundle: WeatherForecastBundleGt, now_s: int
    ) -> ForecastStream:
        """One product source per acquisition (method + locator) the
        bundle's bindings name, each serving every binding on it."""
        sources: dict[tuple[str, str], ProductSource] = {}
        for binding in bundle.binding_list:
            channel = binding.forecast_channel
            adapter = self._adapters.get(channel.method)
            if adapter is None:
                raise ValueError(
                    f"{channel.name}: no adapter for Method {channel.method}"
                )
            quantity = binding.observation_channel.quantity
            values = adapter.series.get(quantity)
            if values is None:
                raise ValueError(
                    f"{channel.name}: Method {channel.method} serves no "
                    f"{quantity.value}"
                )
            key = (channel.method, channel.source_locator or "")
            if key not in sources:
                sources[key] = ProductSource(
                    name=f"{channel.method} {channel.source_locator or ''}".strip(),
                    fetch=self._caching_product_fetch(
                        adapter.fetch_for(channel, self.clock.now), channel
                    ),
                    series=[],
                    initial_product=load_product(
                        session,
                        method=channel.method,
                        source_locator=channel.source_locator or "",
                        kind=adapter.kind,
                    ),
                )
            sources[key].series.append(
                SeriesBinding(
                    forecast_channel=channel,
                    quantity=quantity,
                    values=values,
                    scale=UNIT_SCALE[binding.observation_channel.unit],
                )
            )
        return ForecastStream(
            bundle=bundle,
            sources=list(sources.values()),
            template=active_seasonal_template(session, bundle.location_alias, now_s),
            initial_published_slot=latest_forecast_slot(
                session, bundle.name, now_s=now_s
            ),
        )

    # ------------------------------------------------------------------
    # Default source wiring (from the records themselves)
    # ------------------------------------------------------------------

    def _nws_observation_fetch(
        self, icao: str, station: WeatherStationGt, channels: list[WeatherChannelGt]
    ) -> Callable[[], WeatherObservation]:
        def fetch() -> WeatherObservation:
            return fetch_latest_observation(
                station=icao, station_alias=station.alias, channels=channels
            )

        return fetch

    def _gridpoint_observation_fetch(
        self, station: WeatherStationGt, channels: list[WeatherChannelGt]
    ) -> Callable[[], WeatherObservation]:
        """The gridpoint's nearest-in observation: the pinned model's
        series at the station's coordinates, read at the slot."""
        latitude = station.latitude_microdegrees / 1_000_000
        longitude = station.longitude_microdegrees / 1_000_000
        quantities = {channel.quantity for channel in channels}

        def fetch() -> WeatherObservation:
            slot_s = (self.clock.now() // SECONDS_PER_SLICE) * SECONDS_PER_SLICE
            series = fetch_nearest_in(
                latitude=latitude, longitude=longitude, quantities=quantities
            )
            return gridpoint_observation(station, channels, series, slot_s)

        return fetch

    def _caching_product_fetch(
        self, fetch: Callable[[int], P], channel: WeatherForecastChannelGt
    ) -> Callable[[int], P]:
        """Every fetched product is the durable stored rung for the
        channel's acquisition (method + locator)."""

        def caching(slices: int) -> P:
            product = fetch(slices)
            with self._sessions() as session:
                save_product(
                    session,
                    method=channel.method,
                    source_locator=channel.source_locator or "",
                    product=product,
                )
            return product

        return caching

    # ------------------------------------------------------------------
    # Actor lifecycle
    # ------------------------------------------------------------------

    def local_start(self) -> None:
        self.emit_from_mono = time.monotonic() + self.announce_startup_delay_s
        self._main_loop_running = True
        self.main_thread.start()

    def local_stop(self) -> None:
        self._main_loop_running = False
        self.clock.interrupt()
        self.main_thread.join()

    def on_simulated_time(
        self, *, time_unix_s: int, from_alias: str, is_new: bool
    ) -> None:
        if isinstance(self.clock, TimestepClock):
            self.clock.step(time_unix_s)

    def process_message(
        self,
        *,
        envelope: RoutingEnvelope,
        body: bytes,
        header: GridworksHeader | None,
    ) -> None:
        if envelope.type_name == CREATE_CMD:
            self._process_create(envelope=envelope, body=body)
            return
        if envelope.type_name == ARCHIVE_CMD:
            self._process_archive(envelope=envelope, body=body)
            return
        self.logger.debug(
            "Ignored unexpected %s from %s", envelope.type_name, envelope.from_alias
        )

    def main(self) -> None:
        while self._main_loop_running:
            self.clock.wait(TICK_S)
            if not self._main_loop_running:
                return
            if not self.emitting(channel_up=self.consuming, now_mono=time.monotonic()):
                continue
            try:
                self.tick(self.clock.now())
            except Exception:  # noqa: BLE001 -- the loop must survive anything
                self.logger.exception("scheduler tick failed")

    def emitting(self, *, channel_up: bool, now_mono: float) -> bool:
        """Whether a tick may run: the broker channel is up and the startup
        delay has passed. Until then nothing is built or sent; the first
        tick then emits what is due, so no emission is lost to a journal
        that bound its queue after the actor started."""
        return channel_up and now_mono >= self.emit_from_mono

    def tick(self, now_s: int) -> None:
        """One pass of plant time: rebuild the scheduler if the records
        changed, fire what is due, and under the coordinator's clock
        tell it this step is done.

        The scheduler being replaced fires what is due at this now
        first: its replacement starts every cursor at now, so a slot
        between the last tick and this one is the old one's to fire.
        """
        build_due = self.build_retry_at_s is None or now_s >= self.build_retry_at_s
        if self.scheduler_stale.is_set() and build_due:
            if self.scheduler is not None:
                self.scheduler.run_pending(now_s)
            self.scheduler_stale.clear()
            try:
                self.scheduler = self._build_scheduler(now_s)
                self.build_retry_at_s = None
            except Exception as e:  # noqa: BLE001 -- the records are in;
                # emission wiring is what failed. Keep the old scheduler
                # (or none) running, say so, and try again after a pause.
                self.scheduler_stale.set()
                self.build_retry_at_s = now_s + BUILD_RETRY_S
                self._raise_glitch(LogLevel.Warning, "scheduler build failed", str(e))
        if self.scheduler is not None:
            self.scheduler.run_pending(now_s)
        if isinstance(self.clock, TimestepClock):
            self.send_ready(time_unix_s=now_s)

    # ------------------------------------------------------------------
    # The create round
    # ------------------------------------------------------------------

    def _process_create(self, *, envelope: RoutingEnvelope, body: bytes) -> None:
        # Correlation is the hash of the bytes AS PUBLISHED — the same
        # bytes the sender hashes on its side.
        chash = command_hash(body)
        try:
            cmd = default_codec.from_dict(json.loads(body), expect=WeatherCreateCmd)
            with self._sessions() as session:
                insert_record(session, cmd.record)
        except Exception as e:  # noqa: BLE001 -- a refusal is an answer, not
            # an exception to die on: the consume loop survives, the sender
            # gets the typed verdict with the reason, and — because the nack
            # goes over the bus — the ear captures the refusal as an audit record.
            self._reply(envelope, WeatherCmdNack(command_hash=chash, reason=_reason(e)))
            return
        record = cmd.record
        out = self.broadcast_envelope(
            type_name=record.type_name, radio_channel=radio_channel_for(record)
        )
        self.send(envelope=out, body=json.dumps(record.to_dict()).encode("utf-8"))
        self._reply(envelope, WeatherCmdAck(command_hash=chash))
        self.logger.info("created %s %s", record.type_name, record_name(record))
        self.scheduler_stale.set()

    # ------------------------------------------------------------------
    # The archive round
    # ------------------------------------------------------------------

    def _process_archive(self, *, envelope: RoutingEnvelope, body: bytes) -> None:
        chash = command_hash(body)
        try:
            cmd = default_codec.from_dict(json.loads(body), expect=WeatherArchiveCmd)
            with self._sessions() as session:
                plan = plan_archive(
                    cmd,
                    stations=load_stations(session),
                    channels=load_weather_channels(session),
                    methods=self._archive_methods,
                )
            series = plan.pull.fetch(
                cmd.source_locator,
                iso_to_s(cmd.start),
                iso_to_s(cmd.end),
                {c.quantity for c in plan.channels},
            )
            observations = observations_for(cmd, plan, series)
        except Exception as e:  # noqa: BLE001 -- a refusal is an answer; the
            # nack goes over the bus, so the ear captures the refusal.
            self._reply(envelope, WeatherCmdNack(command_hash=chash, reason=_reason(e)))
            return
        self._reply(envelope, WeatherCmdAck(command_hash=chash))
        self.logger.info(
            "archive %s: %d observations %s to %s",
            cmd.station_alias,
            len(observations),
            cmd.start,
            cmd.end,
        )
        threading.Thread(
            target=self._replay,
            args=(observations, cmd.station_alias),
            name=f"archive-{chash[:12]}",
            daemon=True,
        ).start()

    def _replay(self, observations: list[WeatherObservation], radio: str) -> None:
        sent = 0
        try:
            for observation in observations:
                self._publish_stream(observation, radio)
                sent += 1
                time.sleep(ARCHIVE_SEND_INTERVAL_S)
        except Exception as e:  # noqa: BLE001 -- the ack is out; what is
            # left is to say how far the replay got.
            self._raise_glitch(
                LogLevel.Warning,
                f"{radio}: archive replay failed",
                f"{sent} of {len(observations)} published: {e!r}",
            )

    def _reply(
        self, envelope: RoutingEnvelope, verdict: WeatherCmdAck | WeatherCmdNack
    ) -> None:
        """The typed verdict (ack/nack), direct to the command's sender."""
        # A command arrives direct; the reply goes back to its sender's class.
        if not isinstance(envelope, DirectRoutingEnvelope):
            return
        from_class = envelope.from_class
        if from_class is None:
            return  # unknown sender class token: nowhere to address the reply
        self.send(
            envelope=self.direct_envelope(
                type_name=verdict.type_name,
                to_class=from_class,
                to_alias=envelope.from_alias,
            ),
            body=verdict.to_bytes(),
        )

    # ------------------------------------------------------------------
    # Scheduler hooks
    # ------------------------------------------------------------------

    def _publish_stream(self, message: WeatherMessage, radio_channel: str) -> None:
        if isinstance(message, WeatherForecast):
            with self._sessions() as session:
                message = store_forecast(session, message)
        envelope = self.broadcast_envelope(
            type_name=message.type_name, radio_channel=radio_channel
        )
        self.send(envelope=envelope, body=json.dumps(message.to_dict()).encode("utf-8"))
        self.logger.info(
            "published %s", envelope.routing_key, extra={"radio": radio_channel}
        )

    def _observation_published(
        self, observation: WeatherObservation, slot_s: int
    ) -> None:
        with self._sessions() as session:
            save_last_observation(
                session, observation=observation, published_slot=slot_s
            )

    def _raise_glitch(self, level: LogLevel, summary: str, details: str) -> None:
        glitch = Glitch(
            from_g_node_alias=self.alias,
            node=GLITCH_NODE,
            type=level,
            summary=summary,
            details=details,
            created_ms=self.clock.now() * 1000,
        )
        envelope = self.broadcast_envelope(type_name=glitch.type_name)
        self.send(envelope=envelope, body=json.dumps(glitch.to_dict()).encode("utf-8"))
        self.logger.warning("glitch: %s — %s", summary, details)


def _reason(e: Exception) -> str:
    """The refusal reason, verbatim from the refusing check — the DB
    driver's message for integrity refusals, str(e) otherwise."""
    if isinstance(e, IntegrityError) and e.orig is not None:
        return str(e.orig).strip()
    return str(e)
