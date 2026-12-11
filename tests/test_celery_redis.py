"""Exercise the same Redis client version check as a Celery worker at startup."""

from unittest.mock import patch

from kombu import Connection


def test_redis_transport_opens_a_channel():
    # Keep the real Redis transport and client, skipping only the network ping.
    with patch("redis.Redis.ping", return_value=True) as ping:
        with Connection("redis://localhost:6379/0") as connection:
            with connection.channel():
                ping.assert_called_once()
