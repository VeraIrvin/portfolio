import calendar
import json
import subprocess
import sys
from datetime import date

import pymupdf
import pytest

from app import planner_parser as parser


def _month(document, year=2027, month=1, *, wrong_date=False, wrong_week=False):
    page = document.new_page(width=800, height=600)
    page.insert_text((20, 32), calendar.month_name[month].upper(), fontsize=10)
    page.insert_text((35, 47), str(year), fontsize=10)
    for col, name in enumerate(parser.WEEKDAYS):
        page.insert_text((130 + col * 90, 45), name, fontsize=7)
    # Sidebar ruling must not be mistaken for calendar row boundaries.
    for y in (160, 180, 200):
        page.draw_line((20, y), (100, y))
    for col in range(8):
        page.draw_line((125 + col * 90, 70), (125 + col * 90, 550))
    for row in range(7):
        page.draw_line((125, 70 + row * 80), (755, 70 + row * 80))
    for row in range(6):
        page.insert_text((80, 110 + row * 80), "WEEK", fontsize=8)
        page.insert_text((110, 110 + row * 80), str(row + 1 if not wrong_week else 1), fontsize=8)
    for number in range(1, calendar.monthrange(year, month)[1] + 1):
        row, col = divmod(number - 1 + date(year, month, 1).weekday(), 7)
        page.insert_text((128 + col * 90, 81 + row * 80),
                         str(number if not wrong_date else 1), fontsize=8)
    return page


def _save(tmp_path, build):
    path = tmp_path / "synthetic.pdf"
    with pymupdf.open() as document:
        build(document)
        document.save(path)
    return path


def _analyze(path, start=date(2027, 1, 1), end=date(2027, 1, 31)):
    return parser.analyze_pdf(path, horizon_start=start, horizon_end=end)


def test_template_discovery_ignores_page_order_and_unrelated_pages(tmp_path):
    def build(document):
        _month(document, month=2)
        page = document.new_page(width=800, height=600)
        page.insert_text((30, 200), "PRIVATE UNRELATED BODY")
        _month(document)
    result = _analyze(_save(tmp_path, build), date(2027, 1, 10), date(2027, 1, 12))
    assert result["page_count"] == 3
    assert result["months"] == [{"month": "2027-01", "page": 2, "status": "matched"},
                                 {"month": "2027-02", "page": 0, "status": "matched"}]
    assert [cell["date"] for cell in result["cells"]] == ["2027-01-10", "2027-01-11", "2027-01-12"]
    assert all(cell["page"] == 2 and len(cell["bbox"]) == 4 for cell in result["cells"])
    assert "PRIVATE UNRELATED BODY" not in json.dumps(result)
    assert result["status"] == "pending"
    assert result["publication_allowed"] is result["deletion_allowed"] is False


@pytest.mark.parametrize("problem", ["wrong_date", "wrong_week"])
def test_structural_near_matches_never_produce_cells(tmp_path, problem):
    result = _analyze(_save(tmp_path, lambda doc: _month(doc, **{problem: True})))
    assert result["cells"] == []
    assert result["months"][0]["status"] == "pending"


def test_event_on_printed_date_baseline_does_not_invalidate_month(tmp_path):
    def build(document):
        page = _month(document)
        # The PDF groups this separate span and the date into the same text line.
        page.insert_text((493.2, 81), "09:00", fontname="hebo", fontsize=8)

    result = _analyze(_save(tmp_path, build))
    assert result["months"][0]["status"] == "matched"
    first, *rest = result["cells"]
    assert first["date"] == "2027-01-01"
    assert any("09:00" in span["text"] for span in first["spans"])
    assert rest[-1]["date"] == "2027-01-31"


def test_duplicate_month_does_not_block_an_independent_verified_month(tmp_path):
    def build(document):
        _month(document)
        _month(document)
        _month(document, month=2)
    result = _analyze(_save(tmp_path, build), end=date(2027, 2, 1))
    assert result["months"][0]["reason"] == "duplicate_month"
    assert [cell["date"] for cell in result["cells"]] == ["2027-02-01"]


def test_pdf_display_rotation_is_normalized(tmp_path):
    def build(document):
        _month(document).set_rotation(90)
    result = _analyze(_save(tmp_path, build), end=date(2027, 1, 1))
    assert [cell["date"] for cell in result["cells"]] == ["2027-01-01"]


def test_visible_marks_change_render_fingerprint(tmp_path):
    path = _save(tmp_path, _month)
    before = _analyze(path)
    modified = tmp_path / "marked.pdf"
    with pymupdf.open(path) as document:
        rect = pymupdf.Rect(before["cells"][0]["bbox"])
        document[0].draw_rect(pymupdf.Rect(rect.x0 + 30, rect.y0 + 25,
                                          rect.x0 + 40, rect.y0 + 35), fill=(0, 0, 0))
        document.save(modified)
    after = _analyze(modified)
    assert before["cells"][0]["render_fingerprint"] != after["cells"][0]["render_fingerprint"]
    assert before["cells"][0]["text_fingerprint"] == after["cells"][0]["text_fingerprint"]
    assert before["cells"][1:] == after["cells"][1:]


def test_text_evidence_is_private_and_geometry_bounded(tmp_path):
    def build(document):
        page = _month(document)
        page.insert_text((490, 110), "synthetic note", fontsize=9)
    result = _analyze(_save(tmp_path, build), date(2027, 1, 1), date(2027, 1, 1))
    cell = result["cells"][0]
    assert any(span["text"] == "synthetic note" for span in cell["spans"])
    assert len(cell["text_fingerprint"]) == len(cell["render_fingerprint"]) == 64
    for span in cell["spans"]:
        assert pymupdf.Rect(cell["bbox"]).contains(pymupdf.Rect(span["bbox"]))


@pytest.mark.parametrize("damage", ["signature", "truncated", "xref"])
def test_corruption_rejected_without_private_diagnostics(tmp_path, capsys, damage):
    path = _save(tmp_path, _month)
    data = path.read_bytes()
    if damage == "signature":
        data = b"not-a-pdf" + data[9:]
    elif damage == "truncated":
        data = data[:-30]
    else:
        start = data.rfind(b"startxref")
        data = data[:start] + b"startxref\n1\n%%EOF\n"
    path.write_bytes(data)
    with pytest.raises(parser.ParserFailure, match="^Planner PDF could not be safely analyzed$"):
        _analyze(path)
    assert capsys.readouterr() == ("", "")


def test_encrypted_pdf_rejected(tmp_path):
    path = tmp_path / "encrypted.pdf"
    with pymupdf.open() as document:
        _month(document)
        document.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                      owner_pw="synthetic-owner", user_pw="synthetic-user")
    with pytest.raises(parser.ParserFailure):
        _analyze(path)


def test_resource_limits_and_invalid_horizon(tmp_path, monkeypatch):
    path = _save(tmp_path, _month)
    with pytest.raises(parser.ParserFailure):
        _analyze(path, date(2027, 2, 1), date(2027, 1, 1))
    monkeypatch.setattr(parser, "MAX_PAGES", 0)
    with pytest.raises(parser.ParserFailure):
        _analyze(path)


def test_cli_json_and_neutral_failure(tmp_path):
    path = _save(tmp_path, _month)
    command = [sys.executable, "-m", "app.planner_parser", str(path), "2027-01-01", "2027-01-01"]
    success = subprocess.run(command, capture_output=True, text=True, check=True)
    assert json.loads(success.stdout)["cells"][0]["date"] == "2027-01-01"
    assert success.stderr == ""
    command[3] = str(tmp_path / "PRIVATE-MISSING.pdf")
    failure = subprocess.run(command, capture_output=True, text=True)
    assert failure.returncode == 1
    assert failure.stdout == ""
    assert failure.stderr == "Planner PDF could not be safely analyzed\n"


@pytest.mark.parametrize("configured", ["bad", "0", "1048575", "536870913"])
def test_invalid_shared_size_configuration_fails_neutrally(tmp_path, monkeypatch, configured):
    path = _save(tmp_path, _month)
    monkeypatch.setenv("SCHEDULE_PDF_MAX_BYTES", configured)
    with pytest.raises(parser.ParserFailure, match="^Planner PDF could not be safely analyzed$"):
        _analyze(path)


def test_shared_size_configuration_default_and_bounds(monkeypatch):
    monkeypatch.delenv("SCHEDULE_PDF_MAX_BYTES", raising=False)
    assert parser.pdf_max_bytes() == 150 * 1024 * 1024
    for value in (1024 * 1024, 512 * 1024 * 1024):
        monkeypatch.setenv("SCHEDULE_PDF_MAX_BYTES", str(value))
        assert parser.pdf_max_bytes() == value
