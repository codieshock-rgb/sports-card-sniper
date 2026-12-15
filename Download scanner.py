"""eBay sports card candidate scanner. Requires requests and EBAY_ACCESS_TOKEN.
This is not a valuation engine and does not send alerts yet.
"""
import os
from datetime import datetime, timezone
import requests

QUERIES = [
    'football rookie card', 'basketball rookie card', 'baseball rookie card',
    'hockey rookie card', 'soccer rookie card', 'UFC rookie card',
    'PSA 10 sports card', 'BGS graded sports card', 'SGC graded sports card',
]
URL = 'https://api.ebay.com/buy/browse/v1/item_summary/search'


def scan():
    token = os.getenv('EBAY_ACCESS_TOKEN')
    if not token:
        print('Missing EBAY_ACCESS_TOKEN: configure an eBay production OAuth token.')
        return
    headers = {'Authorization': f'Bearer {token}', 'X-EBAY-C-MARKETPLACE-ID': 'EBAY_US'}
    now = datetime.now(timezone.utc)
    seen = set()
    count = 0
    for query in QUERIES:
        for sort in ('newlyListed', 'endingSoonest'):
            try:
                r = requests.get(URL, headers=headers, params={
                    'q': query, 'limit': 50, 'sort': sort,
                    'filter': 'price:[0..100],priceCurrency:USD',
                }, timeout=30)
                r.raise_for_status()
                items = r.json().get('itemSummaries', [])
            except (requests.RequestException, ValueError) as exc:
                print(f'Search failed for {query} ({sort}): {exc}')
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
    print(f'\nFound {count} candidate listings. Values and profit not verified.')


if __name__ == '__main__':
    scan()
