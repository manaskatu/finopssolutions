"""Unauthenticated smoke test.  python ops/smoke_test.py https://finops.example.org
Checks /health is 200, / redirects to /login, and security headers are present."""
import sys
import urllib.error
import urllib.request

base = sys.argv[1].rstrip('/') if len(sys.argv) > 1 else sys.exit('usage: smoke_test.py https://<domain>')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(NoRedirect)


def get(path):
    try:
        r = opener.open(base + path, timeout=30)
        return r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers)


fail = 0
s, h = get('/health')
print('/health', s); fail += s != 200
s, h2 = get('/')
print('/ (expect 302 to /login)', s, h2.get('Location') or h2.get('location')); fail += s not in (301, 302, 303)
hl = {k.lower(): v for k, v in h.items()}
for hdr in ('strict-transport-security', 'x-frame-options'):
    print(hdr, 'present' if hdr in hl else 'MISSING'); fail += hdr not in hl
print('RESULT:', 'PASS' if not fail else 'FAIL')
sys.exit(1 if fail else 0)
