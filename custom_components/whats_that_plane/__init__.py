import os
import shutil
import logging
import asyncio
import dataclasses
import hashlib
import math
import re
import time
from datetime import timedelta
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, CoreState, Event
from homeassistant.const import EVENT_HOMEASSISTANT_START
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from FlightRadarAPI import FlightRadar24API
from FlightRadarAPI.core import Core
from FlightRadarAPI.entities.flight import Flight
from FlightRadarAPI.flight_tracker_config import FlightTrackerConfig
from FlightRadarAPI.request import APIClient
from geopy.distance import geodesic
from .helpers import _get_path
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
PLATFORMS = ["sensor"]

# FR24's live feed rate limit, measured 2026-12-07: a burst of ~20 requests, then roughly one request
# per 8.5 s per IP. One request every 10 s ran 100% clean; every 7 s got 17% 429s; every 3 s, ~60%.
MIN_UPDATE_INTERVAL_SECONDS = 10
# FR24 answers too-frequent polling with HTTP 429. Back off exponentially up to this cap.
MAX_BACKOFF_SECONDS = 300
# How long to keep serving the last good flight data while FR24 is failing before
# marking the sensor unavailable. Stops the entity (and the map) flapping on brief blips.
STALE_DATA_GRACE_SECONDS = 300
# How many polls to retry fetching details (airline, route, images) for a flight whose first fetch failed.
DETAILS_MAX_ATTEMPTS = 3


def _is_rate_limited(err: Exception) -> bool:
    response = getattr(err, "response", None)
    status = getattr(response, "status_code", None)
    return status == 429 or re.search(r"\b429\b", str(err)) is not None


ORIGIN_LATITUDE = 'airport/origin/position/latitude'
ORIGIN_LONGITUDE = 'airport/origin/position/longitude'
DESTINATION_LATITUDE = 'airport/destination/position/latitude'
DESTINATION_LONGITUDE = 'airport/destination/position/longitude'

MAP_JS_FILENAME = "whats-that-plane-map.js"
MAP_JS_PATH = f"/local/community/{DOMAIN}/{MAP_JS_FILENAME}"


def _url_base(url: str) -> str:
    return url.split("?", 1)[0]


def get_map_js_url() -> str:
    """Return the card URL with a ?v= hash of its contents.

    Browsers cache /local files, so without a changing URL they keep running an old card
    after an update until the user hard-refreshes. The hash changes only when the JS does.
    """
    source_file = os.path.join(os.path.dirname(__file__), "www", MAP_JS_FILENAME)
    try:
        with open(source_file, "rb") as f:
            version = hashlib.sha256(f.read()).hexdigest()[:8]
    except OSError as e:
        _LOGGER.warning(f"Could not read {MAP_JS_FILENAME} to version its URL: {e}")
        return MAP_JS_PATH
    return f"{MAP_JS_PATH}?v={version}"


def setup_frontend_files(hass: HomeAssistant) -> None:
    source_dir = os.path.join(os.path.dirname(__file__), 'www')
    destination_dir = hass.config.path(f"www/community/{DOMAIN}")

    if not os.path.exists(source_dir):
        _LOGGER.error(f"www source directory not found at {source_dir}")
        return

    if not os.path.exists(destination_dir):
        os.makedirs(destination_dir)
        _LOGGER.info(f"Created www destination directory at {destination_dir}")

    for filename in os.listdir(source_dir):
        source_file = os.path.join(source_dir, filename)
        destination_file = os.path.join(destination_dir, filename)

        should_copy = False
        if not os.path.exists(destination_file):
            should_copy = True
        else:
            try:
                source_time = os.path.getmtime(source_file)
                destination_time = os.path.getmtime(destination_file)
                if source_time > destination_time:
                    should_copy = True
            except OSError as e:
                _LOGGER.warning(f"Could not compare file times for {filename}: {e}")
                should_copy = True

        if should_copy:
            try:
                shutil.copy2(source_file, destination_file)
                _LOGGER.info(f"Copied/Updated {filename} in {destination_dir}")
            except OSError as e:
                _LOGGER.error(f"Failed to copy {filename}: {e}")

async def register_lovelace_resource(hass, url):
    lovelace = hass.data.get("lovelace")
    if lovelace is None:
        _LOGGER.warning("Could not register Lovelace resource, 'lovelace' not found in hass.data")
        return

    if not hasattr(lovelace, "resources"):
        _LOGGER.warning("Could not register Lovelace resource, 'resources' attribute not found in lovelace data")
        return

    resources = lovelace.resources
    if resources is None:
        _LOGGER.warning("Lovelace resources is None.")
        return

    for res in resources.async_items():
        if res["url"] == url:
            _LOGGER.info(f"Lovelace resource '{url}' is already registered.")
            return
        if _url_base(res["url"]) == _url_base(url):
            # Same card, older version: update in place so the card is never loaded twice.
            _LOGGER.info(f"Updating Lovelace resource {res['url']} -> {url}")
            try:
                await resources.async_update_item(res["id"], {"res_type": "module", "url": url})
            except Exception as e:
                _LOGGER.error(f"Failed to update Lovelace resource: {e}")
            return

    _LOGGER.info(f"Registering Lovelace resource: {url}")
    try:
        await resources.async_create_item({
            "res_type": "module",
            "url": url,
        })
    except Exception as e:
        _LOGGER.error(f"Failed to register Lovelace resource: {e}")

async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    await hass.async_add_executor_job(setup_frontend_files, hass)
    map_js_url = await hass.async_add_executor_job(get_map_js_url)

    async def _register_resource(event: Event | None = None) -> None:
        await register_lovelace_resource(hass, map_js_url)
        hass.data.pop("whats_that_plane_listener", None)

    if hass.state is CoreState.running:
        await _register_resource()
    else:
        hass.data["whats_that_plane_listener"] = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_START, _register_resource
        )

    hass.data.setdefault(DOMAIN, {})

    coordinator = WhatsThatPlaneCoordinator(hass, entry=entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(update_listener))
    return True

async def update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if len(hass.config_entries.async_entries(DOMAIN)) == 1:
        _LOGGER.info("Last entry for What's that plane?! being removed, cleaning up resources.")
        await async_remove_lovelace_resource(hass, MAP_JS_PATH)
        await hass.async_add_executor_job(remove_frontend_files, hass)

    if listener := hass.data.pop("whats_that_plane_listener", None):
        listener()

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
    return unload_ok

def remove_frontend_files(hass: HomeAssistant) -> None:
    destination_dir = hass.config.path(f"www/community/{DOMAIN}")
    if os.path.exists(destination_dir):
        shutil.rmtree(destination_dir)
        _LOGGER.info(f"Removed www directory at {destination_dir}")

async def async_remove_lovelace_resource(hass: HomeAssistant, url: str):
    lovelace = hass.data.get("lovelace")
    if lovelace and hasattr(lovelace, "resources"):
        resources = lovelace.resources
        # Match on the path alone so any versioned (?v=...) registration is removed.
        resource_to_remove = next(
            (res for res in resources.async_items() if _url_base(res["url"]) == _url_base(url)), None
        )

        if resource_to_remove:
            try:
                await resources.async_delete_item(resource_to_remove["id"])
                _LOGGER.info(f"Removed Lovelace resource: {url}")
            except Exception as e:
                _LOGGER.error(f"Failed to remove Lovelace resource: {e}")
        else:
            _LOGGER.warning(f"Could not find Lovelace resource to remove: {url}")

class WhatsThatPlaneCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry | None = None, config: dict | None = None):
        if entry:
            self.config_entry = entry
            self._config = {**entry.data, **entry.options}
        elif config:
            self.config_entry = None
            self._config = config
        else:
            raise ValueError("Coordinator must be initialized with either an entry or a config dict.")

        update_seconds = self._config.get("update_interval", 60)
        if update_seconds < MIN_UPDATE_INTERVAL_SECONDS:
            _LOGGER.warning(
                f"update_interval of {update_seconds}s is below FlightRadar24's rate limit; "
                f"using {MIN_UPDATE_INTERVAL_SECONDS}s"
            )
            update_seconds = MIN_UPDATE_INTERVAL_SECONDS
        self.fr_api = FlightRadar24API()
        self._feed_client = APIClient()
        self.tracked_flights = {}
        self.historic_flights = []
        self._base_interval = timedelta(seconds=update_seconds)
        self._backoff_level = 0
        self._last_success = None
        self._failure_logged = False

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=self._base_interval,
        )

    def _fetch_flights(self, bounds: str) -> list:
        # Deliberately not FlightRadar24API.get_flights(): when an area has no planes in it, FR24
        # still returns its global full_count, which the library mistakes for a stale server and
        # retries up to 4 more times. That turned most quiet polls into 5 requests and was the
        # main cause of the 429s. Same transport and parsing as the library, one request per poll.
        params = {**dataclasses.asdict(FlightTrackerConfig()), "bounds": bounds}
        response = self._feed_client.request(
            Core.real_time_flight_tracker_data_url, params=params, headers=Core.json_headers, timeout=10
        )
        content = response.get_json_content()
        return [
            Flight(flight_id, flight_info)
            for flight_id, flight_info in content.items()
            if flight_id[0].isnumeric()
        ]

    def _get_flight_details(self, flight) -> dict:
        # FlightRadarAPI >= 1.6 uses curl_cffi with a Chrome TLS fingerprint, which FR24 accepts.
        # The cloudscraper workaround from 2.0.2 is no longer needed (tested 2026-12-07: same
        # success rate, no Cloudflare blocks for either).
        return self.fr_api.get_flight_details(flight)

    def _on_fetch_success(self) -> None:
        self._last_success = time.time()
        if self._backoff_level or self._failure_logged:
            _LOGGER.info("FlightRadar24 polling recovered, resuming normal update interval")
        self._backoff_level = 0
        self._failure_logged = False
        self.update_interval = self._base_interval

    def _on_fetch_failure(self, err: Exception):
        if _is_rate_limited(err):
            self._backoff_level += 1
            backoff = min(self._base_interval.total_seconds() * (2 ** self._backoff_level), MAX_BACKOFF_SECONDS)
            self.update_interval = timedelta(seconds=max(backoff, self._base_interval.total_seconds()))

        within_grace = (
            self.data is not None
            and self._last_success is not None
            and time.time() - self._last_success < STALE_DATA_GRACE_SECONDS
        )
        if within_grace:
            if not self._failure_logged:
                _LOGGER.warning(
                    f"FlightRadar24 request failed ({err}); keeping last flight data, "
                    f"next attempt in {int(self.update_interval.total_seconds())}s"
                )
                self._failure_logged = True
            return self.data

        raise UpdateFailed(f"Error communicating with API: {err}")

    @property
    def config(self):
        return self._config

    def _calculate_bearing(self, your_latitude, your_longitude, flight_latitude, flight_longitude):
        delta_longitude = math.radians(flight_longitude - your_longitude)
        your_latitude = math.radians(your_latitude)
        flight_latitude = math.radians(flight_latitude)
        y = math.sin(delta_longitude) * math.cos(flight_latitude)
        x = math.cos(your_latitude) * math.sin(flight_latitude) - math.sin(your_latitude) * math.cos(flight_latitude) * math.cos(delta_longitude)
        initial_bearing = math.atan2(y, x)
        return (math.degrees(initial_bearing) + 360) % 360

    def _is_within_fov(self, bearing, direction, fov):
        if fov >= 360:
            return True
        half_fov = fov / 2
        lower_bound = (direction - half_fov) % 360
        upper_bound = (direction + half_fov) % 360
        return lower_bound <= bearing <= upper_bound if lower_bound < upper_bound else bearing >= lower_bound or bearing <= upper_bound

    async def _async_update_data(self):
        config = self.config
        try:
            bounds = await self.hass.async_add_executor_job(
                self.fr_api.get_bounds_by_point, config["latitude"], config["longitude"], config["radius_km"] * 1000
            )
            all_flights = await self.hass.async_add_executor_job(self._fetch_flights, bounds)
        except Exception as err:
            return self._on_fetch_failure(err)

        self._on_fetch_success()

        try:
            your_latitude = config["latitude"]
            your_longitude = config["longitude"]
            minimum_altitude = config.get("filter_flight_altitude_ft_minimum", 0)
            maximum_altitude = config.get("filter_flight_altitude_ft_maximum", 60000)
            hold_seconds = config.get("hold_flight_data_seconds", 0)
            distance_units = config.get("distance_units", "imperial (miles (mi))")
            altitude_units = config.get("altitude_units", "imperial (feet (ft))")
            speed_units = config.get("speed_units", "imperial (miles per hour (mph))")

            all_flights_map = {flight.id: flight for flight in all_flights if flight.id}
            currently_visible_ids = set()

            for flight_id, flight in all_flights_map.items():
                if flight.latitude is None or flight.longitude is None:
                    continue

                flight_altitude_for_filter = flight.altitude if flight.altitude is not None else 0
                if not (minimum_altitude <= flight_altitude_for_filter <= maximum_altitude):
                    continue

                flight_bearing = self._calculate_bearing(your_latitude, your_longitude, flight.latitude, flight.longitude)

                if not self._is_within_fov(flight_bearing, config["facing_direction"], config["fov_cone"]):
                    continue

                # Checked last: geodesic() costs far more than the altitude and bearing checks above.
                flight_distance_km = geodesic((your_latitude, your_longitude), (flight.latitude, flight.longitude)).km
                if flight_distance_km <= config["radius_km"]:
                    currently_visible_ids.add(flight_id)

                    tracked = self.tracked_flights.get(flight_id)
                    if tracked is None:
                        _LOGGER.debug(f"New flight in FOV: {flight_id}")
                        tracked = {"data": {}, "details_attempts": 0, "details_ok": False}
                        self.tracked_flights[flight_id] = tracked

                    if not tracked.get("details_ok", True) and tracked.get("details_attempts", 0) < DETAILS_MAX_ATTEMPTS:
                        tracked["details_attempts"] += 1
                        try:
                            details = await self.hass.async_add_executor_job(self._get_flight_details, flight)
                            # Keep any trail points gathered while details were missing.
                            if not details.get("trail") and tracked["data"].get("trail"):
                                details["trail"] = tracked["data"]["trail"]
                            tracked["data"] = details
                            tracked["details_ok"] = True
                        except Exception as e:
                            _LOGGER.warning(
                                f"Could not fetch details for {flight_id} "
                                f"(attempt {tracked['details_attempts']}/{DETAILS_MAX_ATTEMPTS}): {e}"
                            )

                    flight_details = tracked["data"]

                    flight_details['latitude'] = flight.latitude
                    flight_details['longitude'] = flight.longitude

                    if flight.altitude is not None:
                        if altitude_units.startswith('metric'):
                            flight_details['altitude'] = round(flight.altitude * 0.3048)
                        else:
                            flight_details['altitude'] = flight.altitude
                    else:
                        flight_details['altitude'] = 0

                    flight_details['heading'] = flight.heading

                    if flight.ground_speed is not None:
                        flight_details['ground_speed_kts'] = flight.ground_speed
                        if speed_units.startswith('metric'):
                            flight_details['ground_speed'] = round(flight.ground_speed * 1.852)
                        else:
                            flight_details['ground_speed'] = round(flight.ground_speed * 1.15078)
                    else:
                        flight_details['ground_speed_kts'] = 0
                        flight_details['ground_speed'] = 0

                    flight_details['callsign'] = flight.callsign

                    if 'trail' not in flight_details:
                        flight_details['trail'] = []

                    latest_point = {
                        "lat": flight.latitude,
                        "lng": flight.longitude,
                        "alt": flight.altitude,
                        "spd": flight.ground_speed,
                        "hd": flight.heading,
                        "ts": int(time.time())
                    }
                    if not flight_details['trail'] or (flight_details['trail'][0]['lat'] != latest_point['lat'] or flight_details['trail'][0]['lng'] != latest_point['lng']):
                        flight_details['trail'].insert(0, latest_point)

                    identification = flight_details.get("identification")
                    if not isinstance(identification, dict):
                        identification = {}
                        flight_details["identification"] = identification
                    identification["id"] = flight.id
                    identification["callsign"] = flight.callsign

                    origin_position = (_get_path(flight_details, ORIGIN_LATITUDE, default=None), _get_path(flight_details, ORIGIN_LONGITUDE, default=None))
                    destination_position = (_get_path(flight_details, DESTINATION_LATITUDE, default=None), _get_path(flight_details, DESTINATION_LONGITUDE, default=None))
                    current_position = (flight.latitude, flight.longitude)

                    total_distance, distance_traveled, progress_percent = 0, 0, 0

                    if all(position is not None for position in origin_position) and all(position is not None for position in destination_position) and all(position is not None for position in current_position):
                        total_dist_val_km = geodesic(origin_position, destination_position).km
                        distance_traveled_val_km = geodesic(origin_position, current_position).km

                        if distance_units.startswith('imperial'):
                            total_distance = round(total_dist_val_km * 0.621371)
                            distance_traveled = round(distance_traveled_val_km * 0.621371)
                        else:
                            total_distance = round(total_dist_val_km)
                            distance_traveled = round(distance_traveled_val_km)

                        if total_distance > 0:
                            progress_percent = min(round((distance_traveled / total_distance) * 100), 100)

                    flight_details['total_distance'] = total_distance
                    flight_details['distance_traveled'] = distance_traveled
                    flight_details['progress_percent'] = progress_percent

                    self.tracked_flights[flight_id]["last_seen"] = time.time()

            expired_flight_ids = []
            for flight_id, flight_info in self.tracked_flights.items():
                if flight_id not in currently_visible_ids:
                    if time.time() - flight_info.get("last_seen", 0) > hold_seconds:
                        _LOGGER.debug(f"Flight {flight_id} has expired and will be removed.")
                        expired_flight_ids.append(flight_id)

            historic_max_count = self._config.get("historic_flights_max_count", 0)
            for flight_id in expired_flight_ids:
                if flight_id in self.tracked_flights:
                    self.historic_flights.insert(0, self.tracked_flights[flight_id])
                    del self.tracked_flights[flight_id]

            if len(self.historic_flights) > historic_max_count:
                self.historic_flights = self.historic_flights[:historic_max_count]

            return list(self.tracked_flights.values())

        except Exception as err:
            raise UpdateFailed(f"Error communicating with API: {err}")