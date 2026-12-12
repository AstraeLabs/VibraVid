# 09.12.26

import copy
import logging
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

logger = logging.getLogger(__name__)

DASH_NS = "urn:mpeg:dash:schema:mpd:2011"
ET.register_namespace("", DASH_NS)


def _q(tag: str) -> str:
    return f"{{{DASH_NS}}}{tag}"


def _base_url(element: ET.Element) -> str:
    base = element.find(_q("BaseURL"))
    return (base.text or "").strip() if base is not None and base.text else ""


def merge_mpd_audios(primary_text: str, extra_texts: list[str]) -> str | None:
    """Merge the audio AdaptationSets of per-language Rakuten MPDs into the primary MPD.

    Each streaming request returns a manifest with the title's video renditions plus a
    single audio AdaptationSet for the requested language. Appending the other languages'
    audio sets (verbatim: their Representation BaseURLs carry the signed per-file tokens)
    yields one manifest the downloader can select every requested audio from.
    """
    try:
        root = ET.fromstring(primary_text)
    except ET.ParseError as e:
        logger.warning(f"Could not parse primary MPD for merge: {e}")
        return None

    period = root.find(_q("Period"))
    if period is None:
        logger.warning("Primary MPD has no Period, cannot merge audios")
        return None
    primary_base = _base_url(root) or _base_url(period)

    merged = 0
    for text in extra_texts:
        try:
            extra_root = ET.fromstring(text)
        except ET.ParseError as e:
            logger.warning(f"Could not parse extra MPD for merge: {e}")
            continue
        extra_period = extra_root.find(_q("Period"))
        if extra_period is None:
            continue
        extra_base = _base_url(extra_root) or _base_url(extra_period)

        for aset in extra_period.findall(_q("AdaptationSet")):
            if not (aset.get("mimeType") or "").startswith("audio"):
                continue
            copied = copy.deepcopy(aset)
            # Representation BaseURLs are relative to the MPD root BaseURL; if the
            # extra manifest's root differs from the primary's, absolutize them.
            if extra_base and extra_base != primary_base:
                for base_el in copied.iter(_q("BaseURL")):
                    if base_el.text and not base_el.text.strip().startswith(("http://", "https://")):
                        base_el.text = urljoin(extra_base, base_el.text.strip())
            period.append(copied)
            merged += 1

    if not merged:
        logger.warning("No audio AdaptationSet merged from extra MPDs")
        return None
    return ET.tostring(root, encoding="unicode", xml_declaration=True)
