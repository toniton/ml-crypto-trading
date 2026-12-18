import unittest
from unittest.mock import MagicMock, patch

from src.configuration.exchanges_config import ExchangesConfig
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.core.interfaces.subscription_data import SubscriptionVisibility
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.cryptodotcom.cryptodotcom_websocket_builder import CryptoDotComWebSocketBuilder
from src.exchange.clients.cryptodotcom.cryptodotcom_websocket_service import CryptoDotComWebSocketService


class TestCryptoDotComWebSocketService(unittest.TestCase):
    def setUp(self):
        self.config = MagicMock(spec=ExchangesConfig)
        self.config.crypto_dot_com = MagicMock()
        self.config.crypto_dot_com.websocket_endpoint = "wss://stream.crypto.com"

        # Patching ExchangesConfig class in the service module
        patcher = patch('src.exchange.clients.cryptodotcom.cryptodotcom_websocket_service.ExchangesConfig',
                        return_value=self.config)
        self.mock_get_config = patcher.start()
        self.addCleanup(patcher.stop)

        self.service = CryptoDotComWebSocketService()

    def test_get_provider_name(self):
        self.assertEqual(self.service.get_provider_name(), "CRYPTO_DOT_COM")

    def test_get_websocket_url_public(self):
        url = self.service.get_websocket_url(SubscriptionVisibility.PUBLIC)
        self.assertEqual(url, "wss://stream.crypto.commarket")

    def test_get_websocket_url_private(self):
        url = self.service.get_websocket_url(SubscriptionVisibility.PRIVATE)
        self.assertEqual(url, "wss://stream.crypto.comuser")

    def test_create_builder(self):
        builder = self.service.builder()
        self.assertIsInstance(builder, CryptoDotComWebSocketBuilder)

    @patch('src.exchange.clients.cryptodotcom.cryptodotcom_websocket_service.WebSocketApp')
    @patch('threading.Thread')
    def test_ensure_connection_signaling(self, mock_thread, mock_ws_app):
        # Setup - mock the wait to avoid blocking
        with patch('threading.Event.wait', return_value=True):
            self.service.connect(MagicMock())

        # Verify connection event was created
        exchange = self.service.get_provider_name()
        conn_id = f"{exchange}-{SubscriptionVisibility.PUBLIC.value}"
        self.assertIn(conn_id, self.service._connection_events)

        # Simulate on_open to set the event
        self.service._handle_open(exchange, SubscriptionVisibility.PUBLIC)
        self.assertTrue(self.service._connection_events[conn_id].is_set())

    @patch('src.exchange.clients.cryptodotcom.cryptodotcom_websocket_service.WebSocketApp')
    @patch('threading.Thread')
    def test_inject_message_dispatch(self, mock_thread, mock_ws_app):
        with patch('threading.Event.wait', return_value=True):
            callback = MagicMock()
            self.service.connect(callback)

        exchange = self.service.get_provider_name()
        test_data = {"id": 1, "method": "subscribe", "result": {"data": "test"}}

        # Inject message (assuming it's not a heartbeat or auth response)
        self.service.inject_message(exchange, SubscriptionVisibility.PUBLIC, test_data)

        callback.assert_called_once_with(exchange, SubscriptionVisibility.PUBLIC, test_data)

    @patch('src.exchange.clients.cryptodotcom.cryptodotcom_websocket_service.WebSocketApp')
    @patch('threading.Thread')
    def test_inject_message_heartbeat(self, mock_thread, mock_ws_app):
        with patch('threading.Event.wait', return_value=True):
            callback = MagicMock()
            self.service.connect(callback)

        exchange = self.service.get_provider_name()
        heartbeat_data = {"method": "public/heartbeat"}

        with patch.object(self.service, 'get_heartbeat_handler') as mock_handler:
            mock_inst = MagicMock()
            mock_handler.return_value = mock_inst
            mock_inst.is_heartbeat.return_value = True
            mock_inst.get_heartbeat_response.return_value = {"method": "public/respond-heartbeat"}

            # Set up a connection to send heartbeat response
            mock_conn = MagicMock()
            self.service._connections[exchange] = {SubscriptionVisibility.PUBLIC: mock_conn}

            self.service.inject_message(exchange, SubscriptionVisibility.PUBLIC, heartbeat_data)

            # Should NOT call the main callback
            callback.assert_not_called()
            # Should send respond-heartbeat
            mock_conn.send.assert_called_once()

    @patch('src.exchange.clients.cryptodotcom.cryptodotcom_websocket_service.WebSocketApp')
    @patch('threading.Thread')
    def test_subscribe_waits_for_connection(self, mock_thread, mock_ws_app):
        mock_builder = MagicMock(spec=CryptoDotComWebSocketBuilder)
        mock_builder.get_subscription_data.return_value = MagicMock(
            payload={'method': 'subscribe'},
            visibility=SubscriptionVisibility.PUBLIC
        )

        exchange = self.service.get_provider_name()
        conn_id = f"{exchange}-{SubscriptionVisibility.PUBLIC.value}"

        # Setup connection in state
        mock_conn = MagicMock()
        self.service._connections[exchange] = {SubscriptionVisibility.PUBLIC: mock_conn}

        # Mock event and wait
        mock_event = MagicMock()
        self.service._connection_events[conn_id] = mock_event

        # Execute
        self.service.subscribe(mock_builder)

        # Verify it waited and then sent
        mock_event.wait.assert_called_once()
        mock_conn.send.assert_called_once()

    def test_error_callback_on_handle_error(self):
        mock_error_cb = MagicMock()
        self.service.set_error_callback(mock_error_cb)

        self.service._handle_error("CRYPTO_DOT_COM", "CRYPTO_DOT_COM-public", RuntimeError("Network down"))

        mock_error_cb.assert_called_once_with("CRYPTO_DOT_COM", "CRYPTO_DOT_COM-public", "RuntimeError")

    @patch('src.exchange.clients.cryptodotcom.handlers.auths.cryptodotcom_auth_handler.ExchangesConfig')
    def test_unmanaged_service_uses_auth_handler_from_config(self, mock_auth_config_cls):
        cfg = MagicMock()
        cfg.crypto_dot_com.api_key = "config-key"
        cfg.crypto_dot_com.secret_key = "config-secret"
        mock_auth_config_cls.return_value = cfg

        auth_req = self.service.get_auth_request()

        mock_auth_config_cls.assert_called_once()
        self.assertIsNotNone(auth_req)
        self.assertEqual(auth_req["api_key"], "config-key")

    @patch('src.exchange.clients.cryptodotcom.handlers.auths.cryptodotcom_auth_handler.ExchangesConfig')
    def test_credential_manager_empty_db_row_does_not_fall_back_to_config(
            self, mock_auth_config_cls
    ):
        cred_manager = MagicMock(spec=ExchangeCredentialProvider)
        cred_manager.resolve_credentials.return_value = ResolvedExchangeCredentials(
            provider="CRYPTO_DOT_COM",
            api_key=None,
            secret_key=None,
            source="database",
        )
        managed_service = CryptoDotComWebSocketService(credential_manager=cred_manager)

        auth_req = managed_service.get_auth_request()

        mock_auth_config_cls.assert_not_called()
        self.assertIsNone(auth_req)

    @patch('src.exchange.clients.cryptodotcom.handlers.auths.cryptodotcom_auth_handler.ExchangesConfig')
    def test_reload_empty_credentials_suppresses_config_fallback(
            self, mock_auth_config_cls
    ):
        self.service.reload_credentials(
            ResolvedExchangeCredentials(
                provider="CRYPTO_DOT_COM",
                api_key=None,
                secret_key=None,
                source="database",
            )
        )

        auth_req = self.service.get_auth_request()

        mock_auth_config_cls.assert_not_called()
        self.assertIsNone(auth_req)

    @patch('src.exchange.clients.cryptodotcom.handlers.auths.cryptodotcom_auth_handler.ExchangesConfig')
    def test_reload_with_credentials_signs_auth_request_without_config(
            self, mock_auth_config_cls
    ):
        self.service.reload_credentials(
            ResolvedExchangeCredentials(
                provider="CRYPTO_DOT_COM",
                api_key="db-key",
                secret_key="db-secret",
                source="database",
            )
        )

        auth_req = self.service.get_auth_request()

        mock_auth_config_cls.assert_not_called()
        self.assertIsNotNone(auth_req)
        self.assertEqual(auth_req["api_key"], "db-key")
        self.assertIn("sig", auth_req)

    @patch(
        "src.exchange.clients.cryptodotcom.cryptodotcom_websocket_service.WebSocketApp"
    )
    @patch("threading.Thread")
    def test_inject_message_redacts_sensitive_error_fields(
            self, _mock_thread, _mock_ws_app
    ):
        with patch("threading.Event.wait", return_value=True):
            callback = MagicMock()
            self.service.connect(callback)
        error_payload = {
            "id": 2,
            "method": "private/get-account-summary",
            "code": 40101,
            "message": "Authentication failure",
            "original": '{"api_key":"super-secret-key","sig":"super-secret-sig"}',
        }

        with self.assertLogs(self.service.app_logger.name, level="WARNING") as logs:
            self.service.inject_message(
                "CRYPTO_DOT_COM", SubscriptionVisibility.PRIVATE, error_payload
            )

        joined = "\n".join(logs.output)
        self.assertIn("[REDACTED]", joined)
        self.assertNotIn("super-secret-key", joined)
        self.assertNotIn("super-secret-sig", joined)

    @patch(
        "src.exchange.clients.cryptodotcom.handlers.auths."
        "cryptodotcom_auth_handler.ExchangesConfig"
    )
    def test_auth_failure_backoff_and_callback_reset_on_success(
            self, mock_auth_config_cls
    ):
        cfg = MagicMock()
        cfg.crypto_dot_com.api_key = "k"
        cfg.crypto_dot_com.secret_key = "s"
        mock_auth_config_cls.return_value = cfg

        auth_cb = MagicMock()
        self.service.set_auth_result_callback(auth_cb)
        exchange = self.service.get_provider_name()
        conn_id = f"{exchange}-{SubscriptionVisibility.PRIVATE.value}"

        failure_msg = {
            "id": 1,
            "method": "public/auth",
            "code": 40103,
            "message": "Illegal IP",
        }
        self.service.inject_message(exchange, SubscriptionVisibility.PRIVATE, failure_msg)
        self.assertEqual(
            self.service._next_reconnect_delay(conn_id, SubscriptionVisibility.PRIVATE),
            15.0,
        )
        self.service.inject_message(exchange, SubscriptionVisibility.PRIVATE, failure_msg)
        self.assertEqual(
            self.service._next_reconnect_delay(conn_id, SubscriptionVisibility.PRIVATE),
            30.0,
        )
        self.service.inject_message(exchange, SubscriptionVisibility.PRIVATE, failure_msg)
        self.assertEqual(
            self.service._next_reconnect_delay(conn_id, SubscriptionVisibility.PRIVATE),
            60.0,
        )
        auth_cb.assert_called_with(exchange, False, 40103, "Illegal IP")

        # Success resets auth failure backoff
        success_msg = {"id": 1, "method": "public/auth", "code": 0}
        self.service.inject_message(exchange, SubscriptionVisibility.PRIVATE, success_msg)
        auth_cb.assert_called_with(exchange, True, 0, "")
        self.assertEqual(
            self.service._next_reconnect_delay(conn_id, SubscriptionVisibility.PRIVATE),
            2.0,
        )

        # Reload credentials also clears auth failure backoff
        self.service.inject_message(exchange, SubscriptionVisibility.PRIVATE, failure_msg)
        self.service.reload_credentials(
            ResolvedExchangeCredentials(
                provider="CRYPTO_DOT_COM",
                api_key="k2",
                secret_key="s2",
                source="database",
            )
        )
        self.assertEqual(
            self.service._next_reconnect_delay(conn_id, SubscriptionVisibility.PRIVATE),
            2.0,
        )

