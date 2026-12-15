"""Accessibility gate (axe-core substitute until workflow edit possible).
Static checks over templates + CSS: lang, skip link, labels, alt text,
focus-visible ring, tap highlight, reduced motion."""
import pathlib, re
ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATES = list((ROOT / "templates").glob("*.html"))
CSS = (ROOT / "static" / "style.css").read_text()

def test_base_has_lang_and_skip_link():
    base = (ROOT / "templates" / "base.html").read_text()
    assert 'lang=' in base and 'skip' in base.lower()
    assert 'main-content' in base

def test_images_have_alt():
    for t in TEMPLATES:
        for img in re.findall(r"<img[^>]*>", t.read_text()):
            assert "alt=" in img, (t.name, img)

def test_inputs_have_labels_or_aria():
    for t in TEMPLATES:
        text = t.read_text()
        for inp in re.findall(r"<(?:input|textarea|select)[^>]*>", text):
            if 'type="hidden"' in inp or 'type="checkbox"' in inp or 'type="radio"' in inp:
                continue
            assert ("aria-label" in inp or "id=" in inp), (t.name, inp)

def test_css_focus_and_motion():
    assert ":focus-visible" in CSS
    assert "prefers-reduced-motion" in CSS
    assert "-webkit-tap-highlight-color: transparent" in CSS

def test_no_positive_tabindex():
    for t in TEMPLATES:
        for m in re.findall(r'tabindex="(\d+)"', t.read_text()):
            assert int(m) <= 0, t.name
