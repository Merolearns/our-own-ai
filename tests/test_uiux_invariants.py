import pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
CSS = (ROOT / "static" / "style.css").read_text()
def test_state_classes_exist():
    for cls in [".skeleton", "aria-busy", ".hold-confirm", ".tab-pill", ".menu"]:
        assert cls in CSS, cls
def test_no_velocity_tilt():
    assert "rotateX" not in CSS and "perspective" not in CSS
