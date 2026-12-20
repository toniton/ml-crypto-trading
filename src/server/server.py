import threading
from typing import Optional

import uvicorn

from src.agent import AgentGateway
from src.agent.runtime_debug.service import RuntimeDebugService
from src.core.interfaces.database_manager import DatabaseManager
from src.core.interfaces.event_bus import EventBus
from src.core.interfaces.trading_engine_proxy import TradingEngineProxy
from src.exchange.managers.exchange_credential_manager import ExchangeCredentialManager
from src.llm import LlmRuntimeManager
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.metrics.services.metric_service import MetricService
from src.retention.manager import RetentionManager
from src.server.app import ChatApp
from src.vcs.application.service import VCSService


class ApiServer(ApplicationLoggingMixin):
    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            trading_proxy: TradingEngineProxy,
            agent: AgentGateway,
            event_bus: EventBus,
            db_manager: DatabaseManager,
            vcs: VCSService,
            llm_manager: LlmRuntimeManager,
            retention_manager: RetentionManager,
            host: str = "0.0.0.0",
            port: int = 8000,
            runtime_debug_service: Optional[RuntimeDebugService] = None,
            exchange_credential_manager: Optional[ExchangeCredentialManager] = None,
            metric_service: Optional[MetricService] = None,
    ):
        self.host = host
        self.port = port
        self.agent = agent
        self.vcs = vcs
        self.trading_proxy = trading_proxy
        self.retention_manager = retention_manager
        self.app = ChatApp.create(
            trading_proxy=trading_proxy,
            agent=agent,
            event_bus=event_bus,
            db_manager=db_manager,
            vcs=vcs,
            llm_manager=llm_manager,
            retention_manager=retention_manager,
            runtime_debug_service=runtime_debug_service,
            exchange_credential_manager=exchange_credential_manager,
            metric_service=metric_service,
        )
        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            self.app_logger.warning("API Server is already running.")
            return

        config = uvicorn.Config(
            app=self.app,
            host=self.host,
            port=self.port,
            log_level="warning"
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        self.app_logger.info("API Server started at http://%s:%s", self.host, self.port)

    def stop(self) -> None:
        if self._server:
            self._server.should_exit = True
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=3.0)
            self.app_logger.info("API Server stopped.")
