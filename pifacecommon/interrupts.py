import os
import threading
import multiprocessing
import select
import signal
import time
import errno
from .core import get_bit_num
import pifacecommon.mcp23s17


# interrupts
IODIR_FALLING_EDGE = IODIR_ON = 0
IODIR_RISING_EDGE = IODIR_OFF = 1
IODIR_BOTH = None
# IN_EVENT_DIR_OFF = INPUT_DIRECTION_OFF = 1
# IN_EVENT_DIR_BOTH = INPUT_DIRECTION_BOTH = None

# The PiFace interrupt line is wired to BCM GPIO 25 on the Raspberry Pi header.
GPIO_INTERRUPT_BCM_PIN = 25

# Where the kernel exposes GPIO to userspace. (A variable so tests can point
# it at a fake tree.)
GPIO_SYSFS_ROOT = "/sys/class/gpio"

# Set this environment variable to force the sysfs GPIO number to use, e.g.
# PIFACE_INTERRUPT_GPIO=537, if automatic detection ever gets it wrong.
GPIO_INTERRUPT_ENV_VAR = "PIFACE_INTERRUPT_GPIO"

# Labels of the gpiochips that drive the Raspberry Pi 40-pin header.
_HEADER_GPIOCHIP_LABELS = (
    "pinctrl-bcm",  # pinctrl-bcm2835, pinctrl-bcm2711, ...
    "pinctrl-rp1",  # Raspberry Pi 5
    "bcm2835",
    "bcm2708",
    "bcm2709",
)


def _read_text(path):
    with open(path) as f:
        return f.read().strip()


def find_sysfs_gpio_number(bcm_pin, sysfs_root=None):
    """Returns the number to use in /sys/class/gpio for a BCM GPIO number.

    Older kernels number the header GPIOs from 0, so BCM 25 is gpio25. Since
    Linux 6.x the header's gpiochip has a base offset (for example 512), so
    BCM 25 is gpio537 (and the offset differs between Pi models). The right
    number is the base of the gpiochip that drives the header plus the BCM
    number.

    :param bcm_pin: The BCM GPIO number.
    :type bcm_pin: int
    :param sysfs_root: Override the sysfs GPIO directory (for testing).
    :type sysfs_root: string
    :returns: int -- the number to write to the sysfs ``export`` file.
    """
    root = sysfs_root or GPIO_SYSFS_ROOT
    try:
        names = sorted(n for n in os.listdir(root)
                       if n.startswith("gpiochip"))
    except OSError:
        return bcm_pin  # no sysfs GPIO here; nothing better to offer

    for name in names:
        try:
            label = _read_text(os.path.join(root, name, "label"))
            base = int(_read_text(os.path.join(root, name, "base")))
            ngpio = int(_read_text(os.path.join(root, name, "ngpio")))
        except (OSError, ValueError):
            continue
        if bcm_pin < ngpio and label.startswith(_HEADER_GPIOCHIP_LABELS):
            return base + bcm_pin
    return bcm_pin


def _get_gpio_interrupt_pin():
    override = os.environ.get(GPIO_INTERRUPT_ENV_VAR)
    if override:
        return int(override)
    return find_sysfs_gpio_number(GPIO_INTERRUPT_BCM_PIN)


# The sysfs GPIO number of the interrupt line (what gets exported).
GPIO_INTERRUPT_PIN = _get_gpio_interrupt_pin()
GPIO_INTERRUPT_DEVICE = "%s/gpio%d" % (GPIO_SYSFS_ROOT, GPIO_INTERRUPT_PIN)
GPIO_INTERRUPT_DEVICE_EDGE = '%s/edge' % GPIO_INTERRUPT_DEVICE
GPIO_INTERRUPT_DEVICE_VALUE = '%s/value' % GPIO_INTERRUPT_DEVICE
GPIO_EXPORT_FILE = "%s/export" % GPIO_SYSFS_ROOT
GPIO_UNEXPORT_FILE = "%s/unexport" % GPIO_SYSFS_ROOT

# max seconds to wait for file I/O (when enabling interrupts)
FILE_IO_TIMEOUT = 1
FILE_IO_RETRY_DELAY = 0.01  # seconds between retries

READY_FOR_EVENTS = "ready for events"

# deboucing
DEFAULT_SETTLE_TIME = 0.020  # 20ms


# The detector runs in a child process that inherits the SPI file descriptor,
# so it must be *forked*. Python 3.14 changed the default start method on
# Linux to "forkserver", which would not work here, so ask for fork explicitly
# (Python 2 only has fork).
if hasattr(multiprocessing, "get_context"):
    _mp = multiprocessing.get_context("fork")
else:
    _mp = multiprocessing

# seconds to wait for the detector/dispatcher to stop in deactivate()
DEACTIVATE_TIMEOUT = 2


class Timeout(Exception):
    pass


class InterruptEnableException(Exception):
    pass


class InterruptEvent(object):
    """An interrupt event containting the interrupt flag and capture register
    values, the chip object from which the interrupt occured and a timestamp.
    """
    def __init__(
            self, interrupt_flag, interrupt_capture, chip, timestamp):
        self.interrupt_flag = interrupt_flag
        self.interrupt_capture = interrupt_capture
        self.chip = chip
        self.timestamp = timestamp

    def __str__(self):
        s = "interrupt_flag:    {flag}\n" \
            "interrupt_capture: {capture}\n" \
            "pin_num:           {pin_num}\n" \
            "direction:         {direction}\n" \
            "chip:              {chip}\n" \
            "timestamp:         {timestamp}"
        return s.format(flag=bin(self.interrupt_flag),
                        capture=bin(self.interrupt_capture),
                        pin_num=self.pin_num,
                        direction=self.direction,
                        chip=self.chip,
                        timestamp=self.timestamp)

    @property
    def pin_num(self):
        return get_bit_num(self.interrupt_flag)

    @property
    def direction(self):
        return (self.interrupt_flag & self.interrupt_capture) >> self.pin_num


class FunctionMap(object):
    """Maps something to a callback function.
    (This is an abstract class, you must implement a SomethingFunctionMap).
    """
    def __init__(self, callback, settle_time=None):
        self.callback = callback
        self.settle_time = settle_time


class PinFunctionMap(FunctionMap):
    """Maps an IO pin and a direction to callback function."""
    def __init__(self, pin_num, direction, callback, settle_time):
        self.pin_num = pin_num
        self.direction = direction
        super(PinFunctionMap, self).__init__(callback, settle_time)

    def __str__(self):
        s = "Pin num:  {pin_num}\n" \
            "Direction:{direction}\n"
        return s.format(pin_num=self.pin_num,
                        direction=self.direction)


class EventQueue(object):
    """Stores events in a queue."""
    def __init__(self, pin_function_maps):
        super(EventQueue, self).__init__()
        self.last_event_time = [0]*8  # last event time on each pin
        self.pin_function_maps = pin_function_maps
        self.queue = _mp.Queue()

    def add_event(self, event):
        """Adds events to the queue. Will ignore events that occur before the
        settle time for that pin/direction. Such events are assumed to be
        bouncing.
        """
        # print("Trying to add event:")
        # print(event)
        # find out the pin settle time
        for pin_function_map in self.pin_function_maps:
            if _event_matches_pin_function_map(event, pin_function_map):
            # if pin_function_map.pin_num == event.pin_num and (
            #         pin_function_map.direction == event.direction or
            #         pin_function_map.direction == IODIR_BOTH):
                pin_settle_time = pin_function_map.settle_time
                # print("EventQueue: Found event in map.")
                break
        else:
            # Couldn't find event in map, don't bother adding it to the queue
            # print("EventQueue: Couldn't find event in map:")
            # for pin_function_map in self.pin_function_maps:
            #     print(pin_function_map)
            return

        threshold_time = self.last_event_time[event.pin_num] + pin_settle_time
        if event.timestamp > threshold_time:
            self.put(event)
            self.last_event_time[event.pin_num] = event.timestamp

    def put(self, thing):
        self.queue.put(thing)

    def get(self):
        return self.queue.get()


class PortEventListener(object):
    """Listens for port events and calls the registered functions.

    >>> def print_flag(event):
    ...     print(event.interrupt_flag)
    ...
    >>> port = pifacecommon.mcp23s17.GPIOA
    >>> listener = pifacecommon.interrupts.PortEventListener(port)
    >>> listener.register(0, pifacecommon.interrupts.IODIR_ON, print_flag)
    >>> listener.activate()
    """

    TERMINATE_SIGNAL = "astalavista"

    def __init__(self, port, chip, return_after_kbdint=True, daemon=False):
        self.port = port
        self.chip = chip
        self.pin_function_maps = list()
        self.event_queue = EventQueue(self.pin_function_maps)
        self.detector = _mp.Process(
            target=watch_port_events,
            args=(
                self.port,
                self.chip,
                self.pin_function_maps,
                self.event_queue,
                return_after_kbdint))
        self.detector.daemon = daemon
        self.dispatcher = threading.Thread(
            target=handle_events,
            args=(
                self.pin_function_maps,
                self.event_queue,
                _event_matches_pin_function_map,
                PortEventListener.TERMINATE_SIGNAL))
        self.dispatcher.daemon = daemon

    def register(self, pin_num, direction, callback,
                 settle_time=DEFAULT_SETTLE_TIME):
        """Registers a pin number and direction to a callback function.

        :param pin_num: The pin pin number.
        :type pin_num: int
        :param direction: The event direction
            (use: IODIR_ON/IODIR_OFF/IODIR_BOTH)
        :type direction: int
        :param callback: The function to run when event is detected.
        :type callback: function
        :param settle_time: Time within which subsequent events are ignored.
        :type settle_time: int
        """
        self.pin_function_maps.append(
            PinFunctionMap(pin_num, direction, callback, settle_time))

    def deregister(self, pin_num=None, direction=None):
        """De-registers callback functions

        :param pin_num: The pin number. If None then all functions are de-registered
        :type pin_num: int
        :param direction: The event direction. If None then all functions for the
                          given pin are de-registered
        :type direction:int
        """
        to_delete = []
        for i, function_map in enumerate(self.pin_function_maps):
            if ( pin_num == None
                 or ( function_map.pin_num == pin_num
                      and ( direction == None
                            or function_map.direction == direction ) ) ):
                to_delete.append(i)
        for i in reversed(to_delete):
            del self.pin_function_maps[i]

    def activate(self):
        """When activated the :class:`PortEventListener` will run callbacks
        associated with pins/directions.
        """
        self.detector.start()
        self.dispatcher.start()

    def deactivate(self, timeout=DEACTIVATE_TIMEOUT):
        """When deactivated the :class:`PortEventListener` will not run
        anything.

        Never blocks for longer than about ``timeout`` seconds per step: if
        the detector process ignores SIGTERM it is killed.

        :param timeout: Seconds to wait for each part to stop.
        :type timeout: float
        """
        self.event_queue.put(self.TERMINATE_SIGNAL)
        if self.dispatcher.ident is not None:  # i.e. it was started
            self.dispatcher.join(timeout)
        if self.detector.pid is not None:  # i.e. it was started
            self.detector.terminate()
            self.detector.join(timeout)
            if self.detector.is_alive():
                os.kill(self.detector.pid, signal.SIGKILL)
                self.detector.join(timeout)


class GPIOInterruptDevice(object):
    """A device that interrupts using the GPIO pins."""
    def gpio_interrupts_enable(self):
        """Enables GPIO interrupts."""
        try:
            bring_gpio_interrupt_into_userspace()
            set_gpio_interrupt_edge()
        except Timeout as e:
            raise InterruptEnableException(
                "There was an error bringing gpio%d into userspace. %s" %
                (GPIO_INTERRUPT_PIN, e)
            )

    def gpio_interrupts_disable(self):
        """Disables gpio interrupts."""
        set_gpio_interrupt_edge('none')
        deactivate_gpio_interrupt()


def _event_matches_pin_function_map(event, pin_function_map):
    # print("pin num", event.pin_num, pin_function_map.pin_num)
    # print("direction", event.direction, pin_function_map.direction)
    pin_match = event.pin_num == pin_function_map.pin_num
    direction_match = pin_function_map.direction is None
    direction_match |= event.direction == pin_function_map.direction
    return pin_match and direction_match


def watch_port_events(port, chip, pin_function_maps, event_queue,
                      return_after_kbdint=False):
    """Waits for a port event. When a port event occurs it is placed onto the
    event queue.

    :param port: The port we are waiting for interrupts on (GPIOA/GPIOB).
    :type port: int
    :param chip: The chip we are waiting for interrupts on.
    :type chip: :class:`pifacecommon.mcp23s17.MCP23S17`
    :param pin_function_maps: A list of classes that have inheritted from
        :class:`FunctionMap` objects describing what to do with events.
    :type pin_function_maps: list
    :param event_queue: A queue to put events on.
    :type event_queue: :py:class:`multiprocessing.Queue`
    """
    # This process is forked from the main program, so it inherits any signal
    # handlers the program has installed (e.g. a Ctrl-C handler that just sets
    # a flag). Those would stop this process from ever being terminated, which
    # made deactivate() hang forever. Start from the defaults instead.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.default_int_handler)

    # set up epoll
    gpio25 = open(GPIO_INTERRUPT_DEVICE_VALUE, 'r')  # change to use 'with'?
    epoll = select.epoll()
    epoll.register(gpio25, select.EPOLLIN | select.EPOLLET)

    while True:
        # wait here until input
        try:
            events = epoll.poll()
        except KeyboardInterrupt as e:
            if return_after_kbdint:
                return
            else:
                raise e
        except IOError as e:
            # ignore "Interrupted system call" error.
            # I don't really like this solution. Ignoring problems is bad!
            if e.errno != errno.EINTR:
                raise

        # find out where the interrupt came from and put it on the event queue
        if port == pifacecommon.mcp23s17.GPIOA:
            interrupt_flag = chip.intfa.value
        else:
            interrupt_flag = chip.intfb.value

        if interrupt_flag == 0:
            continue  # The interrupt has not been flagged on this board
        else:
            if port == pifacecommon.mcp23s17.GPIOA:
                interrupt_capture = chip.intcapa.value
            else:
                interrupt_capture = chip.intcapb.value
            event_queue.add_event(InterruptEvent(
                interrupt_flag, interrupt_capture, chip, time.time()))

    epoll.close()


def handle_events(
        function_maps, event_queue, event_matches_function_map,
        terminate_signal):
    """Waits for events on the event queue and calls the registered functions.

    :param function_maps: A list of classes that have inheritted from
        :class:`FunctionMap` objects describing what to do with events.
    :type function_maps: list
    :param event_queue: A queue to put events on.
    :type event_queue: :py:class:`multiprocessing.Queue`
    :param event_matches_function_map: A function that determines if the given
        event and :class:`FunctionMap` match.
    :type event_matches_function_map: function
    :param terminate_signal: The signal that, when placed on the event queue,
        causes this function to exit.
    """
    while True:
        # print("HANDLE: Waiting for events!")
        event = event_queue.get()
        # print("HANDLE: It's an event!")
        if event == terminate_signal:
            return
        # if matching get the callback function, else function is None
        functions = map(
            lambda fm: fm.callback
            if event_matches_function_map(event, fm) else None,
            function_maps)
        # reduce to just the callback functions (remove None)
        # TODO: I think this can just be filter(None, functions)
        functions = filter(lambda f: f is not None, functions)

        for function in functions:
            function(event)


# def clear_interrupts(port):
#     """Clears the interrupt flags by 'read'ing the capture register
#     on all boards.
#     """
#     intcap = INTCAPA if port == GPIOA else INTCAPB
#     for i in range(MAX_BOARDS):
#         read(intcap, i)


# def enable_interrupts(port, pin_map=0xff, hardware_addrs=range(MAX_BOARDS)):
#     """Enables interrupts on the port specified. A pin map can be given to
#     only enable interrupts on some pins. A list of board numbers can also be
#     given to only enable the interrupts on some boards.

#     :param port: The port to enable interrupts on
#         (pifacecommon.core.GPIOA, pifacecommon.core.GPIOB)
#     :type port: int
#     :param pin_map: The pins to enable interrupts on
#     :type pin_map: int
#     :param hardware_addrs: The boards to enable interrupts on.
#     :type hardware_addrs: list
#     """
#     # enable interrupts
#     int_enable_port = GPINTENA if port == GPIOA else GPINTENB
#     for board_index in hardware_addrs:
#         write(pin_map, int_enable_port, board_index)

#     try:
#         bring_gpio_interrupt_into_userspace()
#         set_gpio_interrupt_edge()
#     except Timeout as e:
#         raise InterruptEnableException(
#             "There was an error bringing gpio%d into userspace. %s" %
#             (GPIO_INTERRUPT_PIN, e.message)
#         )


def bring_gpio_interrupt_into_userspace():  # activate gpio interrupt
    """Bring the interrupt pin on the GPIO into Linux userspace."""
    try:
        # is it already there?
        with open(GPIO_INTERRUPT_DEVICE_VALUE):
            return
    except IOError:
        # no, bring it into userspace
        with open(GPIO_EXPORT_FILE, 'w') as export_file:
            export_file.write(str(GPIO_INTERRUPT_PIN))

        wait_until_file_exists(GPIO_INTERRUPT_DEVICE_VALUE)


def deactivate_gpio_interrupt():
    """Remove the GPIO interrupt pin from Linux userspace."""
    with open(GPIO_UNEXPORT_FILE, 'w') as unexport_file:
        unexport_file.write(str(GPIO_INTERRUPT_PIN))


def set_gpio_interrupt_edge(edge='falling'):
    """Set the interrupt edge on the userspace GPIO pin.

    Right after the pin is exported the ``edge`` file can exist before udev
    has made it writable, so keep trying (politely) for a short while.

    :param edge: The interrupt edge ('none', 'falling', 'rising').
    :type edge: string
    :raises: :class:`Timeout` if the edge file never becomes writable.
    """
    # we're only interested in the falling edge (1 -> 0)
    time_limit = time.time() + FILE_IO_TIMEOUT
    while True:
        try:
            with open(GPIO_INTERRUPT_DEVICE_EDGE, 'w') as gpio_edge:
                gpio_edge.write(edge)
                return
        except IOError as e:
            if time.time() >= time_limit:
                raise Timeout(
                    "Could not set the edge on %s: %s" %
                    (GPIO_INTERRUPT_DEVICE_EDGE, e))
        time.sleep(FILE_IO_RETRY_DELAY)


def wait_until_file_exists(filename):
    """Wait until a file exists.

    :param filename: The name of the file to wait for.
    :type filename: string
    :raises: :class:`Timeout` if the file does not appear in time.
    """
    time_limit = time.time() + FILE_IO_TIMEOUT
    while True:
        try:
            with open(filename):
                return
        except IOError:
            if time.time() >= time_limit:
                raise Timeout("Waiting too long for %s." % filename)
        time.sleep(FILE_IO_RETRY_DELAY)


# def disable_interrupts(port):
#     """Disables interrupts for all pins on the port specified.

#     :param port: The port to enable interrupts on
#         (pifacecommon.core.GPIOA, pifacecommon.core.GPIOB)
#     :type port: int
#     """
#     # neither edgez
#     with open(GPIO_INTERRUPT_DEVICE_EDGE, 'w') as gpio25edge:
#         gpio25edge.write('none')

#     # remove the pin from userspace
#     with open(GPIO_UNEXPORT_FILE, 'w') as unexport_file:
#         unexport_file.write(str(GPIO_INTERRUPT_PIN))

#     # disable the interrupt
#     int_enable_port = GPINTENA if port == GPIOA else GPINTENB
#     for board_index in range(MAX_BOARDS):
#         write(0, int_enable_port, board_index)
