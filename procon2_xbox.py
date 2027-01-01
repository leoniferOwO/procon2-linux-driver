#!/usr/bin/env python3
"""Userspace driver: USB Switch 2 Pro Controller (057e:2069) -> virtual Xbox 360 pad.

Protocol (init sequence, flash reads, report 0x09 layout, rumble) follows SDL's
src/joystick/hidapi/SDL_hidapi_switch2.c. Buttons are mapped by position
(Nintendo B = Xbox A, Nintendo A = Xbox B, ...), like Steam does.
Exits when the controller is missing or unplugged; the systemd unit restarts it.
"""
import ctypes
import select
import sys
import time

import evdev
from evdev import ecodes as e

VID, PID = 0x057E, 0x2069
HID_IFACE, HID_EP_IN, HID_EP_OUT = 0, 0x81, 0x01
CMD_IFACE, CMD_EP_OUT, CMD_EP_IN = 1, 0x02, 0x82
RUMBLE_INTERVAL = 0.012
RUMBLE_MAX = 20000  # out of 65535, tuned by feel. Never above 29000: SDL's cap, more could damage the controller
RUMBLE_HIGH_FREQ, RUMBLE_LOW_FREQ = 0x187, 0x112

INIT = [
    [0x07, 0x91, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00],
    [0x0c, 0x91, 0x00, 0x02, 0x00, 0x04, 0x00, 0x00, 0x27, 0x00, 0x00, 0x00],
    [0x11, 0x91, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00],
    [0x0a, 0x91, 0x00, 0x08, 0x00, 0x14, 0x00, 0x00, 0x01, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
     0xff, 0x35, 0x00, 0x46, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00],
    [0x0c, 0x91, 0x00, 0x04, 0x00, 0x04, 0x00, 0x00, 0x27, 0x00, 0x00, 0x00],
    [0x01, 0x91, 0x00, 0x0c, 0x00, 0x00, 0x00, 0x00],
    [0x01, 0x91, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00],
    [0x08, 0x91, 0x00, 0x02, 0x00, 0x04, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00],
    [0x03, 0x91, 0x00, 0x0a, 0x00, 0x04, 0x00, 0x00, 0x09, 0x00, 0x00, 0x00],  # report format 0x09 (Pro)
    [0x09, 0x91, 0x00, 0x07, 0x00, 0x08, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00],  # LED 1
    [0x03, 0x91, 0x00, 0x0d, 0x00, 0x08, 0x00, 0x00, 0x01, 0x00, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff],  # start
]

# (byte, mask, xbox button)
BUTTONS = [
    (3, 0x01, e.BTN_SOUTH), (3, 0x02, e.BTN_EAST), (3, 0x04, e.BTN_NORTH), (3, 0x08, e.BTN_WEST),
    (3, 0x10, e.BTN_TR), (3, 0x40, e.BTN_START), (3, 0x80, e.BTN_THUMBR),
    (4, 0x10, e.BTN_TL), (4, 0x40, e.BTN_SELECT), (4, 0x80, e.BTN_THUMBL),
    (5, 0x01, e.BTN_MODE),
]

usb = ctypes.CDLL("libusb-1.0.so.0")
usb.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
usb.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
for _f in ("libusb_set_auto_detach_kernel_driver", "libusb_claim_interface", "libusb_release_interface"):
    getattr(usb, _f).argtypes = [ctypes.c_void_p, ctypes.c_int]
for _f in ("libusb_bulk_transfer", "libusb_interrupt_transfer"):
    getattr(usb, _f).argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_char_p, ctypes.c_int,
                                 ctypes.POINTER(ctypes.c_int), ctypes.c_uint]
usb.libusb_close.argtypes = [ctypes.c_void_p]
LIBUSB_ERROR_TIMEOUT, LIBUSB_ERROR_NO_DEVICE = -7, -4


def bulk_cmd(h, cmd, reply_len=64):
    n, buf = ctypes.c_int(), ctypes.create_string_buffer(reply_len)
    if usb.libusb_bulk_transfer(h, CMD_EP_OUT, bytes(cmd), len(cmd), ctypes.byref(n), 1000) != 0:
        raise OSError(f"bulk write failed: {bytes(cmd[:4]).hex()}")
    got = b""
    while len(got) < reply_len:  # replies come in 64-byte chunks
        if usb.libusb_bulk_transfer(h, CMD_EP_IN, buf, 64, ctypes.byref(n), 100) != 0:
            break
        got += buf.raw[:n.value]
        if n.value < 64:
            break
    return got


def read_stick_cal(h, addr):
    """Returns ((x_neutral, x_max, x_min), (y_neutral, y_max, y_min)) or None."""
    cmd = [0x02, 0x91, 0x00, 0x01, 0x00, 0x08, 0x00, 0x00, 0, 0, 0, 0, *addr.to_bytes(4, "little")]
    r = bulk_cmd(h, cmd, 0x50)
    if len(r) < 0x50:
        return None
    return parse_cal(r[0x10:0x50], 0x28 if addr < 0x1FC000 else 2, user=addr >= 0x1FC000)


def parse_cal(block, off, user=False):
    if user and block[0:2] != b"\xb2\xa1":
        return None
    d = block[off:off + 9]
    x = (d[0] | (d[1] & 0xF) << 8, d[3] | (d[4] & 0xF) << 8, d[6] | (d[7] & 0xF) << 8)
    y = (d[1] >> 4 | d[2] << 4, d[4] >> 4 | d[5] << 4, d[7] >> 4 | d[8] << 4)
    return (x, y) if all(x) and all(y) else None


def map_axis(raw, cal, invert):
    if cal:
        neutral, vmax, vmin = cal
        v = raw - neutral
        v = v / vmin if v < 0 else v / vmax
        out = max(-32768, min(32767, int(v * 32767)))
    else:  # shortcut: no calibration -> linear 0..4096, only hit if flash read fails
        out = max(-32768, min(32767, raw * 65535 // 4096 - 32768))
    return ~out if invert else out


def parse_report(d, cal_l, cal_r):
    """d = raw HID report (report id 0x09 at d[0]). Returns {(type, code): value}."""
    s = {(e.EV_KEY, b): int(bool(d[i] & m)) for i, m, b in BUTTONS}
    s[(e.EV_ABS, e.ABS_HAT0X)] = (1 if d[4] & 0x02 else 0) - (1 if d[4] & 0x04 else 0)
    s[(e.EV_ABS, e.ABS_HAT0Y)] = (1 if d[4] & 0x01 else 0) - (1 if d[4] & 0x08 else 0)
    s[(e.EV_ABS, e.ABS_Z)] = 255 if d[4] & 0x20 else 0   # ZL (digital)
    s[(e.EV_ABS, e.ABS_RZ)] = 255 if d[3] & 0x20 else 0  # ZR (digital)
    lx, ly = d[6] | (d[7] & 0xF) << 8, d[7] >> 4 | d[8] << 4
    rx, ry = d[9] | (d[10] & 0xF) << 8, d[10] >> 4 | d[11] << 4
    s[(e.EV_ABS, e.ABS_X)] = map_axis(lx, cal_l and cal_l[0], False)
    s[(e.EV_ABS, e.ABS_Y)] = map_axis(ly, cal_l and cal_l[1], True)
    s[(e.EV_ABS, e.ABS_RX)] = map_axis(rx, cal_r and cal_r[0], False)
    s[(e.EV_ABS, e.ABS_RY)] = map_axis(ry, cal_r and cal_r[1], True)
    return s


def make_xbox_pad(rumble=False):
    stick = evdev.AbsInfo(0, -32768, 32767, 16, 128, 0)
    trig = evdev.AbsInfo(0, 0, 255, 0, 0, 0)
    hat = evdev.AbsInfo(0, -1, 1, 0, 0, 0)
    caps = {
        e.EV_KEY: [b for _, _, b in BUTTONS],
        e.EV_ABS: [(e.ABS_X, stick), (e.ABS_Y, stick), (e.ABS_RX, stick), (e.ABS_RY, stick),
                   (e.ABS_Z, trig), (e.ABS_RZ, trig), (e.ABS_HAT0X, hat), (e.ABS_HAT0Y, hat)],
    }
    if rumble:  # the caller must then answer the force feedback requests games send to the pad
        caps[e.EV_FF] = [e.FF_RUMBLE, e.FF_GAIN]
    # Xbox 360 VID/PID so Steam, SDL and xpad-style mappings recognise it
    return evdev.UInput(caps, name="Microsoft X-Box 360 pad", vendor=0x045E, product=0x028E,
                        version=0x110, bustype=e.BUS_USB)


def rumble_data(strong, weak, seq):
    """strong/weak are 0..65535. Each side gets a header and four packed 10-bit values."""
    low, high = strong * RUMBLE_MAX // 65535 >> 6, weak * RUMBLE_MAX // 65535 >> 6
    bits = RUMBLE_HIGH_FREQ | high << 10 | RUMBLE_LOW_FREQ << 20 | low << 30
    side = (bytes([0x50 | seq & 0xF]) + bits.to_bytes(5, "little")).ljust(16, b"\0")
    return side * 2


class Rumble:
    """Plays the force feedback effects that games upload to the virtual pad."""
    # shortcut: effect start delay is ignored, add it if a game turns out to use it

    def __init__(self, write):
        """write(data) sends 32 bytes to the controller and returns False if it could not."""
        self.write, self.effects, self.playing = write, {}, {}
        self.gain, self.seq, self.next, self.active = 65535, 0, 0.0, False

    def handle(self, pad):
        for ev in pad.read():
            if ev.type == e.EV_UINPUT and ev.code == e.UI_FF_UPLOAD:  # the game blocks until we answer
                up = pad.begin_upload(ev.value)
                r = up.effect.u.ff_rumble_effect
                self.effects[up.effect.id] = (r.strong_magnitude, r.weak_magnitude, up.effect.ff_replay.length)
                up.retval = 0
                pad.end_upload(up)
            elif ev.type == e.EV_UINPUT and ev.code == e.UI_FF_ERASE:
                er = pad.begin_erase(ev.value)
                self.effects.pop(er.effect_id, None)
                self.playing.pop(er.effect_id, None)
                er.retval = 0
                pad.end_erase(er)
            elif ev.type == e.EV_FF and ev.code == e.FF_GAIN:
                self.gain = ev.value
            elif ev.type == e.EV_FF:
                self.playing.pop(ev.code, None)
                if ev.value and ev.code in self.effects:  # value = how many times to repeat
                    ms = self.effects[ev.code][2]
                    self.playing[ev.code] = time.monotonic() + ms * ev.value / 1000 if ms else float("inf")

    def tick(self):
        """Sends a packet when one is due. Returns the seconds until the next one, or None when idle."""
        now = time.monotonic()
        self.playing = {i: end for i, end in self.playing.items() if end > now}
        levels = [self.effects[i] for i in self.playing]
        strong = max((v[0] for v in levels), default=0) * self.gain // 65535
        weak = max((v[1] for v in levels), default=0) * self.gain // 65535
        if not (strong or weak or self.active):
            return None
        if now >= self.next:
            self.send(strong, weak)
            self.next = now + RUMBLE_INTERVAL
        return max(0.0, self.next - now)

    def send(self, strong, weak):
        if self.write(rumble_data(strong, weak, self.seq)):  # if not, active stays as it was, so a stop is retried
            self.seq += 1
            self.active = bool(strong or weak)


def main():
    ctx = ctypes.c_void_p()
    if usb.libusb_init(ctypes.byref(ctx)) != 0:
        sys.exit("libusb_init failed")
    h = usb.libusb_open_device_with_vid_pid(ctx, VID, PID)
    if not h:
        sys.exit("Switch 2 Pro Controller not found (or no permission on /dev/bus/usb)")
    try:
        usb.libusb_set_auto_detach_kernel_driver(h, 1)
        for iface in (HID_IFACE, CMD_IFACE):
            if usb.libusb_claim_interface(h, iface) != 0:
                sys.exit(f"cannot claim interface {iface}: another program is using the controller "
                         "(close System Settings > Game Controller, Steam may also grab it)")
        cal_l = read_stick_cal(h, 0x1FC040) or read_stick_cal(h, 0x13080)
        cal_r = read_stick_cal(h, 0x1FC080) or read_stick_cal(h, 0x130C0)
        for cmd in INIT:
            bulk_cmd(h, cmd)
        print(f"controller ready (calibration L={cal_l} R={cal_r})", flush=True)

        def write_rumble(data):
            sent = ctypes.c_int()
            packet = (b"\x02" + data).ljust(64, b"\0")
            return usb.libusb_interrupt_transfer(h, HID_EP_OUT, packet, 64, ctypes.byref(sent), 20) == 0

        pad, last, rumble = make_xbox_pad(rumble=True), {}, Rumble(write_rumble)
        n, buf = ctypes.c_int(), ctypes.create_string_buffer(64)
        while True:  # the controller reports every 4 ms, which also paces the rumble
            if select.select([pad], [], [], 0)[0]:
                rumble.handle(pad)
            rumble.tick()
            r = usb.libusb_interrupt_transfer(h, HID_EP_IN, buf, 64, ctypes.byref(n), 1000)
            if r == LIBUSB_ERROR_TIMEOUT:
                continue
            if r == LIBUSB_ERROR_NO_DEVICE:  # unplugged: normal exit, so systemd doesn't mark it failed
                print("controller unplugged", flush=True)
                return
            if r != 0:
                sys.exit(f"USB read error ({r})")
            d = buf.raw[:n.value]
            if n.value < 12 or d[0] != 0x09:
                continue
            state = parse_report(d, cal_l, cal_r)
            changed = False
            for k, v in state.items():
                if last.get(k) != v:
                    pad.write(k[0], k[1], v)
                    changed = True
            if changed:
                pad.syn()
            last = state
    finally:
        for iface in (HID_IFACE, CMD_IFACE):
            usb.libusb_release_interface(h, iface)
        usb.libusb_close(h)


if __name__ == "__main__":
    main()
