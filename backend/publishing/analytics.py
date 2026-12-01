"""Google Analytics 4 and Microsoft Clarity tags for the public site.

Defined once and imported by every public page renderer so the tag can't
drift between `/`, `/recipes`, `/this-week`, and `/recipes/{slug}` — a
page that silently loses its tag is invisible in reporting but looks
perfectly healthy in the browser, which is exactly the kind of gap that
goes unnoticed for months.

Admin pages (`backend/admin/templates/`) deliberately do NOT carry the
tag: internal traffic would inflate sessions and skew engagement metrics
on a site whose real traffic is small enough for that to matter.

The Measurement ID is NOT a secret — gtag.js ships it in the page source
to every visitor by design — so it stays hardcoded here rather than in
Doppler. That also keeps it consistent with `src/index.html`, a static
file no Python process ever renders.
"""

from __future__ import annotations

from backend.utils.logging import get_logger

logger = get_logger(__name__)

GA4_MEASUREMENT_ID = "G-05P73D3237"

GA4_TAG = f"""<!-- Google tag (gtag.js) -->
    <script async src="https://www.googletagmanager.com/gtag/js?id={GA4_MEASUREMENT_ID}"></script>
    <script>
      window.dataLayer = window.dataLayer || [];
      function gtag(){{dataLayer.push(arguments);}}
      gtag('js', new Date());

      gtag('config', '{GA4_MEASUREMENT_ID}');
    </script>"""

# Microsoft Clarity, a public project ID like the GA4 one. The project is set
# to Strict masking with cookies off; the denied consentv2 signal states the
# same choice in code, so Clarity uses a per-page-view ID and sets no cookies
# (https://learn.microsoft.com/en-gb/clarity/setup-and-installation/clarity-consent-api-v2).
CLARITY_PROJECT_ID = "zkh9rstfxq"
CLARITY_LOADER_SIGNATURE = "https://www.clarity.ms/tag/"

CLARITY_TAG = f"""<!-- Microsoft Clarity (cookieless; Strict masking) -->
    <script>
      (function(c,l,a,r,i,t,y){{
        c[a]=c[a]||function(){{(c[a].q=c[a].q||[]).push(arguments)}};
        t=l.createElement(r);t.async=1;t.src="https://www.clarity.ms/tag/"+i;
        y=l.getElementsByTagName(r)[0];y.parentNode.insertBefore(t,y);
      }})(window, document, "clarity", "script", "{CLARITY_PROJECT_ID}");
      window.clarity("consentv2", {{ad_Storage: "denied", analytics_Storage: "denied"}});
    </script>"""

_HEAD_OPEN = "<head>"


def ensure_ga4_tag(html: str) -> str:
    """Inject GA4 into legacy stored HTML when explicitly requested.

    New reader pages carry ``GA4_TAG`` at build time. Blob pages outlive
    deployments, so public routes use this compatibility helper until a later
    publish replaces legacy HTML. Current pages are returned byte-for-byte.
    """
    if not html or GA4_MEASUREMENT_ID in html:
        return html
    idx = html.find(_HEAD_OPEN)
    if idx == -1:
        logger.warning("GA4 tag not injected: no <head> in page HTML (%d bytes)", len(html))
        return html
    at = idx + len(_HEAD_OPEN)
    return f"{html[:at]}\n    {GA4_TAG}{html[at:]}"


def ensure_clarity_tag(html: str) -> str:
    """Inject Clarity into a legacy stored public page at read time.

    New pages carry ``CLARITY_TAG`` at build time.  Blob pages published
    before the install still pass through the public reader routes, so they
    need the same compatibility treatment as the existing GA4 tag until the
    next weekly render replaces them.
    """
    # Match the loader URL rather than the byte-for-byte template. Stored
    # pages outlive deployments, so a harmless whitespace/template change
    # must not add a second recorder to an already-tagged legacy page.
    if not html or CLARITY_LOADER_SIGNATURE in html:
        return html
    idx = html.find(_HEAD_OPEN)
    if idx == -1:
        logger.warning("Clarity tag not injected: no <head> in page HTML (%d bytes)", len(html))
        return html
    at = idx + len(_HEAD_OPEN)
    return f"{html[:at]}\n    {CLARITY_TAG}{html[at:]}"
