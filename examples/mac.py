"""Multiply-accumulate as a data plane: one call of step() is one clock cycle.

Import it with File > Import Python; it goes in the Data plane tab. `clear` and `enable` can be
signals that the chart on the Control plane drives. Run as Python, it gives the same results.
"""
from hw import Registers, saturate


class Mac(Registers):
    acc: "s24" = 0

    def step(self, x: "s16", c: "s8", clear: bool, enable: bool):
        y = saturate(self.acc >> 8, "s16")
        self.acc = 0 if clear else self.acc + x * c if enable else self.acc
        return y
