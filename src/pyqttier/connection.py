from concurrent.futures import Future
import logging
import threading
import uuid
from typing import Any, Optional, Tuple, Union, Dict, List  # noqa: F401
from paho.mqtt.client import Client as MqttClient, topic_matches_sub
from paho.mqtt.matcher import MQTTMatcher
from paho.mqtt.subscribeoptions import SubscribeOptions
from paho.mqtt.enums import MQTTProtocolVersion, CallbackAPIVersion
from paho.mqtt.properties import Properties as MqttProperties
from paho.mqtt.packettypes import PacketTypes
from queue import Queue, Empty
from pystingerconniface import ContentType, IBrokerConnection, Message, MessageCallback
from .transport import MqttTransport, MqttTransportType
from .lwt import OnlinePresence
from dataclasses import dataclass, replace

logging.basicConfig(level=logging.DEBUG)

_DISPATCH_JOIN_TIMEOUT = 2.0
_OFFLINE_PUBLISH_TIMEOUT = 1.0
_CLOSE_WAIT_TIMEOUT = 5.0


def _drain(queue: Any) -> List[Any]:
    items = []  # type: List[Any]
    while True:
        try:
            items.append(queue.get_nowait())
        except Empty:
            return items


class Mqtt5Connection(IBrokerConnection):

    @dataclass
    class PendingSubscription:
        topic: str
        subscription_id: int
        qos: int

    @dataclass
    class PendingPublish:
        msg: Message
        future: Future

    def __init__(
        self,
        transport: MqttTransport,
        client_id: Optional[str] = None,
        lwt: Union[
            bool, Optional[OnlinePresence]
        ] = None,  # False means that no online presence or LWT should be used and True means use default
        credentials: Optional[Tuple[str, str]] = None,
        local_delivery: bool = False,
    ):
        """
        local_delivery:
            False (default): every published message goes to the broker, and messages that match
            one of our own subscriptions come back from the broker and are handled then.
            True: subscriptions are made with the MQTT 5 NO_LOCAL option so the broker does not
            echo our own messages back.  Instead, each published message is handed directly to the
            callbacks of our matching subscriptions, on a dedicated dispatch thread.  Messages
            are still published to the broker for other clients.  Shared subscriptions
            ($share/...) cannot use NO_LOCAL, so they keep being served by the broker.
        """
        self._logger = logging.getLogger("MqttConnection")
        self._lifecycle_lock = threading.RLock()
        self._close_complete = threading.Event()
        self._closing_thread = None  # type: Optional[threading.Thread]
        self._closed = False
        self._local_delivery = local_delivery
        self._transport = transport
        self._client_id = client_id or str(uuid.uuid4())
        self._username = credentials[0] if credentials is not None else None
        self._password = credentials[1] if credentials is not None else None
        self._queued_messages = Queue()  # type: Queue[Mqtt5Connection.PendingPublish]
        self._queued_subscriptions = (
            Queue()
        )  # type: Queue[Mqtt5Connection.PendingSubscription]
        self._connected: bool = False

        self._message_handling_lock = threading.RLock()
        with self._message_handling_lock:
            self._subscription_callbacks = (
                dict()
            )  # type: Dict[int, List[MessageCallback]]
            self._subscription_ids_by_topic = dict()  # type: Dict[str, int]
            # Registry of every active subscription (topic -> (subscription_id, qos)),
            # used to replay subscriptions when the broker has no saved session.
            self._subscription_registry = dict()  # type: Dict[str, Tuple[int, int]]
            self._message_callbacks = []  # type: List[MessageCallback]
            # Index of non-shared subscriptions (topic filter -> (subscription_id, qos)),
            # used to find the subscriptions a locally published message matches.
            self._subscription_matcher = MQTTMatcher()

        self._local_queue = Queue()  # type: Queue[Optional[Message]]
        self._local_thread = None  # type: Optional[threading.Thread]
        self._publishing_lock = threading.Lock()
        with self._publishing_lock:
            self._publish_futures = dict()  # type: Dict[int, Future]
        self._next_subscription_id = 10

        lwt_properties = MqttProperties(PacketTypes.PUBLISH)
        lwt_properties.ContentType = "application/json"
        lwt_properties.MessageExpiryInterval = 60 * 60 * 24  # 1 day
        if lwt is True or lwt is None:
            self._lwt = OnlinePresence.default(
                self._client_id
            )  # type: Optional[OnlinePresence]
        elif lwt is False:
            self._lwt = None
        else:
            self._lwt = lwt

        self._connect_inner_mqtt_client()

        if self._local_delivery:
            self._local_thread = threading.Thread(
                target=self._local_dispatch_loop,
                name="pyqttier-local-dispatch",
                daemon=True,
            )
            self._local_thread.start()

        self._logger.debug("Starting MQTT client loop")
        self._client.loop_start()

    def _connect_inner_mqtt_client(self):
        """
        Private method to be called from constructor only.
        """
        self._client = MqttClient(
            CallbackAPIVersion.VERSION2,
            protocol=MQTTProtocolVersion.MQTTv5,
            transport=self._transport.transport.value,
            client_id=self._client_id,
            reconnect_on_failure=True,
        )
        self._client.enable_logger()
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._client.on_publish = self.on_publish_complete
        if self._lwt:
            self._client.will_set(**self._lwt.online.paho_kwargs())
        if self._username is not None:
            self._client.username_pw_set(self._username, self._password)
        if (
            self._transport.tls_enabled
            and not self._transport.transport == MqttTransportType.UNIX
        ):
            self._client.tls_set(
                ca_certs=self._transport.ca_certs,
                certfile=self._transport.certfile,
                keyfile=self._transport.keyfile,
                cert_reqs=self._transport.cert_reqs,  # type: ignore[arg-type]
                tls_version=self._transport.tls_version,
                ciphers=self._transport.ciphers,
            )
        host = self._transport.host_or_path or "localhost"
        # Use connect_async to avoid blocking on initial connection failure
        # The reconnect_on_failure=True will handle retries
        self._client.connect_async(host, self._transport.port)

    def __del__(self):
        if not getattr(self, "_closed", True):
            try:
                self.close()
            except Exception:
                pass

    def close(self) -> None:
        """Closes the connection and releases paho and callback references.

        Safe to call more than once and from a callback thread.  After close,
        publish(), subscribe() and add_message_callback() raise RuntimeError;
        unsubscribe(), remove_message_callback() and close() do nothing.
        """
        with self._lifecycle_lock:
            if self._closed:
                owner = False
                closer = self._closing_thread
                complete = self._close_complete
            else:
                owner = True
                self._closed = True
                closer = threading.current_thread()
                self._closing_thread = closer
                complete = self._close_complete
        if owner:
            try:
                self._close()
            finally:
                with self._lifecycle_lock:
                    self._closing_thread = None
                    complete.set()
            return
        current = threading.current_thread()
        if (
            current is closer
            or current is self._local_thread
            or current is getattr(self._client, "_thread", None)
        ):
            # A callback thread cannot wait while the first closer joins it.
            return
        complete.wait(timeout=_CLOSE_WAIT_TIMEOUT)

    def _close(self) -> None:
        with self._message_handling_lock:
            topics = list(self._subscription_ids_by_topic)
            self._subscription_callbacks.clear()
            self._subscription_ids_by_topic.clear()
            self._subscription_registry.clear()
            self._message_callbacks.clear()
            self._subscription_matcher = MQTTMatcher()
            _drain(self._queued_subscriptions)
            _drain(self._local_queue)
        if self._local_thread is not None:
            self._local_queue.put(None)
            if self._local_thread is not threading.current_thread():
                self._local_thread.join(timeout=_DISPATCH_JOIN_TIMEOUT)

        client = self._client
        if self._connected:
            for topic in topics:
                try:
                    client.unsubscribe(topic)
                except Exception:
                    self._logger.debug(
                        "Could not unsubscribe from %s during close",
                        topic,
                        exc_info=True,
                    )
            if self._lwt is not None:
                try:
                    info = client.publish(**self._lwt.offline.paho_kwargs())
                    info.wait_for_publish(timeout=_OFFLINE_PUBLISH_TIMEOUT)
                except Exception:
                    self._logger.warning(
                        "Could not publish offline presence during close",
                        exc_info=True,
                    )
        try:
            client.disconnect()
        except Exception:
            self._logger.debug("Error while disconnecting", exc_info=True)
        try:
            client.loop_stop()
        except Exception:
            self._logger.debug(
                "Error while stopping the MQTT client loop", exc_info=True
            )
        client.on_connect = None
        client.on_disconnect = None
        client.on_message = None
        client.on_publish = None
        self._connected = False

        with self._publishing_lock:
            pending_futures = list(self._publish_futures.values())
            self._publish_futures.clear()
            pending_futures.extend(
                pending.future for pending in _drain(self._queued_messages)
            )
        for fut in pending_futures:
            if not fut.done():
                fut.set_exception(RuntimeError("Connection is closed"))

    @property
    def online_topic(self) -> Optional[str]:
        return self._lwt.topic if self._lwt else None

    @property
    def client_id(self) -> str:
        return self._client_id

    def is_connected(self) -> bool:
        return self._connected

    def get_next_subscription_id(self) -> int:
        sub_id = self._next_subscription_id
        self._next_subscription_id += 1
        return sub_id

    def add_message_callback(self, callback: MessageCallback):
        with self._message_handling_lock:
            if self._closed:
                raise RuntimeError("Cannot add message callback: connection is closed")
            self._message_callbacks.append(callback)

    def remove_message_callback(self, callback: MessageCallback) -> None:
        """Removes all global callbacks equal to callback. Does nothing after close."""
        with self._message_handling_lock:
            if self._closed:
                return
            self._message_callbacks = [
                existing for existing in self._message_callbacks if existing != callback
            ]

    def _on_message(self, client, userdata, msg):
        if self._closed:
            return
        self._logger.debug(
            "Got a message to %s : %s", msg.topic, msg.payload.decode(errors="replace")
        )
        self._dispatch(Message.from_paho_message(msg))

    def _dispatch(self, message: Message) -> None:
        """Runs the callbacks for a message, whether it came from the broker or was delivered locally."""
        if self._closed:
            return
        callbacks = None  # type: Optional[List[MessageCallback]]
        if len(message.subscription_ids) > 0:
            with self._message_handling_lock:
                if self._closed:
                    return
                for sub_id in message.subscription_ids:
                    if sub_id in self._subscription_callbacks:
                        callbacks = list(self._subscription_callbacks[sub_id])
                        break
                    else:
                        self._logger.debug(
                            "No specific callback for subscription ID %d", sub_id
                        )
                else:
                    self._logger.debug(
                        "No matching subscription ID callbacks found for message."
                    )
            if callbacks is not None:
                for callback in callbacks:
                    if self._closed:
                        return
                    callback(message)
                return
        else:
            self._logger.warning(
                "No subscription ID found in message properties. This is not usual because we always provide one when subscribing."
            )
        with self._message_handling_lock:
            callbacks = list(self._message_callbacks)
        for callback in callbacks:
            if self._closed:
                return
            callback(message)

    def _local_dispatch_loop(self) -> None:
        while True:
            message = self._local_queue.get()
            if message is None or self._closed:
                return
            try:
                self._dispatch(message)
            except Exception:
                self._logger.exception(
                    "Exception in callback for locally delivered message to %s",
                    message.topic,
                )

    def _deliver_locally(self, message: Message) -> None:
        """Queues a published message for the callbacks of our matching subscriptions.

        One copy is queued per matching subscription, each carrying only that subscription's
        identifier, so every overlapping subscription's callbacks run.
        """
        with self._message_handling_lock:
            if self._closed:
                return
            for sub_id, sub_qos in list(
                self._subscription_matcher.iter_match(message.topic)
            ):
                self._local_queue.put(
                    replace(
                        message,
                        retain=False,
                        qos=min(message.qos, sub_qos),
                        subscription_ids=[sub_id],
                        user_properties=dict(message.user_properties or {}),
                        content_type=(
                            ContentType(message.content_type)
                            if message.content_type is not None
                            else None
                        ),
                    )
                )

    def _send_subscribe(self, topic: str, sub_id: int, qos: int) -> None:
        """Sends a SUBSCRIBE to the broker.

        With local delivery enabled, the subscription uses NO_LOCAL (except for shared
        subscriptions, which cannot) and asks the broker to send retained messages on subscribe,
        since retained messages are never delivered through the local path.
        """
        if self._closed:
            return
        sub_props = MqttProperties(PacketTypes.SUBSCRIBE)
        sub_props.SubscriptionIdentifier = sub_id
        if self._local_delivery:
            options = SubscribeOptions(
                qos=qos,
                noLocal=not topic.startswith("$share/"),
                retainHandling=SubscribeOptions.RETAIN_SEND_ON_SUBSCRIBE,
            )
        else:
            options = SubscribeOptions(qos=qos)
        self._client.subscribe(topic, options=options, properties=sub_props)

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if self._closed:
            return
        if reason_code == 0:  # Connection successful
            self._connected = True
            self._logger.info(
                "Connected to %s:%d", self._transport.host_or_path, self._transport.port
            )
            self._restore_subscriptions(
                session_present=bool(getattr(flags, "session_present", False))
            )
            while not self._queued_messages.empty():
                if self._closed:
                    return
                try:
                    msg = self._queued_messages.get_nowait()
                except Empty:
                    break
                else:
                    self._logger.info("Publishing queued up message")
                    pub_info = self._client.publish(**msg.msg.paho_kwargs())
                    with self._publishing_lock:
                        if self._closed:
                            msg.future.set_exception(
                                RuntimeError("Connection is closed")
                            )
                            return
                        self._publish_futures[pub_info.mid] = msg.future

            if self._lwt and not self._closed:
                self._client.publish(**self._lwt.online.paho_kwargs())
        else:
            reason_string = getattr(properties, "ReasonString", None)
            if reason_string:
                self._logger.error(
                    "Connection failed with reason code %s: %s",
                    str(reason_code),
                    reason_string,
                )
            else:
                self._logger.error(
                    "Connection failed with reason code %s", str(reason_code)
                )
            self._connected = False

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        if self._closed:
            return
        self._connected = False
        self._logger.warning(
            "Disconnected from %s:%d (reason: %s)",
            self._transport.host_or_path,
            self._transport.port,
            str(reason_code),
        )

    def _restore_subscriptions(self, session_present: bool) -> None:
        """Called on every successful connect to (re)establish subscriptions.

        If the broker reports no saved session (always true for the first connect, and also
        after a reconnect when the broker restarted or the session expired), then it has
        forgotten every subscription, so all active subscriptions are replayed.  If the broker
        kept the session, only subscriptions that were queued while disconnected are sent.
        """
        if self._closed:
            return
        queued = []  # type: List[Mqtt5Connection.PendingSubscription]
        while True:
            try:
                queued.append(self._queued_subscriptions.get_nowait())
            except Empty:
                break

        with self._message_handling_lock:
            if session_present:
                # An unsubscribe removes the callbacks, so their presence indicates
                # that we still want to subscribe.
                to_subscribe = [
                    pending
                    for pending in queued
                    if pending.subscription_id in self._subscription_callbacks
                ]
            else:
                to_subscribe = [
                    self.PendingSubscription(topic, sub_id, qos)
                    for topic, (sub_id, qos) in self._subscription_registry.items()
                ]

        for pending_subscr in to_subscribe:
            self._logger.debug(
                "Connected and subscribing to %s as subscription_id=%d (session_present=%s)",
                pending_subscr.topic,
                pending_subscr.subscription_id,
                session_present,
            )
            self._send_subscribe(
                pending_subscr.topic,
                pending_subscr.subscription_id,
                pending_subscr.qos,
            )

    def on_publish_complete(
        self, client, userdata, mid, reason_code=None, properties=None
    ):
        if self._closed:
            return
        self._logger.debug("Publish complete for message ID %d", mid)
        with self._publishing_lock:
            if mid in self._publish_futures:
                fut = self._publish_futures.pop(mid)
                fut.set_result(True)
            else:
                self._logger.warning(
                    "Received publish complete for unknown message ID %d", mid
                )

    def publish(self, message: Message) -> Future:
        """Publish a message to mqtt, or queue it if not connected yet.  Returns a Future that completes when the message is published."""
        if self._closed:
            raise RuntimeError("Cannot publish: connection is closed")
        fut = Future()  # type: Future
        if self._local_delivery:
            self._deliver_locally(message)
        if self._connected and not self._closed:
            self._logger.info("Publishing %s", message.topic)
            msg_info = self._client.publish(**message.paho_kwargs())
            with self._publishing_lock:
                if self._closed:
                    fut.set_exception(RuntimeError("Connection is closed"))
                    return fut
                self._publish_futures[msg_info.mid] = fut
        else:
            self._logger.info("Queueing %s for publishing later", message.topic)
            pending_pub = self.PendingPublish(msg=message, future=fut)
            with self._publishing_lock:
                if self._closed:
                    fut.set_exception(RuntimeError("Connection is closed"))
                    return fut
                self._queued_messages.put(pending_pub)
        return fut

    def subscribe(
        self, topic: str, callback: Optional[MessageCallback] = None, qos: int = 1
    ) -> int:
        """Subscribes to a topic. If the connection is not established, the subscription is queued.
        Returns the subscription ID.
        """
        with self._message_handling_lock:
            if self._closed:
                raise RuntimeError("Cannot subscribe: connection is closed")
            existing_sub_id = self._subscription_ids_by_topic.get(topic)
            if existing_sub_id is not None:
                if callback is not None:
                    self._subscription_callbacks[existing_sub_id].append(callback)
                else:
                    self._logger.warning(
                        "No callback provided for subscription to %s", topic
                    )
                return existing_sub_id

            sub_id = self.get_next_subscription_id()
            self._subscription_ids_by_topic[topic] = sub_id
            self._subscription_registry[topic] = (sub_id, qos)
            if not topic.startswith("$share/"):
                self._subscription_matcher[topic] = (sub_id, qos)
            self._subscription_callbacks[sub_id] = []
            if callback is not None:
                self._subscription_callbacks[sub_id].append(callback)
            else:
                self._logger.warning(
                    "No callback provided for subscription to %s", topic
                )
            if not self._connected:
                self._logger.debug("Pending subscription to %s", topic)
                self._queued_subscriptions.put(
                    self.PendingSubscription(topic, sub_id, qos)
                )
        if self._closed:
            raise RuntimeError("Cannot subscribe: connection is closed")
        if self._connected:
            self._logger.debug("Subscribing to %s", topic)
            self._send_subscribe(topic, sub_id, qos)
        return sub_id

    def unsubscribe(self, topic: str) -> None:
        """Unsubscribes from a topic and removes all callbacks registered for it.

        If the connection is not established, any subscription to the topic that is still
        queued is dropped so it is never sent to the broker.
        """
        with self._message_handling_lock:
            if self._closed:
                return
            sub_id = self._subscription_ids_by_topic.pop(topic, None)
            if sub_id is None:
                self._logger.debug(
                    "Not subscribed to %s, nothing to unsubscribe", topic
                )
                return
            self._subscription_callbacks.pop(sub_id, None)
            self._subscription_registry.pop(topic, None)
            if not topic.startswith("$share/"):
                del self._subscription_matcher[topic]
        if self._connected and not self._closed:
            self._logger.debug("Unsubscribing from %s", topic)
            self._client.unsubscribe(topic)
        else:
            self._logger.debug("Dropping pending subscription to %s", topic)

    def is_topic_sub(self, topic: str, sub: str) -> bool:
        return topic_matches_sub(sub, topic)
