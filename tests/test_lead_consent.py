import store
def test_lead_consent_and_opt_out(tmp_path):
    db = str(tmp_path / "t.db"); store.init_db(db)
    lid = store.create_lead(db, {"business_type": "bakery", "phone": "555-0100"})
    lead = store.get_lead(db, lid)
    assert lead["consent_at"] and lead["consent_source"] == "inbound_chat"
    assert lead["opt_out_at"] is None
    store.opt_out_lead(db, lid)
    assert store.get_lead(db, lid)["opt_out_at"]
