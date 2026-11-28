"""Known Stud.IP installations with the JSON:API enabled, offered in the setup.

Every entry was checked: ``<url>/jsonapi.php/v1/discovery`` answered 200 or 401 (the
JSON:API exists) on the date below; the list comes from SOURCE. Universities change
their learning platform, so this list is a shortcut, never complete: typing any
address by hand always works too.
"""

from __future__ import annotations

import re

from .fsutil import nfc

CHECKED = "2026-11-28"  # date of the last check of every URL below
SOURCE = "https://www.studip.de/nutzen"  # the operators' own list of installations

# (name of the university, base address of its Stud.IP, other words people search for)
INSTANCES: tuple[tuple[str, str, str], ...] = (
    ("Bauhaus-Universität Weimar (Sprachzentrum)", "https://studip.uni-weimar.de", ""),
    ("Berufsakademie Melle", "https://studip.ba-melle.de", ""),
    (
        "Carl von Ossietzky Universität Oldenburg",
        "https://elearning.uni-oldenburg.de",
        "Uni Oldenburg",
    ),
    ("Ernst-Abbe-Hochschule Jena (Sozialwesen)", "https://studip.sw.eah-jena.de", "EAH"),
    ("Evangelische Hochschule Dresden", "https://studip.ehs-dresden.de", "EHS"),
    ("Georg-August-Universität Göttingen", "https://studip.uni-goettingen.de", "Uni Göttingen"),
    (
        "HAWK Hildesheim/Holzminden/Göttingen",
        "https://studip.hawk.de",
        "Hochschule für angewandte Wissenschaft und Kunst",
    ),
    ("Hochschule Flensburg", "https://elearning.hs-flensburg.de", ""),
    ("Hochschule für Bildende Künste Braunschweig", "https://studip.hbk-bs.de", "HBK"),
    ("Hochschule für Künste im Sozialen, Ottersberg", "https://studip.hks.jetzt", "HKS"),
    ("Hochschule für Wirtschaft und Umwelt Nürtingen-Geislingen", "https://neo.hfwu.de", "HfWU"),
    ("Hochschule für Öffentliche Verwaltung Bremen", "https://studip.hfoev-bremen.de", "HfÖV"),
    ("Hochschule Geisenheim", "https://studip.hs-gm.de", ""),
    ("Hochschule Hannover (Fakultät III)", "https://f3-studip.fh-h.de", "HsH"),
    ("Hochschule Merseburg", "https://homeportal.hs-merseburg.de", ""),
    ("Hochschule RheinMain (Wiesbaden)", "https://studip.hs-rm.de", "Rüsselsheim"),
    ("Hochschule Schmalkalden", "https://studip.hs-schmalkalden.de", ""),
    ("Hochschule Trier", "https://studip.hochschule-trier.de", ""),
    ("Hochschule Wismar", "https://studip.hs-wismar.de", ""),
    ("IBS IT & Business School Oldenburg", "https://studip.ibs-ol.de", ""),
    ("Justus-Liebig-Universität Gießen", "https://studip.uni-giessen.de", "JLU Giessen"),
    ("Leibniz Universität Hannover", "https://studip.uni-hannover.de", "LUH Uni Hannover"),
    ("Leibniz-Fachhochschule Hannover", "https://studip.leibniz-fh.de", ""),
    ("Martin-Luther-Universität Halle-Wittenberg", "https://studip.uni-halle.de", "MLU Uni Halle"),
    (
        "Ostfalia Hochschule (Wolfenbüttel)",
        "https://studip.ostfalia.de",
        "Salzgitter Suderburg Wolfsburg",
    ),
    ("Pädagogische Hochschule Heidelberg", "https://studip.ph-heidelberg.de", "PH Heidelberg"),
    ("Pädagogische Hochschule Karlsruhe", "https://studip.ph-karlsruhe.de/studip", "PH Karlsruhe"),
    (
        "Technische Universität Braunschweig",
        "https://studip.tu-braunschweig.de",
        "TU Braunschweig TUBS",
    ),
    ("Technische Universität Clausthal", "https://studip.tu-clausthal.de", "TU Clausthal"),
    ("Technische Universität Hamburg", "https://e-learning.tuhh.de", "TUHH TU Hamburg Harburg"),
    (
        "University of Labour (Frankfurt am Main)",
        "https://studip.university-of-labour.de/studip",
        "Hochschule der Arbeit",
    ),
    ("Universität Augsburg", "https://digicampus.uni-augsburg.de", "digicampus"),
    ("Universität Bremen", "https://elearning.uni-bremen.de", ""),
    ("Universität Osnabrück", "https://studip.uni-osnabrueck.de", "Uni Osnabrück"),
    ("Universität Passau", "https://studip.uni-passau.de/studip", ""),
    ("Universität Trier", "https://studip.uni-trier.de", ""),
    ("Universität Vechta", "https://studip.uni-vechta.de", ""),
)


def _fold(text: str) -> str:
    text = nfc(text).casefold()
    for a, b in (("ä", "a"), ("ö", "o"), ("ü", "u"), ("ß", "ss")):
        text = text.replace(a, b)
    return text.replace("ae", "a").replace("oe", "o").replace("ue", "u")


def search(text: str, limit: int = 6) -> list[tuple[str, str]]:
    """Installations whose name or address contains every word of ``text``."""
    words = _fold(text).split()
    if not words:
        return []
    ranked = []
    for name, url, aliases in INSTANCES:
        text = _fold(f"{name} {url} {aliases}")
        if not all(w in text for w in words):
            continue
        starts = {t[: len(w)] for t in re.split(r"[^a-z0-9]+", text) for w in words}
        at_word_start = sum(1 for w in words if w in starts)  # "tu" -> "TU ...", not "Institut"
        ranked.append((-at_word_start, name.casefold(), name, url))
    return [(name, url) for *_, name, url in sorted(ranked)][:limit]


def name_for(url: str) -> str | None:
    """The university of a known address (for the "connected to ..." line)."""
    key = url.rstrip("/").casefold()
    return next((name for name, u, _ in INSTANCES if u.casefold() == key), None)
