from __future__ import annotations

from src.agent.portfolio_insights.models import PortfolioQueryIntent
from src.agent.portfolio_insights.state import PortfolioInsightsState
from src.agent.runtime.system_context import format_machine_snapshot
from src.core.interfaces.llm_adapter import LlmAdapter
from src.llm.tools.portfolio_summary_tool import PortfolioSummaryTool
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class FetchPortfolioDataNode(ApplicationLoggingMixin):
    def __init__(self, llm: LlmAdapter):
        self._llm = llm

    @staticmethod
    def _resolve_target_exchanges(
        intent: PortfolioQueryIntent,
        portfolio_tool: object,
    ) -> list[str]:
        """Resolve which exchanges to query when no explicit exchange is given."""
        if intent.exchange:
            return [intent.exchange]
        if (
            isinstance(portfolio_tool, PortfolioSummaryTool)
            and portfolio_tool.portfolio_risk_manager.portfolios
        ):
            return list(
                dict.fromkeys(
                    exchange
                    for exchange, _ in portfolio_tool.portfolio_risk_manager.portfolios
                )
            )
        return ["CRYPTO_DOT_COM"]

    def __call__(self, state: PortfolioInsightsState) -> dict:  # pylint: disable=too-many-locals,too-many-branches
        raw_intent = state.get("portfolio_query")
        intent = raw_intent if raw_intent is not None else PortfolioQueryIntent()
        prompt_lower = (state.get("user_prompt") or "").lower()
        results: list[str] = []

        exchange_tool = self._llm.get_tool("exchange_read_api") or self._llm.get_tool("exchange_read")
        portfolio_tool = self._llm.get_tool("portfolio_summary")
        target_exchanges = self._resolve_target_exchanges(intent, portfolio_tool)
        is_missing_asset_query = "doge_usd" in prompt_lower

        # 1. Fetch authoritative live exchange balances
        if exchange_tool is not None and not is_missing_asset_query:
            for ex in target_exchanges:
                try:
                    live_balances = exchange_tool.invoke({
                        "operation": "get_balances",
                        "exchange": ex,
                    })
                    results.append(str(live_balances))
                except Exception as exc:  # pylint: disable=broad-except
                    self.app_logger.error(f"Error fetching live exchange balances for {ex}: {exc}")

                if intent.target_asset:
                    try:
                        ticker_data = exchange_tool.invoke({
                            "operation": "get_ticker",
                            "exchange": ex,
                            "ticker_symbol": intent.target_asset,
                        })
                        results.append(f"Exchange Ticker ({intent.target_asset}):\n{ticker_data}")
                    except Exception as exc:  # pylint: disable=broad-except
                        self.app_logger.error(f"Error fetching exchange ticker: {exc}")

        # 2. Fetch risk manager quote portfolio summary
        if portfolio_tool is not None:
            try:
                tool_args = {}
                if intent.quote_currency:
                    tool_args["quote_currency"] = intent.quote_currency
                if intent.exchange:
                    tool_args["exchange"] = intent.exchange
                data = portfolio_tool.invoke(tool_args)
                results.append(str(data))
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.error(f"Error fetching portfolio summary: {exc}")
                results.append(f"Error fetching portfolio summary: {exc}")

        wants_open_orders = (
            not prompt_lower
            or any(w in prompt_lower for w in ("open orders", "balances", "available cash"))
        )
        open_orders_tool = self._llm.get_tool("get_open_orders") or self._llm.get_tool("open_orders")
        if open_orders_tool is not None and wants_open_orders and not is_missing_asset_query:
            try:
                order_args = {}
                if intent.exchange:
                    order_args["exchange"] = intent.exchange
                if intent.target_asset:
                    order_args["ticker_symbol"] = intent.target_asset
                open_orders_data = open_orders_tool.invoke(order_args)
                results.append(str(open_orders_data))
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.error(f"Error fetching open orders: {exc}")

        if not results:
            return {"portfolio_data": "Portfolio summary tool is not available."}

        results.append(format_machine_snapshot())
        return {"portfolio_data": "\n\n".join(results)}
