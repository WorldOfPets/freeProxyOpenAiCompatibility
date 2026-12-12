from __future__ import annotations

import json
import logging

from scripts.probe_chat_reuse import WARNING, _configure_logging, main


def test_configure_logging_quiets_http_client_debug_logs() -> None:
    loggers = [logging.getLogger("httpx"), logging.getLogger("httpcore")]
    previous = [logger.level for logger in loggers]
    try:
        for logger in loggers:
            logger.setLevel(logging.DEBUG)

        _configure_logging()

        assert [logger.level for logger in loggers] == [logging.WARNING, logging.WARNING]
    finally:
        for logger, level in zip(loggers, previous, strict=True):
            logger.setLevel(level)


def test_main_dry_run_stays_json_only_and_sends_nothing(capsys) -> None:
    assert main([]) == 0

    captured = capsys.readouterr()
    assert WARNING in captured.err
    results = [json.loads(line) for line in captured.out.splitlines()]
    assert [result["provider"] for result in results] == ["deepseek", "qwen", "glm"]
    assert all(result["reuse_ok"] is None for result in results)
    assert all(
        result["notes"] == ["dry run: nothing was sent; pass --confirm to run"]
        for result in results
    )
