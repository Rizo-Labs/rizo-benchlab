"""Agent request signing (protocol RB1), shared by the agent and the central server.

The agent's secret never crosses the wire after enrollment. Each request carries
    Authorization: RB1 id=<agent uid>,ts=<unix seconds>,nonce=<32 hex>,sig=<64 hex>
where sig = HMAC-SHA256(secret, METHOD \n PATH \n ts \n nonce \n SHA256(body)).
The server rejects timestamps outside ±MAX_SKEW and any nonce seen within the window, so a captured request cannot
be replayed, and a body cannot be altered without invalidating the signature.
"""
import hashlib
import hmac
import re
import secrets
import time

MAX_SKEW = 300
SCHEME = "RB1"
_HDR = re.compile(r"^RB1 id=(h_[0-9a-f]{16}),ts=(\d{9,11}),nonce=([0-9a-f]{32}),sig=([0-9a-f]{64})$")


def canonical(method, path, ts, nonce, body):
    return "\n".join([method.upper(), path, str(ts), nonce, hashlib.sha256(body or b"").hexdigest()]).encode()


def sign(secret, method, path, body, ts=None, nonce=None):
    ts = int(ts if ts is not None else time.time())
    nonce = nonce or secrets.token_hex(16)
    sig = hmac.new(bytes.fromhex(secret), canonical(method, path, ts, nonce, body), hashlib.sha256).hexdigest()
    return ts, nonce, sig


def header(agent_id, secret, method, path, body, ts=None, nonce=None):
    ts, nonce, sig = sign(secret, method, path, body, ts=ts, nonce=nonce)
    return f"{SCHEME} id={agent_id},ts={ts},nonce={nonce},sig={sig}"


def parse(value):
    m = _HDR.match(value or "")
    if not m:
        return None
    return {"id": m.group(1), "ts": int(m.group(2)), "nonce": m.group(3), "sig": m.group(4)}


def verify(secret, method, path, body, parsed):
    expect = hmac.new(bytes.fromhex(secret), canonical(method, path, parsed["ts"], parsed["nonce"], body), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expect, parsed["sig"])


def derive_secret(master_key, agent_uid, generation):
    """Per-agent secret derived from the server master key: nothing secret is stored per agent in the database.
    Rotating = incrementing generation; revocation = a flag checked before verification."""
    return hmac.new(master_key, f"rizobench-agent:{agent_uid}:{generation}".encode(), hashlib.sha256).hexdigest()
