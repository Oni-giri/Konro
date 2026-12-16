"""Every Omakase or app class the React code uses has a style rule.

The removed server pages styled some classes inline (templates/base.html), so the app used them
without any rule of its own: Run details' step rows lost their layout. This catches that.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend" / "src"
OMAKASE_CSS = ROOT / "src" / "act_ci" / "static" / "omakase" / "css" / "omakase.css"

# Classes that only mark elements for scripts and tests, and prefixes finished at runtime.
HOOKS = {"act-log-pre", "act-signout", "act-step", "om-theme"}
PREFIXES = ("act-ansi-f", "act-ansi-g", "act-proj-", "act-rp-proj-", "om-mk-", "om-st-")
# Text that looks like a class name but isn't one: the Compose project name in the Backup page's
# commands. Only this exact phrase is taken out, so an act-ci class anywhere else is still caught.
NOT_A_CLASS = "docker compose -p act-ci exec"


def test_every_class_the_app_uses_has_a_rule() -> None:
    css = OMAKASE_CSS.read_text(encoding="utf-8")
    css += "".join(p.read_text(encoding="utf-8") for p in FRONTEND.rglob("*.css"))
    defined = set(re.findall(r"\.([A-Za-z][\w-]*)", css))
    missing: dict[str, str] = {}
    for path in [*FRONTEND.rglob("*.tsx"), *FRONTEND.rglob("*.ts")]:
        if ".test." in path.name:
            continue
        text = path.read_text(encoding="utf-8").replace(NOT_A_CLASS, "")
        for name in re.findall(r"""["'`\s(]((?:om|act)-[a-z0-9-]+)""", text):
            if name in defined or name in HOOKS or name in PREFIXES:
                continue
            missing.setdefault(name, str(path.relative_to(FRONTEND)))
    assert missing == {}
