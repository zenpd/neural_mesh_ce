from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTEXT = (ROOT / "ui/src/pages/ContextGraphPage.tsx").read_text(encoding="utf-8")
ASK = (ROOT / "ui/src/pages/AskPage.tsx").read_text(encoding="utf-8")
GETTING = (ROOT / "help_kb/getting_started.md").read_text(encoding="utf-8")
HELP = (ROOT / "help_kb/help_chat_and_ask_neuralmesh.md").read_text(encoding="utf-8")


def test_c1_race_guard_has_no_office_file_dependency():
    assert "officeFile" not in CONTEXT
    assert "const ready = Boolean(hasUploadSource && !reading && !urlReading" in CONTEXT


def test_c2_ask_page_shows_graph_answers_found_not_used_and_time():
    assert "Context graph answers" in ASK
    assert "Found, not used in the answer" in ASK
    assert "Answer time:" in ASK


def test_c10_same_url_replaces_without_version_question():
    assert "const sameUrl = sourceMode === 'website' ? urlSuggestion?.same_url ?? null" in CONTEXT
    assert "const about = earlier && earlier.match !== 'same'" in CONTEXT
    assert "const replacing = Boolean(earlier && (answer || sameUrl))" in CONTEXT
    assert "This webpage replaces the earlier page at this address" in CONTEXT


def test_c11_saved_route_state_is_cleared_before_reload():
    assert "onSaved={() => { navigate(location.pathname, { replace: true, state: null }); void load() }}" in CONTEXT


def test_c12_help_uses_data_ingest_three_sources_and_office_types():
    text = GETTING + HELP
    assert "Open **Data ingest**, choose **Files**" in text
    assert "choose **Website URL**" in text
    assert "choose **Graph JSON**" in text
    assert ".pptx" in text and ".xlsx" in text


def test_c17_website_tab_hides_json_structure_controls():
    assert "style={sourceMode === 'website' || (batch && !oneGraph) ? { display: 'none' } : undefined}" in CONTEXT
    assert "style={sourceMode === 'website' ? { display: 'none' } : undefined}" in CONTEXT
    assert "text_hash: urlSuggestion.text_hash" in CONTEXT
