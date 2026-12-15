"""juicedripzz eBay auction sniper.

Every run: find single-card auctions ending soon and fresh Buy It Now
listings under MAX_BID, compare each against what the same card is listed for right now
(Buy It Now asks), and send the underpriced ones to Telegram.

Note: eBay's public API has no sold-price data, so the comp here is the
average of the 3 cheapest current Buy It Now asks for the same card (asks run
above sold prices, so the low end tracks sold best). Double-check sold comps
(130point / eBay sold) before bidding.

Env: EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""
import json
import os
import re
import statistics
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

MAX_BID = 100.0           # current bid + shipping must be under this
ENDING_WITHIN_MIN = 180   # auctions ending in the next 3 hours
NEW_BIN_WITHIN_MIN = 60   # Buy It Now listed in the last hour
DISCOUNT = 0.10           # price must be at least 10% under the comp median
MIN_COMPS = 3             # skip cards with fewer matching listings
MAX_COMP_LOOKUPS = 30     # fresh comp searches per run (cached comps are free)
GRADE_LOOKUPS = 6         # PSA 10 comp searches per run for grade-flip checks
GRADING_COST = 25         # rough cost to grade one card, $
LAST_CALL_MIN = 20        # re-ping alerted auctions ending within this many minutes
WATCH_FILE = 'watch.json'
ITEM_URL = 'https://api.ebay.com/buy/browse/v1/item/'
COMP_TTL_HOURS = 24
COMP_FILE = 'comps.json'
EBAY_FEE = 0.1325
SEEN_FILE = 'seen.json'
ET = ZoneInfo('America/Detroit')

# Each run searches half of this list (alternating), so all of it is covered every 30 min.
QUERIES = [
    # core sets
    'topps chrome football rookie', 'bowman chrome football',
    'prizm football rookie', 'optic football rookie', 'donruss football rookie auto',
    'football rookie auto /', 'football refractor numbered',
    'prizm basketball rookie', 'topps chrome basketball rookie',
    # players he flips
    'tyler shough', 'emeka egbuka', 'drew allar', 'cam ward rookie', 'jayden daniels',
    # hot parallels
    'football gold /50', 'football /25 rookie', 'football auto /99', 'color blast', 'kaboom',
    # typos: fewer bidders find these
    'prism football rookie', 'refactor football', 'autograph football rookie /',
    'toppps chrome', 'bowmen chrome', 'panani prizm', 'rookie atuo',
]
HOLD_QUERIES = ['dylan raiola auto']

BANNED = ['leaf', 'wild card', 'sage', 'onyx', 'press pass', 'lot', 'lots',
          'reprint', 'custom', 'rp', 'facsimile', 'damaged', 'crease', 'creased',
          'digital', 'break', 'pick your', 'you pick', 'choose']
NOISE = {'rc', 'rookie', 'card', 'cards', 'nfl', 'nba', 'football', 'basketball',
         'mint', 'nm', 'invest', 'hot', 'sp', 'ssp', 'case', 'hit', 'pop', 'low',
         'l@@k', 'look', 'wow', 'fire', '🔥', 'the', 'and', 'of', 'a', '-', '|'}

SEARCH_URL = 'https://api.ebay.com/buy/browse/v1/item_summary/search'
TOKEN_URL = 'https://api.ebay.com/identity/v1/oauth2/token'


def load_seen():
    try:
        with open(SEEN_FILE) as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()


def save_seen(ids):
    with open(SEEN_FILE, 'w') as f:
        json.dump(sorted(ids)[-5000:], f)


def send_telegram(text):
    token = (os.environ.get('TELEGRAM_BOT_TOKEN') or '').strip()
    chat_id = (os.environ.get('TELEGRAM_CHAT_ID') or '').strip()
    if not token or not chat_id:
        print('Telegram secrets missing; skipping alert.')
        return
    if token.lower().startswith('bot'):
        token = token[3:]
    for _ in range(2):
        try:
            r = requests.post(f'https://api.telegram.org/bot{token}/sendMessage',
                              data={'chat_id': chat_id, 'text': text,
                                    'disable_web_page_preview': 'true'}, timeout=30)
            if r.ok:
                return
            print(f'Telegram error {r.status_code}: {r.text}')
            return
        except requests.RequestException as exc:
            print(f'Telegram failed: {exc}')


def get_token():
    r = requests.post(TOKEN_URL, auth=(os.environ['EBAY_CLIENT_ID'], os.environ['EBAY_CLIENT_SECRET']),
                      data={'grant_type': 'client_credentials',
                            'scope': 'https://api.ebay.com/oauth/api_scope'}, timeout=30)
    r.raise_for_status()
    return r.json()['access_token']


def search(headers, q, buying, limit=50, sort=None, max_price=None):
    filt = [f'buyingOptions:{{{buying}}}', 'priceCurrency:USD']
    if max_price:
        filt.append(f'price:[0..{max_price}]')
    params = {'q': q, 'limit': limit, 'filter': ','.join(filt),
              'category_ids': '261328'}  # Sports Trading Card Singles
    if sort:
        params['sort'] = sort
    try:
        r = requests.get(SEARCH_URL, headers=headers, params=params, timeout=30)
        r.raise_for_status()
        return r.json().get('itemSummaries', [])
    except (requests.RequestException, ValueError) as exc:
        print(f'Search failed: {q}: {exc}')
        return []


def banned(title):
    t = f' {title.lower()} '
    return any(re.search(rf'(?<![a-z]){re.escape(b)}(?![a-z])', t) for b in BANNED)


def total_cost(item):
    try:
        price = float(item['price']['value'])
        if item.get('currentBidPrice'):
            price = float(item['currentBidPrice']['value'])
        opts = item.get('shippingOptions') or []
        ship = float((opts[0].get('shippingCost') or {}).get('value', 0)) if opts else 0.0
        return price, ship
    except (KeyError, TypeError, ValueError):
        return None, None


def load_comps():
    try:
        with open(COMP_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    cutoff = datetime.now(timezone.utc).timestamp() - COMP_TTL_HOURS * 3600
    return {k: v for k, v in data.items() if v[2] >= cutoff}


def save_comps(comps):
    with open(COMP_FILE, 'w') as f:
        json.dump(comps, f)


def card_traits(title):
    t = title.lower()
    return {
        'year': (re.findall(r'\b(20[0-3]\d)\b', t) or [None])[0],
        'serial': (re.findall(r'/\s?(\d{1,4})\b', t) or [None])[0],
        'auto': bool(re.search(r'\bauto|autograph|\bsigned', t)),
        'graded': (re.findall(r'\b(psa|bgs|sgc|cgc)\s?(\d{1,2}(?:\.5)?)', t) or [None])[0],
    }


def comp_query(title):
    words = re.findall(r"[a-z0-9/#'.]+", title.lower())
    keep = [w for w in words if w not in NOISE and not w.startswith('#') and len(w) > 1]
    return ' '.join(keep[:9])


def same_card(a, b):
    return (a['year'] == b['year'] and a['serial'] == b['serial']
            and a['auto'] == b['auto'] and a['graded'] == b['graded'])


def comp_key(title):
    t = card_traits(title)
    return f"v3|{comp_query(title)}|{t['year']}|{t['serial']}|{t['auto']}|{t['graded']}"


POINT_URL = 'https://back.130point.com/sales/'
POINT_STATE = {'blocked': False, 'tries': 0, 'hits': 0, 'status': None}


def sold_comp_130point(title, traits):
    """Recent eBay solds for the same card from 130point. Returns (avg, n) or (None, 0).
    Gives up for the rest of the run after the first block."""
    if POINT_STATE['blocked']:
        return None, 0
    POINT_STATE['tries'] += 1
    try:
        r = requests.post(POINT_URL, timeout=20,
                          data={'query': comp_query(title), 'type': '2', 'subcat': '-1',
                                'sort': 'EndTimeSoonest'},
                          headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                                   'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36',
                                   'Origin': 'https://130point.com',
                                   'Referer': 'https://130point.com/sales/'})
    except requests.RequestException as exc:
        POINT_STATE['status'] = f'error {exc.__class__.__name__}'
        POINT_STATE['blocked'] = True
        return None, 0
    POINT_STATE['status'] = r.status_code
    if r.status_code != 200 or 'cloudflare' in r.text[:3000].lower():
        POINT_STATE['blocked'] = True
        return None, 0
    prices = []
    for row in re.split(r'<tr\b', r.text)[1:]:
        m = re.search(r'data-price="([\d.]+)"', row) or re.search(r'\$\s?([\d,]+\.\d{2})', row)
        if not m:
            continue
        text = re.sub(r'<[^>]+>', ' ', row)
        if banned(text) or not same_card(traits, card_traits(text)):
            continue
        cur = re.search(r'data-currency="([A-Z]+)"', row)
        if cur and cur.group(1) != 'USD':
            continue
        try:
            prices.append(float(m.group(1).replace(',', '')))
        except ValueError:
            pass
        if len(prices) >= 10:  # newest 10 solds
            break
    if len(prices) < MIN_COMPS:
        return None, len(prices)
    POINT_STATE['hits'] += 1
    prices.sort()
    if len(prices) >= 6:  # drop the high and low sale
        prices = prices[1:-1]
    return statistics.median(prices), len(prices)


def comp_median(headers, item):
    """Comp from 130point solds when reachable; otherwise the low end of BIN asks."""
    title = item.get('title', '')
    sold, n = sold_comp_130point(title, card_traits(title))
    if sold:
        return sold, n, 'solds'
    ask, n = ask_comp(headers, item)
    return ask, n, 'asks'


def ask_comp(headers, item):
    title = item.get('title', '')
    traits = card_traits(title)
    prices = []
    for c in search(headers, comp_query(title), 'FIXED_PRICE', limit=40):
        if c.get('itemId') == item.get('itemId') or banned(c.get('title', '')):
            continue
        if not same_card(traits, card_traits(c.get('title', ''))):
            continue
        p, s = total_cost(c)
        if p:
            prices.append(p + s)
    if len(prices) < MIN_COMPS:
        return None, len(prices)
    prices.sort()
    n = len(prices)
    if n >= 6:  # drop the single cheapest ask (often a mislabeled or damaged copy)
        prices = prices[1:]
    # Asks run well above sold prices, so comp off the low end:
    # average of the 3 cheapest asks, which tracks recent sold prices closely.
    return statistics.mean(prices[:3]), n


def load_watch():
    try:
        with open(WATCH_FILE) as f:
            w = json.load(f)
            w.setdefault('alerts', {})
            return w
    except (OSError, ValueError):
        return {'alerts': {}, 'last_report': ''}


def save_watch(w, now):
    cutoff = now.timestamp() - 14 * 86400  # keep two weeks for the weekly report
    w['alerts'] = {k: v for k, v in w['alerts'].items() if v.get('alerted_at', 0) >= cutoff}
    with open(WATCH_FILE, 'w') as f:
        json.dump(w, f)


def get_item(headers, iid):
    try:
        r = requests.get(ITEM_URL + requests.utils.quote(iid, safe=''), headers=headers, timeout=20)
        if r.status_code != 200:
            return None
        return r.json()
    except (requests.RequestException, ValueError):
        return None


def last_calls(headers, watch, now):
    """Re-ping alerted auctions about to end, and record where ended ones closed."""
    sent = 0
    for iid, a in watch['alerts'].items():
        end = datetime.fromisoformat(a['end'])
        mins = (end - now).total_seconds() / 60
        if 0 < mins <= LAST_CALL_MIN and not a.get('last_call'):
            a['last_call'] = True
            item = get_item(headers, iid)
            if not item:
                continue
            bid, ship = total_cost(item)
            if bid is None:
                continue
            under = bid < a['max_bid']
            verdict = (f"Still under your max ${a['max_bid']:.0f}. Go time." if under
                       else f"Over your max ${a['max_bid']:.0f}. Skip it.")
            msg = '\n'.join([f"LAST CALL ({end.astimezone(ET):%-I:%M %p} ET): {a['title']}",
                             f"Bid ${bid:.2f} ({item.get('bidCount', 0)} bids) + ${ship:.2f} ship",
                             verdict, a['url']])
            print('\n' + msg)
            send_telegram(msg)
            sent += 1
        elif mins <= 0 and a.get('final') is None and a.get('final_tries', 0) < 3:
            a['final_tries'] = a.get('final_tries', 0) + 1
            item = get_item(headers, iid)
            if item:
                bid, _ = total_cost(item)
                if bid is not None:
                    a['final'] = bid
                    a['final_bids'] = item.get('bidCount', 0)
    return sent


def psa10_comp(headers, title):
    traits = card_traits(title)
    traits['graded'] = ('psa', '10')
    prices = []
    for c in search(headers, comp_query(title) + ' psa 10', 'FIXED_PRICE', limit=40):
        if banned(c.get('title', '')) or not same_card(traits, card_traits(c.get('title', ''))):
            continue
        p, s2 = total_cost(c)
        if p:
            prices.append(p + s2)
    if len(prices) < MIN_COMPS:
        return None, len(prices)
    prices.sort()
    if len(prices) >= 6:
        prices = prices[1:]
    return statistics.mean(prices[:3]), len(prices)


def weekly_report(watch, now):
    local = now.astimezone(ET)
    week = f"{local.isocalendar()[0]}-{local.isocalendar()[1]}"
    if local.weekday() != 6 or local.hour < 20 or watch.get('last_report') == week:
        return
    watch['last_report'] = week
    recent = [a for a in watch['alerts'].values() if a.get('alerted_at', 0) >= now.timestamp() - 7 * 86400]
    deals = [a for a in recent if a.get('type') == 'deal']
    flips = [a for a in recent if a.get('type') == 'grade']
    closed = [a for a in recent if isinstance(a.get('final'), (int, float))]
    under = [a for a in closed if a['final'] < a['max_bid']]
    best = sorted(under, key=lambda a: a['comp'] - a['final'], reverse=True)[:3]
    lines = [f"WEEKLY RECAP ({local:%b %-d})",
             f"{len(deals)} deal alerts, {len(flips)} grade flips",
             f"{len(under)} of {len(closed)} tracked auctions closed under max bid"]
    for a in best:
        lines.append(f"- {a['title'][:60]}: closed ${a['final']:.0f} vs comp ${a['comp']:.0f}")
    if not recent:
        lines.append('Quiet week, no alerts.')
    msg = '\n'.join(lines)
    print('\n' + msg)
    send_telegram(msg)


def scan():
    headers = {'Authorization': f'Bearer {get_token()}', 'X-EBAY-C-MARKETPLACE-ID': 'EBAY_US'}
    now = datetime.now(timezone.utc)
    alerted = load_seen()
    candidates, checked = {}, set()

    half = (int(now.timestamp() // 900)) % 2
    run_queries = QUERIES[half::2]
    comps = load_comps()
    watch = load_watch()
    last_called = last_calls(headers, watch, now)
    searches = [(q, h, kind) for q, h in [(q, False) for q in run_queries] + [(q, True) for q in HOLD_QUERIES]
                for kind in ('AUCTION',)]  # auctions only (Codie, Dec 15 2026)
    for q, hold, kind in searches:
        sort = 'endingSoonest' if kind == 'AUCTION' else 'newlyListed'
        for item in search(headers, q, kind, sort=sort, max_price=int(MAX_BID)):
            iid = item.get('itemId')
            if not iid or iid in checked or iid in alerted or banned(item.get('title', '')):
                continue
            checked.add(iid)
            try:
                if kind == 'AUCTION':
                    when = datetime.fromisoformat(item['itemEndDate'].replace('Z', '+00:00'))
                    if not 0 < (when - now).total_seconds() / 60 <= ENDING_WITHIN_MIN:
                        continue
                else:  # Buy It Now: only fresh listings, before someone else grabs them
                    when = datetime.fromisoformat(item['itemCreationDate'].replace('Z', '+00:00'))
                    if (now - when).total_seconds() / 60 > NEW_BIN_WITHIN_MIN:
                        continue
            except (KeyError, ValueError):
                continue
            price, ship = total_cost(item)
            if price is None or price + ship >= MAX_BID:
                continue
            candidates[iid] = (item, hold, when, price, ship, kind)

    picks, lookups, cached = [], 0, 0
    grade_flips, grade_lookups = [], 0
    def priority(kv):
        item, hold, end, price, ship, kind = kv[1]
        t = card_traits(item.get('title', ''))
        good = hold or t['auto'] or t['serial'] is not None or t['graded'] is not None
        # comp the cards that can actually make money first: autos, numbered,
        # graded, and $10+ before cheap base cards; then pricier first
        return (not good, price + ship < 10, -(price + ship))

    for iid, (item, hold, end, price, ship, kind) in sorted(candidates.items(), key=priority):
        key = comp_key(item.get('title', ''))
        if key in comps:
            median, n = comps[key][0], comps[key][1]
            src = comps[key][3] if len(comps[key]) > 3 else 'asks'
            cached += 1
        else:
            if lookups >= MAX_COMP_LOOKUPS:
                continue
            lookups += 1
            median, n, src = comp_median(headers, item)
            comps[key] = [median, n, now.timestamp(), src]
        cost = price + ship
        t = card_traits(item.get('title', ''))
        if (t['graded'] is None and (t['auto'] or t['serial'] is not None or cost >= 10)
                and kind == 'AUCTION'):
            gkey = 'psa10|' + key
            if gkey in comps:
                psa10 = comps[gkey][0]
            elif grade_lookups < GRADE_LOOKUPS:
                grade_lookups += 1
                psa10, _gn = psa10_comp(headers, item.get('title', ''))
                comps[gkey] = [psa10, _gn, now.timestamp(), 'asks']
            else:
                psa10 = None
            if psa10 and psa10 >= 3 * cost and psa10 * (1 - EBAY_FEE) - cost - GRADING_COST >= 40:
                grade_flips.append((item, end, price, ship, psa10, median))
        if not median:
            continue
        is_deal = cost <= median * (1 - DISCOUNT)
        if not (is_deal or (hold and cost <= median)):
            continue
        # max bid that still leaves ~10% profit after fees and shipping
        max_bid = min(MAX_BID - ship, median * (1 - EBAY_FEE) / 1.1 - ship - 2)
        if hold and not is_deal:
            max_bid = min(MAX_BID - ship, median - ship)  # long-term hold: pay up to comp
        if kind == 'AUCTION' and max_bid <= price:
            continue
        picks.append((item, hold, end, price, ship, median, n, max_bid, kind, src))

    for item, hold, end, price, ship, median, n, max_bid, kind, src in picks:
        basis = f'median of {n} recent solds' if src == 'solds' else f'low end of {n} BIN asks'
        tag = 'HOLD' if hold and not price + ship <= median * (1 - DISCOUNT) else 'DEAL'
        if kind == 'AUCTION':
            lines = [f"{tag} (auction): {item.get('title', 'Untitled')}",
                     f"Bid ${price:.2f} ({item.get('bidCount', 0)} bids) + ${ship:.2f} ship",
                     f"Ends {end.astimezone(ET):%-I:%M %p} ET",
                     f"Comp ~${median:.0f} ({basis})",
                     f"Max bid ${max_bid:.0f}"]
        else:
            lines = [f"{tag} (Buy It Now): {item.get('title', 'Untitled')}",
                     f"${price:.2f} + ${ship:.2f} ship",
                     f"Comp ~${median:.0f} ({basis})"]
        msg = '\n'.join(lines + [item.get('itemWebUrl', '')])
        print('\n' + msg)
        send_telegram(msg)
        alerted.add(item['itemId'])
        watch['alerts'][item['itemId']] = {
            'type': 'deal', 'title': item.get('title', ''), 'url': item.get('itemWebUrl', ''),
            'end': end.isoformat(), 'max_bid': max_bid, 'comp': median,
            'alert_bid': price, 'alerted_at': now.timestamp()}

    picked = {p[0]['itemId'] for p in picks}
    flips_sent = 0
    for item, end, price, ship, psa10, raw in grade_flips:
        if item['itemId'] in picked or item['itemId'] in alerted:
            continue
        # max bid so a PSA 10 still nets ~$40 after fees and grading
        max_bid = min(MAX_BID - ship, psa10 * (1 - EBAY_FEE) - GRADING_COST - 40 - ship)
        if max_bid <= price:
            continue
        raw_txt = f"Raw comp ~${raw:.0f}, " if raw else ''
        msg = '\n'.join([f"GRADE FLIP (auction): {item.get('title', 'Untitled')}",
                         f"Bid ${price:.2f} ({item.get('bidCount', 0)} bids) + ${ship:.2f} ship",
                         f"Ends {end.astimezone(ET):%-I:%M %p} ET",
                         f"{raw_txt}PSA 10 ~${psa10:.0f} (low end of BIN asks)",
                         f"Max bid ${max_bid:.0f} (needs a 10; check centering in photos)",
                         item.get('itemWebUrl', '')])
        print('\n' + msg)
        send_telegram(msg)
        alerted.add(item['itemId'])
        flips_sent += 1
        watch['alerts'][item['itemId']] = {
            'type': 'grade', 'title': item.get('title', ''), 'url': item.get('itemWebUrl', ''),
            'end': end.isoformat(), 'max_bid': max_bid, 'comp': psa10,
            'alert_bid': price, 'alerted_at': now.timestamp()}

    weekly_report(watch, now)
    save_watch(watch, now)
    save_seen(alerted)
    save_comps(comps)
    print(f'\nChecked {len(checked)} listings, {len(candidates)} in window under ${MAX_BID:.0f}, '
          f'{lookups} new comps + {cached} cached, {len(picks)} sent, '
          f'{grade_lookups} PSA 10 checks, {flips_sent} grade flips, {last_called} last calls.')
    print(f"130point: last status {POINT_STATE['status']}, {POINT_STATE['hits']} sold comps "
          f"from {POINT_STATE['tries']} tries{' (blocked, used asks)' if POINT_STATE['blocked'] else ''}.")


if __name__ == '__main__':
    scan()
