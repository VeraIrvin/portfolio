import hashlib
import os
import sys
import time
from datetime import date

import pymupdf
import pytest
from test_planner_parser import _month

from app import planner_ocr as ocr
from app import planner_parser as parser

TSV_HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"


def _tsv(confidence=96, text="MEETING 09:00"):
    return (TSV_HEADER + "".join(
        f"5\t1\t1\t1\t1\t{i}\t0\t0\t20\t10\t{confidence}\t{word}\n"
        for i, word in enumerate(text.split(), 1))).encode()


def _enabled(monkeypatch):
    monkeypatch.setenv("SCHEDULE_PLANNER_OCR", "1")
    monkeypatch.setenv("SCHEDULE_PLANNER_TESSERACT", "/usr/bin/tesseract")
    monkeypatch.setenv("SCHEDULE_PLANNER_OCR_LANGUAGES", "eng")
    monkeypatch.delenv("SCHEDULE_PLANNER_TESSDATA", raising=False)


def _cell():
    return {"bbox": [0, 0, 300, 150], "graphics": [{"kind": "fill-path"}],
            "text_fingerprint": "a" * 64, "render_fingerprint": "b" * 64,
            "evidence_version": 1}


def test_ocr_is_opt_in(monkeypatch):
    monkeypatch.delenv("SCHEDULE_PLANNER_OCR", raising=False)
    assert ocr.runtime_signature() is None
    assert ocr.CellOCR().read(None, _cell()) is None


@pytest.mark.parametrize("name,value", [
    ("SCHEDULE_PLANNER_TESSERACT", "relative/tesseract"),
    ("SCHEDULE_PLANNER_TESSDATA", "relative/models"),
    ("SCHEDULE_PLANNER_OCR_LANGUAGES", "eng+osd"),
    ("SCHEDULE_PLANNER_OCR_LANGUAGES", "eng+eng"),
    ("SCHEDULE_PLANNER_OCR_LANGUAGES", "eng;echo"),
])
def test_invalid_runtime_is_unavailable_not_an_import_failure(monkeypatch, name, value):
    _enabled(monkeypatch)
    monkeypatch.setenv(name, value)
    assert ocr.CellOCR().read(None, _cell()) == {"status": "unavailable"}


def test_grayscale_crop_masks_all_pdf_text_and_date_but_keeps_vector_ink():
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=400)
        rect = pymupdf.Rect(30, 30, 200, 200)
        page.draw_rect((32, 32, 50, 50), fill=(0, 0, 0))
        page.insert_text((40, 90), "PRINTED", fontsize=12)
        page.insert_text((40, 130), "HIDDEN", fontsize=12, render_mode=3)
        # Hidden-text geometry overlapping a graphic is conservatively masked too.
        page.draw_rect((40, 119, 90, 130), fill=(0, 0, 0))
        page.draw_rect((120, 150, 150, 170), fill=(0, 0, 0))
        # No content from another cell is included.
        page.draw_rect((250, 250, 300, 300), fill=(0, 0, 0))
        image = ocr._crop(page, rect)
        pix = pymupdf.Pixmap(image)
        assert pix.n == 1 and not pix.alpha
        assert pix.width * pix.height <= ocr.MAX_PIXELS
        assert pix.width < page.rect.width * 3
        # Crop origin is (32, 32), scale 3 for this small cell.
        for x, y in ((40, 40), (50, 85), (50, 125)):
            assert pix.pixel(int((x - 32) * 3), int((y - 32) * 3)) == (255,)
        assert pix.pixel((130 - 32) * 3, (160 - 32) * 3) == (0,)


def test_large_cell_render_has_a_finite_pixel_budget():
    with pymupdf.open() as document:
        page = document.new_page(width=2000, height=2000)
        page.draw_line((50, 50), (1000, 1000))
        pix = pymupdf.Pixmap(ocr._crop(page, page.rect))
        assert pix.width * pix.height <= ocr.MAX_PIXELS
        assert pix.n == 1


def test_high_confidence_persists_only_hash_and_time(monkeypatch):
    _enabled(monkeypatch)
    monkeypatch.setattr(ocr, "_crop", lambda *_: b"synthetic-image")
    monkeypatch.setattr(ocr, "_invoke", lambda *_: _tsv())
    reading = ocr.CellOCR().read(None, _cell())
    assert reading == {"status": "read", "entries": [{
        "label_hash": hashlib.sha256(b'"meeting"').hexdigest(), "start": "09:00", "end": None}]}
    assert ocr.reusable_ocr(reading) == reading
    assert "MEETING" not in str(reading)


@pytest.mark.parametrize("output", [_tsv(20), _tsv(float("nan")), TSV_HEADER.encode()])
def test_low_confidence_or_empty_output_never_becomes_a_read(monkeypatch, output):
    _enabled(monkeypatch)
    monkeypatch.setattr(ocr, "_crop", lambda *_: b"synthetic-image")
    monkeypatch.setattr(ocr, "_invoke", lambda *_: output)
    assert ocr.CellOCR().read(None, _cell()) == {"status": "uncertain"}


@pytest.mark.parametrize("error", [TimeoutError(), FileNotFoundError(), ValueError()])
def test_runtime_failures_remain_retriable(monkeypatch, error):
    _enabled(monkeypatch)
    monkeypatch.setattr(ocr, "_crop", lambda *_: b"synthetic-image")

    def fail(*_):
        raise error

    monkeypatch.setattr(ocr, "_invoke", fail)
    result = ocr.CellOCR().read(None, _cell())
    assert result == {"status": "unavailable"}
    assert ocr.reusable_ocr(result) is None


def test_cell_and_wall_budgets_defer_instead_of_guessing(monkeypatch):
    _enabled(monkeypatch)
    monkeypatch.setattr(ocr, "MAX_CELLS", 1)
    monkeypatch.setattr(ocr, "_crop", lambda *_: b"synthetic-image")
    monkeypatch.setattr(ocr, "_invoke", lambda *_: TSV_HEADER.encode())
    engine = ocr.CellOCR()
    assert engine.read(None, _cell()) == {"status": "uncertain"}
    assert engine.read(None, _cell()) == {"status": "deferred"}
    engine = ocr.CellOCR()
    engine.deadline = time.monotonic() - 1
    assert engine.read(None, _cell()) == {"status": "deferred"}
    assert ocr.reusable_ocr({"status": "deferred"}) is None


def test_stdout_and_timeout_limits_kill_local_executable(monkeypatch):
    monkeypatch.setattr(ocr, "MAX_OUTPUT_BYTES", 1024)
    with pytest.raises(ValueError):
        ocr._invoke([sys.executable, "-c", "import sys; sys.stdin.buffer.read(); sys.stdout.write('x'*2048)"], b"png", 1)
    with pytest.raises(TimeoutError):
        ocr._invoke([sys.executable, "-c", "import time; time.sleep(2)"], b"png", .05)


def test_subprocess_does_not_inherit_secrets_or_hostile_path(monkeypatch):
    monkeypatch.setenv("OCR_TEST_SECRET", "synthetic-not-a-secret")
    monkeypatch.setenv("PATH", "/hostile/bin")
    output = ocr._invoke([sys.executable, "-c",
        "import os,sys; sys.stdin.buffer.read(); print(os.environ.get('OCR_TEST_SECRET')); print(os.environ['PATH'])"], b"png", 1)
    assert output.decode().splitlines() == ["None", ocr.SAFE_PATH]


def test_runtime_and_cell_keys_invalidate_changed_evidence(monkeypatch, tmp_path):
    _enabled(monkeypatch)
    binary = tmp_path / "tesseract"
    binary.write_bytes(b"first synthetic binary identity")
    monkeypatch.setenv("SCHEDULE_PLANNER_TESSERACT", str(binary))
    before = ocr.runtime_signature()
    cell = _cell()
    key = ocr.ocr_cell_key(cell)
    assert ocr.ocr_cell_key(dict(cell, date="2027-01-02", page=2)) == key
    assert ocr.ocr_cell_key(dict(cell, render_fingerprint="c" * 64)) != key
    binary.write_bytes(b"second synthetic binary identity")
    assert ocr.runtime_signature() != before
    assert ocr.ocr_cell_key(cell) != key
    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setenv("SCHEDULE_PLANNER_TESSDATA", str(models))
    before = ocr.runtime_signature()
    (models / "eng.traineddata").write_bytes(b"synthetic model identity")
    assert ocr.runtime_signature() != before


@pytest.mark.parametrize("value", [
    {"status": "read", "lines": ["untrusted raw reading"]},
    {"status": "uncertain", "lines": ["untrusted raw reading"]},
    {"status": "read", "entries": [{"label_hash": "a" * 64, "start": "25:00", "end": None}]},
    {"status": "read", "entries": [{"label_hash": "not-a-hash", "start": None, "end": None}]},
])
def test_reuse_rejects_raw_readings_and_invalid_time_values(value):
    assert ocr.reusable_ocr(value) is None


def test_parser_reuses_only_sanitized_stable_ocr(monkeypatch, tmp_path):
    _enabled(monkeypatch)
    path = tmp_path / "synthetic.pdf"
    with pymupdf.open() as document:
        page = _month(document)
        page.draw_rect((515, 105, 525, 115), fill=(0, 0, 0))
        document.save(path)
    monkeypatch.setattr(ocr, "_invoke", lambda *_: TSV_HEADER.encode())
    first = parser.analyze_pdf(path, horizon_start=date(2027, 1, 1), horizon_end=date(2027, 1, 1))
    cell = first["cells"][0]
    assert cell["ocr"] == {"status": "uncertain"}

    def no_second_ocr(*_):
        raise AssertionError("Stable cell must not be reprocessed")

    monkeypatch.setattr(ocr, "_invoke", no_second_ocr)
    reused = parser.analyze_pdf(path, horizon_start=date(2027, 1, 1), horizon_end=date(2027, 1, 1),
                               reuse_ocr={cell["ocr_key"]: cell["ocr"]})
    assert reused["cells"][0]["ocr"] == cell["ocr"]


@pytest.mark.skipif(os.environ.get("SCHEDULE_PLANNER_OCR") != "1",
                    reason="Opt in with SCHEDULE_PLANNER_OCR=1 and a local Tesseract installation")
def test_real_local_tesseract_on_synthetic_raster_cell():
    # A real external executable smoke test; all pixels/text are synthetic.
    engine = ocr.CellOCR()
    with pymupdf.open() as source, pymupdf.open() as document:
        sample = source.new_page(width=300, height=65)
        sample.insert_text((10, 40), "MEETING 09:00", fontsize=26)
        image = sample.get_pixmap(matrix=pymupdf.Matrix(3, 3),
                                  colorspace=pymupdf.csGRAY).tobytes("png")
        page = document.new_page(width=350, height=200)
        page.insert_image((30, 40, 330, 105), stream=image)
        cell = dict(_cell(), bbox=[0, 0, 350, 180])
        result = engine.read(page, cell)
    assert result["status"] == "read"
    assert result["entries"] == [{"label_hash": hashlib.sha256(b'"meeting"').hexdigest(),
                                  "start": "09:00", "end": None}]


def test_wall_budget_begins_at_first_eligible_uncached_cell(monkeypatch):
    _enabled(monkeypatch)
    clock = [100.0]
    monkeypatch.setattr(ocr.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ocr, "_crop", lambda *_: b"synthetic-image")
    monkeypatch.setattr(ocr, "_invoke", lambda *_: TSV_HEADER.encode())
    engine = ocr.CellOCR()
    clock[0] += 30  # A long structural template scan consumes no OCR budget.
    assert engine.read(None, _cell()) == {"status": "uncertain"}
    clock[0] += ocr.TOTAL_SECONDS + 1
    assert engine.read(None, _cell()) == {"status": "deferred"}


def test_ink_annotation_is_rendered_but_unknown_appearances_are_rejected():
    with pymupdf.open() as document:
        page = document.new_page(width=250, height=200)
        ink = page.add_ink_annot([[(80, 80), (150, 80)]])
        ink.set_colors(stroke=(0, 0, 0))
        ink.set_border(width=3)
        ink.update()
        pix = pymupdf.Pixmap(ocr._crop(page, page.rect))
        # Crop origin is (2, 2), with scale 3.
        assert pix.pixel((100 - 2) * 3, (80 - 2) * 3)[0] < 30
        note = page.add_text_annot((100, 120), "SYNTHETIC NOTE")
        note.update()
        assert ocr._crop(page, page.rect) is None
