"""Jarvis must read a server's docs (conflict copies too) before advising a reboot (ticket 1c1d9bfa)."""
from core import brain


def test_prompt_demands_docs_check_before_risky_server_advice():
    text = brain.base_prompt()
    assert "READ that\nserver's folder first" in text
    assert "*.conflict-*" in text
    assert "may not come back" in text
