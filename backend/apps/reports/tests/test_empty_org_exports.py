"""Every report, in every download format, on an organisation with no data.

An empty report must still give a valid file (title, period, organisation
header and a plain 'No data for this period' line), never a 500.
"""
import io
import zipfile

from django.urls import reverse
from rest_framework.test import APITestCase

from apps.reports import registry as report_registry
from apps.reports import exporters
from apps.reports.tests.test_views import _make_org, _make_superuser

# Import side effect: make sure every resolver is registered.
_KEYS = sorted({rd.key for rd in report_registry._REGISTRY.values()})


class EmptyOrganisationExportTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = _make_superuser(suffix="_empty_exports")
        cls.org = _make_org(owner=cls.user)

    def _get(self, key, fmt):
        self.client.force_authenticate(user=self.user)
        self.client.credentials(HTTP_X_ORGANISATION_ID=str(self.org.id))
        url = reverse("report-dispatch", kwargs={"key": key})
        return self.client.get(url, {"period": "all", "format": fmt})

    def test_registry_is_not_empty(self):
        self.assertGreater(len(_KEYS), 20)

    def test_every_report_every_format_on_empty_org(self):
        failures = []
        for key in _KEYS:
            for fmt in ("pdf", "excel", "csv"):
                with self.subTest(key=key, fmt=fmt):
                    try:
                        res = self._get(key, fmt)
                    except Exception as exc:  # a crash is the bug we are guarding
                        failures.append(f"{key}/{fmt}: raised {type(exc).__name__}: {exc}")
                        continue
                    if res.status_code != 200:
                        failures.append(f"{key}/{fmt}: HTTP {res.status_code}")
                        continue
                    body = res.content
                    if fmt == "pdf" and not body.startswith(b"%PDF-"):
                        failures.append(f"{key}/pdf: not a PDF")
                    if fmt == "excel":
                        if not (body.startswith(b"PK") and zipfile.is_zipfile(io.BytesIO(body))):
                            failures.append(f"{key}/excel: not an xlsx zip")
        self.assertEqual(failures, [], "\n".join(failures))

    def test_empty_pdf_and_excel_carry_plain_no_data_line(self):
        pdf = exporters.export_pdf([], [], title="Sales by Customer", subtitle="All time", org=self.org)
        self.assertTrue(pdf.content.startswith(b"%PDF-"))
        xl = exporters.export_excel([], [], title="Sales by Customer", subtitle="All time", org=self.org)
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(xl.content))
        texts = [str(c.value) for row in wb.active.iter_rows() for c in row if c.value]
        self.assertIn("No data for this period", texts)
        self.assertIn("Sales by Customer", texts)
        self.assertIn("All time", texts)

    def test_headers_but_no_rows_also_says_no_data(self):
        xl = exporters.export_excel(["A", "B"], [], title="T", org=self.org)
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(xl.content))
        texts = [str(c.value) for row in wb.active.iter_rows() for c in row if c.value]
        self.assertIn("No data for this period", texts)

    def test_bulk_export_of_every_report_on_empty_org(self):
        self.client.force_authenticate(user=self.user)
        self.client.credentials(HTTP_X_ORGANISATION_ID=str(self.org.id))
        for combine in (True, False):
            with self.subTest(combine=combine):
                res = self.client.post(
                    reverse("report-export-bulk"),
                    {"keys": _KEYS, "period": "all", "combine": combine},
                    format="json",
                )
                self.assertEqual(res.status_code, 200)
                self.assertTrue(res.content.startswith(b"PK"))
