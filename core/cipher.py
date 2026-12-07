"""52pokemon 响应体解密。

站点把所有响应体做两层混淆：

1. ``base64`` 编码
2. 逐字符替换：前端持有一张"密文字母表 -> 明文字母表"的映射，**连续套 10 轮**

映射表是单射（74 个密文字符映射到 68 个明文字符，其中单射成立），
从第 2 轮起即到达不动点，因此"10 轮"是前端刻意制造的冗余噪声。这里
忠实复刻同一张表，并用一次 ``str.translate`` 等价实现，同时保留
``rounds`` 参数以便将来表结构变化时改配置即可。

异常语义：密文解码失败抛 :class:`CipherError`，由适配器层翻译成
``RegisterError``，从而把「网关返回 HTML/空体」与「站点逻辑错误」区分开。
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any

#: 前端 chunk ``Dta3Ylht`` 中的密文字母表（顺序即映射顺序）
CIPHER_ALPHABET = "nsz{gAWrkXlx08J6Eq:V4[deO1DQTCwm2oB3ty9jSYI]7RM5bHiUaf,c}KuPGpNhZLvF"
#: 对应的明文字母表
PLAIN_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789,[]{}:"

#: 前端实际循环轮数
DEFAULT_ROUNDS = 10


class CipherError(ValueError):
    """密文解码/解密失败。"""


# --------------------------------------------------------------------------
# 映射表校验
# --------------------------------------------------------------------------
def _pairing(cipher: str, plain: str) -> list[tuple[str, str]]:
    """返回 ``[(cipher_char, plain_char), ...]``，长度取两个字母表的较短者。"""
    return [(cipher[i], plain[i]) for i in range(min(len(cipher), len(plain)))]


def _assert_single_valued(pairs: list[tuple[str, str]]) -> None:
    """密文字符必须唯一，否则同一密文可映射到多个明文，解出来是乱码。

    本表实测：两个字母表长度均为 68 且字符均不重复，因此是一个**置换**（双射）。
    置换的关键推论：连续 N 轮替换等价于置换的 N 次幂 ``p**N``；只有一个 N 是阶
    （本项目实测 732）的倍数时整层才退化为恒等映射——**本项目 10 轮不退化**，
    所以这层替换是真的会改变字节内容的，不能跳过（`permutation_order()` 可复算）。
    不满足唯一性时必须在构建期直接炸掉，不能带着错表去生产。
    """
    seen: dict[str, str] = {}
    for c, p in pairs:
        if c in seen and seen[c] != p:
            raise CipherError(
                f"密文字母表存在重复字符 {c!r}（分别映射到 {seen[c]!r} 与 {p!r}），解密表无法确定"
            )
        seen[c] = p


def build_translation(cipher: str = CIPHER_ALPHABET, plain: str = PLAIN_ALPHABET) -> dict[int, str]:
    """构造 ``str.translate`` 用的码点映射表（``cipher_char -> plain_char``）。"""
    pairs = _pairing(cipher, plain)
    _assert_single_valued(pairs)
    return {ord(c): p for c, p in pairs}


def decryption_table(rounds: int = DEFAULT_ROUNDS) -> dict[int, str]:
    """把「连续 N 轮替换」折叠成一张等价映射表（``cipher_char -> plain_char``）。

    关键性质：把字母表看成一个置换 ``p``，连续 10 轮等价于 ``p ** 10``。实测该置换
    的阶为 732（10 不是 732 的倍数），所以这一层**确实**会改变字节内容，必须真算，
    不能跳过。折叠成单张表后一遍 ``str.translate`` 即可完成，且 ``rounds`` 变化时
    行为自动跟随（``rounds=732`` 时才会退化成恒等）。
    """
    if rounds <= 0:
        return {ord(c): c for c in set(CIPHER_ALPHABET) | set(PLAIN_ALPHABET)}
    folded = {c: c for c in set(CIPHER_ALPHABET) | set(PLAIN_ALPHABET)}
    one = build_translation()
    for _ in range(rounds):
        folded = {c: one.get(ord(folded[c]), folded[c]) for c in folded}
    return {ord(k): v for k, v in folded.items()}


_EFFECTIVE = decryption_table(DEFAULT_ROUNDS)


def _map_once(text: str, table: dict[int, str] | None = None) -> str:
    """一轮替换（table 为 ``cipher_char -> plain_char`` 的码点表）。"""
    return text.translate(table if table is not None else build_translation())


def decrypt_body(text: str, rounds: int = DEFAULT_ROUNDS, table: dict[int, str] | None = None) -> str:
    """解密一层响应体，返回明文 JSON 字符串。

    ``table`` 若传入则视为**已折叠 N 轮**的等价表，直接一遍 translate 完成；
    否则按 ``rounds`` 现场折叠（极少数表结构变化时用）。
    """
    raw = (text or "").strip()
    if not raw:
        raise CipherError("站点返回空响应体")
    if raw.startswith("{") or raw.startswith("["):
        return raw  # 明文兜底（错误页 / 网关 JSON）
    padded = raw + "=" * (-len(raw) % 4)
    try:
        decoded = base64.b64decode(padded, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise CipherError(f"base64 解码失败: {exc} | 原文={raw[:120]}") from exc
    try:
        body = decoded.decode("utf-8", "strict")
    except UnicodeDecodeError as exc:
        # 常见于网关返回 HTML 错误页（被当成 base64 解出一堆乱码）
        raise CipherError(f"解码后非 UTF-8 文本（疑似网关错误页）: {raw[:120]}") from exc
    if table is not None:
        return _map_once(body, table)
    if rounds == DEFAULT_ROUNDS:
        return _map_once(body, _EFFECTIVE)
    for _ in range(max(0, rounds)):
        body = _map_once(body)
    return body


def decrypt_json(text: str, rounds: int = DEFAULT_ROUNDS) -> dict[str, Any]:
    """解密并解析为 dict。"""
    body = decrypt_body(text, rounds=rounds)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise CipherError(f"解密后 JSON 解析失败: {exc} | 明文={body[:200]}") from exc
    if not isinstance(data, dict):
        raise CipherError(f"响应体不是 JSON 对象: {body[:120]}")
    return data


def cipher_char_for(plain_char: str, cipher: str = CIPHER_ALPHABET, plain: str = PLAIN_ALPHABET) -> str:
    """给定明文字符，返回其对应的密文字符（按同一位置配对）。"""
    idx = plain.find(plain_char)
    if idx < 0 or idx >= len(cipher):
        return plain_char
    return cipher[idx]


def build_inverse_translation(cipher: str = CIPHER_ALPHABET, plain: str = PLAIN_ALPHABET) -> dict[int, str]:
    """反向表 ``plain[i] -> cipher[i]``（码点 -> 字符），用于离线构造密文。"""
    table: dict[int, str] = {}
    for i, ch in enumerate(plain):
        if i >= len(cipher):
            break
        table[ord(ch)] = cipher[i]
    return table


def _power_map(k: int, cipher: str = CIPHER_ALPHABET, plain: str = PLAIN_ALPHABET) -> dict[str, str]:
    """置换 ``p`` 的 ``k`` 次幂（k 可为负，表示逆置换）。"""
    one = {c: p for c, p in zip(cipher, plain)}
    inv = {v: k for k, v in one.items()}
    if k == 0:
        return {c: c for c in one}
    fn = one if k > 0 else inv
    out = {c: c for c in set(cipher) | set(plain)}
    for _ in range(abs(k)):
        out = {c: fn.get(v, v) for c, v in out.items()}
    return out


def encrypt_json(payload: dict[str, Any], rounds: int = DEFAULT_ROUNDS) -> str:
    """反向实现（离线测试与自检用）：dict -> 与线上同格式的密文响应体。

    解密做的是 ``p ** rounds``（``p: cipher_char -> plain_char``）。要在离线构造的
    数据上做逆推，必须对明文施加 ``p ** -rounds``，因此这里用逆置换跑 ``rounds`` 次。
    """
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    power = _power_map(-rounds)
    encoded = "".join(power.get(ch, ch) for ch in text)
    return base64.b64encode(encoded.encode("utf-8")).decode("ascii")


def permutation_order(cipher: str = CIPHER_ALPHABET, plain: str = PLAIN_ALPHABET) -> int:
    """计算置换 ``p`` 的阶（最小 ``k>0`` 使 ``p**k == 恒等``）。"""
    seen: dict[str, int] = {}
    order = 1
    one = {c: p for c, p in zip(cipher, plain)}
    visited: set[str] = set()
    for start in one:
        if start in visited:
            continue
        length = 0
        cur = start
        while cur not in visited:
            visited.add(cur)
            cur = one.get(cur, cur)
            length += 1
        order = _lcm(order, length)
    return order


def _lcm(a: int, b: int) -> int:
    x, y = a, b
    while y:
        x, y = y, x % y
    return abs(a * b) // x if x else 0


def rounds_cancel(rounds: int = DEFAULT_ROUNDS) -> bool:
    """``rounds`` 是否为置换阶的整数倍（即该轮数下替换层整体是恒等映射）。"""
    return permutation_order() and rounds % permutation_order() == 0


__all__ = [
    "CIPHER_ALPHABET",
    "PLAIN_ALPHABET",
    "DEFAULT_ROUNDS",
    "CipherError",
    "build_translation",
    "decryption_table",
    "decrypt_body",
    "decrypt_json",
    "encrypt_json",
    "permutation_order",
    "rounds_cancel",
]
