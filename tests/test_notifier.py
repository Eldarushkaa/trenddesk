from dataclasses import replace
import json
import threading
from unittest.mock import Mock, patch

import httpx
import pytest

from trenddesk.runtime import Notifier
from trenddesk.settings import Settings


class RecordingStore:
    def __init__(self):
        self.events = []

    def event(self, kind, message, level, details=None):
        self.events.append({"kind": kind, "message": message, "level": level, "details": details})


class Response:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self.payload = {"ok": True} if payload is None else payload

    def json(self):
        return self.payload


class StopDouble:
    def __init__(self, interrupt=False):
        self.stopped = False
        self.waits = []
        self.interrupt = interrupt

    def is_set(self):
        return self.stopped

    def wait(self, timeout):
        self.waits.append(timeout)
        if self.interrupt:
            self.stopped = True
        return self.stopped


@pytest.fixture
def notifier(tmp_path):
    settings = Settings(tmp_path, "https://test.invalid", "", telegram_token="secret-bot-token",
                        telegram_chat="private-owner-chat", worker_enabled=False)
    return Notifier(settings, RecordingStore())


def test_transient_transport_failure_recovers_without_leaking_secret_text(notifier):
    notifier.stop = StopDouble()
    client = Mock()
    client.post.side_effect = [httpx.ConnectError("secret-bot-token https://api.telegram.org/private NetworkUnreachable"), Response()]
    notifier._deliver(client, "sensitive-alert-body")
    assert client.post.call_count == 2
    assert notifier.stop.waits == [1.0]
    assert notifier.status == "connected"
    assert notifier.store.events == [{"kind": "notification", "message": "Telegram delivery recovered after retry",
                                      "level": "info", "details": {"attempts": 2}}]
    logged = json.dumps(notifier.store.events)
    for secret in ("secret-bot-token", "private-owner-chat", "sensitive-alert-body", "https://", "NetworkUnreachable"):
        assert secret not in logged


@pytest.mark.parametrize("http_status,api_code", [(401, 401), (403, 403), (200, 400)])
def test_permanent_failure_is_not_retried_or_logged_with_api_description(notifier, http_status, api_code):
    notifier.stop = StopDouble()
    client = Mock()
    client.post.return_value = Response(http_status, {"ok": False, "error_code": api_code,
                                                      "description": "secret-bot-token private-owner-chat sensitive-body https://secret"})
    notifier._deliver(client, "sensitive-body")
    assert client.post.call_count == 1
    assert notifier.stop.waits == []
    assert notifier.status == "delivery_failed"
    assert len(notifier.store.events) == 1
    assert notifier.store.events[0]["details"] == {"attempts": 1, "http_status": http_status}
    assert "secret" not in json.dumps(notifier.store.events)
    assert "sensitive-body" not in json.dumps(notifier.store.events)


def test_transient_failures_have_bounded_attempts_and_backoff(notifier):
    notifier.stop = StopDouble()
    client = Mock()
    client.post.return_value = Response(503, {"ok": False, "description": "untrusted failure details"})
    notifier._deliver(client, "critical alert")
    assert client.post.call_count == 3
    assert notifier.stop.waits == [1.0, 3.0]
    assert notifier.status == "delivery_failed"
    assert notifier.store.events[0]["details"]["attempts"] == 3
    assert "untrusted" not in json.dumps(notifier.store.events)


def test_rate_limit_wait_is_bounded_and_shutdown_interrupts_it(notifier):
    notifier.stop = StopDouble(interrupt=True)
    client = Mock()
    client.post.return_value = Response(429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 999999}})
    notifier._deliver(client, "important notification")
    assert client.post.call_count == 1
    assert notifier.stop.waits == [30.0]
    assert notifier.store.events == []


def test_logging_failure_does_not_kill_delivery_worker(notifier):
    notifier.stop = StopDouble()
    notifier.store.event = Mock(side_effect=OSError("secret logging error"))
    client = Mock()
    client.post.return_value = Response(401, {"ok": False})
    notifier._deliver(client, "critical alert")
    assert notifier.status == "delivery_failed"


def test_direct_delivery_builds_ipv4_transport_and_optional_proxy_keeps_route(notifier):
    for proxy in ("", "socks5://proxy.invalid:1080"):
        notifier.settings = replace(notifier.settings, telegram_proxy=proxy)
        notifier.stop = threading.Event()
        notifier.send("queued alert")
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)

        def complete(*args, **kwargs):
            notifier.stop.set()
            return Response()

        client.post.side_effect = complete
        with patch("trenddesk.runtime.httpx.HTTPTransport") as transport, \
             patch("trenddesk.runtime.httpx.Client", return_value=client) as factory:
            notifier.run()
            assert notifier.queue.unfinished_tasks == 0
            if proxy:
                transport.assert_not_called()
                assert factory.call_args.kwargs["proxy"] == proxy
                assert "transport" not in factory.call_args.kwargs
            else:
                transport.assert_called_once_with(local_address="0.0.0.0", retries=0)
                assert factory.call_args.kwargs["transport"] is transport.return_value
                assert "proxy" not in factory.call_args.kwargs
            assert factory.call_args.kwargs["trust_env"] is False


def test_enqueue_does_not_wait_for_network_or_retry_loop(notifier):
    with patch("trenddesk.runtime.httpx.Client") as factory:
        notifier.send("critical alert")
        factory.assert_not_called()
        assert notifier.queue.get_nowait() == "critical alert"


def test_unconfigured_notifier_stays_idle_until_shutdown_without_client(tmp_path):
    notifier = Notifier(Settings(tmp_path, "https://test.invalid", "", worker_enabled=False), RecordingStore())
    notifier.stop = StopDouble(interrupt=True)
    notifier.send("ignored")
    with patch("trenddesk.runtime.httpx.Client") as factory:
        notifier.run()
        factory.assert_not_called()
    assert notifier.queue.empty()
    assert notifier.status == "not_configured"


def test_formatted_notification_uses_html_silent_delivery_and_dashboard_button(notifier):
    from trenddesk.notifications import Notification
    client = Mock()
    client.post.return_value = Response(200, {'ok': True, 'result': {'message_id': 1234}})
    notifier._deliver(client, Notification('<b>ETHUSDT short opened</b>\nSize: 0.13 ETH', silent=True))
    payload = client.post.call_args.kwargs['json']
    assert payload['parse_mode'] == 'HTML'
    assert payload['disable_notification'] is True
    assert payload['text'].startswith('<b>ETHUSDT')
    assert payload['reply_markup'] == {'inline_keyboard': [[{'text': 'Open TrendDesk', 'url': 'https://test.invalid/'}]]}
    assert 'secret-bot-token' not in json.dumps(payload)
    assert notifier.last_delivery['message_id'] == 1234
    assert notifier.last_delivery['timestamp'] > 0


def test_notification_queue_reports_failure_without_network_or_blocking(notifier):
    import queue
    from trenddesk.notifications import Notification
    notifier.queue = queue.Queue(maxsize=1)
    assert notifier.send(Notification('<b>First</b>')) is True
    assert notifier.send(Notification('<b>Second</b>')) is False
    assert notifier.status == 'queue_full'
    assert notifier.queue.qsize() == 1
    notifier.enabled = False
    assert notifier.send(Notification('Ignored')) is False
