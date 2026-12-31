"""Website Team view (ticket 98d45b98): employees listed, 'employees' wording, unassigned jobs kept visible."""
from pathlib import Path

APP = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text()


def test_uses_employees_endpoint_and_unassigned_label():
    assert '"/api/employees"' in APP
    assert "No employee assigned" in APP and "empAvatar(t.employee" in APP


def test_visible_wording_says_employees():
    assert 'text: "Workers"' not in APP
    assert 'text: "Employees"' in APP


def test_employees_page_is_one_list_with_a_panel_for_the_selected_employee():
    """Ticket c66eff13: a roster of names with status, search and by-project mode; the panel follows #/workers/@id."""
    assert "Working now · " in APP and '"By project"' in APP or "By project" in APP
    assert "#/workers/@" in APP and "selectedEmployee(" in APP
    assert "Instructions & skills" in APP and '"History"' in APP and "/history`" in APP
    assert "estrip" not in APP and "echip" not in APP      # the sideways row of one-letter circles is gone


def test_ticket_opens_inside_the_project_board():
    assert "#/b/${encodeURIComponent(project)}/${encodeURIComponent(ref)}" in APP
    assert 'where.ticket) showTicket' not in APP and "showTicket(" not in APP
    assert 'kind === "t"' in APP        # old #/t/ links still open the ticket, in the board


def test_running_count_and_list_agree_when_one_employee_runs_several_tickets():
    """Ticket 346fc350: the sidebar counts running tickets (workers.count), so the page header says the same
    number and the lists show every running ticket, not one per employee."""
    assert "`${n} running · ${idle} idle`" in APP and "working · " not in APP.split("function drawWorkersNow")[1].split("function drawRoster")[0]
    assert "const runsOf = " in APP and "alsoCard(sel, items, tref)" in APP
    assert "const runs = items.map(w => ({ w, e: sorted.find(e => e.id === w.employee) }))" in APP   # by project: one row per ticket


def test_by_project_row_selects_its_own_ticket():
    """Ticket 0deaea86: a by-project row is one ticket: its link names the ticket, only it is highlighted, and the panel's
    main ticket (log, buttons, pause) is that ticket; before, all rows of one employee used #/workers/@id and the first ticket."""
    assert "const focusRef = " in APP
    assert "href: job ? `#/workers/${encodeURIComponent(job.ref)}`" in APP
    assert "job.ref === focusRef(sel, items)" in APP
    assert "ticketLog(tref, drawWorkers, 5000)" in APP and "pauseButton(tref," in APP
    assert "w.ref !== tref" in APP
