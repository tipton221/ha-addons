"""finance/requirements.txt fixes the version of every package that gets installed."""
import os
from importlib import metadata
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

FILE = Path(__file__).resolve().parents[1] / "requirements.txt"


def exact(need: Requirement) -> bool:
    return any(s.operator == "==" and "*" not in s.version for s in need.specifier)


# Dependabot raises versions but can't add a line. An update of its that brings a new package goes in,
# and the next pull request made by hand says what to add.
@pytest.mark.skipif(os.environ.get("GITHUB_ACTOR") == "dependabot[bot]", reason="for a pull request made by hand")
def test_every_package_that_gets_installed_has_a_fixed_version():
    listed = [Requirement(line) for line in FILE.read_text().splitlines() if line and not line.startswith("#")]
    assert all(exact(r) for r in listed)
    fixed, missing = {canonicalize_name(r.name) for r in listed}, set()
    todo = [(r.name, r.extras) for r in listed]
    while todo:
        name, extras = todo.pop()
        for need in map(Requirement, metadata.requires(name) or []):
            if need.marker and not any(need.marker.evaluate({"extra": e}) for e in {"", *extras}):
                continue
            key = canonicalize_name(need.name)
            if key not in fixed | missing:
                (fixed if exact(need) else missing).add(key)  # one exact version is as good as a line
                todo.append((key, need.extras))
    assert not missing, "Add to requirements.txt: " + ", ".join(f"{n}=={metadata.version(n)}" for n in sorted(missing))
