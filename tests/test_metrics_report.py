from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest

from deploy.metrics import report


def test_module_visitor_counts_use_dashboard_window_and_human_lens(monkeypatch, capsys):
    monkeypatch.setenv("A7S_SHARE_TOKEN", "a7s_share_fixture")
    monkeypatch.setattr("sys.argv", ["report.py", "2026-12-25", "2026-12-26"])
    connection = Mock()
    monkeypatch.setattr(report, "HTTPSConnection", connection)
    connection.return_value.getresponse.return_value.status = 200
    meta = {"siteId": report.SITE, "source": "events", "range": {"from": "2026-12-25", "to": "2026-12-26"}}
    replies = iter([
        {"data": {"visitors": 12, "pageviews": 30}, "meta": meta},
        {"data": [{"key": "entered_planning", "visitors": 9},
                  {"key": "dashboard_to_planning", "visitors": 6}], "meta": meta},
    ])
    monkeypatch.setattr(report.json, "load", lambda _: next(replies))
    report.main()
    output = capsys.readouterr().out
    assert "前期质量策划 | 9 | 6 | 50.0%" in output
    assert "供应商质量 | 0 | 0 | 0.0%" in output
    assert "a7s_share_" not in output
    top, breakdown = connection.return_value.request.call_args_list
    for call in (top, breakdown):
        query = parse_qs(urlsplit(call.args[1]).query)
        assert call.args[0] == "GET"
        assert "a7s_share_" not in call.args[1]
        assert query["lens"] == ["human"]
        assert "hostname:is:metrics.smartindustry.world" in query["filter"]
    assert "page:is:/dashboard" in top.args[1].replace("%3A", ":").replace("%2F", "/")
    assert "dim=event" in breakdown.args[1]


def test_no_dashboard_is_not_a_zero_conversion_rate(capsys):
    report.render(0, [])
    assert "—" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        report.render(1, [{}] * 200)
