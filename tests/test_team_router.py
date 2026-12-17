import team_router as tr
def test_private_forbids_prose_only_voices():
    r = tr.route(task="build", privacy="proprietary")
    assert r["primary"] == "claude_code" and "deepseek" in r["forbidden"]
    assert "kimi" in r["forbidden"] and r["permanent_fix_gate"]
def test_ops_and_parallel():
    r = tr.route(task="ops", deadline_hours=2, risk="high")
    assert r["primary"] == "codex" and r["parallel_first_pass"]
    assert r["claim_dedup"] and r["adversarial_cross_review"]
def test_no_spend_by_default():
    assert tr.route()["spend_allowed"] is False
def test_ledger_silence_not_agreement():
    e = tr.ledger_entry("x", "go", "tests", ["a", "b"], ["c"])
    assert e["quorum"] is False
