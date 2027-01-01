import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from staging_environment import ManagedRuntime, Staging, SOURCE, PRODUCTION_DB, PROTECTED_STORAGE, IsolationError

class StagingContract(unittest.TestCase):
    def setUp(self):
        from tests.isolation_test_support import prepare_isolation_source
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.source=prepare_isolation_source(Path(self.temp.name)/"source")
        source_patch=patch('staging_environment.SOURCE',self.source)
        source_patch.start();self.addCleanup(source_patch.stop)
        self.c=Staging.load(self.source/'STAGING_DATA/staging.json')
    @patch.object(Staging, 'nas_write_roots', new=property(lambda self: ()))
    def test_db_storage_and_descendant_collisions_without_write_authorization(self):
        for path in [PRODUCTION_DB,*PROTECTED_STORAGE,PROTECTED_STORAGE[0]/'fixture',PROTECTED_STORAGE[1]/'fixture']:
            with self.subTest(path=path),self.assertRaises(IsolationError): self.c.check(path)
    def test_outside_paths_and_traversal_rejected(self):
        for path in [self.source/'app.py',self.c.root/'../app.py',Path('relative.db')]:
            with self.subTest(path=path),self.assertRaises(IsolationError): self.c.check(path)
    def test_local_operation_targets_accepted(self):
        for path in [self.c.db,self.c.storage/'upload.txt',self.c.root/'backups/reset']:
            self.assertEqual(self.c.check(path),path)
    def test_production_config_reference_fails_closed(self):
        for root in [str(PROTECTED_STORAGE[0]),str(PROTECTED_STORAGE[1]),str(PROTECTED_STORAGE[0]/'test')]:
            with tempfile.NamedTemporaryFile(mode='w',dir=self.c.root,suffix='.json') as f:
                json.dump({'mode':'staging','root':root,'admin_port':8880,'parent_port':8881,'namespace':'aaie_staging_'},f);f.flush()
                with self.assertRaises(IsolationError): Staging.load(f.name)
    def test_no_sandbox_fails_closed(self):
        with self.assertRaises(IsolationError):self.c.assert_sandbox()
    def test_controller_rejects_unhealthy_identity(self):
        from unittest.mock import patch, MagicMock
        from tools.staging_control import health
        payload={'environment':'staging','service':'admin','port':self.c.admin_port,
                 'database_path':str(self.c.db),'storage_path':str(self.c.storage),
                 'status':'error','dependencies':{'database':'ok','nas':'ok'}}
        with patch('tools.staging_control.urllib.request.urlopen') as request:
            request.return_value.__enter__.return_value=MagicMock(read=lambda:json.dumps(payload))
            with self.assertRaises(IsolationError):health(self.c,'admin')

    def test_port_collision_and_cookie_namespace(self):
        for patch in [{'admin_port':18892},{'parent_port':18892},{'admin_port':8792},{'admin_port':8781,'parent_port':8780},{'parent_port':self.c.admin_port},{'namespace':'aaie_session'},{'mode':'test'}]:
            d=json.loads((self.source/'STAGING_DATA/staging.json').read_text());d.update(patch)
            with tempfile.NamedTemporaryFile(mode='w',dir=self.c.root,suffix='.json') as f:
                json.dump(d,f);f.flush()
                with self.assertRaises(IsolationError):Staging.load(f.name)


class TopbarEnvironmentTest(unittest.TestCase):
    def test_headline_tracks_runtime_and_both_services_must_match(self):
        from types import SimpleNamespace
        root = Path("/synthetic")
        staging = Staging(root, 26860, 26861, "test")
        production = ManagedRuntime.from_configuration(SimpleNamespace(
            mode="production", root=root, db=root/"production.db",
            admin_port=26860, parent_port=26861, namespace="test"))
        for runtime, mode, label in [(staging, "staging", "Staging"),
                                     (production, "production", "生产环境")]:
            for healthy in [True, False]:
                with self.subTest(mode=mode, healthy=healthy):
                    def response(service, port, environment):
                        return io.BytesIO(json.dumps(dict(
                            status="ok", environment=environment, service=service,
                            port=port, database_path=str(runtime.db),
                            storage_path=str(runtime.storage))).encode())
                    replies = [response("admin", 26860, mode),
                               response("parent", 26861, mode if healthy else "wrong")]
                    with patch("urllib.request.urlopen", side_effect=replies) as get:
                        status = runtime.health_snapshot()
                    self.assertEqual(get.call_count, 2)
                    self.assertEqual(status["overall_ok"], healthy)
                    self.assertEqual(status["data_mode"]["key"], mode.upper())
                    self.assertEqual(status["state"], "ok" if healthy else "warning")
                    self.assertEqual(status["headline"], label + (" 双服务正常" if healthy else " 服务未就绪"))


if __name__=='__main__':unittest.main()
