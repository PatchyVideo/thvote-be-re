from unittest.mock import patch

import pytest


def test_get_settings_calls_nacos_exactly_once():
    """get_settings() must call _load_nacos_sync exactly once across multiple calls."""
    import src.common.config as cfg

    # Reset module state
    cfg._settings_instance = None
    cfg._nacos_loaded = False  # This will fail until we add the flag

    with patch.object(cfg, "_load_nacos_sync") as mock_load:
        cfg.get_settings()
        cfg.get_settings()
        cfg.get_settings()

    assert mock_load.call_count == 1, (
        f"Expected _load_nacos_sync called once, got {mock_load.call_count}"
    )
    # Cleanup
    cfg._settings_instance = None
    cfg._nacos_loaded = False


def test_accessing_module_does_not_call_nacos():
    """Simply reading module attributes must not trigger any network call."""
    import src.common.config as cfg

    cfg._settings_instance = None
    cfg._nacos_loaded = False

    with patch.object(cfg, "_load_nacos_sync") as mock_load:
        # Access a module attribute without calling get_settings()
        _ = cfg._settings_instance
        assert mock_load.call_count == 0

    cfg._settings_instance = None
    cfg._nacos_loaded = False


@pytest.mark.asyncio
async def test_listener_updates_running_vote_controls(monkeypatch):
    import src.common.config as cfg
    from src.common.nacos import NacosConfigListener

    monkeypatch.setattr(cfg, "_settings_instance", cfg.get_settings().model_copy())
    monkeypatch.setattr(cfg, "_hot_reloadable_keys", set())
    monkeypatch.setenv("VOTE_SUBMISSIONS_PAUSED", "false")
    monkeypatch.setenv("VOTE_END_ISO", cfg.get_settings().vote_end_iso)
    listener = NacosConfigListener("", "", "test", "test", on_change=cfg.nacos_config_change_callback)
    await listener._on_sdk_config_change("", "test", "test",
        '{"VOTE_SUBMISSIONS_PAUSED":true,"VOTE_END_ISO":"2027-01-01T00:00:00Z"}')
    assert cfg.get_settings().vote_submissions_paused is True
    assert cfg.get_settings().vote_end_iso == "2027-01-01T00:00:00Z"
    await listener._on_sdk_config_change("", "test", "test", '{"VOTE_SUBMISSIONS_PAUSED":false}')
    assert cfg.get_settings().vote_submissions_paused is False
