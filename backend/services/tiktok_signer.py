"""Pure-Python TikTok Web API request signer (X-Dynosaur, X-Bogus=1, X-Gnarly).

Adapted from Evil0ctal/Douyin_TikTok_Download_API (Apache-2.0 License),
``src/dtk/signing/native/tiktok_sign.py``, ``src/dtk/signing/base.py``, and
``src/dtk/platforms/tiktok/params.py``.

Why this exists:
- TikTok Web JSON endpoints (``/api/user/detail/``, ``/api/post/item_list/``)
  require both a 19-digit ``device_id`` and the ``webmssdk`` signature suffix
  ``&X-Dynosaur=...&msToken=...&X-Bogus=1&X-Gnarly=...`` computed over exact
  browser-normalized query bytes (NOT ``urllib.parse.urlencode``).
- Without them, TikTok silently responds HTTP 200 with an empty body or
  ``statusCode: -1`` (``tt_orcas_res: 1``).
"""

from __future__ import annotations

import base64
import hashlib
import random
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

MASK32: Final = 0xFFFFFFFF

DYNOSAUR_PARAM: Final = "X-Dynosaur"
MS_TOKEN_PARAM: Final = "msToken"
BOGUS_PARAM: Final = "X-Bogus"
GNARLY_PARAM: Final = "X-Gnarly"
BOGUS_VALUE: Final = "1"

ALPHABET: Final = "u09tbS3UvgDEe6r-ZVMXzLpsAohTn7mdINQlW412GqBjfYiyk8JORCF5/xKHwacP"
_STANDARD: Final = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_TO_CUSTOM: Final = str.maketrans(_STANDARD, ALPHABET)
_FROM_CUSTOM: Final = str.maketrans(ALPHABET, _STANDARD)

ENVELOPE_TAG: Final = 0x4B
CHACHA_INIT: Final = (1196819126, 600974999, 3863347763, 1451689750)
FNV_OFFSET: Final = 2166136260
FNV_PRIME: Final = 16777619

SDK_VERSION: Final = "5.3.3"
SCM_VERSION: Final = "2.0.0.569"
ENV_CODE: Final = 65
UB_CODE: Final = 8
VM_STATE_HASH: Final = 0xF3237B02

CANVAS_HASH: Final = "-1"
WEBGL_HASH: Final = "0"
COMPONENT_VERSION: Final = "0"
DEVICE_HASH: Final = "0"
PAGE: Final = "www.tiktok.com/"
CALL_SEQUENCE_START: Final = 1
ENCODER_A: Final = (103, 1, None, 2, 1)
ENCODER_B: Final = (102, 0, 165, 1, 0)
DEVICE_ID_DIGITS: Final = 19

_BROWSER_MUST_ESCAPE: Final[dict[str, str]] = {
    " ": "%20",
    '"': "%22",
    "<": "%3C",
    ">": "%3E",
    "`": "%60",
    "#": "%23",
}

_APP_VERSION_RE = re.compile(r"Mozilla/([\d.]+) \(([^;)]+)")
_COOKIE_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_COOKIE_VALUE = re.compile(r'[\x21\x23-\x2B\x2D-\x3A\x3C-\x5B\x5D-\x7E]*')


@dataclass(frozen=True, slots=True)
class SdkBuild:
    sdk_version: str
    scm_version: str
    vm_state_hash: int


CURRENT_BUILD: Final = SdkBuild(SDK_VERSION, SCM_VERSION, VM_STATE_HASH)


def _browser_escape(text: str) -> str:
    """Percent-escape only what Chromium escapes inside a query string."""
    out: list[str] = []
    for ch in text:
        if ch in _BROWSER_MUST_ESCAPE:
            out.append(_BROWSER_MUST_ESCAPE[ch])
        elif " " < ch <= "~":
            out.append(ch)
        else:
            out.extend(f"%{byte:02X}" for byte in ch.encode("utf-8"))
    return "".join(out)


def encode_browser_query(pairs: Iterable[tuple[str, str]]) -> str:
    """Serialize query pairs exactly as Chromium normalizes them before signing."""
    return "&".join(f"{_browser_escape(str(k))}={_browser_escape(str(v))}" for k, v in pairs)


def generate_device_id(rng: random.Random | None = None) -> str:
    """Generate a well-formed 19-digit TikTok web device_id."""
    source = rng or random
    first = source.randint(1, 9)
    rest = "".join(str(source.randint(0, 9)) for _ in range(DEVICE_ID_DIGITS - 1))
    return f"{first}{rest}"


def parse_cookie_string(cookie_str: str) -> dict[str, str]:
    """Accept only structurally valid Cookie header pairs."""
    if not isinstance(cookie_str, str) or any(ord(ch) < 32 or ord(ch) >= 127 for ch in cookie_str):
        return {}
    cookies: dict[str, str] = {}
    for part in cookie_str.split(";"):
        part = part.strip()
        if not part:
            continue
        name, sep, value = part.partition("=")
        name, value = name.strip(), value.strip()
        unquoted = value[1:-1] if value.startswith('"') and value.endswith('"') else value
        if not sep or not _COOKIE_NAME.fullmatch(name) or not _COOKIE_VALUE.fullmatch(unquoted):
            return {}
        cookies[name] = value
    return cookies


def build_base_params(
    *,
    user_agent: str = "",
    device_id: str = "",
    region: str = "US",
    language: str = "en",
    browser_language: str = "en-US",
    timezone: str = "America/Los_Angeles",
) -> dict[str, str]:
    """Build the standard TikTok web API query parameter set matching the User-Agent."""
    browser_version = "5.0 (Windows)"
    os_name = "windows"
    browser_platform = "Win32"
    if user_agent:
        m = _APP_VERSION_RE.match(user_agent)
        if m:
            browser_version = f"{m.group(1)} ({m.group(2).split()[0]})"
        ua_low = user_agent.lower()
        if "macintosh" in ua_low or "mac os" in ua_low:
            os_name = "mac"
            browser_platform = "MacIntel"
        elif "linux" in ua_low and "android" not in ua_low:
            os_name = "linux"
            browser_platform = "Linux x86_64"

    return {
        "aid": "1988",
        "app_language": language,
        "app_name": "tiktok_web",
        "browser_language": browser_language,
        "browser_name": "Mozilla",
        "browser_online": "true",
        "browser_platform": browser_platform,
        "browser_version": browser_version,
        "channel": "tiktok_web",
        "cookie_enabled": "true",
        "device_id": (device_id or "").strip() or generate_device_id(),
        "device_platform": "web_pc",
        "focus_state": "true",
        "from_page": "user",
        "history_len": "4",
        "is_fullscreen": "false",
        "is_page_visible": "true",
        "language": language,
        "os": os_name,
        "priority_region": region,
        "referer": "",
        "region": region,
        "root_referer": "https://www.tiktok.com/",
        "screen_height": "1080",
        "screen_width": "1920",
        "tz_name": timezone,
        "webcast_language": language,
    }


def _hash_state(text: str) -> int:
    value = FNV_OFFSET
    for byte in text.encode("utf-8"):
        step = ((value ^ byte) * FNV_PRIME) & MASK32
        value = (step + ((step * 32) & MASK32)) & MASK32
    return value


def _encode_field(text: str, config: tuple[int, int, int | None, int, int]) -> bytes:
    xor_base, add_base, pre_xor, rotate, post_add = config
    size = max(len(text) + 2, 6)
    out = bytearray(size)
    for index, char in enumerate(text):
        value = (ord(char) ^ (xor_base + index)) & MASK32
        value = (value + add_base + (170 & index)) % 256
        if pre_xor is not None:
            value ^= pre_xor
        value = ((value << rotate) | (value >> (8 - rotate))) & 0xFF
        out[index] = ((value ^ 187) + post_add) % 256
    for index in range(len(text), size - 2):
        out[index] = (221 + index) & 0xFF
    out[size - 2] = 0
    out[size - 1] = len(text)
    return bytes(out)


def _pack_payload(
    fields: Mapping[int, bytes],
    order: Sequence[int] | None = None,
    *,
    lead_count: bool = False,
) -> bytes:
    keys = sorted(fields) if order is None else list(order)
    body = b"".join(bytes((key, 0, len(fields[key]))) + fields[key] for key in keys)
    return bytes((len(keys),)) + body if lead_count else body


def _be(value: int, size: int) -> bytes:
    return int(value).to_bytes(size, "big")


def _mix_state(timestamp: int, nonce: int, env_code: int) -> int:
    folded = ((timestamp >> 16) ^ (nonce >> 16) ^ timestamp ^ nonce) & 0xFFFF
    return folded | (env_code << 16)


def _fold_checksum(values: Sequence[int | str], mode: int) -> int:
    accumulator = MASK32
    for value in values:
        if isinstance(value, str):
            number = 0 if mode == 1 else int.from_bytes(value.encode("utf-8")[:4], "big")
        else:
            number = value
        accumulator ^= number & MASK32
    return accumulator & MASK32


def _quarter_round(state: list[int], a: int, b: int, c: int, d: int) -> None:
    state[a] = (state[a] + state[b]) & MASK32
    state[d] ^= state[a]
    state[d] = ((state[d] << 16) | (state[d] >> 16)) & MASK32
    state[c] = (state[c] + state[d]) & MASK32
    state[b] ^= state[c]
    state[b] = ((state[b] << 12) | (state[b] >> 20)) & MASK32
    state[a] = (state[a] + state[b]) & MASK32
    state[d] ^= state[a]
    state[d] = ((state[d] << 8) | (state[d] >> 24)) & MASK32
    state[c] = (state[c] + state[d]) & MASK32
    state[b] ^= state[c]
    state[b] = ((state[b] << 7) | (state[b] >> 25)) & MASK32


def _keystream(state: Sequence[int], rounds: int) -> list[int]:
    working = list(state)
    done = 0
    while done < rounds:
        _quarter_round(working, 0, 4, 8, 12)
        _quarter_round(working, 1, 5, 9, 13)
        _quarter_round(working, 2, 6, 10, 14)
        _quarter_round(working, 3, 7, 11, 15)
        done += 1
        if done >= rounds:
            break
        _quarter_round(working, 0, 5, 10, 15)
        _quarter_round(working, 1, 6, 11, 12)
        _quarter_round(working, 2, 7, 12, 13)
        _quarter_round(working, 3, 4, 13, 14)
        done += 1
    return [(working[i] + state[i]) & MASK32 for i in range(16)]


def _crypt(key: Sequence[int], rounds: int, payload: bytes) -> bytes:
    state = [*CHACHA_INIT, *(word & MASK32 for word in key)]
    length = len(payload)
    word_count = (length + 3) // 4
    words = [
        int.from_bytes(payload[4 * i : 4 * i + 4].ljust(4, b"\0"), "little")
        for i in range(word_count)
    ]
    offset = 0
    while offset + 16 < word_count:
        block = _keystream(state, rounds)
        state[12] = (state[12] + 1) & MASK32
        for i in range(16):
            words[offset + i] ^= block[i]
        offset += 16
    block = _keystream(state, rounds)
    for i in range(word_count - offset):
        words[offset + i] ^= block[i]
    return b"".join(word.to_bytes(4, "little") for word in words)[:length]


def _seal(payload: bytes, key: Sequence[int]) -> str:
    rounds = (sum(word & 0xF for word in key) & 0xF) + 5
    ciphertext = _crypt(key, rounds, payload)
    key_bytes = b"".join(int(word).to_bytes(4, "little") for word in key)
    position = (sum(key_bytes) + sum(ciphertext)) % (len(ciphertext) + 1)
    spliced = ciphertext[:position] + key_bytes + ciphertext[position:]
    raw = bytes((ENVELOPE_TAG,)) + spliced
    return base64.b64encode(raw).decode("ascii").translate(_TO_CUSTOM)


def _dynosaur_payload(
    query: str,
    user_agent: str,
    *,
    timestamp: int,
    nonce: int,
    sequence: int = CALL_SEQUENCE_START,
    env_code: int = ENV_CODE,
    ub_code: int = UB_CODE,
    build: SdkBuild = CURRENT_BUILD,
) -> bytes:
    fields: dict[int, bytes] = {
        0x21: _encode_field("1", ENCODER_B),
        0x22: _encode_field("1", ENCODER_B),
        0x23: _encode_field("0", ENCODER_A),
        0x24: _encode_field(str(_mix_state(timestamp, nonce, env_code)), ENCODER_A),
        0x25: _encode_field(str(sequence), ENCODER_A),
        0x26: _encode_field(str(env_code), ENCODER_A),
        0x27: _encode_field(str(timestamp), ENCODER_A),
        0x28: _encode_field(WEBGL_HASH, ENCODER_A),
        0x29: _encode_field("0", ENCODER_A),
        0x2A: _encode_field(build.sdk_version, ENCODER_A),
        0x2B: _be(_hash_state(""), 4),
        0x2C: _encode_field(CANVAS_HASH, ENCODER_A),
        0x2D: _encode_field("0", ENCODER_A),
        0x2E: _be(_hash_state(query), 4),
        0x2F: _encode_field(str(sequence), ENCODER_A),
        0x30: _be(_hash_state(user_agent), 4),
        0x31: _encode_field(build.scm_version, ENCODER_A),
        0x32: _encode_field(COMPONENT_VERSION, ENCODER_A),
        0x33: _encode_field(DEVICE_HASH, ENCODER_A),
        0x34: _encode_field(str(nonce), ENCODER_A),
        0x35: _encode_field(PAGE, ENCODER_A),
        0x36: _encode_field(str(ub_code), ENCODER_A),
        0x37: _encode_field("0", ENCODER_A),
        0x38: _be(build.vm_state_hash, 4),
        0x20: _encode_field("0", ENCODER_A),
    }
    checksum = 0
    for key in sorted(fields):
        checksum ^= fields[key][1]
    fields[0x20] = _encode_field(str(checksum), ENCODER_B)
    return _pack_payload(fields)


def _gnarly_payload(
    signed_query: str,
    user_agent: str,
    *,
    body: bytes = b"",
    timestamp: int,
    nonce: int,
    nonce2: int,
    sequence: int = CALL_SEQUENCE_START,
    env_code: int = ENV_CODE,
    ub_code: int = UB_CODE,
    build: SdkBuild = CURRENT_BUILD,
) -> bytes:
    query_md5 = hashlib.md5(signed_query.encode("utf-8")).hexdigest()
    body_md5 = hashlib.md5(body).hexdigest()
    agent_md5 = hashlib.md5(user_agent.encode("utf-8")).hexdigest()
    mixed = _mix_state(timestamp, nonce, env_code)
    covered: list[int | str] = [
        0,
        env_code,
        ub_code,
        query_md5,
        body_md5,
        agent_md5,
        timestamp,
        0,
        nonce,
        build.sdk_version,
        build.scm_version,
        CALL_SEQUENCE_START,
        sequence,
        sequence,
        mixed,
        nonce2,
    ]
    first = _fold_checksum(covered, 2)
    second = _fold_checksum([*covered, first], 1)
    fields = {
        0x00: _be(second, 4),
        0x01: _be(env_code, 2),
        0x02: _be(ub_code, 2),
        0x03: query_md5.encode("ascii"),
        0x04: body_md5.encode("ascii"),
        0x05: agent_md5.encode("ascii"),
        0x06: _be(timestamp, 4),
        0x08: _be(nonce, 4),
        0x09: build.sdk_version.encode("ascii"),
        0x0A: build.scm_version.encode("ascii"),
        0x0B: _be(CALL_SEQUENCE_START, 2),
        0x0C: _be(sequence, 2),
        0x0D: _be(sequence, 2),
        0x0E: _be(mixed, 4),
        0x0F: _be(nonce2, 4),
        0x10: _be(first, 4),
    }
    return _pack_payload(fields, lead_count=True)


def _clock_nonce() -> int:
    return int(time.time() * 1_000_000) & MASK32


def _random_key(rng: random.Random) -> tuple[int, ...]:
    return tuple(rng.getrandbits(32) for _ in range(12))


def sign_tiktok_web_query(
    params: Mapping[str, str] | Sequence[tuple[str, str]],
    user_agent: str,
    *,
    ms_token: str = "",
    body: bytes = b"",
    timestamp: int | None = None,
    nonce: int | None = None,
    nonce2: int | None = None,
    sequence: int = CALL_SEQUENCE_START,
    rng: random.Random | None = None,
) -> str:
    """Return the exact signed query string to append verbatim after ``?``.

    Do NOT pass the result through ``httpx``'s ``params=`` dict re-encoder; send
    the returned string directly in the URL so the wire bytes match the seal.
    """
    pairs = list(params.items()) if isinstance(params, Mapping) else list(params)
    source = rng or random.Random()
    stamp = int(time.time()) if timestamp is None else int(timestamp)
    first_nonce = _clock_nonce() if nonce is None else int(nonce)
    second_nonce = (~_clock_nonce()) & MASK32 if nonce2 is None else int(nonce2)

    query = encode_browser_query(pairs)
    dynosaur = _seal(
        _dynosaur_payload(query, user_agent, timestamp=stamp, nonce=first_nonce, sequence=sequence),
        _random_key(source),
    )
    sealed_query = f"{query}&{DYNOSAUR_PARAM}={dynosaur}&{MS_TOKEN_PARAM}={ms_token}"
    gnarly = _seal(
        _gnarly_payload(
            sealed_query,
            user_agent,
            body=body,
            timestamp=stamp,
            nonce=first_nonce,
            nonce2=second_nonce,
            sequence=sequence,
        ),
        _random_key(source),
    )
    return f"{sealed_query}&{BOGUS_PARAM}={BOGUS_VALUE}&{GNARLY_PARAM}={gnarly}"
