"""Runs the USB driver against a fake libusb and a fake game. Needs /dev/uinput, not the controller."""
import subprocess
import sys
import time
from pathlib import Path

import procon2_xbox as drv

# same bytes as SDL's EncodeHDRumble(0x187, high, 0x112, low)
for strong, weak in ((0, 0), (65535, 0), (0, 65535), (12345, 54321)):
    lo, hi = strong * 20000 // 65535, weak * 20000 // 65535
    sdl = bytes([0x87, hi >> 4 & 0xFC | 1, hi >> 12 | 0x112 << 4 & 0xFF, lo & 0xC0 | 0x112 >> 4 & 0x3F, lo >> 8])
    data = drv.rumble_data(strong, weak, 3)
    assert len(data) == 32 and data[0] == data[16] == 0x53 and data[1:6] == data[17:22] == sdl


class FakeUsb:
    def __init__(self):
        self.rumbles, self.end = [], time.monotonic() + 1.5

    def libusb_open_device_with_vid_pid(self, *_):
        return 1

    def libusb_bulk_transfer(self, h, ep, data, size, n, ms):
        return 0 if ep == drv.CMD_EP_OUT else drv.LIBUSB_ERROR_TIMEOUT  # no calibration

    def libusb_interrupt_transfer(self, h, ep, data, size, n, ms):
        if time.monotonic() > self.end:
            return drv.LIBUSB_ERROR_NO_DEVICE
        if ep == drv.HID_EP_OUT:
            assert len(data) == 64 and data[0] == 0x02
            self.rumbles.append((time.monotonic(), data))
        else:
            time.sleep(0.004)
            data.raw = bytes([0x09]).ljust(64, b"\0")
            n._obj.value = 64
        return 0

    def __getattr__(self, name):  # init, claim, release, close
        return lambda *_: 0


def make_pad(**kw):
    global player
    pad = real_make_pad(**kw)
    time.sleep(0.3)  # let udev create the device node
    player = subprocess.Popen([sys.executable, Path(__file__).with_name("fake_game.py"), pad.device.path])
    return pad


real_make_pad, drv.make_xbox_pad, drv.usb = drv.make_xbox_pad, make_pad, FakeUsb()
drv.usb.end += 0.3
drv.main()
assert player.wait(5) == 0
rumbles = drv.usb.rumbles
on = [t for t, p in rumbles if p[6] > 0]
print(f"{len(on)} rumble packets in {on[-1] - on[0]:.2f} s")
assert 10 <= len(on) <= 20 and 0.15 < on[-1] - on[0] < 0.3
assert rumbles[-1][1][6] == 0 and len(rumbles) == len(on) + 1  # one stop packet, then silence
print("ok")
