import numpy as np
import peewee
import pytest

import jesse.helpers as jh
from jesse import research
from jesse.config import reset_config
from jesse.exceptions import CandleNotFoundInDatabase
from jesse.models.Candle import Candle
from jesse.modes import backtest_mode
from jesse.services import candle_service
from jesse.strategies import Strategy

# A 24/7 market's warmup must come from the time right before the start. Reaching back past a gap
# to older data used to warm the strategy up on months-old prices, and the dense simulator, which
# counts stored 1m rows to tell when a candle is complete, then closed every 1h candle of the run
# at the wrong minute (e.g. xx:40, two candles per hour).

CRYPTO = 'Binance Perpetual Futures'
CLOSING_MARKET = 'Custom Data'
SYMBOL = 'BTC-USDT'
START = jh.date_to_timestamp('2024-01-01')
HOUR = 3_600_000
MINUTE = 60_000

SCHEMA = """
    CREATE TABLE candle (
        id TEXT NOT NULL PRIMARY KEY,
        timestamp BIGINT NOT NULL,
        open REAL NOT NULL,
        close REAL NOT NULL,
        high REAL NOT NULL,
        low REAL NOT NULL,
        volume REAL NOT NULL,
        exchange VARCHAR(255) NOT NULL,
        symbol VARCHAR(255) NOT NULL,
        timeframe VARCHAR(255)
    )
"""


@pytest.fixture
def sqlite_candles():
    """Binds the Candle model to a throwaway in-memory database for the test."""
    db = peewee.SqliteDatabase(':memory:')
    with db.bind_ctx([Candle]):
        db.execute_sql(SCHEMA)
        yield db


def _store(exchange: str, first_timestamp: int, last_timestamp: int, step_minutes: int = 1) -> None:
    rows = [
        {
            'id': jh.generate_unique_id(),
            'timestamp': timestamp,
            'open': 100 + i,
            'close': 101 + i,
            'high': 102 + i,
            'low': 99 + i,
            'volume': 1,
            'exchange': exchange,
            'symbol': SYMBOL,
            'timeframe': '1m',
        }
        for i, timestamp in enumerate(range(first_timestamp, last_timestamp + 1, step_minutes * MINUTE))
    ]
    for batch_start in range(0, len(rows), 3_000):
        Candle.insert_many(rows[batch_start:batch_start + 3_000]).execute()


def _warmup(exchange: str, count: int, timeframe: str = '1h') -> np.ndarray:
    return candle_service._get_observed_warmup_candles_from_db(exchange, SYMBOL, START, count, timeframe)


def test_warmup_never_reaches_back_past_a_gap_to_older_data(sqlite_candles):
    # An older import that stopped at 14:19, then nothing until the trading candles.
    _store(CRYPTO, START - 12 * 86_400_000, START - 11 * 86_400_000 + 14 * HOUR + 19 * MINUTE)
    _store(CRYPTO, START, START + 86_400_000)

    # 10 hourly candles may come from twice that period, from 2023-12-31 on.
    with pytest.raises(CandleNotFoundInDatabase) as error:
        _warmup(CRYPTO, 10)

    message = str(error.value)
    assert message.startswith('Import candles for BTC-USDT on Binance Perpetual Futures starting 2023-12-31,')
    assert 'Only 0 of 10 required completed 1h warmup candles' in message
    # The backtest's import suggestion names the same date.
    assert jh.timestamp_to_date(candle_service.warmup_lookback_start(START, 10, '1h')) == '2023-12-31'


def test_a_partial_oldest_hour_is_not_a_completed_candle(sqlite_candles):
    # Rows from 14:40: the 14:00 hour holds only its last 20 minutes.
    _store(CRYPTO, START - 10 * HOUR + 40 * MINUTE, START - MINUTE)

    with pytest.raises(CandleNotFoundInDatabase, match='Only 9 of 10 required completed 1h warmup candles'):
        _warmup(CRYPTO, 10)

    assert len(_warmup(CRYPTO, 9)) == 9 * 60


def test_missing_minutes_inside_the_window_are_allowed(sqlite_candles):
    # A thin exchange that only has a row every third minute.
    _store(CRYPTO, START - 20 * HOUR, START - 3 * MINUTE, step_minutes=3)

    warmup = _warmup(CRYPTO, 10)

    assert warmup[0, 0] == START - 10 * HOUR
    assert warmup[-1, 0] == START - 3 * MINUTE
    assert len(warmup) == 10 * 20


@pytest.mark.parametrize('timeframe, count', [('1h', 24), ('4h', 12), ('1D', 3)])
def test_complete_data_loads_the_same_warmup_as_before(sqlite_candles, timeframe, count):
    # Markets that close still use the loader the 24/7 path replaced, so it is the reference.
    for exchange in (CRYPTO, CLOSING_MARKET):
        _store(exchange, START - 8 * 86_400_000, START + 86_400_000)

    recent = _warmup(CRYPTO, count, timeframe)
    reference = _warmup(CLOSING_MARKET, count, timeframe)

    assert np.array_equal(recent, reference)
    assert recent[0, 0] == START - count * jh.timeframe_to_one_minutes(timeframe) * MINUTE
    assert recent[-1, 0] == START - MINUTE


def test_a_market_that_closes_still_reaches_past_its_closures(sqlite_candles):
    # Friday's session, then nothing over the weekend before a Monday start.
    friday = jh.date_to_timestamp('2023-12-29')
    for exchange in (CRYPTO, CLOSING_MARKET):
        _store(exchange, friday + 10 * HOUR, friday + 20 * HOUR - MINUTE)

    warmup = _warmup(CLOSING_MARKET, 10)

    assert warmup[0, 0] == friday + 10 * HOUR
    assert len(warmup) == 10 * 60
    with pytest.raises(CandleNotFoundInDatabase):
        _warmup(CRYPTO, 10)


def test_a_corrected_row_reaches_the_next_warmup(sqlite_candles):
    # A correction that keeps every timestamp and the row count, and leaves the sum of closes as it
    # was, must still reach the next backtest, cache or not.
    _store(CRYPTO, START - 20 * HOUR, START - MINUTE)

    def load():
        return candle_service._get_observed_warmup_candles_from_db(CRYPTO, SYMBOL, START, 10, '1h', caching=True)

    before = load()
    Candle.update(high=9_999, volume=200).where(Candle.timestamp == START - MINUTE).execute()
    Candle.update(close=Candle.close + 5).where(Candle.timestamp == START - 2 * MINUTE).execute()
    Candle.update(close=Candle.close - 5).where(Candle.timestamp == START - 3 * MINUTE).execute()
    after = load()

    assert len(after) == len(before) == 10 * 60
    assert (after[-1, 3], after[-1, 5]) == (9_999, 200)
    assert after[-2, 2] == before[-2, 2] + 5
    assert after[-3, 2] == before[-3, 2] - 5


# ---------------------------------------------------------------------------------------------
# The simulators: warmup that doesn't run minute by minute into the trading candles
# ---------------------------------------------------------------------------------------------

_SEEN = []


class _HourlyCandleRecorder(Strategy):
    def before(self) -> None:
        _SEEN.append((int(self.time), len(self.candles), int(self.candles[-1][0]), float(self.candles[-1][5])))

    def should_long(self) -> bool:
        return False

    def should_cancel_entry(self) -> bool:
        return True

    def go_long(self) -> None:
        pass


def _minutes(first_timestamp: int, count: int) -> np.ndarray:
    timestamps = first_timestamp + np.arange(count) * MINUTE
    prices = 100 + np.sin(np.arange(count) / 50)
    # each row's volume is its minute of the hour, so a candle's volume shows which minutes it holds
    volumes = (timestamps % HOUR) / MINUTE
    return np.column_stack([timestamps, prices, prices, prices + 0.1, prices - 0.1, volumes]).astype(float)


def _hourly_runs(warmup: np.ndarray, exchange: str = CRYPTO, fast_mode: bool = False) -> list:
    reset_config()
    for fn in (jh.app_mode, jh.is_live, jh.is_livetrading, jh.is_optimizing, jh.is_paper_trading):
        fn.cache_clear()
    _SEEN.clear()
    key = jh.key(exchange, SYMBOL)
    market = {'exchange': exchange, 'symbol': SYMBOL}
    research.backtest(
        {
            'starting_balance': 10_000, 'fee': 0, 'type': 'futures', 'futures_leverage': 1,
            'futures_leverage_mode': 'cross', 'exchange': exchange, 'warm_up_candles': 10,
        },
        [{**market, 'timeframe': '1h', 'strategy': _HourlyCandleRecorder}],
        [],
        {key: {**market, 'candles': _minutes(START, 24 * 60)}},
        warmup_candles={key: {**market, 'candles': warmup}},
        fast_mode=fast_mode,
    )
    return list(_SEEN)


# One full hour holds minutes 0..59, whose volumes sum to 1770.
FULL_HOUR_VOLUME = sum(range(60))


@pytest.mark.parametrize('fast_mode', [False, True])
def test_complete_warmup_runs_once_per_hour_on_the_hour(fast_mode):
    runs = _hourly_runs(_minutes(START - 10 * HOUR, 10 * 60), fast_mode=fast_mode)

    assert len(runs) == 24
    assert [run[2] for run in runs] == [START + hour * HOUR for hour in range(24)]
    assert [run[1] for run in runs] == list(range(11, 35))
    assert all(run[3] == FULL_HOUR_VOLUME for run in runs)


@pytest.mark.parametrize('fast_mode', [False, True])
def test_warmup_starting_mid_hour_still_closes_candles_on_the_hour(fast_mode):
    # Warmup from 14:40 runs into the trading candles, but its first hour is partial.
    runs = _hourly_runs(_minutes(START - 10 * HOUR + 40 * MINUTE, 9 * 60 + 20), fast_mode=fast_mode)

    assert len(runs) == 24
    assert [run[2] for run in runs] == [START + hour * HOUR for hour in range(24)]
    assert all(run[3] == FULL_HOUR_VOLUME for run in runs)


@pytest.mark.parametrize('fast_mode', [False, True])
def test_warmup_with_a_gap_before_the_trading_candles(fast_mode):
    # The warmup stops at 23:19, 40 minutes before the trading candles begin.
    runs = _hourly_runs(_minutes(START - 10 * HOUR, 10 * 60 - 40), fast_mode=fast_mode)

    # The trading minutes skip none, so the strategy runs on the hour only, as with complete
    # warmup, on candles that hold all of their minutes.
    assert len(runs) == 24
    assert [run[0] for run in runs] == [START + (hour + 1) * HOUR for hour in range(24)]
    assert [run[2] for run in runs] == [START + hour * HOUR for hour in range(24)]
    assert all(run[3] == FULL_HOUR_VOLUME for run in runs)


_FIRST_CALLS = []
_FILLS = []


class _BuysOnAThinHour(Strategy):
    def before(self) -> None:
        _FIRST_CALLS.append((int(self.time), int(self.candles[-1][0]), float(self.candles[-1][5])))

    def should_long(self) -> bool:
        return self.candles[-1][5] < 10

    def should_cancel_entry(self) -> bool:
        return True

    def go_long(self) -> None:
        self.buy = 1, self.price

    def on_open_position(self, order) -> None:
        _FILLS.append((int(self.time), order.price))


def _first_calls_and_fills(warmup: np.ndarray, trading: np.ndarray, fast_mode: bool) -> tuple[list, list]:
    reset_config()
    for fn in (jh.app_mode, jh.is_live, jh.is_livetrading, jh.is_optimizing, jh.is_paper_trading):
        fn.cache_clear()
    _FIRST_CALLS.clear()
    _FILLS.clear()
    key = jh.key(CRYPTO, SYMBOL)
    market = {'exchange': CRYPTO, 'symbol': SYMBOL}
    research.backtest(
        {
            'starting_balance': 10_000, 'fee': 0, 'type': 'futures', 'futures_leverage': 1,
            'futures_leverage_mode': 'cross', 'exchange': CRYPTO, 'warm_up_candles': 10,
        },
        [{**market, 'timeframe': '1h', 'strategy': _BuysOnAThinHour}],
        [],
        {key: {**market, 'candles': trading}},
        warmup_candles={key: {**market, 'candles': warmup}},
        fast_mode=fast_mode,
    )
    return list(_FIRST_CALLS), list(_FILLS)


def _trading_minutes_with_volume_one() -> np.ndarray:
    # Every trading minute has volume 1, so only a candle that is still forming has volume < 10.
    trading = _minutes(START, 24 * 60)
    trading[:, 5] = 1
    return trading


@pytest.mark.parametrize('missing_minutes', [0, 1])
@pytest.mark.parametrize('fast_mode', [False, True])
def test_a_warmup_missing_its_last_minute_never_trades_on_a_forming_candle(fast_mode, missing_minutes):
    calls, fills = _first_calls_and_fills(
        _minutes(START - 10 * HOUR, 10 * 60 - missing_minutes), _trading_minutes_with_volume_one(), fast_mode,
    )

    assert calls[0] == (START + HOUR, START, 60)
    assert len(calls) == 24
    assert fills == []


@pytest.mark.parametrize('fast_mode', [False, True])
def test_later_candles_never_change_earlier_decisions(fast_mode):
    # The same warmup (missing 23:59) and the same morning; only a minute at 12:17 differs.
    warmup = _minutes(START - 10 * HOUR, 10 * 60 - 1)
    complete = _trading_minutes_with_volume_one()
    without_12_17 = np.delete(complete, 12 * 60 + 17, axis=0)

    calls_complete, fills_complete = _first_calls_and_fills(warmup, complete, fast_mode)
    calls_without, fills_without = _first_calls_and_fills(warmup, without_12_17, fast_mode)

    assert calls_without[:12] == calls_complete[:12]
    assert calls_complete[0] == (START + HOUR, START, 60)
    assert fills_complete == fills_without == []


def test_a_market_that_closes_keeps_its_simulator_choice(monkeypatch):
    stored = {}

    class _Storage:
        def __init__(self, rows):
            self.rows = rows

        def __len__(self):
            return len(self.rows)

        def snapshot(self):
            return self.rows, len(self.rows) - 1

    trading = _minutes(START, 60)
    warmup = _minutes(START - 10 * HOUR + 40 * MINUTE, 9 * 60)  # partial first hour, ends early
    stored[jh.key(CRYPTO, SYMBOL, '1m')] = _Storage(warmup)
    stored[jh.key(CLOSING_MARKET, SYMBOL, '1m')] = _Storage(warmup)
    monkeypatch.setattr(backtest_mode.store.candles, 'storage', stored)
    monkeypatch.setitem(backtest_mode.config['app'], 'considering_timeframes', ['1m', '1h'])

    assert backtest_mode._uses_observed_timestamp_replay(
        {'k': {'exchange': CRYPTO, 'symbol': SYMBOL, 'candles': trading}}
    )
    assert not backtest_mode._uses_observed_timestamp_replay(
        {'k': {'exchange': CLOSING_MARKET, 'symbol': SYMBOL, 'candles': trading}}
    )


def test_the_dashboard_is_sent_the_import_date_the_warmup_error_names(monkeypatch):
    from jesse import exceptions

    published = []
    monkeypatch.setattr(backtest_mode, 'sync_publish', lambda event, payload: published.append((event, payload)))
    monkeypatch.setattr(backtest_mode.jh, 'should_execute_silently', lambda: True)
    error = exceptions.WarmupCandlesNotFound(
        f'Import candles for {SYMBOL} on {CRYPTO} starting 2023-12-31, then run the backtest again. Only 2 of '
        f'10 required completed 1h warmup candles were found between 2023-12-31 and 2024-01-01; none are '
        f'stored from 2023-12-31 02:00 to 2024-01-01 00:00, ...',
        '2023-12-31',
    )

    with pytest.raises(exceptions.CandlesNotFound):
        backtest_mode._handle_sync_no_candles(error, '2024-01-01', CRYPTO, finish_date='2024-02-01')

    assert published == [('missing_candles', {
        'message': str(error), 'symbol': SYMBOL, 'exchange': CRYPTO, 'start_date': '2023-12-31',
    })]


def test_the_dashboard_is_not_offered_an_import_that_cannot_help(monkeypatch):
    from jesse import exceptions

    published = []
    monkeypatch.setattr(backtest_mode, 'sync_publish', lambda event, payload: published.append((event, payload)))
    error = exceptions.WarmupCandlesNotFound(
        f"Importing won't add the missing warm-up candles for {SYMBOL} on {CRYPTO}. Only 96 of 100 required "
        f'completed 5m warmup candles were found between 2023-12-31 and 2024-01-01. ...',
    )

    with pytest.raises(exceptions.WarmupCandlesNotFound):
        backtest_mode._handle_sync_no_candles(error, '2024-01-01', CRYPTO)

    assert published == []


def test_the_warmup_error_keeps_its_import_date_across_processes():
    import pickle
    from jesse import exceptions

    error = pickle.loads(pickle.dumps(exceptions.WarmupCandlesNotFound('message', '2023-12-31')))

    assert (str(error), error.import_start_date) == ('message', '2023-12-31')
