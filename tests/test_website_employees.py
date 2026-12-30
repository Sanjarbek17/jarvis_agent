"""Website Team view (ticket 98d45b98): employees listed, 'employees' wording, unassigned jobs kept visible."""
from pathlib import Path

APP = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text()


def test_uses_employees_endpoint_and_unassigned_label():
    assert '"/api/employees"' in APP
    assert "No employee assigned" in APP and "empAvatar(w.employee" in APP


def test_visible_wording_says_employees():
    assert 'text: "Workers"' not in APP
    assert 'text: "Employees"' in APP
