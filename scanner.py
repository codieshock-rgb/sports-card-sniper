"""eBay sports card listing candidates, not confirmed bargains.
Requires EBAY_CLIENT_ID and EBAY_CLIENT_SECRET environment variables.
"""
import json
import os
from datetime import datetime, timezone
import requests

SEEN_FILE = 'seen.json'


def load_seen():
    try:
        with open(SEEN_FILE) as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()


def save_seen(seen_ids):
    with open(SEEN_FILE, 'w') as f:
        json.dump(sorted(seen_ids)[-5000:], f)


def send_telegram(text):
    token = os.environ.get('TELEGRAM_BOT_TOKEN')
    chat_id = os.environ.get('TELEGRAM_CHAT_ID')
    if not token or not chat_id:
        print('Telegram secrets missing; skipping alert.')
        return
    try:
        r = requests.post(f'https://api.telegram.org/bot{token}/sendMessage',
                          data={'chat_id': chat_id, 'text': text,
                                'disable_web_page_preview': 'true'}, timeout=30)
        if not r.ok:
            print(f'Telegram error {r.status_code}: {r.text}')
    except requests.RequestException as exc:
        print(f'Telegram failed: {exc}')

QUERIES = [
    'football rookie card', 'basketball rookie card', 'baseball rookie card',
    'hockey rookie card', 'soccer rookie card', 'UFC rookie card',
    'PSA 10 sports card', 'BGS graded sports card', 'SGC graded sports card',
]
SEARCH_URL = 'https://api.ebay.com/buy/browse/v1/item_summary/search'
TOKEN_URL = 'https://api.ebay.com/identity/v1/oauth2/token'


def get_token():
    client_id = os.environ['EBAY_CLIENT_ID']
    client_secret = os.environ['EBAY_CLIENT_SECRET']
    response = requests.post(
        TOKEN_URL,
        auth=(client_id, client_secret),
        data={'grant_type': 'client_credentials',
              'scope': 'https://api.ebay.com/oauth/api_scope'},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()['access_token']


def scan():
    token = get_token()
    headers = {'Authorization': f'Bearer {token}', 'X-EBAY-C-MARKETPLACE-ID': 'EBAY_US'}
    now = datetime.now(timezone.utc)
    seen = set()
    alerted = load_seen()
    first_run = not alerted  # seed history quietly so the first run doesn't flood Telegram
    count = 0
    for query in QUERIES:
        for sort in ('newlyListed', 'endingSoonest'):
            try:
                response = requests.get(SEARCH_URL, headers=headers, params={
                    'q': query, 'limit': 50, 'sort': sort,
                    'filter': 'price:[0..100],priceCurrency:USD',
                }, timeout=30)
                response.raise_for_status()
                items = response.json().get('itemSummaries', [])
            except (requests.RequestException, ValueError) as exc:
                print(f'Search failed: {query} ({sort}): {exc}')
                continue
            for item in items:
                identifier = item.get('itemId')
                if not identifier or identifier in seen:
                    continue
                seen.add(identifier)
                try:
                    if item['price'].get('currency', 'USD') != 'USD':
                        continue
                    price = float(item['price']['value'])
                    shipping_options = item.get('shippingOptions') or []
                    shipping = float((shipping_options[0].get('shippingCost') or {}).get('value', 0)) if shipping_options else 0.0
                except (KeyError, TypeError, ValueError):
                    continue
                if price + shipping > 100:
                    continue
                options = item.get('buyingOptions') or []
                buy_now = 'FIXED_PRICE' in options
                auction_soon = False
                minutes_left = None
                if 'AUCTION' in options and item.get('itemEndDate'):
                    try:
                        end = datetime.fromisoformat(item['itemEndDate'].replace('Z', '+00:00'))
                        minutes_left = (end - now).total_seconds() / 60
                        auction_soon = 0 < minutes_left <= 30
                    except ValueError:
                        pass
                if not (buy_now or auction_soon):
                    continue
                count += 1
                print(f"\n{item.get('title', 'Untitled')}")
                print(f"{'Auction ending soon' if auction_soon else 'Buy It Now'} | ${price + shipping:.2f} including listed shipping")
                if auction_soon:
                    print(f'Minutes left: {minutes_left:.1f}')
                print(item.get('itemWebUrl', 'No URL'))
                if identifier not in alerted:
                    alerted.add(identifier)
                    kind = f'Auction ends in {minutes_left:.0f} min' if auction_soon else 'Buy It Now'
                    if not first_run:
                        send_telegram(f"{item.get('title', 'Untitled')}\n{kind} | ${price + shipping:.2f} shipped\n{item.get('itemWebUrl', '')}")
    save_seen(alerted)
    print(f'\nFound {count} candidate listings. No market value or profit verification yet.')


if __name__ == '__main__':
    scan()
