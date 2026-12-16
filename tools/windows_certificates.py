"""Let Windows fetch missing public root certificates before Python downloads.

Windows installs many trusted roots only when one of its own components first
needs them. Python reads the roots that are already installed and never triggers
that step, so a new PC can reject valid download sites with
CERTIFICATE_VERIFY_FAILED. Certificate checks are never disabled here: Windows
validates the site itself, then Python checks it again.
"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 20
# The URL is passed in the environment, so it is never parsed as a command.
SCRIPT = ("$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';"
          "try{Invoke-WebRequest -UseBasicParsing -Method Head -TimeoutSec %d "
          "-Uri $env:RGB_MOCAP_CERTIFICATE_URL|Out-Null}catch{$_.Exception.Message}" % TIMEOUT)


def one_per_host(urls):
    hosts = {}
    for url in urls:
        parts = urllib.parse.urlsplit(url or '')
        if parts.scheme == 'https' and parts.hostname:
            hosts.setdefault(parts.hostname, url)
    return hosts


def rejected(url):
    """The certificate error Python reports for this URL, or None.

    Other errors (offline, HTTP status, timeout) belong to the download itself.
    """
    request = urllib.request.Request(url, method='HEAD', headers={'User-Agent': 'RGBMoCap-Setup/1'})
    try:
        urllib.request.urlopen(request, timeout=TIMEOUT).close()
    except urllib.error.HTTPError as exc:
        exc.close()
    except (OSError, ValueError) as exc:
        reason = getattr(exc, 'reason', exc)
        if isinstance(reason, ssl.SSLCertVerificationError):
            return reason
    except Exception:
        pass
    return None


def ask_windows(url):
    """Validate the URL with Windows, which installs a missing public root."""
    powershell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    try:
        result = subprocess.run([str(powershell), '-NoProfile', '-NonInteractive', '-Command', SCRIPT],
                                env=dict(os.environ, RGB_MOCAP_CERTIFICATE_URL=url), stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, errors='replace', timeout=TIMEOUT * 3)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return (result.stdout + result.stderr).strip()


def prepare(urls):
    """Repair trust for each download host. Returns the hosts Python still rejects."""
    hosts = one_per_host(urls)
    if not hosts:
        return []
    with ThreadPoolExecutor(8) as pool:
        errors = dict(zip(hosts, pool.map(rejected, hosts.values())))
    failed = []
    for host, error in errors.items():
        if error is None:
            continue
        print('Python does not trust the certificate for ' + host + ' yet. Asking Windows to validate it...', flush=True)
        answer = ask_windows(hosts[host])
        error = rejected(hosts[host])
        if error is None:
            print('Certificate ready: ' + host, flush=True)
            continue
        failed.append(host)
        print('The certificate for ' + host + ' is still not trusted: ' + error.verify_message +
              ('. Windows reported: ' + answer if answer else '') +
              '\nCheck the Windows date and time, run Windows Update, and check whether antivirus, a proxy or a'
              ' company policy inspects HTTPS or blocks automatic root certificate updates.'
              ' Then rerun the installer.', flush=True)
    return failed
