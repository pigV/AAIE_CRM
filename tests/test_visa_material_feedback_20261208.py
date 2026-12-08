"""Conditional material visibility and independent attachment controls."""
import sqlite3
import unittest
from tests.test_visa_material_workspace_ui import Handler, Markup, rows

class MaterialVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(':memory:');self.c.row_factory=sqlite3.Row;self.addCleanup(self.c.close)
        self.c.executescript('''CREATE TABLE users(id INTEGER PRIMARY KEY);INSERT INTO users VALUES(1);
            CREATE TABLE visa_cases(id INTEGER PRIMARY KEY,archived_at TEXT);INSERT INTO visa_cases VALUES(7,NULL),(8,NULL);
            CREATE TABLE visa_checklist_items(id INTEGER PRIMARY KEY,visa_case_id INTEGER,required INTEGER,requirement_status TEXT);
            INSERT INTO visa_checklist_items VALUES(3,7,0,'条件材料'),(4,7,1,'必交'),(5,8,0,'conditional');
            CREATE TABLE visa_document_audit(id INTEGER PRIMARY KEY,visa_case_id INTEGER,document_id INTEGER,action TEXT,before_json TEXT,after_json TEXT,actor_user_id INTEGER,occurred_at TEXT);''')
    def test_selection_is_persistent_case_scoped_and_idempotent(self):
        from visa_material_visibility import requested_material_ids,set_material_requested
        self.assertEqual(set(),requested_material_ids(self.c,7))
        for _ in range(2):set_material_requested(self.c,7,3,True,actor_user_id=1,occurred_at='2026-12-08T12:00:00+11:00')
        self.assertEqual({3},requested_material_ids(self.c,7));self.assertEqual(set(),requested_material_ids(self.c,8))
        self.assertEqual(1,self.c.execute('SELECT count(*) FROM visa_document_audit').fetchone()[0])
        set_material_requested(self.c,7,3,False,actor_user_id=1,occurred_at='2026-12-08T12:01:00+11:00')
        self.assertEqual(set(),requested_material_ids(self.c,7))
    def test_selection_cannot_hide_required_cross_case_or_archived_items(self):
        from visa_material_visibility import set_material_requested
        for item in (4,5,999):
            with self.subTest(item=item),self.assertRaises(ValueError):set_material_requested(self.c,7,item,True,actor_user_id=1,occurred_at='2026-12-08T12:00:00+11:00')
        self.c.execute("UPDATE visa_cases SET archived_at='archived' WHERE id=7")
        with self.assertRaises(ValueError):set_material_requested(self.c,7,3,True,actor_user_id=1,occurred_at='2026-12-08T12:00:00+11:00')

class MaterialFeedbackRenderingTests(unittest.TestCase):
    def render(self, requested=(),sid='S1'):
        from visa_material_workspace_ui import render_material_workspace
        handler=Handler();handler.visa_material_requested_item_ids=lambda cid:set(requested)
        return render_material_workspace(handler,sid,{'id':7},rows(),panel_id='material-checklist',title='Checklist',description='Materials')
    def test_empty_conditional_rows_hidden_until_selected_without_hiding_required(self):
        elements=Markup(self.render()).elements
        items={a['data-material-item']:a for _,a in elements if 'data-material-item' in a}
        self.assertNotIn('hidden',items['1']);self.assertIn('hidden',items['3'])
        elements=Markup(self.render((3,))).elements
        self.assertNotIn('hidden',next(a for _,a in elements if a.get('data-material-item')=='3'))
    def test_conditional_selector_is_real_case_scoped_form_and_quick_filter(self):
        html=self.render();elements=Markup(html).elements
        filters={a['data-quick-filter']:a['data-count'] for _,a in elements if 'data-quick-filter' in a}
        self.assertEqual('1',filters['conditional']);self.assertNotIn('not_applicable',filters)
        self.assertEqual('1',filters['unfinished'])
        form=next(a for tag,a in elements if tag=='form' and 'data-conditional-selection' in a)
        self.assertEqual('/visa-management/cases/7/workspace',form['action']);self.assertEqual('post',form['method'])
        self.assertIn('name="action" value="request-material"',html);self.assertIn('name="csrf"',html)
    def test_independent_material_preview_stays_on_current_page(self):
        html=self.render(sid='');elements=Markup(html).elements
        preview=next(a for tag,a in elements if 'data-preview-open' in a)
        self.assertEqual('/visa-management/cases/7/documents/9/preview?size=large',preview['data-preview-src'])
        self.assertEqual('/visa-management/cases/7/documents/9/file?download=1',preview['data-download-url'])
        self.assertNotIn('>查看文件</a>',html)
    def test_batch_upload_uses_scoped_blue_class(self):
        self.assertIn('visa-smart-batch',self.render())
        from visa_result_workspace_ui import render_result_materials
        self.assertIn('visa-smart-batch',render_result_materials(Handler(),'S1',{'id':7},rows()))


class IndependentFileCardTests(unittest.TestCase):
    def test_full_cards_keep_case_scope_names_preview_and_edit_return_fields(self):
        from visa_material_workspace_ui import render_visa_only_material_files
        from visa_document_processing_ui import document_return_context
        files=[{'id':9,'original_name':'salary.pdf'},{'id':10,'original_name':'foreign.pdf'}]
        documents=[dict(id=9,visa_case_id=7,original_name='salary.pdf',display_name='Salary <checked>',version=1,
                        archived_at=None,effective_category='salary',created_at='2026-12-08',
                        material_item_options=[{'id':3,'label':'Salary'}],material_item_id=3),
                   dict(id=10,visa_case_id=8,original_name='foreign.pdf',version=1)]
        html=document_return_context(render_visa_only_material_files(7,'csrf',files,documents),'material_checklist','material-checklist-item-3')
        self.assertIn('Salary &lt;checked&gt;',html)
        self.assertIn('data-preview-src="/visa-management/cases/7/documents/9/preview?size=large"',html)
        self.assertIn('value="edit-document"',html);self.assertIn('value="archive-document"',html)
        self.assertIn('name="material_item_id"',html)
        self.assertIn('name="return_document_tab" value="material_checklist"',html)
        self.assertNotIn('foreign.pdf',html)

if __name__=='__main__':unittest.main()
