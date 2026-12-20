"""Pattern snapshots are private text, never trusted markup or source measurements."""

from datetime import date

import pytest

from healthcheck.web.saved_patterns import LIMIT, parse_report, saved_patterns
from test_statistics_ui import (
    projection_database as projection_database,
)
from test_statistics_ui import (
    statistics_ui as statistics_ui,
)

DAY = date(2096, 2, 29)
MARK = f"<!-- healthcheck-patterns-v1 {DAY} -->\n"
END = "\n<!-- /healthcheck-patterns-v1 -->\n"


def test_profile_reports(statistics_ui):
    _, paths, client = statistics_ui
    url = "/statistics/patterns"
    folder = paths.root / "reports" / "patterns"
    assert "Сохранённых отчётов пока нет" in client.get(url).text
    assert not folder.exists()
    assert url in client.get("/statistics").text
    folder.mkdir(parents=True)
    snapshot = folder / f"{DAY}.md"
    body = MARK + (
        "# Неделя\n\n**Итог** <script>alert(1)</script>\n"
        "| Метрика | За неделю |\n|:---|---:|\n| Сон | **7 ч** |\n"
    )
    body += END
    snapshot.write_text(body, encoding="utf-8")
    (folder / "2096-02-28.md").write_text(
        "<!-- healthcheck-patterns-v1 2096-02-28 -->\nПрошлый отчёт" + END, encoding="utf-8"
    )
    (folder / "2096-02-30.md").write_text("ignored")
    page = client.get(url)
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    assert "<strong>Итог</strong>" in page.text and "<strong>7 ч</strong>" in page.text
    assert "&lt;script&gt;" in page.text and "<script>alert" not in page.text
    assert "Прошлый отчёт" not in page.text
    assert "Прошлый отчёт" in client.get(url, params={"through": "2096-02-28"}).text
    assert client.get(url, params={"through": "2096-02-27"}).status_code == 404
    for invalid in ["", "../other", "2096-02-30", "20960229", "2096-02-29&through=2096-02-28"]:
        error = client.get(f"{url}?through={invalid}")
        assert error.status_code == 400 and "Укажи одну дату" in error.text
        assert "no-store" in error.headers["cache-control"]
    assert snapshot.read_text(encoding="utf-8") == body
    snapshot.write_text(body.removesuffix(END), encoding="utf-8")
    response = client.get(url)
    assert response.status_code == 503 and "Прошлый отчёт" not in response.text


@pytest.mark.parametrize("payload", [
    b"", b"\xff", b"x" * LIMIT, b"bad\0", b"| only |\n", b"| a | b |\n|---|---|\n|x|",
])
def test_invalid_content(payload):
    with pytest.raises(ValueError):
        parse_report(MARK.encode() + payload + END.encode(), DAY)


def test_home_server_cannot_read_any_report(statistics_ui, monkeypatch):
    from starlette.datastructures import State

    _, _, client = statistics_ui
    monkeypatch.setattr(State, "home_server", True, raising=False)
    for path in ("/statistics/patterns", "/statistics/patterns?through=bad"):
        assert client.get(path).status_code == 404
    assert "/statistics/patterns" not in client.get("/statistics").text


def test_profile_boundary(tmp_path):
    directory = tmp_path / "one" / "reports" / "patterns"
    directory.mkdir(parents=True)
    other = tmp_path / "other"
    other.write_text(MARK + "private" + END, encoding="utf-8")
    report = directory / f"{DAY}.md"
    report.hardlink_to(other)
    assert saved_patterns(tmp_path / "one", DAY)["state"] == "unavailable"
    assert saved_patterns(tmp_path / "two", None)["state"] == "empty"
    with pytest.raises(ValueError):
        parse_report(other.read_bytes(), date(2096, 3, 1))
