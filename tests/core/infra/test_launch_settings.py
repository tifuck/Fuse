import pytest

from scripts import launch_settings as launch


def test_only_launch_options_are_exported_with_environment_precedence(monkeypatch):
    files = {"config.env": {"PORT": "8001", "HOST": "localhost", "LIMIT_CONCURRENCY": "16"},
             ".env": {"PORT": "8002", "HOST": "example.invalid", "UNRELATED": "untouched"}}
    monkeypatch.setattr(launch, "dotenv_values", files.get)
    for name in launch.OPTIONS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PORT", "8003")
    values = dict(item.split("=", 1) for item in launch.launch_settings())
    assert values["PORT"] == "8003" and values["HOST"] == "example.invalid"
    assert values["LIMIT_CONCURRENCY"] == "16" and "UNRELATED" not in values


@pytest.mark.parametrize("value", ["0", "65536", "not-a-port", "8080\nX=1"])
def test_invalid_launch_port_is_refused(monkeypatch, value):
    monkeypatch.setattr(launch, "dotenv_values", lambda path: {})
    monkeypatch.setenv("PORT", value)
    with pytest.raises(ValueError, match="PORT"):
        list(launch.launch_settings())
