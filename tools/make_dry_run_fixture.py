"""Regenerate tests/fixtures/dry_run.json - a hand-built, eBay-shaped sample market.

These are SYNTHETIC listings in the exact JSON shape the Browse API returns (fields checked
against eBay's published OpenAPI spec). They are not real listings or real prices; they exist so
the whole pipeline can be exercised offline. Times are relative ("+40m") to the run time.
"""
import json
from pathlib import Path

_n = [1000000000]


def iid():
    _n[0] += 1
    return f"v1|{_n[0]}|0"


def item(title, price, *, auction=False, bid=None, ship=4.99, end="+5d", origin="-5d", bo=False,
         bids=None, watch=None, fb=99.8, cat="singles", calc_ship=False, orig_price=None):
    i = iid()
    opts = ["AUCTION"] if auction else ["FIXED_PRICE"] + (["BEST_OFFER"] if bo else [])
    d = {"itemId": i, "title": title, "price": {"value": f"{price:.2f}", "currency": "USD"},
         "buyingOptions": opts, "itemEndDate": end, "itemOriginDate": origin, "itemCreationDate": origin,
         "itemWebUrl": f"https://www.ebay.com/itm/{i.split('|')[1]}",
         "seller": {"username": "seller_" + i.split('|')[1][-3:], "feedbackPercentage": str(fb), "feedbackScore": 512},
         "shippingOptions": ([{"shippingCostType": "CALCULATED"}] if calc_ship else
                             [{"shippingCostType": "FIXED", "shippingCost": {"value": f"{ship:.2f}", "currency": "USD"}}]),
         "_category": cat}
    if auction:
        d["currentBidPrice"] = {"value": f"{(bid if bid is not None else price):.2f}", "currency": "USD"}
        d["bidCount"] = bids if bids is not None else 2
    if watch is not None:
        d["watchCount"] = watch
    if orig_price:
        d["marketingPrice"] = {"originalPrice": {"value": f"{orig_price:.2f}", "currency": "USD"},
                               "discountPercentage": "20", "priceTreatment": "MARKDOWN"}
    return d


L = []
# 1) Auction ending soon, raw Jayden Daniels Silver Prizm RC, priced off ACTIVE ASKS -> capped at "investigate"
L.append(item("2024 Panini Prizm Jayden Daniels Silver Prizm Rookie RC #301 Commanders", 0, auction=True, bid=19.50,
              end="+12m", origin="-6d", bids=3, watch=11, ship=1.25))
for p in (54, 57, 59, 62, 64, 69, 72):
    L.append(item(f"2024 Panini Prizm Jayden Daniels Silver Prizm RC #301 Rookie", p, ship=0, origin="-9d"))
# a non-matching parallel ask that must be ignored (base vs parallel guard)
L.append(item("2024 Panini Prizm Jayden Daniels Rookie RC #301 Base", 6, ship=1, origin="-9d"))

# 2) New Buy It Now with Best Offer: Cam Ward Orange Refractor /25 RC - SOLD comps available (fixture) -> strong/exceptional
L.append(item("2025 Topps Chrome Cam Ward Orange Refractor /25 RC Titans", 42, bo=True, origin="-6m", ship=3.99, watch=4))
for p in (118, 125, 129, 140):
    L.append(item("2025 Topps Chrome Cam Ward Orange Refractor RC /25", p, ship=0, origin="-12d"))

# 3) Misspelled player name, fresh BIN: Wembanyana Silver Prizm RC
L.append(item("2023-24 Prizm Wembanyana Silver Prizm Rookie #136 Spurs", 64.0, origin="-3m", ship=5.0))
for p in (149, 155, 160, 168, 175):
    L.append(item("2023-24 Panini Prizm Victor Wembanyama Silver Prizm RC #136", p, ship=0, origin="-20d"))

# 4) Raw Paul Skenes refractor auction -> grade flip candidate (PSA 10 asks high, raw comps thin)
L.append(item("2024 Topps Chrome Paul Skenes Refractor Rookie RC #212 Pirates", 0, auction=True, bid=21.0,
              end="+95m", origin="-5d", bids=4, ship=1.0))
for p in (165, 172, 180):
    L.append(item("2024 Topps Chrome Paul Skenes Refractor RC #212 PSA 10 Gem Mint", p, ship=0, origin="-30d"))

# 5) Junk that must be filtered: unlicensed brand, reprint, damaged, over the price cap
L.append(item("2024 Leaf Metal Drew Allar Auto Gold /10", 25, auction=True, end="+50m", origin="-3d"))
L.append(item("Tom Brady 2000 Bowman Chrome Rookie RP Reprint", 4.0, origin="-5m"))
L.append(item("2023 Prizm CJ Stroud Silver Rookie crease see pics", 20, origin="-5m"))
L.append(item("2024 Prizm Caleb Williams Gold /10 Rookie", 450, origin="-5m"))

# 6) Ordinary listing at market -> scored, not alerted
L.append(item("2024 Panini Donruss Optic Malik Nabers Holo Rated Rookie #250", 9.0, origin="-4m", ship=1.0))
for p in (8, 9, 9.5, 10, 11):
    L.append(item("2024 Donruss Optic Malik Nabers Holo Rated Rookie RC #250", p, ship=1.0, origin="-10d"))

# 7) Sloppy title, no player name, low serial auto rookie for $9 -> "possible sleeper"
L.append(item("football card rookie auto numbered /10 sticker", 9.0, origin="-2m", ship=1.0))

# 8) Lot in the lots category mentioning a watchlist player auto
L.append(item("Lot of 15 football cards Jayden Daniels auto /99 + rookies", 38.0, origin="-8m", cat="lots"))

# 9) Long-term hold query match
L.append(item("2025 Bowman Chrome U Dylan Raiola Auto Refractor /499 Oregon", 58.0, origin="-7m", ship=4.0))
for p in (60, 66, 70, 75):
    L.append(item("2025 Bowman Chrome University Dylan Raiola Auto Refractor /499", p, ship=0, origin="-15d"))

# 10) Price-reduced BIN with calculated (hidden) shipping
L.append(item("2024 Bowman Chrome Konnor Griffin 1st Bowman Auto Blue Refractor /150", 70, origin="-10m",
              calc_ship=True, orig_price=95))
for p in (130, 138, 145, 150, 160):
    L.append(item("2024 Bowman Chrome Konnor Griffin 1st Bowman Auto Blue Refractor /150", p, ship=0, origin="-25d"))

# Item details (getItem) for tracking calls
ITEMS = {}

# Previously alerted auction about to end -> LAST CALL
SEED = [{"item_id": "v1|1999999999|0", "kind": "deal", "tier": "investigate", "score": 74, "price": 30.0,
         "shipping": 4.0, "max_buy": 48.0, "market_value": 70.0, "comp_type": "active_ask", "end_time": "+9m",
         "title": "2024 Topps Chrome Bo Nix Refractor RC #150", "url": "https://www.ebay.com/itm/1999999999"}]
ITEMS["v1|1999999999|0"] = {"itemId": "v1|1999999999|0", "title": "2024 Topps Chrome Bo Nix Refractor RC #150",
                            "price": {"value": "36.00", "currency": "USD"},
                            "currentBidPrice": {"value": "36.00", "currency": "USD"}, "bidCount": 6,
                            "uniqueBidderCount": 3, "itemEndDate": "+9m", "buyingOptions": ["AUCTION"],
                            "shippingOptions": [{"shippingCostType": "FIXED", "shippingCost": {"value": "4.00", "currency": "USD"}}]}

# SoldComps.io-shaped responses keyed by comp query (exercises the sold-comps provider offline)
SOLD = {
    "2025 topps chrome cam ward orange refractor auto /25": None,
    "2025 topps chrome cam ward orange refractor /25": {
        "count": 6, "returned": 6, "credits": {"charged": 26},
        "items": [
            {"title": "2025 Topps Chrome Cam Ward Orange Refractor RC /25", "sold_price": {"value": 112.0}, "shipping": {"value": 0}, "sold_at": "-3d", "best_offer_price_known": True, "flags": []},
            {"title": "2025 Topps Chrome Cam Ward Orange Refractor Rookie 11/25", "sold_price": {"value": 105.0}, "shipping": {"value": 4.5}, "sold_at": "-6d", "best_offer_price_known": True, "flags": []},
            {"title": "2025 Topps Chrome Cam Ward Orange Refractor /25 RC", "sold_price": {"value": 120.0}, "shipping": {"value": 0}, "sold_at": "-9d", "best_offer_price_known": True, "flags": []},
            {"title": "2025 Topps Chrome Cam Ward Orange Refractor /25", "sold_price": {"value": 99.0}, "shipping": {"value": 5}, "sold_at": "-12d", "best_offer_price_known": True, "flags": []},
            {"title": "2025 Topps Chrome Cam Ward Orange Refractor /25 RC Titans", "sold_price": {"value": 116.0}, "shipping": {"value": 0}, "sold_at": "-15d", "best_offer_price_known": True, "flags": []},
            {"title": "2025 Topps Chrome Cam Ward Gold Refractor /50", "sold_price": {"value": 80.0}, "shipping": {"value": 0}, "sold_at": "-4d", "best_offer_price_known": True, "flags": []},
        ]},
}
SOLD = {k: v for k, v in SOLD.items() if v}

out = {"_note": "SYNTHETIC sample data in eBay Browse API shape - not real listings or prices.",
       "listings": L, "items": ITEMS, "seed_alerts": SEED, "soldcomps": SOLD}
Path(__file__).resolve().parent.parent.joinpath("tests/fixtures/dry_run.json").write_text(json.dumps(out, indent=1))
print(f"wrote {len(L)} listings")
