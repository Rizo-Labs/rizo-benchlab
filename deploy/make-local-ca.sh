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
# P-256 keys with the curve named, not spelled out: LibreSSL (the macOS openssl) otherwise writes explicit curve
# parameters, which OpenSSL 3 (and so the agents' TLS) rejects.
openssl ecparam -name prime256v1 -genkey -noout -param_enc named_curve -out "$OUT/ca-key.pem"
openssl ecparam -name prime256v1 -genkey -noout -param_enc named_curve -out "$OUT/server-key.pem"
# A self-contained request config, so that no system openssl.cnf adds its own extensions: OpenSSL 1.1 would otherwise
# combine its default v3_ca section with ours into duplicate extensions, and reject the CA it just made.
reqcnf() { printf '[req]\ndistinguished_name=dn\nprompt=no\n%s\n[dn]\nCN=%s\n[v3]\n%s\n' "$1" "$2" "${3:-}"; }
openssl req -new -x509 -key "$OUT/ca-key.pem" -days 3650 -out "$OUT/ca.pem" \
  -config <(reqcnf "x509_extensions=v3" "BenchLab local CA ($NAME)" \
    "basicConstraints=critical,CA:TRUE,pathlen:0
keyUsage=critical,keyCertSign,cRLSign
subjectKeyIdentifier=hash") 2>/dev/null
openssl req -new -key "$OUT/server-key.pem" -out "$OUT/server.csr" -config <(reqcnf "" "$NAME") 2>/dev/null
openssl x509 -req -in "$OUT/server.csr" -CA "$OUT/ca.pem" -CAkey "$OUT/ca-key.pem" -CAcreateserial -days 825 \
  -extfile <(printf 'subjectAltName=%s\nbasicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid\n' "$SAN") \
  -out "$OUT/server-leaf.pem" 2>/dev/null
cat "$OUT/server-leaf.pem" "$OUT/ca.pem" > "$OUT/server.pem"
rm -f "$OUT/server.csr" "$OUT/server-leaf.pem" "$OUT/ca.srl"
chmod 0644 "$OUT/ca.pem" "$OUT/server.pem"
echo "CA: $OUT/ca.pem   server certificate: $OUT/server.pem   key: $OUT/server-key.pem   (SAN $SAN)"
