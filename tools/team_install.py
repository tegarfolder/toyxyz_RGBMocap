"""Choose between the full installation and the light one for team PCs.

The light lock is a subset of installer/runtime-lock.json, so both kinds use the
same pinned and verified files. Its groups have their own IDs. A later change to
the full installation therefore installs every runtime again.
"""
from pathlib import Path
import hashlib,json

TEAM='team'
LIST='installer/team-runtime.json'
PENDING='.setup/git-sync.pending'

def installed(root):
    """The kind of the existing installation: None, 'full', 'team' or 'unknown'."""
    path=Path(root)/'SETUP_RECEIPT.json'
    if not path.is_file():return None
    # An unreadable receipt must not turn a light PC into a 7.6 GB download, or
    # a worker PC into a light one. Ask instead of guessing.
    try:profile=json.loads(path.read_text(encoding='utf8')).get('profile','full')
    except (OSError,ValueError,AttributeError):return 'unknown'
    return profile if profile in ('full',TEAM) else 'unknown'

def choose(root,team,full):
    """Updates and repairs keep the installed kind."""
    current=installed(root)
    if team and (current=='full' or current=='unknown' and (Path(root)/'runtime_exmr').is_dir()):
        raise RuntimeError('This PC already has the full installation, which includes everything in the team setup. '
                           'Turn on Remote Mode in File > Remote and Backend Mode. To repair it, run install.cmd.')
    if current=='unknown' and not (team or full):
        raise RuntimeError('SETUP_RECEIPT.json is damaged. Run install_team.cmd on a team PC, or install.cmd --full on a PC that runs AI models.')
    if team or full:return TEAM if team else 'full'
    if current:return current
    # A first team setup that stopped early continues as a team setup.
    try:return TEAM if 'install_team.cmd' in (Path(root)/PENDING).read_text(encoding='utf8') else 'full'
    except OSError:return 'full'

def team_lock(root,lock):
    rules=json.loads((Path(root)/LIST).read_text(encoding='utf8'));groups=[]
    for group in lock['groups']:
        names=rules['packages'].get(group['key'])
        if names is None:continue
        packages=[p for p in group['packages'] if p['name'] in names]
        missing=set(names)-{p['name'] for p in packages}
        if missing:raise RuntimeError('The team setup lists unknown packages: '+', '.join(sorted(missing)))
        groups.append(dict(group,packages=packages,omitted=rules['omitted']))
    if [g['key'] for g in groups]!=list(rules['packages']):raise RuntimeError('The team setup lists an unknown runtime.')
    result=dict(lock,groups=groups,all_runtimes=False,fresh_free_bytes_required=rules['fresh_free_bytes_required'],
                download_bytes=sum(p['bytes'] for g in groups for p in g['packages']))
    result.pop('installed_bytes_estimate',None);result.pop('id',None)
    result['id']=hashlib.sha256(json.dumps(result,sort_keys=True).encode()).hexdigest()
    return result
