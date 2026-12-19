from __future__ import annotations

import re

from rnv.i18n import DA, translate

from .i18n_strings import all_strings

PLACEHOLDER = re.compile(r"\{(\w*)\}")


def test_every_public_text_has_a_danish_translation():
    assert sorted(all_strings() - set(DA)) == []


def test_translations_keep_their_placeholders():
    wrong = {en: da for en, da in DA.items() if sorted(PLACEHOLDER.findall(en)) != sorted(PLACEHOLDER.findall(da))}
    assert wrong == {}


def test_translate():
    assert translate("da", "{train} is cancelled", train="IC 832") == "IC 832 er aflyst"
    assert translate("en", "{train} is cancelled", train="IC 832") == "IC 832 is cancelled"
    assert translate("da", "not a known text") == "not a known text"
