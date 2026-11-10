"""
m115 加解密 —— 115 新版取直链协议（POST /android/2.0/ufile/download）必需。

算法与 p115cipher.util 逐行对齐（参考 CloudMediaHub drive115.py 实现）：
  encrypt: xn = xor(data, key)[::-1]
           blob = rand_key(16B) + xor(xn, G_key_l)
           out  = base64(RSA_with_pubkey(blob))       # PKCS#1 v1.5, 128 字节分块
  decrypt: data = RSA_bytes_from_pubkey(b64decode(cipher))
           randkey = data[:16]
           tot = xor(data[16:], rsa_gen_key(randkey, 12))[::-1]
           out = xor(tot, key)
  默认 rand_key = b"\\x00"*16 时 key 直接取 RSA_KEY = b"\\x8d\\xa5\\xa5\\x8d"。

⚠️ 这是 115 的**对称式公钥**方案 —— 加解密用同一组 (N, e)，
  服务端持有真正的私钥。所以「本地加密-本地解密」往返不成立，
  只有服务端生成的密文才能被本地的 e 解出来。勿用往返测试验证本实现。
"""
import base64
from typing import Optional

_G_kts = bytes((
    0xf0, 0xe5, 0x69, 0xae, 0xbf, 0xdc, 0xbf, 0x8a, 0x1a, 0x45, 0xe8, 0xbe, 0x7d, 0xa6, 0x73, 0xb8,
    0xde, 0x8f, 0xe7, 0xc4, 0x45, 0xda, 0x86, 0xc4, 0x9b, 0x64, 0x8b, 0x14, 0x6a, 0xb4, 0xf1, 0xaa,
    0x38, 0x01, 0x35, 0x9e, 0x26, 0x69, 0x2c, 0x86, 0x00, 0x6b, 0x4f, 0xa5, 0x36, 0x34, 0x62, 0xa6,
    0x2a, 0x96, 0x68, 0x18, 0xf2, 0x4a, 0xfd, 0xbd, 0x6b, 0x97, 0x8f, 0x4d, 0x8f, 0x89, 0x13, 0xb7,
    0x6c, 0x8e, 0x93, 0xed, 0x0e, 0x0d, 0x48, 0x3e, 0xd7, 0x2f, 0x88, 0xd8, 0xfe, 0xfe, 0x7e, 0x86,
    0x50, 0x95, 0x4f, 0xd1, 0xeb, 0x83, 0x26, 0x34, 0xdb, 0x66, 0x7b, 0x9c, 0x7e, 0x9d, 0x7a, 0x81,
    0x32, 0xea, 0xb6, 0x33, 0xde, 0x3a, 0xa9, 0x59, 0x34, 0x66, 0x3b, 0xaa, 0xba, 0x81, 0x60, 0x48,
    0xb9, 0xd5, 0x81, 0x9c, 0xf8, 0x6c, 0x84, 0x77, 0xff, 0x54, 0x78, 0x26, 0x5f, 0xbe, 0xe8, 0x1e,
    0x36, 0x9f, 0x34, 0x80, 0x5c, 0x45, 0x2c, 0x9b, 0x76, 0xd5, 0x1b, 0x8f, 0xcc, 0xc3, 0xb8, 0xf5,
))
_M115_N = int(
    "8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b86021"
    "36477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad633"
    "8c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f1"
    "0a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683", 16)
_M115_E = 0x10001
_M115_BLOCK = 128                       # 1024-bit
_M115_G_KEY_L = b"x\x06\xadL3\x86]\x18L\x01?F"   # 12 字节客户端 XOR key
_M115_RAND_KEY = b"\x00" * 16
_M115_KEY = b"\x8d\xa5\xa5\x8d"         # 默认 rand_key 时使用的 4 字节 XOR key


def _acc_step(start: int, stop: Optional[int] = None, step: int = 1):
    if stop is None:
        start, stop = 0, start
    i = start + step
    while i < stop:
        yield start, i, step
        start = i
        i += step
    if start != stop:
        yield start, stop, stop - start


def _bytes_xor(v1: bytes, v2: bytes, size: int = 0) -> bytes:
    v1, v2 = bytes(v1), bytes(v2)
    if size:
        v1, v2 = v1[:size], v2[:size]
    else:
        size = len(v1)
    return (int.from_bytes(v1, "big") ^ int.from_bytes(v2, "big")).to_bytes(size, "big")


def _xor(src: bytes, key: bytes) -> bytearray:
    """按 len(key) 分块、首 len(src)&3 字节特殊处理（与 p115cipher.util.xor 一致）。"""
    src, key = bytes(src), bytes(key)
    out = bytearray()
    i = len(src) & 0b11
    if i:
        out += _bytes_xor(src, key, i)
    for l, r, s in _acc_step(i, len(src), len(key)):
        out += _bytes_xor(src[l:r], key[:s])
    return out


def _gen_key(rand_key: bytes, sk_len: int = 4) -> bytearray:
    rand_key = bytes(rand_key)
    xor_key = bytearray(sk_len)
    length = sk_len * (sk_len - 1)
    index = 0
    for i in range(sk_len):
        x = (rand_key[i] + _G_kts[index]) & 0xFF
        xor_key[i] = _G_kts[length] ^ x
        length -= sk_len
        index += sk_len
    return xor_key


def _rsa_with_pubkey(data: bytes) -> bytes:
    """PKCS#1 v1.5 填充 + 分块 pow，加密方向。"""
    out = bytearray()
    data = bytes(data)
    for l, r, _ in _acc_step(0, len(data), _M115_BLOCK - 11):
        chunk = data[l:r]
        em = bytearray(b"\x00")
        em += b"\x02" * (_M115_BLOCK - 2 - len(chunk))
        em += b"\x00"
        em += chunk
        out += pow(int.from_bytes(bytes(em), "big"), _M115_E, _M115_N).to_bytes(_M115_BLOCK, "big")
    return bytes(out)


def _unrsa_with_pubkey(cipher_data: bytes) -> bytearray:
    """用公钥指数还原服务端密文（服务端用私钥加密）。"""
    out = bytearray()
    view = bytes(cipher_data)
    for l, r, _ in _acc_step(0, len(view), _M115_BLOCK):
        p = pow(int.from_bytes(view[l:r], "big"), _M115_E, _M115_N)
        b = p.to_bytes((p.bit_length() + 7) >> 3, "big")
        out += b[b.index(0) + 1:]
    return out


def m115_encrypt(data: bytes, rand_key: bytes = _M115_RAND_KEY) -> bytes:
    """加密：返回 base64 bytes，可直接 ascii 解码塞进 form 的 `data` 字段。"""
    key = _M115_KEY if rand_key is _M115_RAND_KEY else _gen_key(rand_key)
    tmp = bytes(_xor(data, key))[::-1]
    blob = bytes(rand_key) + bytes(_xor(tmp, _M115_G_KEY_L))
    return base64.b64encode(_rsa_with_pubkey(blob))


def m115_decrypt(cipher_data) -> bytes:
    """解密服务端响应的 `data`（str/bytes base64）。"""
    if isinstance(cipher_data, str):
        cipher_data = cipher_data.encode()
    raw = bytes(_unrsa_with_pubkey(base64.b64decode(cipher_data)))
    randkey = raw[:16]
    key_l = _gen_key(randkey, 12)
    tmp = bytes(_xor(raw[16:], key_l))[::-1]
    return bytes(_xor(tmp, _M115_KEY))
