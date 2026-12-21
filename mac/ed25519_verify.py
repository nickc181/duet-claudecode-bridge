"""Ed25519 signature verification only (no signing, no key generation), stdlib only, for signed approvals
(bridge_signed_approval.py). Built from the Python reference code in RFC 8032 section 6, verify path, with stricter
input checks: the runner's Python has no Ed25519 library and the runner stays stdlib-only.

Stricter than the reference: a public key or R that is a non-canonical encoding (y >= p, or x = 0 with the sign bit
set) or a point of small order (8 * P = identity) is rejected, and so is S >= L. Honest signatures (WebCrypto,
libsodium, the Worker) never hit these.

Not constant-time: the arithmetic is plain Python integers. That is fine here because everything verify touches is
public (the public key, the token and its signature); there is no secret to leak through timing.

Tested against every RFC 8032 section 7.1 Ed25519 vector and the negative cases in tests/test_signed_approval.py."""
import hashlib

p = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493  # the group order (q in RFC 8032 section 6)


def _inv(x: int) -> int:
    return pow(x, p - 2, p)


d = -121665 * _inv(121666) % p
_SQRT_M1 = pow(2, (p - 1) // 4, p)


def _add(P, Q):
    # Extended homogeneous coordinates (X, Y, Z, T), x = X/Z, y = Y/Z, x*y = T/Z.
    A, B = (P[1] - P[0]) * (Q[1] - Q[0]) % p, (P[1] + P[0]) * (Q[1] + Q[0]) % p
    C, D = 2 * P[3] * Q[3] * d % p, 2 * P[2] * Q[2] % p
    E, F, G, H = B - A, D - C, D + C, B + A
    return (E * F, G * H, F * G, E * H)


def _mul(s: int, P):
    Q = (0, 1, 1, 0)  # neutral element
    while s > 0:
        if s & 1:
            Q = _add(Q, P)
        P = _add(P, P)
        s >>= 1
    return Q


def _equal(P, Q) -> bool:
    return (P[0] * Q[2] - Q[0] * P[2]) % p == 0 and (P[1] * Q[2] - Q[1] * P[2]) % p == 0


def _is_identity(P) -> bool:
    return P[0] % p == 0 and (P[1] - P[2]) % p == 0


def _recover_x(y: int, sign: int) -> int | None:
    if y >= p:
        return None  # non-canonical y
    x2 = (y * y - 1) * _inv(d * y * y + 1)
    if x2 == 0:
        return None if sign else 0  # x = 0 with the sign bit set is non-canonical
    x = pow(x2, (p + 3) // 8, p)
    if (x * x - x2) % p != 0:
        x = x * _SQRT_M1 % p
    if (x * x - x2) % p != 0:
        return None  # not on the curve
    if (x & 1) != sign:
        x = p - x
    return x


_G_Y = 4 * _inv(5) % p
_G_X = _recover_x(_G_Y, 0)
G = (_G_X, _G_Y, 1, _G_X * _G_Y % p)


def _decompress(s: bytes):
    if len(s) != 32:
        return None
    y = int.from_bytes(s, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % p)


def _small_order(P) -> bool:
    return _is_identity(_mul(8, P))


def verify(public: bytes, msg: bytes, signature: bytes) -> bool:
    """True only for a valid Ed25519 signature of msg under the 32-byte public key. Never raises on bad input."""
    if not (isinstance(public, bytes) and isinstance(signature, bytes) and isinstance(msg, bytes)):
        return False
    if len(public) != 32 or len(signature) != 64:
        return False
    A = _decompress(public)
    if A is None or _small_order(A):
        return False
    Rs = signature[:32]
    R = _decompress(Rs)
    if R is None or _small_order(R):
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= L:
        return False
    h = int.from_bytes(hashlib.sha512(Rs + public + msg).digest(), "little") % L
    return _equal(_mul(s, G), _add(R, _mul(h, A)))
