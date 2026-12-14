"""Reset a Cortex-M target through its DAPLink probe, selected by unique ID.

Replaces `openocd ... -c "adapter serial <id>" -c "reset run"` on Linux:
OpenOCD 0.12.0 (the Ubuntu package) aborts with "buffer overflow detected"
whenever `adapter serial` is given for a HID-only CMSIS-DAP probe such as
the ADICUP3029's DAPLink, and its `adapter usb location` is ignored for HID
probes -- so with two boards plugged in it cannot be told which one to
reset. The probe's own DAP_ResetTarget command isn't implemented by this
DAPLink firmware (it answers "not executed"), and a serial break doesn't
reset it either.

So this talks CMSIS-DAP v1 directly over the probe's /dev/hidraw node and
does what OpenOCD's `reset run` does for a cortex_m target with no reset
pin configured: connect over SWD, power up the debug domain and write
SYSRESETREQ to AIRCR. No third-party dependency -- just os.read/os.write on
the hidraw device, found via sysfs by the USB serial number (= DAPLink's
unique ID).
"""

import os
import struct
from pathlib import Path

# CMSIS-DAP command IDs.
DAP_CONNECT = 0x02
DAP_DISCONNECT = 0x03
DAP_TRANSFER_CONFIGURE = 0x04
DAP_TRANSFER = 0x05
DAP_SWJ_CLOCK = 0x11
DAP_SWJ_SEQUENCE = 0x12
DAP_SWD_CONFIGURE = 0x13

DAP_OK = 0x00
SWD_ACK_OK = 0x01

# DAP_Transfer request bits: APnDP | RnW | A[3:2].
DP_READ_IDCODE = 0x02
DP_WRITE_ABORT = 0x00
DP_WRITE_CTRL_STAT = 0x04
DP_READ_CTRL_STAT = 0x06
DP_WRITE_SELECT = 0x08
AP_WRITE_CSW = 0x01
AP_WRITE_TAR = 0x05
AP_WRITE_DRW = 0x0D

CSYSPWRUPREQ_CDBGPWRUPREQ = 0x50000000
CSYSPWRUPACK_CDBGPWRUPACK = 0xA0000000
CSW_32BIT = 0x23000002
AIRCR = 0xE000ED0C
AIRCR_SYSRESETREQ = 0x05FA0004

REPORT_SIZE = 64


class DapError(RuntimeError):
    pass


def find_hidraw(unique_id):
    """The /dev/hidrawN node of the DAPLink probe with this USB serial."""
    for node in sorted(Path("/sys/class/hidraw").glob("hidraw*")):
        # .../<usb-device>/<interface>/<hid-device>/hidraw/hidrawN
        usb_device = (node / "device").resolve().parent.parent
        serial_file = usb_device / "serial"
        try:
            if serial_file.read_text().strip().lower() == unique_id.lower():
                return f"/dev/{node.name}"
        except OSError:
            continue
    return None


class _Dap:
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDWR)

    def close(self):
        os.close(self.fd)

    def cmd(self, *payload):
        data = bytes(payload)
        # Leading 0 is the (unused) HID report ID.
        os.write(self.fd, b"\x00" + data + bytes(REPORT_SIZE - len(data)))
        response = os.read(self.fd, REPORT_SIZE)
        if not response or response[0] != data[0]:
            raise DapError(f"unexpected response to command 0x{data[0]:02x}")
        return response

    def expect_ok(self, *payload):
        response = self.cmd(*payload)
        if response[1] != DAP_OK:
            raise DapError(f"command 0x{payload[0]:02x} failed")

    def transfer(self, request, value=None):
        payload = [DAP_TRANSFER, 0, 1, request]
        if value is not None:
            payload += struct.pack("<I", value)
        response = self.cmd(*payload)
        if response[1] != 1 or response[2] != SWD_ACK_OK:
            raise DapError(f"SWD transfer 0x{request:02x} failed (ack {response[2]})")
        if value is None:
            return struct.unpack_from("<I", response, 3)[0]
        return None


def reset_target(unique_id, swd_clock_hz=1_000_000):
    """SYSRESETREQ the target behind the DAPLink with this unique ID.

    Returns the SWD DPIDR it saw, for logging. Raises DapError/OSError on
    failure; the caller falls back to asking for a manual reset."""
    path = find_hidraw(unique_id)
    if path is None:
        raise DapError(f"no CMSIS-DAP HID device with serial {unique_id}")
    dap = _Dap(path)
    try:
        response = dap.cmd(DAP_CONNECT, 1)  # 1 = SWD
        if response[1] != 1:
            raise DapError("probe refused SWD connect")
        dap.expect_ok(DAP_SWJ_CLOCK, *struct.pack("<I", swd_clock_hz))
        # idle cycles, WAIT retries, match retries
        dap.expect_ok(DAP_TRANSFER_CONFIGURE, 0, *struct.pack("<HH", 100, 0))
        dap.expect_ok(DAP_SWD_CONFIGURE, 0)
        # Line reset, JTAG-to-SWD switch (0xE79E, LSB first), line reset,
        # then idle cycles.
        dap.expect_ok(DAP_SWJ_SEQUENCE, 56, *([0xFF] * 7))
        dap.expect_ok(DAP_SWJ_SEQUENCE, 16, 0x9E, 0xE7)
        dap.expect_ok(DAP_SWJ_SEQUENCE, 56, *([0xFF] * 7))
        dap.expect_ok(DAP_SWJ_SEQUENCE, 8, 0x00)

        dpidr = dap.transfer(DP_READ_IDCODE)
        dap.transfer(DP_WRITE_ABORT, 0x1E)  # clear any sticky errors
        dap.transfer(DP_WRITE_CTRL_STAT, CSYSPWRUPREQ_CDBGPWRUPREQ)
        for _ in range(100):
            ack = dap.transfer(DP_READ_CTRL_STAT)
            if ack & CSYSPWRUPACK_CDBGPWRUPACK == CSYSPWRUPACK_CDBGPWRUPACK:
                break
        else:
            raise DapError("debug power-up was not acknowledged")
        dap.transfer(DP_WRITE_SELECT, 0)  # AHB-AP 0, bank 0
        dap.transfer(AP_WRITE_CSW, CSW_32BIT)
        dap.transfer(AP_WRITE_TAR, AIRCR)
        dap.transfer(AP_WRITE_DRW, AIRCR_SYSRESETREQ)
        # SYSRESETREQ doesn't reset the debug port: drop the power-up
        # request again so the core isn't left with debug kept powered.
        try:
            dap.transfer(DP_WRITE_CTRL_STAT, 0)
        except DapError:
            pass
        return dpidr
    finally:
        try:
            dap.cmd(DAP_DISCONNECT)
        finally:
            dap.close()


if __name__ == "__main__":
    import sys

    print(f"DPIDR 0x{reset_target(sys.argv[1]):08x}")
