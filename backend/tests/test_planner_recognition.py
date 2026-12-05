import hashlib
import json
import os
from datetime import date, datetime
from pathlib import Path

import pymupdf
import pytest
from test_planner_parser import _month, _save

from app import planner_parser as parser
from app.owner_types import CategoryDraft
from app.planner_recognition import Candidate, recognize, sanitize_ocr

CATALOG = [{"key": "lesson", "name": "Lesson", "aliases": ["Class"],
            "duration": 45, "before": 10, "after": 5, "blocking": True}]


def cell(*lines):
    return {"date": "2027-01-01", "bbox": [0, 0, 200, 200], "graphics": [],
            "spans": [{"text": text, "bbox": [10, 20 + i * 15, 150, 30 + i * 15],
                       "visible": True} for i, text in enumerate(lines)]}


@pytest.mark.parametrize("text", ["09:00 Class", "Class 9.00", "9am Class", "Class 9:00am",
                                  "9:00 am Class", "Class в 9", "Class в 9:00"])
def test_catalog_alias_timing_ignores_legacy_buffers(text):
    result, = recognize(cell(text), CATALOG)
    assert isinstance(result, Candidate)
    assert result.status == "recognized"
    assert (result.start, result.end) == (datetime(2027, 1, 1, 9), datetime(2027, 1, 1, 9, 45))
    assert (result.buffer_before_minutes, result.buffer_after_minutes, result.blocking) == (0, 0, True)


def test_geometry_fragments_multiline_and_multiple_events():
    value = cell("Class", "09:00", "14:00-15:30 Lesson")
    # Reverse serialized spans; geometry, not serialization, defines order.
    value["spans"].reverse()
    results = recognize(value, CATALOG)
    assert [r.duration_minutes for r in results] == [45, 90]
    assert all(r.status == "recognized" for r in results)
    assert recognize(value, CATALOG) == results


def test_timed_wrapped_note_stays_one_entry_without_absorbing_vacation_or_another_time():
    results = recognize(cell("19:30", "Evening", "Workshop", "Vacation", "20:45 Class"), CATALOG)
    timed, vacation, second = results
    assert timed.reason == "unknown_or_ambiguous_category"
    assert timed.start == datetime(2027, 1, 1, 19, 30) and timed.end is None
    assert vacation.status == "vacation"
    assert second.start == datetime(2027, 1, 1, 20, 45)


@pytest.mark.parametrize("offset", [(24, 0), (0, 15)])
def test_spatially_separate_untimed_note_is_not_absorbed(offset):
    value = cell("19:30", "Evening", "Workshop")
    x, y = offset
    a, b, c, d = value["spans"][2]["bbox"]
    value["spans"][2]["bbox"] = [a + x, b + y, c + x, d + y]
    timed, note = recognize(value, CATALOG)
    assert timed.start == datetime(2027, 1, 1, 19, 30)
    assert note.reason == "unresolved_native_note"


@pytest.mark.parametrize("text,reason", [
    ("Class", "missing_or_ambiguous_time"),
    ("09:00 Unknown", "unknown_or_ambiguous_category"),
    ("09:00 vacation", "travel_or_vacation"),
    ("09:00 trip", "travel_or_vacation"),
    ("09:00 cancel Class", "unsupported_instruction"),
    ("23:30-01:00 Class", "unsupported_timing"),
    ("Class в 24", "missing_or_ambiguous_time"),
    ("Class в 9:99", "missing_or_ambiguous_time"),
    ("09:00 Class 10:00", "missing_or_ambiguous_time"),
])
def test_ambiguous_and_policy_entries_stay_pending(text, reason):
    result, = recognize(cell(text), CATALOG)
    assert result.status == "pending" and result.reason == reason
    assert result.end is None
    assert result.start == (datetime(2027, 1, 1, 9) if text == "09:00 Unknown" else None)
    assert result.category_key == ("lesson" if text == "Class" else None)


@pytest.mark.parametrize("changes", [{"visible": False}, {"struck": True}, {"visible": None}])
def test_unsafe_text_never_recognized(changes):
    value = cell("09:00 Class")
    value["spans"][0].update(changes)
    assert recognize(value, CATALOG)[0].reason == "unsafe_text"


def test_covered_label_does_not_hide_visible_clock_or_join_unrelated_note():
    value = cell("13:00", "Covered label", "Separate note")
    value["spans"][1]["visible"] = False
    clock, note = recognize(value, CATALOG)
    assert clock.status == "pending" and clock.start == datetime(2027, 1, 1, 13)
    assert clock.category_key is clock.end is None
    assert note.reason == "unresolved_native_note" and note.start is None


def test_uncertain_sibling_never_promotes_visible_appt_automatically():
    value = cell("13:00 Class", "Covered label")
    value["spans"][1]["visible"] = False
    result, = recognize(value, CATALOG)
    assert result.status == "pending" and result.reason == "native_review_complete"
    assert result.start == datetime(2027, 1, 1, 13)


def test_legacy_evidence_and_unreadable_graphics_stay_non_approvable():
    value = cell("09:00 Class")
    del value["spans"][0]["visible"]
    result, = recognize(value, CATALOG)
    assert result.status == "pending" and result.start is None
    value = cell()
    value["graphics"] = [{"kind": "stroke-path", "fingerprint": "unknown"}]
    result, = recognize(value, CATALOG)
    assert result.reason == "unknown_graphics" and result.start is None


@pytest.mark.parametrize("lines", [["09:00 Studio Visit"], ["09:00", "Studio", "Visit"]])
def test_real_text_with_unknown_graphics_is_reviewable_not_auto_publishable(lines):
    value = cell(*lines)
    value["graphics"] = [{"kind": "fill-image", "fingerprint": "unknown"}]
    result, = recognize(value, [dict(CATALOG[0], aliases=["Studio Visit"])])
    assert result.status == "pending" and result.reason == "native_review_complete"
    assert (result.start, result.end) == (datetime(2027, 1, 1, 9), datetime(2027, 1, 1, 9, 45))


@pytest.mark.parametrize("text", ["09:00 Class", "09:00-10:30 Class"])
def test_separate_raster_does_not_veto_complete_native_entry(text):
    value = cell(text)
    value["graphics"] = [{"kind": "fill-image", "bbox": [160, 80, 190, 110],
                          "fingerprint": "synthetic-decoration"}]
    result, = recognize(value, CATALOG)
    assert result.status == "recognized" and result.reason == "catalog_match"
    assert result.category_key == "lesson" and result.start == datetime(2027, 1, 1, 9)
    assert result.duration_minutes == (90 if "-" in text else 45)
    assert (result.buffer_before_minutes, result.buffer_after_minutes) == (0, 0)


@pytest.mark.parametrize("sticker", [False, True])
def test_vacation_and_same_day_appointments_are_independent(sticker):
    value = cell("Class", "16:00", *([] if sticker else ["Vacation"]))
    if sticker:
        value["vacation_sticker"] = True
    result = recognize(value, CATALOG)
    assert any(item.status == "vacation" for item in result)
    appointment, = [item for item in result if item.status != "vacation"]
    assert appointment.status == "recognized" and appointment.start.hour == 16


def test_saturday_unclassified_notes_preserve_clock_without_exposing_text():
    value = cell("Unlisted activity 16:00", "Another note")
    value["date"] = "2027-01-02"
    timed, untimed = recognize(value, CATALOG)
    assert timed.status == untimed.status == "pending"
    assert timed.start == datetime(2027, 1, 2, 16) and timed.end is None
    assert untimed.reason == "unresolved_native_note" and untimed.start is None
    assert "Unlisted" not in timed.model_dump_json()
    assert "Another" not in untimed.model_dump_json()


@pytest.mark.parametrize("kind,bounds", [
    ("fill-image", [20, 20, 40, 30]), ("fill-image", None),
    ("stroke-path", [160, 80, 190, 110]), ("annotation", [160, 80, 190, 110]),
])
def test_risky_or_unlocated_marks_still_require_native_review(kind, bounds):
    value = cell("09:00 Class")
    value["graphics"] = [dict(kind=kind, fingerprint="synthetic-mark", bbox=bounds)]
    result, = recognize(value, CATALOG)
    assert result.status == "pending" and result.reason == "native_review_complete"


@pytest.mark.parametrize("text,reason", [
    ("Class", "missing_or_ambiguous_time"), ("09:00", "unknown_or_ambiguous_category"),
    ("cancel Class 09:00", "unsupported_instruction"),
])
def test_raster_never_supplies_missing_or_unsupported_native_data(text, reason):
    value = cell(text)
    value["graphics"] = [{"kind": "fill-image", "bbox": [160, 80, 190, 110]}]
    result, = recognize(value, CATALOG)
    assert result.status == "pending" and result.reason == reason


def test_known_conflicting_sticker_is_not_ignored_as_decoration():
    value = cell("09:00 Class")
    value["graphics"] = [{"kind": "fill-image", "bbox": [160, 80, 190, 110],
                          "fingerprint": "synthetic-conflict"}]
    catalog = [*CATALOG, dict(CATALOG[0], key="other", name="Other", aliases=[],
                              evidence={"sticker_fingerprints": ["synthetic-conflict"]})]
    result, = recognize(value, catalog)
    assert result.status == "pending" and result.reason == "conflicting_evidence"


@pytest.mark.parametrize("case", ["graphic_only", "ambiguous", "struck", "missing_duration"])
def test_separate_raster_does_not_relax_other_recognition_safeguards(case):
    value = cell(*([] if case == "graphic_only" else ["09:00 Class"]))
    value["graphics"] = [{"kind": "fill-image", "bbox": [160, 80, 190, 110]}]
    catalog = CATALOG
    if case == "ambiguous":
        catalog = [*CATALOG, dict(CATALOG[0], key="other")]
    elif case == "struck":
        value["spans"][0]["struck"] = True
    elif case == "missing_duration":
        catalog = [dict(CATALOG[0], duration=None)]
    result, = recognize(value, catalog)
    assert result.status == "pending" and result.end is None


def test_approved_raster_overlapping_text_still_requires_review():
    value = cell("09:00 Class")
    value["graphics"] = [{"kind": "fill-image", "bbox": [20, 20, 40, 30],
                          "fingerprint": "synthetic-approved"}]
    catalog = [dict(CATALOG[0], evidence={"sticker_fingerprints": ["synthetic-approved"]})]
    result, = recognize(value, catalog)
    assert result.status == "pending" and result.reason == "native_review_complete"


def test_unknown_graphics_do_not_turn_a_cancelled_event_into_an_approval():
    value = cell("09:00 Class", "cancel Class")
    value["graphics"] = [{"kind": "stroke-path", "fingerprint": "unknown"}]
    result, = recognize(value, CATALOG)
    assert result.reason == "unsupported_instruction" and result.start is None


def test_ocr_can_complete_known_native_text_without_a_clock():
    value = cell("Class")
    value["ocr"] = sanitize_ocr(["09:00 Class"])
    result, = recognize(value, CATALOG)
    assert result.status == "pending" and result.reason == "ocr_complete"
    assert result.start == datetime(2027, 1, 1, 9)


@pytest.mark.parametrize("clock", ["13:00 Synthetic appointment", "13:00 Class"])
def test_native_untimed_note_does_not_hide_separate_timed_ocr_candidate(clock):
    value = cell("Synthetic note")
    value["graphics"] = [{"kind": "fill-image", "fingerprint": "synthetic-appointment"}]
    value["ocr"] = sanitize_ocr([clock, "Synthetic note"])
    note, appointment = recognize(value, CATALOG)
    assert note.reason == "unresolved_native_note" and note.start is None
    assert appointment.status == "pending" and appointment.origin == "ocr"
    assert appointment.start == datetime(2027, 1, 1, 13)


def test_local_sticker_approval_needs_explicit_time_and_exact_evidence():
    catalog = [dict(CATALOG[0], evidence={"sticker_fingerprints": ["approved"]})]
    value = cell("09:00")
    value["graphics"] = [{"kind": "fill-image", "fingerprint": "approved"}]
    result, = recognize(value, catalog)
    assert result.category_key == "lesson" and result.status == "recognized"
    value["graphics"][0]["fingerprint"] = "different"
    assert recognize(value, catalog)[0].status == "pending"
    value["graphics"][0]["fingerprint"] = "approved"
    value["spans"] = []
    assert recognize(value, catalog)[0].reason == "missing_time"


def test_ambiguous_aliases_do_not_pick_catalog_order():
    duplicate = dict(CATALOG[0], key="other")
    assert recognize(cell("09:00 Class"), [*CATALOG, duplicate])[0].status == "pending"


def test_owner_category_dataclass_and_no_routine_defaults():
    category = CategoryDraft(key="lesson", name="Lesson", duration=None)
    assert recognize(cell("09:00 Lesson"), [category])[0].reason == "missing_duration"
    assert recognize(cell(), [category]) == []


@pytest.mark.parametrize("before,after", [(None, None), (10, 20), (-1, "unused")])
def test_legacy_travel_settings_do_not_require_review(before, after):
    result, = recognize(cell("09:00 Class"), [dict(CATALOG[0], before=before, after=after)])
    assert result.status == "recognized"
    assert (result.buffer_before_minutes, result.buffer_after_minutes) == (0, 0)


@pytest.mark.parametrize("mark", ["hidden", "white", "strike", "cover", "graphic"])
def test_pdf_visibility_and_graphics_fail_closed(tmp_path, mark):
    def build(document):
        page = _month(document)
        page.insert_text((490, 110), "09:00 Class", fontsize=9,
                         color=(1, 1, 1) if mark == "white" else (0, 0, 0),
                         render_mode=3 if mark == "hidden" else 0)
        if mark == "strike":
            page.draw_line((490, 107), (540, 107))
        if mark == "cover":
            page.draw_rect(pymupdf.Rect(488, 98, 545, 112), fill=(1, 1, 1))
        if mark == "graphic":
            page.draw_circle((550, 130), 4, fill=(0, 0, 0))
    value, = parser.analyze_pdf(_save(tmp_path, build), horizon_start=date(2027, 1, 1),
                               horizon_end=date(2027, 1, 1))["cells"]
    assert recognize(value, CATALOG)[0].status == "pending"


def test_full_page_backdrop_is_not_a_sticker(tmp_path):
    def build(document):
        backdrop = _month(document)
        backdrop.draw_rect(pymupdf.Rect(487, 72, 499, 92), color=None, fill=(.95, .95, .95), overlay=False)
        backdrop.draw_rect(backdrop.rect, color=None, fill=(.98, .98, .98), overlay=False)
        backdrop.insert_text((490, 110), "09:00 Class", fontsize=9)
    parsed = parser.analyze_pdf(_save(tmp_path, build), horizon_start=date(2027, 1, 1),
                                horizon_end=date(2027, 1, 1))
    assert recognize(parsed["cells"][0], CATALOG)[0].status == "recognized"


def test_pdf_visible_text_is_recognized(tmp_path):
    def build(document):
        page = _month(document)
        page.insert_text((490, 110), "09:00 Class", fontsize=9)
    value, = parser.analyze_pdf(_save(tmp_path, build), horizon_start=date(2027, 1, 1),
                               horizon_end=date(2027, 1, 1))["cells"]
    assert recognize(value, CATALOG)[0].status == "recognized"


@pytest.mark.parametrize("overlap,overlay", [(False, True), (True, False), (True, True)])
def test_pdf_raster_decoration_requires_spatially_independent_text(tmp_path, overlap, overlay):
    image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.Rect(0, 0, 8, 8), False)
    image.clear_with(120)

    def build(document):
        page = _month(document)
        page.insert_text((490, 110), "09:00 Class", fontsize=9)
        bounds = (488, 98, 545, 112) if overlap else (550, 125, 560, 135)
        page.insert_image(pymupdf.Rect(bounds), stream=image.tobytes("png"),
                          keep_proportion=False, overlay=overlay)

    value, = parser.analyze_pdf(_save(tmp_path, build), horizon_start=date(2027, 1, 1),
                               horizon_end=date(2027, 1, 1))["cells"]
    result, = recognize(value, CATALOG)
    assert result.status == ("pending" if overlap else "recognized")


@pytest.mark.parametrize("asset", ["known", "wrong", "covered"])
def test_known_raster_vacation_is_verified_in_the_pdf(tmp_path, monkeypatch, asset):
    image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 24, 8), False)
    image.clear_with(100)
    expected = hashlib.sha256(image.samples_mv).hexdigest()
    monkeypatch.setattr(parser, "_VACATION_ARTWORK", (24, 8, expected, None))
    if asset == "wrong":
        image.clear_with(60)

    def build(document):
        page = _month(document)
        page.insert_text((490, 110), "16:00 Class", fontsize=9)
        box = pymupdf.Rect(490, 128, 550, 148)
        page.insert_image(box, pixmap=image)
        if asset == "covered":
            page.draw_rect(box, fill=(1, 1, 1), color=None)

    day = date(2027, 1, 1)
    value, = parser.analyze_pdf(_save(tmp_path, build), horizon_start=day, horizon_end=day)["cells"]
    results = recognize(value, CATALOG)
    assert any(item.status == "vacation" for item in results) == (asset == "known")
    appointment, = [item for item in results if item.status != "vacation"]
    assert appointment.start == datetime(2027, 1, 1, 16)
    assert appointment.status == ("pending" if asset == "covered" else "recognized")


@pytest.mark.skipif(not os.environ.get("PLANNER_PRIVATE_PDF"), reason="Local private fixture not configured")
def test_private_pdf_aggregate_only():
    # No private text, coordinates, fingerprints or paths in assertion diagnostics.
    result = parser.analyze_pdf(Path(os.environ["PLANNER_PRIVATE_PDF"]),
                                horizon_start=date(2027, 1, 1), horizon_end=date(2027, 1, 2))
    counts = dict.fromkeys(("recognized", "vacation", "marker", "pending"), 0)
    for value in result["cells"]:
        for candidate in recognize(value, []):
            counts[candidate.status] += 1
    assert len(result["cells"]) == 2
    assert counts["recognized"] == 0


def test_geometry_joins_split_clock_fragments_without_inventing_spaces():
    value = cell()
    value["spans"] = [
        {"text": "09:", "bbox": [10, 20, 25, 30], "visible": True},
        {"text": "00", "bbox": [25, 20, 35, 30], "visible": True},
        {"text": "Class", "bbox": [40, 20, 65, 30], "visible": True},
    ]
    assert recognize(value, CATALOG)[0].start == datetime(2027, 1, 1, 9)


def test_explicit_same_line_multiple_entries():
    results = recognize(cell("09:00 Class; 14:00-15:00 Lesson"), CATALOG)
    assert [result.duration_minutes for result in results] == [45, 60]
    assert all(result.status == "recognized" for result in results)


def test_ocr_is_typed_review_only_and_redacts_unknown_labels():
    evidence = sanitize_ocr(["09:00 Class", "14:00 Private synthetic label"])
    assert "Class" not in json.dumps(evidence)
    assert "Private synthetic label" not in json.dumps(evidence)
    value = cell()
    value["ocr"] = evidence
    complete, unknown = recognize(value, CATALOG)
    assert complete.status == unknown.status == "pending"
    assert complete.origin == unknown.origin == "ocr"
    assert complete.category_key == "lesson" and complete.start == datetime(2027, 1, 1, 9)
    assert unknown.category_key is unknown.end is None
    assert unknown.start == datetime(2027, 1, 1, 14)
    assert "Private synthetic label" not in complete.model_dump_json() + unknown.model_dump_json()


@pytest.mark.parametrize("line", ["cancel Class", "move Class", "repeat Class",
                                  "09:00 Vacation", "travel", "trip"])
def test_ocr_instructions_invalidate_positive_sibling(line):
    value = cell()
    value["ocr"] = sanitize_ocr(["09:00 Class", line])
    result, = recognize(value, CATALOG)
    assert result.status == "pending" and result.start is result.category_key is None


def test_ocr_on_vacation_does_not_drop_the_recognized_clock():
    value = cell()
    value["vacation_sticker"] = True
    value["ocr"] = sanitize_ocr(["Vacation", "16:00"])
    vacation, partial = recognize(value, CATALOG)
    assert vacation.status == "vacation"
    assert partial.status == "pending" and partial.start == datetime(2027, 1, 1, 16)
    assert partial.category_key is partial.end is None


@pytest.mark.parametrize("lines", [["Class"], ["Class 24:00"], ["Class 09:99"]])
def test_ocr_partial_never_guesses_times(lines):
    value = cell()
    value["ocr"] = sanitize_ocr(lines)
    result, = recognize(value, CATALOG)
    assert result.status == "pending"
    assert result.start is result.end is None


def test_approved_native_evidence_wins_over_ocr():
    value = cell("09:00 Class")
    value["ocr"] = sanitize_ocr(["14:00 Class"])
    result, = recognize(value, CATALOG)
    assert result.status == "recognized" and result.origin == "native"
    assert result.start == datetime(2027, 1, 1, 9)


def test_ocr_ambiguous_category_never_picks_catalog_order():
    value = cell()
    value["ocr"] = sanitize_ocr(["09:00 Class"])
    result, = recognize(value, [*CATALOG, dict(CATALOG[0], key="other")])
    assert result.category_key is result.end is None
    assert result.start == datetime(2027, 1, 1, 9)


@pytest.mark.parametrize("lines", [["09:00", "Class"], ["Class", "09:00"]])
def test_ocr_adjacent_clock_and_label_use_native_entry_rules(lines):
    value = cell()
    value["ocr"] = sanitize_ocr(lines)
    result, = recognize(value, CATALOG)
    assert result.reason == "ocr_complete" and result.start == datetime(2027, 1, 1, 9)


def test_ocr_explicit_range_uses_only_read_times_not_category_duration():
    value = cell()
    value["ocr"] = sanitize_ocr(["09:00-10:30 Class"])
    result, = recognize(value, CATALOG)
    assert result.status == "pending" and result.reason == "ocr_complete"
    assert result.start == datetime(2027, 1, 1, 9)
    assert result.end == datetime(2027, 1, 1, 10, 30)


def test_approved_native_sticker_and_clock_win_over_ocr():
    value = cell("09:00")
    value["graphics"] = [{"kind": "fill-image", "fingerprint": "approved"}]
    value["ocr"] = sanitize_ocr(["14:00 Class"])
    catalog = [dict(CATALOG[0], evidence={"sticker_fingerprints": ["approved"]})]
    result, = recognize(value, catalog)
    assert result.status == "recognized" and result.origin == "native"
    assert result.start == datetime(2027, 1, 1, 9)


def test_native_positive_entry_survives_other_pending_entry_with_ocr():
    from app.planner_recognition import sanitize_ocr

    value = cell("09:00 Class", "Unknown")
    value["ocr"] = sanitize_ocr(["14:00 Class"])
    results = recognize(value, CATALOG)
    assert [item.status for item in results] == ["recognized", "pending"]
    assert all(item.origin == "native" for item in results)
    assert results[0].start == datetime(2027, 1, 1, 9)


@pytest.mark.parametrize("changes", [{"visible": False}, {"struck": True}])
def test_ocr_cannot_recover_unsafe_native_text(changes):
    from app.planner_recognition import sanitize_ocr

    value = cell("09:00 Class")
    value["spans"][0].update(changes)
    value["ocr"] = sanitize_ocr(["09:00 Class"])
    result, = recognize(value, CATALOG)
    assert result.status == "pending" and result.origin == "native"
    assert result.reason == "unsafe_text" and result.start is None


def test_ocr_cannot_bypass_native_instruction_with_unknown_graphics():
    from app.planner_recognition import sanitize_ocr

    value = cell("cancel Class")
    value["graphics"] = [{"kind": "fill-image", "fingerprint": "unknown"}]
    value["ocr"] = sanitize_ocr(["09:00 Class"])
    result, = recognize(value, CATALOG)
    assert result.status == "pending" and result.origin == "native"
    assert result.start is None
