pifacecommon
============

Common functions for interacting with PiFace products.


Documentation
=============

[http://pifacecommon.readthedocs.org/](http://pifacecommon.readthedocs.org/)

You can also find the documentation installed at:

    /usr/share/doc/python3-pifacecommon/

Install
=======

This is a fork of [piface/pifacecommon](https://github.com/piface/pifacecommon)
that works on current Raspberry Pi OS and Python (see "Changes from upstream"
below). Enable SPI first:

    $ sudo raspi-config        # Interface Options -> SPI -> Yes

then install straight from GitHub (`git` must be installed):

    $ sudo pip3 install git+https://github.com/Trotter73/pifacecommon

If pip refuses with an "externally-managed-environment" error, use a
virtualenv instead (or, on a Pi that only runs one application, remove
`/usr/lib/python3.*/EXTERNALLY-MANAGED`):

    $ python3 -m venv --system-site-packages ~/piface-venv
    $ ~/piface-venv/bin/pip install git+https://github.com/Trotter73/pifacecommon

To update to the latest commit:

    $ sudo pip3 install --upgrade --force-reinstall --no-deps git+https://github.com/Trotter73/pifacecommon

Most people want [pifacecad](https://github.com/Trotter73/pifacecad) or the
PiFace Digital library, which pull this in for you as a dependency. Python 2 is
no longer supported.

Changes from upstream
=====================

Nothing has been removed or renamed, so programs written for the upstream
library keep working.

- **Interrupt pin.** The GPIO number for the PiFace interrupt (BCM 25) is found
  at run time. Kernel 6.x moved the sysfs numbering (BCM 25 is gpio537 on a Pi 4
  and gpio596 on a Pi 5), so button and input events stopped arriving. If
  detection ever gets it wrong, set `PIFACE_INTERRUPT_GPIO` to the number.
- **`PortEventListener.deactivate()` no longer hangs** (and so Ctrl-C works).
  The detector process resets its signal handlers and is killed if it does not
  stop within a timeout. It uses the `fork` start method explicitly, because
  Python 3.14 changed the default. `set_gpio_interrupt_edge` now raises
  `Timeout` if the pin never appears, instead of waiting forever.
- **Packaging.** Built with `pyproject.toml` and setuptools, because `distutils`
  was removed in Python 3.12.
- **Batched SPI writes.** Every call into the kernel costs a lot of CPU on a
  slow Pi. `SPIDevice.spisend_many(frames, delays=None)` and
  `MCP23S17.write_many([(data, address), ...], delays=None)` send many frames in
  one system call. Each frame is still its own SPI transaction (chip select is
  released between them), and `delays` are microseconds to wait after each frame.
  They are used by pifacecad, where they cut the CPU time to redraw a
  16-character LCD row on an original Pi B from about 187 ms to about 35 ms. See
  the pifacecad README.

  The kernel limits how much one call may carry, and recent kernels round every
  transfer up to the DMA alignment (32 bytes on a Pi 1, 128 on 64-bit Pis) when
  checking that against a 4096 byte buffer. `spisend_many` therefore adapts: if
  the kernel answers `EMSGSIZE` ("Message too long") it drops to the largest
  power of two below the size that failed, remembers it in
  `max_transfers_per_call`, and resends in smaller batches.
  The kernel checks the whole message before sending any of it, so a retry
  cannot repeat frames.

Run the tests with:

    $ python3 -m unittest discover -s tests

