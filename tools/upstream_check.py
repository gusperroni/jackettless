# SPDX-License-Identifier: GPL-2.0-or-later
"""Check whether Jackett's core changed since the commit jackettless follows (JACKETT_CORE_REF).

Read-only: it only queries the public GitHub API. It lists the Jackett commits that touched the
Cardigann engine and its helpers since JACKETT_CORE_REF, and compares Jackett's public tracker list
(MagnetUtil.cs) with jackettless.PUBLIC_TRACKERS. Indexer definitions are not checked here: the plugin
downloads them by itself.

    python tools/upstream_check.py

Exit code 0: nothing to port. Exit code 1: something changed (listed). Exit code 2: GitHub could not be
reached. Each run makes 7 API requests; without a token GitHub allows 60 per hour, so set GITHUB_TOKEN
(or GH_TOKEN) to raise that limit, e.g. GH_TOKEN=$(gh auth token).
"""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import jackettless as jl  # noqa: E402

API = 'https://api.github.com/repos/Jackett/Jackett'
RAW = 'https://raw.githubusercontent.com/Jackett/Jackett/master/'
CORE_FILES = (
    'src/Jackett.Common/Indexers/Definitions/CardigannIndexer.cs',
    'src/Jackett.Common/Models/IndexerDefinition.cs',
    'src/Jackett.Common/Utils/MagnetUtil.cs',
    'src/Jackett.Common/Utils/DateTimeUtil.cs',
    'src/Jackett.Common/Utils/ParseUtil.cs',
    'src/Jackett.Common/Indexers/BaseIndexer.cs',
)


def fetch(url):
    headers = {'User-Agent': 'jackettless-upstream-check', 'Accept': 'application/vnd.github+json'}
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if token and url.startswith('https://api.github.com/'):  # optional: raises the API rate limit
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode('utf-8')


def main():
    try:
        ref = json.loads(fetch('%s/commits/%s' % (API, jl.JACKETT_CORE_REF)))
        since = ref['commit']['committer']['date']
        print('jackettless follows Jackett %s (%s)' % (jl.JACKETT_CORE_REF[:7], since[:10]))
        pending = 0
        for path in CORE_FILES:
            query = urllib.parse.urlencode({'path': path, 'since': since, 'per_page': 50})
            commits = [c for c in json.loads(fetch('%s/commits?%s' % (API, query)))
                       if c['sha'] != jl.JACKETT_CORE_REF]
            name = path.rsplit('/', 1)[1]
            if not commits:
                print('  %-22s no changes' % name)
                continue
            pending += len(commits)
            print('  %-22s %d change(s):' % (name, len(commits)))
            for c in commits:
                print('      %s %s %s' % (c['sha'][:7], c['commit']['committer']['date'][:10],
                                         c['commit']['message'].split('\n')[0]))
        source = fetch(RAW + 'src/Jackett.Common/Utils/MagnetUtil.cs')
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        print('could not reach GitHub: %s' % e)
        return 2
    trackers = re.findall(r'"((?:udp|https?)://[^"]+)"', source)
    if trackers == jl.PUBLIC_TRACKERS:
        print('  public trackers        same %d as Jackett' % len(trackers))
    else:
        pending += 1
        print('  public trackers        DIFFERENT from Jackett:')
        for t in trackers:
            if t not in jl.PUBLIC_TRACKERS:
                print('      + %s' % t)
        for t in jl.PUBLIC_TRACKERS:
            if t not in trackers:
                print('      - %s' % t)
        if set(trackers) == set(jl.PUBLIC_TRACKERS):
            print('      (same trackers, different order)')
    if pending:
        print('\nSomething to review. After porting it, set JACKETT_CORE_REF in jackettless.py to the newest '
              'Jackett commit.')
        return 1
    print('\nNothing to port.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
