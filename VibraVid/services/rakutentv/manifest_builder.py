# 09.12.26

import xml.etree.ElementTree as ET

NS = {"": "urn:mpeg:dash:schema:mpd:2011"}
ET.register_namespace("", NS[""])


def add_audio(mpd: str, other: str) -> str:
    """*mpd* with the audio tracks of *other*, the MPD of the same title in another language."""
    root, other_root = ET.fromstring(mpd), ET.fromstring(other)
    base = other_root.find("BaseURL", NS)
    period = root.find("Period", NS)

    for track in other_root.iterfind("Period/AdaptationSet", NS):
        if track.get("mimeType", "").startswith("audio"):
            if base is not None:
                track.insert(0, base)  # its files stay relative to their own MPD
            period.append(track)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)
