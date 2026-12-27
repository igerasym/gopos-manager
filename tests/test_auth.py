"""Tests for auth utilities."""
from app.auth import hash_password, verify_password, sign_cookie, verify_cookie


def test_password_hash_and_verify():
    pw = 'TestPass123!'
    hashed = hash_password(pw)
    assert verify_password(pw, hashed)


def test_wrong_password():
    hashed = hash_password('correct')
    assert not verify_password('wrong', hashed)


def test_cookie_sign_and_verify():
    value = 'admin'
    signed = sign_cookie(value)
    assert '.' in signed
    assert verify_cookie(signed) == value


def test_cookie_tampered():
    signed = sign_cookie('admin')
    tampered = signed[:-1] + 'x'
    assert verify_cookie(tampered) is None


def test_cookie_empty():
    assert verify_cookie('') is None
    assert verify_cookie(None) is None


def test_history_rewriting_actions_are_admin_only():
    from app.auth import can_access
    barista, admin = {"role": "barista"}, {"role": "admin"}
    for path in ("/ingredients/delete/5", "/inventory/count/1/update", "/inventory/count/+1/add",
                 "/inventory/count/1/delete"):
        assert not can_access(barista, path), path
        assert can_access(admin, path), path
    for path in ("/inventory/count", "/inventory/count/1", "/ingredients/edit/5", "/inventory/delivery"):
        assert can_access(barista, path), path
