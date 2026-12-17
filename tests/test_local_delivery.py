import threading
import unittest
from types import SimpleNamespace
from typing import Any, List  # noqa: F401
from unittest.mock import MagicMock, patch

from paho.mqtt.subscribeoptions import SubscribeOptions
from pystingerconniface import ContentType, Message

from pyqttier.connection import Mqtt5Connection
from pyqttier.transport import MqttTransport, MqttTransportType

TIMEOUT = 2.0


def make_connection(local_delivery: bool) -> Mqtt5Connection:
    """Builds a connection with the paho client replaced by a mock (no network)."""
    with patch("pyqttier.connection.MqttClient") as client_cls:
        client_cls.return_value = MagicMock()
        conn = Mqtt5Connection(
            MqttTransport(MqttTransportType.TCP, "localhost", 1883),
            lwt=False,
            local_delivery=local_delivery,
        )
    return conn


def connack(conn: Mqtt5Connection, session_present: bool = False) -> None:
    conn._on_connect(
        conn._client, None, SimpleNamespace(session_present=session_present), 0, None
    )


def client(conn: Mqtt5Connection) -> Any:
    return conn._client


def no_local_by_topic(conn: Mqtt5Connection) -> dict:
    return {
        c.args[0]: c.kwargs["options"].noLocal
        for c in client(conn).subscribe.call_args_list
    }


class Collector:
    """A callback that records messages and the threads that delivered them."""

    def __init__(self, expected: int = 1) -> None:
        self.messages = []  # type: List[Message]
        self.threads = []  # type: List[threading.Thread]
        self._expected = expected
        self.done = threading.Event()

    def __call__(self, msg: Message) -> None:
        self.messages.append(msg)
        self.threads.append(threading.current_thread())
        if len(self.messages) >= self._expected:
            self.done.set()


class TestSubscribeOptions(unittest.TestCase):
    def test_default_mode_does_not_use_no_local(self):
        conn = make_connection(local_delivery=False)
        connack(conn)
        conn.subscribe("a/b", lambda m: None)
        self.assertEqual(no_local_by_topic(conn), {"a/b": False})

    def test_local_delivery_uses_no_local(self):
        conn = make_connection(local_delivery=True)
        self.addCleanup(conn._local_queue.put, None)
        connack(conn)
        conn.subscribe("a/b", lambda m: None, qos=2)
        self.assertEqual(no_local_by_topic(conn), {"a/b": True})
        self.assertEqual(client(conn).subscribe.call_args.kwargs["options"].QoS, 2)

    def test_local_delivery_sends_retained_messages_on_subscribe(self):
        conn = make_connection(local_delivery=True)
        self.addCleanup(conn._local_queue.put, None)
        connack(conn)
        conn.subscribe("a/b", lambda m: None)
        options = client(conn).subscribe.call_args.kwargs["options"]
        self.assertEqual(
            options.retainHandling, SubscribeOptions.RETAIN_SEND_ON_SUBSCRIBE
        )

    def test_shared_subscription_does_not_use_no_local(self):
        conn = make_connection(local_delivery=True)
        self.addCleanup(conn._local_queue.put, None)
        connack(conn)
        conn.subscribe("$share/group/a/b", lambda m: None)
        self.assertEqual(no_local_by_topic(conn), {"$share/group/a/b": False})

    def test_queued_and_replayed_subscriptions_use_no_local(self):
        conn = make_connection(local_delivery=True)
        self.addCleanup(conn._local_queue.put, None)
        conn.subscribe("a/b", lambda m: None)
        conn.subscribe("$share/g/c", lambda m: None)
        connack(conn)
        self.assertEqual(no_local_by_topic(conn), {"a/b": True, "$share/g/c": False})

        conn._on_disconnect(conn._client, None, None, 0, None)
        client(conn).subscribe.reset_mock()
        connack(conn, session_present=False)
        self.assertEqual(no_local_by_topic(conn), {"a/b": True, "$share/g/c": False})


class TestDefaultMode(unittest.TestCase):
    def test_publish_does_not_call_callbacks_locally(self):
        conn = make_connection(local_delivery=False)
        connack(conn)
        got = Collector()
        conn.subscribe("a/b", got)
        conn.publish(Message(topic="a/b", payload=b"x", qos=1))
        self.assertFalse(got.done.wait(0.2))
        client(conn).publish.assert_called_once()
        self.assertIsNone(conn._local_thread)


class TestLocalDelivery(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = make_connection(local_delivery=True)
        self.addCleanup(self.conn._local_queue.put, None)
        connack(self.conn)

    def test_delivers_on_dispatch_thread_and_still_publishes_to_broker(self):
        got = Collector()
        sub_id = self.conn.subscribe("a/b", got)
        self.conn.publish(Message(topic="a/b", payload=b"hello", qos=1))
        self.assertTrue(got.done.wait(TIMEOUT))
        self.assertEqual(got.messages[0].payload, b"hello")
        self.assertEqual(got.messages[0].subscription_ids, [sub_id])
        self.assertEqual(got.threads[0].name, "pyqttier-local-dispatch")
        self.assertIsNot(got.threads[0], threading.current_thread())
        client(self.conn).publish.assert_called_once()

    def test_wildcard_subscriptions(self):
        plus, hashed, other = Collector(), Collector(), Collector()
        self.conn.subscribe("a/+/c", plus)
        self.conn.subscribe("a/#", hashed)
        self.conn.subscribe("x/y", other)
        self.conn.publish(Message(topic="a/b/c", payload=b"", qos=1))
        self.assertTrue(plus.done.wait(TIMEOUT))
        self.assertTrue(hashed.done.wait(TIMEOUT))
        self.assertEqual(other.messages, [])

    def test_retain_cleared_and_qos_downgraded_to_subscription(self):
        got = Collector()
        self.conn.subscribe("a/b", got, qos=0)
        self.conn.publish(Message(topic="a/b", payload=b"x", qos=2, retain=True))
        self.assertTrue(got.done.wait(TIMEOUT))
        self.assertFalse(got.messages[0].retain)
        self.assertEqual(got.messages[0].qos, 0)

    def test_message_is_a_copy_with_normalized_content_type(self):
        got = Collector()
        self.conn.subscribe("a/b", got)
        original = Message(
            topic="a/b",
            payload=b"x",
            qos=1,
            content_type="application/json; charset=utf-8",
            user_properties={"k": "v"},
        )
        self.conn.publish(original)
        self.assertTrue(got.done.wait(TIMEOUT))
        received = got.messages[0]
        self.assertIsInstance(received.content_type, ContentType)
        self.assertEqual(received.content_type, "application/json")
        received.user_properties["k"] = "changed"
        self.assertEqual(original.user_properties, {"k": "v"})
        self.assertEqual(original.subscription_ids, [])

    def test_delivers_locally_while_disconnected_and_queues_for_broker(self):
        conn = make_connection(local_delivery=True)  # never connected
        self.addCleanup(conn._local_queue.put, None)
        got = Collector()
        conn.subscribe("a/b", got)
        fut = conn.publish(Message(topic="a/b", payload=b"x", qos=1))
        self.assertTrue(got.done.wait(TIMEOUT))
        self.assertFalse(fut.done())
        client(conn).publish.assert_not_called()
        self.assertEqual(conn._queued_messages.qsize(), 1)

    def test_no_match_does_not_call_general_callbacks(self):
        general = Collector()
        self.conn.add_message_callback(general)
        self.conn.subscribe("a/b", lambda m: None)
        self.conn.publish(Message(topic="other/topic", payload=b"x", qos=1))
        self.assertFalse(general.done.wait(0.2))

    def test_unsubscribed_topic_gets_no_local_delivery(self):
        got = Collector()
        self.conn.subscribe("a/b", got)
        self.conn.unsubscribe("a/b")
        self.conn.publish(Message(topic="a/b", payload=b"x", qos=1))
        self.assertFalse(got.done.wait(0.2))

    def test_shared_subscription_is_not_delivered_locally(self):
        got = Collector()
        self.conn.subscribe("$share/g/a/b", got)
        self.conn.publish(Message(topic="a/b", payload=b"x", qos=1))
        self.assertFalse(got.done.wait(0.2))

    def test_callback_can_publish_without_deadlock(self):
        second = Collector()
        self.conn.subscribe("second", second)

        def first(msg: Message) -> None:
            self.conn.publish(Message(topic="second", payload=b"2", qos=1))

        self.conn.subscribe("first", first)
        self.conn.publish(Message(topic="first", payload=b"1", qos=1))
        self.assertTrue(second.done.wait(TIMEOUT))

    def test_exception_in_callback_does_not_kill_dispatch_thread(self):
        def boom(msg: Message) -> None:
            raise RuntimeError("boom")

        good = Collector()
        self.conn.subscribe("bad", boom)
        self.conn.subscribe("good", good)
        with self.assertLogs("MqttConnection", level="ERROR"):
            self.conn.publish(Message(topic="bad", payload=b"", qos=1))
            self.conn.publish(Message(topic="good", payload=b"", qos=1))
            self.assertTrue(good.done.wait(TIMEOUT))


if __name__ == "__main__":
    unittest.main()
