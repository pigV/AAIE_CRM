from io import BytesIO
import unittest


PENINSULA = "https://www.peninsulagrammar.vic.edu.au/fees/"
TOORAK = "https://www.toorakcollege.vic.edu.au/discover-us/fees"
TOORAK_CDN = "https://media.digistormhosting.com.au/tc-au-vic-110-website-2022/documents"
PENINSULA_PDF = "https://www.peninsulagrammar.vic.edu.au/wp-content/uploads/2027/10/2028-Fee-Statement-International-Students.pdf"
TOORAK_PDF = f"{TOORAK_CDN}/2028-International-Schedule-Fees-and-Charges.pdf?v=1789535637"
TOORAK_LABEL = "2028 Schedule of Fees - International Students"
PENINSULA_LABEL = "2028 Fee Statement – International Students"


def link(href, text):
    return f'<a href="{href}"><span>{text}</span></a>'


class SchoolFeeDiscoveryTests(unittest.TestCase):
    def test_next_year_pdf_matches_link_text_and_provider_path(self):
        from revenue.k12_school_fee_discovery import discover_fee_pdf

        self.assertEqual(discover_fee_pdf(PENINSULA, link(PENINSULA_PDF, PENINSULA_LABEL), 2028), PENINSULA_PDF)
        toorak_html = link(TOORAK_PDF, TOORAK_LABEL) + link(TOORAK_PDF.replace("2028", "2027"),
                                                          TOORAK_LABEL.replace("2028", "2027"))
        self.assertEqual(discover_fee_pdf(TOORAK, toorak_html, 2028), TOORAK_PDF)
        self.assertIsNone(discover_fee_pdf(TOORAK, toorak_html, 2029))

    def test_ignores_wrong_tenant_host_fee_kind_and_year(self):
        from revenue.k12_school_fee_discovery import discover_fee_pdf

        cases = [
            link(TOORAK_PDF.replace("2022", "9999"), TOORAK_LABEL),
            link(TOORAK_PDF.replace(".com.au", ".com.au.example.net"), TOORAK_LABEL),
            link(TOORAK_PDF.replace("/2028-", "/2027-"), TOORAK_LABEL),
            link(TOORAK_PDF, TOORAK_LABEL.replace("International", "Local")),
            link(TOORAK_PDF.replace("https://", "http://"), TOORAK_LABEL),
            link(TOORAK_PDF.replace("/2028-", "/%2e%2e/2028-"), TOORAK_LABEL),
            link(TOORAK_PDF.replace("?v=", "?redirect="), TOORAK_LABEL),
        ]
        for html in cases:
            with self.subTest(html=html):
                self.assertIsNone(discover_fee_pdf(TOORAK, html, 2028))
        self.assertIsNone(discover_fee_pdf(PENINSULA, link(TOORAK_PDF, PENINSULA_LABEL), 2028))

    def test_ambiguous_current_documents_hold_for_review(self):
        from revenue.k12_school_fee_discovery import discover_fee_pdf

        html = link(TOORAK_PDF, TOORAK_LABEL) + link(TOORAK_PDF.replace("1789535637", "1800000000"), TOORAK_LABEL)
        self.assertIsNone(discover_fee_pdf(TOORAK, html, 2028))
        self.assertEqual(discover_fee_pdf(TOORAK, link(TOORAK_PDF, TOORAK_LABEL) * 2, 2028), TOORAK_PDF)

    def test_fetch_requires_pdf_mime_and_document_year_and_provider(self):
        from reportlab.pdfgen import canvas

        from revenue.k12_fee_refresh import parse_annual_fee
        from tools.runtime_k12_fee_refresh import collect_official_fee

        html = link(TOORAK_PDF, TOORAK_LABEL).encode()
        fetched = []

        def pdf_for(year, provider):
            buffer = BytesIO()
            document = canvas.Canvas(buffer)
            text = document.beginText(72, 720)
            for row in (
                f"INTERNATIONAL STUDENT FEES AND CHARGES {year}", f"CRICOS Provider Code: {provider}",
                "Year Level Tuition Resource & Activity Levy Annual Charges x2 Instalments",
                *(f"{grade} $42,000 $1,000 $43,000 $21,500" for grade in range(5, 13)),
            ):
                text.textLine(row)
            document.drawText(text)
            document.save()
            return buffer.getvalue()

        def read(url):
            fetched.append(url)
            if url == TOORAK:
                return html, "text/html"
            return raw_pdf, mime

        raw_pdf = pdf_for(2028, "00349D")
        mime = "application/pdf"
        document = collect_official_fee(TOORAK, 2028, read=read)
        self.assertEqual(document.source_url, TOORAK_PDF)
        self.assertEqual(parse_annual_fee(document.text, 2028)["Year 12"], 4200000)
        self.assertEqual(fetched, [TOORAK, TOORAK_PDF])
        raw_pdf = pdf_for(2027, "00349D")
        self.assertEqual(collect_official_fee(TOORAK, 2028, read=read).text, "")
        raw_pdf = pdf_for(2028, "00333A")
        self.assertEqual(collect_official_fee(TOORAK, 2028, read=read).text, "")
        mime = "text/html"
        with self.assertRaisesRegex(ValueError, "did not serve PDF"):
            collect_official_fee(TOORAK, 2028, read=read)
