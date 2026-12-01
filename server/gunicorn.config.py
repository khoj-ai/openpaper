# filepath: annotated-paper/server/gunicorn.conf.py
import multiprocessing
import os

from app.logging_config import build_formatter

# Bind address and port
# Use environment variable PORT if available, otherwise default to 8000
port = os.getenv("PORT", "8000")
bind = f"0.0.0.0:{port}"

# Number of worker processes. Prefer an explicit GUNICORN_WORKERS in containers
# so worker count (and memory budget) stays fixed regardless of host CPU count;
# fall back to (2 * cpu_count) + 1 when unset.
workers = int(os.getenv("GUNICORN_WORKERS") or (multiprocessing.cpu_count() * 2) + 1)

# Worker class for ASGI applications (FastAPI)
worker_class = "uvicorn.workers.UvicornWorker"

# Logging
# Use '-' for stdout/stderr
accesslog = "-"
errorlog = "-"
loglevel = os.getenv(
    "GUNICORN_LOG_LEVEL", "info"
)  # e.g., debug, info, warning, error, critical

# Workers pick up the shared format when they import the app, but the arbiter
# never does — and the arbiter is what reports worker timeouts and SIGKILLs.
logconfig_dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"openpaper": {"()": build_formatter}},
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "openpaper",
            "stream": "ext://sys.stderr",
        }
    },
    "root": {"level": loglevel.upper(), "handlers": ["console"]},
    "loggers": {
        "gunicorn.error": {
            "level": loglevel.upper(),
            "handlers": ["console"],
            "propagate": False,
        },
        "gunicorn.access": {
            "level": "INFO",
            "handlers": ["console"],
            "propagate": False,
        },
    },
}

# Reload workers when code changes (useful for development, disable in production)
# reload = True

# Other settings (optional)
timeout = 300  # Workers silent for more than this many seconds are killed and restarted
keepalive = 30  # The number of seconds to wait for requests on a Keep-Alive connection
worker_connections = 1000  # Max number of simultaneous clients per worker
threads = 1  # Number of threads per worker (Uvicorn handles concurrency well, often 1 is fine)

# Recycle workers periodically so long-lived heap fragmentation stays flat;
# jitter staggers restarts across workers. Set GUNICORN_MAX_REQUESTS=0 to disable.
max_requests = int(os.getenv("GUNICORN_MAX_REQUESTS", "2000"))
max_requests_jitter = int(os.getenv("GUNICORN_MAX_REQUESTS_JITTER", "200"))

# Environment variables to pass to workers (if needed)
# raw_env = ["VAR1=value1", "VAR2=value2"]

# Forwarded headers (if behind a proxy like Nginx)
forwarded_allow_ips = "*"  # Trust all proxies, adjust if needed
proxy_headers = True  # Enable reading proxy headers (X-Forwarded-For, etc.)
