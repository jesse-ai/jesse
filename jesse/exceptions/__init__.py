class EmptyPosition(Exception):
    pass


class OpenPositionError(Exception):
    pass


class OrderNotAllowed(Exception):
    pass


class ConflictingRules(Exception):
    pass


class InvalidStrategy(Exception):
    pass


class CandleNotFoundInDatabase(Exception):
    pass


class WarmupCandlesNotFound(CandleNotFoundInDatabase):
    """Too few warm-up candles are stored right before the start date.

    ``import_start_date`` is the date an import must start from to fill the missing ones, or None
    when importing can't (the gaps are times the exchange had no trades).
    """

    def __init__(self, message: str, import_start_date: str | None = None):
        super().__init__(message)
        self.import_start_date = import_start_date

    def __reduce__(self):
        return type(self), (str(self), self.import_start_date)


class CandleNotFoundInExchange(Exception):
    pass


class SymbolNotFound(Exception):
    pass


class RouteNotFound(Exception):
    def __init__(self, symbol, timeframe):
        message = f"Data route is required but missing: symbol='{symbol}', timeframe='{timeframe}'"
        super().__init__(message)


class InvalidRoutes(Exception):
    pass


class ExchangeInMaintenance(Exception):
    pass


class ExchangeNotResponding(Exception):
    pass


class ExchangeRejectedOrder(Exception):
    pass

class ExchangeRejectedLeverageNumber(Exception):
    pass


class ExchangeOrderNotFound(Exception):
    pass


class HistoryIntegrityError(ValueError):
    pass


class InvalidShape(Exception):
    pass


class InvalidConfig(Exception):
    pass


class InvalidTimeframe(Exception):
    pass


class InvalidSymbol(Exception):
    pass


class NegativeBalance(Exception):
    pass


class InsufficientMargin(Exception):
    pass


class InsufficientBalance(Exception):
    pass


class Termination(Exception):
    pass


class InvalidExchangeApiKeys(Exception):
    pass


class ExchangeError(Exception):
    pass


class NotSupportedError(Exception):
    pass


class CandlesNotFound(Exception):
    pass


class InvalidDateRange(Exception):
    pass
