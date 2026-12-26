"""
Authentication System for Foresight MCP
Provides API key-based authentication with secure password hashing.
"""

import contextvars
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum

from fastmcp.server.middleware import Middleware as _Middleware
from fastmcp.tools.base import ToolResult
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_REQUEST, TextContent

from .config import DB_PATH
from .connection_pool import get_pool
from .sql_helpers import join_sql_parts
from .tenant_middleware import resolve_tenant_id_from_message

logger = logging.getLogger(__name__)

# Optional dependencies for password hashing. The modules are imported at module
# scope so their real types are available; availability is tracked by the HAS_*
# flags and every use site is guarded on the flag, not on the module object.
try:
    from argon2 import PasswordHasher

    HAS_ARGON2 = True
except Exception:
    HAS_ARGON2 = False

try:
    import bcrypt

    HAS_BCRYPT = True
except Exception:
    HAS_BCRYPT = False


class Role(Enum):
    """User roles with associated permissions."""

    ADMIN = "admin"
    USER = "user"
    READONLY = "readonly"


@dataclass
class User:
    """User information for authentication."""

    user_id: str
    username: str
    email: str
    role: Role
    is_active: bool = True
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_login: datetime | None = None
    # Hashed password (Argon2, bcrypt, or PBKDF2-SHA256)
    password_hash: str = ""
    # API key for programmatic access
    api_key: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    # Associated tenant(s) - empty list means access to all tenants
    tenant_access: list[str] = field(default_factory=list)


class AuthError(Exception):
    """Authentication-related errors."""


_VALID_TENANT_RE = re.compile(r"^[a-zA-Z0-9_\-]{1,64}$")

# Seconds between last_login writes for a key-authenticated request. The key
# is revalidated per call so revocation is immediate, but the write does not
# have to be: a per-request UPDATE + commit turned every API-key read into a
# transaction on the user's row.
_API_KEY_LOGIN_INTERVAL_SECONDS = 300


def _utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def _env_truthy(value: str | None) -> bool:
    """Interpret common truthy environment-variable values."""
    if value is None:
        return False
    return value.lower() in {"1", "true", "yes", "on"}


class _BindState:
    """Mutable module state for the auth gate."""

    host: str | None = None


def set_bind_host(host: str | None) -> None:
    """Record the interface the HTTP surface is bound to.

    ``_should_require_api_key`` consults this to restrict the
    ``FORESIGHT_ALLOW_UNAUTHENTICATED`` escape hatch to loopback binds. The
    server's ``main()`` sets it from its resolved transport host; when unset,
    the ``FORESIGHT_HOST`` env var (or the ``127.0.0.1`` default) is used.
    """
    _BindState.host = host


def _host_is_loopback(host: str) -> bool:
    """Return True if ``host`` resolves to a loopback address."""
    unclean = (host or "").strip().lower()
    if unclean in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(unclean).is_loopback
    except ValueError:
        pass
    try:
        return socket.gethostbyname(unclean).startswith("127.")
    except socket.gaierror:
        return False


def _should_require_api_key() -> bool:
    """Require API keys by default unless an explicit local override disables it.

    The ``FORESIGHT_ALLOW_UNAUTHENTICATED`` escape hatch is honored only when
    the effective bind host is loopback. A non-loopback (network-facing) bind
    always requires auth, so deploying with the flag set cannot silently expose
    an unauthenticated service.
    """
    explicit = os.environ.get("FORESIGHT_REQUIRE_API_KEY")
    if explicit is not None:
        return _env_truthy(explicit)
    if not _env_truthy(os.environ.get("FORESIGHT_ALLOW_UNAUTHENTICATED")):
        return True
    host = _BindState.host or os.environ.get("FORESIGHT_HOST", "127.0.0.1")
    return not _host_is_loopback(host)


def _parse_db_timestamp(value: str | None) -> datetime | None:
    """Parse stored timestamps and normalize legacy naive values to UTC."""
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _validate_tenant_id(tenant_id: str) -> None:
    """Raise AuthError if tenant_id is not a safe alphanumeric slug."""
    if not tenant_id or not _VALID_TENANT_RE.match(tenant_id):
        raise AuthError("Invalid tenant_id: must be 1-64 alphanumeric/underscore/hyphen characters")


class AuthManager:
    """Manages user authentication and authorization."""

    def __init__(self, db_path: str | None = DB_PATH):
        self.db_path = db_path
        self._init_db()

    def _init_db(self) -> None:
        """Initialize authentication tables."""
        pool = get_pool(self.db_path)
        conn = pool.acquire()

        try:
            # Users table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    role TEXT NOT NULL,
                    is_active BOOLEAN DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_login TEXT,
                    password_hash TEXT NOT NULL,
                    api_key TEXT UNIQUE NOT NULL,
                    tenant_access TEXT  -- JSON array of tenant IDs, empty = all
                )
            """)

            # Sessions table for tracking active sessions
            conn.execute("""
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    session_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    ip_address TEXT,
                    user_agent TEXT,
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                )
            """)

            # Create indexes
            conn.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_users_api_key ON users(api_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user ON auth_sessions(user_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_expires ON auth_sessions(expires_at)")

            conn.commit()
        finally:
            pool.release(conn)

    def _hash_password(self, password: str) -> str:
        """Hash a password using Argon2, bcrypt, or PBKDF2-SHA256."""
        # Use optional dependencies if available
        if HAS_ARGON2:
            ph = PasswordHasher()
            return ph.hash(password)
        # Fallback to bcrypt
        if HAS_BCRYPT:
            hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt())
            return hashed.decode("utf-8")
        # Final fallback: PBKDF2-SHA256 from the Python standard library
        iterations = 600_000
        salt = secrets.token_hex(16)
        hash_bytes = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            iterations,
        ).hex()
        return f"pbkdf2_sha256${iterations}${salt}${hash_bytes}"

    def _verify_password(self, password: str, password_hash: str) -> bool:
        """Verify a password against its stored Argon2, bcrypt, PBKDF2, or legacy hash."""
        result = (
            self._verify_argon2(password, password_hash)
            or self._verify_bcrypt(password, password_hash)
            or self._verify_pbkdf2(password, password_hash)
            or self._verify_legacy_sha256(password, password_hash)
        )
        return result if result is not None else False

    def _verify_argon2(self, password: str, password_hash: str) -> bool | None:
        """Try Argon2 verification. Returns None if argon2 unavailable or hash incompatible."""
        if not HAS_ARGON2:
            return None
        try:
            ph = PasswordHasher()
            return ph.verify(password_hash, password)
        except Exception:
            logger.debug("argon2 verification failed; trying next fallback")
            return None

    def _verify_bcrypt(self, password: str, password_hash: str) -> bool | None:
        """Try bcrypt verification. Returns None if bcrypt unavailable or hash incompatible."""
        if not HAS_BCRYPT:
            return None
        try:
            return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
        except Exception:
            logger.debug("bcrypt verification failed; trying next fallback")
            return None

    def _verify_pbkdf2(self, password: str, password_hash: str) -> bool | None:
        """Try PBKDF2 verification. Returns None if hash format doesn't match."""
        if not password_hash.startswith("pbkdf2_sha256$"):
            return None
        try:
            _, iteration_str, salt, stored_hash = password_hash.split("$", 3)
            calc_hash = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                salt.encode("utf-8"),
                int(iteration_str),
            ).hex()
            return secrets.compare_digest(calc_hash, stored_hash)
        except Exception:
            return False

    def _verify_legacy_sha256(self, password: str, password_hash: str) -> bool | None:
        """Try legacy SHA256 verification. Returns None if hash format doesn't match."""
        if not password_hash.startswith("sha256$"):
            return None
        try:
            _, salt, stored_hash = password_hash.split("$")
            calc_hash = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
            return secrets.compare_digest(calc_hash, stored_hash)
        except Exception:
            return False

    def create_user(
        self,
        username: str,
        email: str,
        password: str,
        role: Role = Role.USER,
        tenant_access: list[str] | None = None,
    ) -> User:
        """Create a new user."""
        if tenant_access is None:
            tenant_access = []  # Empty means access to all tenants

        # Validate every tenant_id being granted access
        for tid in tenant_access:
            _validate_tenant_id(tid)

        user_id = secrets.token_urlsafe(32)
        password_hash = self._hash_password(password)
        api_key = secrets.token_urlsafe(32)

        tenant_access_json = json.dumps(tenant_access)

        pool = get_pool(self.db_path)
        conn = pool.acquire()

        try:
            conn.execute(
                """
                INSERT INTO users (user_id, username, email, role, is_active, created_at,
                                 password_hash, api_key, tenant_access)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    user_id,
                    username,
                    email,
                    role.value,
                    True,
                    _utcnow().isoformat(),
                    password_hash,
                    api_key,
                    tenant_access_json,
                ),
            )
            conn.commit()

            return User(
                user_id=user_id,
                username=username,
                email=email,
                role=role,
                is_active=True,
                created_at=_utcnow(),
                password_hash=password_hash,
                api_key=api_key,
                tenant_access=tenant_access,
            )
        finally:
            pool.release(conn)

    def authenticate_user(self, username: str, password: str) -> User | None:
        """Authenticate a user with username/password."""
        pool = get_pool(self.db_path)
        conn = pool.acquire()

        try:
            cursor = conn.execute(
                """
                SELECT user_id, username, email, role, is_active, created_at, last_login,
                       password_hash, api_key, tenant_access
                FROM users
                WHERE username = ? AND is_active = ?
            """,
                (username, True),
            )

            row = cursor.fetchone()
            if not row:
                return None

            user_id = row["user_id"]
            username = row["username"]
            email = row["email"]
            role_str = row["role"]
            is_active = row["is_active"]
            created_at_str = row["created_at"]
            last_login_str = row["last_login"]
            password_hash = row["password_hash"]
            api_key = row["api_key"]
            tenant_access_json = row["tenant_access"]

            if not self._verify_password(password, password_hash):
                return None

            # Update last login
            conn.execute(
                """
                UPDATE users SET last_login = ? WHERE user_id = ?
            """,
                (_utcnow().isoformat(), user_id),
            )
            conn.commit()

            return User(
                user_id=user_id,
                username=username,
                email=email,
                role=Role(role_str),
                is_active=bool(is_active),
                created_at=_parse_db_timestamp(created_at_str) or _utcnow(),
                last_login=_parse_db_timestamp(last_login_str),
                password_hash=password_hash,
                api_key=api_key,
                tenant_access=json.loads(tenant_access_json) if tenant_access_json else [],
            )
        finally:
            pool.release(conn)

    def authenticate_api_key(self, api_key: str) -> User | None:
        """Authenticate a user by API key."""
        pool = get_pool(self.db_path)
        conn = pool.acquire()

        try:
            cursor = conn.execute(
                """
                SELECT user_id, username, email, role, is_active, created_at, last_login,
                       password_hash, api_key, tenant_access
                FROM users
                WHERE api_key = ? AND is_active = ?
            """,
                (api_key, True),
            )

            row = cursor.fetchone()
            if not row:
                return None

            user_id = row["user_id"]
            username = row["username"]
            email = row["email"]
            role_str = row["role"]
            is_active = row["is_active"]
            created_at_str = row["created_at"]
            last_login_str = row["last_login"]
            password_hash = row["password_hash"]
            api_key = row["api_key"]
            tenant_access_json = row["tenant_access"]

            # Record the login, but not on every request: the key itself is
            # revalidated above, so a revoked key stops working immediately.
            now = _utcnow()
            last_seen = _parse_db_timestamp(last_login_str)
            if last_seen is None or (now - last_seen).total_seconds() >= _API_KEY_LOGIN_INTERVAL_SECONDS:
                conn.execute(
                    """
                UPDATE users SET last_login = ? WHERE user_id = ?
            """,
                    (now.isoformat(), user_id),
                )
                conn.commit()

            return User(
                user_id=user_id,
                username=username,
                email=email,
                role=Role(role_str),
                is_active=bool(is_active),
                created_at=_parse_db_timestamp(created_at_str) or _utcnow(),
                last_login=_parse_db_timestamp(last_login_str),
                password_hash=password_hash,
                api_key=api_key,
                tenant_access=json.loads(tenant_access_json) if tenant_access_json else [],
            )
        finally:
            pool.release(conn)

    _USER_COLUMNS = (
        "user_id, username, email, role, is_active, created_at, last_login, password_hash, api_key, tenant_access"
    )

    @staticmethod
    def _row_to_user(row) -> User:
        return User(
            user_id=row["user_id"],
            username=row["username"],
            email=row["email"],
            role=Role(row["role"]),
            is_active=bool(row["is_active"]),
            created_at=_parse_db_timestamp(row["created_at"]) or _utcnow(),
            last_login=_parse_db_timestamp(row["last_login"]),
            password_hash=row["password_hash"],
            api_key=row["api_key"],
            tenant_access=json.loads(row["tenant_access"]) if row["tenant_access"] else [],
        )

    def get_user_by_username(self, username: str) -> User | None:
        """Fetch a user by username (active or not)."""
        pool = get_pool(self.db_path)
        conn = pool.acquire()
        try:
            cursor = conn.execute(
                join_sql_parts("SELECT ", self._USER_COLUMNS, " FROM users WHERE username = ?"),
                (username,),
            )
            row = cursor.fetchone()
            return self._row_to_user(row) if row else None
        finally:
            pool.release(conn)

    def get_user_by_id(self, user_id: str) -> User | None:
        """Fetch a user by user id (active or not).

        OAuth access tokens carry the user id as their ``subject``, which is an
        opaque token (``create_user``), so a subject cannot be resolved by name.
        """
        pool = get_pool(self.db_path)
        conn = pool.acquire()
        try:
            cursor = conn.execute(
                join_sql_parts("SELECT ", self._USER_COLUMNS, " FROM users WHERE user_id = ?"),
                (user_id,),
            )
            row = cursor.fetchone()
            return self._row_to_user(row) if row else None
        finally:
            pool.release(conn)

    def list_users(self) -> list[User]:
        """List all users (provisioning/audit view; does not expose secrets)."""
        pool = get_pool(self.db_path)
        conn = pool.acquire()
        try:
            cursor = conn.execute(join_sql_parts("SELECT ", self._USER_COLUMNS, " FROM users ORDER BY username"))
            return [self._row_to_user(row) for row in cursor.fetchall()]
        finally:
            pool.release(conn)

    def rotate_api_key(self, username: str) -> str | None:
        """Issue a new API key for a user; returns the new key or None."""
        new_key = secrets.token_urlsafe(32)
        pool = get_pool(self.db_path)
        conn = pool.acquire()
        try:
            cursor = conn.execute(
                "UPDATE users SET api_key = ? WHERE username = ?",
                (new_key, username),
            )
            conn.commit()
            return new_key if cursor.rowcount else None
        finally:
            pool.release(conn)

    def validate_user_tenant_access(self, user: User, tenant_id: str) -> bool:
        """Check if a user has access to a specific tenant."""
        _validate_tenant_id(tenant_id)
        # Empty tenant_access means access to all tenants
        if not user.tenant_access:
            return True
        return tenant_id in user.tenant_access

    def create_session(self, user: User, ip_address: str = "", user_agent: str = "") -> str:
        """Create a new authentication session."""
        session_id = secrets.token_urlsafe(32)
        expires_at = _utcnow() + timedelta(hours=24)

        pool = get_pool(self.db_path)
        conn = pool.acquire()

        try:
            conn.execute(
                """
                INSERT INTO auth_sessions (session_id, user_id, created_at, expires_at, ip_address, user_agent)
                VALUES (?, ?, ?, ?, ?, ?)
            """,
                (
                    session_id,
                    user.user_id,
                    _utcnow().isoformat(),
                    expires_at.isoformat(),
                    ip_address,
                    user_agent,
                ),
            )
            conn.commit()
            return session_id
        finally:
            pool.release(conn)

    def validate_session(self, session_id: str) -> User | None:
        """Validate a session and return the associated user."""
        pool = get_pool(self.db_path)
        conn = pool.acquire()

        try:
            cursor = conn.execute(
                """
                SELECT u.user_id, u.username, u.email, u.role, u.is_active, u.created_at, u.last_login,
                       u.password_hash, u.api_key, u.tenant_access, s.expires_at
                FROM auth_sessions s
                JOIN users u ON s.user_id = u.user_id
                WHERE s.session_id = ? AND s.expires_at > ? AND u.is_active = ?
            """,
                (session_id, _utcnow().isoformat(), True),
            )

            row = cursor.fetchone()
            if not row:
                return None

            return User(
                user_id=row["user_id"],
                username=row["username"],
                email=row["email"],
                role=Role(row["role"]),
                is_active=bool(row["is_active"]),
                created_at=_parse_db_timestamp(row["created_at"]) or _utcnow(),
                last_login=_parse_db_timestamp(row["last_login"]),
                password_hash=row["password_hash"],
                api_key=row["api_key"],
                tenant_access=json.loads(row["tenant_access"]) if row["tenant_access"] else [],
            )
        finally:
            pool.release(conn)

    def cleanup_expired_sessions(self) -> int:
        """Remove expired sessions and return count of removed sessions."""
        pool = get_pool(self.db_path)
        conn = pool.acquire()

        try:
            cursor = conn.execute(
                """
                DELETE FROM auth_sessions WHERE expires_at < ?
            """,
                (_utcnow().isoformat(),),
            )
            deleted_count = cursor.rowcount
            conn.commit()
            return deleted_count
        finally:
            pool.release(conn)


# Global auth manager instance
class _AuthManagerSingleton:
    """Thread-safe singleton holder for AuthManager."""

    def __init__(self):
        self._instance: AuthManager | None = None
        self._lock = __import__("threading").RLock()

    def get(self) -> AuthManager:
        with self._lock:
            if self._instance is None:
                self._instance = AuthManager()
            return self._instance

    def reset(self) -> None:
        with self._lock:
            self._instance = None


_auth_manager = _AuthManagerSingleton()


def get_auth_manager() -> AuthManager:
    """Get the global auth manager instance."""
    if isinstance(_auth_manager, _AuthManagerSingleton):
        return _auth_manager.get()
    return _auth_manager  # Direct AuthManager instance (e.g., test monkeypatch)


def initialize_default_users() -> None:
    """Create default users if none exist."""
    auth_manager = get_auth_manager()

    # Check if any users exist
    pool_conn = get_pool(DB_PATH)
    conn = pool_conn.acquire()

    try:
        cursor = conn.execute("SELECT COUNT(*) AS user_count FROM users")
        row = cursor.fetchone()
        count = row["user_count"]

        if count == 0:
            # Create default admin user
            admin_password = secrets.token_urlsafe(32)  # Increase to 32 chars for stronger password
            auth_manager.create_user(
                username="admin",
                email="admin@foresight.local",
                password=admin_password,
                role=Role.ADMIN,
                tenant_access=[],  # Access to all tenants
            )

            # In a real system, you'd output this securely via separate channel
            # For now, we'll just note it was created without exposing password
            logger.info("Default admin user created (password generated securely)")

            # Create a default readonly user for testing
            readonly_password = secrets.token_urlsafe(32)
            auth_manager.create_user(
                username="readonly",
                email="readonly@foresight.local",
                password=readonly_password,
                role=Role.READONLY,
                tenant_access=["default"],  # Only access to default tenant
            )

            logger.info("Default readonly user created (password generated securely)")
    finally:
        pool_conn.release(conn)


# FastMCP authentication middleware


# ---------------------------------------------------------------------------
# Caller identity
# ---------------------------------------------------------------------------
#
# A tool body cannot see the request message, so the middleware binds who the
# request was authenticated as before the tool runs and resets it afterwards.
# Tool bodies that make authorization decisions read it instead of trusting a
# caller-supplied ``user_id``.

_CALLER_USER: contextvars.ContextVar[User | None] = contextvars.ContextVar("foresight_caller_user", default=None)


def set_caller_identity(user: User) -> contextvars.Token[User | None]:
    """Bind the authenticated caller for the current request.

    The middleware calls this on the way in and passes the returned token to
    :func:`reset_caller_identity`. In-process callers that authenticated
    themselves may bind it directly, and must reset the token.
    """
    return _CALLER_USER.set(user)


def reset_caller_identity(token: contextvars.Token[User | None]) -> None:
    """Restore the caller identity that was in effect before the bound request."""
    _CALLER_USER.reset(token)


def get_caller_user() -> User | None:
    """Return the authenticated caller, or ``None`` when auth is not enforced."""
    return _CALLER_USER.get()


def get_caller_user_id() -> str | None:
    """Return the authenticated caller's user id, or ``None``."""
    user = _CALLER_USER.get()
    return user.user_id if user is not None else None


def get_caller_role() -> Role | None:
    """Return the authenticated caller's role, or ``None``."""
    user = _CALLER_USER.get()
    return user.role if user is not None else None


def caller_is_readonly() -> bool:
    """Return True when the bound caller is a read-only principal.

    Read tools that also write - ``inject_context`` reinforcing the memories it
    surfaced, ``reflect`` touching the mental models it answers from - consult
    this so a read-only credential gets the read without the side effect.
    """
    return get_caller_role() is Role.READONLY


def auth_enforced() -> bool:
    """Return True when the server requires an authenticated principal.

    API-key mode is enforced unless an explicit local override disables it, and
    OAuth mode always is: ``server`` installs ``ForesightOAuthProvider`` in place
    of ``AuthMiddleware`` when ``FORESIGHT_OAUTH_BASE_URL`` is set, so the
    API-key switch says nothing about it. Tool bodies use this to tell "no
    caller because nobody authenticated" from "no caller because auth is off".
    """
    if os.environ.get("FORESIGHT_OAUTH_BASE_URL"):
        return True
    explicit = (os.environ.get("FORESIGHT_REQUIRE_API_KEY") or "").strip().lower()
    return explicit not in {"", "0", "false", "no", "off"}


# The read surfaces a read-only principal may still call. Everything else a
# tool call can name is a write: memories, episodes, skills, curation, config.
READONLY_TOOLS = frozenset(
    {
        "search_memories",
        "get_catch_up",
        "inject_context",
        "query_memories_temporal",
        "get_system_status",
        "export_profile",
        "synthesize_profile",
        "reflect",
    }
)

# Tools that mix reads and writes. A read-only principal may call the actions
# listed here and nothing else: an unlisted or unparsable action is refused, so
# a mixed tool's read half is the only thing a read-only key ever gets.
READONLY_ACTIONS: dict[str, frozenset[str]] = {
    "manage_context_blocks": frozenset({"list", "get"}),
    "manage_memory_versions": frozenset({"list", "diff"}),
    "manage_curation_runs": frozenset({"list", "get"}),
    "manage_mental_models": frozenset({"list"}),
    "manage_inferred": frozenset({"list"}),
}


def _message_action(message: object | None) -> str | None:
    """Return the ``action`` a tool call asked for, from either arguments shape.

    Schema-shaped tools take one ``params`` model, so their action arrives as
    ``arguments["params"]["action"]``; a handler that takes ``action`` directly
    leaves it at the top level. All of them are read so the policy cannot be
    sidestepped by nesting the request one level deeper.

    A mixed tool that also takes an ``options`` model dispatches
    ``options.action`` whenever options is present, so that field is read first:
    ``{"action": "list", "options": {"action": "approve"}}`` is an approval, and
    reading only the outer field let a read-only key approve an inferred memory.
    """
    arguments = getattr(message, "arguments", None)
    if not isinstance(arguments, dict):
        return None
    params = arguments.get("params")
    if isinstance(params, dict):
        options = params.get("options")
        if isinstance(options, dict):
            nested_options = options.get("action")
            if isinstance(nested_options, str):
                return nested_options
        nested = params.get("action")
        if isinstance(nested, str):
            return nested
    action = arguments.get("action")
    if isinstance(action, str):
        return action
    return None


def readonly_denial(message: object | None) -> str | None:
    """Return the refusal for a read-only caller, or None when the request may run.

    ``Role.READONLY`` was granted nowhere and enforced nowhere. The rule lives
    here so the API-key middleware and the OAuth one refuse the same requests;
    a message without a tool ``name`` is a resource read and stays allowed.

    A tool that mixes reads with writes is decided by the action the call asked
    for, because refusing the whole tool cost the read as well: listing context
    blocks is not rewriting them. An absent or unlisted action stays refused.
    """
    if not caller_is_readonly():
        return None
    name = getattr(message, "name", None)
    if not isinstance(name, str) or name in READONLY_TOOLS:
        return None
    read_actions = READONLY_ACTIONS.get(name)
    if read_actions is not None and _message_action(message) in read_actions:
        return None
    return f"Read-only credentials cannot call '{name}'."


class _AuthFailureError(Exception):
    """Raised inside the middleware when a request cannot be authenticated."""

    def __init__(self, result: ToolResult) -> None:
        super().__init__("request authentication failed")
        self.result = result


def _denial_text(failure: _AuthFailureError) -> str:
    """Return the human-readable denial carried by an auth failure."""
    content = failure.result.content
    text = getattr(content[0], "text", "") if content else ""
    return text or "Authentication required"


class AuthMiddleware(_Middleware):
    """FastMCP middleware that authenticates API calls via API key.

    Tool calls and resource reads both authenticate: a resource read has no
    tool arguments, so it resolves the default tenant from the message and the
    key's grant is validated against that, exactly as for a tool call.
    """

    @staticmethod
    def _error_result(message: str) -> ToolResult:
        return ToolResult(
            content=[TextContent(type="text", text=message)],
            is_error=True,
        )

    @staticmethod
    def _message_api_key(message: object) -> str | None:
        """Extract the API key from request metadata, if any."""
        if not message:
            return None
        meta = getattr(message, "meta", None)
        if meta and hasattr(meta, "model_extra") and meta.model_extra:
            api_key = meta.model_extra.get("api_key")
            if isinstance(api_key, str) and api_key:
                return api_key
        return None

    def _authenticate_message(self, message: object) -> User:
        """Return the authenticated caller for ``message`` or raise _AuthFailureError."""
        api_key = self._message_api_key(message)
        if not api_key:
            raise _AuthFailureError(self._error_result("Authentication required: missing api_key"))
        user = get_auth_manager().authenticate_api_key(api_key)
        if not user:
            raise _AuthFailureError(self._error_result("Invalid API key"))
        tenant_id = resolve_tenant_id_from_message(message)
        if not get_auth_manager().validate_user_tenant_access(user, tenant_id):
            raise _AuthFailureError(self._error_result(f"Tenant access denied for tenant '{tenant_id}'"))
        return user

    async def _authenticated_call(self, context, call_next):
        """Authenticate the request, bind the caller, and hand off."""
        try:
            user = self._authenticate_message(getattr(context, "message", None))
        except _AuthFailureError as failure:
            return failure.result
        token = set_caller_identity(user)
        try:
            denial = readonly_denial(getattr(context, "message", None))
            if denial is not None:
                return self._error_result(denial)
            return await call_next(context)
        finally:
            reset_caller_identity(token)

    async def on_call_tool(self, context, call_next):
        if not _should_require_api_key():
            return await call_next(context)
        return await self._authenticated_call(context, call_next)

    async def on_read_resource(self, context, call_next):
        if not _should_require_api_key():
            return await call_next(context)
        # ``on_read_resource`` must produce a ResourceResult; a ToolResult here
        # fails response validation, so surface the denial as a protocol error.
        try:
            user = self._authenticate_message(getattr(context, "message", None))
        except _AuthFailureError as failure:
            raise MCPError(INVALID_REQUEST, _denial_text(failure)) from None
        token = set_caller_identity(user)
        try:
            denial = readonly_denial(getattr(context, "message", None))
            if denial is not None:
                raise MCPError(INVALID_REQUEST, denial)
            return await call_next(context)
        finally:
            reset_caller_identity(token)


class OAuthCallerMiddleware(_Middleware):
    """Bind the principal the OAuth provider authenticated.

    In OAuth mode ``server`` installs ``ForesightOAuthProvider`` instead of
    ``AuthMiddleware``: the provider verifies the bearer token, but nothing binds
    a caller, so every tool body that reads the bound caller saw "no caller" and
    refused. The access token names its user in ``subject``, so resolve that to a
    user record here and apply the same tenant grant check and read-only rule as
    the API-key path. A token with no subject resolves to no principal and stays
    refused rather than defaulting to some user.
    """

    @staticmethod
    def _error_result(message: str) -> ToolResult:
        return ToolResult(
            content=[TextContent(type="text", text=message)],
            is_error=True,
        )

    @staticmethod
    def _access_token() -> object | None:
        return get_access_token()

    def _authenticate_message(self, message: object | None) -> User:
        """Return the caller the access token names, or raise _AuthFailureError."""
        access = self._access_token()
        if access is None:
            raise _AuthFailureError(self._error_result("Authentication required: no access token"))
        subject = getattr(access, "subject", None)
        if not subject:
            raise _AuthFailureError(self._error_result("Authentication required: the access token names no user"))
        user = get_auth_manager().get_user_by_id(subject)
        if user is None or not user.is_active:
            raise _AuthFailureError(self._error_result("Invalid access token: unknown or inactive user"))
        tenant_id = resolve_tenant_id_from_message(message)
        if not get_auth_manager().validate_user_tenant_access(user, tenant_id):
            raise _AuthFailureError(self._error_result(f"Tenant access denied for tenant '{tenant_id}'"))
        return user

    async def _authenticated_call(self, context, call_next):
        message = getattr(context, "message", None)
        try:
            user = self._authenticate_message(message)
        except _AuthFailureError as failure:
            return failure.result
        token = set_caller_identity(user)
        try:
            denial = readonly_denial(message)
            if denial is not None:
                return self._error_result(denial)
            return await call_next(context)
        finally:
            reset_caller_identity(token)

    async def on_call_tool(self, context, call_next):
        return await self._authenticated_call(context, call_next)

    async def on_read_resource(self, context, call_next):
        message = getattr(context, "message", None)
        try:
            user = self._authenticate_message(message)
        except _AuthFailureError as failure:
            raise MCPError(INVALID_REQUEST, _denial_text(failure)) from None
        token = set_caller_identity(user)
        try:
            denial = readonly_denial(message)
            if denial is not None:
                raise MCPError(INVALID_REQUEST, denial)
            return await call_next(context)
        finally:
            reset_caller_identity(token)
