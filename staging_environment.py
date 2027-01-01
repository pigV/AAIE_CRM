"""Opt-in Staging authority. No Production imports or side effects when disabled."""
from dataclasses import dataclass
import ctypes
import json
import ipaddress
import os
from pathlib import Path
import sys

PRODUCTION = Path('/Volumes/Zhang/AAIE CodeX/CRM')
PRODUCTION_DB = PRODUCTION / 'database/aaie_crm.db'
PRODUCTION_DEPLOYMENT = Path('/Users/faqiang/Downloads/AAIE_CRM_Test_5985902_20261030')
PROTECTED_STORAGE = (Path('/Volumes/Server/Students/CRM_TEST'), Path('/Volumes/Server/Students/2026'))
NAS_READ_ROOTS = (PROTECTED_STORAGE[0], Path('/Volumes/Server/Schools/CRM_Schools'))
SCHOOL_REPORT_PDFUNITE = Path('/Users/faqiang/.cache/codex-runtimes/codex-primary-runtime/dependencies/native/poppler/poppler/bin/pdfunite')
SOURCE = Path(__file__).resolve().parent
TEST_CONTENT_EXTRACTION_PORT = 18892
INVOICE_MAIL_RUNTIME_ROLE = "invoice-mail"

class IsolationError(RuntimeError):
    pass


def canonical(path):
    p = Path(path)
    if not p.is_absolute():
        raise IsolationError('Absolute path required')
    # Reject aliases, including parent directory symlinks and hardlinks.
    for part in (p, *p.parents):
        if part.is_symlink():
            raise IsolationError('Symlink path rejected')
    if p.exists() and p.is_file() and p.stat().st_nlink != 1:
        raise IsolationError('Hardlinked file rejected')
    return p.resolve()


def contains(parent, child):
    return parent == child or parent in child.parents


@dataclass(frozen=True)
class Staging:
    root: Path
    admin_port: int
    parent_port: int
    namespace: str

    @property
    def db(self): return self.root / 'database/staging.db'
    @property
    def storage(self): return self.root / 'storage'

    @property
    def admin_lan_ip(self):
        config = self.check(self.root / 'admin-lan.json')
        if not config.exists():
            return ''
        value = json.loads(config.read_text())
        if not isinstance(value, dict) or set(value) != {'address'}:
            raise IsolationError('Invalid Admin LAN configuration')
        try:
            address = ipaddress.IPv4Address(value['address'])
        except (ValueError, TypeError) as exc:
            raise IsolationError('Invalid Admin LAN address') from exc
        if not any(address in ipaddress.IPv4Network(block) for block in ['10.0.0.0/8','172.16.0.0/12','192.168.0.0/16']):
            raise IsolationError('Admin LAN address must be a private IPv4 address')
        return str(address)

    def bind_host(self, role):
        if role not in {'admin', 'parent'}:
            raise IsolationError('Unknown Staging service')
        return '0.0.0.0' if role == 'admin' and self.admin_lan_ip else '127.0.0.1'

    @property
    def nas_read_roots(self):
        config = self.check(self.root / 'nas-readonly.json')
        if not config.exists():
            return ()
        value = json.loads(config.read_text())
        if not isinstance(value, dict) or set(value) != {'enabled'} or type(value['enabled']) is not bool:
            raise IsolationError('Invalid read-only NAS configuration')
        return NAS_READ_ROOTS if value['enabled'] else ()

    @property
    def school_library_read_roots(self):
        config = self.check(self.root / 'school-library-readonly.json')
        enabled = False
        if config.exists():
            value = json.loads(config.read_text())
            if not isinstance(value, dict) or set(value) != {'enabled'} or type(value['enabled']) is not bool:
                raise IsolationError('Invalid school-library read-only configuration')
            enabled = value['enabled']
        return (NAS_READ_ROOTS[1],) if enabled or NAS_READ_ROOTS[1] in self.nas_read_roots else ()

    @property
    def read_roots(self):
        return tuple(dict.fromkeys((*self.nas_read_roots, *self.school_library_read_roots)))

    @property
    def nas_write_roots(self):
        config = canonical(self.root / 'nas-write.json')
        if not config.exists():
            return ()
        value = json.loads(config.read_text())
        if not isinstance(value, dict) or set(value) != {'enabled'} or type(value['enabled']) is not bool:
            raise IsolationError('Invalid NAS write authorization')
        if not value['enabled']:
            return ()
        roots = self.nas_read_roots
        if not roots:
            raise IsolationError('NAS read authorization is required before write authorization')
        return roots

    def nas_read_path(self, target, root):
        if root not in self.read_roots:
            raise IsolationError('NAS read root is not authorized')
        approved = canonical(root)
        path = canonical(target)
        if not contains(approved, path):
            raise IsolationError('NAS read outside the approved root')
        return path

    @classmethod
    def load(cls, config):
        d = json.loads(canonical(config).read_text())
        if set(d) != {'mode', 'root', 'admin_port', 'parent_port', 'namespace'} or d['mode'] != 'staging':
            raise IsolationError('Invalid staging configuration')
        if any(str(p) in json.dumps(d) for p in PROTECTED_STORAGE):
            raise IsolationError('Production storage reference rejected')
        root = canonical(d['root'])
        if root != SOURCE / 'STAGING_DATA':
            raise IsolationError('Staging root must be this isolated source tree / STAGING_DATA')
        if SOURCE == PRODUCTION:
            raise IsolationError('Production checkout cannot be Staging')
        ports = [d['admin_port'], d['parent_port']]
        if any(type(p) is not int or p < 1024 or p > 65535 or p in (8780,8781,8790,8792,TEST_CONTENT_EXTRACTION_PORT) for p in ports) or ports[0] == ports[1]:
            raise IsolationError('Invalid or colliding ports')
        if d['namespace'] != 'aaie_staging_':
            raise IsolationError('Dedicated cookie namespace required')
        result = cls(root, *ports, d['namespace'])
        result.check(result.db)
        result.check(result.storage)
        return result

    def check(self, target):
        p = canonical(target)
        if contains(self.root, p):
            return p
        for root in self.nas_write_roots:
            if contains(canonical(root), p):
                return p
        for protected in (*PROTECTED_STORAGE, PRODUCTION / 'database'):
            if contains(protected, p) or contains(p, protected):
                raise IsolationError('Production path collision')
        if not contains(self.root, p):
            raise IsolationError('Write outside Staging data root')
        return p

    def check_database(self, target):
        p = canonical(target)
        if not contains(self.root, p):
            raise IsolationError('Databases must remain inside local Staging data')
        return self.check(p)

    def health_snapshot(self):
        import urllib.request
        mode = getattr(self, 'mode', 'staging')
        label = '生产环境' if mode == 'production' else 'Staging'
        healthy = True
        for role, port in [('admin', self.admin_port), ('parent', self.parent_port)]:
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=2) as response:
                    data = json.load(response)
                healthy = healthy and all(data.get(k) == v for k, v in {
                    'status': 'ok', 'environment': mode, 'service': role,
                    'port': port, 'database_path': str(self.db),
                    'storage_path': str(self.storage)}.items())
            except (OSError, ValueError):
                healthy = False
        return {'headline': f'{label} 双服务正常' if healthy else f'{label} 服务未就绪',
                'overall_ok': healthy, 'core_ok': healthy, 'services_ok': healthy,
                'monitor_ok': False, 'external_link_ok': False,
                'data_mode': {'key': mode.upper()},
                'state': 'ok' if healthy else 'warning', 'symbol': 'OK' if healthy else '!'}

    def assert_sandbox(self):
        # Independently verify kernel enforcement; an environment flag is not proof.
        lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
        lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        lib.sandbox_check.restype = ctypes.c_int
        writable = self.nas_write_roots
        for p in [p for p in [PRODUCTION_DB, PRODUCTION_DEPLOYMENT / 'STAGING_DATA/database/staging.db', *PROTECTED_STORAGE, *NAS_READ_ROOTS, SOURCE / 'app.py'] if p not in writable]:
            if lib.sandbox_check(os.getpid(), b'file-write-data', 1, str(p).encode()) != 1:
                raise IsolationError('Required OS write sandbox missing')
        for p in writable:
            if lib.sandbox_check(os.getpid(), b'file-write-data', 1, str(p).encode()) != 0:
                raise IsolationError('Authorized NAS write access is unavailable')
        for p in self.read_roots:
            if lib.sandbox_check(os.getpid(), b'file-read-data', 1, str(p).encode()) != 0:
                raise IsolationError('Authorized read-only NAS access is unavailable')

    def _audit_path(self, path, dir_fd=None, *, unlink=False):
        """Resolve descriptor-relative audit paths without confusing them with cwd."""
        import fcntl
        import stat
        def descriptor_path(fd, directory=False):
            try:
                if directory and not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise IsolationError('Audit dir_fd is not a directory')
                # Darwin F_GETPATH; an invalid/unsupported descriptor fails closed.
                return Path(os.fsdecode(fcntl.fcntl(fd, 50, bytes(1024)).split(b'\0', 1)[0]))
            except (OSError, ValueError, TypeError) as exc:
                raise IsolationError('Cannot resolve audit descriptor') from exc
        if isinstance(path, int):
            target = descriptor_path(path)
        else:
            target = Path(os.fsdecode(path))
            if not target.is_absolute():
                parent = descriptor_path(dir_fd, True) if dir_fd not in (None, -1) else Path.cwd()
                target = parent / target
        if unlink:
            # Atomic secure publication briefly has two links. Unlink removes only
            # this checked directory entry; it does not write the linked inode.
            parent = self.check(target.parent)
            if target.is_symlink():
                raise IsolationError('Symlink path rejected')
            return parent / target.name
        return self.check(target)

    def install_audit(self):
        # Relative open audit events omit dir_fd. Only the kernel can resolve
        # these accurately; require its write confinement before installing.
        self.assert_sandbox()
        def hook(event, args):
            if event == 'sqlite3.connect':
                value = args[0]
                if isinstance(value, str) and value.startswith('file:'):
                    from urllib.parse import urlparse, unquote
                    value = unquote(urlparse(value).path)
                if value != ':memory:': self.check_database(value)
            elif event == 'open':
                path, mode, flags = args
                if isinstance(path, (str, bytes, os.PathLike)) and ((flags or 0) & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND)):
                    text = os.fsdecode(path)
                    if text != '/dev/null' and os.path.isabs(text):
                        self.check(text)
                    elif not os.path.isabs(text) and not (flags & os.O_NOFOLLOW):
                        raise IsolationError('Relative write requires no-follow open')
                    # Descriptor-relative no-follow open remains kernel-confined.
                    # Secure writer additionally verifies fd identity/mode/link count
                    # before writing any bytes.
            elif event in ('os.remove', 'os.rmdir'):
                self._audit_path(args[0], args[1], unlink=event == 'os.remove')
            elif event in ('os.mkdir', 'os.chmod'):
                self._audit_path(args[0], args[2])
            elif event == 'os.utime':
                self._audit_path(args[0], args[3])
            elif event == 'os.truncate':
                self._audit_path(args[0])
            elif event in ('os.rename', 'os.link'):
                self._audit_path(args[0], args[2])
                self._audit_path(args[1], args[3])
            elif event == 'os.symlink':
                raise IsolationError('Symlink creation rejected')
        sys.addaudithook(hook)


@dataclass(frozen=True)
class ManagedRuntime(Staging):
    """Explicit external data root; legacy Staging.load remains source-local."""
    runtime_configuration: object

    @classmethod
    def from_configuration(cls, config):
        return cls(config.root, config.admin_port, config.parent_port,
                   config.namespace, config)

    @property
    def db(self): return self.runtime_configuration.db

    @property
    def mode(self): return self.runtime_configuration.mode

    def check(self, target):
        invoice_root = os.environ.get("AAIE_INVOICE_PDF_ROOT")
        if invoice_root:
            path=canonical(target)
            if path.is_relative_to(invoice_root):
                from tools.runtime_invoice_mail_config import invoice_pdf_environment
                if invoice_pdf_environment(self.runtime_configuration).get("AAIE_INVOICE_PDF_ROOT")!=invoice_root:
                    raise IsolationError("Invoice PDF storage authority changed")
                return path
        approved = os.environ.get("REVENUE_SECURE_STORAGE_ROOT")
        if self.mode=="production" and approved:
            from tools.runtime_invoice_mail_config import load_mail_config
            mail=load_mail_config(self.runtime_configuration)
            if mail and str(mail.pdf_root)==approved:
                path=canonical(target)
                if path.is_relative_to(mail.pdf_root):
                    return path
        return super().check(target)

    def assert_sandbox(self):
        super().assert_sandbox()
        lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
        lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        lib.sandbox_check.restype = ctypes.c_int
        # No managed process may modify code. Staging cannot access production.
        targets = [self.runtime_configuration.source_root / 'app.py']
        if self.mode == 'staging':
            targets.append(self.runtime_configuration.source_root.parent /
                           'runtime/production/database/staging.db')
        for target in targets:
            if lib.sandbox_check(os.getpid(), b'file-write-data', 1, str(target).encode()) != 1:
                raise IsolationError('Managed runtime OS confinement missing')


class InvoiceMailRuntime(ManagedRuntime):
    """Validate the narrower sandbox used by the independent mail worker."""

    @property
    def nas_read_roots(self): return ()

    @property
    def school_library_read_roots(self): return ()

    @property
    def nas_write_roots(self): return ()

    def assert_sandbox(self):
        super().assert_sandbox()
        lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
        lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        lib.sandbox_check.restype = ctypes.c_int
        for path in set((*PROTECTED_STORAGE, *NAS_READ_ROOTS)):
            if lib.sandbox_check(os.getpid(), b'file-read-data', 1, str(path).encode()) != 1:
                raise IsolationError('Invoice mail NAS read must be denied')
        restricted = [self.root / 'config', self.root / 'storage']
        pdf_root = os.environ.get("AAIE_INVOICE_PDF_ROOT") or os.environ.get("REVENUE_SECURE_STORAGE_ROOT")
        if pdf_root:
            restricted.append(Path(pdf_root))
        for path in restricted:
            if lib.sandbox_check(os.getpid(), b'file-write-data', 1, str(path).encode()) != 1:
                raise IsolationError('Invoice mail write sandbox is too broad')
        if lib.sandbox_check(os.getpid(), b'file-read-data', 1, str(self.db).encode()) != 0:
            raise IsolationError('Invoice mail database read access is unavailable')


ACTIVE = None
if os.environ.get('AAIE_CRM_RUNTIME_CONFIG'):
    from runtime_configuration import RuntimeConfiguration
    config = RuntimeConfiguration.load(os.environ['AAIE_CRM_RUNTIME_CONFIG'], source_root=SOURCE)
    if os.environ.get('AAIE_STAGING_CONFIG') or os.environ.get('AAIE_CRM_ENV') != config.mode:
        raise IsolationError('Conflicting runtime environment')
    role = os.environ.get("AAIE_MANAGED_RUNTIME_ROLE")
    if role not in (None, INVOICE_MAIL_RUNTIME_ROLE):
        raise IsolationError("Unknown managed runtime role")
    runtime = InvoiceMailRuntime if role == INVOICE_MAIL_RUNTIME_ROLE else ManagedRuntime
    ACTIVE = runtime.from_configuration(config)
    ACTIVE.assert_sandbox()
    config.require_ready()
    ACTIVE.install_audit()
    from wechat_runtime import install_runtime_wechat_network_guard
    install_runtime_wechat_network_guard(config)
elif os.environ.get('AAIE_CRM_ENV') == 'staging':
    ACTIVE = Staging.load(os.environ.get('AAIE_STAGING_CONFIG', ''))
    ACTIVE.assert_sandbox()
    ACTIVE.install_audit()
