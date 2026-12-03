"""Authentication handlers for Exchange Web Services."""

import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Condition
from time import monotonic
from typing import Callable

from exchangelib import (
    Credentials,
    OAuth2AuthorizationCodeCredentials,
    OAuth2Credentials,
    NTLM,
)
from oauthlib.oauth2 import OAuth2Token

from .config import Settings
from .ews_workers import check_tool_deadline, tool_deadline
from .exceptions import AuthenticationError, ToolTimeoutError
from .utils import redact_error_message


class O365DeviceCodeCredentials(OAuth2AuthorizationCodeCredentials):
    """Exchange credentials acquired with an unattended device-code flow."""

    SCOPE = ["https://outlook.office365.com/EWS.AccessAsUser.All"]

    def __init__(
        self, client_id: str, authority: str, cache_path: str,
        on_device_login: Callable[[bool], None] | None = None,
    ):
        import msal

        self.cache_path = Path(cache_path).expanduser()
        self.cache = msal.SerializableTokenCache()
        if self.cache_path.exists():
            self.cache.deserialize(self.cache_path.read_text(encoding="utf-8"))

        self.app = msal.PublicClientApplication(
            client_id=client_id,
            authority=authority,
            token_cache=self.cache,
        )
        super().__init__()
        self.access_token = self._acquire_token(on_device_login)

    def _acquire_token(self, on_device_login):
        accounts = self.app.get_accounts()
        result = self.app.acquire_token_silent(self.SCOPE, account=accounts[0]) if accounts else None
        if not result:
            check_tool_deadline()
            if on_device_login is not None:
                on_device_login(True)
            try:
                flow = self.app.initiate_device_flow(scopes=self.SCOPE)
                if "user_code" not in flow:
                    raise AuthenticationError("Device-code flow could not be initiated")
                print(flow["message"])
                result = self.app.acquire_token_by_device_flow(flow)
            finally:
                if on_device_login is not None:
                    on_device_login(False)
        result = result or {}
        if "access_token" not in result:
            error = result.get("error_description") or result.get("error") or "no access token returned"
            raise AuthenticationError(f"Device-code OAuth authentication failed: {redact_error_message(str(error))}")
        # exchangelib requires an oauthlib OAuth2Token, not a bare string --
        # MSAL's result dict already has the shape OAuth2Token expects.
        access_token = OAuth2Token(result)
        self._persist_cache()
        return access_token

    def _persist_cache(self) -> None:
        with self.lock:
            try:
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                temp_path = None
                try:
                    # A private temporary file and a same-directory replace
                    # keep the prior cache intact on failure.
                    with NamedTemporaryFile(
                        mode="w", encoding="utf-8", dir=self.cache_path.parent, delete=False,
                    ) as temp_file:
                        temp_path = Path(temp_file.name)
                        temp_file.write(self.cache.serialize())
                    os.replace(temp_path, self.cache_path)
                finally:
                    if temp_path is not None:
                        temp_path.unlink(missing_ok=True)
            except Exception as error:
                logging.getLogger(__name__).warning(
                    "Failed to write device-code token cache: %s: %s",
                    type(error).__name__, redact_error_message(str(error)),
                )

    def refresh(self, session=None):
        """Refresh the access token silently using the cached account."""
        # exchangelib also takes this reentrant lock when creating sessions.
        with self.lock:
            accounts = self.app.get_accounts()
            if not accounts:
                raise AuthenticationError("No cached account is available for token refresh")
            result = self.app.acquire_token_silent(self.SCOPE, account=accounts[0])
            if not result or "access_token" not in result:
                error = (result or {}).get("error_description") or "silent token refresh failed"
                raise AuthenticationError(f"Device-code OAuth refresh failed: {redact_error_message(str(error))}")
            self.access_token = OAuth2Token(result)
            self._persist_cache()
            return self.access_token


class AuthHandler:
    """Handle different Exchange authentication methods."""

    def __init__(self, config: Settings):
        self.config = config
        self.logger = logging.getLogger(__name__)
        self._device_code_ready = Condition()
        self._initializing_device_code = False
        self._device_login_pending = False
        self._device_code_credentials = None

    def get_credentials(self) -> Credentials:
        """Get appropriate credentials based on auth type."""

        try:
            if self.config.ews_auth_type == "oauth2":
                return self._get_oauth2_credentials()
            elif self.config.ews_auth_type == "o365devicecode":
                return self._get_o365_device_code_credentials()
            elif self.config.ews_auth_type == "basic":
                return self._get_basic_credentials()
            elif self.config.ews_auth_type == "ntlm":
                return self._get_ntlm_credentials()
            else:
                raise ValueError(f"Unsupported auth type: {self.config.ews_auth_type}")
        except (AuthenticationError, ToolTimeoutError):
            raise
        except Exception as e:
            message = redact_error_message(str(e))
            self.logger.error("Failed to get credentials: %s", message)
            raise AuthenticationError(f"Authentication setup failed: {message}")

    def _get_oauth2_credentials(self) -> OAuth2Credentials:
        """Build OAuth2 credentials. exchangelib manages the token lifecycle
        internally via MSAL when given client_id/client_secret/tenant_id;
        pre-fetching a token here only added latency and a failure surface.
        """
        try:
            return OAuth2Credentials(
                client_id=self.config.ews_client_id,
                client_secret=self.config.ews_client_secret,
                tenant_id=self.config.ews_tenant_id,
                identity=self.config.ews_email
            )
        except Exception as e:
            message = redact_error_message(str(e))
            self.logger.error("OAuth2 authentication failed: %s", message)
            raise AuthenticationError(f"OAuth2 setup failed: {message}")

    def _get_basic_credentials(self) -> Credentials:
        """Get basic auth credentials."""
        try:
            return Credentials(
                username=self.config.ews_username,
                password=self.config.ews_password
            )
        except Exception as e:
            message = redact_error_message(str(e))
            self.logger.error("Basic auth setup failed: %s", message)
            raise AuthenticationError(f"Basic auth failed: {message}")

    def _set_device_login_pending(self, pending: bool) -> None:
        with self._device_code_ready:
            self._device_login_pending = pending
            self._device_code_ready.notify_all()

    def _get_o365_device_code_credentials(self) -> O365DeviceCodeCredentials:
        """Build credentials using a persisted MSAL device-code token cache."""
        deadline = tool_deadline.get()
        with self._device_code_ready:
            while self._initializing_device_code:
                if self._device_login_pending:
                    raise AuthenticationError("Device login pending. Complete the device-code login and retry.")
                check_tool_deadline()
                remaining = None if deadline is None else max(0, deadline - monotonic())
                self._device_code_ready.wait(timeout=remaining)
            check_tool_deadline()
            if self._device_code_credentials is not None:
                return self._device_code_credentials
            self._initializing_device_code = True
        # Share the token cache and refresh lock across mailbox accounts.
        credentials = None
        try:
            credentials = O365DeviceCodeCredentials(
                client_id=self.config.ews_device_code_client_id,
                authority=self.config.ews_device_code_authority,
                cache_path=self.config.ews_device_code_token_cache_path,
                on_device_login=self._set_device_login_pending,
            )
            return credentials
        finally:
            with self._device_code_ready:
                self._device_code_credentials = credentials
                self._initializing_device_code = False
                self._device_code_ready.notify_all()

    def _get_ntlm_credentials(self) -> Credentials:
        """Get NTLM credentials."""
        try:
            return Credentials(
                username=self.config.ews_username,
                password=self.config.ews_password
            )
        except Exception as e:
            message = redact_error_message(str(e))
            self.logger.error("NTLM auth setup failed: %s", message)
            raise AuthenticationError(f"NTLM auth failed: {message}")

    def refresh_token(self) -> None:
        """Token refresh is handled inside exchangelib. Kept for API stability."""
        if self.config.ews_auth_type == "oauth2":
            self.logger.debug("OAuth2 token refresh is handled by exchangelib")
