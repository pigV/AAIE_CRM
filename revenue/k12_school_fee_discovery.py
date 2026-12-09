"""Choose a single dated international tuition PDF from approved school pages."""

from dataclasses import dataclass
from html.parser import HTMLParser
import re
from urllib.parse import urljoin, urlsplit


PENINSULA = "https://www.peninsulagrammar.vic.edu.au/fees/"
TOORAK = "https://www.toorakcollege.vic.edu.au/discover-us/fees"

# Digistorm hosts documents for many schools. Toorak links must stay in its own tenant.
LANDINGS = {
    PENINSULA: (
        "Fee Statement", "www.peninsulagrammar.vic.edu.au",
        r"/wp-content/uploads/20\d{2}/(?:0[1-9]|1[0-2])/{year}-Fee-Statement-International-Students.pdf",
        "00333A", r"Fee Statement\s+{year}\s+International Students\b",
    ),
    TOORAK: (
        "Schedule of Fees", "media.digistormhosting.com.au",
        r"/tc-au-vic-110-website-2022/documents/{year}-International-Schedule-Fees-and-Charges.pdf",
        "00349D", r"International Student\s+Fees and Charges\s+{year}\b",
    ),
}


SCHOOL_NAMES = {
    PENINSULA: {"peninsula grammar", "the peninsula school", "the peninsula school limited"},
    TOORAK: {"toorak college", "toorak college mount eliza"},
}


def school_matches_landing(landing, name):
    normalized = " ".join(re.findall(r"[a-z0-9]+", name.casefold()))
    return normalized in SCHOOL_NAMES[landing]


@dataclass(frozen=True)
class PublishedFeeDocument:
    source_url: str
    text: str


class FeeLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.href = None
        self.label = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.label = []

    def handle_data(self, data):
        if self.href is not None:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href is not None:
            self.links.append((self.href, " ".join(" ".join(self.label).split())))
            self.href = None


def discover_fee_pdf(landing, html, year):
    profile = LANDINGS.get(landing)
    if profile is None:
        return None
    wording, hostname, path, _, _ = profile
    label = re.compile(rf"{year} {wording}\s*[-–—]\s*International Students", re.I)
    expected_path = re.compile(path.replace(".pdf", r"\.pdf").replace("{year}", str(year)), re.I)
    parser = FeeLinks()
    parser.feed(html)
    parser.close()
    candidates = set()
    for href, text in parser.links:
        if not label.fullmatch(text):
            continue
        try:
            url = urljoin(landing, href)
            parsed = urlsplit(url)
        except ValueError:
            continue
        if (
            parsed.scheme == "https" and parsed.netloc == hostname and not parsed.fragment
            and expected_path.fullmatch(parsed.path)
            and (not parsed.query or (landing == TOORAK and re.fullmatch(r"v=\d{1,20}", parsed.query)))
        ):
            candidates.add(url)
    return next(iter(candidates)) if len(candidates) == 1 else None


def verify_fee_pdf(landing, text, year):
    _, _, _, provider, title = LANDINGS[landing]
    providers = set(re.findall(r"\bCRICOS\s+Provider\s+Code\s*:\s*([0-9]{5}[A-Z])\b", text, re.I))
    return providers == {provider} and bool(re.search(title.replace("{year}", str(year)), text, re.I))
