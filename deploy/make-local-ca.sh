#!/usr/bin/env bash
# Create a small private CA and a server certificate for a BenchLab server, for labs without an existing PKI.
#   deploy/make-local-ca.sh OUTDIR benchlab.example.internal [192.0.2.10 ...]
# OUTDIR receives ca.pem (give to BenchLab as the agent CA), ca-key.pem (keep offline; only needed to reissue),
# server.pem (full chain) and server-key.pem (for your TLS proxy). Uses the local openssl; nothing leaves this host.
# Do not install ca.pem into system trust stores you do not control; agents pin it explicitly.
set -euo pipefail
OUT=${1:?usage: make-local-ca.sh OUTDIR DNSNAME [IP...]}; NAME=${2:?DNS name}; shift 2
command -v openssl >/dev/null || { echo "openssl is required" >&2; exit 1; }
[ ! -e "$OUT/ca-key.pem" ] || { echo "$OUT already holds a CA; refusing to overwrite" >&2; exit 1; }
umask 077; mkdir -p "$OUT"
SAN="DNS:$NAME"; for ip in "$@"; do SAN="$SAN,IP:$ip"; done
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 -subj "/CN=BenchLab local CA ($NAME)" \
  -addext "basicConstraints=critical,CA:TRUE,pathlen:0" -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -keyout "$OUT/ca-key.pem" -out "$OUT/ca.pem" 2>/dev/null
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=$NAME" -keyout "$OUT/server-key.pem" -out "$OUT/server.csr" 2>/dev/null
openssl x509 -req -in "$OUT/server.csr" -CA "$OUT/ca.pem" -CAkey "$OUT/ca-key.pem" -CAcreateserial -days 825 \
  -extfile <(printf 'subjectAltName=%s\nbasicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n' "$SAN") \
  -out "$OUT/server-leaf.pem" 2>/dev/null
cat "$OUT/server-leaf.pem" "$OUT/ca.pem" > "$OUT/server.pem"
rm -f "$OUT/server.csr" "$OUT/server-leaf.pem" "$OUT/ca.srl"
chmod 0644 "$OUT/ca.pem" "$OUT/server.pem"
echo "CA: $OUT/ca.pem   server certificate: $OUT/server.pem   key: $OUT/server-key.pem   (SAN $SAN)"
