"""Collects every text that is shown to public users and must exist in Danish."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "rnv"
TEMPLATE_CALL = re.compile(r"""_\(\s*(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')""")
# Admin pages are English only; the shared service form is included in public pages.
ADMIN_ONLY = ("templates/admin/",)
TRANSLATING_FUNCTIONS = {"t", "_", "mail_t", "owner_t"}
LOCALIZED_ERRORS = {"DeliveryError", "UrlError", "LocalizedError"}


def template_strings() -> set[str]:
    found = set()
    for path in (ROOT / "templates").rglob("*.html"):
        if any(part in path.as_posix() for part in ADMIN_ONLY):
            continue
        for double, single in TEMPLATE_CALL.findall(path.read_text()):
            found.add(double or single)
    for path in (ROOT / "templates" / "email").rglob("*.txt"):
        for double, single in TEMPLATE_CALL.findall(path.read_text()):
            found.add(double or single)
    return found


def _first_string(args: list[ast.expr]) -> str | None:
    if args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
        return args[0].value
    return None


def python_strings() -> set[str]:
    found = set()
    for path in ROOT.rglob("*.py"):
        if path.name == "admin.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            if name in TRANSLATING_FUNCTIONS or name in LOCALIZED_ERRORS:
                text = _first_string(node.args)
            elif name == "translate":
                text = _first_string(node.args[1:])
            elif isinstance(func, ast.Call) and getattr(func.func, "id", "") in ("translator", "Translator"):
                text = _first_string(node.args)  # translator(request)("…")
            elif name == "HTTPException":
                text = next(
                    (kw.value.value for kw in node.keywords if kw.arg == "detail" and isinstance(kw.value, ast.Constant)),
                    None,
                )
            else:
                text = None
            if text:
                found.add(text)
    return found


def mapped_strings() -> set[str]:
    from rnv.app import ERROR_TITLES
    from rnv.i18n import CHANNEL_HINTS, CHANNEL_NAMES, STATUS_LABELS, THEME_LABELS, WEEKDAYS
    from rnv.rejseplan import PRODUCT_CLASSES
    from rnv.web.forms import DELAY_BASES, FIELD_LABELS

    texts = set(WEEKDAYS) | set(STATUS_LABELS.values()) | set(CHANNEL_NAMES.values()) | set(CHANNEL_HINTS.values())
    texts |= set(THEME_LABELS.values()) | set(ERROR_TITLES.values()) | set(FIELD_LABELS.values())
    texts |= {label for _, label in PRODUCT_CLASSES} | {label for _, label in DELAY_BASES}
    texts |= {"Every day", "Mon–Fri", "Sat–Sun", "all trains", "cancelled", "does not stop at {station}",
              "{train} is cancelled", "the connection is no longer possible", "The page you are looking for does not exist.",
              "Invalid request.", "The request could not be understood.", "email address"}
    return texts


def all_strings() -> set[str]:
    return template_strings() | python_strings() | mapped_strings()


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(ROOT.parent))
    from rnv.i18n import DA

    missing = sorted(all_strings() - set(DA))
    print(f"{len(all_strings())} strings, {len(missing)} without Danish translation")
    for text in missing:
        print(repr(text))
    sys.exit(1 if missing else 0)
