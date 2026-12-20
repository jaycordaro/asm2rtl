"""One output of an 8-tap low-pass filter, with one multiplier. Samples and coefficients are s1.15."""

COEFFS = [-512, 0, 4608, 12288, 12288, 4608, 0, -512]


def saturate(x):
    return max(-32768, min(32767, x))


def fir(x: "s16[8]") -> "s16":
    acc: "s40" = 1 << 14                    # half of the last bit kept, so the result is rounded
    for i in range(8):
        acc += x[i] * COEFFS[i]
    y: "s25" = acc >> 15
    return saturate(y)
