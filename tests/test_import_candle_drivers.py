import requests
from importlib import import_module

import pytest

from jesse import exceptions
from jesse.modes.import_candles_mode.drivers import drivers
from jesse.modes.import_candles_mode.drivers.Apex.ApexOmniPerpetualMain import (
    ApexOmniPerpetualMain,
)
from jesse.modes.import_candles_mode.drivers.Alpaca.AlpacaStocksMain import AlpacaStocksMain
from jesse.modes.import_candles_mode.drivers.Alpaca.alpaca_utils import ms_to_rfc3339
from jesse.modes.import_candles_mode.drivers.Binance.BinanceMain import BinanceMain
from jesse.modes.import_candles_mode.drivers.Bitfinex.BitfinexSpot import BitfinexSpot
from jesse.modes.import_candles_mode.drivers.Bybit.BybitMain import BybitMain
from jesse.modes.import_candles_mode.drivers.Coinbase.CoinbaseSpot import CoinbaseSpot
from jesse.modes.import_candles_mode.drivers.Gate.GateSpotMain import GateSpotMain
from jesse.modes.import_candles_mode.drivers.Gate.GateUSDTMain import GateUSDTMain
from jesse.modes.import_candles_mode.drivers.Hyperliquid.HyperliquidPerpetualMain import (
    HyperliquidPerpetualMain,
)
from jesse.modes.import_candles_mode.drivers.Kraken.KrakenPerpetualMain import (
    KrakenPerpetualMain,
)
from jesse.modes.import_candles_mode.drivers.Kraken.KrakenSpotMain import KrakenSpotMain
from jesse.modes.import_candles_mode.drivers.KuCoin.KuCoinFuturesMain import (
    KuCoinFuturesMain,
)
from jesse.modes.import_candles_mode.drivers.KuCoin.KuCoinSpotMain import KuCoinSpotMain
from jesse.modes.import_candles_mode.drivers.Lighter.LighterMain import LighterMain
from jesse.modes.import_candles_mode.drivers.interface import CandleExchange
from jesse.services.historical_data import HistoricalCandleRange, HistoricalCandleRequest
from jesse.services.historical_data.errors import ProviderRateLimitError


START_TIMESTAMP = 1_700_000_040_000


class FakeResponse:
    """Provide the requests.Response surface shared by the import drivers."""

    def __init__(self, payload, status_code=200, reason='OK'):
        self._payload = payload
        self.status_code = status_code
        self.reason = reason
        self.content = str(payload).encode()

    def json(self):
        return self._payload


def _mock_fetch_response(monkeypatch, driver, captured):
    """Mirror one provider schema and retain the outgoing request for assertions."""
    if isinstance(driver, BinanceMain):
        payload = [[START_TIMESTAMP, '1', '3', '0.5', '2', '4']]

        def request(url, params=None):
            captured.update(params or {})
            return FakeResponse(payload)

        monkeypatch.setattr(driver, '_make_request', request)
        return 'BTC-USDT', 'startTime', START_TIMESTAMP

    if isinstance(driver, BybitMain):
        payload = {'retMsg': 'OK', 'result': {'list': [[START_TIMESTAMP, '1', '3', '0.5', '2', '4']]}}

        def request(url, params=None, timeout=None):
            captured.update(params or {})
            return FakeResponse(payload)

        monkeypatch.setattr(driver.session, 'get', request)
        return 'BTC-USDT', 'start', START_TIMESTAMP

    if isinstance(driver, ApexOmniPerpetualMain):
        payload = {'data': {'BTCUSDT': [{
            't': START_TIMESTAMP, 'o': '1', 'c': '2', 'h': '3', 'l': '0.5', 'v': '4',
        }]}}

        def request(url, params=None):
            captured.update(params or {})
            return FakeResponse(payload)

        monkeypatch.setattr(requests, 'get', request)
        return 'BTC-USDT', 'start', START_TIMESTAMP // 1000

    if isinstance(driver, GateUSDTMain):
        payload = [{'t': START_TIMESTAMP // 1000, 'o': '1', 'c': '2', 'h': '3', 'l': '0.5', 'v': '4'}]

        def request(url, params=None, timeout=None):
            captured.update(params or {})
            return FakeResponse(payload)

        monkeypatch.setattr(driver.session, 'get', request)
        return 'BTC-USDT', 'from', START_TIMESTAMP // 1000

    if isinstance(driver, GateSpotMain):
        payload = [[str(START_TIMESTAMP // 1000), '4', '2', '3', '0.5', '1']]

        def request(url, params=None):
            captured.update(params or {})
            return FakeResponse(payload)

        monkeypatch.setattr(requests, 'get', request)
        return 'BTC-USDT', 'from', START_TIMESTAMP // 1000

    if isinstance(driver, HyperliquidPerpetualMain):
        driver.all_org_symbols = {'BTC-USD': 'BTC'}
        payload = [{'t': START_TIMESTAMP, 'o': '1', 'c': '2', 'h': '3', 'l': '0.5', 'v': '4'}]

        def request(url, json=None, headers=None):
            captured.update((json or {}).get('req', {}))
            return FakeResponse(payload)

        monkeypatch.setattr(requests, 'post', request)
        return 'BTC-USD', 'startTime', START_TIMESTAMP

    if isinstance(driver, LighterMain):
        driver._market_ids = {'BTC-USD': 1}
        payload = {'c': [{
            't': START_TIMESTAMP, 'o': '1', 'c': '2', 'h': '3', 'l': '0.5', 'v': '4',
        }]}

        def request(url, params=None):
            captured.update(params or {})
            return FakeResponse(payload)

        monkeypatch.setattr(requests, 'get', request)
        return 'BTC-USD', 'start_timestamp', START_TIMESTAMP

    if isinstance(driver, KuCoinFuturesMain):
        payload = [[START_TIMESTAMP, '1', '3', '0.5', '2', '4']]

        def request(params):
            captured.update(params)
            return payload

        monkeypatch.setattr(driver, '_request', request)
        return 'BTC-USDT', 'from', START_TIMESTAMP

    if isinstance(driver, KuCoinSpotMain):
        payload = [[str(START_TIMESTAMP // 1000), '1', '2', '3', '0.5', '4', '8']]

        def request(params):
            captured.update(params)
            return payload

        monkeypatch.setattr(driver, '_request', request)
        return 'BTC-USDT', 'startAt', START_TIMESTAMP // 1000

    if isinstance(driver, KrakenPerpetualMain):
        payload = {'candles': [{
            'time': START_TIMESTAMP, 'open': '1', 'close': '2', 'high': '3',
            'low': '0.5', 'volume': '4',
        }]}

        def request(url, params=None, timeout=None):
            captured.update(params or {})
            return FakeResponse(payload)

        monkeypatch.setattr(driver.session, 'get', request)
        return 'BTC-USD', 'from', START_TIMESTAMP // 1000

    if isinstance(driver, KrakenSpotMain):
        driver._altname_cache = {'BTC-USD': 'XBTUSD'}
        payload = {
            'error': [],
            'result': {
                'XXBTZUSD': [[START_TIMESTAMP // 1000, '1', '3', '0.5', '2', '1.5', '4', 1]],
                'last': START_TIMESTAMP // 1000,
            },
        }

        def request(url, params=None, timeout=None):
            captured.update(params or {})
            return FakeResponse(payload)

        monkeypatch.setattr(driver.session, 'get', request)
        return 'BTC-USD', 'since', START_TIMESTAMP // 1000

    if isinstance(driver, BitfinexSpot):
        driver.all_unique_symbols = {'BTC-USD': 'BTCUSD'}
        payload = [[START_TIMESTAMP, 1, 2, 3, 0.5, 4]]

        def request(url, params=None):
            captured.update(params or {})
            return FakeResponse(payload)

        monkeypatch.setattr(driver, '_make_request', request)
        return 'BTC-USD', 'start', START_TIMESTAMP

    if isinstance(driver, CoinbaseSpot):
        payload = {'candles': [{
            'start': START_TIMESTAMP // 1000, 'open': '1', 'close': '2',
            'high': '3', 'low': '0.5', 'volume': '4',
        }]}

        def request(url, params=None):
            captured.update(params or {})
            return FakeResponse(payload)

        monkeypatch.setattr(requests, 'get', request)
        return 'BTC-USD', 'start', START_TIMESTAMP // 1000

    if isinstance(driver, AlpacaStocksMain):
        # bars are keyed by ticker; `t` is the RFC3339 bar start (UTC)
        driver._feed = 'iex'
        driver._headers = {}
        payload = {'bars': {'BTC': [{
            't': ms_to_rfc3339(START_TIMESTAMP), 'o': '1', 'h': '3', 'l': '0.5', 'c': '2', 'v': '4',
        }]}}

        def request(url, params):
            captured.update(params or {})
            return payload

        monkeypatch.setattr(driver, '_get', request)
        return 'BTC-USD', 'start', ms_to_rfc3339(START_TIMESTAMP)

    raise AssertionError(f'No mocked provider contract for {type(driver).__name__}')


@pytest.mark.parametrize('driver_class', drivers.values(), ids=drivers.keys())
def test_registered_driver_fetch_contract(monkeypatch, driver_class):
    driver = driver_class()
    captured = {}
    symbol, start_key, expected_start = _mock_fetch_response(monkeypatch, driver, captured)

    candles = driver.fetch(symbol, START_TIMESTAMP, timeframe='1m')

    assert len(candles) == 1
    assert candles[0].keys() == {
        'id', 'exchange', 'symbol', 'timeframe', 'timestamp',
        'open', 'close', 'high', 'low', 'volume',
    }
    assert candles[0] | {'id': '<generated>'} == {
        'id': '<generated>',
        'exchange': driver.name,
        'symbol': symbol,
        'timeframe': '1m',
        'timestamp': START_TIMESTAMP,
        'open': 1.0,
        'close': 2.0,
        'high': 3.0,
        'low': 0.5,
        'volume': 4.0,
    }
    assert captured[start_key] == expected_start


@pytest.mark.parametrize('driver_class', drivers.values(), ids=drivers.keys())
def test_registered_driver_normalized_fetch_contract(monkeypatch, driver_class):
    driver = driver_class()
    captured = {}
    symbol, start_key, expected_start = _mock_fetch_response(monkeypatch, driver, captured)
    request = HistoricalCandleRequest(
        symbol=symbol,
        timeframe='1m',
        requested_range=HistoricalCandleRange(
            START_TIMESTAMP,
            START_TIMESTAMP + driver.count * 60_000,
        ),
    )

    batch = driver.fetch_candles(request)

    assert batch.request == request
    assert len(batch.candles) == 1
    candle = batch.candles[0]
    assert (
        candle.timestamp,
        candle.open,
        candle.close,
        candle.high,
        candle.low,
        candle.volume,
    ) == (START_TIMESTAMP, 1.0, 2.0, 3.0, 0.5, 4.0)
    assert batch.continuation_token is None
    assert captured[start_key] == expected_start


@pytest.mark.parametrize(
    ('status_code', 'exception_type'),
    [
        (400, ValueError),
        (404, ValueError),
        (429, ConnectionError),
        (502, exceptions.ExchangeInMaintenance),
        (503, ConnectionError),
    ],
)
def test_driver_http_error_contract(status_code, exception_type):
    response = FakeResponse({}, status_code=status_code, reason='provider error')

    with pytest.raises(exception_type):
        CandleExchange.validate_response(response)


def test_kucoin_exchange_rate_limit_is_bounded(monkeypatch):
    driver = drivers['KuCoin Spot']()
    attempts = []

    def request(url, params=None, timeout=None):
        attempts.append(params)
        return FakeResponse({'code': '429000', 'msg': 'too many requests'})

    monkeypatch.setattr(driver.session, 'get', request)
    kucoin_spot_module = import_module(
        'jesse.modes.import_candles_mode.drivers.KuCoin.KuCoinSpotMain'
    )
    monkeypatch.setattr(kucoin_spot_module.time, 'sleep', lambda _: None)

    with pytest.raises(ConnectionError, match='rate limited'):
        driver.fetch('BTC-USDT', START_TIMESTAMP)

    assert len(attempts) == 4


def test_bybit_rejects_provider_symbol_error(monkeypatch):
    driver = drivers['Bybit Spot']()
    monkeypatch.setattr(
        driver.session,
        'get',
        lambda *args, **kwargs: FakeResponse({'retMsg': 'symbol invalid', 'result': {'list': []}}),
    )

    with pytest.raises(exceptions.SymbolNotFound, match='symbol invalid'):
        driver.fetch('NOT-REAL', START_TIMESTAMP)


@pytest.mark.parametrize(
    ('error', 'exception_type', 'message'),
    [
        ('EGeneral:Too many requests', requests.exceptions.ConnectionError, 'rate limit'),
        ('EAPI:Rate limit exceeded', requests.exceptions.ConnectionError, 'rate limit'),
        ('EService:Unavailable', requests.exceptions.ConnectionError, 'unavailable'),
        ('EQuery:Unknown asset pair', exceptions.SymbolNotFound, 'Unknown asset pair'),
    ],
)
def test_kraken_spot_maps_errors_by_kind(monkeypatch, error, exception_type, message):
    driver = drivers['Kraken Pro Spot']()
    driver._altname_cache = {'BTC-USD': 'XBTUSD'}
    monkeypatch.setattr(driver.session, 'get', lambda *args, **kwargs: FakeResponse({'error': [error]}))

    with pytest.raises(exception_type, match=message):
        driver.fetch('BTC-USD', START_TIMESTAMP)
    with pytest.raises(exception_type, match=message):
        driver.get_starting_time('BTC-USD')


def test_kraken_spot_rate_limit_is_retryable_for_imports_and_symbol_list(monkeypatch):
    driver = drivers['Kraken Pro Spot']()
    monkeypatch.setattr(
        driver.session, 'get', lambda *args, **kwargs: FakeResponse({'error': ['EGeneral:Too many requests']})
    )

    # The live warm-up retries requests' ConnectionError; imports retry ProviderRateLimitError.
    with pytest.raises(requests.exceptions.ConnectionError):
        driver.get_available_symbols()
    request = HistoricalCandleRequest(
        'BTC-USD', '1m', HistoricalCandleRange(START_TIMESTAMP, START_TIMESTAMP + 60_000)
    )
    with pytest.raises(ProviderRateLimitError):
        driver._fetch_candles(request)


@pytest.mark.parametrize(
    ('payload', 'exception_type'),
    [
        ({'msg': 'temporarily unavailable'}, exceptions.ExchangeInMaintenance),
        ({'data': {}}, None),
    ],
)
def test_apex_handles_empty_or_unavailable_windows(monkeypatch, payload, exception_type):
    driver = drivers['Apex Omni Perpetual']()
    monkeypatch.setattr(requests, 'get', lambda *args, **kwargs: FakeResponse(payload))

    if exception_type is None:
        # Empty recent windows are valid; an unknown symbol still fails the
        # separate initial full-history check.
        assert driver.fetch('BTC-USDT', START_TIMESTAMP) == []
        with pytest.raises(exceptions.InvalidSymbol):
            driver.get_starting_time('NOTREAL-USDT')
        # A narrower window may be empty after a valid full-history response.
        responses = iter([
            {'data': {'BTCUSDT': [{'t': START_TIMESTAMP}]}},
            {'data': {}},
        ])
        monkeypatch.setattr(requests, 'get', lambda *args, **kwargs: FakeResponse(next(responses)))
        assert driver.get_starting_time('BTC-USDT') == START_TIMESTAMP
        assert next(responses, None) is None  # The empty refinement window was requested.
    else:
        with pytest.raises(exception_type):
            driver.fetch('BTC-USDT', START_TIMESTAMP)


def test_futures_driver_page_sizes_match_live_provider_limits():
    assert drivers['Kraken Pro Futures']().count == 2_000
    assert drivers['KuCoin USDT Perpetual']().count == 200


def test_binance_starting_time_is_the_exact_first_minute_candle(monkeypatch):
    # regression: the weekly lookup skipped the listing week and returned a future date for
    # symbols listed within the last seven days, which made their imports fail outright.
    driver = drivers['Binance Perpetual Futures']()
    captured = {}
    listing = 1_775_483_400_000  # 2026-04-06 13:50 UTC

    def request(url, params=None):
        captured.update(params or {})
        return FakeResponse([[listing, '1', '3', '0.5', '2', '4', listing + 59_999]])

    monkeypatch.setattr(driver, '_make_request', request)

    assert driver.get_starting_time('AAPL-USDT') == listing
    assert captured == {'interval': '1m', 'symbol': 'AAPLUSDT', 'startTime': 0, 'limit': 1}

    monkeypatch.setattr(driver, '_make_request', lambda url, params=None: FakeResponse([]))
    assert driver.get_starting_time('AAPL-USDT') is None
    request_range = HistoricalCandleRange(1_700_000_000_000, 1_800_000_000_000)
    assert driver.find_earliest_available_timestamp(
        HistoricalCandleRequest('AAPL-USDT', '1m', request_range)
    ) == request_range.start_timestamp


def test_bybit_starting_time_is_the_first_minute_candle(monkeypatch):
    driver = drivers['Bybit USDT Perpetual']()
    captured = {}
    listing = 1_585_132_560_000

    def request(url, params=None, timeout=None):
        captured.update(params or {})
        return FakeResponse({'retMsg': 'OK', 'result': {'list': [[str(listing), '1', '3', '0.5', '2', '4', '9']]}})

    monkeypatch.setattr(driver.session, 'get', request)

    assert driver.get_starting_time('BTC-USDT') == listing
    assert captured['interval'] == '1' and captured['limit'] == 1 and captured['symbol'] == 'BTCUSDT'

    monkeypatch.setattr(driver.session, 'get', lambda url, params=None, timeout=None: FakeResponse({'retMsg': 'OK', 'result': {'list': []}}))
    assert driver.get_starting_time('BTC-USDT') is None


def test_gate_starting_time_is_the_listing_week_in_milliseconds(monkeypatch):
    # regression: the spot lookup sent the futures `contract` parameter, which Gate rejects with
    # MISSING_REQUIRED_PARAM, and both markets returned seconds, so an early start was never clipped.
    spot_listing, futures_listing = 1_514_764_800, 1_574_035_200  # Gate reports seconds
    captured = {}

    def request(url, params=None):
        captured.update(params or {})
        if url.endswith('/usdt/candlesticks'):
            return FakeResponse([{'t': futures_listing, 'o': '8474', 'c': '6870', 'h': '8495', 'l': '6718.5', 'v': 8204333}])
        if 'currency_pair' not in params:
            return FakeResponse({'label': 'MISSING_REQUIRED_PARAM'}, status_code=400, reason='Bad Request')
        return FakeResponse([[str(spot_listing), '83012553.4', '16091.03', '22276.33', '12786.5', '13588', '5444.7', 'true']])

    monkeypatch.setattr(requests, 'get', request)

    assert drivers['Gate Spot']().get_starting_time('BTC-USDT') == spot_listing * 1000
    assert captured['currency_pair'] == 'BTC_USDT' and captured['interval'] == '1w'

    futures = drivers['Gate USDT Perpetual']()
    assert futures.get_starting_time('BTC-USDT') == futures_listing * 1000
    request_range = HistoricalCandleRange(1_500_000_000_000, 1_800_000_000_000)
    assert futures.find_earliest_available_timestamp(
        HistoricalCandleRequest('BTC-USDT', '1m', request_range)
    ) == futures_listing * 1000


def test_apex_starting_time_narrows_month_week_day_hour_minute(monkeypatch):
    driver = drivers['Apex Omni Perpetual']()
    listing = 1_718_420_640_000  # 2024-06-15 03:04 UTC
    firsts = {'M': 1_717_200_000_000, 'W': 1_717_977_600_000, 'D': 1_718_409_600_000, '60': 1_718_420_400_000, '1': listing}
    calls = []

    def request(url, params=None):
        calls.append(dict(params))
        first = firsts[params['interval']]
        return FakeResponse({'data': {'BTCUSDT': [{'t': first, 'o': '1', 'c': '2', 'h': '3', 'l': '0.5', 'v': '4'}]}})

    monkeypatch.setattr(requests, 'get', request)
    monkeypatch.setattr(driver, 'validate_response', lambda response: None)

    assert driver.get_starting_time('BTC-USDT') == listing
    assert [call['interval'] for call in calls] == ['M', 'W', 'D', '60', '1']
    # Every window after the first starts at the previous step's first candle and stays under 200 rows.
    # The weekly window looks one week back so a week bucket starting in the previous month is seen.
    assert calls[1]['start'] == firsts['M'] // 1000 - 7 * 86400 and calls[1]['end'] == calls[1]['start'] + 35 * 86400
    assert calls[4]['start'] == firsts['60'] // 1000 and calls[4]['end'] == calls[4]['start'] + 3600
    assert all(call['limit'] == 200 for call in calls)

    monkeypatch.setattr(requests, 'get', lambda url, params=None: FakeResponse({'data': {}}))
    with pytest.raises(exceptions.InvalidSymbol):
        driver.get_starting_time('NOPE-USDT')


def test_bitfinex_starting_time_is_the_first_minute_candle(monkeypatch):
    driver = drivers['Bitfinex Spot']()
    driver.all_unique_symbols = {'BTC-USD': 'BTCUSD'}
    captured = {}
    listing = 1_364_774_820_000  # 2013-04-01 00:07 UTC

    def request(url, params=None):
        captured['url'] = url
        captured.update(params or {})
        return FakeResponse([[listing, '1', '2', '3', '0.5', '4']])

    monkeypatch.setattr(driver, '_make_request', request)

    assert driver.get_starting_time('BTC-USD') == listing
    assert captured['url'].endswith('/trade:1m:tBTCUSD/hist') and captured['sort'] == 1 and captured['limit'] == 1

    monkeypatch.setattr(driver, '_make_request', lambda url, params=None: FakeResponse([]))
    with pytest.raises(exceptions.SymbolNotFound):
        driver.get_starting_time('BTC-USD')
    # A symbol the exchange does not list is rejected before any candle request is made.
    with pytest.raises(exceptions.SymbolNotFound):
        driver.get_starting_time('NOPE-USD')


def test_hyperliquid_starting_time_queries_hip3_markets_with_their_dex_prefix(monkeypatch):
    # HIP-3 candles are only served under the dex-prefixed name, e.g. "xyz:XYZ100".
    driver = drivers['Hyperliquid Perpetual']()
    listing = 1_760_000_000_000
    coins = []

    def post(url, json=None, headers=None):
        if json['type'] == 'allPerpMetas':
            return FakeResponse([
                {'universe': [{'name': 'BTC'}]},
                {'universe': [{'name': 'xyz:XYZ100'}]},
            ])
        coins.append(json['req']['coin'])
        if json['req']['coin'] != 'xyz:XYZ100':
            return FakeResponse([])
        return FakeResponse([{'t': listing, 'o': '1', 'c': '2', 'h': '3', 'l': '0.5', 'v': '4'}])

    monkeypatch.setattr(requests, 'post', post)

    assert driver.get_starting_time('XYZ100-USD') == listing
    assert set(coins) == {'xyz:XYZ100'}


def test_hyperliquid_starting_time_refines_day_to_minute_within_retention(monkeypatch):
    driver = drivers['Hyperliquid Perpetual']()
    driver.all_org_symbols = {'HYPE-USD': 'HYPE', 'BTC-USD': 'BTC'}
    day, hour, minute = 1_733_356_800_000, 1_733_400_000_000, 1_733_401_260_000
    calls = []

    def post(url, json=None, headers=None):
        req = json['req']
        calls.append((req['interval'], req['startTime'], req['endTime']))
        first = {'1d': day, '1h': hour, '1m': minute}[req['interval']]
        return FakeResponse([{'t': first, 'o': '1', 'c': '2', 'h': '3', 'l': '0.5', 'v': '4'}])

    monkeypatch.setattr(requests, 'post', post)

    assert driver.get_starting_time('HYPE-USD') == minute
    assert [call[0] for call in calls] == ['1d', '1h', '1m']
    assert calls[0][1] == 0 and calls[1][1:] == (day, day + 86_400_000) and calls[2][1:] == (hour, hour + 3_600_000)

    # Outside hourly retention the day start is kept, which is never later than the first candle.
    def post_old(url, json=None, headers=None):
        return FakeResponse([{'t': day, 'o': '1', 'c': '2', 'h': '3', 'l': '0.5', 'v': '4'}] if json['req']['interval'] == '1d' else [])

    monkeypatch.setattr(requests, 'post', post_old)
    assert driver.get_starting_time('BTC-USD') == day


def test_lighter_starting_time_is_the_first_minute_candle(monkeypatch):
    # regression: Lighter returns the newest `count_back` candles of a window, so the single
    # wide 1m lookup answered "now - 500 minutes" and clipped every import to that.
    driver = drivers['Lighter Perpetual']()
    driver._market_ids = {'BTC-USD': 1}
    day, hour, minute = 1_737_072_000_000, 1_737_100_800_000, 1_737_103_380_000
    now = 1_796_000_000_000
    step = {'1d': 86_400_000, '1h': 3_600_000, '1m': 60_000}
    calls = []

    def get(url, params=None):
        resolution, start, end = params['resolution'], params['start_timestamp'], params['end_timestamp']
        calls.append((resolution, start, end))
        first = max(minute // step[resolution] * step[resolution], -(-start // step[resolution]) * step[resolution])
        candles = list(range(first, end + 1, step[resolution]))[-params['count_back']:]
        return FakeResponse({'code': 200, 'c': [
            {'t': t, 'o': 1, 'h': 3, 'l': 0.5, 'c': 2, 'v': 4} for t in candles
        ]})

    monkeypatch.setattr(requests, 'get', get)
    monkeypatch.setattr('jesse.helpers.now', lambda force_fresh=False: now)

    assert driver.get_starting_time('BTC-USD') == minute
    assert [call[0] for call in calls] == ['1d', '1h', '1m']
    assert calls[1][1:] == (day, day + 86_399_999) and calls[2][1:] == (hour, hour + 3_599_999)

    # A market with no candles at all has no listing time to clip to.
    monkeypatch.setattr(requests, 'get', lambda url, params=None: FakeResponse({'code': 200, 'c': []}))
    assert driver.get_starting_time('BTC-USD') is None
