"""
Unit and regression tests for OllamaClient and LLMConfig.
"""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
import yaml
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
    assert cfg.chat_model == "qwen2.5-coder:1.5b"
    assert cfg.use_chat is False
    model_names = {entry["name"]: entry["mode"] for entry in cfg.available_models}
    assert model_names == {
        "sqlcoder:7b": "generate",
        "codellama:7b": "generate",
        "qwen2.5-coder:1.5b": "chat",
    }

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


def test_ollama_yaml_keeps_sqlcoder_default_and_adds_qwen_chat_option():
    """config/ollama.yaml keeps sqlcoder:7b default and qwen2.5-coder."""
    yaml_path = Path(__file__).resolve().parents[3] / "config" / "ollama.yaml"
    with open(yaml_path, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)

    ollama_conf = data["ollama"]
    assert ollama_conf["local_only"] is True
    model_conf = ollama_conf["model"]
    assert model_conf["name"] == "${OLLAMA_MODEL:sqlcoder:7b}"
    assert model_conf["chat_model"] == "${OLLAMA_CHAT_MODEL:qwen2.5-coder:1.5b}"
    assert model_conf["use_chat"] is False
    available = {m["name"]: m["mode"] for m in model_conf["available_models"]}
    assert available == {
        "sqlcoder:7b": "generate",
        "codellama:7b": "generate",
        "qwen2.5-coder:1.5b": "chat",
    }


def test_init_validates_chat_model_against_local_only():
    """__init__ validates non-None chat_model and rejects :cloud tags."""
    with pytest.raises(ConfigurationError, match="Cloud model"):
        OllamaClient(LLMConfig(chat_model="qwen2.5-coder:cloud", local_only=True))

    with pytest.raises(ConfigurationError, match="non-empty"):
        OllamaClient(LLMConfig(chat_model="   ", local_only=True))

    with OllamaClient(LLMConfig(chat_model=None, local_only=True)) as client:
        assert client.config.chat_model is None


def test_generate_supports_model_override_and_enforces_local_only(llm_config):
    """generate() allows local model override and rejects :cloud model."""
    mock_response = MagicMock()
    mock_response.json.return_value = {"response": "SELECT 1", "model": "codellama:7b"}

    with OllamaClient(llm_config) as client:
        with pytest.raises(ConfigurationError, match="Cloud model"):
            client.generate("test", model="deepseek:cloud")

        with pytest.raises(ConfigurationError, match="Cloud model"):
            client.generate("test", model="deepseek:cloud", stream=True)

        with patch.object(
            client.session, "post", return_value=mock_response
        ) as mock_post:
            res = client.generate("test", model="codellama:7b")

        assert res.model == "codellama:7b"
        assert mock_post.call_args.kwargs["json"]["model"] == "codellama:7b"
        assert mock_post.call_args.kwargs["json"]["stream"] is False


def test_generate_stream_validates_and_posts_eagerly_before_yielding(llm_config):
    """generate(stream=True) validates rate limit and posts eagerly before iteration."""
    mock_resp = MagicMock()
    mock_resp.iter_lines.return_value = iter(
        [
            b"",
            b"   ",
            json.dumps({"response": "SELECT ", "done": False}).encode("utf-8"),
            json.dumps({"response": "", "done": False}).encode("utf-8"),
            json.dumps({"response": "1", "done": True}).encode("utf-8"),
            json.dumps({"response": "IGNORED", "done": False}).encode("utf-8"),
        ]
    )

    with OllamaClient(llm_config) as client:
        with patch.object(
            client.rate_limiter, "acquire", return_value=False
        ):
            with pytest.raises(LLMGenerationError, match="Rate limit exceeded"):
                client.generate("test", stream=True)

        client.config.base_url = "http://remote-host:11434"
        with pytest.raises(ConfigurationError, match="Non-loopback"):
            client.generate("test", stream=True)
        client.config.base_url = "http://localhost:11434/"

        with patch.object(
            client.session, "post", return_value=mock_resp
        ) as mock_post:
            stream_iter = client.generate("test", stream=True)
            # Post and raise_for_status happened eagerly before consuming iterator
            mock_post.assert_called_once()
            assert mock_post.call_args.kwargs["stream"] is True
            assert mock_post.call_args.kwargs["json"]["stream"] is True
            mock_resp.raise_for_status.assert_called_once()
            mock_resp.close.assert_not_called()

            chunks = list(stream_iter)

        assert chunks == ["SELECT ", "1"]
        mock_resp.close.assert_called_once()


@patch("src.llm.ollama_client.time.sleep")
def test_generate_stream_retries_pre_yield_and_closes_failed_responses(
    mock_sleep, llm_config
):
    """generate(stream=True) retries transient errors and closes failed responses."""
    resp_503 = MagicMock()
    resp_503.status_code = 503
    resp_503.raise_for_status.side_effect = requests.HTTPError(
        "Service Unavailable", response=resp_503
    )

    resp_ok = MagicMock()
    resp_ok.iter_lines.return_value = iter(
        [json.dumps({"response": "ok", "done": True}).encode("utf-8")]
    )

    with OllamaClient(llm_config) as client:
        with patch.object(
            client.session,
            "post",
            side_effect=[requests.ConnectionError("down"), resp_503, resp_ok],
        ) as mock_post:
            chunks = list(client.generate("test", stream=True))

    assert chunks == ["ok"]
    assert mock_post.call_count == 3
    assert mock_sleep.call_count == 2
    resp_503.close.assert_called_once()
    resp_ok.close.assert_called_once()


@patch("src.llm.ollama_client.time.sleep")
def test_generate_stream_does_not_retry_4xx_and_closes_response(
    mock_sleep, llm_config
):
    """generate(stream=True) fails eagerly on 4xx without retry and closes response."""
    resp_400 = MagicMock()
    resp_400.status_code = 400
    resp_400.raise_for_status.side_effect = requests.HTTPError(
        "Bad Request", response=resp_400
    )

    with OllamaClient(llm_config) as client:
        with patch.object(
            client.session, "post", return_value=resp_400
        ) as mock_post:
            with pytest.raises(LLMGenerationError, match="1 attempt"):
                client.generate("test", stream=True)

    assert mock_post.call_count == 1
    mock_sleep.assert_not_called()
    resp_400.close.assert_called_once()


@pytest.mark.parametrize(
    "bad_line,expected_msg",
    [
        (b"{not-valid-json", "Invalid JSON"),
        (json.dumps(["not", "dict"]).encode("utf-8"), "JSON object"),
        (json.dumps({"error": "model crashed"}).encode("utf-8"), "Ollama API error"),
    ],
)
def test_generate_stream_errors_midstream_and_closes_response(
    bad_line, expected_msg, llm_config
):
    """Streaming raises LLMGenerationError on malformed NDJSON or error and closes."""
    mock_resp = MagicMock()
    mock_resp.iter_lines.return_value = iter([bad_line])

    with OllamaClient(llm_config) as client:
        with patch.object(client.session, "post", return_value=mock_resp):
            gen = client.generate("test", stream=True)
            with pytest.raises(LLMGenerationError, match=expected_msg):
                list(gen)

    mock_resp.close.assert_called_once()


def test_chat_non_streaming_success_and_local_only(llm_config):
    """chat() posts to /api/chat, returns LLMResponse, and enforces local_only."""
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "model": "qwen2.5-coder",
        "message": {"role": "assistant", "content": "There are 42 patients."},
        "prompt_eval_count": 12,
        "eval_count": 7,
        "total_duration": 250,
    }
    messages = [
        {"role": "system", "content": "Be concise."},
        {"role": "user", "content": "How many patients?"},
    ]

    with OllamaClient(llm_config) as client:
        with pytest.raises(ConfigurationError, match="Cloud model"):
            client.chat(messages, model="qwen2.5-coder:cloud")

        with patch.object(
            client.session, "post", return_value=mock_response
        ) as mock_post:
            res = client.chat(messages, model="qwen2.5-coder")

    assert res.content == "There are 42 patients."
    assert res.model == "qwen2.5-coder"
    assert res.prompt_eval_count == 12
    assert res.eval_count == 7
    assert res.total_duration == 250
    mock_post.assert_called_once()
    assert mock_post.call_args.args[0] == "http://localhost:11434/api/chat"
    payload = mock_post.call_args.kwargs["json"]
    assert payload["model"] == "qwen2.5-coder"
    assert payload["messages"] == messages
    assert payload["stream"] is False


@pytest.mark.parametrize(
    "invalid_messages",
    [
        [],
        "not a list",
        [{"role": "user"}],
        [{"content": "hello"}],
        [{"role": "", "content": "hello"}],
        [{"role": 123, "content": "hello"}],
        [{"role": "user", "content": 456}],
        ["not a dict"],
    ],
)
def test_chat_rejects_invalid_messages_payload(invalid_messages, llm_config):
    """chat() validates messages payload and raises LLMGenerationError."""
    with OllamaClient(llm_config) as client:
        with pytest.raises(LLMGenerationError, match="messages"):
            client.chat(invalid_messages)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_payload,expected_msg",
    [
        ({"message": "not-a-dict"}, "message"),
        ({"message": {"role": "assistant", "content": None}}, "content"),
        ({}, "message"),
        ({"error": "bad chat request"}, "Ollama API error"),
    ],
)
def test_chat_validates_response_json_payload(bad_payload, expected_msg, llm_config):
    """chat() validates response JSON structure for message and content."""
    mock_response = MagicMock()
    mock_response.json.return_value = bad_payload

    with OllamaClient(llm_config) as client:
        with patch.object(client.session, "post", return_value=mock_response):
            with pytest.raises(LLMGenerationError, match=expected_msg):
                client.chat([{"role": "user", "content": "hi"}])


def test_chat_streaming_yields_chunks_and_closes_response(llm_config):
    """chat(stream=True) posts eagerly to /api/chat, yields chunks, and closes."""
    mock_resp = MagicMock()
    mock_resp.iter_lines.return_value = iter(
        [
            b"",
            json.dumps(
                {"message": {"role": "assistant", "content": "Total: "}, "done": False}
            ).encode("utf-8"),
            json.dumps(
                {"message": {"role": "assistant", "content": ""}, "done": False}
            ).encode("utf-8"),
            json.dumps(
                {"message": {"role": "assistant", "content": "42 rows."}, "done": True}
            ).encode("utf-8"),
        ]
    )
    messages = [{"role": "user", "content": "Summarize"}]

    with OllamaClient(llm_config) as client:
        with pytest.raises(ConfigurationError, match="Cloud model"):
            client.chat(messages, model="bad:cloud", stream=True)

        with patch.object(
            client.session, "post", return_value=mock_resp
        ) as mock_post:
            stream_iter = client.chat(
                messages, model="qwen2.5-coder", stream=True
            )
            mock_post.assert_called_once()
            assert mock_post.call_args.args[0] == "http://localhost:11434/api/chat"
            assert mock_post.call_args.kwargs["stream"] is True
            assert mock_post.call_args.kwargs["json"]["stream"] is True
            mock_resp.raise_for_status.assert_called_once()

            output = "".join(stream_iter)

    assert output == "Total: 42 rows."
    mock_resp.close.assert_called_once()


def test_chat_stream_closes_response_on_early_generator_close(llm_config):
    """Closing a streaming iterator early still closes the underlying HTTP response."""
    mock_resp = MagicMock()
    mock_resp.iter_lines.return_value = iter(
        [
            json.dumps(
                {"message": {"role": "assistant", "content": "chunk1"}, "done": False}
            ).encode("utf-8"),
            json.dumps(
                {"message": {"role": "assistant", "content": "chunk2"}, "done": True}
            ).encode("utf-8"),
        ]
    )

    with OllamaClient(llm_config) as client:
        with patch.object(client.session, "post", return_value=mock_resp):
            gen = client.chat([{"role": "user", "content": "hi"}], stream=True)
            assert next(gen) == "chunk1"
            gen.close()

    mock_resp.close.assert_called_once()
