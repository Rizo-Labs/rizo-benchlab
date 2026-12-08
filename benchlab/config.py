"""Runtime configuration (environment driven, no secrets in source).

Native installs read /etc/rizobench/benchlab.env (deploy/linux/benchlab.env.example); containers take the same variables
from compose (deploy/docker/). Every setting is documented in CONFIGURATION.md. Secrets (the agent master key)
live in BENCHLAB_SECRETS_DIR, never in the database or the environment file.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("BENCHLAB_DATA", str(Path.home() / "benchlab-data")))
DB_PATH = DATA_DIR / "benchlab.db"
BACKUP_DIR = Path(os.environ.get("BENCHLAB_BACKUP_DIR", str(DATA_DIR / "backups")))
HANDOVER_FILE = DATA_DIR / "ADMIN-HANDOVER.txt"
STATIC_DIR = BASE_DIR / "static"
AGENT_SRC_DIR = BASE_DIR / "agent"
BUNDLE_DIR = Path(os.environ.get("BENCHLAB_BUNDLE_DIR", str(DATA_DIR / "agent-bundle")))
SECRETS_DIR = Path(os.environ.get("BENCHLAB_SECRETS_DIR", str(DATA_DIR / "secrets")))
HOST = os.environ.get("BENCHLAB_HOST", "127.0.0.1")
PORT = int(os.environ.get("BENCHLAB_PORT", "8472"))
# Public URL agents and browsers use (TLS terminated by the reverse proxy).
PUBLIC_URL = os.environ.get("BENCHLAB_PUBLIC_URL", f"http://{HOST}:{PORT}").rstrip("/")
# PEM of the CA that signs PUBLIC_URL's certificate; embedded in install commands so agents verify TLS from the start.
AGENT_CA_FILE = os.environ.get("BENCHLAB_AGENT_CA_FILE", "")
# Only these client networks may talk to the app (defence in depth behind the host firewall).
ALLOWED_NETS = [n.strip() for n in os.environ.get(
    "BENCHLAB_ALLOW", "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16").split(",") if n.strip()]
# Reverse proxies whose X-Forwarded-For is believed (the real client address is used for allow-listing and rate limits).
TRUSTED_PROXIES = [n.strip() for n in os.environ.get("BENCHLAB_TRUSTED_PROXIES", "").split(",") if n.strip()]
SESSION_HOURS = int(os.environ.get("BENCHLAB_SESSION_HOURS", "12"))
COOKIE_SECURE = os.environ.get("BENCHLAB_COOKIE_SECURE", "0") == "1"
# Procurement: ISO 4217 currency for prices and costs until an administrator chooses one (Procurement > Assumptions), and
# the default electricity price. Amounts are stored as entered; API field names keep their historical "_gbp" suffix.
CURRENCY = os.environ.get("BENCHLAB_CURRENCY", "GBP").strip().upper() or "GBP"
DEFAULT_KWH_PRICE = float(os.environ.get("BENCHLAB_DEFAULT_KWH_PRICE", "0.28"))

# Distributed scheduling
HEARTBEAT_OFFLINE_S = int(os.environ.get("BENCHLAB_OFFLINE_AFTER_S", "90"))
LEASE_S = int(os.environ.get("BENCHLAB_LEASE_S", "90"))
LEASE_GRACE_S = int(os.environ.get("BENCHLAB_AGENT_GRACE_S", "120"))
DISPATCH_ACK_S = int(os.environ.get("BENCHLAB_DISPATCH_ACK_S", "60"))
QUEUE_UNAVAILABLE_S = int(os.environ.get("BENCHLAB_QUEUE_UNAVAILABLE_S", "1800"))
POLL_MAX_WAIT_S = int(os.environ.get("BENCHLAB_POLL_MAX_WAIT_S", "25"))
TOKEN_DEFAULT_MIN = int(os.environ.get("BENCHLAB_TOKEN_MINUTES", "30"))
MAX_ACTIVE_RUNS = int(os.environ.get("BENCHLAB_MAX_ACTIVE_RUNS", "200"))
MAX_BODY_BYTES = int(os.environ.get("BENCHLAB_MAX_BODY_BYTES", str(4 * 1048576)))
