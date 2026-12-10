"""Text normalization shared by retrieval and interests. Leaf module: stdlib only.

lowercase -> strip accents ("memória" -> "memoria") -> words -> drop stopwords (pt+en)
-> fold simple plurals ("robots" -> "robot").
"""

from __future__ import annotations

import re
import unicodedata

_STOPWORDS_EN = (
    "a an and are as at be but by can do does for from had has have he her his how i if in "
    "into is it its me my no not of on or our she so that the their them then there they "
    "this to was we were what when where which who why will with you your about just like "
    "please tell know remember again also any some get got love loves loved want wants "
    "think thinks really very much thing things stuff"
)
_STOPWORDS_PT = (  # accents already stripped by _fold
    "a o as os um uma uns umas de do da dos das em no na nos nas por para pra com sem e ou "
    "mas que se nao sim eu tu ele ela nos vos eles elas me te lhe meu minha seu sua isso "
    "isto aquilo esse essa este esta foi ser estar tem ter ja mais muito pouco como quando "
    "onde qual quem porque tambem sobre voce vc lembra lembrar lembro sabe fala oi ola "
    "ai entao aqui ali la ate adoro adora gosto gosta quero quer acho acha amo ama "
    "coisa coisas bem bom boa legal"
)
_STOPWORDS = frozenset(f"{_STOPWORDS_EN} {_STOPWORDS_PT}".split())

_WORD = re.compile(r"[a-z0-9]+")


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _stem(word: str) -> str:
    # Deliberately tiny: fold common plurals so "robots" matches "robot".
    # "-es" is only a plural ending after s/x/z/r/ch/sh ("flores" -> "flor", "boxes" -> "box");
    # elsewhere just drop the "s" ("tides" -> "tide", not "tid").
    if len(word) > 4 and word.endswith("es") and word[-3] in "sxzr":
        return word[:-2]
    if len(word) > 5 and word.endswith(("ches", "shes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def tokenize_ordered(text: str, *, stem: bool = True) -> list[str]:
    """Meaningful normalized words in order of first appearance, without duplicates.

    `stem=False` keeps words whole (for names in phrases: "James Webb" stays "james webb").
    """
    seen: dict[str, None] = {}
    for word in _WORD.findall(_fold(text)):
        if word in _STOPWORDS:
            continue
        folded = _stem(word) if stem else word
        if len(folded) >= 2 and folded not in _STOPWORDS:
            seen.setdefault(folded, None)
    return list(seen)


def tokenize(text: str) -> set[str]:
    return set(tokenize_ordered(text))
