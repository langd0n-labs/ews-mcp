"""Enterprise-level structured logging configuration."""

import logging
import sys
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict

from ..utils import redact_error_message


class DiagnosticRedactionFilter(logging.Filter):
    """Redact formatted diagnostics before any configured handler writes them."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "_diagnostics_redacted", False):
            return True
        record.msg = redact_error_message(record.getMessage())
        record.args = ()
        if record.exc_info:
            trace = traceback.TracebackException(*record.exc_info)
            record.exc_text = "\n".join(
                redact_error_message(part.removesuffix("\n")) for part in trace.format()
            )
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact_error_message(record.exc_text)
        if record.stack_info:
            record.stack_info = redact_error_message(record.stack_info)
        record._diagnostics_redacted = True
        return True


_diagnostic_redaction = DiagnosticRedactionFilter()


# Fields whose values must be redacted before being written to any log (audit
# or otherwise). Match is case-insensitive and substring-based so variants
# like "client_secret", "access_token", "auth_token" are covered.
_SENSITIVE_KEY_PATTERNS: tuple = (
    "password", "token", "secret", "api_key", "apikey", "authorization",
    # Mail content — bodies can contain PII, attachments are base64 blobs.
    "body", "html_body", "text_body",
    "file_content", "content_base64", "mime_content", "mime_content_base64",
    "inline_attachments",
)


def _is_sensitive(key: str) -> bool:
    # Normalise hyphens to underscores so header-style spellings
    # (`X-API-Key`, `Auth-Token`) match the same patterns as snake_case
    # field names (`api_key`, `auth_token`).
    lower = str(key).lower().replace("-", "_")
    return any(pattern in lower for pattern in _SENSITIVE_KEY_PATTERNS)


def redact_sensitive(obj: Any, max_str: int = 200) -> Any:
    """Return a copy of obj with sensitive fields replaced by "[redacted]".

    - Dict keys that match _SENSITIVE_KEY_PATTERNS are replaced whole-value.
    - Lists/tuples are walked recursively.
    - Long strings are truncated so a single audit line cannot grow unbounded.
    """
    if obj is None:
        return None
    if isinstance(obj, str):
        if len(obj) > max_str:
            return obj[: max_str - 3] + "..."
        return obj
    if isinstance(obj, (int, float, bool)):
        return obj
    if isinstance(obj, dict):
        redacted: Dict[str, Any] = {}
        for key, value in obj.items():
            if _is_sensitive(key):
                if isinstance(value, (list, tuple)):
                    redacted[key] = f"[redacted: {len(value)} item(s)]"
                elif isinstance(value, str):
                    redacted[key] = f"[redacted: {len(value)} chars]"
                else:
                    redacted[key] = "[redacted]"
            else:
                redacted[key] = redact_sensitive(value, max_str)
        return redacted
    if isinstance(obj, (list, tuple)):
        return [redact_sensitive(item, max_str) for item in obj]
    # Fallback: stringify and truncate.
    try:
        text = str(obj)
    except Exception:
        return "[non-serializable]"
    if len(text) > max_str:
        return text[: max_str - 3] + "..."
    return text


DEFAULT_LOG_DIR = Path("logs")
FALLBACK_LOG_DIR = Path("/tmp/ews_mcp_logs")


def resolve_log_dir(preferred: Path = DEFAULT_LOG_DIR) -> Path:
    """Return a writable log directory, falling back to /tmp when needed."""
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        return preferred
    except OSError as e:
        fallback = FALLBACK_LOG_DIR
        logging.warning(f"Cannot create log directory {preferred}: {e}")
        fallback.mkdir(parents=True, exist_ok=True)
        logging.info(f"Using fallback log directory: {fallback}")
        return fallback


def setup_logging(log_level: str = "INFO") -> None:
    """Configure enterprise-level logging.

    - Console (stderr): Minimal monitoring info only
    - File (rotating): Complete troubleshooting logs
    - MCP requires stdout clean for JSON-RPC protocol
    """
    log_dir = resolve_log_dir()

    # Console handler: INFO level for monitoring
    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(logging.Formatter(
        '%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    ))

    # File handler: DEBUG level for troubleshooting (with rotation)
    file_handler = RotatingFileHandler(
        log_dir / "ews-mcp.log",
        maxBytes=10*1024*1024,  # 10MB
        backupCount=5
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s'
    ))

    # Error file handler: ERROR level for quick error review
    error_handler = RotatingFileHandler(
        log_dir / "ews-mcp-errors.log",
        maxBytes=10*1024*1024,  # 10MB
        backupCount=3
    )
    error_handler.setLevel(logging.ERROR)
    error_handler.setFormatter(file_handler.formatter)

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, log_level.upper()))
    for handler in (console_handler, file_handler, error_handler):
        root_logger.addHandler(handler)
    for handler in root_logger.handlers:
        handler.addFilter(_diagnostic_redaction)

    # External library logging: WARNING to reduce noise
    logging.getLogger("exchangelib").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    logging.getLogger("requests_ntlm").setLevel(logging.WARNING)

    # Log startup
    logging.getLogger(__name__).info("Logging initialized: console=INFO, file=DEBUG, errors=ERROR")


class AuditLogger:
    """Enterprise audit logger for compliance and security."""

    def __init__(self):
        self.logger = logging.getLogger("audit")

        # Add dedicated audit log file
        log_dir = resolve_log_dir()

        audit_handler = RotatingFileHandler(
            log_dir / "audit.log",
            maxBytes=20*1024*1024,  # 20MB
            backupCount=10  # Keep more audit history
        )
        audit_handler.setFormatter(logging.Formatter(
            '%(asctime)s | %(levelname)s | %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S'
        ))
        audit_handler.addFilter(_diagnostic_redaction)
        self.logger.addHandler(audit_handler)
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False  # Don't duplicate to root logger

    def log_operation(
        self,
        operation: str,
        user: str,
        success: bool,
        details: Dict[str, Any] = None
    ) -> None:
        """Log operation for audit trail.

        Sensitive fields in `details` (passwords, tokens, email bodies,
        attachment bytes) are redacted before being written to audit.log.
        """
        message = f"op={operation} | user={user} | success={success}"
        if details:
            safe_details = redact_sensitive(details)
            message += f" | {safe_details}"

        if success:
            self.logger.info(message)
        else:
            self.logger.warning(message)
