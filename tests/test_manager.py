# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for manager/jackettless_manager.py (the model; the window only gets a smoke test)."""

import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'manager'))

import jackettless_manager as mgr  # noqa: E402
from test_jackettless import DEFINITION, PUBLIC_DEFINITION, FakeTracker, FakeTrackerCase, jl  # noqa: E402

SELECT_DEFINITION = '''---
id: fakeselect
name: "Fake Select"
description: "A tracker with options"
language: pt-BR
type: semi-private
links:
  - http://127.0.0.1:1/
settings:
  - name: cookie
    type: text
    label: Cookie
  - name: info_cookie
    type: info_cookie
  - name: info_note
    type: info
    label: Note
    default: "Use <b>your</b> cookie<br>from the browser"
  - name: freeleech
    type: checkbox
    default: false
  - name: sort
    type: select
    default: added
    options:
      added: created
      seeders: seeders
search:
  paths:
    - path: x
'''


class ManagerCase(FakeTrackerCase):
    """A qBittorrent-like engines folder: jackettless.json + jackettless_data/."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.tmp = os.path.join(self.root, 'jackettless_data')  # what FakeTrackerCase helpers expect
        for folder in ('definitions', 'custom'):
            os.makedirs(os.path.join(self.tmp, folder))
        with open(os.path.join(self.tmp, 'custom', 'faketracker.yml'), 'w', encoding='utf-8') as f:
            f.write(DEFINITION.format(port=self.port))
        with open(os.path.join(self.tmp, 'definitions', 'fakepublic.yml'), 'w', encoding='utf-8') as f:
            f.write(PUBLIC_DEFINITION.format(port=self.port))
        with open(os.path.join(self.tmp, 'definitions', 'fakeselect.yml'), 'w', encoding='utf-8') as f:
            f.write(SELECT_DEFINITION)
        with open(os.path.join(self.tmp, 'definitions_index.json'), 'w') as f:
            json.dump({'ref': 'master', 'updated': time.time(), 'files': {}}, f)
        FakeTracker.logins = 0
        self.path = os.path.join(self.root, 'jackettless.json')
        self.write({'indexers': {'fakepublic': {'enabled': False}}, 'all_public': False, 'timeout': 5})

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, data):
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def read(self):
        with open(self.path, encoding='utf-8') as f:
            return json.load(f)

    def model(self):
        m = mgr.ConfigModel(jl, self.path)
        m.load()
        return m

    def set_health(self, health):
        with open(os.path.join(self.tmp, 'state.json'), 'w') as f:
            json.dump({'health': health, 'other': 1}, f)


class CatalogTests(ManagerCase):
    def test_catalog_reads_headers(self):
        m = self.model()
        self.assertEqual(sorted(m.catalog), ['fakepublic', 'fakeselect', 'faketracker'])
        self.assertEqual(m.catalog['fakeselect']['name'], 'Fake Select')
        self.assertEqual(m.catalog['fakeselect']['language'], 'pt-BR')
        self.assertEqual(m.catalog['fakeselect']['type'], 'semi-private')
        self.assertTrue(m.catalog['faketracker']['custom'])

    def test_rows_combine_config_and_health(self):
        now = time.time()
        self.set_health({'faketracker': {'fails': 2, 'reason': 'timeout', 'until': now + 3600},
                         'fakeselect': {'fails': 1, 'reason': 'Cloudflare'}})
        self.write({'indexers': {'fakepublic': {'enabled': False}, 'faketracker': {'username': 'u', 'password': 'p'},
                                 'fakeselect': {}, 'gone': {}}})
        rows = {r['id']: r for r in self.model().rows(now)}
        self.assertEqual(rows['fakepublic']['state_key'], 'off')
        self.assertIs(rows['fakepublic']['enabled'], False)
        self.assertEqual(rows['faketracker']['state_key'], 'paused')
        self.assertIn('(timeout)', rows['faketracker']['state'])
        self.assertTrue(rows['faketracker']['login'])
        self.assertEqual(rows['fakeselect']['state_key'], 'failing')
        self.assertFalse(rows['fakeselect']['login'])
        self.assertIn('no definition', rows['gone']['state'])

    def test_not_added(self):
        rows = {r['id']: r for r in self.model().rows()}
        self.assertEqual(rows['faketracker']['state_key'], 'not added')
        self.assertIsNone(rows['faketracker']['enabled'])

    def test_settings_schema(self):
        m = self.model()
        fields = {f['name']: f for f in m.settings_schema('fakeselect')['fields']}
        self.assertEqual(fields['info_note']['text'], 'Use your cookie\nfrom the browser')
        self.assertIn('F12', fields['info_cookie']['text'])
        self.assertEqual(fields['sort']['options'], [('added', 'created'), ('seeders', 'seeders')])
        self.assertEqual(fields['cookie']['type'], 'text')  # the definition's own field wins
        self.assertIn('user_agent', fields)
        names = [f['name'] for f in m.settings_schema('faketracker')['fields']]
        self.assertEqual(names, ['username', 'password', 'cookie', 'user_agent', 'sitelink'])
        # no settings section: Cardigann's default username/password
        names = [f['name'] for f in m.settings_schema('fakepublic')['fields']]
        self.assertEqual(names[:2], ['username', 'password'])
        with self.assertRaises(jl.IndexerError):
            m.settings_schema('../evil')


class EditingTests(ManagerCase):
    def test_save_keeps_changes_made_on_disk_meanwhile(self):
        m = self.model()
        m.set_enabled(['fakeselect'], True)
        m.set_enabled(['fakepublic'], True)
        m.set_option('timeout', '12')
        self.assertTrue(m.dirty)
        # the plugin adds an indexer and the user edits another option while the window is open
        self.write({'indexers': {'fakepublic': {'enabled': False}, 'newone': {'enabled': True}}, 'timeout': 5,
                    'verbose': True})
        m.save()
        data = self.read()
        self.assertEqual(data['indexers'], {'fakepublic': {'enabled': True}, 'newone': {'enabled': True},
                                            'fakeselect': {'enabled': True}})
        self.assertEqual(data['timeout'], 12)
        self.assertTrue(data['verbose'])
        self.assertFalse(m.dirty)

    def test_remove_and_settings(self):
        m = self.model()
        m.remove_indexer('fakepublic')
        m.set_indexer_settings('faketracker', {'enabled': True, 'username': 'user', 'password': 'secret',
                                               'cookie': '', 'freeleech': True})
        m.save()
        self.assertEqual(self.read()['indexers'], {'faketracker': {'enabled': True, 'username': 'user',
                                                                   'password': 'secret', 'freeleech': True}})
        if os.name == 'posix':  # credentials: the file stays readable by the owner only
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode) & 0o077, 0)

    def test_option_validation(self):
        m = self.model()
        for key, value in (('thread_count', 0), ('thread_count', 'x'), ('indexer_timeout', 500),
                           ('report_errors', 'x'), ('dedup', 'yes'), ('dns_over_https', 'http://dns'),
                           ('definitions_ref', 'a b'), ('nope', 1)):
            with self.assertRaises(mgr.ConfigError, msg=key):
                m.set_option(key, value)
        self.assertFalse(m.dirty)
        m.set_option('dns_over_https', '')
        m.set_option('backoff', False)
        m.set_option('report_errors', 'all')
        m.save()
        data = self.read()
        self.assertIsNone(data['dns_over_https'])
        self.assertIs(data['backoff'], False)
        self.assertEqual(data['report_errors'], 'all')

    def test_every_option_is_a_plugin_setting(self):
        self.assertEqual({o[0] for o in mgr.OPTIONS}, set(jl.DEFAULT_CONFIG) - {'indexers'})

    def test_unpause(self):
        self.set_health({'faketracker': {'fails': 3, 'until': time.time() + 99}, 'fakeselect': {'fails': 1}})
        m = self.model()
        m.unpause(['faketracker'])
        with open(os.path.join(self.tmp, 'state.json')) as f:
            state = json.load(f)
        self.assertEqual(state['health'], {'fakeselect': {'fails': 1}})
        self.assertEqual(state['other'], 1)


class InvalidFileTests(ManagerCase):
    def test_invalid_json_is_never_overwritten(self):
        self.write('{"indexers": {} "timeout": 5}')
        m = mgr.ConfigModel(jl, self.path)
        with self.assertRaises(mgr.ConfigError) as ctx:
            m.load()
        self.assertIn('line 1', str(ctx.exception))
        with open(self.path) as f:
            self.assertEqual(f.read(), '{"indexers": {} "timeout": 5}')

    def test_save_refuses_when_file_broke_meanwhile(self):
        m = self.model()
        m.set_option('timeout', 9)
        self.write('{oops')
        with self.assertRaises(mgr.ConfigError):
            m.save()
        with open(self.path) as f:
            self.assertEqual(f.read(), '{oops')
        self.assertTrue(m.dirty)

    def test_reset_to_defaults_keeps_a_backup(self):
        self.write('{oops')
        m = mgr.ConfigModel(jl, self.path)
        m.reset_to_defaults()
        with open(self.path + '.bak') as f:
            self.assertEqual(f.read(), '{oops')
        self.assertEqual(self.read(), jl.DEFAULT_CONFIG)

    def test_missing_file_starts_from_defaults(self):
        os.remove(self.path)
        m = self.model()
        self.assertEqual(m.option('dedup'), 'merge')
        self.assertFalse(os.path.exists(self.path))  # nothing written until Save
        m.set_option('verbose', True)
        m.save()
        self.assertTrue(self.read()['verbose'])


class IndexerTestTests(ManagerCase):
    def test_test_uses_unsaved_settings(self):
        m = self.model()
        m.set_indexer_settings('faketracker', {'username': 'user', 'password': 'pa ss&'})
        result = m.test('faketracker', 'ubuntu')
        self.assertIsNone(result['error'])
        self.assertEqual(result['results'], 2)
        self.assertEqual(result['sample'][0], '[Fake Tracker] Ubuntu Movie 2024')
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'state.json')))  # health untouched
        self.assertNotIn('faketracker', self.read()['indexers'])  # nothing saved

    def test_test_reports_failure(self):
        m = self.model()
        m.set_indexer_settings('faketracker', {'username': 'user', 'password': 'wrong'})
        result = m.test('faketracker', 'ubuntu')
        self.assertIn('Bad password', result['error'])
        self.assertEqual(result['results'], 0)


class PluginLookupTests(unittest.TestCase):
    def test_prefers_plugin_next_to_config(self):
        folder = tempfile.mkdtemp()
        try:
            with open(os.path.join(folder, 'jackettless.py'), 'w') as f:
                f.write('# VERSION: 9.99\nMARK = "installed"\n')
            plugin = mgr.load_plugin(os.path.join(folder, 'jackettless.json'))
            self.assertEqual(plugin.MARK, 'installed')
            self.assertEqual(mgr.plugin_version(plugin.__file__), '9.99')
            self.assertTrue(hasattr(mgr.load_plugin(os.path.join(folder, 'sub', 'x.json')), 'run_search'))
        finally:
            shutil.rmtree(folder, ignore_errors=True)


class WindowSmokeTest(ManagerCase):
    def test_window_opens_and_lists(self):
        try:
            import tkinter as tk
            root = tk.Tk()
        except Exception as e:  # noqa: BLE001 - no tkinter or no display (CI on Linux)
            self.skipTest('no display: %s' % e)
        root.withdraw()
        old = mgr.PREFS_FILE
        mgr.PREFS_FILE = os.path.join(self.root, 'prefs.json')
        try:
            app = mgr.App(root, self.path)
            self.assertEqual(len(app.tree.get_children()), 3)
            app.f_text.set('select')
            self.assertEqual(app.tree.get_children(), ('fakeselect',))
            app.tree.selection_set(['fakeselect'])
            app.set_enabled(False)
            self.assertTrue(app.model.dirty)
            self.assertEqual(str(app.save_button['state']), 'normal')
            app.option_vars['thread_count'].set('7')
            self.assertEqual(app.model.data['thread_count'], 7)
            self.assertTrue(app.save())
            self.assertEqual(self.read()['indexers']['fakeselect'], {'enabled': False})
        finally:
            mgr.PREFS_FILE = old
            root.destroy()


if __name__ == '__main__':
    unittest.main()
