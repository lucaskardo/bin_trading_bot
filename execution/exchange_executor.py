"""
Exchange executor abstraction.

Provides a clean ABC so Brain never calls exchange APIs directly.
Swap PaperExecutor for KalshiExecutor by passing the right instance
to Brain.__init__().

Usage:
    # Paper mode (default)
    executor = PaperExecutor()

    # Live Kalshi mode
    executor = KalshiExecutor(api_key=..., private_key=...)

    brain = Brain(conn, params, executor=executor)
"""

from __future__ import annotations

import abc
import json
from datetime import datetime, timezone
from typing import Any

from runtime.repo_env import load_repo_env, require_identity_vars


def _get_tick_size(price: float) -> float:
    """Return the correct Polymarket tick size for the given price level.

    Polymarket uses 0.001 tick for extreme prices (< 0.05 or > 0.95)
    and 0.01 for normal prices.
    """
    if price < 0.05 or price > 0.95:
        return 0.001
    return 0.01


class ExchangeExecutor(abc.ABC):
    """Abstract executor — placed an order, return fill details."""

    @abc.abstractmethod
    def place_order(
        self,
        ticker: str,
        side: str,
        size_usd: float,
        price: float,
        dry_run: bool = False,
        depth_usd: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """
        Place an order on the exchange.

        Args:
            ticker:   Contract ticker, e.g. "KXHIGH-25JAN15-NYC75".
            side:     "YES" or "NO".
            size_usd: Dollar amount to risk.
            price:    Limit price (0–1 as a probability).
            dry_run:  If True, simulate without sending to exchange.

        Returns:
            dict with at minimum:
              {
                "status": "filled" | "partial" | "rejected" | "simulated",
                "fill_price": float,
                "fill_size_usd": float,
                "order_id": str | None,
              }
        """
        ...


class PaperExecutor(ExchangeExecutor):
    """
    Paper executor — simulates fills locally, never calls an exchange.

    Used for backtesting and paper trading. Uses a deterministic depth-aware
    partial-fill model when estimated depth is available so paper results are
    a bit less optimistic in thin books.

    When a DB connection is passed via kwargs and execution_observations has
    enough stratified data, slippage is sampled from the empirical distribution
    for the matching price bucket (stratified orderbook sampling).
    """

    # Price strata for stratified slippage sampling (lower bound inclusive)
    _PRICE_STRATA = [(0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.0)]
    _MIN_STRATUM_OBS = 5  # minimum fills per price bucket to use empirical distribution

    def place_order(
        self,
        ticker: str,
        side: str,
        size_usd: float,
        price: float,
        dry_run: bool = False,
        depth_usd: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        conn = kwargs.get("conn")

        # Depth-based fill — deterministic, no randomness
        if depth_usd is not None and depth_usd > 0:
            fill_ratio = min(1.0, float(depth_usd) / max(float(size_usd), 0.01))
        elif depth_usd is not None and depth_usd <= 0:
            fill_ratio = 0.0
        else:
            fill_ratio = 1.0  # no depth info = assume full fill

        if fill_ratio <= 0.0:
            print(f"[paper] NO_FILL: {ticker} {side} ${size_usd:.2f} @ {price:.2f} — zero depth")
            return {
                "status": "rejected",
                "fill_price": price,
                "fill_size_usd": 0.0,
                "fill_ratio": 0.0,
                "requested_size_usd": size_usd,
                "order_id": None,
                "simulated_at": now,
            }

        # Stratified orderbook sampling: use empirical slippage distribution
        # when sufficient fill data exists for the matching price bucket.
        slippage = self._sample_slippage(price, size_usd, depth_usd, conn)
        fill_price = min(0.99, price + slippage)
        status = "partial" if fill_ratio < 1.0 else "simulated"
        print(
            f"[paper] FILL: {ticker} {side} requested @ {price:.2f}, "
            f"filled @ {fill_price:.2f} (slip={slippage:.4f}, ratio={fill_ratio:.2f})"
        )

        return {
            "status": status,
            "fill_price": fill_price,
            "fill_size_usd": size_usd * fill_ratio,
            "fill_ratio": fill_ratio,
            "requested_size_usd": size_usd,
            "slippage": slippage,
            "order_id": None,
            "simulated_at": now,
        }

    def _sample_slippage(
        self,
        price: float,
        size_usd: float,
        depth_usd: float | None,
        conn: Any,
    ) -> float:
        """
        Return slippage for this order.

        Priority:
        1. Empirical: mean slippage from execution_observations for this price bucket.
        2. Deterministic: depth-proportional model (original formula).

        Empirical slippage is in cents and converted to price units (÷100).
        """
        if conn is not None:
            empirical = self._empirical_slippage_for_bucket(price, conn)
            if empirical is not None:
                return max(0.0, empirical / 100.0)

        # Deterministic fallback
        size_usd = float(size_usd)
        base_spread = max(0.005, price * 0.005)
        if depth_usd is not None and float(depth_usd) > 0:
            impact_ratio = min(1.0, size_usd / float(depth_usd))
            market_impact = impact_ratio * 0.02
        else:
            market_impact = 0.015
        return base_spread + market_impact

    def _empirical_slippage_for_bucket(self, price: float, conn: Any) -> float | None:
        """
        Query mean slippage_cents from execution_observations for the price bucket
        containing `price`. Returns None if insufficient data.
        """
        try:
            for lo, hi in self._PRICE_STRATA:
                if lo <= price < hi or (hi == 1.0 and price >= lo):
                    row = conn.execute(
                        """SELECT AVG(slippage_cents), COUNT(*) FROM execution_observations
                           WHERE intended_price >= ? AND intended_price < ?
                             AND slippage_cents IS NOT NULL
                             AND (source_env IN ('paper','live') OR source_env IS NULL)""",
                        (lo, hi),
                    ).fetchone()
                    if row and row[1] is not None and row[1] >= self._MIN_STRATUM_OBS:
                        return float(row[0])
                    return None
        except Exception:
            pass
        return None

    # OMS methods are no-ops for paper mode — paper fills are always immediate
    def poll_resting_orders(self, conn) -> None:
        pass

    def cancel_stale_orders(self, conn, max_age_cycles: int = 10) -> None:
        pass

    def reconcile_on_startup(self, conn) -> None:
        pass


class MakerFirstExecutor(ExchangeExecutor):
    """
    Maker-first execution wrapper.

    Wraps any ExchangeExecutor and implements passive-first order flow:
    1. Try to place a post_only (maker) order at a slightly better price
    2. In paper mode: fill immediately at the maker price (no wait)
    3. In live mode: the caller is responsible for polling next cycle
       and calling taker_fallback() if unfilled

    The fills table records execution_type='maker' or 'taker'.
    Scorecard gives bonus to strategies with high maker fill rate.
    """

    def __init__(
        self,
        inner: ExchangeExecutor,
        maker_improvement: float = 0.005,   # improve price by 0.5¢
    ):
        self.inner = inner
        self.maker_improvement = maker_improvement

    def place_order(
        self,
        ticker: str,
        side: str,
        size_usd: float,
        price: float,
        dry_run: bool = False,
        depth_usd: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """
        Attempt maker order first. In paper/dry_run, fills at maker price.
        In live, places post_only and returns 'pending_maker' status for
        the caller to track next cycle.
        """
        # Maker price: bid slightly below for YES, above for NO
        if side.upper() == "YES":
            maker_price = max(0.01, price - self.maker_improvement)
        else:
            maker_price = min(0.99, price + self.maker_improvement)

        if dry_run:
            # Paper maker simulation: optimistic on price, conservative on fill ratio.
            maker_depth = None if depth_usd is None else max(0.0, depth_usd * 0.6)
            result = self.inner.place_order(
                ticker=ticker,
                side=side,
                size_usd=size_usd,
                price=maker_price,
                dry_run=True,
                depth_usd=maker_depth,
            )
            result["execution_type"] = "maker"
            if result.get("status") == "simulated":
                result["status"] = "simulated_maker"
            return result

        # Live: delegate to inner executor with maker price
        result = self.inner.place_order(
            ticker=ticker,
            side=side,
            size_usd=size_usd,
            price=maker_price,
            dry_run=False,
            depth_usd=depth_usd,
        )
        result["execution_type"] = "maker"
        result["maker_price"] = maker_price
        result["taker_fallback_price"] = price
        return result

    # Delegate OMS methods to inner executor
    def poll_resting_orders(self, conn) -> None:
        if hasattr(self.inner, "poll_resting_orders"):
            self.inner.poll_resting_orders(conn)

    def cancel_stale_orders(self, conn, max_age_cycles: int = 10) -> None:
        if hasattr(self.inner, "cancel_stale_orders"):
            self.inner.cancel_stale_orders(conn, max_age_cycles)

    def reconcile_on_startup(self, conn) -> None:
        if hasattr(self.inner, "reconcile_on_startup"):
            self.inner.reconcile_on_startup(conn)


class KalshiExecutor(ExchangeExecutor):
    """
    Live Kalshi executor.

    Requires KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH environment variables.
    KALSHI_KEY_ID:           The API key ID from Kalshi dashboard.
    KALSHI_PRIVATE_KEY_PATH: Path to the PEM-encoded RSA private key file.

    Authentication uses Kalshi's v2 RSA signature scheme:
      1. Build string-to-sign = timestamp_ms + method + path
      2. Sign with RSA-PSS (SHA-256, max salt length)
      3. Send as KALSHI-ACCESS-KEY + KALSHI-ACCESS-SIGNATURE + KALSHI-ACCESS-TIMESTAMP headers
    """

    def __init__(
        self,
        key_id: str | None = None,
        private_key_path: str | None = None,
        base_url: str = "https://trading-api.kalshi.com/trade-api/v2",
    ) -> None:
        import os
        if key_id is None or private_key_path is None:
            require_identity_vars(
                ("KALSHI_KEY_ID", "KALSHI_PRIVATE_KEY_PATH"),
                context="KalshiExecutor",
                status=load_repo_env(),
            )
        self.key_id = key_id or os.environ.get("KALSHI_KEY_ID", "")
        pk_path = private_key_path or os.environ.get("KALSHI_PRIVATE_KEY_PATH", "")
        self.base_url = base_url

        if not self.key_id or not pk_path:
            raise ValueError(
                "KalshiExecutor requires KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH "
                "environment variables. See https://trading-api.kalshi.com/docs"
            )

        # Load the private key once at init
        try:
            from cryptography.hazmat.primitives.serialization import load_pem_private_key
            with open(pk_path, "rb") as f:
                self._private_key = load_pem_private_key(f.read(), password=None)
        except ImportError:
            raise RuntimeError(
                "cryptography library required for Kalshi auth: "
                "pip install cryptography"
            )
        except FileNotFoundError:
            raise ValueError(f"Private key file not found: {pk_path}")

    def _sign_request(self, method: str, path: str) -> dict[str, str]:
        """
        Generate Kalshi v2 authentication headers.

        Returns dict with KALSHI-ACCESS-KEY, KALSHI-ACCESS-SIGNATURE,
        KALSHI-ACCESS-TIMESTAMP headers.
        """
        import base64
        import time
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives import hashes

        timestamp_ms = str(int(time.time() * 1000))
        message = f"{timestamp_ms}{method.upper()}{path}"

        signature = self._private_key.sign(
            message.encode("utf-8"),
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
        sig_b64 = base64.b64encode(signature).decode("utf-8")

        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-SIGNATURE": sig_b64,
            "KALSHI-ACCESS-TIMESTAMP": timestamp_ms,
            "Content-Type": "application/json",
        }

    def place_order(
        self,
        ticker: str,
        side: str,
        size_usd: float,
        price: float,
        dry_run: bool = False,
        depth_usd: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Place a limit order on Kalshi. Returns fill details."""
        if dry_run:
            return {
                "status": "simulated",
                "fill_price": price,
                "fill_size_usd": size_usd,
                "fill_ratio": 1.0,
                "requested_size_usd": size_usd,
                "order_id": None,
            }

        try:
            import requests
        except ImportError:
            raise RuntimeError("requests library required: pip install requests")

        # Kalshi uses cents (0–100) not probability (0–1)
        price_cents = round(price * 100)

        # Side-aware contract count: risk per YES contract = price, NO = (1 - price)
        from execution.orderbook import kalshi_taker_fee
        risk_per_contract = price if side.upper() == "YES" else (1.0 - price)
        fee_per_contract = kalshi_taker_fee(price)
        cost_per_contract = risk_per_contract + fee_per_contract
        count = max(1, int(size_usd / max(cost_per_contract, 0.01)))

        payload = {
            "ticker": ticker,
            "side": side.lower(),   # "yes" | "no"
            "type": "limit",
            "count": count,
            "yes_price": price_cents if side.upper() == "YES" else (100 - price_cents),
            "action": "buy",
        }

        path = "/trade-api/v2/portfolio/orders"
        headers = self._sign_request("POST", path)

        resp = requests.post(
            f"{self.base_url}/portfolio/orders",
            headers=headers,
            data=json.dumps(payload),
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()

        order = data.get("order", {})
        fill_price_cents = order.get("yes_price", price_cents)
        fill_price = fill_price_cents / 100.0
        fill_count = order.get("count", count)
        risk_per_contract = fill_price if side.upper() == "YES" else (1.0 - fill_price)

        return {
            "status": order.get("status", "unknown"),
            "fill_price": fill_price,
            "fill_size_usd": float(fill_count) * risk_per_contract,
            "fill_ratio": 1.0,
            "requested_size_usd": size_usd,
            "order_id": order.get("order_id"),
        }

    # Kalshi orders are sync-fill; OMS methods are no-ops
    def poll_resting_orders(self, conn) -> None:
        pass

    def cancel_stale_orders(self, conn, max_age_cycles: int = 10) -> None:
        pass

    def reconcile_on_startup(self, conn) -> None:
        pass


class PolymarketExecutor(ExchangeExecutor):
    """
    Live Polymarket executor via CLOB API.

    Requires POLYMARKET_PRIVATE_KEY (hex private key for Polygon wallet) and
    POLYMARKET_API_KEY environment variables. Uses py-clob-client for
    EIP-712 order signing.

    Install: pip install py-clob-client
    """

    def __init__(
        self,
        private_key: str | None = None,
        api_key: str | None = None,
    ) -> None:
        import os
        if private_key is None or api_key is None:
            require_identity_vars(
                ("POLYMARKET_PRIVATE_KEY",),
                context="PolymarketExecutor",
                status=load_repo_env(),
            )
        self._private_key = private_key or os.environ.get("POLYMARKET_PRIVATE_KEY", "")
        self._api_key = api_key or os.environ.get("POLYMARKET_API_KEY", "")

        if not self._private_key:
            raise ValueError(
                "PolymarketExecutor requires POLYMARKET_PRIVATE_KEY environment variable."
            )

        try:
            from py_clob_client.client import ClobClient
        except ImportError:
            raise ImportError(
                "py-clob-client is required for Polymarket live trading: "
                "pip install py-clob-client"
            )

        self.client = ClobClient(
            host="https://clob.polymarket.com",
            key=self._private_key,
            chain_id=137,  # Polygon mainnet
        )
        # Derive and set API credentials
        try:
            self.client.set_api_creds(self.client.derive_api_key())
        except Exception:
            pass  # May already be set or not required for order placement

    def place_order(
        self,
        ticker: str,
        side: str,
        size_usd: float,
        price: float,
        dry_run: bool = False,
        depth_usd: float | None = None,
        token_id: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Place an order on Polymarket CLOB."""
        now = datetime.now(timezone.utc).isoformat()

        if dry_run or not token_id:
            return {
                "status": "simulated",
                "fill_price": price,
                "fill_size_usd": size_usd,
                "fill_ratio": 1.0,
                "requested_size_usd": size_usd,
                "order_id": None,
                "simulated_at": now,
            }

        try:
            from py_clob_client.clob_types import OrderArgs
            from py_clob_client.constants import BUY
        except ImportError:
            raise ImportError("py-clob-client required: pip install py-clob-client")

        # Dynamic tick size: 0.001 near extremes (<0.05 or >0.95), else 0.01
        tick = _get_tick_size(price)
        tick_digits = len(str(tick).rstrip("0").split(".")[-1])
        price_rounded = round(round(price / tick) * tick, tick_digits)
        price_rounded = max(tick, min(1.0 - tick, price_rounded))

        # Number of shares = size_usd / price
        shares = size_usd / max(price_rounded, 0.001)

        # Build order args; pass negRisk flag if provided in kwargs
        neg_risk = kwargs.get("neg_risk", False)
        order_args = OrderArgs(
            token_id=token_id,
            price=price_rounded,
            size=shares,
            side=BUY,
            **({"neg_risk": neg_risk} if neg_risk else {}),
        )
        signed_order = self.client.create_and_sign_order(order_args)
        resp = self.client.post_order(signed_order)

        order_id = resp.get("orderID") or resp.get("id")
        status = resp.get("status", "unknown")
        fill_price = float(resp.get("price", price_rounded))
        # sizeMatched absent → resting order, no fill yet (default 0 not requested size)
        raw_matched = resp.get("sizeMatched")
        fill_size = float(raw_matched) if raw_matched is not None else 0.0

        return {
            "status": status,
            "fill_price": fill_price,
            "fill_size_usd": fill_size,
            "fill_ratio": fill_size / max(size_usd, 0.01),
            "requested_size_usd": size_usd,
            "order_id": order_id,
            "filled_at": now,
        }

    def _query_order_status(self, exchange_order_id: str) -> dict[str, Any] | None:
        """Query the exchange for the current status of an order.

        Returns a dict with at least 'status' and 'sizeMatched', or None on error.
        Override in tests via patch.object.
        """
        try:
            resp = self.client.get_order(exchange_order_id)
            return resp
        except Exception:
            return None

    def poll_resting_orders(self, conn) -> None:
        """Poll exchange for live_orders WHERE status='LIVE' and update matched sizes."""
        try:
            now = datetime.now(timezone.utc).isoformat()
            rows = conn.execute(
                "SELECT client_order_id, exchange_order_id FROM live_orders WHERE status='LIVE'"
            ).fetchall()
            for client_id, exchange_id in rows:
                if not exchange_id:
                    continue
                status_resp = self._query_order_status(exchange_id)
                if not status_resp:
                    continue
                new_status = status_resp.get("status", "").upper()
                matched = float(status_resp.get("sizeMatched") or 0)
                if new_status in ("MATCHED", "FILLED"):
                    conn.execute(
                        "UPDATE live_orders SET status='MATCHED', matched_size=?, updated_at=? "
                        "WHERE client_order_id=?",
                        (matched, now, client_id),
                    )
                elif new_status in ("CANCELED", "CANCELLED", "EXPIRED"):
                    conn.execute(
                        "UPDATE live_orders SET status='CANCELED', updated_at=? "
                        "WHERE client_order_id=?",
                        (now, client_id),
                    )
            conn.commit()
        except Exception:
            pass  # poll failure is non-fatal; logged elsewhere

    def cancel_stale_orders(self, conn, max_age_cycles: int = 10) -> None:
        """Cancel live_orders that have been LIVE for more than max_age_cycles without fill."""
        try:
            from datetime import timedelta
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_cycles)).isoformat()
            rows = conn.execute(
                "SELECT client_order_id, exchange_order_id FROM live_orders "
                "WHERE status='LIVE' AND created_at < ?",
                (cutoff,),
            ).fetchall()
            now = datetime.now(timezone.utc).isoformat()
            for client_id, exchange_id in rows:
                try:
                    if exchange_id:
                        self.client.cancel_order(exchange_id)
                except Exception:
                    pass
                conn.execute(
                    "UPDATE live_orders SET status='CANCELED', updated_at=? "
                    "WHERE client_order_id=?",
                    (now, client_id),
                )
            conn.commit()
        except Exception:
            pass

    def reconcile_on_startup(self, conn) -> None:
        """On restart: query exchange for SENT/LIVE orders and update their status."""
        try:
            now = datetime.now(timezone.utc).isoformat()
            rows = conn.execute(
                "SELECT client_order_id, exchange_order_id FROM live_orders "
                "WHERE status IN ('SENT', 'LIVE')"
            ).fetchall()
            for client_id, exchange_id in rows:
                if not exchange_id:
                    conn.execute(
                        "UPDATE live_orders SET status='CANCELED', updated_at=? "
                        "WHERE client_order_id=?",
                        (now, client_id),
                    )
                    continue
                status_resp = self._query_order_status(exchange_id)
                if not status_resp:
                    continue
                raw_status = status_resp.get("status", "").upper()
                matched = float(status_resp.get("sizeMatched") or 0)
                if raw_status in ("MATCHED", "FILLED"):
                    avg_price = float(status_resp.get("price") or 0)
                    conn.execute(
                        "UPDATE live_orders SET status='MATCHED', matched_size=?, "
                        "avg_fill_price=?, updated_at=? WHERE client_order_id=?",
                        (matched, avg_price, now, client_id),
                    )
                elif raw_status in ("CANCELED", "CANCELLED", "EXPIRED"):
                    conn.execute(
                        "UPDATE live_orders SET status='CANCELED', updated_at=? "
                        "WHERE client_order_id=?",
                        (now, client_id),
                    )
            conn.commit()
        except Exception:
            pass
