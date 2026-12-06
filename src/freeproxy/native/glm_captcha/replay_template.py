"""Synthetic GLM/FeiLin device-token replay fixture.

This file is a local regression/self-test fixture only. ``REPLAY_SESSION`` and
``REPLAY_FIELDS`` are deterministic synthetic data; no captured account,
device, session, IP or decrypted payload is included.

The bundle-wide constants below (``AES_IV``, ``MD5_SECRET``, ``RES_KEY`` and
``N_FIELDS``) are protocol constants extracted from the client bundle, not
account or session data. Real sessions and payload templates must be supplied
at runtime from an operator-owned source outside the repository and must never
be committed.
"""


import base64
import hashlib
import re
from typing import Dict, List

# ─────────────────────────────────────────────────────────────────────────────
# Bundle-wide constants (captain-verified; see analysis_fields.md §1 / §19)
# ─────────────────────────────────────────────────────────────────────────────

AES_IV: bytes = b"0123456789ABCDEF"     # UTF-8 bytes of the literal — NOT hex-decoded
MD5_SECRET: str = "daye,raolewoba!"     # p = md5([tF,Q,w,tC,secret].join('#'))
RES_KEY: bytes = b"87f879f135f27da7"    # AES key that decrypts the DeviceConfig blob
N_FIELDS: int = 140                     # payload field count (139 '#' separators)



# ─────────────────────────────────────────────────────────────────────────────
# (1) Synthetic 140-field payload and session fixture (no captured data)
# ─────────────────────────────────────────────────────────────────────────────

REPLAY_SESSION: Dict[str, str] = {
    "sessionKey": "synthetic-key-01",
    "sessionId": (
        "0" * 32 + "-h-" + "1699999999999" + "-" + "0" * 32
    ),
    "serverTs": "1700000000000",
    "ip": "192.0.2.10",  # RFC 5737 TEST-NET-1 documentation address
    "initTime": "1699999993394",  # exactly 6606 ms before serverTs
    "tC": "4058",
    "region": "SG_WEB",
}


def _synthetic_fields() -> List[str]:
    """Build the structural 140-field fixture without captured device data."""
    fields = [""] * N_FIELDS
    fields[0] = "W.10054"
    # Preserve the non-empty structural slots used by the token generator.
    lengths = {
        5: 12,
        6: 6,
        7: 9,
        20: 1,
        21: 12,
        22: 1,
        32: 32,
        34: 1,
        36: 5,
        37: 6,
        44: 4,
        47: 8,
        49: 1,
        67: 11,
        68: 1,
        71: 40,
        73: 42,
        75: 7,
        76: 5,
        78: 32,
        88: 96,
        89: 1,
        90: 1,
        91: 4,
        109: 1,
    }
    for index, length in lengths.items():
        fields[index] = "A" * length
    fields[42] = REPLAY_SESSION["ip"]
    fields[72] = REPLAY_SESSION["initTime"]
    fields[74] = REPLAY_SESSION["serverTs"]
    fields[87] = REPLAY_SESSION["serverTs"]
    fields[43] = "|".join(
        [f"{index}-{index * 100}" for index in range(1, 11)]
        + ["93-6606", "94-6618"]
    )
    return fields


REPLAY_FIELDS: List[str] = _synthetic_fields()

# ─────────────────────────────────────────────────────────────────────────────
# The synthetic session above is intentionally self-consistent: Q/serverTs/ip/
# sessionId are linked so the structural token-generator checks still work.
# ─────────────────────────────────────────────────────────────────────────────


# ─────────────────────────────────────────────────────────────────────────────
# Import-time validation (structural + hard constraints; cheap, no crypto)
# ─────────────────────────────────────────────────────────────────────────────


def _validate() -> None:
    assert len(REPLAY_FIELDS) == N_FIELDS, (
        f"REPLAY_FIELDS: expected {N_FIELDS} fields, got {len(REPLAY_FIELDS)}"
    )
    assert all(isinstance(x, str) for x in REPLAY_FIELDS), "non-str field in REPLAY_FIELDS"

    # Format anchors for the synthetic structural fixture.
    assert REPLAY_FIELDS[0] == "W.10054", "field 0 format tag mismatch"
    entries = REPLAY_FIELDS[43].split("|")
    assert all(re.fullmatch(r"\d+-\d+", e) for e in entries), "field 43 entry format mismatch"
    assert REPLAY_FIELDS[88] and len(REPLAY_FIELDS[88]) == 96, "field 88 length mismatch"
    assert REPLAY_FIELDS[93] == "" and REPLAY_FIELDS[94] == "", "fields 93/94 must be empty"

    # HC1: fixture payload is cross-linked with the synthetic session.
    assert REPLAY_FIELDS[42] == REPLAY_SESSION["ip"], "field 42 != synthetic ip"
    assert REPLAY_FIELDS[87] == REPLAY_SESSION["serverTs"], "field 87 != synthetic serverTs"
    assert REPLAY_FIELDS[72] == REPLAY_SESSION["initTime"], "field 72 != synthetic initTime"
    embedded = int(REPLAY_SESSION["sessionId"].split("-h-")[1].split("-")[0])
    assert embedded == int(REPLAY_SESSION["serverTs"]) - 1, "synthetic sessionId timestamp mismatch"

    gap = int(REPLAY_SESSION["serverTs"]) - int(REPLAY_SESSION["initTime"])
    assert 4000 <= gap <= 7000, f"fixture initTime gap outside 4-7 s: {gap}"
    assert 500 <= int(REPLAY_SESSION["tC"]) <= 5000, "fixture tC outside 500-5000"

    e93 = int(entries[-2].split("-")[1])
    e94 = int(entries[-1].split("-")[1])
    assert e93 == int(REPLAY_FIELDS[74]) - int(REPLAY_FIELDS[72]), "entry-93 arithmetic mismatch"
    assert e93 < e94 <= e93 + 15, "entry-94 offset mismatch"


_validate()

# ─────────────────────────────────────────────────────────────────────────────
# Crypto helpers — identical recipes to the t3 brief (pycryptodome)
# ─────────────────────────────────────────────────────────────────────────────


def md5_hex(s: str) -> str:
    """MD5 hex of a UTF-8 string."""
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def encrypt_payload(fields: List[str], session_key: str) -> str:
    """w = AES-128-CBC(sessionKey, AES_IV, PKCS7('#'.join(fields))) → base64."""
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad

    pt = "#".join(fields).encode("utf-8")
    cipher = AES.new(session_key.encode("utf-8")[:16], AES.MODE_CBC, AES_IV)
    return base64.b64encode(cipher.encrypt(pad(pt, AES.block_size))).decode("ascii")


def assemble_token(region: str, session_id: str, w_b64: str, gather_cost) -> str:
    """token = b64([region, sessionId, w, tC, md5([tF,Q,w,tC,SALT].join('#'))].join('#'))."""
    t_c = str(gather_cost)
    p = md5_hex("#".join([region, session_id, w_b64, t_c, MD5_SECRET]))
    return base64.b64encode("#".join([region, session_id, w_b64, t_c, p]).encode("utf-8")).decode("ascii")


# ─────────────────────────────────────────────────────────────────────────────
# (3) Offline synthetic self-test (no network, no captured data)
# ─────────────────────────────────────────────────────────────────────────────


if __name__ == "__main__":
    _w_b64 = encrypt_payload(REPLAY_FIELDS, REPLAY_SESSION["sessionKey"])
    _token = assemble_token(
        REPLAY_SESSION["region"],
        REPLAY_SESSION["sessionId"],
        _w_b64,
        REPLAY_SESSION["tC"],
    )
    print(
        f"replay_template synthetic self-test: {len(REPLAY_FIELDS)} fields, "
        f"{len(_token)} token chars"
    )
    print("PASS: synthetic fixture works without captured session data")
