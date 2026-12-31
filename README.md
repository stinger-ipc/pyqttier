# PyQTTier

A Python MQTT client library providing a clean, type-safe wrapper around paho-mqtt with support for MQTT 5.0 features.

## Features

- **MQTT 5.0 Support** - Full support for MQTT 5.0 protocol features including message properties, correlation data, and response topics
- **Type Safety** - Strongly typed with mypy-checked type hints for reliability
- **Multiple Transports** - Supports TCP, WebSocket, and Unix socket connections
- **Mock Implementation** - Built-in `MockConnection` for easy testing without a broker
- **Python 3.7+** - Compatible with Python 3.7 through 3.12 [![Python 3.7 Tests](https://github.com/stinger-ipc/pyqttier/actions/workflows/python37.yml/badge.svg)](https://github.com/stinger-ipc/pyqttier/actions/workflows/python37.yml)

## Installation

```bash
pip install pyqttier
```

## Quick Start

### Basic Usage

```python
from pyqttier.connection import Mqtt5Connection
from pyqttier.transport import MqttTransport, MqttTransportType
from pyqttier.message import Message

# Connect to broker
transport = MqttTransport(
    transport_type=MqttTransportType.TCP,
    host="localhost",
    port=1883,
)
conn = Mqtt5Connection(transport=transport, client_id="my-client")

# Subscribe to a topic
def on_message(msg: Message):
    print(f"Received: {msg.payload.decode()}")

conn.subscribe("sensors/temperature", callback=on_message)

# Publish a message
msg = Message(topic="sensors/temperature", payload=b"23.5", qos=1)
conn.publish(msg)
```

### Local delivery (in-process messaging)

By default every published message goes to the broker, and a message that matches one of this
connection's own subscriptions comes back from the broker before its callback runs.  For
in-process messaging that is a full round trip through the broker.  Pass `local_delivery=True` to
skip it:

```python
conn = Mqtt5Connection(transport=transport, client_id="my-client", local_delivery=True)
```

In this mode subscriptions use the MQTT 5 `NO_LOCAL` option, so the broker does not echo our own
messages back, and each published message is handed directly to the callbacks of our matching
subscriptions.  The message is still published to the broker for other clients.  Differences to be
aware of:

- Local callbacks run on a dedicated `pyqttier-local-dispatch` thread, not inside `publish()`.
- Local subscribers get the message immediately, even while disconnected from the broker.  Only the
  send to the broker waits in the queue.
- The broker's access rules are not applied to local delivery.
- Locally delivered messages have `retain=False`, and a QoS no higher than the subscription's.
- Shared subscriptions (`$share/...`) cannot use `NO_LOCAL`, so they are still served by the broker.

### Closing a connection

Call `close()` when you no longer need a connection. It is safe to call more than once.

```python
conn = Mqtt5Connection(transport=transport, client_id="my-client")
try:
    conn.subscribe("sensors/temperature", callback=on_message)
    conn.publish(Message(topic="sensors/temperature", payload=b"23.5", qos=1))
finally:
    conn.close()
```

`close()` clears callbacks and subscriptions, stops the local dispatch thread, unsubscribes active
topics, publishes the offline presence message when connected, disconnects from the broker, stops
the paho network loop, and sets the paho callbacks to `None`. Pending publish futures fail with
`RuntimeError`.

The `__del__` finalizer calls `close()` as a fallback. Call `close()` explicitly instead of
relying on garbage collection: while the connection is open, the paho network loop and its
callbacks keep the connection object alive.

Use `remove_message_callback(callback)` to remove all global callbacks equal to `callback`.
`unsubscribe(topic)` removes the subscription and its callbacks. After `close()`, `publish()`,
`subscribe()` and `add_message_callback()` raise `RuntimeError`; `unsubscribe()`,
`remove_message_callback()` and `close()` do nothing.

A connection with a fixed `client_id` must be closed before another connection uses that
`client_id`. If two live connections use the same `client_id`, the broker disconnects one when
the other connects. Both connections then reconnect and fight over the session. Close the old
connection first, then create the new one.

`MockConnection` has the same `close()` and `remove_message_callback()` methods and the same
post-close behavior.

### Testing with MockConnection

```python
from pyqttier.mock import MockConnection
from pyqttier.message import Message

# Create mock connection for testing
conn = MockConnection()

# Publish and verify
result = conn.publish(Message(topic="test", payload=b"data", qos=1))
assert result.done()
assert len(conn.published_messages) == 1
assert conn.published_messages[0].topic == "test"
```

## Examples

See the [examples/](examples/) directory for more detailed usage examples:

- `usage_example.py` - Real broker connections, wildcards, request-response patterns
- `mock_example.py` - Testing with MockConnection

## Development

```bash
# Install project
uv pip install -e .

# Type checking
uv run mypy --check-untyped-defs ./src/

# Unit tests
uv run pytest
```

## License

MIT License.

See [LICENSE](LICENSE) file for details.
