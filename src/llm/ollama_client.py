"""
Ollama Client Module.

Provides a client for interacting with the Ollama API for LLM operations.
"""
import os
import shutil
import socket
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests  # type: ignore[import-untyped]

from ..core.exceptions import ConfigurationError, LLMGenerationError
from ..core.logger import get_logger
from ..core.rate_limiter import RateLimiter
from .models import LLMConfig, LLMResponse

logger = get_logger(__name__)

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_ALLOWED_SCHEMES = frozenset({"http", "https"})


def _validate_and_normalize_url(base_url: str, local_only: bool) -> str:
    """
    Validate Ollama base URL scheme, host, and local-only constraint.

    Args:
        base_url: Configured Ollama API base URL.
        local_only: Whether to restrict connections to loopback hosts only.

    Returns:
        Normalized base URL without trailing slash.

    Raises:
        ConfigurationError: If URL is malformed, uses an unsupported scheme,
            or points to a non-loopback host when local_only is enabled.
    """
    if not isinstance(base_url, str) or not base_url.strip():
        raise ConfigurationError("Ollama base_url must be a non-empty URL.")

    normalized = base_url.strip().rstrip("/")
    parsed = urlparse(normalized)

    if parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        raise ConfigurationError(
            f"Invalid Ollama base_url scheme '{parsed.scheme}'. "
            "Only http and https are allowed."
        )

    if not parsed.hostname:
        raise ConfigurationError(
            f"Invalid Ollama base_url '{base_url}': missing hostname."
        )

    if local_only and parsed.hostname.lower() not in _LOOPBACK_HOSTS:
        raise ConfigurationError(
            f"Non-loopback Ollama base_url '{base_url}' is forbidden when "
            "local_only=True."
        )

    return normalized


def _validate_model_name(model_name: str, local_only: bool) -> None:
    """
    Validate model name against local-only security policy.

    Args:
        model_name: Configured Ollama model name.
        local_only: Whether to reject cloud-hosted model tags.

    Raises:
        ConfigurationError: If model_name is empty or uses a :cloud tag
            while local_only is enabled.
    """
    if not isinstance(model_name, str) or not model_name.strip():
        raise ConfigurationError("Ollama model_name must be a non-empty string.")

    lowered = model_name.strip().lower()
    if local_only and ":cloud" in lowered:
        raise ConfigurationError(
            f"Cloud model '{model_name}' is forbidden when local_only=True. "
            "Use a local Ollama model (e.g. 'sqlcoder:7b')."
        )


def _is_retryable_exception(exc: requests.RequestException) -> bool:
    """
    Determine whether a requests exception is transient and should be retried.

    Retries only connection errors, timeouts, HTTP 429, and HTTP 5xx.
    Non-transient 4xx errors (400, 401, 403, 404, etc.) are NOT retried.
    """
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(exc, requests.HTTPError):
        resp = exc.response
        if resp is not None:
            status = resp.status_code
            return status == 429 or 500 <= status < 600
    return False


class OllamaClient:
    """Client for interacting with the Ollama API."""

    def __init__(self, config: LLMConfig):
        """
        Initialize the Ollama client.

        Args:
            config: LLM configuration settings.

        Raises:
            ConfigurationError: If base_url or model_name violates validation
                or local_only constraints.
        """
        self.base_url = _validate_and_normalize_url(
            config.base_url, config.local_only
        )
        _validate_model_name(config.model_name, config.local_only)

        self.config = config
        self.rate_limiter = RateLimiter(
            max_calls=config.rate_limit_requests,
            period=config.rate_limit_period,
        )
        self.session = requests.Session()

    def close(self) -> None:
        """Close the underlying HTTP session."""
        self.session.close()

    def __enter__(self) -> "OllamaClient":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _request_timeout(self) -> Tuple[float, float]:
        """Return (connect_timeout, read_timeout) tuple."""
        read_timeout = float(self.config.timeout)
        connect_timeout = min(10.0, read_timeout)
        return (connect_timeout, read_timeout)

    @staticmethod
    def _resolve_host_port(base_url: str) -> Tuple[str, int]:
        """Extract host and port with proper HTTP/HTTPS default ports."""
        parsed = urlparse(base_url)
        host = parsed.hostname or "localhost"
        if parsed.port is not None:
            port = parsed.port
        elif parsed.scheme.lower() == "https":
            port = 443
        else:
            port = 80
        return host, port

    @staticmethod
    def _is_port_open(host: str, port: int, timeout: float = 1.0) -> bool:
        """Check whether TCP host:port accepts connections within timeout."""
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    @staticmethod
    def ensure_service_running(config: LLMConfig) -> None:
        """
        Ensure that the local Ollama service is running.

        Only attempts to auto-start `ollama serve` for loopback hosts.

        Args:
            config: LLM configuration containing the base URL.

        Raises:
            ConfigurationError: If config.base_url is invalid or violates
                local_only constraints.
        """
        normalized_url = _validate_and_normalize_url(
            config.base_url, config.local_only
        )
        host, port = OllamaClient._resolve_host_port(normalized_url)

        if host.lower() not in _LOOPBACK_HOSTS:
            logger.info(
                "Skipping automatic Ollama startup for non-loopback host '%s'.",
                host,
            )
            return

        if OllamaClient._is_port_open(host, port, timeout=1.0):
            return

        logger.info("Ollama service not detected on %s:%d. Attempting to start...", host, port)

        executable = shutil.which("ollama")
        if not executable:
            local_app_data = os.environ.get("LOCALAPPDATA")
            if local_app_data:
                candidate = os.path.join(
                    local_app_data, "Programs", "Ollama", "ollama.exe"
                )
                if os.path.exists(candidate):
                    executable = candidate

        if not executable:
            logger.warning(
                "'ollama' executable not found in PATH or default location. "
                "Cannot start service automatically."
            )
            return

        try:
            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            subprocess.Popen(
                [executable, "serve"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )

            logger.info("Waiting for Ollama service to become ready...")
            for _ in range(20):
                if OllamaClient._is_port_open(host, port, timeout=1.0):
                    logger.info("Ollama service started successfully.")
                    return
                time.sleep(1)

            logger.warning("Timed out waiting for Ollama service to start.")

        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("Failed to start Ollama service: %s", exc)

    @staticmethod
    def _parse_json_object(response: requests.Response) -> Dict[str, Any]:
        """Parse and validate a JSON object response from Ollama."""
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMGenerationError(
                f"Invalid JSON response from Ollama: {exc}"
            ) from exc

        if not isinstance(data, dict):
            raise LLMGenerationError(
                "Invalid response from Ollama: expected a JSON object."
            )

        if data.get("error"):
            raise LLMGenerationError(f"Ollama API error: {data['error']}")

        return data

    def generate(self, prompt: str) -> LLMResponse:
        """
        Generate text from a prompt using the configured model.

        Args:
            prompt: The input prompt for text generation.

        Returns:
            LLMResponse containing the generated text and metadata.

        Raises:
            ConfigurationError: If model_name or base_url violates local_only.
            LLMGenerationError: If generation fails or response is invalid.
        """
        _validate_model_name(self.config.model_name, self.config.local_only)
        base_url = _validate_and_normalize_url(
            self.config.base_url, self.config.local_only
        )

        if not self.rate_limiter.acquire(timeout=self.config.timeout):
            raise LLMGenerationError("Rate limit exceeded")

        url = f"{base_url}/api/generate"
        payload = {
            "model": self.config.model_name,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": self.config.temperature,
                "num_predict": self.config.max_tokens,
                "top_p": self.config.top_p,
            },
        }
        timeout = self._request_timeout()

        for attempt in range(self.config.retry_attempts):
            try:
                response = self.session.post(
                    url, json=payload, timeout=timeout
                )
                response.raise_for_status()
                data = self._parse_json_object(response)

                content = data.get("response")
                if not isinstance(content, str):
                    raise LLMGenerationError(
                        "Invalid response from Ollama: 'response' field must "
                        "be a string."
                    )

                model_val = data.get("model")
                model_name = (
                    model_val
                    if isinstance(model_val, str) and model_val
                    else self.config.model_name
                )

                return LLMResponse(
                    content=content,
                    model=model_name,
                    prompt_eval_count=data.get("prompt_eval_count"),
                    eval_count=data.get("eval_count"),
                    total_duration=data.get("total_duration"),
                )
            except requests.RequestException as exc:
                is_last_attempt = attempt == self.config.retry_attempts - 1
                if not _is_retryable_exception(exc) or is_last_attempt:
                    attempts_used = attempt + 1
                    raise LLMGenerationError(
                        f"Failed to generate response from Ollama after "
                        f"{attempts_used} attempt(s): {exc}"
                    ) from exc
                time.sleep(2 ** attempt)

        raise LLMGenerationError("Unexpected error in Ollama generation")

    def list_models(self) -> List[str]:
        """
        List available models in Ollama.

        Returns:
            List of model names available in the Ollama instance.

        Raises:
            ConfigurationError: If base_url violates local_only.
            LLMGenerationError: If the request fails or response is invalid.
        """
        base_url = _validate_and_normalize_url(
            self.config.base_url, self.config.local_only
        )

        if not self.rate_limiter.acquire(timeout=self.config.timeout):
            raise LLMGenerationError("Rate limit exceeded")

        url = f"{base_url}/api/tags"
        try:
            response = self.session.get(url, timeout=self._request_timeout())
            response.raise_for_status()
            data = self._parse_json_object(response)

            raw_models = data.get("models") or []
            if not isinstance(raw_models, list):
                raise LLMGenerationError(
                    "Invalid response from Ollama: 'models' field must be a list."
                )

            models: List[str] = []
            for entry in raw_models:
                if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                    models.append(entry["name"])
            return models
        except requests.RequestException as exc:
            raise LLMGenerationError(f"Failed to list models: {exc}") from exc
