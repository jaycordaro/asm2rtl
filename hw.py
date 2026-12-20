"""Helpers so a Python data plane runs exactly like its hardware.

    from hw import Registers, wrap, saturate

    class Mac(Registers):
        acc: "s24" = 0          # storing to self.acc keeps the low 24 bits, as the register does
        ...

wrap(x, "s16") keeps the low 16 bits as a signed number; saturate(x, "s16") clamps to -32768..32767.
"""
import re


def _range(kind):
    if kind == "bool":
        return 0, 1, 1, False
    m = re.fullmatch(r"([su])(\d+)", kind.strip())
    if not m:
        raise ValueError(f"'{kind}' is not a type; write s16 or u8")
    bits, signed = int(m[2]), m[1] == "s"
    return (-(1 << (bits - 1)) if signed else 0), (1 << (bits - signed)) - 1, bits, signed


def wrap(x, kind):
    lo, _, bits, signed = _range(kind)
    x = int(x) & ((1 << bits) - 1)
    return x - (1 << bits) if signed and x >> (bits - 1) else x


def saturate(x, kind):
    lo, hi, _, _ = _range(kind)
    return max(lo, min(hi, int(x)))


class Registers:
    """Attributes declared with a type, such as  acc: "s24" = 0, wrap when stored."""

    def __setattr__(self, name, value):
        kind = getattr(type(self), "__annotations__", {}).get(name)
        if isinstance(kind, str) or kind is bool:
            value = wrap(value, "bool" if kind is bool else kind)
        object.__setattr__(self, name, value)
