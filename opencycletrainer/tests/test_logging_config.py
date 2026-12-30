from __future__ import annotations

import logging

import pytest

from opencycletrainer.logging_config import configure_logging

_APP_HANDLER_NAMES = {"oct_console", "oct_file"}


@pytest.fixture
def isolated_root_logging():
    """Run with the app's log handlers removed from the root logger, and restore it afterwards."""
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    stravalib = logging.getLogger("stravalib")
    saved_stravalib_level = stravalib.level
    for handler in saved_handlers:
        if getattr(handler, "name", "") in _APP_HANDLER_NAMES:
            root.removeHandler(handler)
    yield
    for handler in list(root.handlers):
        if handler not in saved_handlers:
            root.removeHandler(handler)
            handler.close()
    for handler in saved_handlers:
        if handler not in root.handlers:
            root.addHandler(handler)
    root.setLevel(saved_level)
    stravalib.setLevel(saved_stravalib_level)


def test_strava_request_parameters_never_reach_the_log(isolated_root_logging, tmp_path):
    log_path = configure_logging(tmp_path / "app.log")

    # stravalib logs every request with its parameters, including the client secret and tokens.
    logging.getLogger("stravalib.protocol.ApiV3").info(
        "POST 'https://www.strava.com/oauth/token' with params {'client_secret': 'SECRET-VALUE'}"
    )
    logging.getLogger("opencycletrainer.integrations.strava.sync_service").info("Starting Strava upload")
    for handler in logging.getLogger().handlers:
        handler.flush()

    logged = log_path.read_text(encoding="utf-8")
    assert "SECRET-VALUE" not in logged
    assert "Starting Strava upload" in logged
