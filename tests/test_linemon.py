"""Tests for linemon. Run from the repository root: python3 -m unittest discover tests"""
import csv
import datetime as dt
import hashlib
import importlib.util
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, 'tests', 'fixtures')
sys.path.insert(0, ROOT)

import analyze  # noqa: E402
import linemon  # noqa: E402


def load_router_module():
    spec = importlib.util.spec_from_file_location('zte_livebox', os.path.join(ROOT, 'routers', 'zte_livebox.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as f:
        return f.read()


class PingParsing(unittest.TestCase):
    """iputils ping output, as on Raspberry Pi OS."""

    def check(self, output, expected, ttl=None):
        original = linemon.sh
        linemon.sh = lambda cmd, timeout=5: output
        try:
            self.assertEqual(linemon.ping('1.1.1.1', 'eth0', ttl=ttl), expected)
        finally:
            linemon.sh = original

    def test_echo_reply(self):
        self.check('PING 1.1.1.1 (1.1.1.1) from 192.168.1.50 eth0: 56(84) bytes of data.\n'
                   '64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=4.12 ms\n', (True, 4.12, '1.1.1.1'))

    def test_ttl_exceeded_counts_only_for_hop_probes(self):
        out = 'PING 1.1.1.1 (1.1.1.1) from 192.168.1.50 eth0: 56(84) bytes of data.\n' \
              'From 10.0.0.1 icmp_seq=1 Time to live exceeded\n'
        self.check(out, (True, None, '10.0.0.1'), ttl=4)
        self.check(out, (False, None, None))

    def test_no_reply(self):
        self.check('1 packets transmitted, 0 received, 100% packet loss\n', (False, None, None))


class LiveboxParsing(unittest.TestCase):
    def setUp(self):
        self.mod = load_router_module()

    def summary(self, led, wan):
        return self.mod.summarise(self.mod.parse_xml(fixture(led)), self.mod.parse_xml(fixture(wan)))

    def test_healthy(self):
        s = self.summary('led_ok.xml', 'wan_ok.xml')
        self.assertTrue(s['ok'])
        self.assertEqual(s['summary'], 'fibre O5 operational · no LOS · internet up')
        self.assertEqual(s['uptime_s'], 1060)
        self.assertEqual(s['details']['vlan'], '20')

    def test_fibre_up_but_no_ip(self):
        s = self.summary('led_no_ip.xml', 'wan_no_ip.xml')
        self.assertFalse(s['ok'])
        self.assertEqual(s['summary'], 'fibre O5 operational · no LOS · no IP (ERROR_NO_ANSWER)')
        self.assertIsNone(s['uptime_s'])

    def test_loss_of_signal(self):
        s = self.summary('led_los.xml', 'wan_no_ip.xml')
        self.assertFalse(s['ok'])
        self.assertTrue(s['summary'].startswith('fibre O1 initial · NO SIGNAL (LOS)'))

    def test_optical_power_from_the_fibra_page(self):
        s = self.mod.summarise(self.mod.parse_xml(fixture('led_ok.xml')), self.mod.parse_xml(fixture('wan_ok.xml')),
                               self.mod.parse_xml(fixture('pon_ok.xml')))
        self.assertEqual(s['summary'], 'fibre O5 operational · no LOS · Rx -20 dBm · internet up')
        self.assertEqual({k: s['details'][k] for k in ('rx_power_dbm', 'tx_power_dbm', 'onu_temp_c', 'onu_voltage_v',
                                                        'onu_bias_ma')},
                         {'rx_power_dbm': -20.123, 'tx_power_dbm': 2.1, 'onu_temp_c': 45.5,
                          'onu_voltage_v': 3.3, 'onu_bias_ma': 10.5})

    def test_unreadable_optical_values_are_left_out(self):
        pon = {'OBJ_PON_OPTICALPARA_ID': [{'RxPower': '', 'TxPower': 'n/a', 'Temp': '40'}]}
        s = self.mod.summarise(self.mod.parse_xml(fixture('led_ok.xml')), self.mod.parse_xml(fixture('wan_ok.xml')), pon)
        self.assertEqual(s['summary'], 'fibre O5 operational · no LOS · internet up')
        self.assertNotIn('rx_power_dbm', s['details'])
        self.assertEqual(s['details']['onu_temp_c'], 40.0)

    def test_led_objects_renamed_by_firmware_update(self):
        s = self.summary('led_ok_fw2026.xml', 'wan_ok.xml')
        self.assertTrue(s['ok'])
        self.assertEqual(s['summary'], 'fibre O5 operational · no LOS · internet up')

    def test_missing_loss_of_signal_object_fails_instead_of_guessing(self):
        led = self.mod.parse_xml(fixture('led_ok.xml'))
        del led['OBJ_LOS_INFO_ID']
        with self.assertRaises(KeyError):
            self.mod.summarise(led, self.mod.parse_xml(fixture('wan_ok.xml')))

    def test_router_error_response(self):
        with self.assertRaises(ValueError):
            self.mod.parse_xml('<ajax_response_xml_root><IF_ERRORSTR>SessionTimeout</IF_ERRORSTR></ajax_response_xml_root>')


class FakeLivebox(BaseHTTPRequestHandler):
    """Implements the router's login protocol as its own login page does."""
    password = 'correct horse'
    login_token = '24857193'
    logins = []
    logouts = []
    page = None
    token_counter = 0
    current_token = None
    delay = {}  # _tag (or 'home') -> seconds to wait before answering, like the router while it resyncs
    locking_time = 0  # seconds the router says it has locked the login for, after a wrong password
    broken = set()  # _tags whose data the router won't serve (it answers SessionTimeout)

    def log_message(self, *args):
        pass

    def reply(self, body, ctype='text/xml', cookie=None):
        data = body.encode()
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def logged_in(self):
        return 'SID=good' in self.headers.get('Cookie', '')

    def page_token(self):
        """Like the real router, every page carries a new session token; only the latest is valid."""
        FakeLivebox.token_counter += 1
        FakeLivebox.current_token = f'T{FakeLivebox.token_counter}'
        escaped = ''.join(f'\\x{ord(c):02x}' for c in FakeLivebox.current_token)
        return f'<script>var _sessionTmpToken = "{escaped}";</script>'

    def session_timeout(self):
        self.reply('<ajax_response_xml_root><IF_ERRORSTR>SessionTimeout</IF_ERRORSTR></ajax_response_xml_root>')

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        tag = q.get('_tag', [''])[0]
        time.sleep(FakeLivebox.delay.get(tag or 'home', 0))
        if not q:
            if self.logged_in():
                FakeLivebox.page = 'home'
                self.reply(self.page_token(), 'text/html')
            else:
                self.reply('<script>var _sessionTmpToken = "";</script>', 'text/html', cookie='SID=new; path=/')
        elif tag == 'login_entry':
            self.reply(json.dumps({'sess_token': 'S1', 'lockingTime': 0}), 'application/json')
        elif tag == 'login_token':
            self.reply(f'<ajax_response_xml_root>{self.login_token}</ajax_response_xml_root>')
        elif not self.logged_in():
            self.session_timeout()
        elif q.get('_type') == ['menuView']:
            FakeLivebox.page = tag
            self.reply(self.page_token(), 'text/html')
        # Like the real router, a page's data is only served while the session is on that page.
        elif tag in FakeLivebox.broken:
            self.session_timeout()
        elif tag == 'osp_led_status_orange_lua.lua':
            self.reply(fixture('led_ok.xml')) if FakeLivebox.page == 'vmenu-ledstatus' else self.session_timeout()
        elif tag == 'wan_internetstatus_lua.lua':
            self.reply(fixture('wan_ok.xml')) if FakeLivebox.page == 'home' else self.session_timeout()
        elif tag == 'osp_poninfo_status_lua.lua':
            self.reply(fixture('pon_ok.xml')) if FakeLivebox.page == 'ospPoninfolStatus' else self.session_timeout()
        else:
            self.session_timeout()

    def do_POST(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        form = urllib.parse.parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
        tag = q['_tag'][0]
        if tag == 'login_entry':
            expected = hashlib.sha256((self.password + self.login_token).encode()).hexdigest()
            ok = (form.get('Password') == [expected] and form.get('Username') == ['admin']
                  and form.get('action') == ['login'] and form.get('_sessionTOKEN') == ['S1'])
            FakeLivebox.logins.append(ok)
            # Like the real router, the reply carries a session token, also when the login fails.
            self.reply(json.dumps({'sess_token': 'SECRET-SESSION-TOKEN', 'login_need_refresh': ok,
                                   'loginErrMsg': '' if ok else 'wrong password',
                                   'lockingTime': 0 if ok else FakeLivebox.locking_time}),
                       'application/json', cookie='SID=good; path=/' if ok else None)
        elif tag == 'logout_entry':
            ok = form.get('_sessionTOKEN') == [FakeLivebox.current_token]
            FakeLivebox.logouts.append(ok)
            self.reply(json.dumps({'need_refresh': ok}), 'application/json')


class LiveboxCapture(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), FakeLivebox)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.mkdtemp()
        FakeLivebox.logins, FakeLivebox.logouts, FakeLivebox.delay = [], [], {}
        FakeLivebox.locking_time, FakeLivebox.broken = 0, set()

    def tearDown(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        shutil.rmtree(self.tmp)

    def capture(self, password, reason='outage-start', mode=0o600, **settings):
        conf = os.path.join(self.tmp, 'router.conf')
        if os.path.exists(conf):
            os.chmod(conf, 0o600)  # a previous call may have made it read-only
        with open(conf, 'w') as f:
            f.write(f'[router]\nhost = 127.0.0.1:{self.server.server_port}\nusername = admin\npassword = {password}\n')
        os.chmod(conf, mode)  # as the README says
        capture_dir = os.path.join(self.tmp, 'capture')
        os.makedirs(capture_dir, exist_ok=True)
        os.environ.update(LINEMON_ROUTER_CONF=conf, LINEMON_DATA=self.tmp,
                          LINEMON_CAPTURE_DIR=capture_dir, LINEMON_REASON=reason)
        module = load_router_module()
        for name, value in settings.items():  # e.g. REQUEST_TIMEOUT_S, scaled down so the tests stay quick
            setattr(module, name, value)
        return module.capture(), capture_dir

    def test_a_slow_router_is_waited_for(self):
        """An answer slower than the old 8 s limit (here scaled: 0.6 s against a 1 s limit) still counts (#61)."""
        import contextlib
        import io
        FakeLivebox.delay = {'login_token': 0.6}
        with contextlib.redirect_stderr(io.StringIO()):
            result, _ = self.capture('correct horse', REQUEST_TIMEOUT_S=1.0, BUDGET_S=5)
        self.assertTrue(result['ok'], result)
        module = load_router_module()
        self.assertGreater(module.REQUEST_TIMEOUT_S, 8)                       # what failed most captures
        hook_timeout = next(o[4] for o in linemon.OPTIONS if o[:2] == ('hook', 'timeout'))
        self.assertLess(module.BUDGET_S, hook_timeout)                         # it ends before linemon kills it

    def test_a_request_with_no_answer_is_logged_and_reported(self):
        import contextlib
        import io
        FakeLivebox.delay = {'login_token': 1.0}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result, _ = self.capture('correct horse', REQUEST_TIMEOUT_S=0.3, BUDGET_S=5)
        self.assertIn('router not reachable', result['error'])
        self.assertIn('_tag=login_token failed after 0.3 s', err.getvalue())  # for the journal
        self.assertNotIn('correct horse', err.getvalue())

    def test_the_whole_capture_stays_within_its_budget(self):
        """Every page slow: it gives up by itself, before linemon would kill it, and says why."""
        import contextlib
        import io
        FakeLivebox.delay = {tag: 0.4 for tag in ('home', 'login_entry', 'login_token', 'vmenu-ledstatus',
                                                  'wan_internetstatus_lua.lua', 'osp_led_status_orange_lua.lua')}
        started = time.monotonic()
        with contextlib.redirect_stderr(io.StringIO()):
            result, _ = self.capture('correct horse', REQUEST_TIMEOUT_S=1.0, BUDGET_S=1.5)
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertIn('error', result)
        self.assertNotIn('Traceback', result['error'])

    def test_login_read_logout(self):
        result, capture_dir = self.capture('correct horse')
        self.assertEqual(FakeLivebox.logins, [True])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['uptime_s'], 1060)
        self.assertEqual(FakeLivebox.logouts, [True])  # logged out with the latest session token
        self.assertEqual(sorted(os.listdir(capture_dir)), ['led_status.xml', 'pon_status.xml', 'wan_status.xml'])
        self.assertEqual(result['details']['rx_power_dbm'], -20.123)

    def test_a_missing_fibra_page_still_gives_the_status(self):
        """The optical page is extra: if the router won't serve it, the capture keeps the rest."""
        import contextlib
        import io
        FakeLivebox.broken = {'osp_poninfo_status_lua.lua'}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            result, _ = self.capture('correct horse')
        self.assertTrue(result['ok'], result)
        self.assertNotIn('rx_power_dbm', result['details'])
        self.assertIn('optical power not read', err.getvalue())

    def test_a_slow_fibra_page_still_gives_the_status(self):
        import contextlib
        import io
        FakeLivebox.delay = {'osp_poninfo_status_lua.lua': 1.0}
        with contextlib.redirect_stderr(io.StringIO()):
            result, _ = self.capture('correct horse', REQUEST_TIMEOUT_S=0.3, BUDGET_S=5)
        self.assertTrue(result['ok'], result)
        self.assertNotIn('rx_power_dbm', result['details'])

    def test_periodic_capture_keeps_no_raw_files(self):
        _, capture_dir = self.capture('correct horse', reason='periodic')
        self.assertEqual(os.listdir(capture_dir), [])

    def test_wrong_password_backs_off(self):
        result, _ = self.capture('wrong')
        self.assertIn('login rejected', result['error'])
        # the router's reply (with its session token) must not reach anything the web page shows (issue #3)
        self.assertNotIn('SECRET', result['error'])
        with open(os.path.join(self.tmp, 'router-login-failed')) as f:
            self.assertNotIn('SECRET', f.read())
        result, _ = self.capture('correct horse')
        self.assertIn('not retrying until', result['error'])
        self.assertEqual(FakeLivebox.logins, [False])  # no second attempt

    def test_warns_when_the_password_file_is_readable_by_others(self):
        import contextlib
        import io
        for mode, warns in ((0o600, False), (0o400, False), (0o640, True), (0o644, True)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                result, _ = self.capture('correct horse', mode=mode)
            self.assertTrue(result['ok'], result)  # a warning, not a refusal: existing setups keep working
            self.assertEqual('is readable by other users' in err.getvalue(), warns, oct(mode))
            self.assertNotIn('correct horse', err.getvalue())
            self.assertNotIn('chmod', json.dumps(result))  # nothing about it reaches captures.jsonl or the page
            if warns:
                self.assertIn(f'(mode {mode:03o})', err.getvalue())

    def test_router_unreachable(self):
        self.server.shutdown()
        self.server.server_close()
        result, _ = self.capture('correct horse')
        self.assertIn('not reachable', result['error'])
        self.server = None  # already stopped

    def failed_capture(self, password='correct horse', **settings):
        """A capture's error and stderr, checking the result holds nothing the page mustn't show (#75)."""
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result, _ = self.capture(password, **settings)
        self.assertEqual(list(result), ['error'], result)
        for leak in (self.tmp, 'router.conf', 'Errno', 'urlopen', 'Error', 'SessionTimeout', 'timed out', '<', '/'):
            self.assertNotIn(leak, result['error'])
        self.assertNotIn('correct horse', err.getvalue())
        self.assertNotIn('SECRET', err.getvalue())
        return result['error'], err.getvalue()

    def test_failed_captures_give_fixed_messages(self):
        """Each failure gives a short fixed message; the detail goes to stderr, i.e. the journal (#75)."""
        cases = []
        FakeLivebox.broken = {'osp_led_status_orange_lua.lua'}
        cases.append((self.failed_capture(), 'unexpected response', 'SessionTimeout'))
        FakeLivebox.broken = set()
        FakeLivebox.delay = {'wan_internetstatus_lua.lua': 1.0}
        cases.append((self.failed_capture(REQUEST_TIMEOUT_S=0.3, BUDGET_S=5), 'reading status failed', 'timed out'))
        FakeLivebox.delay = {}
        cases.append((self.failed_capture('wrong'), 'login rejected', 'wrong username or password'))
        cases.append((self.failed_capture(), 'login failed recently; not retrying until ', 'router.conf'))
        os.remove(os.path.join(self.tmp, 'router-login-failed'))
        FakeLivebox.locking_time = 60
        cases.append((self.failed_capture('wrong'), 'login rejected; the router has locked the login', 'for 60 s'))
        os.remove(os.path.join(self.tmp, 'router-login-failed'))
        self.server.shutdown()
        self.server.server_close()
        cases.append((self.failed_capture(), 'router not reachable', 'Connection refused'))
        self.server = None  # already stopped
        for (error, journal), message, detail in cases:
            if message.endswith(' '):
                self.assertRegex(error, '^' + message + r'\d\d:\d\d$')
            else:
                self.assertEqual(error, message)
            self.assertIn(detail, journal)

    def test_missing_settings_give_a_fixed_message(self):
        import contextlib
        import io
        os.environ.update(LINEMON_ROUTER_CONF=os.path.join(self.tmp, 'missing.conf'), LINEMON_DATA=self.tmp)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = load_router_module().capture()
        self.assertEqual(result, {'error': 'no router settings'})
        self.assertIn('missing.conf', err.getvalue())


class RouterTemplate(unittest.TestCase):
    """routers/template.py has all but the router-specific part (spike #16): the Livebox script
    redone from it works, backs off after a rejected login, and an unfinished copy fails safely."""

    setUp, tearDown = LiveboxCapture.setUp, LiveboxCapture.tearDown  # the same fake Livebox

    def run_template(self, password, read_status=None):
        import contextlib
        import io
        conf = os.path.join(self.tmp, 'router.conf')
        with open(conf, 'w') as f:
            f.write(f'[router]\nhost = 127.0.0.1:{self.server.server_port}\nusername = admin\npassword = {password}\n')
        spec = importlib.util.spec_from_file_location('template', os.path.join(ROOT, 'routers', 'template.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.CONFIG, module.DATA_DIR = conf, self.tmp
        if read_status:
            module.read_status = lambda host, user, pw: read_status(module, host, user, pw)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = module.capture()
        return result, err.getvalue()

    @staticmethod
    def livebox(module, host, username, password):
        """read_status() as someone would write it from the guide, using the Livebox's protocol."""
        zte = load_router_module()
        router = zte.Router(host, username, password)
        try:
            router.login()
        except zte.LoginError as e:
            raise module.LoginError(str(e))
        try:
            led, wan, pon = router.read()
        finally:
            router.logout()
        return zte.summarise(zte.parse_xml(led), zte.parse_xml(wan), zte.parse_xml(pon))

    def test_the_livebox_redone_from_the_template(self):
        result, _ = self.run_template('correct horse', self.livebox)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['uptime_s'], 1060)
        self.assertEqual(FakeLivebox.logouts, [True])

    def test_a_rejected_login_backs_off(self):
        result, journal = self.run_template('s3cret-not-it', self.livebox)
        self.assertEqual(result, {'error': 'login rejected'})
        result, _ = self.run_template('s3cret-not-it', self.livebox)
        self.assertIn('not retrying until', result['error'])
        self.assertEqual(FakeLivebox.logins, [False])                       # one attempt, no second
        self.assertNotIn('s3cret-not-it', journal)                           # the password never reaches the journal

    def test_an_unfinished_copy_fails_safely(self):
        result, journal = self.run_template('correct horse')
        self.assertEqual(result, {'error': 'capture script not finished'})
        self.assertIn('read_status() has not been written', journal)


class HookLoop(unittest.TestCase):
    """The monitor runs the hook at outage start, during, at the end and periodically."""

    def test_reasons(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        hook = os.path.join(tmp, 'hook.py')
        with open(hook, 'w') as f:
            f.write('import json, os\n'
                    'open(os.path.join(os.environ["LINEMON_CAPTURE_DIR"], "raw.txt"), "w").write("x")\n'
                    'print(json.dumps({"ok": False, "summary": os.environ["LINEMON_REASON"], "uptime_s": 10}))\n')
        args = types.SimpleNamespace(iface='eth0', data=tmp, interval=1, threshold=3,
                                     hook=f'{sys.executable} {hook}', hook_during=2, hook_interval=3, hook_timeout=10)
        original_gateway = linemon.default_gateway
        linemon.default_gateway = lambda iface: '192.168.1.1'
        try:
            mon = linemon.Monitor(args)
        finally:
            linemon.default_gateway = original_gateway
        self.addCleanup(mon.minute_f.close)
        self.addCleanup(mon.events_f.close)
        thread = threading.Thread(target=mon.hook_loop, daemon=True)
        thread.start()
        time.sleep(3.5)                                       # line up: one periodic capture
        mon.down.update({h: True for h in linemon.INTERNET_HOSTS})
        time.sleep(3.5)                                       # outage: start, then ongoing
        mon.down.update({h: False for h in linemon.INTERNET_HOSTS})
        time.sleep(1.5)                                       # recovery: end
        mon.stop.set()
        thread.join()
        captures = analyze.load_captures(tmp)
        reasons = [c['reason'] for c in captures]
        self.assertEqual(reasons[:4], ['periodic', 'outage-start', 'outage-ongoing', 'outage-end'], reasons)
        self.assertEqual(captures[1]['summary'], 'outage-start')
        self.assertTrue(os.path.exists(os.path.join(tmp, captures[1]['files'], 'raw.txt')))


class SafeErrors(unittest.TestCase):
    """Nothing from a hook's stderr or an exception reaches the unauthenticated page (issue #3)."""

    def test_hook_stderr_stays_out_of_captures(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        hook = os.path.join(tmp, 'hook.py')
        with open(hook, 'w') as f:
            f.write('import sys\nprint("password=SECRET-PASSWORD", file=sys.stderr)\nsys.exit(1)\n')
        args = types.SimpleNamespace(iface='eth0', data=tmp, interval=1, threshold=3,
                                     hook=f'{sys.executable} {hook}', hook_during=30, hook_interval=0, hook_timeout=10)
        original = linemon.default_gateway
        linemon.default_gateway = lambda iface: '192.168.1.1'
        try:
            mon = linemon.Monitor(args)
        finally:
            linemon.default_gateway = original
        self.addCleanup(mon.minute_f.close)
        self.addCleanup(mon.events_f.close)
        import contextlib
        import io
        journal = io.StringIO()
        with contextlib.redirect_stderr(journal):
            mon.run_hook('outage-start')
        with open(os.path.join(tmp, 'captures.jsonl')) as f:
            stored = f.read()
        self.assertIn('gave no result', stored)
        self.assertNotIn('SECRET', stored)
        self.assertIn('SECRET', journal.getvalue())  # but the owner can still see it in the journal

    def run_hook(self, script):
        """Run a hook made of `script`; returns the line stored in captures.jsonl and the journal."""
        import contextlib
        import io
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        hook = os.path.join(tmp, 'hook.py')
        with open(hook, 'w') as f:
            f.write(script)
        args = types.SimpleNamespace(iface='eth0', data=tmp, interval=1, threshold=3,
                                     hook=f'{sys.executable} {hook}', hook_during=30, hook_interval=0, hook_timeout=10)
        original = linemon.default_gateway
        linemon.default_gateway = lambda iface: '192.168.1.1'
        try:
            mon = linemon.Monitor(args)
        finally:
            linemon.default_gateway = original
        self.addCleanup(mon.minute_f.close)
        self.addCleanup(mon.events_f.close)
        journal = io.StringIO()
        with contextlib.redirect_stderr(journal):
            mon.run_hook('outage-start')
        with open(os.path.join(tmp, 'captures.jsonl')) as f:
            return json.loads(f.read()), journal.getvalue()

    def test_hook_output_that_is_not_an_object_is_not_echoed(self):
        stored, journal = self.run_hook('print(\'["/etc/linemon/router.conf", "SECRET"]\')\n')
        self.assertIn('something other than a JSON object', stored['error'])
        self.assertNotIn('SECRET', json.dumps(stored))
        self.assertNotIn('/etc/linemon', json.dumps(stored))
        self.assertIn('SECRET', journal)

    def test_a_hook_that_breaks_the_contract_is_cut_back_where_it_is_shown(self):
        """A third-party hook's error with exception text or a path is not shown as given (#75). It stays in
        captures.jsonl for the owner, but the page and the CSV read it through analyze.load_captures."""
        cases = {
            'router not reachable: <urlopen error [Errno 101] Network is unreachable>': 'router not reachable',
            'login failed recently; not retrying until 14:30. Check the password in /etc/x.conf':
                'login failed recently; not retrying until 14:30',
            'no [router] section in /etc/linemon/router.conf': analyze.CAPTURE_FAILED,
            'Traceback (most recent call last):\n  File "/opt/hook.py"': analyze.CAPTURE_FAILED,
            'x' * 300: analyze.CAPTURE_FAILED,
            'router not reachable': 'router not reachable',
        }
        for given, shown in cases.items():
            stored, _ = self.run_hook(f'import json\nprint(json.dumps({{"error": {given!r}}}))\n')
            self.assertEqual(analyze._parse_captures(json.dumps(stored))[0]['error'], shown, given)
        stored, _ = self.run_hook('import json\nprint(json.dumps({"error": {"path": "/etc/x"}}))\n')
        self.assertEqual(analyze._parse_captures(json.dumps(stored))[0]['error'], analyze.CAPTURE_FAILED)
        stored, _ = self.run_hook('import json\nprint(json.dumps({"ok": True, "summary": "fibre O5 operational '
                                  '\\u00b7 internet up", "uptime_s": 5, "time": "2000-01-01T00:00:00+00:00"}))\n')
        self.assertNotEqual(stored['time'], '2000-01-01T00:00:00+00:00')  # linemon's own time wins
        shown = analyze._parse_captures(json.dumps(stored))[0]
        self.assertEqual(shown['summary'], 'fibre O5 operational \u00b7 internet up')  # kept as is
        stored, _ = self.run_hook('import json\nprint(json.dumps({"ok": False, "summary": ["x"]}))\n')
        self.assertIsNone(analyze._parse_captures(json.dumps(stored))[0].get('summary'))

    def test_old_leaky_captures_are_not_shown(self):
        """Lines written before #75 with exception text or a path stay out of the page and the CSV."""
        import web
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        t0 = dt.datetime.now().astimezone().replace(microsecond=0) - dt.timedelta(minutes=10)
        with open(os.path.join(tmp, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\n')
            f.write(f'{t0.isoformat()},monitor,start,,\n')
            for secs, event in ((60, 'down'), (120, 'up')):
                for h in analyze.INTERNET_HOSTS:
                    f.write(f'{(t0 + dt.timedelta(seconds=secs)).isoformat()},{h},{event},,\n')
        with open(os.path.join(tmp, 'minute.csv'), 'w') as f:
            f.write('minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n')
            for m in range(11):
                f.write(f'{(t0 + dt.timedelta(minutes=m)).isoformat()},1.1.1.1,60,0,1.0,2.0\n')
        leaky = [
            (63, 'outage-start', 'router not reachable: <urlopen error [Errno 101] Network is unreachable>'),
            (93, 'outage-ongoing', 'reading status failed: timed out'),
            (100, 'outage-ongoing', 'no [router] section in /etc/linemon/router.conf'),
            (110, 'outage-ongoing', 'login failed recently; not retrying until 14:30. Check the password in '
                                    '/etc/linemon/router.conf'),
            (300, 'periodic', 'expected a JSON object, got: ["/etc/linemon/router.conf"]'),
        ]
        with open(os.path.join(tmp, 'captures.jsonl'), 'w') as f:
            for secs, reason, error in leaky:
                f.write(json.dumps({'time': (t0 + dt.timedelta(seconds=secs)).isoformat(), 'reason': reason,
                                    'error': error}) + '\n')
        status = web.status(tmp)
        shown = json.dumps(status)
        for leak in ('urlopen', 'Errno', 'timed out', '/etc/linemon', 'router.conf'):
            self.assertNotIn(leak, shown)
        self.assertEqual(status['router_status']['error'], 'expected a JSON object, got')
        captures = analyze.load_captures(tmp)
        csv_text = analyze.router_during(captures, t0 + dt.timedelta(seconds=60), t0 + dt.timedelta(seconds=120), sep='; ')
        self.assertEqual(csv_text, 'capture failed: router not reachable; capture failed: reading status failed; '
                                   f'capture failed: {analyze.CAPTURE_FAILED}; '
                                   'capture failed: login failed recently; not retrying until 14:30')

    def api(self, data_dir):
        import io
        import contextlib
        import urllib.error
        import urllib.request
        import web
        web.Handler.data_dir = data_dir
        server = ThreadingHTTPServer(('127.0.0.1', 0), web.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/api/status') as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()

    def test_api_errors_are_generic(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        self.assertEqual(self.api(tmp), (503, '{"error": "no data yet"}'))
        os.mkdir(os.path.join(tmp, 'events.csv'))  # unreadable: the error text names the path
        code, body = self.api(tmp)
        self.assertEqual(code, 500)
        self.assertNotIn(tmp, body)
        self.assertNotIn('events.csv', body)
        self.assertIn('status unavailable', body)


class Analysis(unittest.TestCase):
    @staticmethod
    def monitor_rows(*details):
        return [{'time': '', 'target': 'monitor', 'event': event, 'duration_s': '', 'detail': detail}
                for event, detail in details]

    def test_a_reboot_finding_the_same_router_is_not_a_router_change(self):
        moved = ('gateway', '192.168.10.1 -> 192.168.1.1')  # installed behind the UDM, then moved
        rows = self.monitor_rows(('start', 'iface=eth0 gateway=192.168.10.1'), moved,
                                 ('stop', ''), ('start', 'iface=eth0 gateway=None'),  # rebooted, network not up yet
                                 ('gateway', 'None -> 192.168.1.1'))
        self.assertEqual(analyze.router_change(rows)['detail'], moved[1])

    def test_a_router_change_across_a_reboot_still_counts(self):
        rows = self.monitor_rows(('start', 'iface=eth0 gateway=192.168.1.1'), ('stop', ''),
                                 ('start', 'iface=eth0 gateway=None'), ('gateway', 'None -> 192.168.2.1'))
        self.assertEqual(analyze.router_change(rows)['detail'], 'None -> 192.168.2.1')

    def test_the_first_router_found_is_not_a_change(self):
        rows = self.monitor_rows(('start', 'iface=eth0 gateway=None'), ('gateway', 'None -> 192.168.1.1'))
        self.assertIsNone(analyze.router_change(rows))

    def test_current_router_without_a_change(self):
        rows = self.monitor_rows(('start', 'iface=eth0 gateway=10.0.0.1'), ('stop', ''),
                                 ('start', 'iface=eth0 gateway=10.0.0.1'))
        self.assertIsNone(analyze.router_change(rows))
        self.assertEqual(analyze.current_router(rows), '10.0.0.1')

    def test_current_router_follows_a_move_and_ignores_a_lost_router(self):
        rows = self.monitor_rows(('start', 'iface=eth0 gateway=10.0.1.1'),
                                 ('gateway', '10.0.1.1 -> 10.0.0.1'), ('gateway', '10.0.0.1 -> None'))
        self.assertEqual(analyze.current_router(rows), '10.0.0.1')
        self.assertIsNone(analyze.current_router(self.monitor_rows(('start', 'iface=eth0 gateway=None'))))

    def test_session_starts_from_uptime(self):
        t0 = dt.datetime(2026, 10, 1, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=2)))
        caps = [{'time': t0, 'uptime_s': 600},                               # session started 11:50
                {'time': t0 + dt.timedelta(minutes=5), 'uptime_s': 903},     # same session (3 s drift)
                {'time': t0 + dt.timedelta(minutes=10), 'uptime_s': None},   # no IP
                {'time': t0 + dt.timedelta(minutes=15), 'uptime_s': 120}]    # new session 12:13
        starts = analyze.session_starts(caps)
        self.assertEqual([s['start'].strftime('%H:%M') for s in starts], ['11:50', '12:13'])

    def test_router_during_outage(self):
        t0 = dt.datetime(2026, 10, 1, 12, 0, tzinfo=dt.timezone.utc)
        caps = [{'time': t0, 'reason': 'periodic', 'summary': 'all fine'},
                {'time': t0 + dt.timedelta(seconds=63), 'reason': 'outage-start', 'summary': 'no IP'},
                {'time': t0 + dt.timedelta(seconds=93), 'reason': 'outage-ongoing', 'summary': 'no IP'},
                {'time': t0 + dt.timedelta(seconds=100), 'reason': 'outage-ongoing', 'error': 'timed out'}]
        text = analyze.router_during(caps, t0 + dt.timedelta(seconds=60), t0 + dt.timedelta(seconds=120))
        self.assertEqual(text, '0:03–1:00 no IP')                     # a failed capture says nothing about the state

    def test_router_during_a_long_outage_is_a_timeline(self):
        """Like 05/10 00:47, 45 min 33 s: which state the router was in, in order, and for how long."""
        t0 = dt.datetime(2026, 10, 5, 0, 47, 43, tzinfo=dt.timezone.utc)
        o2, o4, o5 = 'fibre O2 standby · no IP', 'fibre O4 ranging · no IP', 'fibre O5 operational · no IP'
        caps = [{'time': t0 + dt.timedelta(seconds=5), 'reason': 'outage-start', 'summary': o2}]
        caps += [{'time': t0 + dt.timedelta(seconds=5 + 38 * i), 'reason': 'outage-ongoing', 'summary': o2} for i in range(1, 60)]
        caps += [{'time': t0 + dt.timedelta(seconds=1300), 'reason': 'outage-ongoing', 'error': 'router not reachable'},
                 {'time': t0 + dt.timedelta(seconds=2410), 'reason': 'outage-ongoing', 'summary': o4},
                 {'time': t0 + dt.timedelta(seconds=2448), 'reason': 'outage-ongoing', 'summary': o4},
                 {'time': t0 + dt.timedelta(seconds=2690), 'reason': 'outage-ongoing', 'summary': o5}]
        caps.sort(key=lambda c: c['time'])
        end = t0 + dt.timedelta(seconds=2733)
        self.assertEqual(analyze.router_during(caps, t0, end).split('\n'),
                         [f'0:05–40:10 {o2}', f'40:10–44:50 {o4}', f'44:50–45:33 {o5}'])
        self.assertEqual(analyze.router_during(caps, t0, end, sep='; ').count('; '), 2)   # one line in the CSV
        only_failed = [{'time': t0 + dt.timedelta(seconds=5), 'reason': 'outage-start', 'error': 'router not reachable'}]
        self.assertEqual(analyze.router_during(only_failed, t0, end), 'capture failed: router not reachable')


class OngoingOutages(unittest.TestCase):
    """An internet outage still in progress must be reported, not dropped (issue #2)."""

    T0 = dt.datetime(2026, 10, 1, 20, 0, tzinfo=dt.timezone(dt.timedelta(hours=2)))

    def at(self, seconds):
        return self.T0 + dt.timedelta(seconds=seconds)

    def test_intersect_all_with_open_intervals(self):
        lists = [[(self.at(0), None, True)], [(self.at(2), None, True)], [(self.at(1), None, True)]]
        self.assertEqual(analyze.intersect_all(lists), [])  # without an end time, open ones are skipped
        self.assertEqual(analyze.intersect_all(lists, open_end=self.at(60)), [(self.at(2), self.at(60), True)])
        # one host has already recovered: the overlap is a finished outage, not an ongoing one
        lists[1] = [(self.at(2), self.at(30), False)]
        self.assertEqual(analyze.intersect_all(lists, open_end=self.at(60)), [(self.at(2), self.at(30), False)])

    def make_data(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        with open(os.path.join(tmp, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\n'
                    f'{self.at(0).isoformat()},monitor,start,,iface=eth0 gateway=192.168.1.1\n'
                    + ''.join(f'{self.at(600).isoformat()},{h},down,,\n' for h in linemon.INTERNET_HOSTS)
                    + f'{self.at(600).isoformat()},isp_hop1,down,,\n')
        with open(os.path.join(tmp, 'minute.csv'), 'w') as f:  # data runs until 20:12
            f.write('minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n'
                    f'{self.at(660).isoformat()},link,60,0,,\n')
        return tmp

    def test_cli_and_csv_include_the_ongoing_outage(self):
        import csv
        import subprocess
        data = self.make_data()
        out_csv = os.path.join(data, 'out.csv')
        r = subprocess.run([sys.executable, os.path.join(ROOT, 'analyze.py'), data, '--csv', out_csv],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Internet outages (all three hosts down): 1, 2 min 0 s in total (1 still in progress', r.stdout)
        self.assertIn('first ISP hop unreachable (access network)  (still in progress)', r.stdout)
        with open(out_csv) as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['end'], rows[0]['ongoing'], rows[0]['duration_s']), ('', 'yes', '120'))

    def test_web_lists_the_ongoing_outage(self):
        import web
        d = web.status(self.make_data())
        self.assertEqual(d['internet']['total'], 1)
        row = d['internet']['outages'][0]
        self.assertTrue(row['ongoing'])
        self.assertIsNone(row['end'])
        self.assertEqual(d['internet_down_since'], row['start'])


class EventsCache(unittest.TestCase):
    """load_events keeps the parsed rows until events.csv changes (issue #102)."""

    def test_rows_are_reparsed_when_the_file_changes(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        path = os.path.join(tmp, 'events.csv')
        head = 'time,target,event,duration_s,detail\n'
        with open(path, 'w') as f:
            f.write(head + '2026-10-01T12:00:00.000+02:00,monitor,start,,\n')
        first = analyze.load_events(tmp)
        self.assertEqual(len(first), 1)
        first.append('not a row')  # a caller changing its copy doesn't touch the cache
        self.assertEqual(len(analyze.load_events(tmp)), 1)
        with open(path, 'a') as f:  # appended, as the monitor does
            f.write('2026-10-01T12:00:05.000+02:00,1.1.1.1,down,,\n')
        self.assertEqual([r['event'] for r in analyze.load_events(tmp)], ['start', 'down'])
        with open(path + '.new', 'w') as f:  # replaced with a file of the same size, as trim.py does
            f.write(head + '2026-10-01T13:00:00.000+02:00,monitor,start,,\n'
                    + '2026-10-01T13:00:05.000+02:00,8.8.8.8,down,,\n')
        os.replace(path + '.new', path)
        self.assertEqual([r['target'] for r in analyze.load_events(tmp)], ['monitor', '8.8.8.8'])


class TornLastLine(unittest.TestCase):
    """A power cut can leave the last line of a CSV half written (issue #27)."""

    T0 = '2026-10-01T20:00:00.000+02:00'
    EVENTS_HEADER = 'time,target,event,duration_s,detail\r\n'
    MINUTE_HEADER = 'minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\r\n'

    def data(self, events=None, minute=None):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        for name, text in (('events.csv', events), ('minute.csv', minute)):
            if text is not None:
                with open(os.path.join(tmp, name), 'w', newline='') as f:
                    f.write(text)
        return tmp

    def monitor(self, tmp):
        args = types.SimpleNamespace(iface='eth0', data=tmp, interval=1, threshold=3,
                                     hook=None, hook_during=30, hook_interval=300, hook_timeout=30)
        original = linemon.default_gateway
        linemon.default_gateway = lambda iface: '192.168.1.1'
        try:
            mon = linemon.Monitor(args)
        finally:
            linemon.default_gateway = original
        self.addCleanup(mon.minute_f.close)
        self.addCleanup(mon.events_f.close)
        return mon

    def test_next_event_is_not_glued_to_the_torn_line(self):
        tmp = self.data(events=self.EVENTS_HEADER + f'{self.T0},gateway,down,,192.168.1.1\r\n'
                                                    f'2026-10-01T20:00:05.000+02:00,dns_1.')  # cut short, no newline
        mon = self.monitor(tmp)
        mon.event(analyze.parse_time('2026-10-01T20:05:00.000+02:00'), 'monitor', 'start', '', 'eth0')
        rows = analyze.load_events(tmp)
        self.assertEqual([(r['target'], r['event']) for r in rows], [('gateway', 'down'), ('monitor', 'start')])
        with open(os.path.join(tmp, 'events.csv'), newline='') as f:
            self.assertEqual(f.read().count('\r\n'), 4)  # header, down, the torn line, start

    def test_a_clean_file_is_left_alone(self):
        text = self.EVENTS_HEADER + f'{self.T0},monitor,start,,eth0\r\n'
        tmp = self.data(events=text)
        self.monitor(tmp)
        with open(os.path.join(tmp, 'events.csv'), newline='') as f:
            self.assertEqual(f.read(), text)

    def test_torn_lines_do_not_break_the_readers(self):
        import web
        # cut inside the time, inside the target, and a complete row after them
        tmp = self.data(
            events=self.EVENTS_HEADER + f'{self.T0},gateway,down,,\r\n2026-10-01T2\r\n2026-10-01T20:00:09.000+02:00,dns_\r\n'
                                        f'2026-10-01T20:01:00.000+02:00,gateway,up,60,\r\n',
            minute=self.MINUTE_HEADER + '2026-10-01T20:00:00+02:00,gateway,60,0,1.0,2.0\r\n2026-10-01T20:0')  # cut inside the time
        self.assertEqual([(r['target'], r['event']) for r in analyze.load_events(tmp)],
                         [('gateway', 'down'), ('gateway', 'up')])
        self.assertEqual(analyze.last_minute_end(tmp), analyze.parse_time('2026-10-01T20:01:00+02:00'))  # the row before
        since = analyze.parse_time('2026-10-01T19:00:00+02:00')
        self.assertEqual([m['t'] for m in web.minute_series(tmp, since)], ['2026-10-01T20:00:00+02:00'])

    def test_minute_csv_is_repaired_too(self):
        tmp = self.data(minute=self.MINUTE_HEADER + '2026-10-01T20:00:00+02:00,gateway,60,0,1.0,2.0\r\n2026-10-01T20:01:00+02:00,ga')
        mon = self.monitor(tmp)
        mon.minute.writerow(['2026-10-01T20:02:00+02:00', 'gateway', 60, 0, '1.0', '2.0'])
        mon.minute_f.flush()
        with open(os.path.join(tmp, 'minute.csv'), newline='') as f:
            lines = f.read().split('\r\n')
        self.assertEqual(lines[-2], '2026-10-01T20:02:00+02:00,gateway,60,0,1.0,2.0')
        self.assertEqual(analyze.last_minute_end(tmp), analyze.parse_time('2026-10-01T20:03:00+02:00'))


class MinuteTail(unittest.TestCase):
    """minute.csv is read from the end, not scanned whole (issue #28)."""

    def make(self):
        """Two targets, one row per minute, across the autumn clock change (UTC+2 to UTC+1)."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        utc = dt.datetime(2026, 10, 24, 20, 0, tzinfo=dt.timezone.utc)
        change = dt.datetime(2026, 10, 25, 1, 0, tzinfo=dt.timezone.utc)
        with open(os.path.join(tmp, 'minute.csv'), 'w', newline='') as f:
            f.write('minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\r\n')
            while utc < dt.datetime(2026, 10, 26, 4, 0, tzinfo=dt.timezone.utc):
                zone = dt.timezone(dt.timedelta(hours=2 if utc < change else 1))
                for target in ('gateway', '1.1.1.1'):
                    f.write(f'{utc.astimezone(zone).isoformat()},{target},60,0,1.0,2.0\r\n')
                utc += dt.timedelta(minutes=1)
        return tmp

    def full_scan(self, tmp, since):
        import csv
        with open(os.path.join(tmp, 'minute.csv'), newline='') as f:
            return [r for r in csv.DictReader(f) if analyze.parse_time(r['minute']) >= since]

    def test_rows_since_match_a_full_scan_across_the_clock_change(self):
        tmp = self.make()
        self.assertGreater(os.path.getsize(os.path.join(tmp, 'minute.csv')), 100000)  # bigger than the bisection window
        utc = dt.timezone.utc
        for since in (dt.datetime(2026, 10, 24, 10, 0, tzinfo=utc),      # before the data
                      dt.datetime(2026, 10, 24, 22, 0, tzinfo=utc),
                      dt.datetime(2026, 10, 25, 0, 59, tzinfo=utc),      # just before the change
                      dt.datetime(2026, 10, 25, 1, 0, tzinfo=utc),       # the change
                      dt.datetime(2026, 10, 25, 1, 30, tzinfo=utc),
                      dt.datetime(2026, 10, 25, 23, 0, tzinfo=utc),
                      dt.datetime(2026, 10, 26, 3, 59, tzinfo=utc),      # the last minute
                      dt.datetime(2026, 10, 27, 0, 0, tzinfo=utc)):      # after the data
            self.assertEqual(list(analyze.minute_rows(tmp, since)), self.full_scan(tmp, since), since)

    def test_last_minute_end_matches_the_last_row(self):
        tmp = self.make()
        self.assertEqual(analyze.last_minute_end(tmp), dt.datetime(2026, 10, 26, 4, 0, tzinfo=dt.timezone.utc))

    def test_last_minute_end_without_usable_data(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        self.assertIsNone(analyze.last_minute_end(tmp))                  # no file
        self.assertEqual(list(analyze.minute_rows(tmp, dt.datetime.now().astimezone())), [])
        path = os.path.join(tmp, 'minute.csv')
        for text in ('', 'minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\r\n'):
            with open(path, 'w') as f:
                f.write(text)
            self.assertIsNone(analyze.last_minute_end(tmp), repr(text))
            self.assertEqual(list(analyze.minute_rows(tmp, dt.datetime(2020, 1, 1, tzinfo=dt.timezone.utc))), [])

    def test_a_cut_short_last_line_is_skipped(self):
        tmp = self.make()
        with open(os.path.join(tmp, 'minute.csv'), 'a') as f:
            f.write('2026-10-26T05:0')                                   # cut inside the time
        self.assertEqual(analyze.last_minute_end(tmp), dt.datetime(2026, 10, 26, 4, 0, tzinfo=dt.timezone.utc))
        since = dt.datetime(2026, 10, 26, 3, 58, tzinfo=dt.timezone.utc)
        self.assertEqual(len(list(analyze.minute_rows(tmp, since))), 4)  # two minutes, two targets


class CrashGap(unittest.TestCase):
    """Time the monitor wasn't running is not monitored time (issue #19)."""

    TZ = dt.timezone(dt.timedelta(hours=2))

    def at(self, hour, minute=0):
        return dt.datetime(2026, 10, 5, hour, minute, tzinfo=self.TZ)

    def data(self, events, minutes=()):
        """events: [(time, target, event)]; minutes: [(from, to)] with a row for each minute."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        with open(os.path.join(tmp, 'events.csv'), 'w', newline='') as f:
            f.write('time,target,event,duration_s,detail\r\n')
            for t, target, kind in events:
                f.write(f'{t.isoformat()},{target},{kind},,\r\n')
        if minutes:
            with open(os.path.join(tmp, 'minute.csv'), 'w', newline='') as f:
                f.write('minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\r\n')
                for start, end in minutes:
                    t = start
                    while t < end:
                        f.write(f'{t.isoformat()},gateway,60,0,1.0,2.0\r\n')
                        t += dt.timedelta(minutes=1)
        return tmp

    def power_cut(self):
        """Runs 00:00-18:00 with an outage open from 17:50, loses power, restarts at 18:20."""
        events = [(self.at(0), 'monitor', 'start')]
        events += [(self.at(17, 50), h, 'down') for h in analyze.INTERNET_HOSTS]
        events += [(self.at(18, 20), 'monitor', 'start')]
        return events, [(self.at(0), self.at(18)), (self.at(18, 20), self.at(18, 30))]

    def test_the_gap_after_a_power_cut_is_not_monitored(self):
        events, minutes = self.power_cut()
        outages, periods = analyze.load_outages(self.data(events, minutes))
        self.assertEqual(periods, [(self.at(0), self.at(18)), (self.at(18, 20), self.at(18, 30))])
        # the outage that was open when the power went is cut there, not carried to the restart
        for host in analyze.INTERNET_HOSTS:
            self.assertEqual(outages[host], [(self.at(17, 50), self.at(18), True)])
        internet = analyze.intersect_all([outages[h] for h in analyze.INTERNET_HOSTS])
        self.assertEqual(internet, [(self.at(17, 50), self.at(18), False)])

    def test_without_minute_rows_the_last_event_is_the_evidence(self):
        events, _ = self.power_cut()
        _, periods = analyze.load_outages(self.data(events))
        self.assertEqual(periods[0], (self.at(0), self.at(17, 50)))

    def test_a_clean_stop_ends_the_run_at_the_stop(self):
        events = [(self.at(0), 'monitor', 'start'), (self.at(12), 'monitor', 'stop'), (self.at(12, 10), 'monitor', 'start')]
        _, periods = analyze.load_outages(self.data(events, [(self.at(0), self.at(12)), (self.at(12, 10), self.at(12, 20))]))
        self.assertEqual(periods, [(self.at(0), self.at(12)), (self.at(12, 10), self.at(12, 20))])

    def test_the_minute_row_of_the_restart_is_not_evidence_for_the_crashed_run(self):
        """Seen 06/10/2026 when testing the watchdog: a run started 17:15:01, hung and was restarted at
        17:16:52 without writing anything. The new run's row for minute 17:16 began before the restart,
        and was taken as proof the hung run was alive until then: 111 s counted as monitored."""
        t = lambda m, sec: dt.datetime(2026, 10, 6, 17, m, sec, tzinfo=self.TZ)
        events = [(t(0, 0), 'monitor', 'start'), (t(14, 40), 'monitor', 'stop'),
                  (t(15, 1), 'monitor', 'start'), (t(16, 52), 'monitor', 'start')]
        minutes = [(t(0, 0), t(15, 0)), (t(16, 0), t(19, 0))]  # the hung run wrote no rows
        _, periods = analyze.load_outages(self.data(events, minutes))
        self.assertEqual(periods[1], (t(15, 1), t(15, 1)))  # nothing shows it ran: none of it is monitored
        self.assertEqual(periods[2][0], t(16, 52))

    def test_stops_and_restarts_count_to_the_second_in_availability(self):
        """The same morning: a clean stop at 17:14:40, a start at 17:15:01 that hung, a restart at 17:16:52.
        The minutes 17:14 and 17:16 have rows, but the monitor ran for only part of each."""
        t = lambda m, sec: dt.datetime(2026, 10, 6, 17, m, sec, tzinfo=self.TZ)
        events = [(t(0, 0), 'monitor', 'start'), (t(14, 40), 'monitor', 'stop'),
                  (t(15, 1), 'monitor', 'start'), (t(16, 52), 'monitor', 'start')]
        rows = []
        for m in list(range(0, 15)) + list(range(16, 20)):
            rows.append(f'{t(m, 0).isoformat()},link,60,0,,\r\n')
        data = self.data(events)
        with open(os.path.join(data, 'minute.csv'), 'w', newline='') as f:
            f.write('minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\r\n' + ''.join(rows))
        a = analyze.availability(data, t(0, 0), t(20, 0), now=t(20, 0))
        self.assertEqual(a['unknown_s'], 21 + 111)  # 17:14:40-17:15:01 stopped, 17:15:01-17:16:52 hung

    def test_a_restart_straight_away_loses_nothing(self):
        events = [(self.at(0), 'monitor', 'start'), (self.at(0, 0), 'monitor', 'start')]
        _, periods = analyze.load_outages(self.data(events))
        self.assertEqual(periods[0], (self.at(0), self.at(0)))  # never before it started


class CapturesCache(unittest.TestCase):
    """captures.jsonl is parsed once and only new lines after that (issue #29)."""

    TZ = dt.timezone(dt.timedelta(hours=2))

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.path = os.path.join(self.tmp, 'captures.jsonl')

    def line(self, minute, reason='periodic', summary=None):
        t = dt.datetime(2026, 10, 1, 12, minute // 60, minute % 60, tzinfo=self.TZ)
        return json.dumps({'time': t.isoformat(), 'reason': reason, 'ok': True,
                           'summary': summary or f'ok {minute}', 'uptime_s': 1000 + minute}) + '\n'

    def append(self, text):
        with open(self.path, 'a') as f:
            f.write(text)

    def minutes(self):
        return [c['summary'] for c in analyze.load_captures(self.tmp)]

    def test_new_lines_are_picked_up(self):
        self.assertEqual(analyze.load_captures(self.tmp), [])            # no file yet
        self.append(self.line(1) + self.line(2))
        self.assertEqual(self.minutes(), ['ok 1', 'ok 2'])
        self.append(self.line(3))
        self.assertEqual(self.minutes(), ['ok 1', 'ok 2', 'ok 3'])

    def test_a_half_written_line_waits_for_its_newline(self):
        self.append(self.line(1) + self.line(2)[:30])
        self.assertEqual(self.minutes(), ['ok 1'])
        self.append(self.line(2)[30:])
        self.assertEqual(self.minutes(), ['ok 1', 'ok 2'])

    def test_bad_lines_are_skipped_and_order_is_kept(self):
        self.append(self.line(5) + 'not json\n' + '{"time": "garbage"}\n' + self.line(3))
        self.assertEqual(self.minutes(), ['ok 3', 'ok 5'])
        self.append(self.line(4))                                          # arrives late: still sorted
        self.assertEqual(self.minutes(), ['ok 3', 'ok 4', 'ok 5'])

    def test_a_replaced_or_shortened_file_is_read_again(self):
        self.append(self.line(1) + self.line(2) + self.line(3))
        self.assertEqual(len(analyze.load_captures(self.tmp)), 3)
        replacement = self.path + '.new'                                   # as trim.py does: write, then swap
        with open(replacement, 'w') as f:
            f.write(self.line(3))
        os.replace(replacement, self.path)
        self.assertEqual(self.minutes(), ['ok 3'])
        with open(self.path, 'w'):                                         # emptied in place
            pass
        self.assertEqual(self.minutes(), [])
        self.append(self.line(9))
        self.assertEqual(self.minutes(), ['ok 9'])

    def test_the_caller_cannot_corrupt_the_cache(self):
        self.append(self.line(1) + self.line(2))
        analyze.load_captures(self.tmp).clear()
        self.assertEqual(self.minutes(), ['ok 1', 'ok 2'])

    def test_router_during_matches_a_linear_scan(self):
        lines = ''.join(self.line(m, reason=('outage-start' if m % 7 == 0 else 'periodic'), summary=f'summary {m // 7}')
                        for m in range(0, 180))
        self.append(lines)
        captures = analyze.load_captures(self.tmp)

        def linear(start, end, slack=5):
            lo, hi = start - dt.timedelta(seconds=slack), end + dt.timedelta(seconds=slack)
            out = []
            for c in captures:
                if c['reason'] in ('outage-start', 'outage-ongoing') and lo <= c['time'] <= hi and c['summary'] not in out:
                    out.append(c['summary'])
            return '; '.join(out)
        base = dt.datetime(2026, 10, 1, 12, 0, tzinfo=self.TZ)
        for start_min, length_min in ((0, 1), (6, 2), (13, 30), (50, 0), (170, 20), (400, 5)):
            s, e = base + dt.timedelta(minutes=start_min), base + dt.timedelta(minutes=start_min + length_min)
            timeline = analyze.router_during(captures, s, e, sep='; ')
            states = '; '.join(line.split(' ', 1)[1] for line in timeline.split('; ')) if timeline else ''
            self.assertEqual(states, linear(s, e), (start_min, length_min))
        since = base + dt.timedelta(minutes=100)
        self.assertEqual([c['summary'] for c in analyze.captures_since(captures, since)],
                         [c['summary'] for c in captures if c['time'] >= since])


class Config(unittest.TestCase):
    """Settings come from defaults < linemon.conf < command line (issue #23)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.conf = os.path.join(self.tmp, 'linemon.conf')
        self.env = os.path.join(self.tmp, 'default-linemon')

    def write(self, text, path=None):
        with open(path or self.conf, 'w') as f:
            f.write(text)

    def settings(self, *argv):
        args, _, _ = linemon.parse_settings(['--config', self.conf, *argv])
        return args

    def test_no_file_means_the_old_defaults(self):
        from unittest import mock
        with mock.patch.object(linemon, 'CONFIG_PATH', os.path.join(self.tmp, 'absent.conf')):
            args, _, found = linemon.parse_settings([])
        self.assertFalse(found)
        self.assertEqual((args.iface, args.data, args.interval, args.threshold), ('eth0', '/var/lib/linemon', 1.0, 3))
        self.assertEqual((args.hook, args.hook_during, args.hook_interval, args.hook_timeout), (None, 30, 300, 30))

    def test_precedence_is_defaults_then_file_then_command_line(self):
        self.write('[monitor]\nthreshold = 5\niface = eth1\n[hook]\ncommand = /opt/x.py\nduring = 10\n')
        args = self.settings()
        self.assertEqual((args.threshold, args.iface, args.hook, args.hook_during), (5, 'eth1', '/opt/x.py', 10))
        self.assertEqual(args.interval, 1.0)                                  # not in the file: the default
        args = self.settings('--threshold', '4', '--hook', '/opt/y.py')
        self.assertEqual((args.threshold, args.hook, args.iface), (4, '/opt/y.py', 'eth1'))

    def test_mistakes_are_errors_that_say_where(self):
        for text, expect in (('[monitor]\nthreshhold = 5\n', 'unknown setting "threshhold" in [monitor]'),
                             ('[nope]\nx = 1\n', 'unknown setting "x" in [nope]'),
                             ('[monitor]\nthreshold = many\n', '[monitor] threshold = \'many\' is not a valid int'),
                             ('[monitor]\nthreshold = 0\n', '--threshold must be at least 1'),
                             ('[monitor\nthreshold = 3\n', 'linemon.conf')):
            self.write(text)
            with self.assertRaises(linemon.ConfigError) as cm:
                self.settings()
            self.assertIn(expect, str(cm.exception), text)
        with self.assertRaises(linemon.ConfigError):
            self.settings('--threshold', 'abc')                               # not argparse's exit status 2
        with self.assertRaises(linemon.ConfigError):
            linemon.parse_settings(['--config', os.path.join(self.tmp, 'absent.conf')])  # asked for, so it must exist

    def test_percent_and_empty_values(self):
        self.write('[hook]\ncommand = /opt/a%b.py\n')
        self.assertEqual(self.settings().hook, '/opt/a%b.py')                # like router.conf: '%' is ordinary
        self.write('[hook]\ncommand =\n')
        self.assertIsNone(self.settings().hook)

    def run_linemon(self, *argv):
        import subprocess
        return subprocess.run([sys.executable, os.path.join(ROOT, 'linemon.py'), *argv], capture_output=True, text=True)

    def test_check_config_and_its_exit_status(self):
        self.write('[monitor]\nthreshold = 5\n')
        ok = self.run_linemon('--check-config', '--config', self.conf, '--env-file', self.env)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn('configuration OK', ok.stdout)
        self.write('[monitor]\nthreshhold = 5\n')
        bad = self.run_linemon('--check-config', '--config', self.conf, '--env-file', self.env)
        self.assertEqual(bad.returncode, linemon.EX_CONFIG)                   # the unit won't restart on this
        self.assertIn('unknown setting "threshhold"', bad.stderr)
        self.assertNotIn('Traceback', bad.stderr)

    def test_check_config_looks_at_linemon_args_too(self):
        self.write('')
        self.write('LINEMON_ARGS="--threshold nope"\n', self.env)
        bad = self.run_linemon('--check-config', '--config', self.conf, '--env-file', self.env)
        self.assertEqual(bad.returncode, linemon.EX_CONFIG)

    def test_check_config_says_where_the_settings_come_from(self):
        """install.sh prints this line; it said 'none (defaults)' when the settings were in LINEMON_ARGS (#69)."""
        if os.path.exists(linemon.CONFIG_PATH):
            self.skipTest(f'{linemon.CONFIG_PATH} exists on this machine')

        def settings(*config):
            r = self.run_linemon('--check-config', *config, '--env-file', self.env)
            self.assertEqual(r.returncode, 0, r.stderr)
            return next(line for line in r.stdout.splitlines() if line.startswith('  settings: '))[12:]
        self.assertEqual(settings(), 'none (defaults)')                       # no file, no environment file
        self.write('LINEMON_ARGS="--threshold 4"\n', self.env)
        self.assertEqual(settings(), f'LINEMON_ARGS in {self.env}')           # the Pi on 06/10
        self.write('[monitor]\nthreshold = 5\n')
        self.assertEqual(settings('--config', self.conf), f'{self.conf} + LINEMON_ARGS in {self.env}')
        self.write('# nothing here\n', self.env)
        self.assertEqual(settings('--config', self.conf), self.conf)

    def test_migrate_prints_an_equivalent_file_and_changes_nothing(self):
        self.write('LINEMON_ARGS="--hook /opt/linemon/routers/zte_livebox.py --hook-interval 600 --threshold 3"\n', self.env)
        before = os.listdir(self.tmp)
        out = self.run_linemon('--migrate', '--env-file', self.env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(os.listdir(self.tmp), before)
        self.assertIn('[hook]\ncommand = /opt/linemon/routers/zte_livebox.py\ninterval = 600\n', out.stdout)
        self.assertNotIn('threshold', out.stdout)                             # the default is left out
        self.write(out.stdout)                                                # and it means the same as the arguments did
        migrated, old = self.settings(), linemon.build_parser({}).parse_args(linemon.read_env_args(self.env))
        for _, _, flag, *_ in linemon.OPTIONS:
            self.assertEqual(getattr(migrated, linemon.dest(flag)), getattr(old, linemon.dest(flag)), flag)

    def test_the_example_file_matches_the_option_table(self):
        example = os.path.join(ROOT, 'linemon.conf.example')
        values = linemon.read_config(example, required=True)                  # parses, no unknown settings
        defaults = {linemon.dest(flag): default for _, _, flag, _, default, _ in linemon.OPTIONS}
        self.assertEqual(values, {k: v for k, v in defaults.items() if v is not None})
        with open(example) as f:
            text = f.read()
        for section, key, *_ in linemon.OPTIONS:                              # every option is documented
            self.assertRegex(text, rf'(?m)^\[{section}\]')
            self.assertRegex(text, rf'(?m)^#? ?{key} = ')


class InstallFiles(unittest.TestCase):
    """What the tests can see of install.sh and the unit; the rest needs a Pi (issue #24)."""

    def read(self, name):
        with open(os.path.join(ROOT, name)) as f:
            return f.read()

    def test_the_unit_lets_the_file_decide_and_does_not_loop_on_a_bad_config(self):
        unit = self.read('linemon.service')
        exec_start = next(line for line in unit.splitlines() if line.startswith('ExecStart='))
        self.assertEqual(exec_start, 'ExecStart=/usr/bin/python3 /opt/linemon/linemon.py $LINEMON_ARGS')  # no flags that shadow the file
        self.assertIn(f'RestartPreventExitStatus={linemon.EX_CONFIG}', unit)

    def test_the_unit_uses_the_watchdog(self):
        unit = self.read('linemon.service').splitlines()
        for line in ('Type=notify', 'NotifyAccess=main', 'WatchdogSec=90', 'Restart=always'):
            self.assertIn(line, unit)

    def test_install_checks_the_settings_before_changing_anything(self):
        import subprocess
        script = self.read('install.sh')
        self.assertEqual(subprocess.run(['bash', '-n', os.path.join(ROOT, 'install.sh')]).returncode, 0)
        check = script.index('linemon.py --check-config')
        for first_change in ('install -d', 'install -m', 'systemctl restart', 'systemctl daemon-reload'):
            self.assertLess(check, script.index(first_change), first_change)

    def test_every_file_install_copies_exists(self):
        for name in ('linemon.py', 'analyze.py', 'web.py', 'trim.py', 'report.py', 'linemon.service', 'linemon-web.service',
                     'linemon.conf.example'):
            self.assertTrue(os.path.exists(os.path.join(ROOT, name)), name)
            self.assertIn(name, self.read('install.sh'))


class Availability(unittest.TestCase):
    """Availability, MTBF and MTTR over observed time only (issue #20, definitions from spike #8)."""

    TZ = dt.timezone(dt.timedelta(hours=2))

    def at(self, day=0, hour=0, minute=0):
        return dt.datetime(2026, 8, 3, hour, minute, tzinfo=self.TZ) + dt.timedelta(days=day)  # a Monday, in the past

    def data(self, events, minutes):
        """events: [(time, target, event)]; minutes: [(from, to)] with a 'link' row for each minute."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        with open(os.path.join(tmp, 'events.csv'), 'w', newline='') as f:
            f.write('time,target,event,duration_s,detail\r\n')
            for t, target, kind in sorted(events, key=lambda e: e[0]):
                f.write(f'{t.isoformat()},{target},{kind},,\r\n')
        if minutes is not None:
            with open(os.path.join(tmp, 'minute.csv'), 'w', newline='') as f:
                f.write('minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\r\n')
                for start, end in minutes:
                    t = start
                    while t < end:
                        f.write(f'{t.isoformat()},link,60,0,,\r\n{t.isoformat()},gateway,60,0,1.0,2.0\r\n')
                        t += dt.timedelta(minutes=1)
        return tmp

    def internet(self, start, end=None):
        events = [(start, h, 'down') for h in analyze.INTERNET_HOSTS]
        if end:
            events += [(end, h, 'up') for h in analyze.INTERNET_HOSTS]
        return events

    def week(self):
        """The synthetic week from spike #8: two outages, a cable pulled, a power cut, an outage in progress."""
        events = [(self.at(), 'monitor', 'start')]
        events += self.internet(self.at(0, 3), self.at(0, 3, 10))          # Mon 03:00, 10 min
        events += self.internet(self.at(2, 9), self.at(2, 9, 30))          # Wed 09:00, 30 min
        events += self.internet(self.at(3, 12), self.at(3, 12, 5))         # Thu 12:00: cable pulled for 5 min
        events += [(self.at(3, 12), 'link', 'down'), (self.at(3, 12, 5), 'link', 'up')]
        events += [(self.at(4, 18, 20), 'monitor', 'start')]               # Fri: power cut 18:00-18:20, no stop row
        events += self.internet(self.at(6, 23))                            # Sun 23:00, still down at the end
        minutes = [(self.at(), self.at(4, 18)), (self.at(4, 18, 20), self.at(6, 23, 59))]
        return self.data(events, minutes)

    def test_the_hand_calculated_week(self):
        a = analyze.availability(self.week(), self.at(), self.at(6, 23, 59), now=self.at(7))
        minutes = lambda seconds: round(seconds / 60, 4)
        self.assertEqual(minutes(a['period_s']), 10079)
        self.assertEqual(minutes(a['monitored_s']), 10059)                 # 20 min of power cut are not monitored
        self.assertEqual(minutes(a['observed_s']), 10054)                  # and 5 min of cable pulled are not either
        self.assertEqual(minutes(a['unknown_s']), 25)
        self.assertEqual(minutes(a['downtime_s']), 99)                     # 10 + 30 + 59 so far; the cable outage is not downtime
        self.assertEqual((a['outages'], a['ongoing'], a['completed']), (3, 1, 2))
        self.assertAlmostEqual(100 * a['availability'], 99.0153, places=4)
        self.assertEqual(minutes(a['mttr_s']), 20.0)                       # the one in progress is left out
        self.assertAlmostEqual(a['mtbf_s'] / 3600, 55.31, places=2)
        self.assertFalse(a['low_confidence'])

    def test_an_outage_belongs_to_the_period_it_started_in(self):
        data = self.data(self.internet(self.at(0, 3), self.at(0, 4)) + [(self.at(), 'monitor', 'start')],
                         [(self.at(), self.at(1))])
        a = analyze.availability(data, self.at(0, 3, 30), self.at(0, 12), now=self.at(1))      # starts inside the outage
        self.assertEqual((a['outages'], a['downtime_s']), (0, 1800))       # the half hour still counts as down
        self.assertIsNone(a['mtbf_s'])
        self.assertIsNone(a['mttr_s'])
        a = analyze.availability(data, self.at(0, 2), self.at(0, 3, 30), now=self.at(1))       # ends after the period
        self.assertEqual((a['outages'], a['downtime_s']), (1, 1800))
        self.assertEqual(a['completed'], 1)

    def test_no_outages_has_no_mtbf(self):
        data = self.data([(self.at(), 'monitor', 'start')], [(self.at(), self.at(0, 10))])
        a = analyze.availability(data, self.at(), self.at(0, 10), now=self.at(1))
        self.assertEqual((a['availability'], a['outages']), (1.0, 0))
        self.assertIsNone(a['mtbf_s'])

    def test_the_period_stops_at_now_and_unmonitored_time_is_unknown(self):
        data = self.data([(self.at(), 'monitor', 'start')], [(self.at(), self.at(0, 0, 10))])  # the monitor stopped at 00:10
        a = analyze.availability(data, self.at(), self.at(1), now=self.at(0, 0, 30))
        self.assertEqual((a['period_s'], a['observed_s'], a['unknown_s']), (1800, 600, 1200))   # not "up" for the missing 20 min
        self.assertTrue(a['low_confidence'])

    def test_without_minute_csv_the_runs_are_used(self):
        data = self.data([(self.at(), 'monitor', 'start'), (self.at(0, 0, 1), 'monitor', 'stop')], None)
        a = analyze.availability(data, self.at(), self.at(0, 0, 10), now=self.at(1))
        self.assertEqual(a['observed_s'], 60)

    def test_a_period_with_nothing_observed(self):
        data = self.data([(self.at(), 'monitor', 'start')], [(self.at(), self.at(0, 10))])
        a = analyze.availability(data, self.at(3), self.at(4), now=self.at(5))
        self.assertEqual(a['observed_s'], 0)
        self.assertIsNone(a['availability'])
        self.assertIsNone(analyze.availability(self.data([], None), self.at(), self.at(1), now=self.at(1)))

    def test_unhealthy_time_is_unknown_not_up_and_not_downtime(self):
        events = [(self.at(), 'monitor', 'start'), (self.at(0, 2), 'monitor', 'unhealthy'), (self.at(0, 3), 'monitor', 'healthy')]
        events += self.internet(self.at(0, 2, 30), self.at(0, 2, 50))      # inside the unhealthy hour: measured, not counted
        events += self.internet(self.at(0, 5), self.at(0, 5, 10))          # outside it: counted
        data = self.data(events, [(self.at(), self.at(0, 12))])
        a = analyze.availability(data, self.at(), self.at(0, 12), now=self.at(1))
        self.assertEqual((a['observed_s'], a['unhealthy_s'], a['unknown_s']), (11 * 3600, 3600, 3600))
        self.assertEqual((a['downtime_s'], a['outages'], a['completed']), (600, 1, 1))     # only the 5 o'clock outage
        self.assertEqual((a['unreliable_outages'], a['unreliable_s']), (1, 1200))
        self.assertAlmostEqual(100 * a['availability'], 100 * (11 * 3600 - 600) / (11 * 3600), places=6)

    def test_an_outage_that_straddles_the_unhealthy_edge_is_split(self):
        events = [(self.at(), 'monitor', 'start'), (self.at(0, 2), 'monitor', 'unhealthy'), (self.at(0, 3), 'monitor', 'healthy')]
        events += self.internet(self.at(0, 1, 50), self.at(0, 2, 10))      # 10 min before the edge, 10 min after
        a = analyze.availability(self.data(events, [(self.at(), self.at(0, 6))]), self.at(), self.at(0, 6), now=self.at(1))
        self.assertEqual((a['downtime_s'], a['outages'], a['unreliable_outages'], a['unreliable_s']), (600, 1, 1, 600))
        self.assertEqual(a['mttr_s'], 600)                                 # the part measured while trustworthy

    def test_an_outage_from_before_the_period_is_still_reported_as_affected(self):
        events = [(self.at(), 'monitor', 'start'), (self.at(0, 4), 'monitor', 'unhealthy'), (self.at(0, 5), 'monitor', 'healthy')]
        events += self.internet(self.at(0, 3), self.at(0, 4, 30))          # starts before the period, ends inside the unhealthy hour
        data = self.data(events, [(self.at(), self.at(0, 12))])
        a = analyze.availability(data, self.at(0, 4), self.at(0, 12), now=self.at(1))
        self.assertEqual((a['outages'], a['unreliable_outages'], a['unreliable_s']), (0, 1, 1800))   # not its period's outage, but affected

    def test_time_before_monitoring_began_is_reported_apart_and_not_counted(self):
        events = [(self.at(), 'monitor', 'start')] + self.internet(self.at(0, 5), self.at(0, 5, 10))
        data = self.data(events, [(self.at(), self.at(0, 12))])
        # asked for the day before as well, as "this month" does when monitoring began part-way through
        a = analyze.availability(data, self.at(-1), self.at(0, 12), now=self.at(1))
        self.assertEqual((a['before_s'], a['period_s'], a['observed_s'], a['unknown_s']), (86400, 12 * 3600, 12 * 3600, 0))
        self.assertFalse(a['low_confidence'])                              # nothing was lost once it was running
        self.assertEqual((a['outages'], a['downtime_s']), (1, 600))
        self.assertAlmostEqual(100 * a['availability'], 100 * (12 * 3600 - 600) / (12 * 3600), places=6)

    def test_unknown_time_after_monitoring_began_still_counts(self):
        events = [(self.at(), 'monitor', 'start'), (self.at(0, 5), 'monitor', 'start')]          # a power cut at about 04:00
        data = self.data(events, [(self.at(), self.at(0, 4)), (self.at(0, 5), self.at(0, 12))])
        a = analyze.availability(data, self.at(-1), self.at(0, 12), now=self.at(1))
        self.assertEqual((a['before_s'], a['unknown_s']), (86400, 3600))   # the hour lost to the power cut is unknown
        self.assertTrue(a['low_confidence'])                               # 1 h of 12 is more than 1 %

    def test_a_period_entirely_before_monitoring(self):
        import subprocess
        data = self.data([(self.at(), 'monitor', 'start')], [(self.at(), self.at(0, 12))])
        a = analyze.availability(data, self.at(-3), self.at(-1), now=self.at(1))
        self.assertEqual((a['before_s'], a['period_s'], a['observed_s']), (2 * 86400, 0, 0))
        self.assertIsNone(a['availability'])
        self.assertFalse(a['low_confidence'])
        out = subprocess.run([sys.executable, os.path.join(ROOT, 'analyze.py'), data, '--from', '2026-07-31T00:00:00+02:00',
                              '--to', '2026-08-02T00:00:00+02:00'], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)                    # no division by zero
        self.assertIn('Before monitoring began: 48 h 0 min 0 s (not counted)', out.stdout)
        self.assertIn('Monitoring had not started in this period', out.stdout)

    def test_cli_shows_before_monitoring_and_no_false_low_confidence(self):
        import subprocess
        data = self.data([(self.at(), 'monitor', 'start')], [(self.at(), self.at(0, 12))])
        out = subprocess.run([sys.executable, os.path.join(ROOT, 'analyze.py'), data, '--from', '2026-08-02T00:00:00+02:00',
                              '--to', '2026-08-03T12:00:00+02:00'], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('Before monitoring began: 24 h 0 min 0 s (not counted)', out.stdout)
        self.assertIn('Counted period: 12 h 0 min 0 s', out.stdout)
        self.assertNotIn('Low confidence', out.stdout)

    def test_an_unhealthy_period_open_across_a_crash_ends_where_the_run_did(self):
        events = [(self.at(), 'monitor', 'start'), (self.at(0, 10), 'monitor', 'unhealthy'),
                  (self.at(0, 12), 'monitor', 'start')]                    # power cut at about 10:30, back at 12:00
        data = self.data(events, [(self.at(), self.at(0, 10, 30)), (self.at(0, 12), self.at(0, 14))])
        outages, _ = analyze.load_outages(data)
        self.assertEqual(outages['unhealthy'], [(self.at(0, 10), self.at(0, 10, 30), True)])
        a = analyze.availability(data, self.at(), self.at(0, 14), now=self.at(1))
        self.assertEqual((a['unhealthy_s'], a['unknown_s']), (1800, 1800 + 5400))   # 30 min unhealthy + 90 min not running

    def test_an_unhealthy_period_still_open_at_the_end_of_the_data(self):
        events = [(self.at(), 'monitor', 'start'), (self.at(0, 5), 'monitor', 'unhealthy')]
        a = analyze.availability(self.data(events, [(self.at(), self.at(0, 6))]), self.at(), self.at(0, 12), now=self.at(0, 6))
        self.assertEqual(a['unhealthy_s'], 3600)

    def test_cli_says_when_the_monitor_was_unhealthy(self):
        import subprocess
        events = [(self.at(), 'monitor', 'start'), (self.at(0, 2), 'monitor', 'unhealthy'), (self.at(0, 3), 'monitor', 'healthy')]
        events += self.internet(self.at(0, 2, 30), self.at(0, 2, 50))
        data = self.data(events, [(self.at(), self.at(0, 12))])
        out = subprocess.run([sys.executable, os.path.join(ROOT, 'analyze.py'), data, '--from', '2026-08-03T00:00:00+02:00',
                              '--to', '2026-08-03T12:00:00+02:00'], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('of which the monitor was unhealthy: 1 h 0 min 0 s', out.stdout)
        self.assertIn('1 outage(s) were measured while the monitor was unhealthy (20 min 0 s in all)', out.stdout)

    def test_cli_prints_the_figures_for_the_given_period(self):
        import subprocess
        out = subprocess.run([sys.executable, os.path.join(ROOT, 'analyze.py'), self.week(),
                              '--from', '2026-08-03T00:00:00+02:00', '--to', '2026-08-09T23:59:00+02:00'],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        for expected in ('Availability, 03/08/2026 00:00 to 09/08/2026 23:59', 'Availability: 99.0153 % of observed time',
                         'Unknown (monitor not running, its own cable down, or it could not trust its measurements): 25 min 0 s, 0.25 %',
                         'MTTR: 20 min 0 s (mean of 2 completed outage(s); 1 still in progress left out)',
                         'MTBF: 55 h 18 min 20 s'):
            self.assertIn(expected, out.stdout)

    def test_month_window_and_times_typed_by_the_user(self):
        start, end = analyze.month_window(dt.datetime(2026, 12, 15, 12, 0))
        self.assertEqual((start.replace(tzinfo=None), end.replace(tzinfo=None)), (dt.datetime(2026, 12, 1), dt.datetime(2027, 1, 1)))
        self.assertIsNotNone(analyze.local_time('2026-10-01').tzinfo)
        self.assertEqual(analyze.local_time('2026-10-01T00:00:00+02:00').utcoffset(), dt.timedelta(hours=2))


class LocalErrors(unittest.TestCase):
    """A fault on the Pi is not an outage, and a failed write must not lose one (issues #39, #40)."""

    def setUp(self):
        import contextlib
        import io
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        args = types.SimpleNamespace(iface='eth0', data=self.tmp, interval=0.02, threshold=3,
                                     hook=None, hook_during=30, hook_interval=300, hook_timeout=30)
        original = linemon.default_gateway
        linemon.default_gateway = lambda iface: '192.168.1.1'
        try:
            self.mon = linemon.Monitor(args)
        finally:
            linemon.default_gateway = original
        self.addCleanup(lambda: [f.close() for f in (self.mon.events_f, self.mon.minute_f) if f])
        self.err = io.StringIO()
        stderr = contextlib.redirect_stderr(self.err)
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)

    def rows(self, name='events.csv'):
        with open(os.path.join(self.tmp, name), newline='') as f:
            return [line for line in f.read().split('\r\n') if line][1:]

    def failing(self, errno_):
        def broken(*a, **k):
            raise OSError(errno_, os.strerror(errno_))
        return broken

    # --- #39

    def test_a_probe_that_raises_is_not_a_failed_probe(self):
        import errno

        def raises():
            raise OSError(errno.EMFILE, 'Too many open files')
        for _ in range(5):
            self.mon.probe_once('gateway', raises)
        self.assertEqual(self.rows(), [])                                  # no false outage
        self.assertNotIn('gateway', self.mon.down)
        self.assertEqual(self.mon.probe_errors, {'gateway': 5})
        self.assertIn('the probe raised an error', self.err.getvalue())
        self.assertEqual(self.err.getvalue().count('the probe raised an error'), 1)  # said once, not five times

    def test_real_failures_still_make_an_outage(self):
        for _ in range(3):
            self.mon.probe_once('gateway', lambda: (False, None, None))
        self.mon.probe_once('gateway', lambda: (True, 1.0, '192.168.1.1'))
        self.assertEqual([r.split(',')[1:3] for r in self.rows()], [['gateway', 'down'], ['gateway', 'up']])

    def test_an_error_between_failures_does_not_reset_or_count(self):
        self.mon.probe_once('gateway', lambda: (False, None, None))
        self.mon.probe_once('gateway', self.failing(24))
        self.mon.probe_once('gateway', lambda: (False, None, None))
        self.mon.probe_once('gateway', lambda: (False, None, None))
        self.assertEqual(len(self.rows()), 1)                              # still three failures in a row

    # --- #40

    def test_a_failed_fsync_keeps_the_event_and_retries(self):
        import errno
        real = os.fsync
        os.fsync = self.failing(errno.ENOSPC)
        try:
            self.mon.event(analyze.parse_time('2026-10-02T12:00:00+02:00'), 'gateway', 'down')  # must not raise
        finally:
            os.fsync = real
        self.assertEqual(len(self.mon.pending_events), 1)
        self.assertIn('cannot write events.csv', self.err.getvalue())
        self.mon.event(analyze.parse_time('2026-10-02T12:01:00+02:00'), 'gateway', 'up', '60')
        self.assertEqual(self.mon.pending_events, [])
        times = [r.split(',')[0] for r in self.rows()]
        self.assertEqual(times[0], '2026-10-02T12:00:00.000+02:00')        # the outage is there, written first
        self.assertEqual(times[-1], '2026-10-02T12:01:00.000+02:00')
        self.assertLessEqual(len(times), 3)                                # a repeat of the first row is possible, and harmless
        self.assertEqual([(r['target'], r['event']) for r in analyze.load_events(self.tmp)][0], ('gateway', 'down'))

    def test_a_failed_write_is_retried_by_the_maintenance_cycle(self):
        import errno
        self.mon.events = types.SimpleNamespace(writerow=self.failing(errno.EIO))
        self.mon.event(analyze.parse_time('2026-10-02T12:00:00+02:00'), '1.1.1.1', 'down')
        self.assertEqual(len(self.mon.pending_events), 1)
        self.assertIsNone(self.mon.events_f)                                # not trusted after an error
        self.mon.retry_events()
        self.assertEqual((self.mon.pending_events, len(self.rows())), ([], 1))

    def test_minute_rows_are_kept_when_they_cannot_be_written(self):
        import errno
        now_ = linemon.now()
        for i in range(3):
            self.mon.record(now_ - dt.timedelta(minutes=5 + i), 'gateway', True, 1.0)
        self.mon.minute = types.SimpleNamespace(writerow=self.failing(errno.ENOSPC))
        self.mon.flush_minutes()
        self.assertEqual(len(self.mon.pending_minutes), 3)
        self.assertIn('cannot write minute.csv', self.err.getvalue())
        self.mon.flush_minutes()                                            # the disk is back
        self.assertEqual((self.mon.pending_minutes, len(self.rows('minute.csv'))), ([], 3))

    def test_stopping_with_rows_that_could_not_be_written_says_so(self):
        self.mon.report_unwritten()
        self.assertEqual(self.err.getvalue(), '')
        self.mon.pending_events = [['t', 'gateway', 'down', '', '']]
        self.mon.pending_minutes = [['m', 'gateway', 60, 0, '', '']] * 2
        self.mon.report_unwritten()
        self.assertIn('1 event row(s), 2 minute row(s) and 0 DNS row(s) that could not be written', self.err.getvalue())

    def test_a_disk_that_stays_broken_does_not_eat_the_memory(self):
        self.mon.pending_minutes = [['2026-10-02T12:00:00+02:00', 'gateway', 60, 0, '1.0', '2.0']] * (linemon.MAX_PENDING_MINUTES + 5)
        self.mon.minute = types.SimpleNamespace(writerow=self.failing(28))
        self.mon.flush_minutes()
        self.assertEqual(len(self.mon.pending_minutes), linemon.MAX_PENDING_MINUTES)
        self.assertIn('dropped the 5 oldest', self.err.getvalue())

    def test_an_unexpected_error_does_not_end_the_target_thread(self):
        self.mon.record = self.failing(5)                                      # a bug in the loop, not in the probe
        original, linemon.random.random = linemon.random.random, lambda: 0
        try:
            th = threading.Thread(target=self.mon.run_target, args=('gateway', lambda: (True, 1.0, 'x')), daemon=True)
            th.start()
            time.sleep(0.3)
            self.assertTrue(th.is_alive())
        finally:
            linemon.random.random = original
            self.mon.stop.set()
            th.join(2)
        self.assertIn('gateway: unexpected error', self.err.getvalue())

    def test_the_supervisor_restarts_a_thread_that_ended(self):
        ran = []
        specs = [(lambda name: ran.append(name), ('gateway',))]
        threads = [threading.Thread(target=specs[0][0], args=specs[0][1])]
        threads[0].start()
        threads[0].join()
        self.assertEqual(self.mon.restart_dead(threads, specs), 1)
        threads[0].join()
        self.assertEqual(ran, ['gateway', 'gateway'])
        self.assertIn('ended unexpectedly', self.err.getvalue())
        self.mon.stop.set()
        self.assertEqual(self.mon.restart_dead(threads, specs), 0)          # not while shutting down

    def test_the_hook_thread_survives_a_failing_capture(self):
        self.mon.args.hook, self.mon.args.hook_interval = 'unused', 1
        self.mon.run_hook = self.failing(5)
        th = threading.Thread(target=self.mon.hook_loop, daemon=True)
        th.start()
        time.sleep(2.5)
        alive = th.is_alive()
        self.mon.stop.set()
        th.join(3)
        self.assertTrue(alive)
        self.assertIn('router capture failed unexpectedly', self.err.getvalue())


class HealthSignals(unittest.TestCase):
    """The monitor notices when it can't trust its own measurements (issue #41)."""

    T0 = dt.datetime(2026, 10, 2, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=2)))

    def setUp(self):
        import contextlib
        import io
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp := self.tmp)
        args = types.SimpleNamespace(iface='eth0', data=self.tmp, interval=1.0, threshold=3,
                                     hook=None, hook_during=30, hook_interval=300, hook_timeout=30)
        original = linemon.default_gateway
        linemon.default_gateway = lambda iface: '192.168.1.1'
        try:
            self.mon = linemon.Monitor(args)
        finally:
            linemon.default_gateway = original
        self.addCleanup(lambda: [f.close() for f in (self.mon.events_f, self.mon.minute_f) if f])
        self.err = io.StringIO()
        redirect = contextlib.redirect_stderr(self.err)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        # a world we control
        self.elapsed, self.wall_jump = 0, 0.0
        self.ntp, self.throttled, self.free = 'yes', 'throttled=0x0', 20e9
        self.stalled = set()
        self.mon.wall = lambda: 1_000_000.0 + self.elapsed + self.wall_jump
        self.mon.mono = lambda: 5_000.0 + self.elapsed
        self.mon.read_ntp = lambda: self.ntp
        self.mon.read_throttled = lambda: self.throttled
        self.mon.read_disk = lambda: (self.free, 32e9)

    def step(self, bad=False, n=1):
        """n samples 15 s apart. bad=True makes a probe thread look stalled in them."""
        for _ in range(n):
            self.elapsed += 15
            mono = self.mon.mono()
            for name in ('gateway', '1.1.1.1', 'maintenance'):
                self.mon.beats[name] = mono - 100 if (bad and name == 'gateway') else mono
            self.mon.health_step(t=self.T0 + dt.timedelta(seconds=self.elapsed))
        return self.health()

    def health(self):
        with open(os.path.join(self.tmp, 'health.json')) as f:
            return json.load(f)

    def events(self):
        with open(os.path.join(self.tmp, 'events.csv'), newline='') as f:
            return [line for line in f.read().split('\r\n') if line][1:]

    # --- the file and the state machine

    def test_healthy_writes_health_json_and_no_events(self):
        h = self.step(n=3)
        self.assertEqual((h['state'], h['unhealthy_since'], h['reasons']), ('healthy', None, []))
        self.assertEqual(set(h['signals']), {'threads', 'probe_errors', 'writes', 'clock', 'power', 'disk'})
        self.assertEqual(self.events(), [])
        self.assertTrue(os.stat(os.path.join(self.tmp, 'health.json')).st_mode & 0o004)  # the web page's user can read it
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'health.json.tmp')))

    def test_one_odd_sample_does_not_flap(self):
        for bad in (True, False, True, False, False, True, False):
            self.assertEqual(self.step(bad=bad)['state'], 'healthy')
        self.assertEqual(self.events(), [])

    def test_unhealthy_after_two_bad_samples_and_healthy_after_four_good_ones(self):
        self.step()                                                      # 15 s: good
        self.step(bad=True)                                              # 30 s: first bad
        h = self.step(bad=True)                                          # 45 s: second bad -> unhealthy
        self.assertEqual((h['state'], h['reasons'], h['signals']['threads']['state']), ('unhealthy', ['probe-stalled'], 'unhealthy'))
        self.assertEqual(h['unhealthy_since'], linemon.iso(self.T0 + dt.timedelta(seconds=30)))
        self.assertEqual(self.events(), ['2026-10-02T12:00:30.000+02:00,monitor,unhealthy,,probe-stalled'])  # from the first bad sample
        for _ in range(3):
            self.assertEqual(self.step()['state'], 'unhealthy')           # 60, 75, 90 s: good, but not yet trusted
        self.assertEqual(self.step()['state'], 'healthy')                # 105 s: the fourth good sample
        self.assertEqual(self.events()[1], '2026-10-02T12:01:00.000+02:00,monitor,healthy,30,')   # first good sample; 30 s unhealthy

    def test_a_bad_sample_during_recovery_starts_the_count_again(self):
        self.step(bad=True, n=2)
        self.step(n=3)
        self.step(bad=True)
        self.assertEqual(self.step(n=3)['state'], 'unhealthy')
        self.assertEqual(self.step()['state'], 'healthy')

    def test_the_new_events_do_not_confuse_the_readers(self):
        import web
        self.mon.event(self.T0 - dt.timedelta(minutes=5), 'monitor', 'start', '', 'eth0')
        self.step(bad=True, n=2)
        self.step(n=4)
        self.assertEqual([r['event'] for r in analyze.load_events(self.tmp) if r['target'] == 'monitor'], ['start', 'unhealthy', 'healthy'])
        outages, periods = analyze.load_outages(self.tmp)
        self.assertEqual([k for k in outages if k != 'unhealthy'], [])    # no outage of any target, and not a new run
        self.assertEqual((len(outages['unhealthy']), len(periods)), (1, 1))
        (start, end, truncated), = outages['unhealthy']                   # but the period itself is known
        self.assertEqual((end - start).total_seconds(), 30)               # first bad sample (15 s) to first good one (45 s)
        self.assertFalse(truncated)
        self.assertEqual(len(web.status(self.tmp)['events']), 3)

    # --- one test per signal

    def test_stalled_thread(self):
        self.step()
        self.assertEqual(self.step(bad=True)['signals']['threads']['state'], 'unhealthy')
        self.assertIn('gateway', self.health()['signals']['threads']['value'])

    def test_a_slow_interval_is_not_a_stall(self):
        self.mon.args.interval = 60                                      # one probe a minute
        self.step()
        self.mon.beats['gateway'] = self.mon.mono() - 100                # 100 s is fine here: 3 x 60 + 5 = 185
        self.mon.health_step(t=self.T0)
        self.assertEqual(self.health()['signals']['threads']['state'], 'ok')

    def test_the_hook_thread_is_not_a_probe_thread(self):
        self.step()
        self.mon.beats['hook'] = self.mon.mono() - 1000
        self.assertEqual(self.step()['state'], 'healthy')

    def test_probe_errors_for_a_minute(self):
        self.mon.probe_error_times.append(self.mon.mono())
        self.assertEqual(self.step()['signals']['probe_errors']['state'], 'unhealthy')
        self.assertEqual(self.step(n=2)['signals']['probe_errors']['state'], 'unhealthy')   # 45 s: still counts
        self.assertEqual(self.step()['signals']['probe_errors']['state'], 'ok')              # 60 s: it has aged out

    def test_rows_waiting_to_be_written(self):
        self.mon.pending_events.append(['t', 'gateway', 'down', '', ''])
        h = self.step(n=2)
        self.assertEqual((h['state'], h['reasons']), ('unhealthy', ['write-failing']))

    def test_clock_step(self):
        self.step()
        self.wall_jump = 3600                                            # NTP puts the clock an hour forward
        h = self.step()
        self.assertEqual((h['signals']['clock']['state'], h['signals']['clock']['value']), ('unhealthy', 'stepped by +3600 s'))
        self.assertIn('timestamps around it are unreliable', self.err.getvalue())
        self.step(n=3)                                                   # unreliable for a minute after
        self.assertEqual(self.health()['state'], 'unhealthy')
        self.assertEqual(self.step()['signals']['clock']['state'], 'ok')  # no new jump: the reference moved on
        self.assertEqual([e.split(',')[1:] for e in self.events()][:2],
                         [['monitor', 'clock', '', 'stepped by +3600 s'], ['monitor', 'unhealthy', '', 'clock']])

    def test_a_little_slew_is_not_a_step(self):
        self.step()
        self.wall_jump = 1.5
        self.assertEqual(self.step()['signals']['clock']['state'], 'ok')

    def test_ntp_not_synchronised(self):
        self.step()                                                                  # synchronised once since the start
        self.ntp, self.mon.slow_at = 'no', None
        self.assertEqual(self.step()['signals']['clock']['state'], 'degraded')       # booting: not yet a problem
        self.step(n=38)                                                              # unsynchronised for 570 s
        self.assertEqual(self.health()['signals']['clock']['state'], 'degraded')
        self.assertEqual(self.step(n=2)['signals']['clock']['state'], 'degraded')    # exactly 600 s: still within the grace
        self.assertEqual(self.step()['signals']['clock']['state'], 'unhealthy')      # 615 s: past it
        self.ntp, self.mon.slow_at = 'yes', None                                     # read once a minute; force it here
        self.assertEqual(self.step()['signals']['clock']['state'], 'ok')
        self.ntp = ''                                                                # can't tell
        self.mon.slow_at = None
        self.assertEqual(self.step()['signals']['clock']['state'], 'degraded')

    def test_not_synchronised_since_the_start_is_unhealthy_at_once(self):
        # a Pi just after boot: its clock is the last saved time until NTP sets it (issue #109)
        self.ntp = 'no'
        h = self.step()
        self.assertEqual((h['signals']['clock']['state'], h['signals']['clock']['value']),
                         ('unhealthy', 'not synchronised since the start'))
        self.ntp, self.mon.slow_at = 'yes', None
        self.assertEqual(self.step()['signals']['clock']['state'], 'ok')

    def test_power(self):
        for raw, state, value in (('throttled=0x0', 'ok', 'ok'), ('throttled=0x1', 'unhealthy', 'under-voltage now'),
                                  ('throttled=0x4', 'degraded', 'throttled now'),
                                  ('throttled=0x50000', 'ok', 'under-voltage has occurred, throttling has occurred'),
                                  ('throttled=0x50005', 'unhealthy', 'under-voltage now, throttled now, under-voltage has occurred, throttling has occurred'),
                                  ('garbage', 'degraded', 'power status unreadable')):
            self.throttled, self.mon.slow_at = raw, None
            p = self.step()['signals']['power']
            self.assertEqual((p['state'], p['value']), (state, value), raw)
        self.throttled, self.mon.slow_at = '', None                       # not a Pi
        self.assertNotIn('power', self.step()['signals'])

    def test_disk(self):
        for free, state in ((20e9, 'ok'), (900e6, 'degraded'), (50e6, 'unhealthy')):
            self.free, self.mon.slow_at = free, None
            self.assertEqual(self.step()['signals']['disk']['state'], state, free)
        self.free, self.mon.slow_at = 2e9, None                           # plenty of megabytes but under 10 % of the card
        self.assertEqual(self.step()['signals']['disk']['state'], 'degraded')
        self.mon.limits.update(disk_warn=5000, disk_critical=3000)       # from linemon.conf
        self.free, self.mon.slow_at = 4e9, None
        self.assertEqual(self.step()['signals']['disk']['state'], 'degraded')

    def test_router_capture_problems_are_degraded_never_unhealthy(self):
        self.mon.args.hook = '/opt/x.py'
        self.mon.hook_alive = lambda: True
        self.assertEqual(self.step()['signals']['router_capture']['state'], 'ok')
        self.mon.hook_failures = 3
        h = self.step(n=4)
        self.assertEqual((h['state'], h['signals']['router_capture']['state']), ('degraded', 'degraded'))
        self.mon.hook_failures, self.mon.hook_alive = 0, lambda: False
        self.assertEqual(self.step()['signals']['router_capture']['value'], 'the capture thread has stopped')
        self.assertEqual(self.events(), [])                              # degraded is not written to events.csv

    def test_stopped_is_written_when_the_monitor_stops(self):
        self.step()
        self.mon.write_health(self.T0, {}, stopped=True)
        self.assertEqual(self.health()['state'], 'stopped')

    def test_run_samples_the_health_and_writes_stopped_at_the_end(self):
        mon = self.mon
        mon.supervise_every, mon.health_every = 0.05, 0.15
        mon.discover_hops, mon.log_path = lambda: False, lambda: None
        mon.probes = lambda: {'gateway': lambda: (True, 1.0, '192.168.1.1')}
        mon.wall, mon.mono = time.time, time.monotonic                    # the real clocks for this one
        th = threading.Thread(target=mon.run, daemon=True)
        th.start()
        time.sleep(0.9)
        while_running = self.health()
        mon.stop.set()
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertEqual(while_running['state'], 'healthy')
        self.assertEqual(while_running['signals']['threads']['value'], '2 threads running')  # gateway and maintenance
        self.assertEqual(self.health()['state'], 'stopped')
        self.assertEqual([r.split(',')[1:3] for r in self.events()], [['monitor', 'start'], ['monitor', 'stop']])

    def test_health_json_has_nothing_secret_in_it(self):
        self.mon.args.hook = '/opt/linemon/routers/secret-named-script.py'
        self.mon.hook_alive = lambda: True
        self.step()
        text = open(os.path.join(self.tmp, 'health.json')).read()
        for forbidden in ('secret', '192.168', self.tmp, 'password'):
            self.assertNotIn(forbidden, text)

    def test_an_unwritable_health_file_is_not_fatal(self):
        os.mkdir(os.path.join(self.tmp, 'health.json'))                  # in the way
        self.mon.health_step(t=self.T0)
        self.assertIn('cannot write health.json', self.err.getvalue())

    # --- settings

    def test_health_settings_from_linemon_conf(self):
        conf = os.path.join(self.tmp, 'linemon.conf')
        open(conf, 'w').write('[health]\nstall = 60\nclock_step = 5\ndisk_warn = 2000\ndisk_critical = 500\n')
        args, _, _ = linemon.parse_settings(['--config', conf])
        mon_args = types.SimpleNamespace(**vars(args))
        self.assertEqual((mon_args.health_stall, mon_args.health_clock_step, mon_args.health_disk_warn), (60, 5.0, 2000))
        for text, expect in (('[health]\nstall = 1\n', '--health-stall must be at least 5'),
                             ('[health]\ndisk_warn = 10\ndisk_critical = 20\n', 'must not be below')):
            open(conf, 'w').write(text)
            with self.assertRaises(linemon.ConfigError) as cm:
                linemon.parse_settings(['--config', conf])
            self.assertIn(expect, str(cm.exception))


class Watchdog(unittest.TestCase):
    """systemd restarts a monitor that hangs (issue #42)."""

    setUp = HealthSignals.setUp  # the same controlled monitor, without running HealthSignals' tests again

    def run_briefly(self):
        mon = self.mon
        sent = []
        mon.notify = sent.append
        mon.supervise_every, mon.health_every = 0.05, 0.15
        mon.discover_hops, mon.log_path = lambda: False, lambda: None
        mon.probes = lambda: {'gateway': lambda: (True, 1.0, '192.168.1.1')}
        mon.wall, mon.mono = time.time, time.monotonic
        th = threading.Thread(target=mon.run, daemon=True)
        th.start()
        time.sleep(0.5)
        mon.stop.set()
        th.join(10)
        self.assertFalse(th.is_alive())
        return sent

    def test_ready_then_watchdog_then_stopping(self):
        sent = self.run_briefly()
        self.assertEqual(sent[0], 'READY=1')
        self.assertEqual(sent[-1], 'STOPPING=1')
        self.assertGreater(sent.count('WATCHDOG=1'), 3)
        self.assertEqual(set(sent), {'READY=1', 'WATCHDOG=1', 'STOPPING=1'})

    def test_no_watchdog_while_a_thread_is_stalled(self):
        self.mon.stalled_threads = lambda mono: (30, {'gateway': 0}, ['gateway'])
        self.assertEqual(self.run_briefly(), ['READY=1', 'STOPPING=1'])

    def test_stalled_threads_leaves_out_the_router_capture(self):
        self.mon.beats = {'gateway': 5_000.0, 'maintenance': 5_000.0, 'hook': 0.0}
        self.assertEqual(self.mon.stalled_threads(5_010.0)[2], [])
        self.assertEqual(self.mon.stalled_threads(5_031.0)[2], ['gateway', 'maintenance'])

    def notify_socket(self, path):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        server.bind(path)
        server.settimeout(1)
        self.addCleanup(server.close)
        return server

    def test_sd_notify(self):
        d = tempfile.mkdtemp(dir='/tmp')  # short: socket paths are limited to about 100 bytes
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, 'notify')
        server = self.notify_socket(path)
        env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(env)))
        os.environ['NOTIFY_SOCKET'] = path
        self.assertTrue(linemon.sd_notify('WATCHDOG=1'))
        self.assertEqual(server.recv(64), b'WATCHDOG=1')
        os.environ['NOTIFY_SOCKET'] = path + '-gone'
        self.assertFalse(linemon.sd_notify('WATCHDOG=1'))                # no exception
        del os.environ['NOTIFY_SOCKET']
        self.assertFalse(linemon.sd_notify('WATCHDOG=1'))                # not run by systemd

    @unittest.skipUnless(sys.platform.startswith('linux'), 'abstract sockets are Linux only')
    def test_sd_notify_abstract_socket(self):
        name = f'linemon-test-{os.getpid()}'
        server = self.notify_socket('\0' + name)
        env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(env)))
        os.environ['NOTIFY_SOCKET'] = '@' + name
        self.assertTrue(linemon.sd_notify('READY=1'))
        self.assertEqual(server.recv(64), b'READY=1')


class RealReaders(unittest.TestCase):
    """The health readers that the other tests replace must work too: a NameError in one would
    silently stop the health check (found in review of #57)."""

    def test_the_real_readers_run(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        args = types.SimpleNamespace(iface='eth0', data=tmp, interval=1.0, threshold=3,
                                     hook=None, hook_during=30, hook_interval=300, hook_timeout=30)
        original = linemon.default_gateway
        linemon.default_gateway = lambda iface: '192.168.1.1'
        try:
            mon = linemon.Monitor(args)
        finally:
            linemon.default_gateway = original
        self.addCleanup(lambda: [f.close() for f in (mon.events_f, mon.minute_f) if f])
        free, total = mon.read_disk()
        self.assertTrue(0 < free <= total)
        self.assertIsInstance(mon.read_ntp(), str)          # '' where timedatectl doesn't exist
        self.assertIsInstance(mon.read_throttled(), str)    # '' off a Raspberry Pi
        signals = mon.collect_signals(time.time(), time.monotonic())   # with nothing replaced
        self.assertIn('disk', signals)
        mon.health_step()
        self.assertTrue(os.path.exists(os.path.join(tmp, 'health.json')))


class StaticChecks(unittest.TestCase):
    def test_no_module_uses_a_name_it_never_defines_or_imports(self):
        """A cheap stand-in for a linter (the project has no dependencies): names that are loaded but
        defined nowhere in the file, such as a missing import."""
        import ast
        import builtins
        for name in ('linemon.py', 'analyze.py', 'web.py', 'trim.py', 'report.py', 'speedtest.py', os.path.join('routers', 'zte_livebox.py'),
                     os.path.join('tools', 'pull.py'), os.path.join('tools', 'browse.py')):
            with open(os.path.join(ROOT, name)) as f:
                tree = ast.parse(f.read())
            defined = set(dir(builtins)) | {'__file__'}  # set in every module that is loaded from a file
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    defined.update((a.asname or a.name).split('.')[0] for a in node.names)
                elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    defined.add(node.name)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                    defined.add(node.id)
                elif isinstance(node, ast.arg):
                    defined.add(node.arg)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    defined.add(node.name)
            used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
            self.assertEqual(sorted(used - defined), [], name)


class HealthOnThePage(unittest.TestCase):
    """What the page may show of health.json (issue #43). The page has no login."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.now = dt.datetime.now().astimezone().replace(microsecond=0)
        with open(os.path.join(self.tmp, 'events.csv'), 'w') as f:
            f.write(f'time,target,event,duration_s,detail\n{(self.now - dt.timedelta(hours=1)).isoformat()},monitor,start,,eth0\n')
        with open(os.path.join(self.tmp, 'minute.csv'), 'w') as f:
            f.write(f'minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n{self.now.replace(second=0).isoformat()},link,60,0,,\n')

    def write(self, doc, age=5, raw=None):
        doc = dict(doc)
        doc.setdefault('time', (self.now - dt.timedelta(seconds=age)).isoformat())
        with open(os.path.join(self.tmp, 'health.json'), 'w') as f:
            f.write(raw if raw is not None else json.dumps(doc))

    def health(self):
        import web
        return web.status(self.tmp)['health']

    def test_no_file_means_no_health_data(self):
        self.assertIsNone(self.health())

    def test_healthy(self):
        self.write({'state': 'healthy', 'unhealthy_since': None, 'reasons': [],
                    'signals': {'disk': {'state': 'ok', 'value': '20,000 MB free'}, 'threads': {'state': 'ok', 'value': '8 threads running'}}})
        h = self.health()
        self.assertEqual((h['state'], h['reporting'], h['reasons'], h['unhealthy_since']), ('healthy', True, [], None))
        self.assertEqual([(x['name'], x['state'], x['value']) for x in h['signals']],           # in a fixed order, with labels
                         [('Measurement threads', 'ok', '8 threads running'), ('Disk space', 'ok', '20,000 MB free')])

    def test_unhealthy_reasons_are_fixed_sentences(self):
        since = (self.now - dt.timedelta(minutes=2)).isoformat()
        self.write({'state': 'unhealthy', 'unhealthy_since': since, 'reasons': ['clock', 'probe-stalled'],
                    'signals': {'clock': {'state': 'unhealthy', 'value': 'stepped by +3600 s'}}})
        h = self.health()
        self.assertEqual(h['state'], 'unhealthy')
        self.assertEqual(h['reasons'], ['the clock is unreliable', 'a measurement thread stopped making progress'])
        self.assertEqual(analyze.parse_time(h['unhealthy_since']), analyze.parse_time(since).replace(microsecond=0))
        self.assertEqual(h['signals'][0]['value'], 'stepped by +3600 s')

    def test_not_reporting_when_the_file_is_old_but_stopped_is_stopped(self):
        self.write({'state': 'healthy', 'signals': {}}, age=61)
        self.assertEqual((self.health()['state'], self.health()['reporting']), ('healthy', False))
        self.write({'state': 'healthy', 'signals': {}}, age=59)
        self.assertTrue(self.health()['reporting'])
        self.write({'state': 'stopped', 'signals': {}}, age=3600)       # a clean stop stays true however long ago
        self.assertEqual((self.health()['state'], self.health()['reporting']), ('stopped', True))

    def test_garbage_gives_unknown_and_never_an_error(self):
        for raw in ('not json', '[]', '{"state": "healthy"}', '{"time": "yesterday", "state": "healthy"}', '', 'null',
                    json.dumps({'time': self.now.isoformat(), 'state': 'on fire'}),
                    json.dumps({'time': 5, 'state': 'healthy'}), '{' * 30000):
            self.write({}, raw=raw)
            h = self.health()
            self.assertEqual((h['state'], h['reporting']), ('unknown', False), raw[:40])

    def test_nothing_unchecked_reaches_the_page(self):
        import web
        evil = {'state': 'unhealthy', 'unhealthy_since': 'garbage',
                'reasons': ['/etc/linemon/router.conf', 'Traceback (most recent call last)', 5, ['x'], 'clock'],
                'signals': {'threads': {'state': 'unhealthy', 'value': 'Traceback: /opt/linemon/linemon.py line 9'},
                            'disk': {'state': 'ok', 'value': '<script>alert(1)</script>'},
                            'clock': {'state': 'bogus', 'value': 'x'},
                            'router_capture': {'state': 'degraded', 'value': 'the router said: password=hunter2'},
                            'power': {'state': 'ok', 'value': 7},
                            'secrets': {'state': 'ok', 'value': 'x'}},
                'token': 'SECRET-TOKEN', 'extra': {'path': '/var/lib/linemon'}}
        self.write(evil)
        h = self.health()
        text = json.dumps(web.status(self.tmp))
        for forbidden in ('/etc/linemon', 'Traceback', '/opt/linemon', '<script>', 'hunter2', 'SECRET-TOKEN', '/var/lib', 'secrets'):
            self.assertNotIn(forbidden, text)
        self.assertEqual(h['reasons'], ['the clock is unreliable'])          # only the one known reason survived
        self.assertEqual([(x['name'], x['value']) for x in h['signals']],
                         [('Measurement threads', ''), ('Power and temperature', ''), ('Disk space', ''), ('Router capture', '')])  # fixed order
        self.assertIsNone(h['unhealthy_since'])

    def test_every_value_the_monitor_writes_survives_the_filter(self):
        """The filter must not blank legitimate text: run the real signal code and read it back through the page."""
        import web
        args = types.SimpleNamespace(iface='eth0', data=self.tmp, interval=1.0, threshold=3, hook='/opt/linemon/routers/x.py',
                                     hook_during=30, hook_interval=300, hook_timeout=30)
        original = linemon.default_gateway
        linemon.default_gateway = lambda iface: '192.168.1.1'
        try:
            mon = linemon.Monitor(args)
        finally:
            linemon.default_gateway = original
        self.addCleanup(lambda: [f.close() for f in (mon.events_f, mon.minute_f) if f])
        clock = {'elapsed': 0, 'jump': 0.0}
        mon.wall = lambda: 1e6 + clock['elapsed'] + clock['jump']
        mon.mono = lambda: 5e3 + clock['elapsed']
        seen = set()
        conditions = [
            dict(ntp='yes', thr='throttled=0x0', free=20e9, stalled=False, errors=0, rows=0, jump=0, hook=0, alive=True),
            dict(ntp='no', thr='throttled=0x50005', free=900e6, stalled=True, errors=2, rows=4, jump=3600, hook=3, alive=True),
            dict(ntp='', thr='garbage', free=50e6, stalled=False, errors=0, rows=0, jump=0, hook=0, alive=False),
        ]
        for c in conditions:
            clock['elapsed'] += 15
            clock['jump'] = c['jump']
            mon.read_ntp, mon.read_throttled, mon.read_disk = (lambda c=c: c['ntp']), (lambda c=c: c['thr']), (lambda c=c: (c['free'], 32e9))
            mon.slow_at = None
            mon.beats = {'gateway': mon.mono() - (100 if c['stalled'] else 0), '1.1.1.1': mon.mono(), 'maintenance': mon.mono()}
            mon.probe_error_times = [mon.mono()] * c['errors']
            mon.pending_events = [['t', 'x', 'down', '', '']] * c['rows']
            mon.hook_failures, mon.hook_alive = c['hook'], (lambda c=c: c['alive'])
            mon.health_step(t=self.now)
            for sig in web.read_health(self.tmp, self.now)['signals']:
                self.assertNotEqual(sig['value'], '', sig)                  # nothing the monitor says was blanked
                seen.add(sig['name'])
        self.assertEqual(seen, {label for _, label in web.HEALTH_SIGNALS})  # and every signal was exercised

    def test_through_the_real_api(self):
        import contextlib
        import io
        import urllib.request
        import web
        self.write({'state': 'degraded', 'signals': {'router_capture': {'state': 'degraded', 'value': '3 captures in a row reported an error'}}})
        web.Handler.data_dir = self.tmp
        server = ThreadingHTTPServer(('127.0.0.1', 0), web.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with contextlib.redirect_stderr(io.StringIO()):
            with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/api/status') as r:
                body = json.loads(r.read())
        self.assertEqual((body['health']['state'], body['health']['signals'][0]['name']), ('degraded', 'Router capture'))
        with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/') as r:
            page = r.read().decode()
        for needle in ('id="health-banner"', 'id="health-card"', 'Monitor health', 'Internet status uncertain'):
            self.assertIn(needle, page)

    def test_the_page_builds_health_with_text_not_html(self):
        import web
        start = web.PAGE.index("const hb = document.getElementById('health-banner')")
        script = web.PAGE[start:web.PAGE.index('// Each section is built off-screen')]
        self.assertNotIn('innerHTML', script)                              # everything shown goes in through textContent


class Versions(unittest.TestCase):
    """Evidence states the linemon version that produced it (spike #17)."""

    def version_in(self, text):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        if text is not None:
            with open(os.path.join(tmp, 'VERSION'), 'w') as f:
                f.write(text)
        return linemon.version(tmp), analyze.version(tmp)

    def test_read_from_the_installed_version_file(self):
        self.assertEqual(self.version_in('0.1.0-3-gabc1234\n'), ('0.1.0-3-gabc1234', '0.1.0-3-gabc1234'))
        self.assertEqual(self.version_in('v0.2.0\n')[0], '0.2.0')
        self.assertEqual(self.version_in('0.1.0 <b>/etc/x</b>\n')[0], '0.1.0betcxb')  # nothing a page would render
        self.assertEqual(self.version_in(None), ('unknown', 'unknown'))                 # never guessed

    def test_a_checkout_uses_git(self):
        if not shutil.which('git') or not os.path.isdir(os.path.join(ROOT, '.git')):
            self.skipTest('needs a git checkout')
        import subprocess
        described = subprocess.run(['git', '-C', ROOT, 'describe', '--tags', '--always', '--dirty'],
                                   capture_output=True, text=True).stdout.strip().removeprefix('v')
        self.assertEqual(linemon.version(ROOT), described)

    def test_the_monitor_start_row_and_the_page_carry_it(self):
        import web
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        args = types.SimpleNamespace(iface='eth0', data=tmp, interval=1.0, threshold=3,
                                     hook=None, hook_during=30, hook_interval=300, hook_timeout=30)
        original = linemon.default_gateway
        linemon.default_gateway = lambda iface: '192.0.2.1'
        try:
            mon = linemon.Monitor(args)
        finally:
            linemon.default_gateway = original
        self.addCleanup(lambda: [f.close() for f in (mon.events_f, mon.minute_f) if f])
        mon.discover_hops, mon.log_path, mon.probes = (lambda: False), (lambda: None), (lambda: {})
        mon.notify = lambda message: None
        mon.supervise_every = 0.05
        th = threading.Thread(target=mon.run, daemon=True)
        th.start()
        time.sleep(0.2)
        mon.stop.set()
        th.join(5)
        with open(os.path.join(tmp, 'events.csv')) as f:
            start = next(line for line in f if ',monitor,start,' in line)
        self.assertIn(f'version={linemon.version()}', start)
        self.assertEqual(web.status(tmp)['version'], analyze.version())

    def test_version_needs_no_settings(self):
        """/etc/linemon is root-only on the Pi, so --version must answer before reading it."""
        import subprocess
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        unreadable = os.path.join(tmp, 'linemon.conf')
        with open(unreadable, 'w') as f:
            f.write('[monitor]\nthreshold = nope\n')                         # would fail if it were read
        r = subprocess.run([sys.executable, os.path.join(ROOT, 'linemon.py'), '--config', unreadable, '--version'],
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, f'linemon {linemon.version()}'), r.stderr)

    def test_install_writes_the_exact_version(self):
        with open(os.path.join(ROOT, 'install.sh')) as f:
            script = f.read()
        self.assertIn('safe.directory', script)          # git as root in a user's clone
        self.assertIn('> /opt/linemon/VERSION', script)
        self.assertLess(script.index('install -m 755 linemon.py'), script.index('> /opt/linemon/VERSION'))


class Report(unittest.TestCase):
    """The evidence report for a period (spike #10): the analyzer's figures, in English or Spanish."""

    TZ = dt.timezone(dt.timedelta(hours=2))

    def at(self, minute, second=0):
        return dt.datetime(2026, 10, 5, 20, minute, second, tzinfo=self.TZ)

    def setUp(self):
        import report
        self.report = report
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        with open(os.path.join(self.tmp, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\n')
            f.write(f'{self.at(0).isoformat()},monitor,start,,\n')
            for t, kind in ((self.at(10), 'down'), (self.at(12, 30), 'up')):
                for h in analyze.INTERNET_HOSTS + ['isp_hop1']:
                    f.write(f'{t.isoformat()},{h},{kind},,\n')
        with open(os.path.join(self.tmp, 'minute.csv'), 'w') as f:
            f.write('minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n')
            f.writelines(f'{self.at(m).isoformat()},link,60,0,,\n' for m in range(60))
        with open(os.path.join(self.tmp, 'captures.jsonl'), 'w') as f:
            f.write(json.dumps({'time': self.at(10, 5).isoformat(), 'reason': 'outage-start', 'ok': False,
                                'summary': 'fibre O2 standby · signal OK · no IP <script>x</script>'}) + '\n')

    def render(self, lang='en', lo=0, hi=60):
        return self.report.render(self.tmp, self.at(lo), self.at(hi - 1, 59) + dt.timedelta(seconds=1), lang,
                                  now=self.at(59) + dt.timedelta(hours=1))

    def test_the_figures_are_the_analyzers(self):
        page = self.render()
        a = analyze.availability(self.tmp, self.at(0), self.at(59) + dt.timedelta(minutes=1), self.at(59) + dt.timedelta(hours=1))
        self.assertIn(f'{100 * a["availability"]:.4f} %', page)
        self.assertIn('<td>1</td>', page)                                        # one outage
        self.assertIn('2 min 30 s', page)
        self.assertIn('first ISP hop unreachable (access network)', page)
        self.assertIn(f'linemon {analyze.version()}', page)
        self.assertNotIn('<script>', page)                                       # router text is escaped
        self.assertIn('&lt;script&gt;', page)

    def test_time_in_each_router_state(self):
        """Summed over the outages: here one capture 5 s into a 150 s outage, so 145 s in that state and
        5 s not known."""
        page = self.render()
        self.assertIn('What the ISP router reported during these outages', page)
        self.assertRegex(page, r'no IP &lt;script&gt;x&lt;/script&gt;</td><td class="num nw">2 min 25 s</td><td class="num">96.7 %')
        self.assertRegex(page, r'not known \(before the first capture.*?</td><td class="num nw">5 s</td><td class="num">3.3 %')

    def test_router_states_never_run_backwards(self):
        """A capture in the slack after the outage ended counts at its end, not as a negative interval (review of #88)."""
        caps = [{'time': self.at(10, 5), 'reason': 'outage-start', 'summary': 'A'},
                {'time': self.at(12, 33), 'reason': 'outage-ongoing', 'summary': 'B'}]
        states, _ = analyze.router_states(caps, self.at(10), self.at(12, 30))
        self.assertEqual([(x, (u - f).total_seconds()) for x, f, u in states], [('A', 145.0), ('B', 0.0)])

    def test_all_captures_failed_is_shown_as_not_known(self):
        with open(os.path.join(self.tmp, 'captures.jsonl'), 'w') as f:
            f.write(json.dumps({'time': self.at(10, 5).isoformat(), 'reason': 'outage-start', 'error': 'router not reachable'}) + '\n')
        page = self.render()
        self.assertRegex(page, r'not known \(before the first capture.*?</td><td class="num nw">2 min 30 s</td><td class="num">100.0 %')

    def test_spanish(self):
        page = self.render('es')
        self.assertIn('Informe de cortes', page)
        self.assertIn('fibra O2 standby · señal OK · sin IP', page)
        self.assertIn('primer router del operador inaccesible', page)
        self.assertRegex(page, r'\d+,\d{4} %')                                  # a decimal comma

    def test_a_period_without_outages(self):
        page = self.render(lo=30, hi=60)
        self.assertIn('No internet outages in this period.', page)
        self.assertIn('100.0000 %', page)


class StatusCache(unittest.TestCase):
    """/api/status is worked out once per data change and 10 s, however many pages are open."""

    def setUp(self):
        import web
        self.web = web
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        with open(os.path.join(self.tmp, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\n')
        self.calls, self.t = 0, 1000.0
        saved = (web.status, web.clock)
        self.addCleanup(lambda: (setattr(web, 'status', saved[0]), setattr(web, 'clock', saved[1]),
                                 web._cache.update(key=None, at=None, body=None)))
        web._cache.update(key=None, at=None, body=None)
        web.clock = lambda: self.t

        def status(data_dir):
            self.calls += 1
            return {'n': self.calls}
        web.status = status

    def body(self):
        return json.loads(self.web.status_body(self.tmp))['n']

    def test_shared_until_a_file_changes(self):
        self.assertEqual([self.body(), self.body()], [1, 1])
        self.t += 9
        self.assertEqual(self.body(), 1)
        with open(os.path.join(self.tmp, 'health.json'), 'w') as f:  # the monitor wrote something
            f.write('{}')
        self.assertEqual(self.body(), 2)

    def test_never_kept_longer_than_the_max_age(self):
        """A monitor that has stopped writes nothing, and the page must still notice in time."""
        self.assertEqual(self.body(), 1)
        self.t += self.web.CACHE_MAX_AGE
        self.assertEqual(self.body(), 2)

    def test_an_error_is_not_kept(self):
        def broken(data_dir):
            raise ValueError('boom')
        working, self.web.status = self.web.status, broken
        with self.assertRaises(ValueError):
            self.web.status_body(self.tmp)
        self.web.status = working
        self.assertEqual(self.body(), 1)

    def test_requests_at_the_same_time_share_one_answer(self):
        working = self.web.status

        def slow(data_dir):
            time.sleep(0.2)
            return working(data_dir)
        self.web.status = slow
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.body())) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(5)
        self.assertEqual((results, self.calls), ([1, 1, 1, 1], 1))


class PageScript(unittest.TestCase):
    """The page's own JavaScript, run in a fake DOM with Node (skipped where Node isn't installed): the
    banners and the health card for each state of health.json (issue #43)."""

    @classmethod
    def setUpClass(cls):
        import re
        import shutil as sh
        import web
        cls.node = sh.which('node')
        cls.script = re.search(r'<script>(.*?)</script>', web.PAGE, re.S).group(1)

    def setUp(self):
        if not self.node:
            self.skipTest('node is not installed')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.now = dt.datetime.now().astimezone().replace(microsecond=0)
        with open(os.path.join(self.tmp, 'events.csv'), 'w') as f:
            f.write(f'time,target,event,duration_s,detail\n{(self.now - dt.timedelta(hours=1)).isoformat()},monitor,start,,eth0\n')
        with open(os.path.join(self.tmp, 'minute.csv'), 'w') as f:
            f.write(f'minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n{self.now.replace(second=0).isoformat()},link,60,0,,\n')

    def page(self, doc=None, raw=None):
        import subprocess
        import web
        path = os.path.join(self.tmp, 'health.json')
        if doc is not None or raw is not None:
            with open(path, 'w') as f:
                f.write(raw if raw is not None else json.dumps(dict({'time': self.now.isoformat()}, **doc)))
        with open(os.path.join(self.tmp, 'status.json'), 'w') as f:
            json.dump(web.status(self.tmp), f)
        with open(os.path.join(self.tmp, 'script.js'), 'w') as f:
            f.write(self.script)
        r = subprocess.run([self.node, os.path.join(ROOT, 'tests', 'page_harness.js'), os.path.join(self.tmp, 'script.js'),
                            os.path.join(self.tmp, 'status.json')], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout)

    def test_no_health_file_shows_nothing_about_health(self):
        out = self.page()
        self.assertEqual((out['banner'], out['healthBanner'][0], out['card']), (['banner ok', 'Internet OK'], True, True))

    def test_healthy(self):
        out = self.page({'state': 'healthy', 'reasons': [], 'signals': {'disk': {'state': 'ok', 'value': '20,000 MB free'}}})
        self.assertEqual((out['banner'][1], out['healthBanner'][0], out['card'], out['pill'], out['rows']),
                         ('Internet OK', True, False, ['healthy', 'pill ok'], 1))

    def test_unhealthy_makes_the_internet_status_uncertain(self):
        out = self.page({'state': 'unhealthy', 'unhealthy_since': (self.now - dt.timedelta(minutes=3)).isoformat(),
                         'reasons': ['clock', 'disk'], 'signals': {'clock': {'state': 'unhealthy', 'value': 'stepped by +3600 s'}}})
        self.assertEqual(out['banner'], ['banner warn', "Internet status uncertain: the monitor can't trust its own measurements right now"])
        self.assertEqual(out['healthBanner'][:2], [False, 'banner sub bad'])
        self.assertIn('the clock is unreliable; the disk is nearly full', out['healthBanner'][2])
        self.assertEqual(out['pill'], ['unhealthy', 'pill bad'])

    def test_degraded_names_what_is_degraded_and_keeps_the_internet_status(self):
        out = self.page({'state': 'degraded', 'reasons': [], 'signals': {
            'router_capture': {'state': 'degraded', 'value': '3 captures in a row reported an error'}, 'disk': {'state': 'ok', 'value': '5 MB free'}}})
        self.assertEqual(out['banner'][1], 'Internet OK')
        self.assertEqual(out['healthBanner'][1:], ['banner sub warn', 'Worth a look: Router capture (3 captures in a row reported an error).'])

    def test_not_reporting_and_stopped_and_unreadable(self):
        out = self.page({'state': 'healthy', 'signals': {}, 'time': (self.now - dt.timedelta(minutes=5)).isoformat()})
        self.assertIn('The monitor is not reporting its health (last at', out['healthBanner'][2])
        self.assertEqual(out['pill'][0], 'not reporting')
        out = self.page({'state': 'stopped', 'signals': {}, 'time': (self.now - dt.timedelta(hours=2)).isoformat()})
        self.assertIn('linemon stopped at', out['healthBanner'][2])
        out = self.page(raw='not json')
        self.assertEqual((out['healthBanner'][2], out['meta']), ('The monitor is not reporting its health.', 'No readable health report.'))

    def test_quality_card(self):
        self.assertTrue(self.page()['quality'][0])  # hidden while there is nothing to show
        with open(os.path.join(self.tmp, 'minute.csv'), 'a') as f:
            for k in range(30, 0, -1):
                minute = (self.now.replace(second=0) - dt.timedelta(minutes=k)).isoformat()
                for target, rtt in (('gateway', 0.5), ('1.1.1.1', 8.0), ('8.8.8.8', 9.0), ('9.9.9.9', 9.0)):
                    f.write(f'{minute},{target},60,{int(k == 9 and target != "gateway")},{rtt},{rtt + 1}\n')
        import web
        web._quality_memo.clear()
        hidden, head, rows, meta = self.page()['quality']
        self.assertEqual((hidden, head), (False, ['', 'Last 24 h', 'Last 7 days']))
        self.assertEqual(rows[:5], [
            'ISP router|0.5 / 0.5 ms|0.5 / 0.5 ms', 'ISP hop 1|not measured|not measured',
            'Internet (1.1.1.1)|8.0 / 8.0 ms|8.0 / 8.0 ms', 'Short loss, internet|1 minute|1 minute',
            'Short loss, ISP hop 1 only|not measured|not measured'])
        self.assertRegex(rows[5], r'^Short loss judged on\|30 of 1.?440 min\|30 of 10.?080 min$')
        self.assertIn('Worked out at ', meta)

    def test_speed_tests_card(self):
        self.assertTrue(self.page()['speed'][0])  # hidden without tests
        t = (self.now - dt.timedelta(minutes=30)).isoformat()
        url = 'https://www.speedtest.net/result/c/' + '0' * 8 + '-0000-0000-0000-' + '0' * 12
        with open(os.path.join(self.tmp, analyze.SPEEDTESTS), 'w') as f:
            f.write(json.dumps({'time': t, 'event': 'start', 'trigger': 'timer'}) + '\n')
            f.write(json.dumps({'time': t, 'event': 'result', 'start': t, 'trigger': 'timer', 'down_mbps': 940.8, 'up_mbps': 932.2,
                                'ping_ms': 2.9, 'jitter_ms': 0.3, 'loaded_down_ms': 10.2, 'loaded_up_ms': 4.1, 'loss_pct': None,
                                'server_id': 1, 'server': 'Example, Madrid', 'url': url}) + '\n')
            f.write(json.dumps({'time': self.now.isoformat(), 'event': 'skipped', 'trigger': 'manual', 'reason': 'internet down'}) + '\n')
        hidden, latest, rows = self.page()['speed']
        self.assertFalse(hidden)
        self.assertIn('940.8 Mbit/s down, 932.2 Mbit/s up, ping 2.9 ms, loss not measured', latest)
        self.assertIn('skipped: internet down', rows[0])
        self.assertIn('(by hand)', rows[0])
        self.assertTrue(rows[1].endswith(f'|[{url}]'), rows[1])  # the link, made by the script
        tile = self.page()['targets'][-1]
        self.assertEqual(tile[0], 'tile stale')  # the last try was skipped
        self.assertIn('941↓ / 932↑ Mbit/s · 2.9 ms · loss n/a · 30 min ago · last try skipped: internet down', tile[1])
        self.assertIn(url, tile[1])


class Quality(unittest.TestCase):
    """Line quality between outages: only clean minutes count (issue #103)."""
    NOW = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.timezone.utc)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.events, self.changes = [(self.ago(days=30), 'monitor', 'start')], {}

    def ago(self, **kw):
        return self.NOW - dt.timedelta(**kw)

    def quality(self, hours=3, now=None, skip=()):
        """Windows by name, for `hours` of steady minutes with self.changes {(minutes ago, target): (sent, lost, rtt)}."""
        with open(os.path.join(self.tmp, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\n')
            f.writelines(f'{t.isoformat()},{target},{event},,{"".join(detail)}\n' for t, target, event, *detail in sorted(self.events))
        base = {'gateway': 1.0, 'isp_hop1': 5.0, '1.1.1.1': 8.0, '8.8.8.8': 9.0, '9.9.9.9': 9.0}
        with open(os.path.join(self.tmp, 'minute.csv'), 'w') as f:
            f.write('minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n')
            for k in range(hours * 60, 0, -1):
                for target, rtt in base.items():
                    if target not in skip:
                        sent, lost, rtt = self.changes.get((k, target), (60, 0, rtt))
                        f.write(f'{self.ago(minutes=k).isoformat()},{target},{sent},{lost},{rtt},{rtt}\n')
        periods = analyze.load_outages(self.tmp)[1]
        return {w['window']: w for w in analyze.quality(self.tmp, now or self.NOW, periods[0][0])}

    def lose(self, minute, *targets):
        for target in targets:
            self.changes[(minute, target)] = (60, 1, 8.0)

    def test_typical_and_slow_per_window(self):
        for k in range(1, 11):  # 10 of the last 60 minutes are slow: above 5 % of the day, below it in the week
            self.changes[(k, 'isp_hop1')] = (60, 0, 50.0)
        w = self.quality(hours=1)['24 h']
        self.assertEqual([(x['target'], x['typical_ms'], x['slow_ms']) for x in w['layers']],
                         [('gateway', 1.0, 1.0), ('isp_hop1', 5.0, 50.0), ('1.1.1.1', 8.0, 8.0)])
        self.assertEqual((w['minutes'], w['of']), (60, 1440))
        w = self.quality(hours=100)
        self.assertEqual([w[k]['layers'][1]['slow_ms'] for k in ('24 h', '7 days')], [5.0, 5.0])
        self.assertEqual([w[k]['minutes'] for k in ('24 h', '7 days')], [1440, 6000])

    def test_short_loss_needs_two_hosts_and_hop_loss_is_apart(self):
        self.lose(10, '1.1.1.1')                          # one host alone: that host
        self.lose(20, '1.1.1.1', '9.9.9.9')
        self.lose(30, *analyze.INTERNET_HOSTS, 'isp_hop1')  # counted once, as internet
        self.lose(40, 'isp_hop1')
        self.lose(50, 'isp_hop1', '8.8.8.8')
        w = self.quality()['24 h']
        self.assertEqual((w['loss_internet'], w['loss_hop_only'], w['minutes']), (2, 2, 180))

    def test_minutes_with_an_outage_do_not_count(self):
        """Every minute an outage touches is left out, or its lost probes would count as bad quality too."""
        for host in analyze.INTERNET_HOSTS:
            self.events += [(self.ago(minutes=20, seconds=-50), host, 'down'), (self.ago(minutes=18, seconds=-5), host, 'up')]
            for k in (20, 19, 18):
                self.changes[(k, host)] = (60, 10, 900.0)
        self.lose(20, 'isp_hop1')  # the hop lost too few probes to be down itself
        w = self.quality()['24 h']
        self.assertEqual((w['loss_internet'], w['loss_hop_only'], w['minutes']), (0, 0, 177))
        self.assertEqual(w['layers'][2]['slow_ms'], 8.0)

    def test_an_ongoing_outage_and_an_unhealthy_monitor_do_not_count(self):
        self.events += [(self.ago(minutes=5), host, 'down') for host in analyze.INTERNET_HOSTS]
        self.events += [(self.ago(minutes=100), 'monitor', 'unhealthy'), (self.ago(minutes=90), 'monitor', 'healthy')]
        self.lose(95, *analyze.INTERNET_HOSTS)
        self.lose(3, *analyze.INTERNET_HOSTS)
        w = self.quality()['24 h']
        self.assertEqual((w['loss_internet'], w['minutes']), (0, 165))

    def test_partial_minutes_and_damaged_lines_do_not_count(self):
        self.changes[(7, '1.1.1.1')] = (54, 3, 700.0)
        self.assertEqual(self.quality()['24 h']['minutes'], 179)
        with open(os.path.join(self.tmp, 'minute.csv'), 'a') as f:
            f.write(f'{self.ago(minutes=1).isoformat()},1.1.1.1,6')  # cut short by a power cut
        periods = analyze.load_outages(self.tmp)[1]
        self.assertEqual(analyze.quality(self.tmp, self.NOW, periods[0][0])[0]['minutes'], 179)

    def test_only_since_the_monitoring_began_here(self):
        self.events = [(self.ago(minutes=60), 'monitor', 'start')]
        self.lose(90, *analyze.INTERNET_HOSTS)
        w = self.quality()['7 days']
        self.assertEqual((w['minutes'], w['loss_internet']), (60, 0))

    def test_what_was_down_or_unhealthy_when_the_router_changed_does_not_count(self):
        """The summary drops what began behind the previous router; its lost probes must not turn into short loss."""
        self.events += [(self.ago(minutes=70), host, 'down') for host in analyze.INTERNET_HOSTS]
        self.events += [(self.ago(minutes=65), 'monitor', 'unhealthy'), (self.ago(minutes=40), 'monitor', 'healthy')]
        self.events += [(self.ago(minutes=50), host, 'up') for host in analyze.INTERNET_HOSTS]
        self.events[0] += ('eth0 gateway=192.168.1.1',)
        self.events.append((self.ago(minutes=60), 'monitor', 'gateway', '192.168.1.1 -> 10.0.0.1'))
        for k in range(70, 50, -1):
            for host in analyze.INTERNET_HOSTS:
                self.changes[(k, host)] = (60, 60, '')
        self.lose(45, *analyze.INTERNET_HOSTS)  # while unhealthy
        w = self.quality()['24 h']
        self.assertEqual((w['minutes'], w['loss_internet']), (40, 0))

    def test_slow_is_never_above_what_was_measured(self):
        self.events = [(self.ago(minutes=2), 'monitor', 'start')]
        self.changes = {(2, 'gateway'): (60, 0, 10.0), (1, 'gateway'): (60, 0, 20.0)}
        self.assertEqual(self.quality()['24 h']['layers'][0]['slow_ms'], 20.0)

    def test_not_measured_is_not_zero(self):
        w = self.quality(skip=('isp_hop1',))['24 h']
        self.assertEqual((w['loss_internet'], w['loss_hop_only'], w['layers'][1]['typical_ms']), (0, None, None))
        w = self.quality(now=self.NOW + dt.timedelta(days=2))['24 h']  # the monitor stopped two days ago
        self.assertEqual((w['loss_internet'], w['loss_hop_only'], w['minutes'], w['layers'][0]['typical_ms']), (None, None, 0, None))
        os.remove(os.path.join(self.tmp, 'minute.csv'))
        self.assertEqual(analyze.quality(self.tmp, self.NOW, self.ago(days=30))[1]['minutes'], 0)

    def test_the_page_keeps_the_figures_for_five_minutes(self):
        import web
        self.quality()
        calls, t = [], [1000.0]
        saved = (analyze.quality, web.clock)
        self.addCleanup(lambda: (setattr(analyze, 'quality', saved[0]), setattr(web, 'clock', saved[1]), web._quality_memo.clear()))
        web._quality_memo.clear()
        analyze.quality, web.clock = lambda *a: calls.append(a) or [], lambda: t[0]
        since = self.ago(days=1)
        ask = lambda since=since: (web.quality(self.tmp, self.NOW, since), len(calls))[1]  # noqa: E731
        self.assertEqual([ask(), ask()], [1, 1])
        t[0] += web.QUALITY_MAX_AGE
        self.assertEqual(ask(), 2)
        self.assertEqual(ask(self.ago(hours=1)), 3)  # another router: the monitoring began anew
        path = os.path.join(self.tmp, 'minute.csv')
        shutil.copy(path, path + '.new')
        os.replace(path + '.new', path)               # as trim.py does
        self.assertEqual(ask(self.ago(hours=1)), 4)


class PathClassification(unittest.TestCase):
    """Which layer an internet outage is blamed on. The ISP hops are rate-limited, so a short blip
    isn't enough (found on a real line: 870 hop-1 blips in 65 hours, 41 of 41 outages blamed on hop 1)."""

    TZ = dt.timezone(dt.timedelta(hours=2))
    ACCESS = 'first ISP hop unreachable (access network)'
    SECOND = 'second ISP hop unreachable'
    BEYOND = 'beyond the ISP hops (router and first hops answered)'

    def at(self, seconds):
        return dt.datetime(2026, 8, 3, 10, 0, tzinfo=self.TZ) + dt.timedelta(seconds=seconds)

    def outages(self, **layers):
        return {name: [(self.at(s), self.at(e) if e is not None else None, e is None) for s, e in ivs]
                for name, ivs in layers.items()}

    def classify(self, start=0, end=600, **layers):
        return analyze.classify(self.at(start), self.at(end), self.outages(**layers))

    def test_a_short_hop_blip_is_not_blamed(self):
        self.assertEqual(self.classify(isp_hop1=[(100, 103)]), self.BEYOND)         # 3 s of a 600 s outage
        self.assertEqual(self.classify(isp_hop1=[(0, 120), (300, 330)]), self.BEYOND)  # 150 s: a quarter

    def test_a_hop_down_for_most_of_the_outage_is_blamed(self):
        self.assertEqual(self.classify(isp_hop1=[(0, 300)]), self.ACCESS)               # exactly half counts
        self.assertEqual(self.classify(isp_hop1=[(-60, 480)]), self.ACCESS)             # started before, covers 80 %
        self.assertEqual(self.classify(isp_hop1=[(100, 200), (250, 600)]), self.ACCESS)  # in two pieces: 450 s
        self.assertEqual(self.classify(isp_hop1=[(200, None)]), self.ACCESS)            # still down at the end of the data

    def test_the_second_hop_when_the_first_was_only_a_blip(self):
        self.assertEqual(self.classify(isp_hop1=[(10, 14)], isp_hop2=[(0, 580)]), self.SECOND)

    def test_the_cable_and_the_router_are_blamed_if_down_when_it_began(self):
        self.assertEqual(self.classify(link=[(-2, 30)], isp_hop1=[(0, 600)]), 'monitor cable/port down')  # 2 s before
        self.assertEqual(self.classify(gateway=[(0, 600)], isp_hop1=[(0, 600)]), 'ISP router not responding')  # same time
        self.assertEqual(self.classify(gateway=[(5, 20)], isp_hop1=[(0, 600)]), 'ISP router not responding')   # tolerance
        self.assertEqual(self.classify(gateway=[(-300, None)]), 'ISP router not responding')  # down long before, still down

    def test_the_cable_or_router_going_down_later_is_not_blamed(self):
        self.assertEqual(self.classify(link=[(300, 304)], isp_hop1=[(0, 600)]), self.ACCESS)
        self.assertEqual(self.classify(gateway=[(599, 603)], isp_hop1=[(0, 600)]), self.ACCESS)
        self.assertEqual(self.classify(gateway=[(6, 20)]), self.BEYOND)                  # just past the tolerance
        self.assertEqual(self.classify(gateway=[(700, 710)]), self.BEYOND)               # no overlap at all
        self.assertEqual(self.classify(gateway=[(-60, -10)]), self.BEYOND)               # over before it began

    def test_the_morning_of_06_10(self):
        """Internet down 07:57:16-08:13:21 with the fibre unregistered; the router was restarted at 08:11:50."""
        t = lambda hms: dt.datetime.fromisoformat(f'2026-10-06T{hms}+02:00')
        outages = {'link': [(t('08:11:51'), t('08:12:57'), False)],
                   'gateway': [(t('08:11:50'), t('08:12:58'), False)],
                   'isp_hop1': [(t('07:57:16'), t('08:13:21'), False)]}
        start, end = t('07:57:16'), t('08:13:21')
        self.assertEqual(analyze.classify(start, end, outages), self.ACCESS)
        self.assertEqual(analyze.describe_during(analyze.during(start, end, outages)),
                         'ISP router not responding 08:11:50-08:12:58; cable link down 08:11:51-08:12:57')

    def test_during_lists_only_what_began_after_the_start(self):
        outages = self.outages(link=[(-2, 30)], gateway=[(200, None)])
        events = analyze.during(self.at(0), self.at(600), outages)
        self.assertEqual([(label, s) for label, s, _ in events], [('ISP router not responding', self.at(200))])
        self.assertIn('still down', analyze.describe_during(events))
        self.assertEqual(analyze.during(self.at(0), self.at(600), self.outages(gateway=[(700, 710)])), [])

    def test_during_matches_a_linear_scan(self):
        """during() bisects on the starts (issue #102); it must find what the old scan of every outage found."""
        import random
        rnd = random.Random(102)

        def series(n):
            t, out = 0, []
            for _ in range(n):
                t += rnd.randint(1, 300)
                length = rnd.randint(1, 120)
                out.append((t, t + length))
                t += length
            return out
        link, gateway = series(300), series(300)
        gateway[-1] = (gateway[-1][0], None)  # still down at the end of the data
        outages = self.outages(link=link, gateway=gateway)

        def linear(start, end):
            latest = start + dt.timedelta(seconds=analyze.START_TOLERANCE_S)
            found = [(label, s, e) for target, label in analyze.DURING_LABELS.items()
                     for s, e, _ in outages.get(target, []) if latest < s <= end]
            return sorted(found, key=lambda x: x[1])
        for _ in range(500):
            a = rnd.randint(-100, 60000)
            b = a + rnd.choice([0, 3, 5, 6, 60, 900, 20000])
            self.assertEqual(analyze.during(self.at(a), self.at(b), outages), linear(self.at(a), self.at(b)), (a, b))
        # the edges: a start exactly at the tolerance is left out, one exactly at the end is in
        s0 = link[10][0]
        self.assertNotIn(('cable link down', self.at(s0)),
                         [(lab, s) for lab, s, _ in analyze.during(self.at(s0 - analyze.START_TOLERANCE_S), self.at(s0 + 1), outages)])
        self.assertIn(('cable link down', self.at(s0)),
                      [(lab, s) for lab, s, _ in analyze.during(self.at(s0 - 100), self.at(s0), outages)])

    def test_nothing_down_is_beyond_the_hops(self):
        self.assertEqual(self.classify(), self.BEYOND)

    def test_the_real_pattern_of_noisy_hop_one(self):
        """A hop-1 blip of 3 s every 270 s, against 78 s outages at many offsets: none is blamed on hop 1."""
        blips = [(t, t + 3) for t in range(0, 20000, 270)]
        wrong = [off for off in range(0, 20000, 37)
                 if analyze.classify(self.at(off), self.at(off + 78), self.outages(isp_hop1=blips)) == self.ACCESS]
        self.assertEqual(wrong, [])
        # and when hop 1 really is down for the length of the outage, it is
        real = sorted(blips + [(5000, 5080)])  # in time order, as load_outages gives them
        self.assertEqual(analyze.classify(self.at(5000), self.at(5078), self.outages(isp_hop1=real)), self.ACCESS)

    def test_a_targets_outages_are_in_time_order_and_never_overlap(self):
        """classify() finds a hop's outages by bisection, which relies on this. Messy input: a row written
        twice, a crash with outages open, an outage open at the end."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        rows = [(0, 'monitor', 'start'), (10, 'isp_hop1', 'down'), (13, 'isp_hop1', 'up'),
                (20, 'isp_hop1', 'down'), (20, 'isp_hop1', 'down'),            # written twice after a failed write
                (25, 'isp_hop1', 'up'), (25, 'isp_hop1', 'up'), (40, 'isp_hop1', 'down'),
                (60, 'monitor', 'start'),                                      # crash with hop 1 still down
                (70, 'isp_hop1', 'down'), (75, 'isp_hop1', 'up'), (90, 'isp_hop1', 'down')]  # open at the end
        with open(os.path.join(tmp, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\n')
            f.writelines(f'{self.at(t).isoformat()},{target},{kind},,\n' for t, target, kind in rows)
        hop = analyze.load_outages(tmp)[0]['isp_hop1']
        for (s1, e1, _), (s2, e2, _) in zip(hop, hop[1:]):
            self.assertLessEqual(s1, e1)
            self.assertLessEqual(e1, s2)
        self.assertEqual([(s, e) for s, e, _ in hop][-1], (self.at(90), None))
        # and bisection finds the same as a scan, at every offset
        for off in range(0, 100, 3):
            lo, hi = self.at(off), self.at(off + 7)
            scan = [(s, e or hi) for s, e, _ in hop if (e or hi) >= lo and s <= hi]
            self.assertEqual(analyze._overlapping(hop, lo, hi), scan, off)

    def test_the_page_uses_the_same_rule(self):
        import web
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        now = dt.datetime.now().astimezone().replace(microsecond=0)
        t = lambda sec: (now - dt.timedelta(minutes=30) + dt.timedelta(seconds=sec)).isoformat(timespec='milliseconds')
        rows = [f'{t(0)},monitor,start,,eth0']
        rows += [f'{t(100)},isp_hop1,down,,x', f'{t(103)},isp_hop1,up,3,x']          # a blip inside the outage
        rows += [f'{t(100)},{h},down,,' for h in analyze.INTERNET_HOSTS] + [f'{t(700)},{h},up,600,' for h in analyze.INTERNET_HOSTS]
        with open(os.path.join(tmp, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\n' + '\n'.join(rows) + '\n')
        with open(os.path.join(tmp, 'minute.csv'), 'w') as f:
            f.write(f'minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n{now.replace(second=0).isoformat()},link,60,0,,\n')
        self.assertEqual(web.status(tmp)['internet']['outages'][0]['layer'], self.BEYOND)


class Trim(unittest.TestCase):
    def test_trim_before(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        data = os.path.join(tmp, 'linemon')
        os.makedirs(os.path.join(data, 'captures', '20261001T170604-outage-start'))
        os.makedirs(os.path.join(data, 'captures', '20261001T183000-outage-start'))
        with open(os.path.join(data, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\n'
                    '2026-10-01T16:32:34.500+02:00,monitor,start,,iface=eth0 gateway=None\n'
                    '2026-10-01T16:33:05.256+02:00,monitor,gateway,,None -> 192.168.1.1\n'
                    '2026-10-01T17:00:00.000+02:00,1.1.1.1,down,,\n'
                    '2026-10-01T17:00:30.000+02:00,1.1.1.1,up,30,\n'
                    '2026-10-01T17:59:50.000+02:00,8.8.8.8,down,,\n'      # straddles the cut-off
                    '2026-10-01T18:00:20.000+02:00,8.8.8.8,up,30,\n'
                    '2026-10-01T18:30:00.000+02:00,9.9.9.9,down,,\n'
                    '2026-10-01T18:30:10.000+02:00,9.9.9.9,up,10,\n')
        with open(os.path.join(data, 'minute.csv'), 'w') as f:
            f.write('minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n'
                    '2026-10-01T17:59:00+02:00,link,60,0,,\n'
                    '2026-10-01T18:00:00+02:00,link,60,0,,\n'
                    '2026-10-01T18:31:00+02:00,link,60,0,,\n')
        with open(os.path.join(data, 'dns.csv'), 'w') as f:
            f.write('minute,target,answer,count\n'
                    '2026-10-01T17:59:00+02:00,dns_gateway,NXDOMAIN,60\n'
                    '2026-10-01T18:00:00+02:00,dns_gateway,no-reply,60\n'
                    '2026-10-01T1\n')                                    # row cut short by a power cut
        with open(os.path.join(data, 'captures.jsonl'), 'w') as f:
            f.write('{"time": "2026-10-01T17:06:04+02:00", "reason": "outage-start"}\n'
                    '{"time": "2026-10-01T18:30:00+02:00", "reason": "outage-start"}\n'
                    '{"time": "2026-10-01T18:3\n')                       # line cut short by a power cut
        with open(os.path.join(data, 'path.log'), 'w') as f:
            f.write('2026-10-01T16:33:46.643+02:00 gateway=192.168.1.1\n'
                    '2026-10-01T18:33:46.643+02:00 gateway=192.168.1.1\n')

        import subprocess
        # capture folders are named in the monitor's local time, so run as the Pi would (CEST)
        r = subprocess.run([sys.executable, os.path.join(ROOT, 'trim.py'), '--before', '2026-10-01T18:00:00+02:00',
                            '--data', data], capture_output=True, text=True,
                           env=dict(os.environ, TZ='Europe/Madrid'))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any(n.startswith('linemon-backup-') and n.endswith('.tar.gz') for n in os.listdir(tmp)))

        outages, periods = analyze.load_outages(data)
        self.assertEqual(periods[0][0].isoformat(), '2026-10-01T18:00:00+02:00')  # counted from the cut-off
        self.assertEqual(sorted(outages), ['8.8.8.8', '9.9.9.9'])
        straddling = outages['8.8.8.8'][0]  # opened again at the cut-off, keeping when it really began
        self.assertEqual((straddling[0].isoformat(), straddling[1].isoformat()),
                         ('2026-10-01T17:59:50+02:00', '2026-10-01T18:00:20+02:00'))
        self.assertEqual(analyze.last_minute_end(data).strftime('%H:%M'), '18:32')
        with open(os.path.join(data, 'minute.csv')) as f:
            self.assertEqual(len(f.readlines()), 3)  # header + 18:00 + 18:31
        with open(os.path.join(data, 'dns.csv')) as f:
            self.assertEqual([line.split(',')[2] for line in f], ['answer', 'no-reply'])
        self.assertEqual([c['reason'] for c in analyze.load_captures(data)], ['outage-start'])
        with open(os.path.join(data, 'path.log')) as f:
            self.assertEqual(len(f.readlines()), 1)
        self.assertEqual(os.listdir(os.path.join(data, 'captures')), ['20261001T183000-outage-start'])

    def trim_copy(self, events, minutes, before):
        """Two copies of the same data: one untouched, one trimmed at `before`."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        dirs = []
        for name in ('whole', 'trimmed'):
            d = os.path.join(tmp, name)
            os.makedirs(d)
            with open(os.path.join(d, 'events.csv'), 'w') as f:
                f.write('time,target,event,duration_s,detail\n' + events)
            with open(os.path.join(d, 'minute.csv'), 'w') as f:
                f.write('minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n' + minutes)
            dirs.append(d)
        import subprocess
        r = subprocess.run([sys.executable, os.path.join(ROOT, 'trim.py'), '--before', before,
                            '--data', dirs[1], '--no-backup'], capture_output=True, text=True,
                           env=dict(os.environ, TZ='Europe/Madrid'))
        self.assertEqual(r.returncode, 0, r.stderr)
        return dirs[0], dirs[1], r.stdout

    @staticmethod
    def minutes(start, count):
        t0 = dt.datetime.fromisoformat(start)
        return ''.join(f'{(t0 + dt.timedelta(minutes=i)).isoformat()},link,60,0,,\n' for i in range(count))

    def test_an_outage_going_on_at_the_cut_off_still_counts_after_it(self):
        events = ('2026-10-01T17:00:00.000+02:00,monitor,start,,iface=eth0 gateway=192.168.1.1\n'
                  '2026-10-01T17:50:00.000+02:00,1.1.1.1,down,,1.1.1.1\n'      # an internet outage across the cut-off
                  '2026-10-01T17:50:00.200+02:00,8.8.8.8,down,,8.8.8.8\n'
                  '2026-10-01T17:50:00.400+02:00,9.9.9.9,down,,9.9.9.9\n'
                  '2026-10-01T17:55:00.000+02:00,monitor,unhealthy,,clock\n'    # and an unhealthy period
                  '2026-10-01T18:05:00.000+02:00,monitor,healthy,,\n'
                  '2026-10-01T18:20:00.000+02:00,1.1.1.1,up,1800,1.1.1.1\n'
                  '2026-10-01T18:20:00.000+02:00,8.8.8.8,up,1800,8.8.8.8\n'
                  '2026-10-01T18:20:00.000+02:00,9.9.9.9,up,1800,9.9.9.9\n'
                  '2026-10-01T17:40:00.000+02:00,dns_gateway,down,,192.168.1.1\n'  # closed before: not opened again
                  '2026-10-01T17:41:00.000+02:00,dns_gateway,up,60,192.168.1.1\n')
        whole, trimmed, out = self.trim_copy(events, self.minutes('2026-10-01T17:00:00+02:00', 120),
                                             '2026-10-01T18:00:30+02:00')     # mid-minute too
        self.assertIn('Rounded the cut-off down to the minute, 18:00', out)
        self.assertIn('opened again there', out)
        lo = dt.datetime.fromisoformat('2026-10-01T18:00:00+02:00')
        hi = dt.datetime.fromisoformat('2026-10-01T19:00:00+02:00')
        a = analyze.availability(whole, lo, hi, now=hi)
        b = analyze.availability(trimmed, lo, hi, now=hi)
        self.assertEqual(a, b)  # the same figures, outage count and MTTR included
        with open(os.path.join(trimmed, 'events.csv')) as f:
            reopened = [r for r in csv.DictReader(f) if 'before the trim' in r['detail']]
        self.assertEqual(sorted((r['target'], r['event']) for r in reopened),
                         [('1.1.1.1', 'down'), ('8.8.8.8', 'down'), ('9.9.9.9', 'down'), ('monitor', 'unhealthy')])
        self.assertTrue(all(r['time'].startswith('2026-10-01T18:00:00.000') for r in reopened))
        self.assertIn('clock; began 2026-10-01T17:55:00+02:00 before the trim',
                      [r['detail'] for r in reopened if r['event'] == 'unhealthy'])

    HOSTS = ('1.1.1.1', '8.8.8.8', '9.9.9.9')

    def internet(self, kind, at):
        return ''.join(f'2026-10-01T{at}+02:00,{h},{kind},,\n' for h in self.HOSTS)

    def assert_same_figures(self, whole, trimmed, lo, hi):
        lo, hi = (dt.datetime.fromisoformat(f'2026-10-01T{x}+02:00') for x in (lo, hi))
        for include_all in (False, True):
            self.assertEqual(analyze.availability(whole, lo, hi, now=hi, include_all=include_all),
                             analyze.availability(trimmed, lo, hi, now=hi, include_all=include_all),
                             f'include_all={include_all}')

    def reopened(self, data):
        with open(os.path.join(data, 'events.csv')) as f:
            return [r for r in csv.DictReader(f) if 'before the trim' in r['detail']]

    def test_a_restart_before_the_cut_off_ends_what_was_open(self):
        events = ('2026-10-01T17:00:00.000+02:00,monitor,start,,iface=eth0 gateway=192.168.1.1\n'
                  + self.internet('down', '17:10:00.000')
                  + '2026-10-01T17:20:00.000+02:00,monitor,stop,,\n'
                  '2026-10-01T17:21:00.000+02:00,monitor,start,,iface=eth0 gateway=192.168.1.1\n'
                  + self.internet('up', '18:20:00.000'))
        whole, trimmed, _ = self.trim_copy(events, self.minutes('2026-10-01T17:00:00+02:00', 90),
                                           '2026-10-01T18:00:00+02:00')
        self.assertEqual(self.reopened(trimmed), [])
        self.assert_same_figures(whole, trimmed, '18:00:00', '18:30:00')

    def test_an_outage_from_before_a_router_move_counts_only_with_all_data(self):
        events = ('2026-10-01T17:00:00.000+02:00,monitor,start,,iface=eth0 gateway=192.168.1.1\n'
                  + self.internet('down', '17:30:00.000')
                  + '2026-10-01T17:40:00.000+02:00,monitor,gateway,,192.168.1.1 -> 10.0.0.1\n'
                  + self.internet('up', '18:20:00.000'))
        whole, trimmed, _ = self.trim_copy(events, self.minutes('2026-10-01T17:00:00+02:00', 90),
                                           '2026-10-01T18:00:00+02:00')
        self.assertTrue(all(r['detail'].endswith('behind the previous router') for r in self.reopened(trimmed)))
        self.assert_same_figures(whole, trimmed, '18:00:00', '18:30:00')
        hi = dt.datetime.fromisoformat('2026-10-01T18:30:00+02:00')
        lo = dt.datetime.fromisoformat('2026-10-01T18:00:00+02:00')
        self.assertEqual(analyze.availability(trimmed, lo, hi, now=hi, include_all=True)['downtime_s'], 1200)

    def test_a_router_move_after_the_cut_off_is_still_seen(self):
        events = ('2026-10-01T17:00:00.000+02:00,monitor,start,,iface=eth0 gateway=192.168.1.1\n'
                  + self.internet('down', '17:50:00.000')
                  + '2026-10-01T18:10:00.000+02:00,monitor,gateway,,192.168.1.1 -> 10.0.0.1\n'
                  + self.internet('up', '18:20:00.000'))
        whole, trimmed, _ = self.trim_copy(events, self.minutes('2026-10-01T17:00:00+02:00', 120),
                                           '2026-10-01T18:00:00+02:00')
        with open(os.path.join(trimmed, 'events.csv')) as f:
            marker = next(csv.DictReader(f))
        self.assertIn('gateway=192.168.1.1', marker['detail'])  # the router at the cut-off is kept
        self.assert_same_figures(whole, trimmed, '18:00:00', '19:00:00')

    def test_a_clock_step_before_the_cut_off_starts_the_outage_again(self):
        events = ('2026-10-01T17:00:00.000+02:00,monitor,start,,iface=eth0 gateway=192.168.1.1\n'
                  + self.internet('down', '17:50:00.400')
                  + '2026-10-01T17:59:00.000+02:00,monitor,clock,,stepped by +300 s\n'
                  + self.internet('up', '18:20:00.000'))
        whole, trimmed, _ = self.trim_copy(events, self.minutes('2026-10-01T17:00:00+02:00', 90),
                                           '2026-10-01T18:00:00+02:00')
        self.assertTrue(all('began 2026-10-01T17:59:00+02:00 before' in r['detail'] for r in self.reopened(trimmed)))
        self.assert_same_figures(whole, trimmed, '18:00:00', '18:30:00')

    def test_the_summary_counts_only_the_time_since_the_cut_off(self):
        events = ('2026-10-01T17:00:00.000+02:00,monitor,start,,iface=eth0 gateway=192.168.1.1\n'
                  + self.internet('down', '17:50:00.000') + self.internet('up', '18:20:00.000'))
        _, trimmed, _ = self.trim_copy(events, self.minutes('2026-10-01T17:00:00+02:00', 90),
                                       '2026-10-01T18:00:00+02:00')
        import subprocess
        r = subprocess.run([sys.executable, os.path.join(ROOT, 'analyze.py'), trimmed],
                           capture_output=True, text=True, env=dict(os.environ, TZ='Europe/Madrid'))
        self.assertEqual(r.returncode, 0, r.stderr)
        line = next(l for l in r.stdout.splitlines() if l.startswith('Internet outages'))
        self.assertIn(analyze.fmt_dur(1200), line)  # 18:00-18:20, not the 30 min since 17:50

    def test_the_real_start_keeps_its_fraction_and_survives_a_second_trim(self):
        events = ('2026-10-01T17:00:00.000+02:00,monitor,start,,iface=eth0 gateway=192.168.1.1\n'
                  + self.internet('down', '17:50:00.400')
                  + self.internet('up', '18:40:00.000'))
        whole, trimmed, _ = self.trim_copy(events, self.minutes('2026-10-01T17:00:00+02:00', 120),
                                           '2026-10-01T18:00:00+02:00')
        import subprocess
        r = subprocess.run([sys.executable, os.path.join(ROOT, 'trim.py'), '--before', '2026-10-01T18:10:00+02:00',
                            '--data', trimmed, '--no-backup'], capture_output=True, text=True,
                           env=dict(os.environ, TZ='Europe/Madrid'))
        self.assertEqual(r.returncode, 0, r.stderr)
        details = [r['detail'] for r in self.reopened(trimmed)]
        self.assertEqual(len(details), 3)
        self.assertTrue(all(d == 'began 2026-10-01T17:50:00.400000+02:00 before the trim' for d in details), details)
        self.assert_same_figures(whole, trimmed, '18:10:00', '19:00:00')

    def run_trim(self, data, *extra):
        import subprocess
        return subprocess.run([sys.executable, os.path.join(ROOT, 'trim.py'), '--before', '2026-10-01T18:00:00+02:00',
                               '--data', data, *extra], capture_output=True, text=True)

    def small_data(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        data = os.path.join(tmp, 'linemon')
        os.makedirs(data)
        self.events = ('time,target,event,duration_s,detail\n'
                       '2026-10-01T17:00:00.000+02:00,1.1.1.1,down,,\n'
                       '2026-10-01T17:00:30.000+02:00,1.1.1.1,up,30,\n')
        with open(os.path.join(data, 'events.csv'), 'w') as f:
            f.write(self.events)
        return tmp, data

    def test_backup_dir(self):
        tmp, data = self.small_data()
        elsewhere = os.path.join(tmp, 'usb')
        os.makedirs(elsewhere)
        r = self.run_trim(data, '--backup-dir', elsewhere)
        self.assertEqual(r.returncode, 0, r.stderr)
        archives = os.listdir(elsewhere)
        self.assertEqual(len(archives), 1)
        self.assertTrue(archives[0].startswith('linemon-backup-') and archives[0].endswith('.tar.gz'))
        self.assertEqual(sorted(os.listdir(tmp)), ['linemon', 'usb'])  # nothing written next to the data
        import tarfile
        with tarfile.open(os.path.join(elsewhere, archives[0])) as tar:  # the archive holds the untrimmed data
            self.assertEqual(tar.extractfile('linemon/events.csv').read().decode(), self.events)

    def test_missing_backup_dir_changes_nothing(self):
        tmp, data = self.small_data()
        r = self.run_trim(data, '--backup-dir', os.path.join(tmp, 'not-mounted'))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('does not exist', r.stderr)
        with open(os.path.join(data, 'events.csv')) as f:
            self.assertEqual(f.read(), self.events)
        self.assertEqual(os.listdir(tmp), ['linemon'])

    def test_says_when_the_archive_is_on_the_same_disk(self):
        tmp, data = self.small_data()
        r = self.run_trim(data)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('same disk as the data', r.stdout)
        self.assertIn('--backup-dir', r.stdout)



class HopProbeMethod(unittest.TestCase):
    """Each hop is probed the way it answers reliably (seen 05/10/2026: the first ISP hop
    throttled TTL-exceeded replies to 70 % but answered every ordinary ping)."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        args = types.SimpleNamespace(iface='eth0', data=tmp, interval=1.0, threshold=3,
                                     hook=None, hook_during=30, hook_interval=300, hook_timeout=30)
        self.patch('default_gateway', lambda iface: '192.168.1.1')
        self.mon = linemon.Monitor(args)
        self.addCleanup(lambda: [f.close() for f in (self.mon.events_f, self.mon.minute_f) if f])
        self.calls = []
        path = {2: '198.51.100.2', 3: '10.0.0.73'}  # ttl -> router; ttl 4 reaches the target

        def fake_ping(host, iface, ttl=None, timeout=1):
            self.calls.append((host, ttl))
            if ttl:
                who = path.get(ttl, linemon.TRACE_TARGET)
                return True, None, who
            if host == '198.51.100.2':
                return True, 7.0, host        # answers ordinary pings every time
            return False, None, None          # 10.0.0.73 never answers ordinary pings
        self.patch('ping', fake_ping)

    def patch(self, name, value):
        original = getattr(linemon, name)
        setattr(linemon, name, value)
        self.addCleanup(setattr, linemon, name, original)

    def test_discovery_picks_ping_or_ttl_per_hop(self):
        self.assertTrue(self.mon.discover_hops())
        self.assertEqual(self.mon.hops, {'isp_hop1': (2, '198.51.100.2', 'echo'),
                                         'isp_hop2': (3, '10.0.0.73', 'ttl')})

    def test_probes_use_the_chosen_method(self):
        self.mon.discover_hops()
        probes = self.mon.probes()
        self.calls.clear()
        self.assertTrue(probes['isp_hop1']()[0])
        self.assertTrue(probes['isp_hop2']()[0])
        self.assertEqual(self.calls, [('198.51.100.2', None), (linemon.TRACE_TARGET, 3)])

    def test_path_log_records_the_method(self):
        self.patch('sh', lambda cmd, timeout=5: '')
        self.mon.discover_hops()
        self.mon.log_path()
        with open(os.path.join(self.mon.args.data, 'path.log')) as f:
            line = f.read()
        self.assertIn('isp_hop1=ttl2:198.51.100.2/echo', line)
        self.assertIn('isp_hop2=ttl3:10.0.0.73/ttl', line)

    def flapping_ping(self):
        """The nearest hops stay silent, farther ones answer (21/12/2026, a flapping line)."""
        far = {4: '203.0.113.18', 5: '203.0.113.181'}

        def fake_ping(host, iface, ttl=None, timeout=1):
            if ttl:
                return (True, None, far[ttl]) if ttl in far else (False, None, None)
            return True, 7.0, host
        return fake_ping

    def known_path(self):
        self.mon.discover_hops()
        return dict(self.mon.hops)

    def test_hourly_check_skips_while_the_line_is_unsettled(self):
        before = self.known_path()
        self.patch('ping', self.flapping_ping())
        self.mon.internet_down_at = self.mon.mono() - 10          # a cut ended 10 s ago
        self.assertFalse(self.mon.discover_hops(settled_only=True))
        self.assertEqual(self.mon.hops, before)

    def test_hourly_check_discards_a_result_if_a_cut_starts_meanwhile(self):
        before = self.known_path()
        flapping = self.flapping_ping()

        def ping_then_cut(host, iface, ttl=None, timeout=1):
            self.mon.internet_down_at = self.mon.mono()           # a host goes down mid-discovery
            return flapping(host, iface, ttl, timeout)
        self.patch('ping', ping_then_cut)
        self.assertFalse(self.mon.discover_hops(settled_only=True))
        self.assertEqual(self.mon.hops, before)

    def test_hourly_check_runs_on_a_settled_line(self):
        self.known_path()
        self.patch('ping', self.flapping_ping())                 # a real route change
        self.assertTrue(self.mon.discover_hops(settled_only=True))
        self.assertEqual(self.mon.hops['isp_hop1'], (4, '203.0.113.18', 'echo'))

    def test_maintain_waits_for_the_line_to_settle(self):
        self.known_path()
        runs = []
        self.mon.discover_hops = lambda settled_only=False: runs.append(settled_only) or True
        self.mon.log_path = lambda: None
        self.mon.retry_events = self.mon.flush_minutes = lambda: None
        old = time.monotonic() - 4000
        self.mon.internet_down_at = self.mon.mono()
        self.assertEqual(self.mon.maintain(old), old)            # unsettled: not run, retried next cycle
        self.mon.internet_down_at = self.mon.mono() - linemon.SETTLE
        self.assertGreater(self.mon.maintain(old), old)
        self.assertEqual(runs, [True])

    def test_an_internet_host_going_down_marks_the_line_unsettled(self):
        self.assertTrue(self.mon.line_settled())
        for _ in range(self.mon.args.threshold):
            self.mon.probe_once('1.1.1.1', lambda: (False, None, None))
        self.assertFalse(self.mon.line_settled())

    def test_one_failed_probe_restarts_the_settle_time(self):
        self.mon.probe_once('8.8.8.8', lambda: (False, None, None))  # below the threshold
        self.assertFalse(self.mon.line_settled())

    def test_a_host_still_down_is_never_settled(self):
        self.mon.down['9.9.9.9'] = True
        self.mon.internet_down_at = self.mon.mono() - 10 * linemon.SETTLE  # slow probing, old failure
        self.assertFalse(self.mon.line_settled())
        self.mon.down['9.9.9.9'] = False
        self.assertTrue(self.mon.line_settled())

    def test_recovery_restarts_the_settle_time(self):
        for _ in range(self.mon.args.threshold):
            self.mon.probe_once('1.1.1.1', lambda: (False, None, None))
        self.mon.internet_down_at = self.mon.mono() - 10 * linemon.SETTLE
        self.mon.probe_once('1.1.1.1', lambda: (True, 5.0, '1.1.1.1'))
        self.assertFalse(self.mon.line_settled())


class BootClock(unittest.TestCase):
    """A Pi's clock after boot, and a monitor that starts before the network (issue #109)."""

    def setUp(self):
        import contextlib
        import io
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.args = types.SimpleNamespace(iface='eth0', data=self.tmp, interval=1.0, threshold=3,
                                          hook=None, hook_during=30, hook_interval=300, hook_timeout=30)
        self.err = io.StringIO()
        stderr = contextlib.redirect_stderr(self.err)
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)
        self.jump = 0.0

    def monitor(self, gateway='192.168.1.1'):
        original = linemon.default_gateway
        linemon.default_gateway = lambda iface: gateway
        try:
            mon = linemon.Monitor(self.args)
        finally:
            linemon.default_gateway = original
        self.addCleanup(lambda: [f.close() for f in (mon.events_f, mon.minute_f) if f])
        mon.wall = lambda: time.time() + self.jump
        return mon

    def rows(self):
        with open(os.path.join(self.tmp, 'events.csv'), newline='') as f:
            return list(csv.reader(f))[1:]

    def test_a_clock_step_splits_an_open_outage(self):
        mon = self.monitor()
        original = linemon.now                                                # the probes' timestamps follow the same clock
        linemon.now = lambda: dt.datetime.fromtimestamp(mon.wall()).astimezone()
        self.addCleanup(setattr, linemon, 'now', original)
        for _ in range(3):
            mon.probe_once('gateway', lambda: (False, None, None))
        self.jump = 2640                                                      # NTP sets the clock 44 min forward
        mon.probe_once('gateway', lambda: (False, None, None))
        mon.probe_once('gateway', lambda: (True, 1.0, '192.168.1.1'))
        rows = self.rows()
        self.assertEqual([r[1:3] for r in rows], [['gateway', 'down'], ['monitor', 'clock'], ['gateway', 'up']])
        self.assertEqual(rows[1][4], 'stepped by +2640 s')
        self.assertLess(int(rows[2][3]), 5)                                   # restarted at the step, not 2640 s
        self.assertGreaterEqual((analyze.parse_time(rows[2][0]) - analyze.parse_time(rows[0][0])).total_seconds(), 2640)
        self.assertLessEqual(rows[1][0], rows[2][0])                          # the step is before the recovery in time too
        self.assertIn('timestamps around it are unreliable', self.err.getvalue())

    def test_the_step_is_written_once_before_any_later_row(self):
        mon = self.monitor()
        mon.clock_check()
        self.jump = 600
        mon.event(linemon.now(), 'link', 'down')
        mon.event(linemon.now(), 'link', 'up', '1')
        self.assertEqual([r[1:3] for r in self.rows()], [['monitor', 'clock'], ['link', 'down'], ['link', 'up']])

    def test_no_gateway_yet_is_not_an_outage(self):
        mon = self.monitor(gateway=None)                                       # started before DHCP
        probes = mon.probes()
        self.assertIsNone(probes['gateway']())
        self.assertIsNone(probes['dns_gateway']())
        for _ in range(5):
            mon.probe_once('gateway', probes['gateway'])
        self.assertEqual(self.rows(), [])
        self.assertNotIn('gateway', mon.down)

    def write_last_row(self, t):
        with open(os.path.join(self.tmp, 'events.csv'), 'w') as f:
            f.write(f'time,target,event,duration_s,detail\r\n{linemon.iso(t)},monitor,stop,,\r\n2026-1')

    def test_last_row_time_skips_a_half_written_line(self):
        t = linemon.now().replace(microsecond=0)
        self.write_last_row(t)
        self.assertEqual(linemon.last_row_time(os.path.join(self.tmp, 'events.csv')), t)
        self.assertIsNone(linemon.last_row_time(os.path.join(self.tmp, 'missing.csv')))

    def test_start_waits_for_ntp_when_the_clock_is_behind(self):
        self.write_last_row(linemon.now() + dt.timedelta(minutes=44))
        mon = self.monitor()
        mon.start_poll = 0.01
        answers = iter(['no', 'no', 'no', 'yes'])
        mon.read_ntp = lambda: next(answers)
        self.assertTrue(mon.wait_for_clock(limit=5))
        self.assertIn('waiting up to 5 s for NTP', self.err.getvalue())

    def test_start_waits_no_longer_than_the_limit(self):
        self.write_last_row(linemon.now() + dt.timedelta(minutes=44))
        mon = self.monitor()
        mon.start_poll, mon.read_ntp = 0.01, lambda: 'no'
        started = time.monotonic()
        self.assertFalse(mon.wait_for_clock(limit=0.1))
        self.assertLess(time.monotonic() - started, 2)

    def test_start_does_not_wait_when_the_clock_is_ahead_or_synchronised(self):
        self.write_last_row(linemon.now() - dt.timedelta(minutes=5))
        mon = self.monitor()
        mon.read_ntp = lambda: 'no'
        self.assertFalse(mon.wait_for_clock(limit=5))
        self.write_last_row(linemon.now() + dt.timedelta(minutes=44))
        mon.read_ntp = lambda: 'yes'
        self.assertFalse(mon.wait_for_clock(limit=5))
        self.assertEqual(self.err.getvalue(), '')

    def test_the_analyzer_splits_an_outage_at_the_step_and_the_gap_is_unknown(self):
        T = dt.datetime(2026, 12, 14, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=1)))
        at = lambda s: linemon.iso(T + dt.timedelta(seconds=s))
        with open(os.path.join(self.tmp, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\r\n'
                    f'{at(0)},monitor,start,,iface=eth0 gateway=192.168.1.1\r\n'
                    f'{at(0)},monitor,unhealthy,,clock\r\n'
                    f'{at(2)},gateway,down,,\r\n'
                    f'{at(2650)},monitor,clock,,stepped by +2640 s\r\n'
                    f'{at(2660)},gateway,up,10,192.168.1.1\r\n'
                    f'{at(2760)},monitor,healthy,2760,\r\n')
        outages, _ = analyze.load_outages(self.tmp)
        t = lambda s: T + dt.timedelta(seconds=s)
        self.assertEqual(outages['gateway'], [(t(2), t(10), True), (t(2650), t(2660), False)])
        self.assertEqual(outages['unhealthy'], [(t(0), t(2760), False)])      # from the start until synchronised

    def test_a_backward_step_does_not_cut_an_outage_already_over(self):
        T = dt.datetime(2026, 12, 14, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=1)))
        at = lambda s: linemon.iso(T + dt.timedelta(seconds=s))
        with open(os.path.join(self.tmp, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\r\n'
                    f'{at(0)},monitor,start,,iface=eth0 gateway=192.168.1.1\r\n'
                    f'{at(10)},gateway,down,,\r\n'
                    f'{at(40)},gateway,up,30,192.168.1.1\r\n'
                    f'{at(30)},monitor,clock,,stepped by -70 s\r\n')
        outages, _ = analyze.load_outages(self.tmp)
        t = lambda s: T + dt.timedelta(seconds=s)
        self.assertEqual(outages['gateway'], [(t(10), t(40), False)])

    def test_the_page_leaves_the_skipped_time_out_of_a_duration(self):
        import web
        T = dt.datetime(2026, 12, 14, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=1)))
        row = lambda s, target, event, d='', detail='': {'time': linemon.iso(T + dt.timedelta(seconds=s)), 'target': target,
                                                         'event': event, 'duration_s': d, 'detail': detail}
        events = [row(0, 'monitor', 'start'), row(2, 'gateway', 'down'), row(2, '1.1.1.1', 'down'),
                  row(2650, 'monitor', 'clock', '', 'stepped by +2640 s'), row(2660, 'gateway', 'up', '10')]
        rows = web.with_down_durations(events, T + dt.timedelta(seconds=2700))
        self.assertEqual(rows[1]['duration_s'], '18')                         # 8 s before the step and 10 s after
        self.assertEqual((rows[2]['duration_s'], rows[2].get('ongoing')), ('58', True))

    def test_a_synchronised_start_is_remembered(self):
        self.write_last_row(linemon.now() - dt.timedelta(minutes=5))
        mon = self.monitor()
        mon.read_ntp = lambda: 'yes'
        mon.wait_for_clock(limit=5)
        self.assertTrue(mon.synced_once)

    def test_the_analyzer_counts_a_forward_step_as_unknown_when_healthy(self):
        T = dt.datetime(2026, 12, 14, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=1)))
        at = lambda s: linemon.iso(T + dt.timedelta(seconds=s))
        with open(os.path.join(self.tmp, 'events.csv'), 'w') as f:
            f.write('time,target,event,duration_s,detail\r\n'
                    f'{at(0)},monitor,start,,iface=eth0 gateway=192.168.1.1\r\n'
                    f'{at(100)},monitor,clock,,stepped by +30 s\r\n')
        outages, _ = analyze.load_outages(self.tmp)
        t = lambda s: T + dt.timedelta(seconds=s)
        self.assertEqual(outages['unhealthy'], [(t(70), t(100), False)])


if __name__ == '__main__':
    unittest.main()


class DnsAnswers(unittest.TestCase):
    """What a DNS server replied, counted in dns.csv without changing what counts as up."""
    NAME = b'\x02lm\x06google\x03com\x00'

    def reply(self, rcode=0, records=(), qid=1):
        data = struct.pack('>HHHHHH', qid, 0x8180 | rcode, 1, len(records), 0, 0) + self.NAME + struct.pack('>HH', 1, 1)
        for rtype, rdata in records:
            data += b'\xc0\x0c' + struct.pack('>HHIH', rtype, 1, 60, len(rdata)) + rdata
        return data

    def test_kinds_of_reply(self):
        for expected, data in [
                ('NXDOMAIN', self.reply(3)),
                ('SERVFAIL', self.reply(2)),
                ('RCODE4', self.reply(4)),
                ('NOERROR/no-address', self.reply()),
                ('NOERROR/private', self.reply(records=[(1, bytes([192, 168, 1, 1]))])),
                ('NOERROR/public', self.reply(records=[(1, bytes([8, 8, 8, 8]))])),
                ('NOERROR/private', self.reply(records=[(5, self.NAME), (1, bytes([10, 0, 0, 1]))])),  # behind a CNAME
                ('NOERROR/unreadable', self.reply(records=[(1, bytes([192, 168, 1, 1]))])[:-3]),
                ('NOERROR/unreadable', b'\0\1\x81\x80')]:
            with self.subTest(expected=expected, length=len(data)):
                self.assertEqual(linemon.dns_answer(data), expected)

    def probe(self, rcode, records=(), seen=None):
        test = self

        class FakeSocket:
            def __init__(self, *args): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def setsockopt(self, *args): pass
            def settimeout(self, timeout): pass
            def sendto(self, query, address): self.qid = struct.unpack('>H', query[:2])[0]

            def recvfrom(self, size):
                if rcode is None:
                    raise TimeoutError
                return test.reply(rcode, records, self.qid), None

        with mock.patch.object(linemon.socket, 'socket', FakeSocket), \
                mock.patch.object(linemon, 'SO_BINDTODEVICE', 25):
            return linemon.dns_probe('192.168.1.1', 'eth0', seen=seen)

    def test_up_and_down_are_unchanged(self):
        kinds = []
        for rcode, up in [(0, True), (3, True), (2, False), (5, False), (None, False)]:
            self.assertEqual(self.probe(rcode, seen=kinds.append)[0], up)
        self.assertEqual(kinds, ['NOERROR/no-address', 'NXDOMAIN', 'SERVFAIL', 'REFUSED', 'no-reply'])
        self.assertTrue(self.probe(0, [(1, bytes([192, 168, 1, 1]))])[0])  # the router's own answer still counts as up

    def monitor(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        args = types.SimpleNamespace(iface='eth0', data=tmp, interval=1.0, threshold=3,
                                     hook=None, hook_during=30, hook_interval=300, hook_timeout=30)
        with mock.patch.object(linemon, 'default_gateway', lambda iface: '192.168.1.1'):
            mon = linemon.Monitor(args)
        self.addCleanup(lambda: [f.close() for f in (mon.events_f, mon.minute_f) if f])
        return mon

    def rows(self, mon):
        with open(os.path.join(mon.args.data, 'dns.csv'), newline='') as f:
            return list(csv.reader(f))

    def test_every_lookup_is_counted(self):
        mon = self.monitor()
        clock = [dt.datetime(2026, 10, 1, 12, 0, 5).astimezone()]
        answers = iter(['NXDOMAIN', 'NXDOMAIN', 'NOERROR/private', 'no-reply', 'NXDOMAIN'])

        def fake(server, iface, seen):
            answer = next(answers) if server == '192.168.1.1' else 'no-reply'
            seen(answer)
            return answer != 'no-reply', 1.0, server
        with mock.patch.object(linemon, 'dns_probe', fake), mock.patch.object(linemon, 'now', lambda: clock[0]):
            probes = mon.probes()
            for _ in range(4):
                mon.probe_once('dns_gateway', probes['dns_gateway'])
            mon.probe_once('dns_1.1.1.1', probes['dns_1.1.1.1'])
            clock[0] += dt.timedelta(minutes=1)
            mon.probe_once('dns_gateway', probes['dns_gateway'])
            mon.flush_dns()  # the minute that isn't over yet waits
            first, second = [(clock[0] - dt.timedelta(minutes=m)).replace(second=0).isoformat() for m in (1, 0)]
            written = [['minute', 'target', 'answer', 'count'], [first, 'dns_1.1.1.1', 'no-reply', '1'],
                       [first, 'dns_gateway', 'NOERROR/private', '1'], [first, 'dns_gateway', 'NXDOMAIN', '2'],
                       [first, 'dns_gateway', 'no-reply', '1']]
            self.assertEqual(self.rows(mon), written)
            mon.flush_dns(everything=True)  # when the monitor stops
            self.assertEqual(self.rows(mon), written + [[second, 'dns_gateway', 'NXDOMAIN', '1']])

    def test_counts_wait_for_a_disk_that_fails(self):
        mon = self.monitor()
        mon.note_dns('dns_gateway', 'NXDOMAIN')
        path = os.path.join(mon.args.data, 'dns.csv')
        os.mkdir(path)  # opening it for writing fails
        with mock.patch('sys.stderr'):
            mon.flush_dns(everything=True)
        with mock.patch('sys.stderr') as err:
            mon.report_unwritten()  # stopping now would lose them, and says so
        self.assertIn('DNS', ''.join(str(c) for c in err.mock_calls))
        os.rmdir(path)
        mon.flush_dns(everything=True)
        self.assertEqual([r[1:] for r in self.rows(mon)[1:]], [['dns_gateway', 'NXDOMAIN', '1']])

    def test_a_partial_write_is_undone(self):
        mon = self.monitor()
        mon.note_dns('dns_gateway', 'NXDOMAIN')
        mon.flush_dns(everything=True)
        mon.note_dns('dns_gateway', 'no-reply')
        original = mon._open_csv

        def full_disk(name, header):
            f, w = original(name, header)

            def writerows(rows):
                for row in rows:
                    w.writerow(row)
                f.flush()  # the row reaches the file, then the disk is full
                raise OSError(28, 'No space left on device')
            return f, types.SimpleNamespace(writerows=writerows)
        with mock.patch.object(mon, '_open_csv', full_disk), mock.patch('sys.stderr'):
            mon.flush_dns(everything=True)
        mon.flush_dns(everything=True)
        self.assertEqual([r[2:] for r in self.rows(mon)[1:]], [['NXDOMAIN', '1'], ['no-reply', '1']])


class SpeedTests(unittest.TestCase):
    """The optional speed test: speedtest.py with a fake Ookla tool, and how the results are read."""

    URL = 'https://www.speedtest.net/result/c/12345678-90ab-cdef-1234-567890abcdef'
    # Ookla CLI 1.2.0 --format=json, sanitised: the addresses are what must never be kept.
    OOKLA = {'type': 'result', 'timestamp': '2026-12-18T18:29:51Z',
             'ping': {'jitter': 0.312, 'latency': 2.874, 'low': 2.6, 'high': 3.4},
             'download': {'bandwidth': 117600000, 'bytes': 1, 'elapsed': 7000, 'latency': {'iqm': 10.21, 'low': 3, 'high': 30, 'jitter': 1}},
             'upload': {'bandwidth': 116525000, 'bytes': 1, 'elapsed': 7000, 'latency': {'iqm': 4.06, 'low': 3, 'high': 9, 'jitter': 0.5}},
             'packetLoss': 0, 'isp': 'Example ISP',
             'interface': {'internalIp': '192.0.2.11', 'name': 'eth0', 'macAddr': '02:00:00:00:00:01', 'isVpn': False, 'externalIp': '198.51.100.7'},
             'server': {'id': 12345, 'host': 'speedtest.example.net', 'port': 8080, 'name': 'Example ISP', 'location': 'Madrid',
                        'country': 'Spain', 'ip': '203.0.113.5'},
             'result': {'id': '12345678-90ab-cdef-1234-567890abcdef', 'url': URL, 'persisted': True}}

    def setUp(self):
        import speedtest
        self.st = speedtest
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.now = dt.datetime.now().astimezone().replace(microsecond=0)
        self.events('')
        with open(os.path.join(self.tmp, 'minute.csv'), 'w') as f:
            f.write(f'minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n{self.now.replace(second=0).isoformat()},link,60,0,,\n')
        self.calls = os.path.join(self.tmp, 'calls')
        self.tool = os.path.join(self.tmp, 'speedtest')
        self.fake_tool(json.dumps(self.OOKLA))

    def events(self, rows):
        with open(os.path.join(self.tmp, 'events.csv'), 'w') as f:
            f.write(f'time,target,event,duration_s,detail\n{(self.now - dt.timedelta(hours=1)).isoformat()},monitor,start,,eth0\n' + rows)

    def fake_tool(self, reply, code=0):
        with open(self.tool, 'w') as f:
            f.write(f'#!/bin/sh\necho "$@" >> {self.calls}\ncat <<\'EOF\'\n{reply}\nEOF\nexit {code}\n')
        os.chmod(self.tool, 0o755)

    def run_test(self, *extra):
        import subprocess
        return subprocess.run([sys.executable, os.path.join(ROOT, 'speedtest.py'), '--data', self.tmp, '--tool', self.tool, *extra],
                              capture_output=True, text=True)

    def lines(self):
        with open(os.path.join(self.tmp, analyze.SPEEDTESTS)) as f:
            return [json.loads(line) for line in f]

    def test_a_test_keeps_the_figures_and_never_the_addresses(self):
        r = self.run_test('--server', '12345')
        self.assertEqual(r.returncode, 0, r.stderr)
        start, result = self.lines()
        self.assertEqual((start['event'], start['trigger']), ('start', 'manual'))
        self.assertEqual(result['start'], start['time'])
        self.assertEqual({k: result[k] for k in ('event', 'down_mbps', 'up_mbps', 'ping_ms', 'jitter_ms', 'loaded_down_ms',
                                                 'loaded_up_ms', 'loss_pct', 'server_id', 'server', 'url')},
                         {'event': 'result', 'down_mbps': 940.8, 'up_mbps': 932.2, 'ping_ms': 2.9, 'jitter_ms': 0.3, 'loaded_down_ms': 10.2,
                          'loaded_up_ms': 4.1, 'loss_pct': 0.0, 'server_id': 12345, 'server': 'Example ISP, Madrid', 'url': self.URL})
        with open(os.path.join(self.tmp, analyze.SPEEDTESTS)) as f:
            text = f.read()
        for secret in ('192.0.2.11', '198.51.100.7', '203.0.113.5', '02:00:00', 'speedtest.example.net'):
            self.assertNotIn(secret, text)
        with open(self.calls) as f:
            args = f.read().split()
        for flag in ('--accept-license', '--accept-gdpr', '--format=json', '--interface=eth0', '--server-id=12345'):
            self.assertIn(flag, args)

    def test_no_test_while_the_line_is_down_or_the_monitor_silent(self):
        down = (self.now - dt.timedelta(minutes=2)).isoformat()
        self.events(''.join(f'{down},{h},down,,\n' for h in analyze.INTERNET_HOSTS))
        self.assertEqual(self.run_test().returncode, 0)
        self.assertEqual([(x['event'], x['reason']) for x in self.lines()], [('skipped', 'internet down')])
        self.assertFalse(os.path.exists(self.calls))  # the tool never ran
        self.events(f'{down},gateway,down,,\n')
        self.run_test()
        self.assertEqual(self.lines()[-1]['reason'], 'ISP router not responding')
        self.events('')
        with open(os.path.join(self.tmp, 'minute.csv'), 'w') as f:
            f.write(f'minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n{(self.now - dt.timedelta(minutes=10)).isoformat()},link,60,0,,\n')
        self.run_test()
        self.assertEqual(self.lines()[-1]['reason'], 'monitor not reporting')
        with open(os.path.join(self.tmp, 'minute.csv'), 'w') as f:  # fresh data, but the monitor stopped cleanly
            f.write(f'minute,target,sent,lost,rtt_avg_ms,rtt_max_ms\n{self.now.replace(second=0).isoformat()},link,60,0,,\n')
        self.events(f'{self.now.isoformat()},monitor,stop,,\n')
        self.run_test()
        self.assertEqual(self.lines()[-1]['reason'], 'monitor not reporting')
        self.assertFalse(os.path.exists(self.calls))

    def test_a_half_written_last_line_is_ended_not_joined(self):
        with open(os.path.join(self.tmp, analyze.SPEEDTESTS), 'w') as f:
            f.write('{"time": "half a li')
        self.assertEqual(self.run_test().returncode, 0)
        tests = analyze.load_speedtests(self.tmp)
        self.assertEqual([t['event'] for t in tests], ['result'])
        with open(os.path.join(self.tmp, analyze.SPEEDTESTS)) as f:
            self.assertTrue(f.read().startswith('{"time": "half a li\n'))  # kept, not deleted

    def test_a_failed_test_keeps_its_window_and_a_fixed_message(self):
        self.fake_tool('[error] Cannot open socket: 198.51.100.7 timeout', code=2)
        r = self.run_test()
        self.assertEqual(r.returncode, 1)
        start, end = self.lines()
        self.assertEqual((end['event'], end['error'], end['start']), ('error', 'speed test failed', start['time']))
        self.assertNotIn('198.51.100.7', json.dumps(self.lines()))
        self.fake_tool('not json')
        self.run_test()
        self.assertEqual(self.lines()[-1]['error'], 'unexpected reply')

    def test_loading_pairs_windows_marks_abandoned_and_keeps_only_plain_values(self):
        at = lambda m: (self.now - dt.timedelta(minutes=m)).isoformat()
        with open(os.path.join(self.tmp, analyze.SPEEDTESTS), 'w') as f:
            for rec in ({'time': at(60), 'event': 'start'},                                  # power cut: never ended
                        {'time': at(30), 'event': 'start', 'trigger': 'timer'},
                        {'time': at(29), 'event': 'result', 'start': at(30), 'down_mbps': 'x', 'up_mbps': 900,
                         'server': '<b>evil</b>', 'url': 'https://evil.example/', 'server_id': 7},
                        {'time': at(20), 'event': 'start'},
                        {'time': at(19), 'event': 'error', 'start': at(20), 'error': '/etc/secret: token=abc'},
                        {'time': at(10), 'event': 'skipped', 'reason': 'rm -rf'},
                        {'time': at(0), 'event': 'start'}):
                f.write(json.dumps(rec) + '\n')
            f.write('{"time": "half a li')
        tests = analyze.load_speedtests(self.tmp, self.now)
        self.assertEqual([t['event'] for t in tests], ['abandoned', 'result', 'error', 'skipped', 'running'])
        self.assertEqual(tests[0]['end'] - tests[0]['start'], dt.timedelta(seconds=analyze.SPEEDTEST_MAX_S))
        self.assertEqual((tests[1]['down_mbps'], tests[1]['up_mbps'], tests[1]['server'], tests[1]['url'], tests[1]['trigger']),
                         (None, 900.0, None, None, 'timer'))
        self.assertEqual((tests[2]['error'], tests[3]['reason']), ('speed test failed', 'unknown'))
        self.assertIsNone(tests[4]['end'])

    def test_outages_during_a_test_are_flagged_and_still_counted(self):
        import report
        import web
        s, e = self.now - dt.timedelta(minutes=10), self.now - dt.timedelta(minutes=9, seconds=50)
        self.events(''.join(f'{s.isoformat()},{h},down,,\n{e.isoformat()},{h},up,10,\n' for h in analyze.INTERNET_HOSTS))
        with open(os.path.join(self.tmp, analyze.SPEEDTESTS), 'w') as f:
            t0, t1 = (s - dt.timedelta(seconds=8)).isoformat(), (e + dt.timedelta(seconds=4)).isoformat()
            f.write(json.dumps({'time': t0, 'event': 'start', 'trigger': 'timer'}) + '\n')
            f.write(json.dumps(dict(self.st.figures(self.OOKLA), time=t1, event='result', start=t0, trigger='timer')) + '\n')
        d = web.status(self.tmp)
        self.assertEqual(d['speedtest_latest']['down_mbps'], 940.8)
        self.assertEqual(d['internet']['total'], 1)
        self.assertTrue(d['internet']['outages'][0]['speedtest'])
        self.assertEqual(d['speedtests'][0]['down_mbps'], 940.8)
        page = report.render(self.tmp, self.now - dt.timedelta(hours=1), self.now, 'es', now=self.now)
        self.assertIn('durante un test de velocidad del propio monitor', page)
        self.assertIn('Tests de velocidad', page)
        self.assertIn('940,8 Mbit/s', page)
        self.assertIn(self.URL, page)
        # an outage well apart from the test isn't flagged
        far = analyze.speedtest_during(analyze.load_speedtests(self.tmp, self.now), s - dt.timedelta(minutes=5), s - dt.timedelta(minutes=4))
        self.assertEqual(far, [])

    def test_the_page_button_is_rate_limited_in_the_script_too(self):
        recent = (self.now - dt.timedelta(minutes=5)).isoformat()
        with open(os.path.join(self.tmp, analyze.SPEEDTESTS), 'w') as f:
            f.write(json.dumps({'time': recent, 'event': 'start', 'trigger': 'timer'}) + '\n')
            f.write(json.dumps({'time': recent, 'event': 'error', 'start': recent, 'error': 'speed test failed'}) + '\n')
        r = self.run_test('--trigger', 'page')
        self.assertEqual(r.returncode, 0)
        self.assertIn('less than 15 minutes', r.stdout)
        self.assertFalse(os.path.exists(self.calls))
        self.assertEqual(len(self.lines()), 2)  # nothing recorded: pressing the button again is not an event
        self.assertEqual(self.run_test('--trigger', 'timer').returncode, 0)  # the timer isn't limited
        self.assertEqual(self.lines()[-1]['event'], 'result')

    def button(self, enabled=True):
        import web
        unit = os.path.join(self.tmp, 'unit.path')
        if enabled:
            open(unit, 'w').close()
        for name, value in (('SPEEDTEST_BUTTON_UNIT', unit), ('SPEEDTEST_REQUEST', os.path.join(self.tmp, 'request'))):
            old = getattr(web, name)
            setattr(web, name, value)
            self.addCleanup(setattr, web, name, old)
        return web

    def test_the_button_leaves_one_request_and_respects_the_limit(self):
        web = self.button(enabled=False)
        self.assertEqual(web.request_speedtest(self.tmp)[0], 404)
        self.assertIsNone(web.status(self.tmp)['speedtest_button'])
        web = self.button()
        self.assertEqual(web.request_speedtest(self.tmp)[0], 202)
        self.assertTrue(os.path.exists(web.SPEEDTEST_REQUEST))
        self.assertEqual(web.status(self.tmp)['speedtest_button'], {'requested': True, 'running': False, 'next_allowed': None})
        self.assertEqual(web.request_speedtest(self.tmp)[0], 409)  # a second press while it is pending
        os.remove(web.SPEEDTEST_REQUEST)
        self.assertEqual(self.run_test('--trigger', 'page').returncode, 0)
        self.assertEqual(self.lines()[-1]['trigger'], 'page')
        self.assertEqual(web.request_speedtest(self.tmp)[0], 429)
        self.assertIsNotNone(web.status(self.tmp)['speedtest_button']['next_allowed'])

    def test_the_endpoint_wants_the_pages_own_header(self):
        import urllib.request
        import web
        self.button()
        web.Handler.data_dir = self.tmp
        server = ThreadingHTTPServer(('127.0.0.1', 0), web.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}/api/speedtest'

        def post(headers):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, data=b'', method='POST', headers=headers)) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                e.close()
                return e.code
        self.assertEqual(post({}), 403)
        self.assertEqual(post({'X-Linemon': 'speedtest', 'Origin': 'http://evil.example'}), 403)
        self.assertEqual(post({'X-Linemon': 'speedtest', 'Origin': f'http://127.0.0.1:{server.server_port}'}), 202)
        self.assertEqual(post({'X-Linemon': 'speedtest'}), 409)

    def test_the_units_are_installed_but_never_enabled(self):
        with open(os.path.join(ROOT, 'install.sh')) as f:
            script = f.read()
        for name in ('speedtest.py', 'linemon-speedtest.service', 'linemon-speedtest.timer',
                     'linemon-speedtest-page.service', 'linemon-speedtest-page.path'):
            self.assertTrue(os.path.exists(os.path.join(ROOT, name)), name)
            self.assertIn(name, script)
        self.assertNotIn('enable -q linemon-speedtest', script)
        self.assertNotIn('enable --now linemon-speedtest', script)
        self.assertNotIn('enable -q linemon-speedtest-page', script)

