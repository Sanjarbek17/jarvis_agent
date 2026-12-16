from core import accounts


def _acct(email, added):
    return {"email": email, "added_at": added, "payload": {"id_token_email": email, "token": {"a": "b"}}}


def test_removed_account_does_not_come_back_from_a_peer():
    local = {"accounts": {"a@x.com": _acct("a@x.com", 1.0)}, "removed": {"b@x.com": 50.0}}
    peer = {"accounts": {"a@x.com": _acct("a@x.com", 1.0), "b@x.com": _acct("b@x.com", 10.0)}}
    merged = accounts.merge_stores(local, peer)
    assert sorted(merged["accounts"]) == ["a@x.com"]
    assert merged["removed"] == {"b@x.com": 50.0}


def test_account_logged_in_again_after_removal_stays():
    local = {"accounts": {"b@x.com": _acct("b@x.com", 100.0)}, "removed": {"b@x.com": 50.0}}
    merged = accounts.merge_stores(local, {"accounts": {}})
    assert "b@x.com" in merged["accounts"]
