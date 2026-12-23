import posix
import ctypes
import errno
from fcntl import ioctl
from .linux_spi_spidev import spi_ioc_transfer, SPI_IOC_MESSAGE


SPIDEV = '/dev/spidev'
SPI_HELP_LINK = "http://piface.github.io/pifacecommon/installation.html" \
    "#enable-the-spi-module"


# The most transfers spisend_many tries to put in one SPI_IOC_MESSAGE call.
# The kernel's own limit is lower and depends on the system; see
# SPIDevice.max_transfers_per_call, which adapts to it.
MAX_TRANSFERS_PER_CALL = 256


class SPIInitError(Exception):
    pass


class SPIDevice(object):
    """An SPI Device at /dev/spi<bus>.<chip_select>."""
    def __init__(self, bus=0, chip_select=0, spi_callback=None, speed_hz=100000):
        """Initialises the SPI device file descriptor.

        :param bus: The SPI device bus number
        :type bus: int
        :param chip_select: The SPI device chip_select number
        :param chip_select: int
        :raises: InitError
        """
        self.bus = bus
        self.chip_select = chip_select
        self.spi_callback = spi_callback
        self.speed_hz = speed_hz
        self.fd = None
        spi_device = "%s%d.%d" % (SPIDEV, self.bus, self.chip_select)
        self.open_fd(spi_device)

    # def __del__(self):
    #     if self.fd is not None:
    #         self.close_fd()

    def open_fd(self, spi_device):
        try:
            self.fd = posix.open(spi_device, posix.O_RDWR)
        except OSError as e:
            raise SPIInitError(
                "I can't see %s. Have you enabled the SPI module? (%s)"
                % (spi_device, SPI_HELP_LINK)
            )  # from e  # from is only available in Python 3

    def close_fd(self):
        posix.close(self.fd)
        self.fd = None

    def spisend(self, bytes_to_send):
        """Sends bytes via the SPI bus.

        :param bytes_to_send: The bytes to send on the SPI device.
        :type bytes_to_send: bytes
        :returns: bytes -- returned bytes from SPI device
        :raises: InitError
        """
        # make some buffer space to store reading/writing
        wbuffer = ctypes.create_string_buffer(bytes_to_send,
                                              len(bytes_to_send))
        rbuffer = ctypes.create_string_buffer(len(bytes_to_send))

        # create the spi transfer struct
        transfer = spi_ioc_transfer(
            tx_buf=ctypes.addressof(wbuffer),
            rx_buf=ctypes.addressof(rbuffer),
            len=ctypes.sizeof(wbuffer),
            speed_hz=ctypes.c_uint32(self.speed_hz)
        )

        if self.spi_callback is not None:
            self.spi_callback(bytes_to_send)
        # send the spi command
        ioctl(self.fd, SPI_IOC_MESSAGE(1), transfer)
        return ctypes.string_at(rbuffer, ctypes.sizeof(rbuffer))

    def spisend_many(self, frames, delays=None):
        """Sends several short frames in as few system calls as possible.

        Each frame is a separate SPI transaction: the chip select is released
        between frames, exactly as if :meth:`spisend` had been called once per
        frame. The point is speed: every call into the kernel from Python
        costs a lot of CPU on a slow Raspberry Pi, and this makes one call for
        up to ``max_transfers_per_call`` frames instead of one each.

        :param frames: The frames to send, in order.
        :type frames: list of bytes
        :param delays: Microseconds to wait after each frame (before the
            chip select is released), same length as frames. Optional.
        :type delays: list of int
        :returns: list of bytes -- what the SPI device sent back for each frame
        """
        frames = [bytes(f) for f in frames]
        if delays is None:
            delays = [0] * len(frames)
        if len(delays) != len(frames):
            raise ValueError("delays must have one entry per frame")
        return self._send_in_chunks(frames, delays)

    def _send_in_chunks(self, frames, delays):
        received = []
        start = 0
        while start < len(frames):
            # re-read each time: _spisend_chunk lowers it if the kernel
            # says a call was too big
            step = self.max_transfers_per_call
            received.extend(self._spisend_chunk(frames[start:start + step],
                                                delays[start:start + step]))
            start += step
        return received

    #: Most transfers sent in one system call. spidev limits the total size
    #: of a call to its buffer (4096 bytes by default) and recent kernels
    #: round every transfer up to the DMA alignment (32 bytes on a Pi 1,
    #: 128 on 64-bit Pis), so three-byte frames use up that buffer far
    #: sooner than their length suggests. The right figure depends on the
    #: kernel, so this starts optimistic and is lowered the first time the
    #: kernel answers EMSGSIZE.
    max_transfers_per_call = MAX_TRANSFERS_PER_CALL

    def _spisend_chunk(self, frames, delays):
        count = len(frames)
        if count == 0:
            return []
        wbuffer = ctypes.create_string_buffer(b"".join(frames))
        rbuffer = ctypes.create_string_buffer(len(wbuffer.raw))
        transfers = (spi_ioc_transfer * count)()
        offset = 0
        for i, frame in enumerate(frames):
            transfers[i].tx_buf = ctypes.addressof(wbuffer) + offset
            transfers[i].rx_buf = ctypes.addressof(rbuffer) + offset
            transfers[i].len = len(frame)
            transfers[i].speed_hz = self.speed_hz
            transfers[i].delay_usecs = delays[i]
            # deselect the chip between frames; on the last one, 0 lets go too
            transfers[i].cs_change = 1 if i < count - 1 else 0
            offset += len(frame)
        try:
            ioctl(self.fd, SPI_IOC_MESSAGE(count), transfers)
        except OSError as error:
            if error.errno != errno.EMSGSIZE or count == 1:
                raise
            # spidev checks the whole message before it sends any of it, so
            # nothing has gone out: split it in two and remember the size.
            # The limit is bufsiz / alignment, a power of two in practice,
            # so use the largest power of two below the failed size.
            self.max_transfers_per_call = 1 << ((count - 1).bit_length() - 1)
            return self._send_in_chunks(frames, delays)
        if self.spi_callback is not None:
            for frame in frames:
                self.spi_callback(frame)
        raw = ctypes.string_at(rbuffer, offset)
        result, offset = [], 0
        for frame in frames:
            result.append(raw[offset:offset + len(frame)])
            offset += len(frame)
        return result
