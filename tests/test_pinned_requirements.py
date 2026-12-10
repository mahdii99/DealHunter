"""Every deploy installs the same library versions: a new C-library release must never reach the server on its own
(uvloop 0.24.0 / psycopg-binary 3.3.10 came in with routine deploys before the 2026-12-10 segfaults)."""
import faulthandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _lines(name: str) -> list[str]:
    return [ln.split("#")[0].strip() for ln in (ROOT / name).read_text().splitlines() if ln.split("#")[0].strip()]


def test_every_requirement_is_an_exact_version():
    loose = [ln for ln in _lines("requirements.txt") if "==" not in ln or any(c in ln for c in "<>~!,")]
    assert loose == []


def test_suspected_crash_releases_stay_out():
    pins = dict(ln.split("==") for ln in _lines("requirements.txt"))
    assert tuple(map(int, pins["uvloop"].split("."))) < (0, 24)
    assert tuple(map(int, pins["psycopg-binary"].split("."))) < (3, 3, 10)


def test_every_needed_package_is_pinned():
    pins = {ln.split("==")[0].lower() for ln in _lines("requirements.txt")}
    for ln in _lines("requirements.in"):
        name = ln.split("[")[0].split(">")[0].split("<")[0].split("=")[0].strip().lower()
        assert name in pins, name


def test_a_crash_in_c_code_leaves_a_stack_in_the_log():
    import app.main  # noqa: F401
    assert faulthandler.is_enabled()
    assert "PYTHONFAULTHANDLER=1" in (ROOT / "Dockerfile").read_text()
