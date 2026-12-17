import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from pyqttier.connection import Mqtt5Connection
from pyqttier.transport import MqttTransport, MqttTransportType


def make_connection() -> Mqtt5Connection:
    """Builds a connection with the paho client replaced by a mock (no network)."""
    with patch("pyqttier.connection.MqttClient") as client_cls:
        client_cls.return_value = MagicMock()
        conn = Mqtt5Connection(
            MqttTransport(MqttTransportType.TCP, "localhost", 1883), lwt=False
        )
    return conn


def connack(conn: Mqtt5Connection, session_present: bool) -> None:
    conn._on_connect(
        conn._client, None, SimpleNamespace(session_present=session_present), 0, None
    )


def mock_client(conn: Mqtt5Connection) -> Any:
    return conn._client


def subscribed_topics(conn: Mqtt5Connection) -> list:
    return [c.args[0] for c in mock_client(conn).subscribe.call_args_list]


class TestReconnectResubscribe(unittest.TestCase):
    def test_queued_subscriptions_sent_on_first_connect(self):
        conn = make_connection()
        conn.subscribe("a/b", lambda m: None)
        conn.subscribe("c/d", lambda m: None)
        connack(conn, session_present=False)
        self.assertEqual(sorted(subscribed_topics(conn)), ["a/b", "c/d"])

    def test_all_subscriptions_replayed_when_no_session_present(self):
        conn = make_connection()
        conn.subscribe("a/b", lambda m: None, qos=2)
        connack(conn, session_present=False)
        conn._on_disconnect(conn._client, None, None, 0, None)
        mock_client(conn).subscribe.reset_mock()

        connack(conn, session_present=False)
        self.assertEqual(subscribed_topics(conn), ["a/b"])
        call = mock_client(conn).subscribe.call_args
        self.assertEqual(call.kwargs["options"].QoS, 2)
        sub_id = call.kwargs["properties"].SubscriptionIdentifier
        sub_id = sub_id[0] if isinstance(sub_id, list) else sub_id
        self.assertEqual(sub_id, conn._subscription_ids_by_topic["a/b"])

    def test_replays_subscriptions_made_while_connected_and_while_disconnected(self):
        conn = make_connection()
        connack(conn, session_present=False)
        conn.subscribe("live/topic", lambda m: None)
        conn._on_disconnect(conn._client, None, None, 0, None)
        conn.subscribe("offline/topic", lambda m: None)
        mock_client(conn).subscribe.reset_mock()

        connack(conn, session_present=False)
        self.assertEqual(
            sorted(subscribed_topics(conn)), ["live/topic", "offline/topic"]
        )

    def test_no_replay_when_session_present(self):
        conn = make_connection()
        conn.subscribe("a/b", lambda m: None)
        connack(conn, session_present=False)
        conn._on_disconnect(conn._client, None, None, 0, None)
        mock_client(conn).subscribe.reset_mock()

        connack(conn, session_present=True)
        self.assertEqual(subscribed_topics(conn), [])

    def test_session_present_still_sends_subscriptions_queued_while_disconnected(self):
        conn = make_connection()
        connack(conn, session_present=False)
        conn._on_disconnect(conn._client, None, None, 0, None)
        conn.subscribe("offline/topic", lambda m: None)

        connack(conn, session_present=True)
        self.assertEqual(subscribed_topics(conn), ["offline/topic"])

    def test_unsubscribed_topics_are_not_replayed(self):
        conn = make_connection()
        conn.subscribe("keep", lambda m: None)
        conn.subscribe("drop", lambda m: None)
        connack(conn, session_present=False)
        conn.unsubscribe("drop")
        mock_client(conn).subscribe.reset_mock()

        connack(conn, session_present=False)
        self.assertEqual(subscribed_topics(conn), ["keep"])

    def test_disconnect_marks_connection_down(self):
        conn = make_connection()
        connack(conn, session_present=False)
        self.assertTrue(conn.is_connected())
        conn._on_disconnect(conn._client, None, None, 0, None)
        self.assertFalse(conn.is_connected())


if __name__ == "__main__":
    unittest.main()
