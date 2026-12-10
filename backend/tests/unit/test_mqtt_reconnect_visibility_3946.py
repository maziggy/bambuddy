"""A printer whose MQTT connection does not come back says why (#3946).

paho retries a lost connection on its own and reports a failed attempt to
nobody, so after some drops the log went silent until a restart."""

import socket
import threading
import time

import paho.mqtt.client as mqtt

from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.utils.paho_teardown import retire_paho_client


def _printer():
    return BambuMQTTClient(ip_address="127.0.0.1", serial_number="SN3946", access_code="12345678", model="X2D")


def _fail(printer, error):
    """Call the handler the way paho does: inside its ``except OSError``."""
    try:
        raise error
    except OSError:
        printer._on_connect_fail(None, None)


def _attempt_lines(caplog):
    return [r for r in caplog.records if "MQTT reconnect attempt failed" in r.getMessage()]


class TestFailedAttemptsAreLogged:
    def test_first_failure_is_logged_with_its_error(self, caplog):
        printer = _printer()
        with caplog.at_level("INFO", logger="backend.app.services.bambu_mqtt"):
            _fail(printer, ConnectionRefusedError(61, "Connection refused"))
        lines = _attempt_lines(caplog)
        assert len(lines) == 1
        assert "ConnectionRefusedError" in lines[0].getMessage()
        assert "(1 so far)" in lines[0].getMessage()
        # A printer that is switched off fails every attempt; not a warning.
        assert lines[0].levelname == "INFO"

    def test_later_failures_are_summarised_not_repeated(self, caplog):
        printer = _printer()
        with caplog.at_level("INFO", logger="backend.app.services.bambu_mqtt"):
            for _ in range(5):
                _fail(printer, TimeoutError("timed out"))
        assert len(_attempt_lines(caplog)) == 1
        assert printer._connect_failures == 5

    def test_logged_again_after_the_interval(self, caplog):
        printer = _printer()
        with caplog.at_level("INFO", logger="backend.app.services.bambu_mqtt"):
            _fail(printer, TimeoutError("timed out"))
            _fail(printer, TimeoutError("timed out"))
            printer._connect_fail_logged_at -= BambuMQTTClient.CONNECT_FAIL_LOG_INTERVAL + 1
            _fail(printer, TimeoutError("timed out"))
        lines = _attempt_lines(caplog)
        assert len(lines) == 2
        assert "(3 so far)" in lines[1].getMessage()

    def test_a_successful_connect_ends_the_outage(self, caplog):
        printer = _printer()
        _fail(printer, TimeoutError("timed out"))
        _fail(printer, TimeoutError("timed out"))
        printer._on_connect(mqtt.Client(mqtt.CallbackAPIVersion.VERSION2), None, {}, 0)
        assert printer._connect_failures == 0
        caplog.clear()
        with caplog.at_level("INFO", logger="backend.app.services.bambu_mqtt"):
            _fail(printer, TimeoutError("timed out"))
        lines = _attempt_lines(caplog)
        assert len(lines) == 1
        assert "(1 so far)" in lines[0].getMessage()


class TestRealPahoReportsTheFailure:
    def test_paho_hands_a_refused_reconnect_to_the_client(self, caplog):
        """paho calls on_connect_fail from inside its except, so the error the
        handler reads is the real one."""
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        printer = _printer()
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.on_connect_fail = printer._on_connect_fail
        client.reconnect_delay_set(min_delay=1, max_delay=1)
        with caplog.at_level("INFO", logger="backend.app.services.bambu_mqtt"):
            client.connect_async("127.0.0.1", port)
            client.loop_start()
            try:
                deadline = time.monotonic() + 10
                while not _attempt_lines(caplog) and time.monotonic() < deadline:
                    time.sleep(0.05)
            finally:
                client.loop_stop()
        lines = _attempt_lines(caplog)
        assert lines, "paho did not report the failed attempt"
        assert "ConnectionRefusedError" in lines[0].getMessage()

    def test_connect_registers_the_handler(self, monkeypatch):
        printer = _printer()
        monkeypatch.setattr(mqtt.Client, "loop_start", lambda self: None)
        monkeypatch.setattr(mqtt.Client, "connect_async", lambda self, *a, **k: None)
        printer.connect()
        assert printer._client.on_connect_fail == printer._on_connect_fail

    def test_retiring_a_client_clears_the_handler(self):
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.on_connect_fail = lambda *a: None
        retire_paho_client(client, "SN3946")
        assert client.on_connect_fail is None


class TestNetworkThreadAlive:
    def test_no_client(self):
        printer = _printer()
        printer._client = None
        assert printer.network_thread_alive() is False

    def test_client_without_a_thread(self):
        printer = _printer()
        printer._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        assert printer.network_thread_alive() is False

    def test_running_and_ended_thread(self):
        printer = _printer()
        printer._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        stop = threading.Event()
        thread = threading.Thread(target=stop.wait, daemon=True)
        thread.start()
        printer._client._thread = thread
        assert printer.network_thread_alive() is True
        stop.set()
        thread.join(5)
        assert printer.network_thread_alive() is False
