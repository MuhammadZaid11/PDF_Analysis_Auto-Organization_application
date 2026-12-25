import pandas as pd
from openpyxl import load_workbook

from src.organizer import plan_copy, run_copy
from src.reporting import SHEETS, build_frames, generate_reports
from tests.conftest import make_pdf

TENDER = "This notice invites a tender for road construction works under the program."
NOTHING = "A cheerful letter about gardening, flowers and the weather in spring season."


def populate(ws):
    first = make_pdf(ws.source / "tender.pdf", [TENDER])
    (ws.source / "tender copy.pdf").write_bytes(first.read_bytes())
    make_pdf(ws.source / "اردو نام.pdf", [NOTHING])
    make_pdf(ws.source / "=formula.pdf", [TENDER + " other"])
    (ws.source / "bad.pdf").write_bytes(b"junk")
    ws.processor.scan()
    ws.processor.run()
    plan = plan_copy(ws.db, ws.processor.analysis, ws.source, ws.settings.output_dir)
    run_copy(ws.db, plan, ws.source, ws.settings.output_dir, enabled=True)


def test_frames_split_documents_correctly(workspace):
    populate(workspace)
    frames = build_frames(workspace.db)
    assert list(frames) == SHEETS
    assert len(frames["All Documents"]) == 5
    assert len(frames["Matched Documents"]) == 3
    assert list(frames["Review Required"]["File Name"]) == ["اردو نام.pdf"]
    assert list(frames["Processing Errors"]["File Name"]) == ["bad.pdf"]
    assert len(frames["Duplicates"]) == 2
    assert len(frames["Copy Manifest"]) == 3
    matched = frames["Matched Documents"].iloc[0]
    assert matched["Matched Keywords"] == "tender" and "[p.1]" in matched["Evidence Snippets"]


def test_summary_sheet_has_counts(workspace):
    populate(workspace)
    summary = dict(build_frames(workspace.db)["Summary"].values)
    assert summary["Total PDFs discovered"] == 5 and summary["Processing errors"] == 1
    assert summary["Category: PROCUREMENT"] == 3


def test_excel_and_csv_are_written(workspace):
    populate(workspace)
    xlsx, csvs = generate_reports(workspace.db, workspace.settings.report_dir)
    wb = load_workbook(xlsx)
    assert wb.sheetnames == SHEETS
    sheet = wb["All Documents"]
    assert sheet.freeze_panes == "A2"
    assert sheet.auto_filter.ref.startswith("A1:")
    assert sheet.column_dimensions["A"].width >= 10
    names = [sheet.cell(row=r, column=1).value for r in range(2, sheet.max_row + 1)]
    assert "اردو نام.pdf" in names
    assert "'=formula.pdf" in names  # formula-looking text is neutralised
    assert len(csvs) == len(SHEETS)
    df = pd.read_csv([c for c in csvs if c.name == "all_documents.csv"][0], encoding="utf-8-sig")
    assert "اردو نام.pdf" in set(df["File Name"]) and len(df) == 5


def test_report_does_not_contain_full_text(workspace):
    populate(workspace)
    xlsx, _ = generate_reports(workspace.db, workspace.settings.report_dir)
    wb = load_workbook(xlsx)
    longest = max(len(str(c.value)) for row in wb["All Documents"].iter_rows() for c in row if c.value)
    assert longest < 1500


def test_empty_database_still_produces_report(workspace):
    xlsx, csvs = generate_reports(workspace.db, workspace.settings.report_dir)
    assert xlsx.exists() and len(csvs) == len(SHEETS)


# ------------------------------------------------------------------------------------------- Phase 9 sheets
def test_new_columns_show_rules_version_strength_rule_and_copy_verification(workspace):
    populate(workspace)
    docs = build_frames(workspace.db)["All Documents"].set_index("File Name")
    row = docs.loc["tender.pdf"]
    assert row["Rules Version"] == workspace.processor.analysis.content_hash
    assert row["Match Strength"] in ("strong", "weak", "ambiguous") and row["Decision Rule"]
    assert row["Copy Verification"] == "verified" and row["Automated vs Human"] == "not reviewed"
    assert row["Processing Time (ms)"] >= 0 and row["Pages"] == 1
    assert docs.loc["bad.pdf", "Copy Verification"] == "not copied"
    assert docs.loc["اردو نام.pdf", "Copy Verification"] == "not copied"


def test_category_summary_counts_match_the_documents(workspace):
    populate(workspace)
    frames = build_frames(workspace.db)
    summary = frames["Category Summary"].set_index("Category")
    assert summary.loc["PROCUREMENT", "Documents"] == 3
    assert summary.loc["PROCUREMENT", "Copied and Verified"] == 3
    assert summary.loc["PROCUREMENT", "Duplicates (extra copies)"] == 1
    assert summary.loc["PROCESSING_ERROR", "Documents"] == 1
    assert summary["Documents"].sum() == 5


def test_operational_metrics_use_recorded_timings_and_make_no_accuracy_claim(workspace):
    populate(workspace)
    metrics = {r["Metric"]: r["Value"] for r in build_frames(workspace.db)["Operational Metrics"].to_dict("records")}
    assert metrics["Analysis jobs finished"] == 1
    assert metrics["Failure rate (%)"] == 20.0                     # 1 of 5 processed
    assert metrics["Documents with a recorded processing time"] >= 4
    assert metrics["Average processing time per document (ms)"] >= 0
    assert metrics["Category distribution: PROCUREMENT"] == 3
    assert metrics["Documents OCR was attempted on"] == 0
    text = " ".join(map(str, build_frames(workspace.db)["Operational Metrics"].values.ravel())).lower()
    assert "accuracy" not in text


def test_review_feedback_is_empty_with_caveat_before_any_review_and_filled_after(workspace):
    populate(workspace)
    empty = build_frames(workspace.db)["Review Feedback"]
    assert empty.iloc[0]["Reviewed Documents in Sample"] == 0 and "not representative" in empty.iloc[0]["Caveat"]
    doc = {d["file_name"]: d for d in workspace.db.list_documents()}["اردو نام.pdf"]
    workspace.db.add_review(doc["id"], "sara", "relevant", "FINANCE_BUDGET")
    feedback = build_frames(workspace.db)["Review Feedback"].set_index("Category")
    assert feedback.loc["FINANCE_BUDGET", "Reviewers Put Here"] == 1
    assert feedback.loc["FINANCE_BUDGET", "Of Which Rules Sent to Review"] == 1
    assert (feedback["Reviewed Documents in Sample"] == 1).all()
    assert all("not the accuracy" in c for c in feedback["Caveat"])
    docs = build_frames(workspace.db)["All Documents"].set_index("File Name")
    assert docs.loc["اردو نام.pdf", "Automated Category"] == "REVIEW_REQUIRED"      # automated result untouched
    assert docs.loc["اردو نام.pdf", "Final Category"] == "FINANCE_BUDGET"
    assert docs.loc["اردو نام.pdf", "Automated vs Human"].startswith("changed by reviewer")


def test_review_audit_lists_every_event_including_superseded_ones(workspace):
    populate(workspace)
    doc = {d["file_name"]: d for d in workspace.db.list_documents()}["اردو نام.pdf"]
    from src.review_service import submit_decision
    cats = list(workspace.processor.analysis.categories)
    for choice, category in (("relevant", "FINANCE_BUDGET"), ("not_relevant", None)):
        submit_decision(workspace.db, doc_id=doc["id"], reviewer="sara", allowed=[], choice=choice,
                        category=category, valid_categories=cats)
    audit = build_frames(workspace.db)["Review Audit"]
    assert len(audit) == 2 and list(audit["Reviewer"]) == ["sara", "sara"]
    assert audit.iloc[0]["Action"] == "decision" and audit.iloc[1]["Action"] == "correction"
    assert audit.iloc[1]["Corrects Event"] == audit.iloc[0]["Event"]
    assert pd.notna(audit.iloc[0]["Superseded At"]) and pd.isna(audit.iloc[1]["Superseded At"])


def test_keyword_summary_counts_documents(workspace):
    populate(workspace)
    kw = build_frames(workspace.db)["Keyword Summary"].set_index("Keyword")
    assert kw.loc["tender", "Documents With It"] == 3
    assert kw.loc["tender", "Most Common Final Automated Category"] == "PROCUREMENT"


def test_new_sheets_are_written_to_excel_and_csv(workspace):
    populate(workspace)
    xlsx, csvs = generate_reports(workspace.db, workspace.settings.report_dir)
    wb = load_workbook(xlsx)
    for name in ("Category Summary", "Operational Metrics", "Review Feedback", "Review Audit", "Keyword Summary"):
        assert name in wb.sheetnames
    assert {c.name for c in csvs} >= {"category_summary.csv", "operational_metrics.csv", "review_feedback.csv"}
