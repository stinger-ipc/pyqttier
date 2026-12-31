import threading
import unittest
from types import SimpleNamespace
from typing import Any, List  # noqa: F401
from unittest.mock import MagicMock, call, patch

from pystingerconniface import Message

from pyqttier.connection import Mqtt5Connection
from pyqttier.mock import MockConnection
from pyqttier.transport import MqttTransport, MqttTransportType

TIMEOUT = 2.0


def make_connection(lwt: Any = False, local_delivery: bool = False) -> Mqtt5Connection:
    """Builds a connection with the paho client replaced by a mock (no network)."""
    with patch("pyqttier.connection.MqttClient") as client_cls:
        client_cls.return_value = MagicMock()
        conn = Mqtt5Connection(
            MqttTransport(MqttTransportType.TCP, "localhost", 1883),
            lwt=lwt,
            local_delivery=local_delivery,
        )
    return conn


def client(conn: Mqtt5Connection) -> Any:
    return conn._client


def connack(conn: Mqtt5Connection, session_present: bool = False) -> None:
    conn._on_connect(
        conn._client, None, SimpleNamespace(session_present=session_present), 0, None
    )


class TestClose(unittest.TestCase):
    def test_close_when_connected_unsubscribes_and_publishes_offline_lwt(self):
        conn = make_connection(lwt=True)
        connack(conn)
        conn.subscribe("a/b", lambda m: None)
        conn.subscribe("c/d", lambda m: None)
        paho = client(conn)
        paho.publish.reset_mock()
        paho.publish.return_value.wait_for_publish.reset_mock()

        conn.close()

        paho.unsubscribe.assert_has_calls([call("a/b"), call("c/d")], any_order=True)
        paho.publish.assert_called_once()
        publish_args, publish_kwargs = paho.publish.call_args
        self.assertEqual(publish_kwargs["topic"], f"client/{conn.client_id}/online")
        self.assertEqual(publish_kwargs["payload"], b'{"online":false}')
        wait_args, wait_kwargs = paho.publish.return_value.wait_for_publish.call_args
        self.assertIn("timeout", wait_kwargs)
        self.assertIsNotNone(wait_kwargs["timeout"])
        paho.disconnect.assert_called_once()
        paho.loop_stop.assert_called_once()
        self.assertIsNone(paho.on_connect)
        self.assertIsNone(paho.on_disconnect)
        self.assertIsNone(paho.on_message)
        self.assertIsNone(paho.on_publish)
        self.assertFalse(conn.is_connected())

    def test_close_when_disconnected_skips_offline_lwt_and_unsubscribe(self):
        conn = make_connection(lwt=True)
        conn.subscribe("a/b", lambda m: None)
        paho = client(conn)

        conn.close()

        paho.publish.assert_not_called()
        paho.unsubscribe.assert_not_called()
        paho.disconnect.assert_called_once()
        paho.loop_stop.assert_called_once()
        self.assertIsNone(paho.on_connect)

    def test_close_clears_callback_and_subscription_state(self):
        conn = make_connection()
        connack(conn)
        conn.add_message_callback(lambda m: None)
        conn.subscribe("a/b", lambda m: None)

        conn.close()

        self.assertEqual(conn._message_callbacks, [])
        self.assertEqual(conn._subscription_callbacks, {})
        self.assertEqual(conn._subscription_ids_by_topic, {})
        self.assertEqual(conn._subscription_registry, {})
        self.assertEqual(list(conn._subscription_matcher.iter_match("a/b")), [])
        self.assertEqual(conn._queued_subscriptions.qsize(), 0)

    def test_close_is_idempotent(self):
        conn = make_connection(lwt=True)
        connack(conn)
        conn.subscribe("a/b", lambda m: None)
        paho = client(conn)
        paho.publish.reset_mock()
        paho.unsubscribe.reset_mock()

        conn.close()
        conn.close()
        conn.close()

        paho.unsubscribe.assert_called_once_with("a/b")
        paho.publish.assert_called_once()
        paho.publish.return_value.wait_for_publish.assert_called_once()
        paho.disconnect.assert_called_once()
        paho.loop_stop.assert_called_once()

    def test_close_fails_queued_publish_futures(self):
        conn = make_connection()
        future = conn.publish(Message(topic="a/b", payload=b"x", qos=1))

        conn.close()

        self.assertTrue(future.done())
        self.assertIsInstance(future.exception(), RuntimeError)

    def test_close_fails_in_flight_publish_futures(self):
        conn = make_connection()
        connack(conn)
        client(conn).publish.return_value.mid = 42
        future = conn.publish(Message(topic="a/b", payload=b"x", qos=1))

        conn.close()

        self.assertTrue(future.done())
        self.assertIsInstance(future.exception(), RuntimeError)

    def test_close_wakes_concurrent_caller_when_first_close_finishes(self):
        conn = make_connection()
        connack(conn)
        paho = client(conn)
        entered = threading.Event()
        release = threading.Event()
        calls = []  # type: List[int]

        def slow_disconnect() -> None:
            calls.append(1)
            entered.set()
            release.wait(TIMEOUT)

        paho.disconnect.side_effect = slow_disconnect
        first = threading.Thread(target=conn.close)
        first.start()
        self.assertTrue(entered.wait(TIMEOUT))

        second_done = threading.Event()

        def second_close() -> None:
            conn.close()
            second_done.set()

        second = threading.Thread(target=second_close)
        second.start()
        self.assertFalse(second_done.wait(0.1))
        release.set()
        first.join(TIMEOUT)
        second.join(TIMEOUT)
        self.assertTrue(second_done.is_set())
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(len(calls), 1)
        paho.loop_stop.assert_called_once()

    def test_close_from_paho_thread_does_not_wait_for_first_closer(self):
        conn = make_connection()
        connack(conn)
        paho = client(conn)
        entered = threading.Event()
        release = threading.Event()

        def slow_disconnect() -> None:
            entered.set()
            release.wait(TIMEOUT)

        paho.disconnect.side_effect = slow_disconnect
        first = threading.Thread(target=conn.close)
        first.start()
        self.assertTrue(entered.wait(TIMEOUT))

        second_done = threading.Event()

        def callback_close() -> None:
            paho._thread = threading.current_thread()
            conn.close()
            second_done.set()

        second = threading.Thread(target=callback_close)
        second.start()
        self.assertTrue(second_done.wait(TIMEOUT))
        release.set()
        first.join(TIMEOUT)
        second.join(TIMEOUT)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())

    def test_destructor_closes_once_as_fallback(self):
        conn = make_connection(lwt=True)
        connack(conn)
        paho = client(conn)
        paho.publish.reset_mock()

        conn.__del__()
        conn.__del__()
        conn.close()

        self.assertTrue(conn._closed)
        paho.publish.assert_called_once()
        paho.disconnect.assert_called_once()
        paho.loop_stop.assert_called_once()


class TestPostCloseBehavior(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = make_connection(lwt=True)
        connack(self.conn)
        self.conn.close()
        self.client: Any = client(self.conn)

    def test_publish_raises(self):
        with self.assertRaises(RuntimeError):
            self.conn.publish(Message(topic="a/b", payload=b"x", qos=1))

    def test_subscribe_raises(self):
        with self.assertRaises(RuntimeError):
            self.conn.subscribe("a/b", lambda m: None)

    def test_add_message_callback_raises(self):
        with self.assertRaises(RuntimeError):
            self.conn.add_message_callback(lambda m: None)

    def test_unsubscribe_remove_and_close_are_noops(self):
        self.client.unsubscribe.reset_mock()
        self.client.disconnect.reset_mock()
        self.client.loop_stop.reset_mock()

        self.conn.unsubscribe("a/b")
        self.conn.remove_message_callback(lambda m: None)
        self.conn.close()

        self.client.unsubscribe.assert_not_called()
        self.client.disconnect.assert_not_called()
        self.client.loop_stop.assert_not_called()

    def test_paho_and_dispatch_callbacks_do_nothing_after_close(self):
        received: List[Message] = []
        self.conn._message_callbacks.append(lambda m: received.append(m))
        self.client.subscribe.reset_mock()
        self.client.publish.reset_mock()

        self.conn._on_message(self.client, None, MagicMock())
        self.conn._dispatch(Message(topic="a/b", payload=b"x", qos=0))
        connack(self.conn)
        self.conn._on_disconnect(self.client, None, None, 0, None)
        self.conn.on_publish_complete(self.client, None, 1)

        self.assertEqual(received, [])
        self.client.subscribe.assert_not_called()
        self.client.publish.assert_not_called()
        self.assertFalse(self.conn.is_connected())

    def test_subscription_callback_runs_no_more_after_close(self):
        received: List[Message] = []
        conn = make_connection()
        connack(conn)
        sub_id = conn.subscribe("a/b", received.append)
        conn.close()

        conn._dispatch(
            Message(topic="a/b", payload=b"x", qos=0, subscription_ids=[sub_id])
        )

        self.assertEqual(received, [])


class TestRemoveMessageCallback(unittest.TestCase):
    def test_removes_all_equal_callbacks_only(self):
        conn = make_connection()
        removed = []  # type: List[Message]
        kept = []  # type: List[Message]
        conn.add_message_callback(removed.append)
        conn.add_message_callback(kept.append)
        conn.add_message_callback(removed.append)

        conn.remove_message_callback(removed.append)
        conn._dispatch(Message(topic="a/b", payload=b"x", qos=0))

        self.assertEqual(removed, [])
        self.assertEqual(len(kept), 1)

    def test_remove_unknown_callback_is_noop(self):
        conn = make_connection()
        kept = []  # type: List[Message]
        conn.add_message_callback(kept.append)

        conn.remove_message_callback(lambda m: None)
        conn._dispatch(Message(topic="a/b", payload=b"x", qos=0))

        self.assertEqual(len(kept), 1)

    def test_callback_can_remove_itself_during_dispatch(self):
        conn = make_connection()
        calls = []  # type: List[str]

        def first(msg: Message) -> None:
            calls.append("first")
            conn.remove_message_callback(first)

        def second(msg: Message) -> None:
            calls.append("second")

        conn.add_message_callback(first)
        conn.add_message_callback(second)

        conn._dispatch(Message(topic="a/b", payload=b"x", qos=0))
        conn._dispatch(Message(topic="a/b", payload=b"x", qos=0))

        self.assertEqual(calls, ["first", "second", "second"])


class TestLocalDeliveryClose(unittest.TestCase):
    def test_close_stops_local_dispatch_thread(self):
        conn = make_connection(local_delivery=True)
        got = threading.Event()
        conn.subscribe("a/b", lambda m: got.set())
        conn.publish(Message(topic="a/b", payload=b"x", qos=1))
        self.assertTrue(got.wait(TIMEOUT))
        thread = conn._local_thread
        self.assertIsNotNone(thread)

        conn.close()

        assert thread is not None
        self.assertFalse(thread.is_alive())
        with self.assertRaises(RuntimeError):
            conn.publish(Message(topic="a/b", payload=b"x", qos=1))

    def test_close_from_local_dispatch_callback_does_not_deadlock(self):
        conn = make_connection(local_delivery=True)
        closed = threading.Event()

        def callback(msg: Message) -> None:
            conn.close()
            closed.set()

        conn.subscribe("a/b", callback)
        conn.publish(Message(topic="a/b", payload=b"x", qos=1))

        self.assertTrue(closed.wait(TIMEOUT))
        thread = conn._local_thread
        assert thread is not None
        thread.join(TIMEOUT)
        self.assertFalse(thread.is_alive())
        self.assertTrue(conn._closed)


class TestMockConnectionLifecycle(unittest.TestCase):
    def test_close_clears_state_and_is_idempotent(self):
        conn = MockConnection()
        conn.subscribe("a/b", lambda m: None)
        conn.add_message_callback(lambda m: None)

        conn.close()
        conn.close()

        self.assertFalse(conn.is_connected())
        self.assertEqual(conn.get_subscription_count(), 0)
        self.assertEqual(conn._message_callbacks, [])
        self.assertEqual(conn._topic_to_sub_id, {})

    def test_remove_message_callback_removes_all_equal_callbacks(self):
        conn = MockConnection()
        removed = []  # type: List[Message]
        kept = []  # type: List[Message]
        conn.add_message_callback(removed.append)
        conn.add_message_callback(kept.append)
        conn.add_message_callback(removed.append)

        conn.remove_message_callback(removed.append)
        conn.simulate_message(Message(topic="a/b", payload=b"x", qos=0))

        self.assertEqual(removed, [])
        self.assertEqual(len(kept), 1)

    def test_post_close_behavior(self):
        conn = MockConnection()
        received = []  # type: List[Message]
        cb = received.append
        conn.subscribe("a/b", cb)
        conn.add_message_callback(cb)
        conn.close()

        with self.assertRaises(RuntimeError):
            conn.publish(Message(topic="a/b", payload=b"x", qos=1))
        with self.assertRaises(RuntimeError):
            conn.subscribe("a/b", cb)
        with self.assertRaises(RuntimeError):
            conn.add_message_callback(cb)

        conn.unsubscribe("a/b")
        conn.remove_message_callback(cb)
        conn.close()
        conn.simulate_message(Message(topic="a/b", payload=b"x", qos=0))
        conn.set_connected(True)

        self.assertEqual(received, [])
        self.assertFalse(conn.is_connected())
        self.assertEqual(conn.published_messages, [])


if __name__ == "__main__":
    unittest.main()
