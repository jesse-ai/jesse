import json
from types import SimpleNamespace

import arrow
import numpy as np
import pytest

from jesse import exceptions
import jesse.modes.import_candles_mode as importer
from jesse.modes.import_candles_mode.drivers.interface import CandleExchange
from jesse.services import session_status


class _Expression:
    def __or__(self, other):
        return self


class _Field:
    def __init__(self, state):
        self.state = state

    def __eq__(self, other):
        return _Expression()

    def is_null(self):
        return _Expression()

    def between(self, start, end):
        self.state['range'] = (start, end)
        return _Expression()

    def asc(self):
        return self


def _candle_model(state):
    """Build a state-backed Peewee fake for page counts and backup-range reads."""
    class CountQuery:
        def where(self, *expressions):
            return self

        def count(self):
            start, _ = state['range']
            return state['counts'].get(start, 0)

    class TupleQuery:
        def where(self, *expressions):
            return self

        def order_by(self, *fields):
            return self

        def tuples(self):
            return list(state.get('tuples', []))

    class Candle:
        exchange = _Field(state)
        symbol = _Field(state)
        timeframe = _Field(state)
        timestamp = _Field(state)
        open = _Field(state)
        close = _Field(state)
        high = _Field(state)
        low = _Field(state)
        volume = _Field(state)

        @classmethod
        def select(cls, *fields):
            return TupleQuery() if fields else CountQuery()

    return Candle


class _FakeDriver(CandleExchange):
    """Return deterministic pages whose size exposes pagination and resume errors."""

    def __init__(self, fetches, count=720, starting_time=None):
        super().__init__('Fake Provider', count, 1000, None)
        self.fetches = fetches
        self.starting_time = starting_time

    def fetch(self, symbol, start_timestamp, timeframe='1m'):
        self.fetches.append((symbol, start_timestamp, timeframe))
        return self._rows(symbol, start_timestamp, timeframe)

    def _rows(self, symbol, start_timestamp, timeframe):
        return [
            {
                'id': f'id-{start_timestamp + i * 60_000}',
                'exchange': self.name,
                'symbol': symbol,
                'timeframe': timeframe,
                'timestamp': start_timestamp + i * 60_000,
                'open': float(i + 1),
                'close': float(i + 2),
                'high': float(i + 3),
                'low': float(i),
                'volume': 4.0,
            }
            for i in range(self.count)
        ]

    def get_starting_time(self, symbol):
        return self.starting_time

    def get_available_symbols(self):
        return ['BTC-USDT']


def _configure_import(monkeypatch, state, driver, fixed_now):
    """Isolate an import run from the clock, database, Redis, and real providers."""
    from jesse.services.db import database

    database_events = []
    monkeypatch.setattr(importer, 'Candle', _candle_model(state))
    monkeypatch.setattr(importer, 'historical_provider_names', [driver.name])
    monkeypatch.setattr(
        importer,
        'build_historical_provider_registry',
        lambda provider_ids: SimpleNamespace(get=lambda provider_id: driver),
    )
    monkeypatch.setattr(
        importer.candle_repository,
        'get_candle_timestamp_bounds',
        lambda exchange, symbol, timeframe: state.get('bounds', (None, None)),
    )
    monkeypatch.setattr(
        importer.candle_repository,
        'store_observed_candles',
        lambda exchange, symbol, timeframe, candles: state.setdefault('stored', []).extend(candles),
    )
    monkeypatch.setattr(importer.arrow, 'utcnow', lambda: fixed_now)
    monkeypatch.setattr(importer.jh, 'now_to_timestamp', lambda: fixed_now.int_timestamp * 1000 - 1)
    monkeypatch.setattr(importer.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(importer, 'sync_publish', lambda event, payload: None)
    monkeypatch.setattr(database, 'open_connection', lambda: database_events.append('open'))
    monkeypatch.setattr(database, 'close_connection', lambda: database_events.append('close'))
    return database_events


def test_import_paginates_with_exact_timestamps_and_closes_database(monkeypatch):
    fixed_now = arrow.get('2024-01-02T00:00:00Z')
    start = arrow.get('2024-01-01T00:00:00Z').int_timestamp * 1000
    state = {'range': None, 'counts': {}}
    fetches = []
    progress = []
    driver = _FakeDriver(fetches)
    database_events = _configure_import(monkeypatch, state, driver, fixed_now)

    monkeypatch.setattr(importer, '_store_import_progress', lambda *values: progress.append(values))

    result = importer.run(
        'client-1', driver.name, 'btc-usdt', '2024-01-01', running_via_dashboard=False,
    )

    assert fetches == [
        ('BTC-USDT', start, '1m'),
        ('BTC-USDT', start + 720 * 60_000, '1m'),
    ]
    assert len(state['stored']) == 1440
    assert state['stored'][0].timestamp == start
    assert state['stored'][-1].timestamp == start + 1439 * 60_000
    assert progress and progress[0][0] == 'client-1'
    assert database_events == ['open', 'close']
    assert '1440 observed candles' in result


def test_import_resume_skips_complete_page_without_duplicate_fetch(monkeypatch):
    fixed_now = arrow.get('2024-01-02T00:00:00Z')
    start = arrow.get('2024-01-01T00:00:00Z').int_timestamp * 1000
    state = {
        'range': None,
        'counts': {},
        'bounds': (start, start + 719 * 60_000),
    }
    fetches = []
    driver = _FakeDriver(fetches)
    _configure_import(monkeypatch, state, driver, fixed_now)
    monkeypatch.setattr(importer, '_store_import_progress', lambda *values: None)

    result = importer.run(
        'client-2', driver.name, 'BTC-USDT', '2024-01-01', running_via_dashboard=False,
    )

    assert fetches == [('BTC-USDT', start + 720 * 60_000, '1m')]
    assert len(state['stored']) == 720
    assert state['stored'][0].timestamp == start + 720 * 60_000
    assert '720 observed candles' in result
    assert 'Existing rows were retained' in result


_HOUR = 3_600_000
_DAY = 86_400_000
_WARMUP_START = arrow.get('2024-01-01T00:00:00Z').int_timestamp * 1000


@pytest.fixture
def sqlite_candle_table():
    """The real Candle model on a throwaway in-memory table, unique per series and minute."""
    import peewee
    from jesse.models.Candle import Candle
    from jesse.models.Option import Option

    db = peewee.SqliteDatabase(':memory:')
    with db.bind_ctx([Candle, Option]):
        # Finished imports record the history they checked here.
        db.create_tables([Option])
        db.execute_sql("""
            CREATE TABLE candle (
                id TEXT NOT NULL PRIMARY KEY, timestamp BIGINT NOT NULL, open REAL NOT NULL,
                close REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, volume REAL NOT NULL,
                exchange VARCHAR(255) NOT NULL, symbol VARCHAR(255) NOT NULL, timeframe VARCHAR(255),
                UNIQUE (exchange, symbol, timeframe, timestamp)
            )
        """)
        yield Candle


def _store_minutes(candle_model, exchange, symbol, first_timestamp, last_timestamp, step_minutes=1):
    rows = [
        {
            'id': f'{exchange}-{symbol}-{timestamp}', 'timestamp': timestamp, 'open': 1.0, 'close': 1.0,
            'high': 1.0, 'low': 1.0, 'volume': 1.0, 'exchange': exchange, 'symbol': symbol, 'timeframe': '1m',
        }
        for timestamp in range(first_timestamp, last_timestamp + 1, step_minutes * 60_000)
    ]
    for offset in range(0, len(rows), 3_000):
        candle_model.insert_many(rows[offset:offset + 3_000]).execute()


def _run_against_table(monkeypatch, provider, exchange, symbol, start_date, fixed_now):
    """Run an import with the real bounds query and inserts; only the provider and clock are fake."""
    from jesse.services.db import database

    monkeypatch.setattr(importer, 'historical_provider_names', [exchange])
    monkeypatch.setattr(
        importer, 'build_historical_provider_registry', lambda ids: SimpleNamespace(get=lambda id: provider),
    )
    monkeypatch.setattr(importer, '_store_import_progress', lambda *values: None)
    monkeypatch.setattr(importer.arrow, 'utcnow', lambda: fixed_now)
    monkeypatch.setattr(importer.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(database, 'open_connection', lambda: None)
    monkeypatch.setattr(database, 'close_connection', lambda: None)
    return importer.run('client-table', exchange, symbol, start_date, running_via_dashboard=False)


_EXCHANGE, _SYMBOL = 'Binance Perpetual Futures', 'BTC-USDT'


def _date(value: str) -> int:
    return arrow.get(value).int_timestamp * 1000


def _store_with_holes(candle_model, first: str, last: str, holes: list[tuple[str, str]], step_minutes: int = 1):
    """Store minutes from ``first`` up to ``last`` except in each ``[hole start, hole end)``."""
    cursor = _date(first)
    for hole_start, hole_end in holes:
        if _date(hole_start) > cursor:
            _store_minutes(candle_model, _EXCHANGE, _SYMBOL, cursor, _date(hole_start) - 60_000, step_minutes)
        cursor = _date(hole_end)
    _store_minutes(candle_model, _EXCHANGE, _SYMBOL, cursor, _date(last) - 60_000, step_minutes)


def _follow_the_warmup_messages(monkeypatch, start: str, count: int, timeframe: str, now: str, max_rounds: int = 3):
    """Load a warmup and, while it errors, import from the date its message names, as a user would.

    Returns the messages and the warmup that finally loads.
    """
    from jesse.exceptions import WarmupCandlesNotFound
    from jesse.services import candle_service

    messages = []
    for _ in range(max_rounds + 1):
        try:
            return messages, candle_service._get_observed_warmup_candles_from_db(
                _EXCHANGE, _SYMBOL, _date(start), count, timeframe,
            )
        except WarmupCandlesNotFound as error:
            messages.append(str(error))
            assert error.import_start_date is not None, str(error)
            assert str(error).startswith(
                f'Import candles for {_SYMBOL} on {_EXCHANGE} starting {error.import_start_date}, then run the backtest again.'
            )
            # Status polls show only the start of a long message; the date must be in it.
            assert error.import_start_date in session_status._short_error(SimpleNamespace(exception=str(error)))
            driver = _FakeDriver([])
            driver.name = _EXCHANGE
            _run_against_table(monkeypatch, driver, _EXCHANGE, _SYMBOL, error.import_start_date, arrow.get(now))
    raise AssertionError(f'Still missing after {max_rounds} imports: {messages}')


def _assert_complete_warmup(warmup, start: str, count: int, timeframe_minutes: int):
    first = _date(start) - count * timeframe_minutes * 60_000
    assert len(warmup) == count * timeframe_minutes
    assert (warmup[0, 0], warmup[-1, 0]) == (first, _date(start) - 60_000)
    assert (np.diff(warmup[:, 0]) == 60_000).all()


def test_following_the_message_fills_a_gap_inside_the_window(monkeypatch, sqlite_candle_table):
    # Stored through 2023-12-31 01:59, nothing for 22 hours, then the trading day.
    _store_with_holes(sqlite_candle_table, '2023-12-30', '2024-01-02', [('2023-12-31T02:00', '2024-01-01')])

    messages, warmup = _follow_the_warmup_messages(monkeypatch, '2024-01-01', 10, '1h', '2024-01-02')

    assert len(messages) == 1
    assert 'none are stored from 2023-12-31 02:00 to 2024-01-01 00:00' in messages[0]
    assert 'starting 2023-12-31, then run the backtest again.' in messages[0]
    _assert_complete_warmup(warmup, '2024-01-01', 10, 60)


def test_following_the_message_fills_a_window_that_begins_inside_a_months_long_gap(monkeypatch, sqlite_candle_table):
    # An older import that stopped on 2023-07-10 at 14:19, and a newer one from 2024-01-01.
    _store_with_holes(sqlite_candle_table, '2023-06-01', '2024-01-02', [('2023-07-10T14:20', '2024-01-01')])

    messages, warmup = _follow_the_warmup_messages(monkeypatch, '2024-01-01', 500, '1h', '2024-01-02')

    assert len(messages) == 1
    assert 'none are stored from 2023-11-20 00:00 to 2024-01-01 00:00' in messages[0]
    assert 'starting 2023-11-20, then run the backtest again.' in messages[0]
    _assert_complete_warmup(warmup, '2024-01-01', 500, 60)


@pytest.mark.parametrize('start, count, expected_date', [
    ('2026-11-01', 24, '2026-10-30'),  # the hole begins inside the window
    ('2026-10-18', 60, '2026-10-13'),  # the window begins inside the hole
])
def test_following_the_message_fills_both_btc_holes_of_the_real_database(
        monkeypatch, sqlite_candle_table, start, count, expected_date,
):
    # The two holes Binance Perpetual Futures BTC-USDT has in the development database.
    _store_with_holes(sqlite_candle_table, '2026-10-08', '2026-11-02', [
        ('2026-10-12T21:20', '2026-10-18'),
        ('2026-10-30T16:29', '2026-11-01'),
    ])

    messages, warmup = _follow_the_warmup_messages(monkeypatch, start, count, '1h', '2026-11-03')

    assert len(messages) == 1
    assert f'starting {expected_date}, then run the backtest again.' in messages[0]
    _assert_complete_warmup(warmup, start, count, 60)


@pytest.mark.parametrize('holes, rounds', [
    # Filling the longer of two gaps leaves at most half of the window empty: one round.
    ([('2023-12-29T00:30', '2023-12-30'), ('2023-12-30T00:30', '2023-12-31')], 1),
    # The import fills every gap after the date it starts from, however many there are.
    ([('2023-12-29T00:30', '2023-12-30'), ('2023-12-30T00:30', '2023-12-31'), ('2023-12-31T00:30', '2024-01-01')], 1),
])
def test_following_the_messages_fills_a_window_with_several_gaps(monkeypatch, sqlite_candle_table, holes, rounds):
    # 36 hourly candles may come from 2023-12-29 on: 72 hours, of which 36 must hold rows.
    _store_with_holes(sqlite_candle_table, '2023-12-25', '2024-01-02', holes)

    messages, warmup = _follow_the_warmup_messages(monkeypatch, '2024-01-01', 36, '1h', '2024-01-02')

    assert len(messages) == rounds
    # 36 completed hours before the start; a gap that is left is allowed inside the window.
    assert len(np.unique(warmup[:, 0] // _HOUR)) == 36
    assert warmup[0, 0] >= _date('2023-12-29') and warmup[-1, 0] < _date('2024-01-01')


def test_a_thin_markets_warmup_error_says_importing_wont_help(sqlite_candle_table):
    from jesse.exceptions import WarmupCandlesNotFound
    from jesse.services import candle_service

    # One trade every 15 minutes: a third of the 5-minute candles hold rows, and no gap is an hour.
    _store_with_holes(sqlite_candle_table, '2023-12-30', '2024-01-02', [], step_minutes=15)

    with pytest.raises(WarmupCandlesNotFound) as error:
        candle_service._get_observed_warmup_candles_from_db(_EXCHANGE, _SYMBOL, _date('2024-01-01'), 100, '5m')

    assert error.value.import_start_date is None
    assert str(error.value).startswith(f"Importing won't add the missing warm-up candles for {_SYMBOL} on {_EXCHANGE}.")
    assert 'Only 96 of 100 required completed 5m warmup candles' in str(error.value)
    assert 'The longest gap in that period, from 2023-12-31 00:01 to 2023-12-31 00:15, is shorter than an hour' in str(error.value)


def test_a_thin_markets_warmup_error_is_stored_on_its_backtest_session(monkeypatch, sqlite_candle_table):
    import importlib
    import peewee
    import jesse.helpers as jh
    from jesse.exceptions import WarmupCandlesNotFound
    from jesse.modes import backtest_mode
    from jesse.services import candle_service

    backtest_session = importlib.import_module('jesse.models.BacktestSession').BacktestSession
    _store_with_holes(sqlite_candle_table, '2023-12-30', '2024-01-02', [], step_minutes=15)
    with pytest.raises(WarmupCandlesNotFound) as warmup_error:
        candle_service._get_observed_warmup_candles_from_db(_EXCHANGE, _SYMBOL, _date('2024-01-01'), 100, '5m')
    published = []
    monkeypatch.setattr(backtest_mode, 'sync_publish', lambda event, payload: published.append(event))
    monkeypatch.setattr(backtest_mode.jh, 'should_execute_silently', lambda: False)

    database = peewee.SqliteDatabase(':memory:')
    with database.bind_ctx([backtest_session]):
        database.create_tables([backtest_session])
        now = jh.now_to_timestamp(True)
        session_id = '6d1f0c7e-2a4b-4c55-9e8f-3b2a1c0d9e7f'
        backtest_session.create(id=session_id, status='running', created_at=now, updated_at=now)
        with pytest.raises(WarmupCandlesNotFound):
            backtest_mode._handle_sync_no_candles(
                warmup_error.value, '2024-01-01', _EXCHANGE, client_id=session_id, finish_date='2024-01-02',
            )
        stored = backtest_session.get_by_id(session_id)

    # The session ends with the reason, and no import is offered.
    assert (stored.status, stored.exception) == ('stopped', str(warmup_error.value))
    assert published == []
    assert session_status._short_error(stored).startswith(
        f"Importing won't add the missing warm-up candles for {_SYMBOL} on {_EXCHANGE}."
    )


def test_a_thin_markets_minutes_without_trades_are_not_requested_again(monkeypatch, sqlite_candle_table):
    # One row every 30 minutes: every gap is shorter than an hour.
    exchange, symbol = 'Binance Perpetual Futures', 'BTC-USDT'
    _store_minutes(sqlite_candle_table, exchange, symbol, _WARMUP_START - _DAY, _WARMUP_START + _DAY - 30 * 60_000, step_minutes=30)
    fetches = []
    driver = _FakeDriver(fetches)
    driver.name = exchange

    _run_against_table(monkeypatch, driver, exchange, symbol, '2023-12-31', arrow.get('2024-01-02T00:00:00Z'))

    # Only the minutes after the last stored row, up to now.
    assert [fetched[1] for fetched in fetches] == [_WARMUP_START + _DAY - 29 * 60_000]


def _stored_timestamps(candle_model, exchange, symbol):
    return [row[0] for row in candle_model.select(candle_model.timestamp).where(
        candle_model.exchange == exchange, candle_model.symbol == symbol,
    ).order_by(candle_model.timestamp).tuples()]


@pytest.mark.parametrize('stored_timeframe', ['1m', None])
def test_a_gap_refill_requests_only_the_missing_minutes(monkeypatch, sqlite_candle_table, stored_timeframe):
    # A one-hour hole at 01:00. Rows from older Jesse versions have no timeframe, so the unique
    # index doesn't stop a new 1m row at the same timestamp: only the hole may be written.
    exchange, symbol = 'Binance Perpetual Futures', 'BTC-USDT'
    _store_minutes(sqlite_candle_table, exchange, symbol, _WARMUP_START, _WARMUP_START + _HOUR - 60_000)
    _store_minutes(sqlite_candle_table, exchange, symbol, _WARMUP_START + 2 * _HOUR, _WARMUP_START + _DAY - 60_000)
    sqlite_candle_table.update(timeframe=stored_timeframe).execute()
    fetches = []
    driver = _FakeDriver(fetches)
    driver.name = exchange

    _run_against_table(monkeypatch, driver, exchange, symbol, '2024-01-01', arrow.get('2024-01-02T00:00:00Z'))

    timestamps = _stored_timestamps(sqlite_candle_table, exchange, symbol)
    assert timestamps == list(range(_WARMUP_START, _WARMUP_START + _DAY, 60_000))
    assert [fetched[1] for fetched in fetches] == [_WARMUP_START + _HOUR]


def test_an_interrupted_gap_refill_is_finished_by_the_next_import(monkeypatch, sqlite_candle_table):
    # A 750-minute hole and 720-minute provider pages: the 30-minute piece is requested first, so
    # an interruption leaves a whole page missing, which the next import still finds.
    exchange, symbol = 'Binance Perpetual Futures', 'BTC-USDT'
    _store_minutes(sqlite_candle_table, exchange, symbol, _WARMUP_START, _WARMUP_START + _HOUR - 60_000)
    _store_minutes(sqlite_candle_table, exchange, symbol, _WARMUP_START + _HOUR + 750 * 60_000, _WARMUP_START + _DAY - 60_000)
    fetches = []
    driver = _FakeDriver(fetches)
    driver.name = exchange
    fetch = driver.fetch

    def interrupted_fetch(*args, **kwargs):
        if fetches:
            raise RuntimeError('connection lost')
        return fetch(*args, **kwargs)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(driver, 'fetch', interrupted_fetch)
        with pytest.raises(RuntimeError, match='connection lost'):
            _run_against_table(interrupted, driver, exchange, symbol, '2024-01-01', arrow.get('2024-01-02T00:00:00Z'))
    assert len(_stored_timestamps(sqlite_candle_table, exchange, symbol)) == 1440 - 720

    _run_against_table(monkeypatch, driver, exchange, symbol, '2024-01-01', arrow.get('2024-01-02T00:00:00Z'))

    assert _stored_timestamps(sqlite_candle_table, exchange, symbol) == list(range(_WARMUP_START, _WARMUP_START + _DAY, 60_000))


def _import_fake_market(monkeypatch, start: str, now: str, missing: list[tuple[str, str]] = ()):
    """Import from an exchange that has every minute except ``missing``; returns the fetched starts."""
    fetches = []
    driver = _FakeDriver(fetches)
    driver.name = _EXCHANGE
    rows = driver._rows
    absent = [(_date(gap_start), _date(gap_end)) for gap_start, gap_end in missing]
    driver._rows = lambda *args: [
        row for row in rows(*args)
        if not any(gap_start <= row['timestamp'] < gap_end for gap_start, gap_end in absent)
    ]
    _run_against_table(monkeypatch, driver, _EXCHANGE, _SYMBOL, start, arrow.get(now))
    return [fetched[1] for fetched in fetches]


@pytest.mark.parametrize('session_start', ['2024-01-04T04:12', '2024-01-02T00:20'])
@pytest.mark.parametrize('import_start', ['2024-01-01', '2024-01-02'])
def test_an_import_fills_the_gap_before_a_live_session(monkeypatch, sqlite_candle_table, session_start, import_start):
    # Import through January 1st, then a session that stores candles from its own start.
    _import_fake_market(monkeypatch, '2024-01-01', '2024-01-02')
    _store_minutes(sqlite_candle_table, _EXCHANGE, _SYMBOL, _date(session_start), _date('2024-01-05') - 60_000)

    _import_fake_market(monkeypatch, import_start, '2024-01-06')

    assert _stored_timestamps(sqlite_candle_table, _EXCHANGE, _SYMBOL) == list(
        range(_date('2024-01-01'), _date('2024-01-06'), 60_000)
    )


def test_an_import_from_an_older_date_fills_a_gap_left_before_checks_were_recorded(monkeypatch, sqlite_candle_table):
    _store_with_holes(sqlite_candle_table, '2024-01-01', '2024-01-06', [
        ('2024-01-02T10:00', '2024-01-02T10:05'), ('2024-01-03T19:59', '2024-01-05T04:12'),
    ])

    _import_fake_market(monkeypatch, '2024-01-01', '2024-01-06')

    assert _stored_timestamps(sqlite_candle_table, _EXCHANGE, _SYMBOL) == list(
        range(_date('2024-01-01'), _date('2024-01-06'), 60_000)
    )


def test_a_hole_the_exchange_has_is_requested_by_one_import_only(monkeypatch, sqlite_candle_table):
    outage = ('2024-01-03T02:00', '2024-01-03T04:00')
    _store_with_holes(sqlite_candle_table, '2024-01-01', '2024-01-06', [outage])

    assert _import_fake_market(monkeypatch, '2024-01-01', '2024-01-07', [outage]) == [
        _date('2024-01-06'), _date('2024-01-06T12:00'), _date(outage[0]),
    ]
    assert _import_fake_market(monkeypatch, '2024-01-01', '2024-01-07T12:00', [outage]) == [_date('2024-01-07')]


def test_an_import_of_a_later_period_leaves_older_history_unchecked(monkeypatch, sqlite_candle_table):
    _import_fake_market(monkeypatch, '2024-01-01', '2024-01-02')
    _store_minutes(sqlite_candle_table, _EXCHANGE, _SYMBOL, _date('2024-01-04T04:12'), _date('2024-01-06') - 60_000)
    _import_fake_market(monkeypatch, '2024-01-05', '2024-01-07')
    assert _date('2024-01-03') not in _stored_timestamps(sqlite_candle_table, _EXCHANGE, _SYMBOL)

    _import_fake_market(monkeypatch, '2024-01-01', '2024-01-07T00:01')

    assert _stored_timestamps(sqlite_candle_table, _EXCHANGE, _SYMBOL) == list(
        range(_date('2024-01-01'), _date('2024-01-07T00:01'), 60_000)
    )


def test_a_thin_markets_first_check_requests_a_bounded_number_of_long_gaps(monkeypatch, sqlite_candle_table):
    # One row every two hours, so every gap is long enough to be refilled.
    _store_minutes(
        sqlite_candle_table, _EXCHANGE, _SYMBOL, _date('2024-01-01'), _date('2024-01-11') - 2 * _HOUR, step_minutes=120,
    )
    # The start day's 12 gaps, the 50 longest of the rest, and the time after the last stored row.
    assert len(_import_fake_market(monkeypatch, '2024-01-01', '2024-01-11')) <= 12 + importer.MAX_UNCHECKED_GAPS + 1


def test_an_interrupted_import_does_not_record_its_period_as_checked(monkeypatch, sqlite_candle_table):
    _store_with_holes(sqlite_candle_table, '2024-01-01', '2024-01-06', [('2024-01-03', '2024-01-05')])
    with monkeypatch.context() as interrupted:
        interrupted.setattr(_FakeDriver, 'fetch', lambda *args, **kwargs: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            _import_fake_market(interrupted, '2024-01-01', '2024-01-06')
    assert importer.candle_repository.get_checked_history(_EXCHANGE, _SYMBOL) == []


@pytest.mark.parametrize('delete', [
    lambda repository: repository.delete_candles_from_db(_EXCHANGE, _SYMBOL),
    lambda repository: repository.purge_candles_by_exchanges([_EXCHANGE]),
    lambda repository: repository.copy_candles(_EXCHANGE, _SYMBOL, 'Binance Spot', _SYMBOL, delete_source=True),
])
def test_deleting_a_markets_candles_forgets_only_its_checked_history(monkeypatch, sqlite_candle_table, delete):
    _import_fake_market(monkeypatch, '2024-01-01', '2024-01-02')
    assert importer.candle_repository.get_checked_history(_EXCHANGE, _SYMBOL) == [(_date('2024-01-01'), _date('2024-01-02'))]

    importer.candle_repository.add_checked_history('Bybit Spot', _SYMBOL, 0, 60_000)

    delete(importer.candle_repository)

    assert importer.candle_repository.get_checked_history(_EXCHANGE, _SYMBOL) == []
    assert importer.candle_repository.get_checked_history('Bybit Spot', _SYMBOL) == [(0, 60_000)]


def test_a_stock_import_keeps_the_closures_between_its_sessions(monkeypatch, sqlite_candle_table):
    from jesse.services.historical_data.fmp import FMPStocksProvider, FMP_FOUR_HOUR_URL

    exchange, symbol = 'FMP Stocks', 'SPY-USD'
    # Regular sessions (14:30-20:59 UTC) of Friday 2023-12-29 and Tuesday 2024-01-02.
    for session_start in (_WARMUP_START - 3 * _DAY + 14 * _HOUR + 30 * 60_000, _WARMUP_START + _DAY + 14 * _HOUR + 30 * 60_000):
        _store_minutes(sqlite_candle_table, exchange, symbol, session_start, session_start + 390 * 60_000 - 60_000)
    requests = []

    def provider_response(url, *args):
        requests.append('4h' if url == FMP_FOUR_HOUR_URL else '1m')
        return [{'date': '2024-01-02 09:30:00'}] if url == FMP_FOUR_HOUR_URL else []

    provider = FMPStocksProvider(credential_loader=lambda: '')
    monkeypatch.setattr(provider, '_resolve', lambda *args: SimpleNamespace(timezone='America/New_York', provider_symbol='SPY'))
    monkeypatch.setattr(provider, '_request_json', provider_response)

    result = _run_against_table(monkeypatch, provider, exchange, symbol, '2024-01-02', arrow.get('2024-01-03T00:00:00Z'))

    # Nights, the weekend and the holiday stay as they are: one request after the last stored row.
    assert requests == ['1m']
    assert 'since "2024-01-02" through "2024-01-02"' in result


def test_import_empty_response_raises_stable_error(monkeypatch):
    fixed_now = arrow.get('2024-01-02T00:00:00Z')
    state = {'range': None, 'counts': {}}
    driver = _FakeDriver([])
    _configure_import(monkeypatch, state, driver, fixed_now)
    monkeypatch.setattr(driver, 'fetch', lambda *args, **kwargs: [])

    with pytest.raises(exceptions.CandleNotFoundInExchange, match='No observed candles were returned'):
        importer.run(
            'client-3', driver.name, 'BTC-USDT', '2024-01-01', running_via_dashboard=False,
        )


def test_dashboard_import_checks_cancellation_in_active_path(monkeypatch):
    fixed_now = arrow.get('2024-01-02T00:00:00Z')
    start = arrow.get('2024-01-01T00:00:00Z').int_timestamp * 1000
    state = {'range': None, 'counts': {start: 1440}}
    driver = _FakeDriver([], count=1440)
    _configure_import(monkeypatch, state, driver, fixed_now)
    events = []
    published = []
    monkeypatch.setattr(importer, 'register_custom_exception_handler', lambda: events.append('handler'))
    monkeypatch.setattr(importer.store.app, 'set_session_id', lambda value: events.append(('session', value)))
    monkeypatch.setattr(importer, 'sync_publish', lambda channel, payload: published.append((channel, payload)))
    monkeypatch.setattr(importer, '_store_import_progress', lambda *values: None)
    monkeypatch.setattr(
        importer,
        'store_import_outcome',
        lambda client_id, status, *args: events.append(('outcome', status)),
    )
    monkeypatch.setattr(importer, 'is_process_active', lambda client_id: False)

    with pytest.raises(exceptions.Termination):
        importer.run('client-4', driver.name, 'BTC-USDT', '2024-01-01')

    assert events == [
        ('outcome', 'running'),
        'handler',
        ('session', 'client-4'),
        ('outcome', 'cancelled'),
    ]
    assert published == []


def test_import_progress_is_persisted_and_redis_failures_are_non_fatal(monkeypatch):
    calls = []

    class FakeRedis:
        def set(self, key, value, ex=None):
            calls.append((key, json.loads(value), ex))

    monkeypatch.setattr(importer, 'sync_redis', FakeRedis())
    monkeypatch.setattr(importer, 'ENV_VALUES', {'APP_PORT': '9100'})

    importer._store_import_progress('client-5', 25.0, 12.5, '2024-01-01')

    assert calls == [(
        '9100|candle-import-progress|client-5',
        {'current': 25.0, 'estimated_remaining_seconds': 12.5, 'current_date': '2024-01-01'},
        86400,
    )]

    monkeypatch.setattr(importer.sync_redis, 'set', lambda *args, **kwargs: (_ for _ in ()).throw(OSError('down')))
    importer._store_import_progress('client-5', 50.0, 5.0, '2024-01-02')


def test_import_outcome_round_trips_and_redis_failures_are_non_fatal(monkeypatch):
    values = {}

    class FakeRedis:
        def set(self, key, value, ex=None):
            values[key] = (value, ex)

        def get(self, key):
            stored = values.get(key)
            return stored[0] if stored else None

    monkeypatch.setattr(importer, 'sync_redis', FakeRedis())
    monkeypatch.setattr(importer, 'ENV_VALUES', {'APP_PORT': '9100'})

    importer.store_import_outcome(
        'client-6',
        'failed',
        'RuntimeError: provider unavailable',
        'serialized traceback',
    )

    assert importer.get_import_outcome('client-6') == {
        'status': 'failed',
        'error': 'RuntimeError: provider unavailable',
        'traceback': 'serialized traceback',
    }
    assert values['9100|candle-import-outcome|client-6'][1] == 86400

    monkeypatch.setattr(
        importer.sync_redis,
        'get',
        lambda key: (_ for _ in ()).throw(OSError('down')),
    )
    assert importer.get_import_outcome('client-6') == {}


def test_dashboard_import_failure_persists_typed_terminal_outcome(monkeypatch):
    fixed_now = arrow.get('2024-01-02T00:00:00Z')
    state = {'range': None, 'counts': {}}
    driver = _FakeDriver([])
    _configure_import(monkeypatch, state, driver, fixed_now)
    outcomes = []
    monkeypatch.setattr(driver, 'fetch', lambda *args, **kwargs: [])
    monkeypatch.setattr(importer, 'register_custom_exception_handler', lambda: None)
    monkeypatch.setattr(importer.store.app, 'set_session_id', lambda value: None)
    monkeypatch.setattr(importer, 'is_process_active', lambda client_id: True)
    monkeypatch.setattr(
        importer,
        'store_import_outcome',
        lambda client_id, status, error=None, error_traceback=None: outcomes.append(
            (status, error, error_traceback)
        ),
    )

    with pytest.raises(exceptions.CandleNotFoundInExchange):
        importer.run('client-7', driver.name, 'BTC-USDT', '2024-01-01')

    assert outcomes[0] == ('running', None, None)
    assert outcomes[1][0] == 'failed'
    assert outcomes[1][1].startswith('CandleNotFoundInExchange:')
    assert outcomes[1][1] in outcomes[1][2]


def test_fill_absent_candles_uses_open_before_first_and_close_afterward():
    start = 1_700_000_040_000
    candles = [
        {
            'id': 'present-1', 'exchange': 'Sandbox', 'symbol': 'BTC-USDT', 'timeframe': '1m',
            'timestamp': start + 60_000, 'open': 10.0, 'close': 12.0,
            'high': 13.0, 'low': 9.0, 'volume': 5.0,
        },
        {
            'id': 'present-2', 'exchange': 'Sandbox', 'symbol': 'BTC-USDT', 'timeframe': '1m',
            'timestamp': start + 180_000, 'open': 14.0, 'close': 15.0,
            'high': 16.0, 'low': 13.0, 'volume': 6.0,
        },
    ]

    result = importer._fill_absent_candles(candles, start, start + 240_000)

    assert [c['timestamp'] for c in result] == [start + i * 60_000 for i in range(5)]
    assert (result[0]['open'], result[0]['close'], result[0]['high'], result[0]['low'], result[0]['volume']) == (
        10.0, 10.0, 10.0, 10.0, 0,
    )
    assert result[2]['open'] == result[2]['close'] == result[2]['high'] == result[2]['low'] == 12.0
    assert result[2]['volume'] == 0
    assert result[4]['open'] == result[4]['close'] == result[4]['high'] == result[4]['low'] == 15.0
    assert result[4]['volume'] == 0


def test_fill_absent_candles_rejects_large_synthetic_tail():
    start = 1_700_000_040_000
    candles = [
        {
            'id': 'present-1', 'exchange': 'Sandbox', 'symbol': 'BTC-USDT', 'timeframe': '1m',
            'timestamp': start, 'open': 10.0, 'close': 12.0,
            'high': 13.0, 'low': 9.0, 'volume': 5.0,
        },
        {
            'id': 'present-2', 'exchange': 'Sandbox', 'symbol': 'BTC-USDT', 'timeframe': '1m',
            'timestamp': start + 60_000, 'open': 12.0, 'close': 14.0,
            'high': 15.0, 'low': 11.0, 'volume': 6.0,
        },
    ]

    with pytest.raises(exceptions.CandleNotFoundInExchange, match='incomplete trailing range'):
        importer._fill_absent_candles(candles, start, start + 102 * 60_000)


def test_fill_absent_candles_allows_bounded_synthetic_tail():
    start = 1_700_000_040_000
    candles = [{
        'id': 'present-1', 'exchange': 'Sandbox', 'symbol': 'BTC-USDT', 'timeframe': '1m',
        'timestamp': start, 'open': 10.0, 'close': 12.0,
        'high': 13.0, 'low': 9.0, 'volume': 5.0,
    }]

    result = importer._fill_absent_candles(
        candles, start, start + importer.MAX_MISSING_EDGE_MINUTES * 60_000,
    )

    assert len(result) == importer.MAX_MISSING_EDGE_MINUTES + 1
    assert result[-1]['timestamp'] == start + importer.MAX_MISSING_EDGE_MINUTES * 60_000
    assert result[-1]['open'] == result[-1]['close'] == 12.0
    assert result[-1]['volume'] == 0


def test_backup_exchange_reuses_exact_database_range(monkeypatch):
    start = 1_700_000_040_000
    state = {
        'range': None,
        'counts': {},
        'tuples': [
            (start, 1.0, 2.0, 3.0, 0.5, 4.0),
            (start + 60_000, 2.0, 3.0, 4.0, 1.5, 5.0),
        ],
    }
    backup = _FakeDriver([], count=2)
    monkeypatch.setattr(importer, 'Candle', _candle_model(state))

    result = importer._get_candles_from_backup_exchange(
        'Primary Provider', backup, 'BTC-USDT', start, start + 60_000,
    )

    assert [c['timestamp'] for c in result] == [start, start + 60_000]
    assert all(c['exchange'] == 'Primary Provider' for c in result)
    assert result[0] | {'id': '<generated>'} == {
        'id': '<generated>', 'exchange': 'Primary Provider', 'symbol': 'BTC-USDT',
        'timeframe': '1m', 'timestamp': start, 'open': 1.0, 'close': 2.0,
        'high': 3.0, 'low': 0.5, 'volume': 4.0,
    }


def test_backup_exchange_fetches_and_stores_when_database_range_is_absent(monkeypatch):
    start = arrow.get('2024-01-01T00:00:00Z').int_timestamp * 1000
    state = {'range': None, 'counts': {}, 'tuples': []}
    fetches = []
    backup = _FakeDriver(fetches, count=2)
    monkeypatch.setattr(importer, 'Candle', _candle_model(state))
    monkeypatch.setattr(importer.jh, 'now_to_timestamp', lambda: start + 119_999)
    monkeypatch.setattr(importer.time, 'sleep', lambda seconds: None)

    def store(candles):
        state['tuples'] = [
            (c['timestamp'], c['open'], c['close'], c['high'], c['low'], c['volume'])
            for c in candles
        ]

    monkeypatch.setattr(importer, 'store_candles_list', store)

    result = importer._get_candles_from_backup_exchange(
        'Primary Provider', backup, 'BTC-USDT', start, start + 60_000,
    )

    assert fetches == [('BTC-USDT', start, '1m')]
    assert len(result) == 2
    assert all(c['exchange'] == 'Primary Provider' for c in result)


class _ListedDriver(_FakeDriver):
    """Behave like Binance: a start before the listing returns the first real candles instead."""

    def __init__(self, fetches, listing, count=720, starting_time=None):
        super().__init__(fetches, count=count, starting_time=starting_time)
        self.listing = listing

    def fetch(self, symbol, start_timestamp, timeframe='1m'):
        self.fetches.append((symbol, start_timestamp, timeframe))
        return self._rows(symbol, max(start_timestamp, self.listing), timeframe)


def test_import_with_existing_candles_skips_history_before_the_listing(monkeypatch):
    # regression: an earlier start date on a recently listed symbol paged backward through years
    # of empty history one request at a time, taking minutes to import nothing.
    fixed_now = arrow.get('2024-01-03T00:00:00Z')
    listing = arrow.get('2024-01-01T12:00:00Z').int_timestamp * 1000
    stored_first = listing
    stored_latest = arrow.get('2024-01-02T00:00:00Z').int_timestamp * 1000 - 60_000
    state = {'range': None, 'counts': {}, 'bounds': (stored_first, stored_latest)}
    fetches = []
    driver = _ListedDriver(fetches, listing, starting_time=listing)
    _configure_import(monkeypatch, state, driver, fixed_now)
    monkeypatch.setattr(importer, '_store_import_progress', lambda *values: None)

    result = importer.run('client-listed', driver.name, 'AAPL-USDT', '2022-01-01', running_via_dashboard=False)

    # Only the suffix after the stored data is requested; nothing before the listing is paged.
    assert all(start >= stored_latest + 60_000 for _, start, _ in fetches)
    assert len(fetches) == 2
    assert len(state['stored']) == 1440
    assert 'earliest available candle was "2024-01-01"' in result


def test_prefix_backfill_stops_when_the_exchange_only_has_later_candles(monkeypatch):
    # A driver that cannot report its listing still stops after one empty pre-listing page.
    fixed_now = arrow.get('2024-01-03T00:00:00Z')
    listing = arrow.get('2024-01-01T12:00:00Z').int_timestamp * 1000
    stored_latest = arrow.get('2024-01-03T00:00:00Z').int_timestamp * 1000 - 60_000
    state = {'range': None, 'counts': {}, 'bounds': (listing, stored_latest)}
    fetches = []
    driver = _ListedDriver(fetches, listing, starting_time=None)
    _configure_import(monkeypatch, state, driver, fixed_now)
    monkeypatch.setattr(importer, '_store_import_progress', lambda *values: None)

    result = importer.run('client-prefix', driver.name, 'AAPL-USDT', '2022-01-01', running_via_dashboard=False)

    assert len(fetches) == 1
    assert fetches[0][1] < listing
    assert state.get('stored', []) == []
    assert '0 observed candles' in result
    assert 'Existing rows were retained' in result


def test_legacy_adapter_reports_listing_time_and_propagates_unknown_symbols():
    from jesse.services.historical_data import HistoricalCandleRange, HistoricalCandleRequest
    from jesse.services.historical_data.errors import ProviderSymbolNotFoundError

    start, end = 1_000_000, 5_000_000

    def request():
        return HistoricalCandleRequest('AAPL-USDT', '1m', HistoricalCandleRange(start, end))

    assert _FakeDriver([], starting_time=None).find_earliest_available_timestamp(request()) == start
    assert _FakeDriver([], starting_time=500_000).find_earliest_available_timestamp(request()) == start
    assert _FakeDriver([], starting_time=2_000_000).find_earliest_available_timestamp(request()) == 2_000_000
    assert _FakeDriver([], starting_time=end).find_earliest_available_timestamp(request()) is None

    class UnknownSymbolDriver(_FakeDriver):
        def get_starting_time(self, symbol):
            from jesse import exceptions
            raise exceptions.SymbolNotFound('unknown')

    class FlakyDriver(_FakeDriver):
        def get_starting_time(self, symbol):
            raise RuntimeError('listing endpoint down')

    with pytest.raises(ProviderSymbolNotFoundError):
        UnknownSymbolDriver([]).find_earliest_available_timestamp(request())
    assert FlakyDriver([]).find_earliest_available_timestamp(request()) == start
