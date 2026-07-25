import sys
sys.path.insert(0, '.')
from proxy_pool import POOLS, build_proxies_dict
from curl_cffi import requests as r

print('Checking devices against Ozon (timeout=20s)...\n')

ok = []
blocked = []
timeout = []

for pool in POOLS:
    user = pool['user']
    try:
        resp = r.get(
            'https://www.ozon.ru/',
            proxies=build_proxies_dict(pool),
            impersonate='chrome120',
            timeout=20,
        )
        fab = 'fab_' in resp.text[:1000] or 'incidentId' in resp.text[:1000]
        if fab or resp.status_code == 403:
            blocked.append(user)
            print(f'  {user}: HTTP {resp.status_code} | BLOCKED (fab/403)')
        else:
            ok.append(user)
            print(f'  {user}: HTTP {resp.status_code} | ✓ OK — clean IP!')
    except Exception as e:
        timeout.append(user)
        print(f'  {user}: TIMEOUT ({type(e).__name__})')

print(f'\n=== ИТОГ ===')
print(f'OK (чистые): {len(ok)} — {ok}')
print(f'Blocked (403/fab): {len(blocked)} — {blocked}')
print(f'Timeout (не достучаться): {len(timeout)}')
