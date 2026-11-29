"""Standalone Perfect World Esports App QR login with Windows DPAPI storage.

Allows CS-Scout to authenticate against ``pwaweblogin.wmpvp.com`` even when
the desktop client encrypts ``queryUserDetailsByToken`` inside ``W1~/L1~``
lines or is not logged into the local log.  Credentials are encrypted with
Windows DPAPI (current-user scope) and never exposed in status responses.
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import threading
import time
from typing import Callable, Mapping, Sequence
from urllib.parse import parse_qs, urlsplit

import requests

from .current_match import SessionCredentials
from .pwa_client import STEAM_ID_RE, validate_access_token, validate_steamid
from .pwa_protocol import CLIENT_REFERER
from .pwa_web_api import PerfectWorldAuthInvalidError, PerfectWorldWebApiClient


QR_APPLY_URL = "https://passport.pwesports.cn/qrAuth/applyToken"
QR_CHECK_URL = "https://passport.pwesports.cn/qrAuth/check"
PASSPORT_USER_AGENT = "CSMatchHelper/3 PerfectPassport"
DEFAULT_APPLY_STEAMID = "76561197960265728"
QR_APP_ID = 7
QR_TYPE = 1
QR_POLL_INTERVAL_S = 2.0
QR_EXPIRE_SECONDS = 180.0
DPAPI_SCHEMA = "cs-scout/pwa-auth-v1"


def default_auth_storage_path() -> Path:
    base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA") or str(Path.home())
    return Path(base) / "CS-Scout" / "pwa-auth.json"


# ── Minimal ISO/IEC 18004 QR Code (Byte mode, ECC-L, Versions 1–10) ───────────

# (total_codewords, ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data)
_QR_L_SPEC: dict[int, tuple[int, int, int, int, int, int]] = {
    1: (26, 7, 1, 19, 0, 0),
    2: (44, 10, 1, 34, 0, 0),
    3: (70, 15, 1, 55, 0, 0),
    4: (100, 20, 1, 80, 0, 0),
    5: (134, 26, 1, 108, 0, 0),
    6: (172, 18, 2, 68, 0, 0),
    7: (196, 20, 2, 78, 0, 0),
    8: (242, 24, 2, 97, 0, 0),
    9: (292, 30, 2, 116, 0, 0),
    10: (346, 18, 2, 68, 2, 69),
}

_QR_ALIGNMENT: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
}

_QR_VERSION_BITS: dict[int, int] = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
    10: 0x0A4D3,
}


def _gf_init() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    value = 1
    for i in range(255):
        exp[i] = value
        log[value] = i
        value <<= 1
        if value & 0x100:
            value ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_GF_EXP, _GF_LOG = _gf_init()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_encode(data: Sequence[int], ec_count: int) -> list[int]:
    gen = _rs_generator(ec_count)
    rem = list(data) + [0] * ec_count
    for i in range(len(data)):
        factor = rem[i]
        if factor != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data):]


def _format_bits_l(mask: int) -> int:
    # ECC Level L = 0b01
    data = (0b01 << 3) | (mask & 7)
    rem = data << 10
    for bit in range(14, 9, -1):
        if rem & (1 << bit):
            rem ^= 0x537 << (bit - 10)
    return ((data << 10) | rem) ^ 0x5412


def _select_qr_version(byte_len: int) -> int:
    for version in range(1, 11):
        _total, _ec, g1_b, g1_d, g2_b, g2_d = _QR_L_SPEC[version]
        data_capacity = g1_b * g1_d + g2_b * g2_d
        count_bits = 8 if version <= 9 else 16
        needed_bits = 4 + count_bits + byte_len * 8
        if needed_bits <= data_capacity * 8:
            return version
    raise ValueError("QR 内容过长（超出 Version 10 容量）")


def _encode_qr_codewords(payload: bytes, version: int) -> list[int]:
    _total, ec_len, g1_b, g1_d, g2_b, g2_d = _QR_L_SPEC[version]
    data_cap = g1_b * g1_d + g2_b * g2_d
    bits: list[int] = []

    def push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Byte mode = 0100
    push(0b0100, 4)
    push(len(payload), 8 if version <= 9 else 16)
    for byte in payload:
        push(byte, 8)
    # Terminator (up to 4 zero bits)
    terminator = min(4, data_cap * 8 - len(bits))
    push(0, terminator)
    # Pad to byte boundary
    while len(bits) % 8 != 0:
        bits.append(0)
    codewords = [
        int("".join(str(b) for b in bits[i : i + 8]), 2)
        for i in range(0, len(bits), 8)
    ]
    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < data_cap:
        codewords.append(pad_bytes[pad_idx & 1])
        pad_idx += 1

    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    cursor = 0
    for count, size in ((g1_b, g1_d), (g2_b, g2_d)):
        for _ in range(count):
            block = codewords[cursor : cursor + size]
            cursor += size
            blocks.append(block)
            ec_blocks.append(_rs_encode(block, ec_len))

    interleaved: list[int] = []
    max_data = max(len(b) for b in blocks)
    for i in range(max_data):
        for block in blocks:
            if i < len(block):
                interleaved.append(block[i])
    for i in range(ec_len):
        for ec in ec_blocks:
            interleaved.append(ec[i])
    return interleaved


def _mask_condition(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty(grid: list[list[bool]]) -> int:
    n = len(grid)
    score = 0
    # Rule 1: adjacent runs >= 5
    for line in grid:
        run = 1
        for i in range(1, n):
            if line[i] == line[i - 1]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    for c in range(n):
        run = 1
        for r in range(1, n):
            if grid[r][c] == grid[r - 1][c]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    # Rule 2: 2x2 blocks
    for r in range(n - 1):
        for c in range(n - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    # Rule 3: finder-like patterns
    pat1 = [True, False, True, True, True, False, True, False, False, False, False]
    pat2 = [False, False, False, False, True, False, True, True, True, False, True]
    for r in range(n):
        row = grid[r]
        for c in range(n - 10):
            seg = row[c : c + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    for c in range(n):
        col = [grid[r][c] for r in range(n)]
        for r in range(n - 10):
            seg = col[r : r + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    # Rule 4: dark ratio balance
    dark = sum(1 for row in grid for cell in row if cell)
    percent = (dark * 100) / (n * n)
    diff = int(abs(percent - 50) // 5)
    score += diff * 10
    return score


def build_qr_matrix(text: str) -> list[list[bool]]:
    """Encode ``text`` into an ISO/IEC 18004 QR boolean matrix (ECC Level L)."""
    payload = text.encode("utf-8")
    if not payload:
        raise ValueError("QR 内容不能为空")
    version = _select_qr_version(len(payload))
    size = 17 + 4 * version
    grid = [[False] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = dark
            reserved[r][c] = True

    # Finder patterns + separators
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dark = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                else:
                    dark = False
                set_fn(r, c, dark)

    # Alignment patterns
    centers = _QR_ALIGNMENT[version]
    for r0 in centers:
        for c0 in centers:
            if reserved[r0][c0]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    set_fn(r0 + dr, c0 + dc, dark)

    # Timing patterns
    for i in range(8, size - 8):
        dark = i % 2 == 0
        if not reserved[6][i]:
            set_fn(6, i, dark)
        if not reserved[i][6]:
            set_fn(i, 6, dark)

    # Dark module + reserve format info areas
    set_fn(size - 8, 8, True)
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(size - 8, size):
        reserved[8][i] = True
    for i in range(size - 7, size):
        reserved[i][8] = True

    # Version info (version >= 7)
    if version >= 7:
        vbits = _QR_VERSION_BITS[version]
        for idx in range(18):
            bit = bool((vbits >> idx) & 1)
            r = idx // 3
            c = size - 11 + (idx % 3)
            set_fn(r, c, bit)
            set_fn(c, r, bit)

    # Place data bits in upward/downward zigzag
    codewords = _encode_qr_codewords(payload, version)
    bit_stream = [
        bool((cw >> shift) & 1)
        for cw in codewords
        for shift in range(7, -1, -1)
    ]
    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[row][c]:
                    grid[row][c] = bit_stream[bit_idx] if bit_idx < len(bit_stream) else False
                    bit_idx += 1
        upward = not upward
        col -= 2

    def apply_mask(mask_id: int) -> list[list[bool]]:
        masked = [row[:] for row in grid]
        for r in range(size):
            for c in range(size):
                if not reserved[r][c] and _mask_condition(mask_id, r, c):
                    masked[r][c] = not masked[r][c]
        fmt = _format_bits_l(mask_id)
        # Standard ISO 18004 format placement: bit 14 -> position 0 ... bit 0 -> position 14
        fmt_bits = [bool((fmt >> (14 - i)) & 1) for i in range(15)]
        top_left_coords = [
            (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
            (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
        ]
        other_coords = [
            (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
            (size - 5, 8), (size - 6, 8), (size - 7, 8),
            (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
            (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
        ]
        for idx, (r, c) in enumerate(top_left_coords):
            masked[r][c] = fmt_bits[idx]
        for idx, (r, c) in enumerate(other_coords):
            masked[r][c] = fmt_bits[idx]
        return masked

    best_grid = None
    best_score = None
    for mask_id in range(8):
        candidate = apply_mask(mask_id)
        score = _penalty(candidate)
        if best_score is None or score < best_score:
            best_score = score
            best_grid = candidate
    assert best_grid is not None
    return best_grid


def encode_qr_svg_data_uri(text: str, *, border: int = 4) -> str:
    """Render ``text`` as a crisp scannable SVG QR data URI."""
    matrix = build_qr_matrix(text)
    size = len(matrix)
    total = size + border * 2
    rects: list[str] = []
    for r, row in enumerate(matrix):
        c = 0
        while c < size:
            if not row[c]:
                c += 1
                continue
            start = c
            while c < size and row[c]:
                c += 1
            rects.append(f"M{start + border},{r + border}h{c - start}v1h-{c - start}z")
    path_data = "".join(rects)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{path_data}" fill="#000000"/></svg>'
    )
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


# ── Windows DPAPI Credential Protection ───────────────────────────────────────

class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _dpapi_protect(plaintext: bytes) -> bytes:
    if os.name != "nt":
        return plaintext
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(plaintext)
    in_blob = _DataBlob(len(plaintext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "CS-Scout Perfect World Auth",
        None,
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError("Windows DPAPI CryptProtectData 失败")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    if os.name != "nt":
        return ciphertext
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(ciphertext)
    in_blob = _DataBlob(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError("Windows DPAPI CryptUnprotectData 失败")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


# ── Auth Manager ──────────────────────────────────────────────────────────────

class PerfectWorldAuthError(RuntimeError):
    pass


class PerfectWorldAuthManager:
    """Manage standalone QR login and DPAPI-protected session persistence."""

    def __init__(
        self,
        *,
        storage_path: str | os.PathLike[str] | None = None,
        session: requests.Session | None = None,
        web_client_factory: Callable[[str, str], PerfectWorldWebApiClient] | None = None,
        poll_interval: float = QR_POLL_INTERVAL_S,
        qr_ttl: float = QR_EXPIRE_SECONDS,
    ) -> None:
        self._storage_path = (
            Path(storage_path) if storage_path is not None else default_auth_storage_path()
        )
        self._http = session
        self._web_client_factory = web_client_factory or (
            lambda sid, tok: PerfectWorldWebApiClient(sid, tok, session=self._http)
        )
        self._poll_interval = max(0.05, float(poll_interval))
        self._qr_ttl = max(5.0, float(qr_ttl))
        self._lock = threading.Lock()
        self._credentials: SessionCredentials | None = None
        self._generation = 0
        self._poll_stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._state: dict[str, object] = {
            "phase": "idle",
            "authenticated": False,
            "steam_id": None,
            "nickname": None,
            "avatar": None,
            "qr_image_data_url": None,
            "expires_at": None,
            "error": None,
            "source": None,
        }
        self._load_from_disk()

    def _client(self) -> requests.Session:
        return self._http if self._http is not None else requests.Session()

    @staticmethod
    def _passport_headers() -> dict[str, str]:
        return {
            "User-Agent": PASSPORT_USER_AGENT,
            "Referer": CLIENT_REFERER,
            "Content-Type": "application/json",
        }

    def status(self) -> dict[str, object]:
        with self._lock:
            return dict(self._state)

    def get_session(self) -> SessionCredentials | None:
        with self._lock:
            return self._credentials

    def _save_to_disk(
        self,
        creds: SessionCredentials,
        *,
        nickname: str | None = None,
        avatar: str | None = None,
    ) -> None:
        payload = json.dumps(
            {
                "steam_id": creds.account_steamid,
                "access_token": creds.access_token,
                "nickname": nickname,
                "avatar": avatar,
                "saved_at": int(time.time()),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        protected = _dpapi_protect(payload)
        envelope = {
            "schema": DPAPI_SCHEMA,
            "ciphertext": base64.b64encode(protected).decode("ascii"),
        }
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._storage_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(envelope, ensure_ascii=True), encoding="utf-8")
        os.replace(tmp, self._storage_path)

    def _load_from_disk(self) -> None:
        try:
            if not self._storage_path.is_file():
                return
            raw = json.loads(self._storage_path.read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping) or raw.get("schema") != DPAPI_SCHEMA:
                return
            blob = base64.b64decode(str(raw.get("ciphertext") or ""), validate=True)
            data = json.loads(_dpapi_unprotect(blob).decode("utf-8"))
            steam_id = validate_steamid(str(data.get("steam_id") or ""))
            access_token = validate_access_token(str(data.get("access_token") or ""))
        except Exception:
            return
        creds = SessionCredentials(
            account_steamid=steam_id,
            access_token=access_token,
            jt="",
        )
        with self._lock:
            self._credentials = creds
            self._state.update(
                {
                    "phase": "authenticated",
                    "authenticated": True,
                    "steam_id": steam_id,
                    "nickname": data.get("nickname") if isinstance(data.get("nickname"), str) else None,
                    "avatar": data.get("avatar") if isinstance(data.get("avatar"), str) else None,
                    "qr_image_data_url": None,
                    "expires_at": None,
                    "error": None,
                    "source": "qr_saved",
                }
            )

    def validate_saved_session(self) -> dict[str, object]:
        creds = self.get_session()
        if creds is None:
            return self.status()
        try:
            client = self._web_client_factory(creds.account_steamid, creds.access_token)
            overview = client.fetch_overview(creds.account_steamid)
        except PerfectWorldAuthInvalidError:
            self.clear_auth()
            with self._lock:
                self._state["error"] = "已保存的完美登录态已过期，请重新扫码"
            return self.status()
        except Exception:
            # Transient network errors must not discard a valid saved session.
            return self.status()

        user = overview.get("user") if isinstance(overview.get("user"), Mapping) else {}
        returned_id = str(
            overview.get("steamId") or user.get("steamId") or user.get("uid") or ""
        ).strip()
        if returned_id and STEAM_ID_RE.fullmatch(returned_id) and returned_id != creds.account_steamid:
            self.clear_auth()
            with self._lock:
                self._state["error"] = "完美账号校验不一致，请重新扫码"
            return self.status()

        nickname = (
            overview.get("name")
            or overview.get("nickname")
            or user.get("name")
            or user.get("nickname")
        )
        avatar = overview.get("avatar") or user.get("avatar")
        with self._lock:
            if isinstance(nickname, str) and nickname.strip():
                self._state["nickname"] = nickname.strip()
            if isinstance(avatar, str) and avatar.strip():
                self._state["avatar"] = avatar.strip()
            self._state["error"] = None
            saved_nick = self._state.get("nickname")
            saved_avatar = self._state.get("avatar")
        try:
            self._save_to_disk(
                creds,
                nickname=saved_nick if isinstance(saved_nick, str) else None,
                avatar=saved_avatar if isinstance(saved_avatar, str) else None,
            )
        except OSError:
            pass
        return self.status()

    def start_qr_login(self, *, start_poller: bool = True) -> dict[str, object]:
        """Request a fresh Perfect Esports QR code and poll for confirmation."""
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._poll_stop.set()
            self._poll_stop = threading.Event()
            stop_event = self._poll_stop
            self._state.update(
                {
                    "phase": "requesting",
                    "qr_image_data_url": None,
                    "expires_at": None,
                    "error": None,
                }
            )

        try:
            response = self._client().post(
                QR_APPLY_URL,
                headers=self._passport_headers(),
                json={
                    "appId": QR_APP_ID,
                    "qrType": QR_TYPE,
                    "steamId": DEFAULT_APPLY_STEAMID,
                    "website": "pvp",
                    "redirect": False,
                },
                timeout=(8.0, 15.0),
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            with self._lock:
                if self._generation == generation:
                    self._state.update({"phase": "error", "error": "申请完美登录二维码失败"})
            raise PerfectWorldAuthError("申请完美登录二维码失败") from exc

        if not isinstance(payload, Mapping) or int(payload.get("code", -1)) != 0:
            with self._lock:
                if self._generation == generation:
                    self._state.update({"phase": "error", "error": "完美登录服务拒绝了二维码申请"})
            raise PerfectWorldAuthError("完美登录服务拒绝了二维码申请")

        result = payload.get("result")
        access_url = result.get("accessUrl") if isinstance(result, Mapping) else None
        if not isinstance(access_url, str) or not access_url.strip():
            raise PerfectWorldAuthError("二维码响应缺少 accessUrl")
        access_url = access_url.strip()
        query = parse_qs(urlsplit(access_url).query)
        qr_token = (query.get("accessToken") or [""])[0].strip()
        if not qr_token:
            raise PerfectWorldAuthError("accessUrl 缺少 accessToken")

        qr_data_uri = encode_qr_svg_data_uri(access_url)
        expires_at = time.time() + self._qr_ttl
        with self._lock:
            if self._generation != generation:
                return dict(self._state)
            self._state.update(
                {
                    "phase": "waiting_scan",
                    "qr_image_data_url": qr_data_uri,
                    "expires_at": expires_at,
                    "error": None,
                }
            )
            snapshot = dict(self._state)

        if start_poller:
            thread = threading.Thread(
                target=self._poll_loop,
                args=(qr_token, generation, expires_at, stop_event),
                name="pwa-qr-auth",
                daemon=True,
            )
            self._poll_thread = thread
            thread.start()
        return snapshot

    def poll_qr_once(self, qr_token: str, *, generation: int | None = None) -> str:
        """Execute a single ``/qrAuth/check`` poll step and return the phase."""
        try:
            response = self._client().post(
                QR_CHECK_URL,
                headers=self._passport_headers(),
                json={"accessToken": qr_token, "appId": QR_APP_ID},
                timeout=(8.0, 15.0),
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError):
            return "waiting_scan"

        if not isinstance(payload, Mapping):
            return "waiting_scan"
        code = payload.get("code")
        try:
            code_int = int(code) if code is not None else -1
        except (TypeError, ValueError):
            code_int = -1

        if code_int == 1008:
            self._set_qr_terminal("expired", "二维码已过期，请重新获取", generation)
            return "expired"
        if code_int != 0:
            self._set_qr_terminal("error", f"扫码登录失败（code={code_int}）", generation)
            return "error"

        result = payload.get("result")
        if not isinstance(result, Mapping):
            return "waiting_scan"
        try:
            qr_status = int(result.get("status", 0))
        except (TypeError, ValueError):
            qr_status = 0

        if qr_status == 0:
            return "waiting_scan"
        if qr_status == 1:
            with self._lock:
                if generation is None or self._generation == generation:
                    self._state["phase"] = "scanned"
            return "scanned"
        if qr_status == 2:
            account_item = result.get("accountItem")
            raw_steam_id = (
                account_item.get("steamId")
                if isinstance(account_item, Mapping)
                else None
            ) or result.get("steamId") or result.get("uid")
            raw_token = result.get("token") or result.get("accessToken")
            try:
                steam_id = validate_steamid(str(raw_steam_id or ""))
                access_token = validate_access_token(str(raw_token or ""))
            except ValueError:
                self._set_qr_terminal("error", "扫码确认返回凭据无效", generation)
                return "error"

            with self._lock:
                if generation is not None and self._generation != generation:
                    return "cancelled"
                self._state["phase"] = "validating"

            nickname: str | None = None
            avatar: str | None = None
            try:
                client = self._web_client_factory(steam_id, access_token)
                overview = client.fetch_overview(steam_id)
                user = overview.get("user") if isinstance(overview.get("user"), Mapping) else {}
                returned_id = str(
                    overview.get("steamId") or user.get("steamId") or user.get("uid") or ""
                ).strip()
                if returned_id and STEAM_ID_RE.fullmatch(returned_id) and returned_id != steam_id:
                    self._set_qr_terminal("error", "登录校验 SteamID 不匹配", generation)
                    return "error"
                nick_val = (
                    overview.get("name")
                    or overview.get("nickname")
                    or user.get("name")
                    or user.get("nickname")
                )
                avatar_val = overview.get("avatar") or user.get("avatar")
                nickname = nick_val.strip() if isinstance(nick_val, str) and nick_val.strip() else None
                avatar = avatar_val.strip() if isinstance(avatar_val, str) and avatar_val.strip() else None
            except PerfectWorldAuthInvalidError:
                self._set_qr_terminal("error", "扫码凭据验证未通过", generation)
                return "error"
            except Exception:
                # Allow login to complete if overview lookup transiently fails.
                pass

            creds = SessionCredentials(
                account_steamid=steam_id,
                access_token=access_token,
                jt="",
            )
            with self._lock:
                if generation is not None and self._generation != generation:
                    return "cancelled"
                self._credentials = creds
                self._state.update(
                    {
                        "phase": "authenticated",
                        "authenticated": True,
                        "steam_id": steam_id,
                        "nickname": nickname,
                        "avatar": avatar,
                        "qr_image_data_url": None,
                        "expires_at": None,
                        "error": None,
                        "source": "qr",
                    }
                )
            try:
                self._save_to_disk(creds, nickname=nickname, avatar=avatar)
            except OSError:
                pass
            return "authenticated"

        self._set_qr_terminal("expired", "二维码状态已失效，请重新获取", generation)
        return "expired"

    def _set_qr_terminal(
        self, phase: str, error: str | None, generation: int | None
    ) -> None:
        with self._lock:
            if generation is not None and self._generation != generation:
                return
            self._state.update(
                {
                    "phase": phase,
                    "qr_image_data_url": None,
                    "expires_at": None,
                    "error": error,
                }
            )

    def _poll_loop(
        self,
        qr_token: str,
        generation: int,
        expires_at: float,
        stop_event: threading.Event,
    ) -> None:
        while not stop_event.wait(self._poll_interval):
            with self._lock:
                if self._generation != generation:
                    return
            if time.time() >= expires_at:
                self._set_qr_terminal("expired", "二维码已过期，请重新获取", generation)
                return
            phase = self.poll_qr_once(qr_token, generation=generation)
            if phase in {"authenticated", "expired", "cancelled", "error"}:
                return

    def cancel_login(self) -> dict[str, object]:
        with self._lock:
            self._generation += 1
            self._poll_stop.set()
            if self._credentials is not None:
                self._state.update(
                    {
                        "phase": "authenticated",
                        "authenticated": True,
                        "qr_image_data_url": None,
                        "expires_at": None,
                        "error": None,
                    }
                )
            else:
                self._state.update(
                    {
                        "phase": "idle",
                        "authenticated": False,
                        "qr_image_data_url": None,
                        "expires_at": None,
                        "error": None,
                    }
                )
            return dict(self._state)

    def clear_auth(self) -> dict[str, object]:
        with self._lock:
            self._generation += 1
            self._poll_stop.set()
            self._credentials = None
            self._state.update(
                {
                    "phase": "idle",
                    "authenticated": False,
                    "steam_id": None,
                    "nickname": None,
                    "avatar": None,
                    "qr_image_data_url": None,
                    "expires_at": None,
                    "error": None,
                    "source": None,
                }
            )
            snapshot = dict(self._state)
        try:
            self._storage_path.unlink(missing_ok=True)
        except OSError:
            pass
        return snapshot
