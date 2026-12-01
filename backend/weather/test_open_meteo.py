from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from email.utils import format_datetime
import threading
import time
from unittest import TestCase
from unittest.mock import Mock

import requests
from django.test import override_settings

from .services import open_meteo as open_meteo_service
from .services.open_meteo import (
    CityNotFoundError,
    CURRENT_VARIABLES,
    DAILY_VARIABLES,
    FORECAST_URL,
    GEOCODING_URL,
    HOURLY_VARIABLES,
    InvalidWeatherRequest,
    OpenMeteoClient,
    WeatherProviderError,
    WeatherProviderUnavailable,
)


class FakeResponse:
    def __init__(
        self,
        payload=None,
        status_code=200,
        json_error=None,
        headers=None,
        text='',
    ):
        self.payload = payload
        self.status_code = status_code
        self.json_error = json_error
        self.headers = headers or {}
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f'HTTP {self.status_code}')

    def json(self):
        if self.json_error:
            raise self.json_error
        return self.payload


class OpenMeteoClientTests(TestCase):
    def setUp(self):
        self.session = Mock()
        self.client = OpenMeteoClient(session=self.session)
        with open_meteo_service._PROVIDER_COOLDOWN_LOCK:
            open_meteo_service._provider_cooldown_until = 0.0

    def test_search_city_strips_query_and_normalizes_locations(self):
        self.session.get.return_value = FakeResponse(
            {
                'results': [
                    {
                        'id': 123,
                        'name': 'New Delhi',
                        'latitude': 28.6139,
                        'longitude': 77.209,
                        'country': 'India',
                        'country_code': 'IN',
                        'admin1': 'Delhi',
                        'timezone': 'Asia/Kolkata',
                    }
                ]
            }
        )

        locations = self.client.search_city('  New Delhi  ')

        self.assertEqual(locations[0]['name'], 'New Delhi')
        self.assertEqual(locations[0]['latitude'], 28.6139)
        self.assertEqual(locations[0]['country'], 'India')
        self.session.get.assert_called_once_with(
            GEOCODING_URL,
            params={
                'name': 'New Delhi',
                'count': 5,
                'language': 'en',
                'format': 'json',
            },
            timeout=(3.05, 10),
        )

    def test_search_rejects_empty_or_oversized_query_before_http_call(self):
        for query in ('  ', 'x' * 101, None):
            with self.subTest(query=query):
                with self.assertRaises(InvalidWeatherRequest):
                    self.client.search_city(query)
        self.session.get.assert_not_called()

    def test_search_reports_no_matching_city(self):
        self.session.get.return_value = FakeResponse({'results': []})

        with self.assertRaises(CityNotFoundError):
            self.client.search_city('No Such City')

    def test_search_rejects_malformed_location_coordinates(self):
        self.session.get.return_value = FakeResponse(
            {'results': [{'name': 'Broken City', 'latitude': 91, 'longitude': 0}]}
        )

        with self.assertRaises(WeatherProviderError):
            self.client.search_city('Broken City')

    def test_current_weather_requests_metric_data_and_returns_timezone(self):
        self.session.get.return_value = FakeResponse(
            {
                'latitude': 28.6,
                'longitude': 77.2,
                'timezone': 'Asia/Kolkata',
                'timezone_abbreviation': 'IST',
                'utc_offset_seconds': 19800,
                'current': {
                    'time': '2026-06-01T17:30',
                    'temperature_2m': 42.5,
                    'relative_humidity_2m': 55,
                    'apparent_temperature': 45.1,
                    'wind_speed_10m': 12.3,
                    'weather_code': 2,
                    'is_day': 1,
                },
            }
        )

        result = self.client.get_current_weather(
            Decimal('28.6'),
            Decimal('77.2'),
        )

        self.assertEqual(result['timezone']['name'], 'Asia/Kolkata')
        self.assertEqual(result['timezone']['utc_offset_seconds'], 19800)
        self.assertEqual(result['current']['temperature_c'], 42.5)
        self.assertEqual(result['current']['relative_humidity_percent'], 55.0)
        self.assertTrue(result['current']['is_day'])
        self.session.get.assert_called_once()
        url = self.session.get.call_args.args[0]
        kwargs = self.session.get.call_args.kwargs
        self.assertEqual(url, FORECAST_URL)
        self.assertEqual(kwargs['params']['temperature_unit'], 'celsius')
        self.assertEqual(kwargs['params']['wind_speed_unit'], 'kmh')
        self.assertEqual(kwargs['params']['timezone'], 'auto')

    def test_current_weather_rejects_invalid_coordinates_before_http_call(self):
        for latitude, longitude in ((91, 0), (0, -181), (True, 0), (float('nan'), 0)):
            with self.subTest(latitude=latitude, longitude=longitude):
                with self.assertRaises(InvalidWeatherRequest):
                    self.client.get_current_weather(latitude, longitude)
        self.session.get.assert_not_called()

    def test_current_weather_rejects_malformed_provider_data(self):
        payload = {
            'latitude': 10,
            'longitude': 20,
            'timezone': 'Etc/UTC',
            'timezone_abbreviation': 'GMT',
            'utc_offset_seconds': 0,
            'current': {
                'time': 'not-a-time',
                'temperature_2m': 30,
                'relative_humidity_2m': 60,
                'apparent_temperature': 31,
                'wind_speed_10m': 2,
                'weather_code': 1,
                'is_day': 1,
            },
        }
        self.session.get.return_value = FakeResponse(payload)

        with self.assertRaises(WeatherProviderError):
            self.client.get_current_weather(10, 20)

    def test_weather_bundle_parses_current_hourly_and_daily_data_in_one_request(self):
        days = 2
        dates = ['2026-06-01', '2026-06-02']
        self.session.get.return_value = FakeResponse(
            {
                'latitude': 28.6,
                'longitude': 77.2,
                'timezone': 'Asia/Kolkata',
                'timezone_abbreviation': 'IST',
                'utc_offset_seconds': 19800,
                'current': {
                    'time': '2026-06-01T17:30',
                    'temperature_2m': 42.5,
                    'relative_humidity_2m': 55,
                    'apparent_temperature': 45.1,
                    'wind_speed_10m': 12.3,
                    'weather_code': 2,
                    'is_day': 1,
                },
                'hourly': {
                    'time': ['2026-06-01T00:00'],
                    'temperature_2m': [30],
                    'relative_humidity_2m': [70],
                    'apparent_temperature': [34],
                    'wind_speed_10m': [4],
                    'weather_code': [2],
                },
                'daily': {
                    'time': dates,
                    'temperature_2m_max': [40, 41],
                    'temperature_2m_min': [28, 29],
                    'sunrise': [f'{day}T05:30' for day in dates],
                    'sunset': [f'{day}T18:30' for day in dates],
                    'weather_code': [2, 3],
                },
            }
        )

        result = self.client.get_weather_bundle(28.6, 77.2, days=days)

        self.assertEqual(result['current']['temperature_c'], 42.5)
        self.assertEqual(result['current']['is_day'], True)
        self.assertEqual(result['hourly'][0]['apparent_temperature_c'], 34.0)
        self.assertEqual(result['daily'][0]['temperature_min_c'], 28.0)
        self.assertEqual(result['daily'][0]['sunrise'], '2026-06-01T05:30')
        self.session.get.assert_called_once()
        _, kwargs = self.session.get.call_args
        self.assertEqual(kwargs['params']['current'], ','.join(CURRENT_VARIABLES))
        self.assertEqual(kwargs['params']['hourly'], ','.join(HOURLY_VARIABLES))
        self.assertEqual(kwargs['params']['daily'], ','.join(DAILY_VARIABLES))
        self.assertEqual(kwargs['params']['forecast_days'], days)

    def test_weather_bundle_rejects_invalid_current_data(self):
        self.session.get.return_value = FakeResponse(
            {
                'latitude': 10,
                'longitude': 20,
                'timezone': 'Etc/UTC',
                'timezone_abbreviation': 'GMT',
                'utc_offset_seconds': 0,
                'current': {'time': 'invalid'},
            }
        )

        with self.assertRaises(WeatherProviderError):
            self.client.get_weather_bundle(10, 20)

    def test_forecast_returns_aligned_hourly_and_five_daily_series(self):
        start = date(2026, 6, 1)
        hourly = {
            'time': ['2026-06-01T00:00', '2026-06-01T01:00'],
            'temperature_2m': [30, 29.5],
            'relative_humidity_2m': [70, 72],
            'apparent_temperature': [34, 33],
            'wind_speed_10m': [4, 5],
            'weather_code': [2, 3],
        }
        daily = {'time': [(start + timedelta(days=index)).isoformat() for index in range(5)]}
        daily.update(
            {
                'temperature_2m_max': [40, 41, 39, 38, 37],
                'temperature_2m_min': [28, 29, 27, 26, 25],
                'sunrise': [f'{day}T05:30' for day in daily['time']],
                'sunset': [f'{day}T18:30' for day in daily['time']],
                'weather_code': [2, 3, 1, 0, 2],
            }
        )
        self.session.get.return_value = FakeResponse(
            {
                'latitude': 28.6,
                'longitude': 77.2,
                'timezone': 'Asia/Kolkata',
                'timezone_abbreviation': 'IST',
                'utc_offset_seconds': 19800,
                'hourly': hourly,
                'daily': daily,
            }
        )

        result = self.client.get_forecast(28.6, 77.2)

        self.assertEqual(result['forecast_days'], 5)
        self.assertEqual(len(result['daily']), 5)
        self.assertEqual(len(result['hourly']), 2)
        self.assertEqual(result['daily'][0]['temperature_max_c'], 40.0)
        self.assertEqual(result['hourly'][1]['relative_humidity_percent'], 72.0)
        self.assertEqual(result['timezone']['name'], 'Asia/Kolkata')
        _, kwargs = self.session.get.call_args
        self.assertEqual(kwargs['params']['forecast_days'], 5)
        self.assertEqual(kwargs['params']['hourly'], ','.join(HOURLY_VARIABLES))
        self.assertEqual(kwargs['params']['daily'], ','.join(DAILY_VARIABLES))

    def test_forecast_rejects_mismatched_hourly_arrays(self):
        payload = {
            'latitude': 10,
            'longitude': 20,
            'timezone': 'Etc/UTC',
            'timezone_abbreviation': 'GMT',
            'utc_offset_seconds': 0,
            'hourly': {
                'time': ['2026-06-01T00:00'],
                'temperature_2m': [],
                'relative_humidity_2m': [50],
                'apparent_temperature': [30],
                'wind_speed_10m': [2],
                'weather_code': [1],
            },
            'daily': {},
        }
        self.session.get.return_value = FakeResponse(payload)

        with self.assertRaises(WeatherProviderError):
            self.client.get_forecast(10, 20)

    def test_forecast_rejects_wrong_number_of_daily_periods(self):
        daily = {
            'time': ['2026-06-01'],
            'temperature_2m_max': [30],
            'temperature_2m_min': [20],
            'sunrise': ['2026-06-01T05:00'],
            'sunset': ['2026-06-01T18:00'],
            'weather_code': [1],
        }
        self.session.get.return_value = FakeResponse(
            {
                'latitude': 10,
                'longitude': 20,
                'timezone': 'Etc/UTC',
                'timezone_abbreviation': 'GMT',
                'utc_offset_seconds': 0,
                'hourly': {
                    'time': ['2026-06-01T00:00'],
                    'temperature_2m': [25],
                    'relative_humidity_2m': [50],
                    'apparent_temperature': [26],
                    'wind_speed_10m': [2],
                    'weather_code': [1],
                },
                'daily': daily,
            }
        )

        with self.assertRaises(WeatherProviderError):
            self.client.get_forecast(10, 20)

    def test_forecast_rejects_invalid_day_count(self):
        for days in (0, 17, True, 2.5):
            with self.subTest(days=days):
                with self.assertRaises(InvalidWeatherRequest):
                    self.client.get_forecast(10, 20, days=days)
        self.session.get.assert_not_called()

    def test_network_and_rate_limit_failures_are_explicit(self):
        self.session.get.side_effect = requests.Timeout('timed out')
        with self.assertRaises(WeatherProviderUnavailable):
            self.client.search_city('Delhi')

        self.session.get.side_effect = None
        self.session.get.return_value = FakeResponse(status_code=429)
        with self.assertRaises(WeatherProviderUnavailable):
            self.client.search_city('Delhi')

    def test_forecast_429_logs_sanitized_body_and_respects_retry_after(self):
        body = (
            '{"message":"burst","api_key":"top-secret",'
            '"token":"hidden-token","authorization":"Bearer hidden-bearer"}'
            + ('x' * 600)
        )
        self.session.get.return_value = FakeResponse(
            status_code=429,
            headers={'Retry-After': '120'},
            text=body,
        )

        with self.assertLogs('weather.services.open_meteo', level='WARNING') as logs:
            with self.assertRaises(WeatherProviderUnavailable):
                self.client.get_weather_bundle(28.6, 77.2)

        message = '\n'.join(logs.output)
        self.assertIn("Retry-After='120'", message)
        self.assertIn('burst', message)
        self.assertIn('[REDACTED]', message)
        self.assertIn('...[truncated]', message)
        self.assertNotIn('top-secret', message)
        self.assertNotIn('hidden-token', message)
        self.assertNotIn('hidden-bearer', message)
        self.assertGreaterEqual(
            open_meteo_service._provider_cooldown_until - time.monotonic(),
            119,
        )

    def test_forecast_cooldown_blocks_repeat_requests_without_retrying(self):
        self.session.get.return_value = FakeResponse(
            status_code=429,
            headers={'Retry-After': '120'},
        )

        with self.assertRaises(WeatherProviderUnavailable):
            self.client.get_weather_bundle(28.6, 77.2)
        with self.assertRaises(WeatherProviderUnavailable):
            self.client.get_weather_bundle(28.6, 77.2)

        self.session.get.assert_called_once()

    def test_forecast_cooldown_does_not_change_city_search(self):
        self.session.get.return_value = FakeResponse(
            status_code=429,
            headers={'Retry-After': '120'},
        )
        with self.assertRaises(WeatherProviderUnavailable):
            self.client.get_weather_bundle(28.6, 77.2)

        self.session.get.return_value = FakeResponse(
            {
                'results': [
                    {'name': 'Delhi', 'latitude': 28.6, 'longitude': 77.2}
                ]
            }
        )

        results = self.client.search_city('Delhi')

        self.assertEqual(results[0]['name'], 'Delhi')
        self.assertEqual(self.session.get.call_count, 2)

    @override_settings(OPEN_METEO_FAILURE_COOLDOWN_SECONDS=45)
    def test_invalid_retry_after_uses_configured_cooldown(self):
        self.session.get.return_value = FakeResponse(
            status_code=429,
            headers={'Retry-After': 'not-a-valid-date'},
        )

        with self.assertRaises(WeatherProviderUnavailable):
            self.client.get_weather_bundle(28.6, 77.2)

        self.assertGreaterEqual(
            open_meteo_service._provider_cooldown_until - time.monotonic(),
            44,
        )

    def test_http_date_retry_after_is_respected(self):
        retry_after = format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=120),
            usegmt=True,
        )
        self.session.get.return_value = FakeResponse(
            status_code=429,
            headers={'Retry-After': retry_after},
        )

        with self.assertRaises(WeatherProviderUnavailable):
            self.client.get_weather_bundle(28.6, 77.2)

        self.assertGreaterEqual(
            open_meteo_service._provider_cooldown_until - time.monotonic(),
            118,
        )

    def test_forecast_request_is_serialized_across_clients(self):
        active_requests = 0
        maximum_active_requests = 0
        state_lock = threading.Lock()

        def fake_get(*args, **kwargs):
            nonlocal active_requests, maximum_active_requests
            with state_lock:
                active_requests += 1
                maximum_active_requests = max(
                    maximum_active_requests,
                    active_requests,
                )
            time.sleep(0.02)
            with state_lock:
                active_requests -= 1
            return FakeResponse({})

        session = Mock()
        session.get.side_effect = fake_get
        clients = [OpenMeteoClient(session=session) for _ in range(6)]
        with ThreadPoolExecutor(max_workers=6) as executor:
            list(
                executor.map(
                    lambda client: client._get_json(FORECAST_URL, {}),
                    clients,
                )
            )

        self.assertEqual(maximum_active_requests, 1)

    def test_forecast_request_recovers_after_cooldown_expires(self):
        with open_meteo_service._PROVIDER_COOLDOWN_LOCK:
            open_meteo_service._provider_cooldown_until = time.monotonic() - 1
        self.session.get.return_value = FakeResponse({})

        payload = self.client._get_json(FORECAST_URL, {})

        self.assertEqual(payload, {})
        self.session.get.assert_called_once()

    def test_server_failure_is_unavailable_and_bad_request_is_provider_error(self):
        self.session.get.return_value = FakeResponse(status_code=503)
        with self.assertRaises(WeatherProviderUnavailable):
            self.client.search_city('Delhi')

        self.session.get.return_value = FakeResponse(status_code=400)
        with self.assertRaises(WeatherProviderError):
            self.client.search_city('Delhi')

    def test_invalid_json_and_provider_error_payload_are_reported(self):
        self.session.get.return_value = FakeResponse(
            json_error=ValueError('bad json'),
        )
        with self.assertRaises(WeatherProviderError):
            self.client.search_city('Delhi')

        self.session.get.return_value = FakeResponse(
            {'error': True, 'reason': 'Invalid latitude'},
        )
        with self.assertRaisesRegex(WeatherProviderError, 'Invalid latitude'):
            self.client.search_city('Delhi')
