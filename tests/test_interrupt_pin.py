"""Tests for finding the interrupt GPIO and for the file wait loops.

These use a fake sysfs tree, so they run anywhere (no Raspberry Pi needed):

    python3 -m unittest discover -s tests
"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

import pifacecommon.interrupts as interrupts


def make_chip(root, name, label, base, ngpio):
    d = os.path.join(root, name)
    os.makedirs(d)
    for fname, value in (("label", label), ("base", base), ("ngpio", ngpio)):
        with open(os.path.join(d, fname), "w") as f:
            f.write("%s\n" % value)


class FindSysfsGpioNumber(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)

    def test_old_kernel_numbers_from_zero(self):
        make_chip(self.root, "gpiochip0", "pinctrl-bcm2835", 0, 54)
        self.assertEqual(interrupts.find_sysfs_gpio_number(25, self.root), 25)

    def test_old_kernel_ancient_label(self):
        make_chip(self.root, "gpiochip0", "bcm2708_gpio", 0, 54)
        self.assertEqual(interrupts.find_sysfs_gpio_number(25, self.root), 25)

    def test_pi4_new_kernel_has_offset(self):
        make_chip(self.root, "gpiochip512", "pinctrl-bcm2711", 512, 58)
        make_chip(self.root, "gpiochip570", "raspberrypi-exp-gpio", 570, 8)
        self.assertEqual(interrupts.find_sysfs_gpio_number(25, self.root), 537)

    def test_pi5_uses_rp1_chip_not_the_other_chips(self):
        make_chip(self.root, "gpiochip512", "gpio-brcmstb@107d508500", 512, 32)
        make_chip(self.root, "gpiochip544", "gpio-brcmstb@107d517c00", 544, 15)
        make_chip(self.root, "gpiochip571", "pinctrl-rp1", 571, 54)
        self.assertEqual(interrupts.find_sysfs_gpio_number(25, self.root), 596)

    def test_chip_too_small_is_skipped(self):
        make_chip(self.root, "gpiochip100", "pinctrl-bcm2835", 100, 10)
        self.assertEqual(interrupts.find_sysfs_gpio_number(25, self.root), 25)

    def test_unreadable_chip_is_skipped(self):
        os.makedirs(os.path.join(self.root, "gpiochip0"))  # no label file
        make_chip(self.root, "gpiochip512", "pinctrl-bcm2711", 512, 58)
        self.assertEqual(interrupts.find_sysfs_gpio_number(25, self.root), 537)

    def test_no_sysfs_falls_back_to_bcm_number(self):
        missing = os.path.join(self.root, "nope")
        self.assertEqual(interrupts.find_sysfs_gpio_number(25, missing), 25)

    def test_env_override(self):
        with mock.patch.dict(os.environ,
                             {interrupts.GPIO_INTERRUPT_ENV_VAR: "600"}):
            self.assertEqual(interrupts._get_gpio_interrupt_pin(), 600)


class WaitLoops(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = mock.patch.object(interrupts, "FILE_IO_TIMEOUT", 0.2)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_wait_times_out_without_spinning(self):
        real_open = open
        attempts = []

        def counting_open(path, *a, **k):
            attempts.append(path)
            return real_open(path, *a, **k)

        with mock.patch("builtins.open", counting_open):
            with self.assertRaises(interrupts.Timeout):
                interrupts.wait_until_file_exists(
                    os.path.join(self.tmp, "never"))
        # 0.2s at 10ms per retry is ~20 attempts; a busy loop would be
        # thousands.
        self.assertLess(len(attempts), 60)
        self.assertGreater(len(attempts), 2)

    def test_wait_returns_when_file_appears(self):
        path = os.path.join(self.tmp, "value")
        import threading
        threading.Timer(0.05, lambda: open(path, "w").close()).start()
        interrupts.wait_until_file_exists(path)  # must not raise

    def test_edge_timeout_raises_instead_of_silently_returning(self):
        missing = os.path.join(self.tmp, "gpioX", "edge")
        with mock.patch.object(interrupts, "GPIO_INTERRUPT_DEVICE_EDGE",
                               missing):
            with self.assertRaises(interrupts.Timeout):
                interrupts.set_gpio_interrupt_edge("falling")

    def test_edge_written(self):
        edge = os.path.join(self.tmp, "edge")
        open(edge, "w").close()
        with mock.patch.object(interrupts, "GPIO_INTERRUPT_DEVICE_EDGE", edge):
            interrupts.set_gpio_interrupt_edge("rising")
        with open(edge) as f:
            self.assertEqual(f.read(), "rising")

    def test_enable_failure_is_reported_as_enable_exception(self):
        with mock.patch.object(interrupts, "bring_gpio_interrupt_into_userspace",
                               side_effect=interrupts.Timeout("slow")):
            dev = interrupts.GPIOInterruptDevice()
            with self.assertRaises(interrupts.InterruptEnableException):
                dev.gpio_interrupts_enable()


if __name__ == "__main__":
    unittest.main()
