from concurrent.futures import Future
from typing import Optional, List, Dict, Tuple  # noqa: F401
from copy import copy
from pystingerconniface import IBrokerConnection, Message, MessageCallback
import threading
import logging


class MockConnection(IBrokerConnection):
    """
    Mock implementation of IBrokerConnection for testing purposes.
    Simulates broker behavior without requiring an actual MQTT broker.
    """

    def __init__(self) -> None:
        self._connected = True
        self._closed = False
        self._subscriptions = {}  # type: Dict[int, Tuple[str, List[MessageCallback]]]
        self._topic_to_sub_id = {}  # type: Dict[str, int]
        self._message_callbacks = []  # type: List[MessageCallback]
        self._published_messages = []  # type: List[Message]
        self._next_subscription_id = 1  # type: int
        self._lock = threading.RLock()
        self._logger = logging.getLogger(self.__class__.__name__)
        self._logger.info("Initialized MockConnection")

    @property
    def client_id(self) -> str:
        return "mock-client"

    @property
    def online_topic(self) -> Optional[str]:
        return None

    def close(self) -> None:
        """Closes the mock connection and releases callbacks and subscriptions.

        Safe to call more than once.  After close, publish(), subscribe() and
        add_message_callback() raise RuntimeError; unsubscribe(),
        remove_message_callback() and close() do nothing.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._connected = False
            self._subscriptions.clear()
            self._topic_to_sub_id.clear()
            self._message_callbacks.clear()

    @property
    def published_messages(self) -> List[Message]:
        """Returns list of all published messages for testing verification."""
        with self._lock:
            return self._published_messages.copy()

    def clear_published_messages(self) -> None:
        """Clears the list of published messages."""
        with self._lock:
            self._published_messages.clear()

    def find_published(self, topic: str) -> List[Message]:
        """
        Find published messages matching the given topic pattern (supports wildcards).

        Args:
            topic: Topic pattern to match, supports MQTT wildcards (+ and #)

        Returns:
            List of messages that match the topic pattern
        """
        with self._lock:
            return [
                msg
                for msg in self._published_messages
                if self.is_topic_sub(msg.topic, topic)
            ]

    def set_connected(self, connected: bool) -> "MockConnection":
        """Sets the connection status for testing."""
        with self._lock:
            if not self._closed:
                self._connected = connected
        return self

    def simulate_message(self, message: Message) -> None:
        """
        Simulates receiving a message from the broker.
        Triggers appropriate callbacks based on subscriptions.
        """
        self._logger.debug("Simulating incoming message on topic: %s", message.topic)
        with self._lock:
            if self._closed:
                return
            # Check subscription-specific callbacks
            for sub_id, (topic_filter, callbacks) in self._subscriptions.items():
                if self.is_topic_sub(message.topic, topic_filter):
                    if callbacks:
                        receiving_msg = copy(message)
                        receiving_msg.subscription_ids = [sub_id]
                        for callback in callbacks:
                            callback(receiving_msg)
                        return

            # If no specific callback matched, call general message callbacks
            self._logger.debug(
                "No subscription-specific callback matched, calling general callbacks"
            )
            for callback in self._message_callbacks:
                callback(message)

    def publish(self, message: Message) -> Future:
        """
        Records the published message and returns a completed Future.
        """
        self._logger.debug("Publishing message to topic: %s", message.topic)
        with self._lock:
            if self._closed:
                raise RuntimeError("Connection is closed")
            self._published_messages.append(message)

        future: Future = Future()
        future.set_result(None)
        return future

    def subscribe(
        self, topic: str, callback: Optional[MessageCallback] = None, qos: int = 1
    ) -> int:
        """
        Registers a subscription and returns a subscription ID.
        """
        self._logger.debug("Subscribe to topic: %s", topic)
        with self._lock:
            if self._closed:
                raise RuntimeError("Connection is closed")
            if topic in self._topic_to_sub_id:
                sub_id = self._topic_to_sub_id[topic]
                if callback is not None:
                    self._subscriptions[sub_id][1].append(callback)
                return sub_id
            sub_id = self._next_subscription_id
            self._next_subscription_id += 1
            self._subscriptions[sub_id] = (
                topic,
                [callback] if callback is not None else [],
            )
            self._topic_to_sub_id[topic] = sub_id
            return sub_id

    def add_message_callback(self, callback: MessageCallback) -> None:
        """
        Adds a callback for messages without specific subscription callbacks.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("Connection is closed")
            self._message_callbacks.append(callback)

    def remove_message_callback(self, callback: MessageCallback) -> None:
        """
        Removes all global callbacks equal to callback. Does nothing after close.
        """
        with self._lock:
            if self._closed:
                return
            self._message_callbacks = [
                existing for existing in self._message_callbacks if existing != callback
            ]

    def is_topic_sub(self, topic: str, sub: str) -> bool:
        """
        Simple topic matching implementation.
        Supports MQTT wildcards: + (single level) and # (multi level).
        """
        topic_parts = topic.split("/")
        sub_parts = sub.split("/")

        # # must be last and matches everything after
        if "#" in sub_parts:
            hash_idx = sub_parts.index("#")
            if hash_idx != len(sub_parts) - 1:
                return False  # # must be last
            sub_parts = sub_parts[:hash_idx]
            topic_parts = topic_parts[:hash_idx]

        if len(topic_parts) != len(sub_parts):
            return False

        for topic_part, sub_part in zip(topic_parts, sub_parts):
            if sub_part == "+":
                continue  # + matches any single level
            if topic_part != sub_part:
                return False

        return True

    def is_connected(self) -> bool:
        """Returns the connection status."""
        with self._lock:
            return self._connected

    def unsubscribe(self, topic: str) -> None:
        """
        Unsubscribes from the provided topic and removes any callbacks registered for it.
        """
        with self._lock:
            if self._closed:
                return
            sub_id = self._topic_to_sub_id.pop(topic, None)
            if sub_id is not None:
                self._subscriptions.pop(sub_id, None)

    def get_subscription_count(self) -> int:
        """
        Returns the number of active subscriptions.
        Helper method for testing.
        """
        with self._lock:
            return len(self._subscriptions)
