"""Test helper: plays a 200 ms strong rumble on the pad given as argument, like a game would.

It must be a separate process: the upload blocks until the driver answers.
"""
import sys
import time

from evdev import InputDevice, ff
from evdev import ecodes as e

game = InputDevice(sys.argv[1])
time.sleep(0.3)
motors = ff.Rumble(strong_magnitude=0xFFFF, weak_magnitude=0)
effect = ff.Effect(e.FF_RUMBLE, -1, 0, ff.Trigger(0, 0), ff.Replay(200, 0), ff.EffectType(ff_rumble_effect=motors))
game.write(e.EV_FF, game.upload_effect(effect), 1)
time.sleep(0.5)
