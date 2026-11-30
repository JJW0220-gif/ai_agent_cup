from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR
from fractions import Fraction
from typing import Mapping

from ai_cup_agent.models import AgentDecision, Order, Portfolio, Position, Quote
from ai_cup_agent.rules import (
    LOT_SIZE,
    cash_after_order,
    portfolio_nav,
    validate_portfolio,
)
from ai_cup_agent.technicals import TechnicalIndicators, atr_adjusted_weights

ZERO = Decimal("0")
RETENTION_RANK = 30
REBALANCE_THRESHOLD = Decimal("0.005")
DAILY_TURNOVER_LIMIT = Decimal("0.20")


def _round_lots(value: Decimal, price: Decimal) -> int:
    shares = (value / price / LOT_SIZE).to_integral_value(rounding=ROUND_FLOOR)
    return int(shares) * LOT_SIZE


def _plan_trades(
    starting_positions: Mapping[str, int],
    target_shares: Mapping[str, int],
    prices: Mapping[str, Decimal],
    nav: Decimal,
    *,
    deviation_threshold: Decimal,
) -> tuple[list[Order], dict[str, int]]:
    current_shares = dict(starting_positions)
    symbols = set(starting_positions) | set(target_shares)
    orders: list[Order] = []

    for side in ("SELL", "BUY"):
        for symbol in sorted(symbols):
            old_shares = starting_positions.get(symbol, 0)
            new_shares = target_shares.get(symbol, 0)
            delta = new_shares - old_shares
            if (side == "SELL" and delta >= 0) or (side == "BUY" and delta <= 0):
                continue
            if (
                symbol in target_shares
                and abs(Decimal(delta) * prices[symbol]) < nav * deviation_threshold
            ):
                continue

            requested_lots = abs(delta) // LOT_SIZE
            traded_shares = requested_lots * LOT_SIZE
            orders.append(Order(symbol=symbol, side=side, lots=requested_lots))
            current_shares[symbol] = (
                old_shares - traded_shares if side == "SELL"
                else old_shares + traded_shares
            )

    return orders, current_shares


def build_decision(
    portfolio: Portfolio,
    quotes: Mapping[str, Quote],
    allowed_symbols: set[str],
    *,
    target_holdings: int = 22,
    target_cash_weight: Decimal = Decimal("0.10"),
    technical_indicators: Mapping[str, TechnicalIndicators] | None = None,
) -> AgentDecision:
    if not 20 <= target_holdings <= 30:
        raise ValueError("target_holdings must be between 20 and 30.")
    if not ZERO <= target_cash_weight <= Decimal("0.25"):
        raise ValueError("target_cash_weight must be between 0 and 25%.")
    if any(quote.price <= ZERO for quote in quotes.values()):
        raise ValueError("All quote prices must be positive.")
    prices = {symbol: quote.price for symbol, quote in quotes.items()}
    nav = portfolio_nav(portfolio, prices)
    if nav <= ZERO:
        raise ValueError("Starting NAV must be positive.")

    candidates = [
        quote for symbol, quote in quotes.items()
        if symbol in allowed_symbols and symbol != "2330"
    ]
    tsmc = quotes.get("2330")
    if tsmc is not None and "2330" in allowed_symbols:
        candidates.append(tsmc)
    if len(candidates) < target_holdings:
        raise ValueError(
            f"Need at least {target_holdings} eligible quotes; received {len(candidates)}."
        )

    ranked = sorted(
        candidates,
        key=lambda quote: (quote.score, quote.symbol),
        reverse=True,
    )
    rank_by_symbol = {
        quote.symbol: rank
        for rank, quote in enumerate(ranked, start=1)
    }
    starting_positions = {position.symbol: position.shares for position in portfolio.positions}
    retained = [
        quote
        for quote in ranked
        if quote.symbol in starting_positions
        and rank_by_symbol[quote.symbol] <= RETENTION_RANK
    ][:target_holdings]
    selected_symbols = {quote.symbol for quote in retained}
    selected = retained + [
        quote
        for quote in ranked
        if quote.symbol not in selected_symbols
    ][:target_holdings - len(retained)]
    if technical_indicators is None:
        target_weights = {
            quote.symbol: (Decimal("1") - target_cash_weight)
            / Decimal(target_holdings)
            for quote in selected
        }
    else:
        target_weights = atr_adjusted_weights(
            [quote.symbol for quote in selected],
            technical_indicators,
            total_weight=Decimal("1") - target_cash_weight,
        )
    target_shares = {
        quote.symbol: _round_lots(nav * target_weights[quote.symbol], quote.price)
        for quote in selected
    }
    if any(shares == 0 for shares in target_shares.values()):
        raise ValueError("NAV is too small to allocate at least one lot to every target holding.")

    turnover_limit = (
        None if not portfolio.positions else nav * DAILY_TURNOVER_LIMIT
    )

    def build_projected(
        limit: Decimal | None,
        threshold: Decimal,
    ) -> tuple[list[Order], Portfolio, list[str]]:
        full_orders, _ = _plan_trades(
            starting_positions,
            target_shares,
            prices,
            nav,
            deviation_threshold=threshold,
        )
        full_turnover = sum(
            (
                Decimal(order.lots * LOT_SIZE) * prices[order.symbol]
                for order in full_orders
            ),
            ZERO,
        )
        maximum_scale = Fraction(1)
        if limit is not None and full_turnover > limit:
            maximum_scale = Fraction(limit) / Fraction(full_turnover)
            scale_candidates = {maximum_scale}
            for order in full_orders:
                max_lots = (
                    order.lots * maximum_scale.numerator
                ) // maximum_scale.denominator
                scale_candidates.update(
                    Fraction(lots, order.lots)
                    for lots in range(max_lots + 1)
                )
        else:
            scale_candidates = {maximum_scale}

        last_result: tuple[list[Order], Portfolio, list[str]] | None = None
        for scale in sorted(scale_candidates, reverse=True):
            planned_orders = [
                Order(
                    symbol=order.symbol,
                    side=order.side,
                    lots=(order.lots * scale.numerator) // scale.denominator,
                )
                for order in full_orders
                if (order.lots * scale.numerator) // scale.denominator > 0
            ]
            resulting_shares = dict(starting_positions)
            cash = portfolio.cash
            for order in planned_orders:
                traded_shares = order.lots * LOT_SIZE
                resulting_shares[order.symbol] = resulting_shares.get(
                    order.symbol, 0
                ) + (traded_shares if order.side == "BUY" else -traded_shares)
                notional = Decimal(traded_shares) * prices[order.symbol]
                cash = cash_after_order(cash, order.side, notional)
            projected_portfolio = Portfolio(
                cash=cash,
                positions=tuple(
                    Position(symbol=symbol, shares=shares)
                    for symbol, shares in sorted(resulting_shares.items())
                    if shares > 0
                ),
            )
            errors = validate_portfolio(
                projected_portfolio, prices, allowed_symbols
            )
            if cash < ZERO:
                errors.append(f"Planned orders would make cash negative ({cash}).")
            last_result = planned_orders, projected_portfolio, errors
            if not errors:
                return last_result

        if last_result is None:
            raise AssertionError("Trade scaling produced no candidate portfolio.")
        return last_result

    orders, projected, errors = build_projected(
        turnover_limit,
        REBALANCE_THRESHOLD,
    )
    turnover_exception = not portfolio.positions
    if errors and turnover_limit is not None:
        orders, projected, errors = build_projected(turnover_limit, ZERO)
    if errors:
        raise ValueError("Projected portfolio failed rule checks:\n- " + "\n- ".join(errors))

    nav_after_costs = portfolio_nav(projected, prices)
    turnover_used = sum(
        (
            Decimal(order.lots * LOT_SIZE) * prices[order.symbol]
            for order in orders
        ),
        ZERO,
    )
    return AgentDecision(
        orders=tuple(orders),
        projected_portfolio=projected,
        nav=nav_after_costs,
        rationale=(
            f"Ranked eligible stocks by supplied model score, retained existing "
            f"holdings through rank {RETENTION_RANK}, and selected {target_holdings} "
            f"target holdings. The projected portfolio contains "
            f"{len(projected.positions)} holdings. Rebalanced toward "
            f"{target_cash_weight:.0%} cash only when "
            f"an existing holding deviated by at least "
            f"{REBALANCE_THRESHOLD:.1%} of NAV. "
            + (
                "Target position sizes were adjusted using 14-session ATR as a "
                "volatility proxy, bounded to +/-25% of equal weight. "
                if technical_indicators is not None
                else "Target position sizes are equal weight. "
            )
            + (
                "The daily turnover cap was waived for initial portfolio "
                "establishment. "
                if turnover_exception
                else f"Orders were proportionally scaled when needed to fit the "
                f"{DAILY_TURNOVER_LIMIT:.0%} gross turnover cap; "
                f"used {turnover_used / nav:.2%} of NAV. "
            )
            + "Validated the projected portfolio against configured position, "
            "cash, universe, and trading constraints."
        ),
    )
