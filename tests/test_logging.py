import logging
from json import loads

from maglab_events_bot.logging import StructuredJsonFormatter, TextFormatter


def _record(**extra):
    logger = logging.Logger("test")
    return logger.makeRecord("test", logging.WARNING, "f", 1, "fetch_error", (), None, extra=extra)


def test_text_log_lines_include_details_on_one_line():
    line = TextFormatter("%(levelname)s - %(message)s").format(
        _record(error="timed out\nretrying", attempt=2)
    )

    assert line == 'WARNING - fetch_error | error="timed out\\nretrying" attempt=2'


def test_text_log_lines_without_details_are_unchanged():
    assert TextFormatter("%(message)s").format(_record()) == "fetch_error"


def test_structured_logs_keep_details_and_skip_internal_fields():
    payload = loads(StructuredJsonFormatter().format(_record(attempt=2)))

    assert payload["extra"] == {"attempt": 2}
    assert "extra" not in loads(StructuredJsonFormatter().format(_record()))
