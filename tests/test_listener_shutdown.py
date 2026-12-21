"""Tests that PortEventListener starts, delivers events and shuts down.

The real ``watch_port_events`` runs against a FIFO standing in for the GPIO
``value`` file and a fake MCP23S17 chip, so no Raspberry Pi is needed:

    python3 -m unittest discover -s tests
"""
import os
import shutil
import signal
import tempfile
import threading
import time
import unittest
from unittest import mock

import pifacecommon.interrupts as interrupts
import pifacecommon.mcp23s17 as mcp23s17


class _Reg(object):
    def __init__(self, value):
        self.value = value


class FakeChip(object):
    """Quacks like the bits of MCP23S17 that watch_port_events uses.
    Must be a module-level class: events carry the chip through a queue."""
    def __init__(self):
        self.intfa = _Reg(0b00000001)
        self.intcapa = _Reg(0b00000001)


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.fifo = os.path.join(self.tmp, "value")
        os.mkfifo(self.fifo)
        # keep a read/write end open here so the child's open() never blocks
        self.keepalive = os.open(self.fifo, os.O_RDWR)
        self.addCleanup(os.close, self.keepalive)
        p = mock.patch.object(interrupts, "GPIO_INTERRUPT_DEVICE_VALUE",
                              self.fifo)
        p.start()
        self.addCleanup(p.stop)
        self.old_term = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, self.old_term)

    def make_listener(self):
        listener = interrupts.PortEventListener(mcp23s17.GPIOA, FakeChip())
        self.got = threading.Event()
        listener.register(0, interrupts.IODIR_BOTH,
                          lambda event: self.got.set())
        return listener

    def test_event_reaches_callback_and_listener_stops(self):
        listener = self.make_listener()
        listener.activate()
        try:
            time.sleep(0.2)  # let the detector reach epoll
            os.write(self.keepalive, b"1")
            self.assertTrue(self.got.wait(5), "callback never ran")
        finally:
            start = time.time()
            listener.deactivate()
        self.assertLess(time.time() - start, 3)
        self.assertFalse(listener.detector.is_alive())
        self.assertFalse(listener.dispatcher.is_alive())

    def test_deactivate_works_when_parent_ignores_sigterm(self):
        """Regression: a handler installed before activate() is inherited by
        the forked detector, which then ignored SIGTERM, and join() hung."""
        signal.signal(signal.SIGTERM, lambda signum, frame: None)
        listener = self.make_listener()
        listener.activate()
        time.sleep(0.2)
        start = time.time()
        listener.deactivate(timeout=2)
        self.assertLess(time.time() - start, 4)
        self.assertFalse(listener.detector.is_alive())

    def test_deactivate_kills_a_detector_that_will_not_stop(self):
        listener = self.make_listener()
        listener.detector = interrupts._mp.Process(target=_ignore_term_forever)
        listener.activate()
        time.sleep(0.3)  # the child has installed its SIG_IGN
        start = time.time()
        listener.deactivate(timeout=0.5)
        self.assertLess(time.time() - start, 4)
        self.assertFalse(listener.detector.is_alive())

    def test_deactivate_before_activate_does_not_raise(self):
        listener = self.make_listener()
        listener.deactivate(timeout=0.2)

    def test_uses_fork_start_method(self):
        # Python 3.14 defaults to "forkserver", which cannot hand the child
        # the SPI file descriptor.
        if hasattr(interrupts.multiprocessing, "get_context"):
            self.assertEqual(interrupts._mp.get_start_method(), "fork")


def _ignore_term_forever():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(0.1)


if __name__ == "__main__":
    unittest.main()
