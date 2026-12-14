"""
Unit and regression tests for OllamaClient and LLMConfig.
"""
from unittest.mock import MagicMock, patch

import pytest
import requests
from pydantic import ValidationError as PydanticValidationError

from src.core.exceptions import ConfigurationError, LLMGenerationError
from src.llm.models import LLMConfig
from src.llm.ollama_client import OllamaClient


@pytest.fixture
def llm_config():
    return LLMConfig(base_url="http://localhost:11434/")


def test_llm_config_defaults_and_bounds():
    """Shared interface: default model is sqlcoder:7b, local_only=True, bounds enforced."""
    cfg = LLMConfig()
    assert cfg.model_name == "sqlcoder:7b"
    assert cfg.local_only is True

    with pytest.raises(PydanticValidationError):
        LLMConfig(timeout=0)
    with pytest.raises(PydanticValidationError):
        LLMConfig(retry_attempts=0)
    with pytest.raises(PydanticValidationError):
        LLMConfig(rate_limit_requests=0)
    with pytest.raises(PydanticValidationError):
        LLMConfig(rate_limit_period=0)
    with pytest.raises(PydanticValidationError):
        LLMConfig(temperature=-0.1)
    with pytest.raises(PydanticValidationError):
        LLMConfig(top_p=0.0)
    with pytest.raises(PydanticValidationError):
        LLMConfig(top_p=1.5)
    with pytest.raises(PydanticValidationError):
        LLMConfig(max_tokens=0)


def test_local_only_rejects_cloud_model_and_non_loopback_url():
    """C5 / H16: local_only=True rejects :cloud models and remote hosts."""
    with pytest.raises(ConfigurationError, match="Cloud model"):
        OllamaClient(LLMConfig(model_name="qwen3-coder-next:cloud"))

    with pytest.raises(ConfigurationError, match="Non-loopback"):
        OllamaClient(LLMConfig(base_url="http://remote-host:11434"))

    with pytest.raises(ConfigurationError, match="scheme"):
        OllamaClient(LLMConfig(base_url="file:///etc/passwd"))

    # Allowing remote when local_only=False
    remote_client = OllamaClient(
        LLMConfig(
            base_url="https://ollama.internal:11434/",
            model_name="sqlcoder:7b",
            local_only=False,
        )
    )
    assert remote_client.base_url == "https://ollama.internal:11434"
    remote_client.close()


def test_generate_success_uses_session_and_tuple_timeout(llm_config):
    """Successful generation uses persistent Session and (connect, read) timeout."""
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "response": "SELECT * FROM users",
        "model": "sqlcoder:7b",
        "total_duration": 100,
    }

    with OllamaClient(llm_config) as client:
        with patch.object(
            client.session, "post", return_value=mock_response
        ) as mock_post:
            response = client.generate("test prompt")

        assert response.content == "SELECT * FROM users"
        assert response.model == "sqlcoder:7b"
        assert response.total_duration == 100
        mock_post.assert_called_once()
        call_args, call_kwargs = mock_post.call_args
        assert call_args[0] == "http://localhost:11434/api/generate"
        assert call_kwargs["timeout"] == (10.0, 45.0)


@patch("src.llm.ollama_client.time.sleep")
def test_generate_retries_transient_errors_only(mock_sleep, llm_config):
    """Retries ConnectionError, Timeout, 429, and 5xx with mocked sleep."""
    mock_response_success = MagicMock()
    mock_response_success.json.return_value = {"response": "success"}

    resp_503 = MagicMock()
    resp_503.status_code = 503
    http_503 = requests.HTTPError("Service Unavailable", response=resp_503)

    with OllamaClient(llm_config) as client:
        with patch.object(
            client.session,
            "post",
            side_effect=[
                requests.ConnectionError("Connection error"),
                http_503,
                mock_response_success,
            ],
        ) as mock_post:
            response = client.generate("test prompt")

    assert response.content == "success"
    assert mock_post.call_count == 3
    assert mock_sleep.call_count == 2


@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
@patch("src.llm.ollama_client.time.sleep")
def test_generate_does_not_retry_non_transient_4xx(
    mock_sleep, status_code, llm_config
):
    """H16: Non-transient 4xx HTTP errors fail immediately without retry."""
    err_response = MagicMock()
    err_response.status_code = status_code
    err_response.raise_for_status.side_effect = requests.HTTPError(
        f"HTTP {status_code}", response=err_response
    )

    with OllamaClient(llm_config) as client:
        with patch.object(
            client.session, "post", return_value=err_response
        ) as mock_post:
            with pytest.raises(LLMGenerationError, match="1 attempt"):
                client.generate("test prompt")

    assert mock_post.call_count == 1
    mock_sleep.assert_not_called()


@patch("src.llm.ollama_client.time.sleep")
def test_generate_retries_429(mock_sleep, llm_config):
    """HTTP 429 Too Many Requests IS retried."""
    resp_429 = MagicMock()
    resp_429.status_code = 429
    resp_429.raise_for_status.side_effect = requests.HTTPError(
        "Too Many Requests", response=resp_429
    )
    resp_ok = MagicMock()
    resp_ok.json.return_value = {"response": "SELECT 1"}

    with OllamaClient(llm_config) as client:
        with patch.object(
            client.session, "post", side_effect=[resp_429, resp_ok]
        ) as mock_post:
            res = client.generate("test")

    assert res.content == "SELECT 1"
    assert mock_post.call_count == 2
    assert mock_sleep.call_count == 1


@pytest.mark.parametrize(
    "bad_payload,expected_msg",
    [
        (["not", "a", "dict"], "JSON object"),
        ({"error": "model not found"}, "Ollama API error"),
        ({"response": None}, "must be a string"),
        ({}, "must be a string"),
    ],
)
def test_generate_validates_json_payload(bad_payload, expected_msg, llm_config):
    """Strict JSON payload validation catches non-dicts, error fields, and null response."""
    mock_response = MagicMock()
    mock_response.json.return_value = bad_payload

    with OllamaClient(llm_config) as client:
        with patch.object(client.session, "post", return_value=mock_response):
            with pytest.raises(LLMGenerationError, match=expected_msg):
                client.generate("test prompt")


def test_list_models_guards_null_models_and_rate_limits(llm_config):
    """list_models() handles {'models': None}, rate-limits, and parses names."""
    mock_response_null = MagicMock()
    mock_response_null.json.return_value = {"models": None}

    mock_response_ok = MagicMock()
    mock_response_ok.json.return_value = {
        "models": [{"name": "sqlcoder:7b"}, {"name": "codellama:7b"}]
    }

    with OllamaClient(llm_config) as client:
        with patch.object(
            client.session, "get", return_value=mock_response_null
        ):
            assert client.list_models() == []

        with patch.object(
            client.session, "get", return_value=mock_response_ok
        ):
            assert client.list_models() == ["sqlcoder:7b", "codellama:7b"]

        # Rate limiter rejection
        with patch.object(
            client.rate_limiter, "acquire", return_value=False
        ):
            with pytest.raises(LLMGenerationError, match="Rate limit exceeded"):
                client.list_models()


def test_ensure_service_running_skips_remote_and_uses_create_connection():
    """ensure_service_running skips non-loopback hosts and uses socket.create_connection."""
    remote_cfg = LLMConfig(
        base_url="https://remote-ollama.example.com",
        local_only=False,
    )
    with patch("src.llm.ollama_client.subprocess.Popen") as mock_popen:
        OllamaClient.ensure_service_running(remote_cfg)
        mock_popen.assert_not_called()

    local_cfg = LLMConfig(base_url="http://127.0.0.1:11434", local_only=True)
    with patch("src.llm.ollama_client.socket.create_connection") as mock_conn, \
         patch("src.llm.ollama_client.subprocess.Popen") as mock_popen:
        mock_conn.return_value.__enter__.return_value = MagicMock()
        OllamaClient.ensure_service_running(local_cfg)
        mock_conn.assert_called_once_with(("127.0.0.1", 11434), timeout=1.0)
        mock_popen.assert_not_called()
