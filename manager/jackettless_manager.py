# SPDX-License-Identifier: GPL-2.0-or-later
"""jackettless settings window: manage jackettless.json without editing JSON by hand.

Optional companion to the qBittorrent plugin; the plugin does not need it. Standard library only
(tkinter). Run:

    python manager/jackettless_manager.py [--config PATH_TO/jackettless.json]

It edits the same jackettless.json the plugin reads (in qBittorrent's nova3/engines folder): turn
indexers on and off, set logins for private trackers, change options, see which indexers are paused
and test one indexer.
"""

import argparse
import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
PREFS_FILE = os.path.join(os.path.expanduser('~'), '.jackettless-manager.json')
PROJECT_URL = 'https://github.com/gusperroni/jackettless'

# ---------------------------------------------------------------------------
# finding the configuration and the plugin
# ---------------------------------------------------------------------------


def engines_dirs():
    """qBittorrent's search plugin folders for this system (they may not exist)."""
    if sys.platform.startswith('win'):
        base = os.environ.get('LOCALAPPDATA') or os.path.join(os.path.expanduser('~'), 'AppData', 'Local')
        return [os.path.join(base, 'qBittorrent', 'nova3', 'engines')]
    if sys.platform == 'darwin':
        return [os.path.expanduser('~/Library/Application Support/qBittorrent/nova3/engines')]
    data = os.environ.get('XDG_DATA_HOME') or os.path.expanduser('~/.local/share')
    return [os.path.join(data, 'qBittorrent', 'nova3', 'engines'),
            os.path.expanduser('~/.var/app/org.qbittorrent.qBittorrent/data/qBittorrent/nova3/engines')]


def read_prefs():
    try:
        with open(PREFS_FILE, encoding='utf-8') as f:
            prefs = json.load(f)
        return prefs if isinstance(prefs, dict) else {}
    except (OSError, ValueError):
        return {}


def write_prefs(prefs):
    try:
        with open(PREFS_FILE, 'w', encoding='utf-8') as f:
            json.dump(prefs, f, indent=1)
    except OSError:
        pass


def default_config_path():
    """Last file used, else the first qBittorrent engines folder that has jackettless in it."""
    last = read_prefs().get('last_config')
    if last and os.path.exists(last):
        return last
    for folder in engines_dirs():
        if os.path.exists(os.path.join(folder, 'jackettless.json')) or \
                os.path.exists(os.path.join(folder, 'jackettless.py')):
            return os.path.join(folder, 'jackettless.json')
    return None


_plugins = {}


def load_plugin(config_path=None):
    """Import jackettless.py: the one installed next to the config (same version qBittorrent runs),
    else the copy in this repository."""
    candidates = []
    if config_path:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(config_path)), 'jackettless.py'))
    candidates.append(os.path.join(REPO, 'jackettless.py'))
    for path in candidates:
        if not os.path.exists(path):
            continue
        path = os.path.abspath(path)
        if path not in _plugins:
            spec = importlib.util.spec_from_file_location('jackettless_plugin_%d' % len(_plugins), path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _plugins[path] = module
        return _plugins[path]
    raise RuntimeError('jackettless.py not found next to the configuration nor in the repository')


def plugin_version(path):
    try:
        with open(path, encoding='utf-8') as f:
            m = re.match(r'#\s*VERSION:\s*([\d.]+)', f.readline())
        return m.group(1) if m else '?'
    except OSError:
        return '?'


# ---------------------------------------------------------------------------
# model: everything the window does, without tkinter (unit tested)
# ---------------------------------------------------------------------------

# key, kind, label, help, extra (choices or (min, max))
OPTIONS = (
    ('all_public', 'bool', 'Search every public indexer',
     'Keep the indexer list filled with every public Jackett indexer, including new ones.', None),
    ('report_errors', 'choice', 'Show failed indexers',
     '"summary": one row; "all": one row per indexer; "none": no rows.', ('summary', 'all', 'none')),
    ('dedup', 'choice', 'Merge duplicates', 'Show the same torrent from several sites as one row.',
     ('merge', 'off')),
    ('dedup_wait', 'int', 'Seconds to wait for merging', 'How long results are held so they can be merged.',
     (0, 30)),
    ('backoff', 'bool', 'Pause failing indexers',
     'Skip an indexer for 1 h, 6 h, then 24 h after failures in a row.', None),
    ('thread_count', 'int', 'Indexers searched at once', 'How many indexers are searched at the same time.',
     (1, 50)),
    ('indexer_timeout', 'int', 'Seconds per indexer',
     'Maximum time for one indexer in a search (qBittorrent stops a search after 180 s).', (5, 170)),
    ('timeout', 'int', 'Seconds per request', 'Maximum time for each web request.', (3, 60)),
    ('tracker_first', 'bool', 'Site name before the title', 'e.g. "[The Pirate Bay] Ubuntu 24.04".', None),
    ('dns_over_https', 'text', 'DNS-over-HTTPS fallback',
     'Only used when the normal DNS lookup fails (sites blocked by your provider). Empty: off.',
     ('', 'https://1.1.1.1/dns-query', 'https://dns.google/resolve')),
    ('refresh_days', 'int', 'Check definitions every (days)', 'How often to look for updated definitions.',
     (0, 30)),
    ('definitions_ref', 'text', 'Jackett version (branch/tag/commit)', 'Where definitions are downloaded from.',
     ('master',)),
    ('verbose', 'bool', 'Detailed log', 'Write a detailed log (useful from the command line).', None),
)
OPTION_KEYS = {o[0]: o for o in OPTIONS}
COMMON_FIELDS = (
    {'name': 'cookie', 'type': 'password', 'label': 'Cookie (from your browser)'},
    {'name': 'user_agent', 'type': 'text', 'label': 'User-Agent (with a Cloudflare cookie)'},
    {'name': 'sitelink', 'type': 'text', 'label': 'Site address (mirror)'},
)
CREDENTIAL_KEYS = ('username', 'password', 'cookie', 'apikey', 'passkey', 'pin', 'email')
_HEADER_KEYS = ('id', 'name', 'description', 'language', 'type')


class ConfigError(Exception):
    pass


def _header(path):
    """id/name/description/language/type of a definition, read from its first lines only."""
    meta = {}
    try:
        with open(path, encoding='utf-8-sig') as f:
            for n, line in enumerate(f):
                if n > 60 or line.startswith(('links:', 'caps:', 'settings:', 'search:', 'login:')):
                    break
                m = re.match(r'^(%s):\s*(.*?)\s*$' % '|'.join(_HEADER_KEYS), line)
                if m:
                    value = m.group(2)
                    if value[:1] not in ('"', "'"):
                        value = re.sub(r'\s+#.*$', '', value)  # trailing comment
                    elif len(value) >= 2 and value[-1] == value[0]:
                        value = value[1:-1].replace('\\"', '"')
                    meta[m.group(1)] = value
    except OSError:
        pass
    return meta


def _strip_html(text):
    text = re.sub(r'<br\s*/?>|</li>|</p>', '\n', str(text or ''), flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    return re.sub(r'[ \t]+', ' ', text).strip()


class ConfigModel:
    """jackettless.json plus definitions and indexer health, with pending (unsaved) changes."""

    def __init__(self, plugin, path):
        self.jl = plugin
        self.path = os.path.abspath(path)
        self.data_dir = os.path.join(os.path.dirname(self.path), 'jackettless_data')
        self.disk = {}
        self.data = {}
        self.changes = {'options': {}, 'indexers': {}}
        self.catalog = {}

    # -- loading ---------------------------------------------------------------

    def load(self):
        """Read the file. Raises ConfigError (and changes nothing on disk) if it is not valid JSON."""
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding='utf-8-sig') as f:
                    disk = json.load(f)
                if not isinstance(disk, dict):
                    raise ValueError('the top level must be an object { ... }')
            except ValueError as e:
                raise ConfigError(re.sub(r'\s*\(char \d+\)', '', str(e)))
        else:
            disk = copy.deepcopy(self.jl.DEFAULT_CONFIG)
        if not isinstance(disk.get('indexers', {}), dict):
            disk['indexers'] = {i: {} for i in self.jl.as_list(disk.get('indexers'))}
        self.disk = disk
        self.data = copy.deepcopy(disk)
        self.data.setdefault('indexers', {})
        self.changes = {'options': {}, 'indexers': {}}
        self.load_catalog()

    def load_catalog(self):
        catalog = {}
        for folder, custom in ((os.path.join(self.data_dir, 'definitions'), False),
                               (os.path.join(self.data_dir, 'custom'), True)):
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for name in names:
                if name.endswith('.yml'):
                    meta = _header(os.path.join(folder, name))
                    meta.setdefault('id', name[:-4])
                    meta['custom'] = custom
                    catalog[name[:-4]] = meta
        self.catalog = catalog

    def reset_to_defaults(self):
        """Back up the current file to .bak and start again from the default settings."""
        if os.path.exists(self.path):
            with open(self.path, 'rb') as src:  # may hold passwords: the copy is private too
                self.jl._atomic_write(self.path + '.bak', src.read(), private=True)  # noqa: SLF001
        self.jl._write_config(self.path, self.jl.DEFAULT_CONFIG)  # noqa: SLF001
        self.load()

    def download_definitions(self):
        store = self.jl.DefinitionStore(self.data_dir, self.option('definitions_ref'), self.option('refresh_days'),
                                        self.option('timeout'))
        listing = store.sync(everything=True)
        self.load_catalog()
        return listing is not None

    # -- reading ---------------------------------------------------------------

    @property
    def dirty(self):
        return bool(self.changes['options'] or self.changes['indexers'])

    def option(self, key):
        return self.data.get(key, self.jl.DEFAULT_CONFIG.get(key))

    def entry(self, ident):
        value = self.data['indexers'].get(ident)
        return value if isinstance(value, dict) else ({} if ident in self.data['indexers'] else None)

    def health(self):
        health = self.jl._read_state_file(self.data_dir).get('health', {})  # noqa: SLF001
        return health if isinstance(health, dict) else {}

    def rows(self, now=None):
        now = now or time.time()
        health = self.health()
        out = []
        for ident in sorted(set(self.catalog) | set(self.data['indexers'])):
            meta = self.catalog.get(ident, {})
            entry = self.entry(ident)
            h = health.get(ident) if isinstance(health.get(ident), dict) else {}
            try:
                until = float(h.get('until', 0))
            except (TypeError, ValueError):
                until = 0
            if entry is None:
                state, key = 'not added', 'not added'
            elif entry.get('enabled') is False:
                state, key = 'off', 'off'
            elif until > now:
                same_day = time.localtime(until)[:3] == time.localtime(now)[:3]
                when = time.strftime('%H:%M' if same_day else '%b %d %H:%M', time.localtime(until))
                state = 'paused until %s (%s)' % (when, h.get('reason', '?'))
                key = 'paused'
            elif h.get('fails'):
                state, key = 'failed %s× (%s)' % (h.get('fails'), h.get('reason', '?')), 'failing'
            else:
                state, key = 'on', 'on'
            if not meta and entry is not None:
                state += ' — no definition'
            out.append({
                'id': ident, 'name': meta.get('name') or ident, 'type': meta.get('type', '?'),
                'language': meta.get('language', ''), 'description': meta.get('description', ''),
                'state': state, 'state_key': key, 'enabled': None if entry is None else entry.get('enabled') is not False,
                'login': bool(entry) and any(not self.jl.is_blank(entry.get(k)) for k in CREDENTIAL_KEYS),
            })
        return out

    def settings_schema(self, ident):
        """The form for one indexer: its definition's settings plus the settings every indexer accepts."""
        self.jl.check_indexer_id(ident)
        store = self.jl.DefinitionStore(self.data_dir, self.option('definitions_ref'), 365, self.option('timeout'))
        definition = store.load(ident)
        settings = definition.get('settings')
        if settings is None:  # Cardigann's default for definitions without a settings section
            settings = [{'name': 'username', 'type': 'text', 'label': 'Username'},
                        {'name': 'password', 'type': 'password', 'label': 'Password'}]
        fields = []
        names = set()
        for s in self.jl.as_list(settings):
            if not isinstance(s, dict) or not s.get('name'):
                continue
            kind = str(s.get('type') or 'text')
            label = str(s.get('label') or s['name'])
            if kind.startswith('info'):
                text = s.get('default') or {
                    'info_cookie': 'Log in with your browser, press F12 → Network, reload, and copy the whole '
                                   '"cookie:" request header.',
                    'info_flaresolverr': 'This site may be protected by Cloudflare: see "Sites protected by '
                                         'Cloudflare" in the README.',
                    'info_useragent': 'Copy the "user-agent:" request header from the same browser as the cookie.',
                }.get(kind, '')
                if text:
                    fields.append({'name': s['name'], 'type': 'info', 'label': label, 'text': _strip_html(text)})
                continue
            options = []
            for value, text in self.jl._pairs(s.get('options')):  # noqa: SLF001
                options.append((str(value), str(text)))
            fields.append({'name': s['name'], 'type': kind, 'label': label, 'default': s.get('default'),
                           'defaults': [str(x) for x in self.jl.as_list(s.get('defaults'))], 'options': options})
            names.add(s['name'])
        fields += [dict(f) for f in COMMON_FIELDS if f['name'] not in names]
        return {'id': ident, 'name': definition.get('name') or ident, 'type': definition.get('type'),
                'description': definition.get('description') or '', 'fields': fields}

    # -- changing ----------------------------------------------------------------

    def _set_entry(self, ident, value):
        self.jl.check_indexer_id(ident)
        if value is None:
            self.data['indexers'].pop(ident, None)
        else:
            self.data['indexers'][ident] = value
        self.changes['indexers'][ident] = copy.deepcopy(value)

    def set_enabled(self, ids, enabled):
        for ident in ids:
            entry = dict(self.entry(ident) or {})
            entry['enabled'] = bool(enabled)
            self._set_entry(ident, entry)

    def set_indexer_settings(self, ident, settings):
        entry = {'enabled': settings.get('enabled', True) is not False}
        for key, value in settings.items():
            if key != 'enabled' and value not in (None, '', []):
                entry[key] = value
        self._set_entry(ident, entry)

    def remove_indexer(self, ident):
        self._set_entry(ident, None)

    def set_option(self, key, value):
        if key not in OPTION_KEYS:
            raise ConfigError('unknown option %s' % key)
        _, kind, label, _, extra = OPTION_KEYS[key]
        if kind == 'bool':
            value = bool(value)
        elif kind == 'int':
            try:
                value = int(str(value).strip())
            except ValueError:
                raise ConfigError('%s must be a whole number' % label)
            low, high = extra
            if not low <= value <= high:
                raise ConfigError('%s must be between %d and %d' % (label, low, high))
        elif kind == 'choice':
            if value not in extra:
                raise ConfigError('%s must be one of: %s' % (label, ', '.join(extra)))
        else:
            value = str(value or '').strip()
            if key == 'dns_over_https':
                if value and not value.startswith('https://'):
                    raise ConfigError('The DNS-over-HTTPS address must start with https://')
                value = value or None
            elif key == 'definitions_ref' and not re.fullmatch(r'[\w./-]+', value):
                raise ConfigError('Use a Jackett branch, tag or commit, e.g. master')
        self.data[key] = value
        self.changes['options'][key] = value

    def save(self):
        """Write only this window's changes on top of the file as it is now on disk, so indexers the plugin
        added meanwhile are kept. Never overwrites an invalid file."""
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding='utf-8-sig') as f:
                    fresh = json.load(f)
                if not isinstance(fresh, dict):
                    raise ValueError('the top level must be an object { ... }')
            except ValueError as e:
                raise ConfigError('jackettless.json changed on disk and is not valid JSON any more (%s): '
                                  'nothing was saved' % e)
        else:
            fresh = copy.deepcopy(self.jl.DEFAULT_CONFIG)
        if not isinstance(fresh.get('indexers'), dict):
            fresh['indexers'] = {i: {} for i in self.jl.as_list(fresh.get('indexers'))}
        fresh.update(self.changes['options'])
        for ident, value in self.changes['indexers'].items():
            if value is None:
                fresh['indexers'].pop(ident, None)
            else:
                fresh['indexers'][ident] = value
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.jl._write_config(self.path, fresh)  # noqa: SLF001
        self.disk = fresh
        self.data = copy.deepcopy(fresh)
        self.changes = {'options': {}, 'indexers': {}}

    def unpause(self, ids):
        path = os.path.join(self.data_dir, 'state.json')
        with self.jl._STATE_LOCK:  # noqa: SLF001
            state = self.jl._read_state_file(self.data_dir)  # noqa: SLF001
            health = state.get('health') if isinstance(state.get('health'), dict) else {}
            for ident in ids:
                health.pop(ident, None)
            state['health'] = health
            self.jl._atomic_write(path, json.dumps(state, indent=1).encode('utf-8'))  # noqa: SLF001

    def test(self, ident, query=''):
        """Search one indexer with the settings as they are in the window (saved or not)."""
        cfg = copy.deepcopy(self.jl.DEFAULT_CONFIG)
        cfg.update(copy.deepcopy(self.data))
        cfg.update({'dedup': 'off', 'report_errors': 'none', 'backoff': False, '_path': None})
        rows = []
        started = time.time()
        summary = self.jl.run_search(query, 'all', rows.append, cfg, self.data_dir, only=[ident])
        outcome = summary.get(ident)
        results = [r for r in rows if not r.get('link', '').endswith(self.jl.ERROR_MARK)]
        return {'id': ident, 'seconds': round(time.time() - started, 1), 'results': len(results),
                'error': outcome if isinstance(outcome, str) else None,
                'sample': [r['name'] for r in results[:5]]}


# ---------------------------------------------------------------------------
# window (tkinter): a thin layer over ConfigModel
# ---------------------------------------------------------------------------

def open_with_system(path):
    if sys.platform.startswith('win'):
        os.startfile(path)  # noqa: S606 - opens the user's own file with its associated editor
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', '-t', path])  # noqa: S603,S607
    else:
        subprocess.Popen(['xdg-open', path])  # noqa: S603,S607


class App:
    STATES = ('All', 'on', 'off', 'paused', 'failing', 'not added')
    TYPES = ('All', 'public', 'semi-private', 'private')

    def __init__(self, root, path=None):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk, self.root = tk, ttk, root
        self.model = None
        self.busy = False
        root.title('jackettless settings')
        root.geometry('1040x660')
        root.minsize(820, 480)
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.bind_all('<Control-s>', lambda e: self.save())
        self._build_menu()
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill='both', expand=True, padx=8, pady=(8, 0))
        self.tab_indexers = ttk.Frame(self.notebook, padding=8)
        self.tab_options = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(self.tab_indexers, text='Indexers')
        self.notebook.add(self.tab_options, text='Options')
        self._build_footer()
        self._build_indexers_tab()
        if path:
            self.open_path(path)
        else:
            self.status.set('Open your jackettless.json with File → Open… (it is in qBittorrent\'s nova3/engines folder).')

    # -- building ------------------------------------------------------------------

    def _build_menu(self):
        tk = self.tk
        menu = tk.Menu(self.root)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label='Open…', command=self.ask_open)
        file_menu.add_command(label='Reload from disk', command=self.reload)
        file_menu.add_command(label='Open in text editor', command=self.open_in_editor)
        file_menu.add_separator()
        file_menu.add_command(label='Save', accelerator='Ctrl+S', command=self.save)
        file_menu.add_separator()
        file_menu.add_command(label='Exit', command=self.close)
        menu.add_cascade(label='File', menu=file_menu)
        help_menu = tk.Menu(menu, tearoff=False)
        help_menu.add_command(label='Documentation', command=lambda: webbrowser.open(PROJECT_URL + '#readme'))
        help_menu.add_command(label='Jackett definitions',
                              command=lambda: webbrowser.open('https://github.com/Jackett/Jackett/tree/master/'
                                                              'src/Jackett.Common/Definitions'))
        menu.add_cascade(label='Help', menu=help_menu)
        self.root.config(menu=menu)

    def _build_footer(self):
        tk, ttk = self.tk, self.ttk
        bar = ttk.Frame(self.root, padding=(8, 6))
        bar.pack(fill='x')
        self.status = tk.StringVar()
        ttk.Label(bar, textvariable=self.status, anchor='w').pack(side='left', fill='x', expand=True)
        self.save_button = ttk.Button(bar, text='Save', command=self.save, state='disabled')
        self.save_button.pack(side='right')
        self.discard_button = ttk.Button(bar, text='Discard changes', command=self.discard, state='disabled')
        self.discard_button.pack(side='right', padx=6)

    def _build_indexers_tab(self):
        tk, ttk = self.tk, self.ttk
        frame = self.tab_indexers
        filters = ttk.Frame(frame)
        filters.pack(fill='x')
        self.f_text = tk.StringVar()
        self.f_type = tk.StringVar(value='All')
        self.f_lang = tk.StringVar(value='All')
        self.f_state = tk.StringVar(value='All')
        ttk.Label(filters, text='Search').pack(side='left')
        entry = ttk.Entry(filters, textvariable=self.f_text, width=26)
        entry.pack(side='left', padx=(4, 12))
        for label, var, values, width in (('Type', self.f_type, self.TYPES, 12), ('State', self.f_state, self.STATES, 10)):
            ttk.Label(filters, text=label).pack(side='left')
            ttk.Combobox(filters, textvariable=var, values=values, state='readonly', width=width).pack(
                side='left', padx=(4, 12))
        ttk.Label(filters, text='Language').pack(side='left')
        self.lang_box = ttk.Combobox(filters, textvariable=self.f_lang, values=('All',), state='readonly', width=9)
        self.lang_box.pack(side='left', padx=(4, 12))
        for var in (self.f_text, self.f_type, self.f_lang, self.f_state):
            var.trace_add('write', lambda *a: self.refresh_list())
        self.count = tk.StringVar()
        ttk.Label(filters, textvariable=self.count, foreground='gray').pack(side='right')

        body = ttk.Frame(frame)
        body.pack(fill='both', expand=True, pady=8)
        columns = ('on', 'name', 'id', 'type', 'language', 'state')
        self.tree = ttk.Treeview(body, columns=columns, show='headings', selectmode='extended')
        widths = {'on': 40, 'name': 230, 'id': 170, 'type': 90, 'language': 70, 'state': 300}
        self.sort_key, self.sort_reverse = 'name', False
        for col in columns:
            self.tree.heading(col, text=col.capitalize() if col != 'on' else 'On',
                              command=lambda c=col: self.sort_by(c))
            self.tree.column(col, width=widths[col], anchor='center' if col == 'on' else 'w',
                             stretch=col in ('name', 'state'))
        scroll = ttk.Scrollbar(body, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        self.tree.bind('<Double-1>', lambda e: self.configure_selected())
        self.tree.bind('<<TreeviewSelect>>', lambda e: self.show_description())
        self.tree.tag_configure('off', foreground='gray')
        self.tree.tag_configure('not added', foreground='gray')
        self.tree.tag_configure('paused', foreground='#b26a00')
        self.tree.tag_configure('failing', foreground='#b26a00')

        self.description = tk.StringVar()
        ttk.Label(frame, textvariable=self.description, foreground='gray', wraplength=980, justify='left').pack(
            fill='x')
        buttons = ttk.Frame(frame)
        buttons.pack(fill='x', pady=(8, 0))
        for text, command in (('Turn on', lambda: self.set_enabled(True)), ('Turn off', lambda: self.set_enabled(False)),
                              ('Turn on all shown', lambda: self.set_enabled(True, shown=True)),
                              ('Turn off all shown', lambda: self.set_enabled(False, shown=True)),
                              ('Unpause', self.unpause), ('Settings / login…', self.configure_selected),
                              ('Test…', self.test_selected), ('Remove', self.remove_selected)):
            ttk.Button(buttons, text=text, command=command).pack(side='left', padx=(0, 6))
        self.download_button = ttk.Button(buttons, text='Download definitions', command=self.download_definitions)
        self.download_button.pack(side='right')

    def _build_options_tab(self):
        tk, ttk = self.tk, self.ttk
        for child in self.tab_options.winfo_children():
            child.destroy()
        self.option_vars = {}
        for row, (key, kind, label, help_text, extra) in enumerate(OPTIONS):
            ttk.Label(self.tab_options, text=label).grid(row=row, column=0, sticky='w', pady=4)
            value = self.model.option(key)
            if kind == 'bool':
                var = tk.BooleanVar(value=bool(value))
                widget = ttk.Checkbutton(self.tab_options, variable=var)
            elif kind == 'int':
                var = tk.StringVar(value=str(value))
                widget = ttk.Spinbox(self.tab_options, from_=extra[0], to=extra[1], textvariable=var, width=8)
            elif kind == 'choice':
                var = tk.StringVar(value=str(value))
                widget = ttk.Combobox(self.tab_options, textvariable=var, values=extra, state='readonly', width=10)
            else:
                var = tk.StringVar(value=value or '')
                widget = ttk.Combobox(self.tab_options, textvariable=var, values=extra, width=34)
            widget.grid(row=row, column=1, sticky='w', padx=12)
            ttk.Label(self.tab_options, text=help_text, foreground='gray').grid(row=row, column=2, sticky='w')
            var.trace_add('write', lambda *a, k=key, v=var: self.option_changed(k, v))
            self.option_vars[key] = var

    # -- file handling ---------------------------------------------------------------

    def open_path(self, path):
        if self.model is not None and self.model.dirty and not self._confirm_discard():
            return
        try:
            plugin = load_plugin(path)
        except Exception as e:  # noqa: BLE001
            self.error('Could not load the jackettless plugin: %s' % e)
            return
        model = ConfigModel(plugin, path)
        try:
            model.load()
        except ConfigError as e:
            if not self._handle_invalid(model, str(e)):
                return
        self.model = model
        prefs = read_prefs()
        prefs['last_config'] = model.path
        write_prefs(prefs)
        self.root.title('jackettless settings — %s' % model.path)
        self._build_options_tab()
        languages = sorted({r['language'] for r in model.rows() if r['language']})
        self.lang_box.configure(values=('All',) + tuple(languages))
        self.refresh_list()
        source = plugin.__file__
        note = '' if model.catalog else ' No definitions yet: click "Download definitions" or run a search first.'
        self.set_status('%s (plugin %s, %s).%s' % (model.path, plugin_version(source),
                                                     'installed' if os.path.dirname(source) == os.path.dirname(
                                                         model.path) else 'from the repository', note))

    def _handle_invalid(self, model, message):
        from tkinter import messagebox
        answer = messagebox.askyesnocancel(
            'jackettless.json is not valid',
            'The file has a mistake:\n\n%s\n\nYes: open it in a text editor to fix it.\n'
            'No: start again from the default settings (a copy is saved as jackettless.json.bak).\n'
            'Cancel: do nothing.' % message, icon='warning')
        if answer is True:
            open_with_system(model.path)
            return False
        if answer is False:
            model.reset_to_defaults()
            return True
        return False

    def ask_open(self):
        from tkinter import filedialog
        start = os.path.dirname(self.model.path) if self.model else next(
            (d for d in engines_dirs() if os.path.isdir(d)), os.path.expanduser('~'))
        path = filedialog.askopenfilename(title='Open jackettless.json', initialdir=start,
                                          filetypes=[('jackettless settings', 'jackettless.json'), ('JSON', '*.json')])
        if path:
            self.open_path(path)

    def reload(self):
        if self.model:
            self.open_path(self.model.path)

    def open_in_editor(self):
        if self.model and os.path.exists(self.model.path):
            open_with_system(self.model.path)

    def save(self):
        if not self.model or not self.model.dirty:
            return True
        try:
            self.model.save()
        except (ConfigError, OSError) as e:
            self.error(str(e))
            return False
        self.refresh_list()
        self.set_status('Saved. qBittorrent uses the new settings in the next search.')
        return True

    def discard(self):
        if self.model and self.model.dirty and self._confirm_discard():
            self.model.changes = {'options': {}, 'indexers': {}}
            self.open_path(self.model.path)

    def _confirm_discard(self):
        from tkinter import messagebox
        return messagebox.askyesno('Unsaved changes', 'Discard the changes you have not saved?')

    def close(self):
        if self.model and self.model.dirty:
            from tkinter import messagebox
            answer = messagebox.askyesnocancel('Unsaved changes', 'Save your changes before closing?')
            if answer is None or (answer and not self.save()):
                return
        self.root.destroy()

    # -- list ---------------------------------------------------------------------------

    def visible_rows(self):
        if not self.model:
            return []
        text = self.f_text.get().strip().lower()
        out = []
        for row in self.model.rows():
            if text and text not in ('%s %s %s' % (row['id'], row['name'], row['description'])).lower():
                continue
            if self.f_type.get() != 'All' and row['type'] != self.f_type.get():
                continue
            if self.f_lang.get() != 'All' and row['language'] != self.f_lang.get():
                continue
            if self.f_state.get() != 'All' and row['state_key'] != self.f_state.get():
                continue
            out.append(row)
        key = self.sort_key if self.sort_key != 'on' else 'enabled'
        out.sort(key=lambda r: (str(r.get(key)).lower(), r['name'].lower()), reverse=self.sort_reverse)
        return out

    def refresh_list(self):
        if not hasattr(self, 'tree'):
            return
        selected = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        rows = self.visible_rows()
        for row in rows:
            mark = '✔' if row['enabled'] else ('—' if row['enabled'] is False else '')
            name = row['name'] + ('  🔑' if row['login'] else '')
            self.tree.insert('', 'end', iid=row['id'], values=(mark, name, row['id'], row['type'], row['language'],
                                                                  row['state']), tags=(row['state_key'],))
        keep = [i for i in selected if self.tree.exists(i)]
        if keep:
            self.tree.selection_set(keep)
        if self.model:
            every = self.model.rows()
            self.count.set('%d shown · %d on · %d paused' % (
                len(rows), sum(1 for r in every if r['state_key'] in ('on', 'failing')),
                sum(1 for r in every if r['state_key'] == 'paused')))
        self._update_buttons()

    def sort_by(self, column):
        self.sort_reverse = not self.sort_reverse if self.sort_key == column else False
        self.sort_key = column
        self.refresh_list()

    def selected_ids(self):
        return list(self.tree.selection())

    def show_description(self):
        ids = self.selected_ids()
        if self.model and len(ids) == 1:
            row = next((r for r in self.model.rows() if r['id'] == ids[0]), None)
            self.description.set(row['description'] if row else '')
        else:
            self.description.set('%d selected' % len(ids) if ids else '')

    def _update_buttons(self):
        dirty = bool(self.model and self.model.dirty)
        self.save_button.configure(state='normal' if dirty else 'disabled')
        self.discard_button.configure(state='normal' if dirty else 'disabled')
        if dirty:
            self.set_status('Unsaved changes. Save (Ctrl+S) to use them in qBittorrent.')

    def set_status(self, text):
        self.status.set(text)

    def error(self, text):
        from tkinter import messagebox
        messagebox.showerror('jackettless settings', text)

    # -- actions ---------------------------------------------------------------------------

    def _need(self, single=False):
        ids = self.selected_ids()
        if not self.model or not ids:
            self.set_status('Select an indexer first.')
            return None
        if single and len(ids) > 1:
            self.set_status('Select only one indexer.')
            return None
        return ids

    def set_enabled(self, enabled, shown=False):
        if not self.model:
            return
        ids = [r['id'] for r in self.visible_rows()] if shown else self._need()
        if not ids:
            return
        private = [i for i in ids if enabled and self.model.entry(i) is None and
                   self.model.catalog.get(i, {}).get('type') in ('private', 'semi-private')]
        if private and not shown and len(ids) == 1:
            self.configure_selected()  # private trackers need a login first
            return
        ids = [i for i in ids if i not in private]
        self.model.set_enabled(ids, enabled)
        self.refresh_list()
        if private:
            self.set_status('%d private tracker(s) skipped: they need a login (Settings / login…).' % len(private))

    def unpause(self):
        ids = self._need()
        if ids:
            self.model.unpause(ids)
            self.refresh_list()
            self.set_status('%d indexer(s) will be searched again in the next search.' % len(ids))

    def remove_selected(self):
        ids = self._need()
        if not ids:
            return
        from tkinter import messagebox
        if not messagebox.askyesno('Remove', 'Remove %d indexer(s) and their settings from jackettless.json?\n\n'
                                   'Public ones come back on the next search while "Search every public '
                                   'indexer" is on; use "Turn off" to keep them out.' % len(ids)):
            return
        for ident in ids:
            self.model.remove_indexer(ident)
        self.refresh_list()

    def download_definitions(self):
        if not self.model or self.busy:
            return
        self.set_status('Downloading definitions from Jackett…')
        self._run_background(self.model.download_definitions, self._downloaded)

    def _downloaded(self, ok, error=None):
        if error or not ok:
            self.error('Could not download the definitions: %s' % (error or 'GitHub could not be reached'))
        languages = sorted({r['language'] for r in self.model.rows() if r['language']})
        self.lang_box.configure(values=('All',) + tuple(languages))
        self.refresh_list()
        self.set_status('%d definitions available.' % len(self.model.catalog))

    def test_selected(self):
        ids = self._need(single=True)
        if not ids or self.busy:
            return
        from tkinter import simpledialog
        query = simpledialog.askstring('Test %s' % ids[0], 'Search words (leave empty for the latest releases):',
                                       parent=self.root)
        if query is None:
            return
        self.set_status('Testing %s… (settings as shown here, saved or not)' % ids[0])
        self._run_background(lambda: self.model.test(ids[0], query), self._tested)

    def _tested(self, result, error=None):
        from tkinter import messagebox
        self.refresh_list()
        if error:
            self.error('Test failed: %s' % error)
            return
        if result['error']:
            text = 'Failed after %ss:\n\n%s' % (result['seconds'], result['error'])
        else:
            text = '%d result(s) in %ss.' % (result['results'], result['seconds'])
            if result['sample']:
                text += '\n\n' + '\n'.join(result['sample'])
        self.set_status('Test of %s finished.' % result['id'])
        messagebox.showinfo('Test %s' % result['id'], text)

    def _run_background(self, work, done):
        self.busy = True
        holder = {}

        def runner():
            try:
                holder['result'] = work()
            except Exception as e:  # noqa: BLE001
                holder['error'] = str(e)

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()

        def poll():
            if thread.is_alive():
                self.root.after(200, poll)
                return
            self.busy = False
            done(holder.get('result'), holder.get('error'))

        self.root.after(200, poll)

    def option_changed(self, key, var):
        try:
            self.model.set_option(key, var.get())
        except ConfigError as e:
            self.set_status(str(e))
            return
        except Exception:  # noqa: BLE001 - e.g. a half-typed number in a Spinbox
            return
        self._update_buttons()

    def configure_selected(self):
        ids = self._need(single=True)
        if ids:
            SettingsDialog(self, ids[0])


class SettingsDialog:
    """Form for one indexer, built from its definition's settings."""

    def __init__(self, app, ident):
        tk, ttk = app.tk, app.ttk
        self.app = app
        self.ident = ident
        try:
            self.schema = app.model.settings_schema(ident)
        except Exception as e:  # noqa: BLE001
            app.error('Could not read the definition of %s: %s' % (ident, e))
            return
        entry = app.model.entry(ident) or {}
        self.win = win = tk.Toplevel(app.root)
        win.title('%s — settings' % self.schema['name'])
        win.transient(app.root)
        win.resizable(True, False)
        frame = ttk.Frame(win, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='%s (%s)' % (self.schema['name'], self.schema['type'] or '?'),
                  font=('TkDefaultFont', 11, 'bold')).grid(row=0, column=0, columnspan=3, sticky='w')
        ttk.Label(frame, text=self.schema['description'], foreground='gray', wraplength=520, justify='left').grid(
            row=1, column=0, columnspan=3, sticky='w', pady=(0, 8))
        self.enabled = tk.BooleanVar(value=entry.get('enabled') is not False)
        ttk.Checkbutton(frame, text='Use this indexer', variable=self.enabled).grid(row=2, column=0, columnspan=3,
                                                                                   sticky='w', pady=(0, 6))
        self.vars = {}
        row = 3
        for field in self.schema['fields']:
            kind, name = field['type'], field['name']
            if kind == 'info':
                ttk.Label(frame, text=field['text'], foreground='gray', wraplength=520, justify='left').grid(
                    row=row, column=0, columnspan=3, sticky='w', pady=2)
                row += 1
                continue
            ttk.Label(frame, text=field['label']).grid(row=row, column=0, sticky='nw', pady=3)
            current = entry.get(name)
            if kind == 'checkbox':
                default = str(field.get('default')).lower() == 'true'
                var = tk.BooleanVar(value=bool(current) if current is not None else default)
                ttk.Checkbutton(frame, variable=var).grid(row=row, column=1, sticky='w', padx=8)
            elif kind == 'select' and field['options']:
                labels = [text for _, text in field['options']]
                by_value = dict(field['options'])
                value = str(current if current is not None else field.get('default') or field['options'][0][0])
                var = tk.StringVar(value=by_value.get(value, value))
                ttk.Combobox(frame, textvariable=var, values=labels, state='readonly', width=40).grid(
                    row=row, column=1, sticky='we', padx=8)
            elif kind == 'multi-select' and field['options']:
                box = tk.Listbox(frame, selectmode='multiple', height=min(6, len(field['options'])), exportselection=False)
                chosen = [str(x) for x in (current if isinstance(current, list) else field['defaults'])]
                for i, (value, text) in enumerate(field['options']):
                    box.insert('end', text)
                    if value in chosen:
                        box.selection_set(i)
                box.grid(row=row, column=1, sticky='we', padx=8)
                var = box
            else:
                var = tk.StringVar(value='' if current is None else str(current))
                widget = ttk.Entry(frame, textvariable=var, width=44, show='•' if kind == 'password' else '')
                widget.grid(row=row, column=1, sticky='we', padx=8)
                if kind == 'password':
                    shown = tk.BooleanVar(value=False)
                    ttk.Checkbutton(frame, text='show', variable=shown,
                                    command=lambda w=widget, s=shown: w.configure(show='' if s.get() else '•')).grid(
                        row=row, column=2, sticky='w')
            self.vars[name] = (field, var)
            row += 1
        buttons = ttk.Frame(frame)
        buttons.grid(row=row, column=0, columnspan=3, sticky='e', pady=(12, 0))
        ttk.Button(buttons, text='Cancel', command=win.destroy).pack(side='right')
        ttk.Button(buttons, text='OK', command=self.ok).pack(side='right', padx=6)
        frame.columnconfigure(1, weight=1)
        win.bind('<Escape>', lambda e: win.destroy())
        win.grab_set()

    def ok(self):
        settings = {'enabled': self.enabled.get()}
        for name, (field, var) in self.vars.items():
            kind = field['type']
            if kind == 'checkbox':
                value = bool(var.get())
                if value == (str(field.get('default')).lower() == 'true'):
                    continue  # keep the file short: defaults are not written
            elif kind == 'select' and field['options']:
                by_label = {text: value for value, text in field['options']}
                value = by_label.get(var.get(), var.get())
                if value == str(field.get('default')):
                    continue
            elif kind == 'multi-select' and field['options']:
                value = [field['options'][i][0] for i in var.curselection()]
                if value == field['defaults']:
                    continue
            else:
                value = var.get().strip()
            settings[name] = value
        self.app.model.set_indexer_settings(self.ident, settings)
        self.win.destroy()
        self.app.refresh_list()


def main(argv=None):
    ap = argparse.ArgumentParser(description='jackettless settings window')
    ap.add_argument('--config', help='path to jackettless.json (default: the last one used, or qBittorrent\'s)')
    args = ap.parse_args(argv)
    try:
        import tkinter as tk
    except ImportError:
        sys.stderr.write('This window needs tkinter. On Linux, install the python3-tk package.\n')
        return 1
    if sys.platform.startswith('win'):
        try:  # crisp text on high-DPI screens
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            pass
    root = tk.Tk()
    App(root, args.config or default_config_path())
    root.mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
