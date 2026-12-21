"""UniFi inform packet format: encode and decode.

A device POSTs one packet to http://<controller>:8080/inform and the controller answers with one in the
same format. Layout (big-endian), from the reverse-engineered notes in jk-5/unifi-inform-protocol and the
unofficial UniFi guide, checked against our own captures (docs/protocol.md):

    0   4  magic "TNBU"
    4   4  packet version (0)
    8   6  device MAC
    14  2  flags: 0x01 encrypted, 0x02 zlib, 0x04 snappy, 0x08 AES-GCM
    16 16  IV
    32  4  payload version (1)
    36  4  payload length
    40  .  payload

Encryption is AES-128 with the device's authkey (32 hex characters): CBC with PKCS#7 padding, or GCM with
the 40-byte header as associated data and the 16-byte tag at the end of the payload. Compression is applied
before encryption. A device that is not adopted uses the well-known default key below.

Size caps: a packet over MAX_PACKET or a payload that would decompress to more than MAX_PAYLOAD is refused before
it is expanded (a controller's answer is a few tens of kilobytes; a real switch's inform about 10 KB).
"""

import os
import re
import struct
import zlib

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

try:
    import snappy
except ImportError:  # snappy is only needed if a peer sends it
    snappy = None

MAGIC = b"TNBU"
DEFAULT_KEY = "ba86f2bbe107c7c57eb5f2690775c712"

ENCRYPTED, ZLIB, SNAPPY, GCM = 0x01, 0x02, 0x04, 0x08
HEADER = struct.Struct(">4sI6sH16sII")  # 40 bytes
MAX_PACKET = 2 * 1024 * 1024
MAX_PAYLOAD = 8 * 1024 * 1024


def valid_key(key):
    """Whether `key` can be an authkey: 32 hex digits (16 bytes of AES key), as every controller sends."""
    return isinstance(key, str) and re.fullmatch(r"[0-9a-fA-F]{32}", key) is not None


class InformError(ValueError):
    pass


def mac_bytes(mac):
    return bytes.fromhex(mac.replace(":", ""))


def mac_str(raw):
    return ":".join(f"{b:02x}" for b in raw)


def decode_answer(packet, key_hex):
    """decode() for what a controller answers: the packet must be sealed with AES-GCM. The flags are the sender's word,
    so a packet that says it is not encrypted, or only CBC-encrypted (which proves nothing about who wrote it), would
    otherwise be read without the key having vouched for it. Every controller answer we have seen is GCM."""
    if len(packet) < HEADER.size:
        raise InformError("short packet")
    flags = HEADER.unpack_from(packet)[3]
    if flags & (ENCRYPTED | GCM) != ENCRYPTED | GCM:
        raise InformError(f"answer not sealed with AES-GCM (flags 0x{flags:02x})")
    return decode(packet, key_hex)


def decode(packet, key_hex):
    """Return (header dict, payload bytes) for one packet. Raises InformError on a bad packet or key. What the packet
    says of itself is taken as it is (captures, tests); the agent reads answers with decode_answer()."""
    if len(packet) < HEADER.size:
        raise InformError("short packet")
    if len(packet) > MAX_PACKET:
        raise InformError(f"packet over {MAX_PACKET} bytes")
    magic, pver, mac, flags, iv, dver, length = HEADER.unpack_from(packet)
    if magic != MAGIC:
        raise InformError("bad magic")
    body = packet[HEADER.size:HEADER.size + length]
    if len(body) != length:
        raise InformError("truncated payload")
    if not valid_key(key_hex):
        raise InformError("key is not 32 hex digits")
    key = bytes.fromhex(key_hex)
    if flags & GCM:
        try:
            body = AESGCM(key).decrypt(iv, body, packet[:HEADER.size])
        except Exception as exc:
            raise InformError("GCM decrypt failed (wrong key?)") from exc
    elif flags & ENCRYPTED:
        try:
            dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            body = dec.update(body) + dec.finalize()
        except ValueError as exc:
            raise InformError("CBC payload not a whole number of blocks") from exc
        unpad = padding.PKCS7(128).unpadder()
        try:
            body = unpad.update(body) + unpad.finalize()
        except ValueError as exc:
            raise InformError("CBC padding bad (wrong key?)") from exc
    if flags & SNAPPY:
        if snappy is None:
            raise InformError("snappy payload but python-snappy is not installed")
        if snappy_length(body) > MAX_PAYLOAD:
            raise InformError(f"snappy payload expands past {MAX_PAYLOAD} bytes")
        try:
            body = snappy.decompress(body)
        except Exception as exc:
            raise InformError("bad snappy payload") from exc
    elif flags & ZLIB:
        body = inflate(body)
    hdr = {"packet_version": pver, "mac": mac_str(mac), "flags": flags, "payload_version": dver}
    return hdr, body


def inflate(body, limit=None):
    """zlib-decompress, refusing to produce more than `limit` bytes (MAX_PAYLOAD) or a truncated stream."""
    limit = limit or MAX_PAYLOAD
    d = zlib.decompressobj()
    try:
        out = d.decompress(body, limit + 1)
    except zlib.error as exc:
        raise InformError(f"bad zlib payload ({exc})") from exc
    if len(out) > limit or d.unconsumed_tail:
        raise InformError(f"zlib payload expands past {limit} bytes")
    if not d.eof:
        raise InformError("truncated zlib payload")
    return out


def snappy_length(body):
    """The uncompressed length a raw snappy block declares in its leading varint."""
    n = shift = 0
    for b in body[:5]:
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n
        shift += 7
    raise InformError("bad snappy length")


def encode(payload, mac, key_hex, flags=ENCRYPTED | GCM | ZLIB, packet_version=0, payload_version=1):
    """Build one packet. Default flags: zlib then AES-GCM."""
    body = payload
    if flags & SNAPPY:
        body = snappy.compress(body)
    elif flags & ZLIB:
        body = zlib.compress(body)
    iv = os.urandom(16)
    key = bytes.fromhex(key_hex)
    if flags & GCM:
        # GCM output is the ciphertext plus a 16-byte tag; the header (with that final length) is the AAD.
        length = len(body) + 16
        header = HEADER.pack(MAGIC, packet_version, mac_bytes(mac), flags, iv, payload_version, length)
        body = AESGCM(key).encrypt(iv, body, header)
        return header + body
    if flags & ENCRYPTED:
        pad = padding.PKCS7(128).padder()
        body = pad.update(body) + pad.finalize()
        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        body = enc.update(body) + enc.finalize()
    header = HEADER.pack(MAGIC, packet_version, mac_bytes(mac), flags, iv, payload_version, len(body))
    return header + body
