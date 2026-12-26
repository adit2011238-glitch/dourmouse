import json

from dourmouse.local_masker import Masker, load_names, run_batch


def test_rules_and_names(tmp_path):
    names = tmp_path / "c.txt"
    names.write_text("Ayse Ertam\nBrownie\n")
    m = Masker(load_names(names))
    out = m.mask("Hi Ayse, mail ayse@x.com or +971 50 123 4567. Card 4111 1111 1111 1111, ip 10.0.0.5. Dear John Smith, ok. ayse again")
    for leak in ("Ayse", "ayse@x.com", "123 4567", "4111", "10.0.0.5", "John Smith"):
        assert leak not in out
    assert out.count("[NAME_1]") == 2  # same person, same tag


def test_non_luhn_number_kept():
    assert "1234567890123" in Masker().mask("order 1234567890123")


def test_batch_skips_secrets_and_is_incremental(tmp_path):
    src, dst = tmp_path / "s", tmp_path / "d"
    (src / "vault").mkdir(parents=True)
    (src / "vault" / "a.txt").write_text("secret bob@x.com")
    (src / "notes.txt").write_text("Brownie wrote bob@x.com")
    (src / ".env").write_text("KEY=1")
    m = Masker(["Brownie"])
    s1 = run_batch(src, dst, m)
    assert s1["masked"] == 1 and not (dst / "vault").exists() and not (dst / ".env").exists()
    assert "Brownie" not in (dst / "notes.txt").read_text()
    assert run_batch(src, dst, m)["skipped_unchanged"] == 1
    assert "[NAME_1]" in json.loads((dst / ".mask_map.json").read_text())
