#!/usr/bin/env python3
"""Sync skladu Tozame v cloudu (cloudová úloha Claude). Data připravuje Cloudflare Worker
tozame-stock-feed do větve `stock-data`, stav a log jsou ve větvi `stock-state` (složka cloud/).

Před použitím: git fetch origin stock-data  (skript čte soubory přes `git show origin/stock-data:...`)

  plan SRC                  SRC = mij | hobbychef. JSON: feed_age_hours, feed_error, changes, audit, audit_size
  mark SRC KOD=POCET...     uloží úspěšně zapsané hodnoty do stavu
  done SRC K                posune kurzor průběžné kontroly o K kódů
  webplan                   JSON hide/unhide/info pro viditelnost MIJ podle webu MIJ
  mark-hidden KOD=GUID...   zapíše produkty skryté synchronizací
  mark-shown KOD...         odebere je ze seznamu skrytých
  newplan                   JSON nových produktů MIJ (ve feedu skladem, na webu MIJ, v Shoptetu nejsou), které ještě
                            nebyly oznámené; rovnou je zapíše do nove-produkty-videno.json (první běh = jen výchozí stav)
  log TEXT                  připíše řádek do log.txt (čas Europe/Prague)
"""
import csv, io, json, os, re, subprocess, sys, datetime as dt, xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo('Europe/Prague')
AUDIT = 80
FULL_MAX = 200   # vic rozdilu najednou = spis chyba dat, denni kontrolu katalogu neprovadet
MIJ_RESERVE = 2  # zasoba MIJ do tohoto poctu vcetne se v Shoptetu zapise jako 0 (od 8. 12. 2026)
FEEDS = {'mij': 'stock_import.xml', 'hobbychef': 'stock_import_hobbychef.xml'}
HIDDEN = os.path.join(HERE, 'mij-web-skryto.json')
LOG = os.path.join(HERE, 'log.txt')
SEEN = os.path.join(HERE, 'nove-produkty-videno.json')


def data(name):
    return subprocess.run(['git', 'show', f'origin/stock-data:{name}'], cwd=HERE, check=True, capture_output=True).stdout


def jload(p, default):
    return json.load(open(p)) if os.path.exists(p) else default


def paths(src):
    suf = '' if src == 'mij' else '-' + src
    return os.path.join(HERE, f'state{suf}.json'), os.path.join(HERE, f'cursor{suf}.txt')


def feed_of(src):
    feed = {}
    for i in ET.fromstring(data(FEEDS[src])):
        c = (i.findtext('CODE') or '').strip(); a = i.findtext('STOCK/AMOUNT')
        if c and a is not None:
            n = int(a)
            # rezerva MIJ: posledni kusy u MIJ casto zmizi driv, nez sync dobehne -> do 2 ks vcetne prodavame 0
            feed[c] = 0 if src == 'mij' and n <= MIJ_RESERVE else n
    return feed


def full_check(src, feed, status):
    """Denni kontrola celeho katalogu z exportu Shoptetu (jednou denne pro kazdy zdroj).
    Vraci kody k provereni navic k auditu. Skutecny sklad si uloha stejne zjisti pred zapisem."""
    marker = os.path.join(HERE, f'full-{src}.txt')
    today = f"{dt.datetime.now(TZ).date()}"
    if os.path.exists(marker) and open(marker).read().strip() == today:
        return [], 'dnes uz hotovo'
    if not status.get('shoptet', {}).get('ok'):
        return [], 'export Shoptetu neni k dispozici'
    d = json.loads(data('shoptet-diff.json'))
    age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(d['at'].replace('Z', '+00:00'))).total_seconds() / 3600
    if age > 6:
        return [], f'export Shoptetu je stary {age:.0f} h'
    items = [{'code': c, 'target': feed[c]} for c, have in sorted(d['stock'].items()) if c in feed and have != feed[c]]
    if src == 'mij':
        items += [{'code': c, 'target': n} for c, n in sorted(d['sets'].items())]
    if len(items) > FULL_MAX:
        return [], f'podezrele mnoho rozdilu ({len(items)}), nezapisuje se'
    open(marker, 'w').write(today)
    return items, f'hotovo, rozdilu {len(items)}'


def log(msg):
    with open(LOG, 'a') as f:
        f.write(f"{dt.datetime.now(TZ):%Y-%m-%d %H:%M} {msg}\n")


def main():
    a = sys.argv[1:]
    cmd = a[0] if a else ''
    if cmd == 'plan':
        src = a[1]; st_p, cur_p = paths(src)
        status = json.loads(data('status.json'))
        s = status.get('hobbychef' if src == 'hobbychef' else 'mij', {})
        age = None
        if s.get('at'):
            age = round((dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(s['at'].replace('Z', '+00:00'))).total_seconds() / 3600, 1)
        feed = feed_of(src); st = jload(st_p, {})
        ch = [{'code': c, 'target': v, 'last': st.get(c)} for c, v in sorted(feed.items()) if st.get(c) != v]
        codes = sorted(feed); cur = int(open(cur_p).read()) if os.path.exists(cur_p) else 0
        changed = {x['code'] for x in ch}
        audit = [{'code': codes[(cur + i) % len(codes)], 'target': feed[codes[(cur + i) % len(codes)]]} for i in range(min(AUDIT, len(codes)))]
        audit = [x for x in audit if x['code'] not in changed]
        extra, full = [], 'preskoceno (stary nebo chybny feed)'
        if s.get('ok', True) and age is not None and age <= 36:
            extra, full = full_check(src, feed, status)
        have = changed | {x['code'] for x in audit}
        audit += [x for x in extra if x['code'] not in have]
        print(json.dumps({'source': src, 'feed_age_hours': age, 'feed_error': None if s.get('ok', True) else s.get('error'),
                          'feed_items': len(feed), 'changes': ch, 'audit': audit, 'audit_size': AUDIT, 'full_check': full}, ensure_ascii=False))
    elif cmd == 'mark':
        src = a[1]; st_p, _ = paths(src); st = jload(st_p, {}); n = 0
        for kv in a[2:]:
            c, v = kv.split('='); st[c] = int(v); n += 1
        json.dump(st, open(st_p, 'w'), indent=0, sort_keys=True); print('ok', n)
    elif cmd == 'done':
        src = a[1]; _, cur_p = paths(src); cur = int(open(cur_p).read()) if os.path.exists(cur_p) else 0
        open(cur_p, 'w').write(str(cur + int(a[2]))); print('ok', cur + int(a[2]))
    elif cmd == 'webplan':
        status = json.loads(data('status.json'))
        web = json.loads(data('mij-web.json')); vis = json.loads(data('tozame-mij-visible.json'))
        webset = set(web['codes']); hidden = jload(HIDDEN, {})
        feed = {}
        for i in ET.fromstring(data('stock_import.xml')):
            c = (i.findtext('CODE') or '').strip()
            if c:
                feed[c] = (int(i.findtext('STOCK/AMOUNT') or 0), (i.findtext('EAN') or '').strip())
        ean2 = {v[1]: k for k, v in feed.items() if v[1]}
        hide = []
        for it in vis:
            code = it['code']; mc = code if code in feed else ean2.get(it.get('gtin') or '')
            if mc is None or mc in webset or code in hidden:
                continue
            hide.append({'code': code, 'mij': mc, 'mij_stock': feed[mc][0], 'name': it.get('title'), 'url': it.get('link')})
        unhide = [{'code': k, **v} for k, v in hidden.items() if (k in webset or k.replace('-', '') in webset)]
        ages = {}
        for k in ('mijweb', 'google', 'mij'):
            at = status.get(k, {}).get('at')
            ages[k] = round((dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(at.replace('Z', '+00:00'))).total_seconds() / 3600, 1) if at else None
        fresh = all(v is not None and v <= 36 for v in ages.values())
        ok = bool(web.get('safe')) and fresh
        info = {'mij_web_urls': web.get('urls'), 'mij_web_codes': len(webset), 'unreadable_count': web.get('unreadable_count'),
                'data_age_hours': ages, 'safe': ok}
        if not ok:
            hide = []
        print(json.dumps({'hide': hide, 'unhide': unhide if ok else [], 'info': info}, ensure_ascii=False, indent=1))
    elif cmd == 'mark-hidden':
        hidden = jload(HIDDEN, {})
        for kv in a[1:]:
            k, g = kv.split('=', 1); hidden[k] = {'guid': g, 'od': f"{dt.datetime.now(TZ).date()}"}
        json.dump(hidden, open(HIDDEN, 'w'), indent=1, ensure_ascii=False, sort_keys=True); print('ok')
    elif cmd == 'mark-shown':
        hidden = jload(HIDDEN, {})
        for k in a[1:]:
            hidden.pop(k, None)
        json.dump(hidden, open(HIDDEN, 'w'), indent=1, ensure_ascii=False, sort_keys=True); print('ok')
    elif cmd == 'newplan':
        status = json.loads(data('status.json')); web = json.loads(data('mij-web.json'))
        webset = set(web['codes']); ages = {}
        for k in ('mij', 'mijweb'):
            at = status.get(k, {}).get('at')
            ages[k] = round((dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(at.replace('Z', '+00:00'))).total_seconds() / 3600, 1) if at else None
        ok = bool(web.get('safe')) and all(v is not None and v <= 36 for v in ages.values())
        cand = {}
        for r in csv.DictReader(io.StringIO(data('unmatched_products.csv').decode('utf-8')), delimiter=';'):
            c = (r.get('mijeurope_code') or '').strip(); c = c[3:] if c.startswith('MIJ') else c
            try:
                n = int(float(r.get('stock') or 0))
            except ValueError:
                n = 0
            if n > 0 and c in webset and not c.startswith('X') and not re.fullmatch(r'\d+', c):
                cand[c] = {'code': c, 'stock': n, 'name': r.get('name'), 'ean': r.get('mijeurope_ean')}
        first = not os.path.exists(SEEN); seen = jload(SEEN, {})
        new = [] if first else [v for k, v in sorted(cand.items()) if k not in seen]
        if ok:
            today = f"{dt.datetime.now(TZ).date()}"
            for k, v in cand.items():
                seen.setdefault(k, {'od': today, 'name': v['name']})
            json.dump(seen, open(SEEN, 'w'), indent=1, ensure_ascii=False, sort_keys=True)
        else:
            new = []
        print(json.dumps({'new': new, 'baseline': first and ok, 'waiting': sorted(cand), 'info': {'data_age_hours': ages, 'safe': ok}},
                         ensure_ascii=False, indent=1))
    elif cmd == 'log':
        log(' '.join(a[1:])); print('ok')
    else:
        sys.exit(__doc__)


if __name__ == '__main__':
    main()
