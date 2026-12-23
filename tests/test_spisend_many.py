"""spisend_many builds one correct SPI_IOC_MESSAGE(n) call.

The ioctl is replaced by a function that decodes the buffer exactly the way
the kernel's spidev driver would (struct spi_ioc_transfer from
<linux/spi/spidev.h>: 32 bytes each), so no SPI hardware is needed:

    python3 -m unittest discover -s tests
"""
import ctypes
import errno
import struct
import unittest
from unittest import mock

import pifacecommon.spi as spi
import pifacecommon.mcp23s17 as mcp

# struct spi_ioc_transfer: u64 tx, u64 rx, u32 len, u32 speed, u16 delay,
# u8 bits, u8 cs_change, u8 tx_nbits, u8 rx_nbits, u8 word_delay, u8 pad
KERNEL_LAYOUT = struct.Struct("=QQIIHBBBBBB")


def make_device(speed_hz=1000000):
    dev = spi.SPIDevice.__new__(spi.SPIDevice)
    dev.spi_callback = None
    dev.speed_hz = speed_hz
    dev.fd = 7
    return dev


class FakeKernel(object):
    """Stands in for fcntl.ioctl: decodes the message like spidev does."""
    def __init__(self, reply=None):
        self.calls = []
        self.reply = reply

    def __call__(self, fd, request, arg):
        raw = bytes(bytearray(arg))
        count = len(raw) // 32
        transfers = []
        for i in range(count):
            (tx, rx, length, speed, delay, bits, cs_change,
             _a, _b, _c, _d) = KERNEL_LAYOUT.unpack_from(raw, i * 32)
            data = ctypes.string_at(tx, length)
            if self.reply:
                ctypes.memmove(rx, self.reply(data), length)
            transfers.append(dict(data=data, speed=speed, delay=delay,
                                  cs_change=cs_change, len=length))
        self.calls.append((fd, request, transfers))


class AligningKernel(FakeKernel):
    """Like recent spidev: every transfer is rounded up to the DMA alignment
    and the total must fit the bounce buffer, else EMSGSIZE before anything
    is sent."""
    def __init__(self, align=32, bufsiz=4096, **kw):
        super(AligningKernel, self).__init__(**kw)
        self.align, self.bufsiz = align, bufsiz
        self.rejected = 0

    def __call__(self, fd, request, arg):
        raw = bytes(bytearray(arg))
        total = 0
        for i in range(len(raw) // 32):
            length = KERNEL_LAYOUT.unpack_from(raw, i * 32)[2]
            total += -(-length // self.align) * self.align
        if total > self.bufsiz:
            self.rejected += 1
            raise OSError(errno.EMSGSIZE, "Message too long")
        return super(AligningKernel, self).__call__(fd, request, arg)


class SpisendMany(unittest.TestCase):
    def run_send(self, frames, delays=None, **kw):
        kernel = FakeKernel(**kw)
        with mock.patch.object(spi, "ioctl", kernel):
            result = make_device().spisend_many(frames, delays)
        return kernel, result

    def test_struct_is_32_bytes_like_the_kernels(self):
        self.assertEqual(ctypes.sizeof(spi.spi_ioc_transfer), 32)
        self.assertEqual(KERNEL_LAYOUT.size, 32)

    def test_one_system_call_for_many_frames(self):
        frames = [bytes((0x40, 0x13, v)) for v in range(10)]
        kernel, _ = self.run_send(frames)
        self.assertEqual(len(kernel.calls), 1)
        fd, request, transfers = kernel.calls[0]
        self.assertEqual(fd, 7)
        self.assertEqual(request, spi.SPI_IOC_MESSAGE(10))
        self.assertEqual([t["data"] for t in transfers], frames)

    def test_chip_select_released_between_frames_but_not_forced_after_last(self):
        kernel, _ = self.run_send([b"\x40\x13\x01"] * 4)
        flags = [t["cs_change"] for t in kernel.calls[0][2]]
        self.assertEqual(flags, [1, 1, 1, 0])

    def test_speed_and_delays_are_per_transfer(self):
        kernel, _ = self.run_send([b"abc", b"def"], delays=[0, 40])
        t = kernel.calls[0][2]
        self.assertEqual([x["speed"] for x in t], [1000000, 1000000])
        self.assertEqual([x["delay"] for x in t], [0, 40])

    def test_results_come_back_per_frame(self):
        kernel, result = self.run_send(
            [b"\x41\x12\x00", b"\x41\x13\x00"],
            reply=lambda data: bytes(bytearray((0, 0, data[1]))))
        self.assertEqual(result, [b"\x00\x00\x12", b"\x00\x00\x13"])

    def test_long_lists_are_split_into_chunks_in_order(self):
        n = spi.MAX_TRANSFERS_PER_CALL * 2 + 5
        frames = [bytes((1, 2, i % 256)) for i in range(n)]
        kernel, result = self.run_send(frames)
        self.assertEqual([len(c[2]) for c in kernel.calls],
                         [spi.MAX_TRANSFERS_PER_CALL] * 2 + [5])
        sent = [t["data"] for c in kernel.calls for t in c[2]]
        self.assertEqual(sent, frames)
        self.assertEqual(len(result), n)
        # the last frame of every chunk lets go of the chip select
        self.assertTrue(all(c[2][-1]["cs_change"] == 0 for c in kernel.calls))

    def test_empty_list_does_nothing(self):
        kernel, result = self.run_send([])
        self.assertEqual((kernel.calls, result), ([], []))

    def test_mismatched_delays_rejected(self):
        with self.assertRaises(ValueError):
            self.run_send([b"abc"], delays=[1, 2])

    def test_old_single_transfer_path_unchanged(self):
        kernel = FakeKernel(reply=lambda d: d)
        with mock.patch.object(spi, "ioctl", kernel):
            out = make_device().spisend(b"\x40\x13\x55")
        self.assertEqual(out, b"\x40\x13\x55")
        self.assertEqual(kernel.calls[0][1], spi.SPI_IOC_MESSAGE(1))

    def test_mcp23s17_write_many_builds_write_frames(self):
        chip = mcp.MCP23S17.__new__(mcp.MCP23S17)
        chip.spi_callback, chip.speed_hz, chip.fd = None, 100000, 3
        chip.hardware_addr = 2
        kernel = FakeKernel()
        with mock.patch.object(spi, "ioctl", kernel):
            chip.write_many([(0x11, mcp.GPIOB), (0x22, mcp.GPIOB)], [0, 40])
        frames = [t["data"] for t in kernel.calls[0][2]]
        ctrl = chip._get_spi_control_byte(mcp.WRITE_CMD)
        self.assertEqual(frames, [bytes((ctrl, mcp.GPIOB, 0x11)),
                                  bytes((ctrl, mcp.GPIOB, 0x22))])


class KernelLimits(unittest.TestCase):
    def send(self, kernel, n, dev=None):
        dev = dev or make_device()
        frames = [bytes([0x40, 0x13, i & 0xFF]) for i in range(n)]
        with mock.patch.object(spi, "ioctl", kernel):
            result = dev.spisend_many(frames, [i for i in range(n)])
        sent = [t["data"] for c in kernel.calls for t in c[2]]
        return dev, frames, sent, result

    def test_too_long_is_split_and_every_frame_sent_once_in_order(self):
        kernel = AligningKernel(align=32)  # a Pi 1: 128 transfers per call
        dev, frames, sent, result = self.send(kernel, 300)
        self.assertEqual(sent, frames)
        self.assertEqual(len(result), 300)
        self.assertEqual(dev.max_transfers_per_call, 128)

    def test_delays_and_cs_change_survive_the_split(self):
        kernel = AligningKernel(align=32)
        self.send(kernel, 300)
        transfers = [t for c in kernel.calls for t in c[2]]
        self.assertEqual([t["delay"] for t in transfers], list(range(300)))
        for _, _, chunk in kernel.calls:
            self.assertEqual([t["cs_change"] for t in chunk],
                             [1] * (len(chunk) - 1) + [0])

    def test_limit_is_remembered_so_only_the_first_call_is_rejected(self):
        kernel = AligningKernel(align=128)  # 64-bit Pi: 32 per call
        dev, frames, sent, _ = self.send(kernel, 200)
        self.assertEqual(dev.max_transfers_per_call, 32)
        rejected = kernel.rejected
        self.assertGreater(rejected, 0)
        self.send(kernel, 200, dev)
        self.assertEqual(kernel.rejected, rejected)

    def test_callback_sees_each_frame_exactly_once(self):
        seen = []
        dev = make_device()
        dev.spi_callback = seen.append
        kernel = AligningKernel(align=32)
        _, frames, _, _ = self.send(kernel, 300, dev)
        self.assertEqual(seen, frames)

    def test_a_single_frame_that_is_too_long_still_raises(self):
        kernel = AligningKernel(align=32, bufsiz=16)
        with mock.patch.object(spi, "ioctl", kernel):
            with self.assertRaises(OSError) as cm:
                make_device().spisend_many([b"abc"])
        self.assertEqual(cm.exception.errno, errno.EMSGSIZE)

    def test_other_errors_are_not_swallowed(self):
        def boom(fd, request, arg):
            raise OSError(errno.EIO, "I/O error")
        with mock.patch.object(spi, "ioctl", boom):
            with self.assertRaises(OSError):
                make_device().spisend_many([b"abc"] * 3)



if __name__ == "__main__":
    unittest.main()
