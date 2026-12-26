"""Research web tools also open what they read in the shared browser pane (finding 249)."""
from dourmouse import browser_agent
from dourmouse import general_roster as gr


def test_fetch_mirrors_only_a_real_read(monkeypatch):
    seen = []
    monkeypatch.setattr(browser_agent, "show_source_in_pane", lambda u: seen.append(u) or True)
    monkeypatch.setattr(gr, "_fetch_url_tool", lambda a: "FETCHED https://example.com (3 chars):\nabc")
    assert gr._watched_fetch_tool({"url": "https://example.com"}).startswith("FETCHED")
    monkeypatch.setattr(gr, "_fetch_url_tool", lambda a: "REFUSED: no")
    gr._watched_fetch_tool({"url": "http://127.0.0.1"})
    assert seen == ["https://example.com"]


def test_search_mirrors_results_page_not_errors(monkeypatch):
    seen = []
    monkeypatch.setattr(browser_agent, "show_source_in_pane", lambda u: seen.append(u) or True)
    monkeypatch.setattr(gr, "_web_search_tool", lambda a: "WEB SEARCH RESULTS (x)")
    gr._watched_search_tool({"query": "python gil"})
    monkeypatch.setattr(gr, "_web_search_tool", lambda a: "WEB SEARCH FAILED (x)")
    gr._watched_search_tool({"query": "other"})
    assert seen == ["https://duckduckgo.com/?q=python+gil"]


def test_no_pane_means_no_load(monkeypatch):
    monkeypatch.setattr(browser_agent, "_electron_pane_configured", lambda: None)
    assert browser_agent.show_source_in_pane("https://example.com") is False
    assert browser_agent.show_source_in_pane("file:///etc/passwd") is False
