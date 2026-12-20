"""The small model's view shows where each link goes, and a copied path opens on the same site."""
from dourmouse.finetune import collect_v2 as c


def test_link_targets_are_shown_and_a_path_opens_on_the_same_site():
    summary = ("URL: https://en.wikipedia.org/wiki/Italy\nTITLE: Italy\nELEMENTS:\n"
               "- e7 [a] 'San Marino' -> https://en.wikipedia.org/wiki/San_Marino\n"
               "- e8 [a] 'Stats' -> https://example.org/stats\n"
               "- e9 [button] 'Search'\n")
    prompt, idmap = c.view("which state is enclosed by Italy", summary, [])
    assert "'San Marino' /wiki/San_Marino" in prompt
    assert "'Stats' https://example.org/stats" in prompt
    call = c.real_call({"name": "browser_open", "arguments": {"url": "/wiki/San_Marino"}}, idmap)
    assert call["arguments"]["url"] == "https://en.wikipedia.org/wiki/San_Marino"
    assert c.real_call({"name": "browser_click", "arguments": {"target": "e1"}}, idmap)["arguments"]["target"] == "e7"
