import json
import logging

import pytest

from querycraft.config import ConfigError, Settings
from querycraft.log import ConsoleFormatter, JsonFormatter


def _settings(**kwargs: object) -> Settings:
    return Settings(_env_file=None, **kwargs)  # type: ignore[call-arg]


def test_missing_urls_raise_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ADMIN_DATABASE_URL", raising=False)
    monkeypatch.delenv("READER_DATABASE_URL", raising=False)
    s = _settings()
    with pytest.raises(ConfigError, match="ADMIN_DATABASE_URL"):
        s.require_admin_url()
    with pytest.raises(ConfigError, match="READER_DATABASE_URL"):
        s.require_reader_url()


def test_secrets_never_appear_in_repr() -> None:
    s = _settings(reader_database_url="postgresql://u:supersecret@h/db")
    assert "supersecret" not in repr(s)
    assert "supersecret" not in str(s.model_dump())
    assert s.require_reader_url().endswith("supersecret@h/db")


def test_limits_are_validated() -> None:
    with pytest.raises(ValueError):
        _settings(query_max_rows=0)


def _record(**extra: object) -> logging.LogRecord:
    record = logging.LogRecord("querycraft", logging.INFO, __file__, 1, "loaded table", (), None)
    record.__dict__.update(extra)
    return record


def test_json_formatter_includes_extra_fields() -> None:
    out = json.loads(JsonFormatter().format(_record(table="orders", seconds=1.5)))
    assert out["msg"] == "loaded table"
    assert out["level"] == "INFO"
    assert out["table"] == "orders"
    assert out["seconds"] == 1.5


def test_console_formatter_is_readable() -> None:
    line = ConsoleFormatter().format(_record(table="orders"))
    assert line == "INFO    loaded table  table=orders"


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_deployed_environments_refuse_placeholder_secrets(environment: str) -> None:
    with pytest.raises(ConfigError, match="placeholder secrets") as e:
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            environment=environment,
            reader_database_url="postgresql://r:change-me-reader@db/olist",
            app_db_password="change-me-app",
        )
    assert "change-me" not in str(e.value)  # names the setting, never the value
    assert "app_db_password" in str(e.value) and "reader_database_url" in str(e.value)


def test_development_allows_placeholders() -> None:
    s = Settings(  # type: ignore[call-arg]
        _env_file=None, environment="development", app_db_password="change-me-app"
    )
    assert s.environment == "development"
