"""The backtest history must not load result columns, which can hold over 100 MB per session."""
import importlib
import time
import uuid

import peewee
import pytest

from jesse.services import transformers

# jesse.models re-exports the model class under the module's name, so load the
# module itself to reach its DB helper functions.
backtest_session_model = importlib.import_module('jesse.models.BacktestSession')
BacktestSession = backtest_session_model.BacktestSession

DAY_MS = 24 * 60 * 60 * 1000
RESULT_COLUMNS = ['chart_data', 'trades', 'equity_curve']


@pytest.fixture
def db():
    database = peewee.SqliteDatabase(':memory:')
    with database.bind_ctx([BacktestSession]):
        database.create_tables([BacktestSession])
        yield database


@pytest.fixture
def selects(db, monkeypatch):
    """The SELECT statements sent to the database."""
    statements = []
    execute_sql = db.execute_sql

    def record(sql, *args, **kwargs):
        if sql.lstrip().upper().startswith('SELECT'):
            statements.append(sql)
        return execute_sql(sql, *args, **kwargs)

    monkeypatch.setattr(db, 'execute_sql', record)
    return statements


@pytest.fixture
def deleted_images(monkeypatch):
    ids = []
    monkeypatch.setattr(backtest_session_model, '_delete_chart_images', ids.append)
    return ids


def _session(days_ago: float = 0, **fields) -> str:
    session_id = str(uuid.uuid4())
    timestamp = int(time.time() * 1000 - days_ago * DAY_MS)
    values = {
        'id': session_id,
        'status': 'finished',
        'metrics': '{"net_profit_percentage": 12.5}',
        'equity_curve': '[1]',
        'trades': '[2]',
        'chart_data': '{"candles_chart": []}',
        'state': '{"form": {"routes": []}}',
        'strategy_codes': '{"Binance-BTC-USDT": "code"}',
        'title': 'My session',
        'description': 'Notes',
        'execution_duration': 1.5,
        'created_at': timestamp,
        'updated_at': timestamp,
        **fields,
    }
    BacktestSession.insert(**values).execute()
    return session_id


def _assert_no_result_columns(statements: list) -> None:
    assert statements
    for sql in statements:
        assert not [column for column in RESULT_COLUMNS if f'"{column}"' in sql]


def test_the_history_list_does_not_load_result_columns(selects):
    _session()

    assert len(backtest_session_model.get_backtest_sessions()) == 1

    _assert_no_result_columns(selects)


def test_a_listed_session_has_everything_the_list_shows(db):
    # A column missing from the query reads as None, so compare with the fully loaded row.
    session_id = _session()

    listed = transformers.get_backtest_session(backtest_session_model.get_backtest_sessions()[0])
    full = transformers.get_backtest_session(BacktestSession.get_by_id(session_id))

    assert listed == full
    assert None not in listed.values()


def test_purging_by_age_deletes_only_old_sessions_without_loading_their_results(selects, deleted_images):
    old = _session(days_ago=31)
    recent = _session(days_ago=29)

    assert backtest_session_model.purge_backtest_sessions(30) == 1

    assert deleted_images == [old]
    assert [str(s.id) for s in BacktestSession.select(BacktestSession.id)] == [recent]
    _assert_no_result_columns(selects)


def test_purging_everything_still_deletes_every_session(db, deleted_images):
    ids = {_session(days_ago=31), _session()}

    # The dashboard sends -1 for "All existing sessions".
    assert backtest_session_model.purge_backtest_sessions(-1) == 2

    assert set(deleted_images) == ids
    assert BacktestSession.select().count() == 0


def test_saving_state_updates_a_session_without_loading_or_losing_its_results(selects):
    session_id = _session()

    backtest_session_model.update_backtest_session_state(session_id, {'form': {'debug_mode': True}})

    _assert_no_result_columns(selects)
    stored = BacktestSession.get_by_id(session_id)
    assert stored.state == '{"form": {"debug_mode": true}}'
    assert stored.chart_data == '{"candles_chart": []}'


def test_saving_state_of_an_unknown_session_creates_a_draft(db):
    session_id = str(uuid.uuid4())

    backtest_session_model.update_backtest_session_state(session_id, {'form': {}})

    assert BacktestSession.get_by_id(session_id).status == 'draft'
