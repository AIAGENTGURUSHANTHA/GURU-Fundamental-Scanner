"""Aladdin lamp icon (cropped from the supplied image) for Streamlit labels.

Streamlit tab / expander / button labels render Markdown images icon-sized (max height =
font height), so `LAMP` can stand in for an emoji. `LAMP_HTML` is for raw-HTML contexts.
The alt text is intentionally empty so no words appear if the image ever fails to load.
"""
LAMP_URI = "data:image/jpeg;base64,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"

LAMP = f"![]({LAMP_URI})"

LAMP_HTML = (
    f'<img src="{LAMP_URI}" alt="" '
    'style="height:1.15em;width:auto;vertical-align:-0.2em;border-radius:3px;margin-right:0.15em;">'
)


import base64
from functools import lru_cache
from pathlib import Path

_BANNER_FILE = Path(__file__).resolve().parents[2] / "static" / "aladdin_lamp_banner.jpg"


@lru_cache(maxsize=1)
def banner_css() -> str:
    """CSS that paints the Aladdin lamp picture into the middle of the page banner.

    Only applies to banners carrying the `guru-banner-lamp` class. Returns an empty string
    if the image file is missing, so the banner simply keeps its plain blue look.
    """
    try:
        uri = "data:image/jpeg;base64," + base64.b64encode(_BANNER_FILE.read_bytes()).decode()
    except OSError:
        return ""
    return (
        "<style>"
        ".guru-page-banner.guru-banner-lamp{position:relative;overflow:hidden;min-height:104px;}"
        ".guru-page-banner.guru-banner-lamp::after{content:'';position:absolute;left:50%;transform:translateX(-50%);top:0;bottom:0;"
        "width:min(345px,55%);"
        f"background:url({uri}) 0 72%/cover no-repeat;"
        "-webkit-mask-image:linear-gradient(90deg,transparent 0%,#000 28%,#000 72%,transparent 100%);"
        "mask-image:linear-gradient(90deg,transparent 0%,#000 28%,#000 72%,transparent 100%);z-index:1;pointer-events:none;}"
        ".guru-page-banner.guru-banner-lamp .guru-banner-left,"
        ".guru-page-banner.guru-banner-lamp .guru-banner-right{position:relative;z-index:2;}"
        ".guru-page-banner.guru-banner-lamp .guru-banner-right{align-self:flex-start;margin-top:.15rem;}"
        ".guru-page-banner.guru-banner-lamp .guru-banner-badge{background:rgba(10,30,60,.55);}"
        ".guru-page-banner.guru-banner-lamp .guru-banner-left{text-shadow:0 1px 3px rgba(0,0,0,.55);}"
        "@media (max-width:760px){.guru-page-banner.guru-banner-lamp::after{width:60%;opacity:.55;}}"
        "</style>"
    )
