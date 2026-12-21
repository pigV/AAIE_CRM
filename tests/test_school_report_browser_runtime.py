import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from school_report_browser import NODE, NODE_MODULES
from staging_environment import SCHOOL_REPORT_PDFUNITE
from tools import runtime_control


class SchoolReportBrowserRuntimeTests(unittest.TestCase):
    def profile(self, mode, *, school_library=False):
        root = Path('/Volumes/CRM_TEST_FIXTURE/runtime') / mode
        config = SimpleNamespace(
            root=root, source_root=root.parent.parent / 'code', mode=mode,
            python_executable=root / 'tools/python/pinned/bin/python3.12',
            admin_port=19880, parent_port=19881, ports=(19880, 19881, 19892),
        )
        school_roots = (root / 'school_library_files',) if school_library else ()
        adapter = SimpleNamespace(read_roots=school_roots, nas_write_roots=(), admin_lan_ip='',
                                  school_library_read_roots=school_roots)
        with patch.object(runtime_control.ManagedRuntime, 'from_configuration', return_value=adapter), \
             patch.multiple(runtime_control, load_mail_config=lambda config: None,
                            invoice_pdf_environment=lambda config: {},
                            contract_pdf_environment=lambda config: {},
                            runtime_wechat_network_rules=lambda config, **kwargs: []):
            return runtime_control.sandbox_profile(config)

    def test_pinned_production_can_read_only_the_browser_dependencies(self):
        profile = self.profile('production')
        node = json.dumps(str(NODE))
        self.assertIn(f'(allow file-read* (literal {node})', profile)
        for package in ('playwright', 'playwright-core'):
            self.assertIn(f'(allow file-read* (subpath {json.dumps(str(NODE_MODULES / package))}))', profile)
        self.assertNotIn(f'(subpath {json.dumps(str(NODE_MODULES))})', profile)
        self.assertNotIn(f'(subpath {json.dumps(str(NODE_MODULES.parents[1]))})', profile)
        self.assertNotIn(str(SCHOOL_REPORT_PDFUNITE), profile)

    def test_fixture_and_authorized_school_library_can_read_the_merger(self):
        executable = f'(literal {json.dumps(str(SCHOOL_REPORT_PDFUNITE))})'
        library = json.dumps(str(SCHOOL_REPORT_PDFUNITE.resolve().parent.parent / 'lib'))
        for mode, school_library in [('staging', False), ('production', True)]:
            with self.subTest(mode=mode):
                rules = self.profile(mode, school_library=school_library).splitlines()
                self.assertTrue(any(line.startswith('(allow process-exec ') and executable in line for line in rules))
                self.assertTrue(any(line.startswith('(allow file-read* ') and executable in line for line in rules))
                self.assertIn(f'(allow file-read* (subpath {library}))', rules)
                self.assertFalse(any(line.startswith('(allow file-write* ') and library in line for line in rules))
