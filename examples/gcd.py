def gcd(a: "u16", b: "u16") -> "u16":
    """Greatest common divisor by subtraction."""
    while b != 0:
        if a < b:
            a, b = b, a
        else:
            a = a - b
    return a
