from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any
from urllib.parse import urlsplit

try:
    from websockets.sync import client as websocket_client
except ImportError:  # pragma: no cover - optional in local dev sandbox
    websocket_client = None

from app.config import settings
from app.services.deriv.websocket_connection import (
    connect_sync_with_retry,
    send_deriv_websocket_request_sync,
)


class MarketDataService:
    """Public market-data access through Deriv's WebSocket API."""

    PUBLIC_WS_URL = "wss://api.derivws.com/trading/v1/options/ws/public"
    LEGACY_WS_HOSTS = {"ws.derivws.com", "ws.binaryws.com"}

    STEP_SYMBOLS = {
        "step_100": "STPRNG",
        "step_200": "STPRNG2",
        "step_300": "STPRNG3",
        "step_400": "STPRNG4",
        "step_500": "STPRNG5",
    }
    API_STEP_SYMBOLS = {
        "STPRNG": "stpRNG",
        "STPRNG2": "stpRNG2",
        "STPRNG3": "stpRNG3",
        "STPRNG4": "stpRNG4",
        "STPRNG5": "stpRNG5",
    }

    def __init__(self, ws_url: str | None = None) -> None:
        self.ws_url = ws_url or settings.deriv_public_ws_url

    def _connection_url(self) -> str:
        parts = urlsplit(self.ws_url)
        hostname = (parts.hostname or "").lower()
        if (
            hostname in self.LEGACY_WS_HOSTS
            and parts.path == "/websockets/v3"
        ):
            return self.PUBLIC_WS_URL
        return self.ws_url

    def _request_public(self, payload: dict[str, Any]) -> dict[str, Any]:
        if websocket_client is None:
            raise RuntimeError("DERIV_WEBSOCKETS_CLIENT_UNAVAILABLE")

        connection = connect_sync_with_retry(
            websocket_client.connect,
            self._connection_url(),
            open_timeout=10,
            close_timeout=2,
        )
        with connection:
            response = self._request_on_connection(
                connection,
                payload,
                req_id=1,
            )

        return response

    @staticmethod
    def _request_on_connection(
        connection: Any,
        payload: dict[str, Any],
        req_id: int,
    ) -> dict[str, Any]:
        send_deriv_websocket_request_sync(
            connection,
            {**payload, "req_id": req_id},
        )
        response = json.loads(connection.recv(timeout=10))
        if not isinstance(response, dict):
            raise ValueError("DERIV_MARKET_DATA_INVALID_RESPONSE")

        error = response.get("error")
        if isinstance(error, dict):
            code = str(error.get("code") or "UNKNOWN")
            message = str(error.get("message") or "Unknown Deriv API error")
            raise ValueError(f"DERIV_MARKET_DATA_ERROR:{code}:{message}")

        return response

    def get_step_market_data_batch(
        self,
        symbols: list[str],
        tick_count: int = 1000,
        candle_count: int = 60,
        granularity: int = 60,
    ) -> dict[
        str,
        tuple[list[dict[str, Any]], list[dict[str, float | int]]] | Exception,
    ]:
        if websocket_client is None:
            raise RuntimeError("DERIV_WEBSOCKETS_CLIENT_UNAVAILABLE")
        if not 1 <= int(tick_count) <= 5000:
            raise ValueError("DERIV_TICK_HISTORY_COUNT_OUT_OF_RANGE")
        if not 1 <= int(candle_count) <= 5000:
            raise ValueError("DERIV_CANDLE_HISTORY_COUNT_OUT_OF_RANGE")
        if int(granularity) not in {
            60, 120, 180, 300, 600, 900, 1800,
            3600, 7200, 14400, 28800, 86400,
        }:
            raise ValueError("DERIV_CANDLE_GRANULARITY_UNSUPPORTED")

        results: dict[
            str,
            tuple[
                list[dict[str, Any]],
                list[dict[str, float | int]],
            ] | Exception,
        ] = {}
        connection = connect_sync_with_retry(
            websocket_client.connect,
            self._connection_url(),
            open_timeout=10,
            close_timeout=2,
        )
        with connection:
            request_id = 0
            for symbol in symbols:
                try:
                    request_id += 1
                    tick_response = self._request_on_connection(
                        connection,
                        self.build_public_websocket_payload(
                            "ticks_history",
                            self._api_symbol(symbol),
                            count=tick_count,
                            end="latest",
                            style="ticks",
                        ),
                        req_id=request_id,
                    )
                    ticks = self._normalize_tick_history(
                        tick_response,
                        symbol,
                    )

                    request_id += 1
                    candle_response = self._request_on_connection(
                        connection,
                        self.build_public_websocket_payload(
                            "ticks_history",
                            self._api_symbol(symbol),
                            count=candle_count,
                            end="latest",
                            style="candles",
                            granularity=granularity,
                        ),
                        req_id=request_id,
                    )
                    candles = self._normalize_candle_history(
                        candle_response
                    )
                    results[symbol] = (ticks, candles)
                except Exception as exc:
                    results[symbol] = exc

        return results

    @classmethod
    def _api_symbol(cls, symbol: str) -> str:
        value = str(symbol or "").strip()
        lowered = value.lower()
        if lowered in cls.STEP_SYMBOLS:
            internal_symbol = cls.STEP_SYMBOLS[lowered]
            return cls.API_STEP_SYMBOLS[internal_symbol]
        for internal_symbol, api_symbol in cls.API_STEP_SYMBOLS.items():
            if lowered == internal_symbol.lower() or lowered == api_symbol.lower():
                return api_symbol
        return value

    def get_active_symbols(self) -> list[dict[str, Any]]:
        response = self._request_public(
            self.build_public_websocket_payload("active_symbols")
        )
        symbols = response.get("active_symbols")
        if not isinstance(symbols, list):
            raise ValueError("DERIV_ACTIVE_SYMBOLS_MISSING")

        return [
            {
                "symbol": str(
                    item.get("underlying_symbol") or item.get("symbol")
                ),
                "display_name": str(
                    item.get("underlying_symbol_name")
                    or item.get("display_name")
                    or item.get("underlying_symbol")
                    or item.get("symbol")
                ),
            }
            for item in symbols
            if isinstance(item, dict)
            and (item.get("underlying_symbol") or item.get("symbol"))
        ]

    def get_historical_ticks(
        self,
        symbol: str,
        count: int = 5000,
        end: str = "latest",
    ) -> list[dict[str, Any]]:
        if not symbol:
            raise ValueError("DERIV_TICK_HISTORY_SYMBOL_REQUIRED")
        if not 1 <= int(count) <= 5000:
            raise ValueError("DERIV_TICK_HISTORY_COUNT_OUT_OF_RANGE")

        response = self._request_public(
            self.build_public_websocket_payload(
                "ticks_history",
                self._api_symbol(symbol),
                count=count,
                end=end,
                style="ticks",
            )
        )
        return self._normalize_tick_history(response, symbol)

    @staticmethod
    def _normalize_tick_history(
        response: dict[str, Any],
        symbol: str,
    ) -> list[dict[str, Any]]:
        history = response.get("history")
        if not isinstance(history, dict):
            raise ValueError("DERIV_TICK_HISTORY_MISSING")

        prices = history.get("prices")
        times = history.get("times")
        if not isinstance(prices, list) or not isinstance(times, list):
            raise ValueError("DERIV_TICK_HISTORY_INVALID")
        if len(prices) != len(times):
            raise ValueError("DERIV_TICK_HISTORY_LENGTH_MISMATCH")

        ticks: list[dict[str, Any]] = []
        for price, epoch_value in zip(prices, times):
            epoch = int(epoch_value)
            quote = float(price)
            if epoch <= 0 or not math.isfinite(quote) or quote <= 0:
                raise ValueError("DERIV_TICK_HISTORY_INVALID_TICK")
            ticks.append(
                {
                    "symbol": symbol,
                    "quote": quote,
                    "epoch": epoch,
                    "timestamp": dt.datetime.fromtimestamp(
                        epoch,
                        tz=dt.timezone.utc,
                    ).isoformat(),
                }
            )

        return ticks

    def get_historical_candles(
        self,
        symbol: str,
        count: int = 60,
        granularity: int = 60,
        end: str = "latest",
    ) -> list[dict[str, float | int]]:
        if not symbol:
            raise ValueError("DERIV_CANDLE_HISTORY_SYMBOL_REQUIRED")
        if not 1 <= int(count) <= 5000:
            raise ValueError("DERIV_CANDLE_HISTORY_COUNT_OUT_OF_RANGE")
        if int(granularity) not in {
            60, 120, 180, 300, 600, 900, 1800,
            3600, 7200, 14400, 28800, 86400,
        }:
            raise ValueError("DERIV_CANDLE_GRANULARITY_UNSUPPORTED")

        response = self._request_public(
            self.build_public_websocket_payload(
                "ticks_history",
                self._api_symbol(symbol),
                count=count,
                end=end,
                style="candles",
                granularity=granularity,
            )
        )
        return self._normalize_candle_history(response)

    @staticmethod
    def _normalize_candle_history(
        response: dict[str, Any],
    ) -> list[dict[str, float | int]]:
        candles = response.get("candles")
        if not isinstance(candles, list):
            raise ValueError("DERIV_CANDLE_HISTORY_MISSING")

        normalized: list[dict[str, float | int]] = []
        for candle in candles:
            if not isinstance(candle, dict):
                raise ValueError("DERIV_CANDLE_HISTORY_INVALID")
            epoch = int(candle.get("epoch", 0))
            values = {
                name: float(candle.get(name, 0.0))
                for name in ("open", "high", "low", "close")
            }
            if (
                epoch <= 0
                or any(
                    not math.isfinite(value) or value <= 0
                    for value in values.values()
                )
                or values["low"] > values["high"]
            ):
                raise ValueError("DERIV_CANDLE_HISTORY_INVALID_CANDLE")
            normalized.append({"epoch": epoch, **values})

        return normalized

    def subscribe_ticks(self, symbol: str) -> dict[str, Any]:
        if not symbol:
            raise ValueError("DERIV_TICK_SYMBOL_REQUIRED")
        response = self._request_public(
            self.build_public_websocket_payload(
                "ticks",
                self._api_symbol(symbol),
                subscribe=0,
            )
        )
        return self.normalize_tick(response)

    def unsubscribe_ticks(self, symbol: str) -> dict[str, Any]:
        return {"symbol": symbol, "unsubscribed": True}

    def normalize_tick(self, payload: dict[str, Any]) -> dict[str, Any]:
        tick = payload.get("tick") if isinstance(payload, dict) else None
        if not isinstance(tick, dict):
            raise ValueError("DERIV_TICK_RESPONSE_MISSING")

        epoch = int(tick.get("epoch", 0))
        quote = float(tick.get("quote", 0.0))
        if epoch <= 0 or not math.isfinite(quote) or quote <= 0:
            raise ValueError("DERIV_TICK_RESPONSE_INVALID")

        return {
            "symbol": tick.get("symbol", "UNKNOWN"),
            "quote": quote,
            "epoch": epoch,
            "timestamp": dt.datetime.fromtimestamp(
                epoch,
                tz=dt.timezone.utc,
            ).isoformat(),
        }

    def build_public_websocket_payload(
        self,
        action: str,
        symbol: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if action == "active_symbols":
            payload["active_symbols"] = "brief"
        elif action == "ticks_history":
            payload["ticks_history"] = symbol
            payload["count"] = int(kwargs.get("count", 5000))
            payload["end"] = kwargs.get("end", "latest")
            payload["style"] = kwargs.get("style", "ticks")
            if kwargs.get("granularity") is not None:
                payload["granularity"] = int(kwargs["granularity"])
        elif action == "ticks":
            payload["ticks"] = symbol
            if int(kwargs.get("subscribe", 0)):
                payload["subscribe"] = 1
        else:
            raise ValueError(f"UNSUPPORTED_DERIV_MARKET_DATA_ACTION:{action}")
        return payload
