"""Listing title -> CardIdentity.

Pulls out player, year, maker, set, card number, rookie, parallel / insert, serial numbering,
autograph, memorabilia, grade and raw/graded status, plus an identification confidence (0-1).
Two cards are only compared ("same card") when the fields that move price agree: player,
year, set, parallel/insert, print run, auto, memorabilia and grade. A base card is never
compared with a numbered parallel and a raw card is never compared with a PSA 10.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable

# ---------------------------------------------------------------------- vocab
MAKERS = ["upper deck", "o-pee-chee", "topps", "bowman", "panini", "donruss", "fleer", "score",
          "leaf", "skybox", "pinnacle", "hoops", "sage", "onyx", "wild card", "press pass",
          "playoff", "pacific", "stadium club"]

# Longest names first so "bowman chrome" wins over "bowman" and "chrome".
SETS = sorted({
    # panini football / basketball
    "national treasures", "flawless", "immaculate", "contenders", "contenders optic", "prizm",
    "prizm draft picks", "select", "optic", "donruss optic", "mosaic", "spectra", "obsidian",
    "phoenix", "absolute", "certified", "origins", "chronicles", "illusions", "crown royale",
    "prestige", "playbook", "plates & patches", "one", "noir", "eminence", "black", "zenith",
    "luminance", "legacy", "rookies & stars", "score", "donruss", "donruss elite", "elite",
    "hoops", "court kings", "revolution", "recon", "impeccable", "spectra", "majestic",
    "gold standard", "limited", "xr", "status", "clearly donruss", "photogenic",
    "donruss rated rookie", "rated rookie",
    # topps / bowman
    "topps chrome", "topps chrome update", "topps update", "topps series 1", "topps series 2",
    "topps heritage", "topps finest", "finest", "stadium club", "stadium club chrome",
    "topps now", "topps sapphire", "chrome sapphire", "topps inception", "inception",
    "topps dynasty", "dynasty", "topps tribute", "tribute", "topps museum", "museum collection",
    "topps definitive", "topps tier one", "tier one", "topps triple threads", "triple threads",
    "topps allen & ginter", "allen & ginter", "gypsy queen", "topps gallery", "cosmic chrome",
    "topps cosmic chrome", "topps chrome black", "topps big league", "topps archives",
    "topps transcendent", "topps gold label", "gold label", "topps motif", "topps composite",
    "bowman chrome", "bowman draft", "bowman draft chrome", "bowman sterling", "bowman's best",
    "bowman best", "bowman platinum", "bowman university", "bowman u", "bowman chrome university",
    "bowman inception", "bowman sapphire", "1st bowman", "topps chrome football",
    # upper deck hockey / vintage
    "young guns", "sp authentic", "the cup", "sp game used", "ice", "artifacts", "series 1",
    "series 2", "o-pee-chee platinum", "synergy", "allure", "spx", "ultimate collection",
    "exquisite", "fleer ultra", "ultra", "metal universe", "skybox premium", "upper deck",
})
SETS = sorted(SETS, key=len, reverse=True)

COLORS = ["gold", "silver", "red", "blue", "green", "orange", "purple", "pink", "black",
          "white", "yellow", "teal", "aqua", "bronze", "platinum", "emerald", "sapphire",
          "ruby", "magenta", "lime", "neon", "maroon", "navy", "copper", "rose gold"]
PATTERNS = ["refractor", "xfractor", "x-fractor", "superfractor", "prizm", "holo", "wave", "shimmer",
            "mojo", "cracked ice", "disco", "tie-dye", "tie dye", "camo", "atomic", "sparkle",
            "lava", "scope", "hyper", "pulsar", "velocity", "fast break", "laser", "snakeskin",
            "dragon scale", "mini diamond", "geometric", "speckle", "raywave", "lazer",
            "checkerboard", "stars", "genesis", "nebula", "galactic", "cosmic", "zebra", "tiger",
            "printing plate", "sepia", "negative", "vintage stock", "independence day",
            "father's day", "mother's day", "memorial day", "clear", "acetate", "die-cut", "die cut",
            "foil", "rainbow", "logofractor", "fotl", "first off the line", "variation", "sp variation",
            "image variation", "short print"]
INSERTS = ["kaboom", "downtown", "manga", "color blast", "stained glass", "night moves",
           "fireworks", "touchdown theory", "uptown", "black gold", "my house", "gridiron kings",
           "net marvels", "all kings", "the man", "aurora", "electric", "spotlight",
           "pandora", "rookie ticket", "hall monitors", "fluorescent", "power players",
           "helix", "anime", "1989 topps", "1990 topps", "future stars", "rookie debut",
           "lightning", "emergent", "slam", "dominance", "nucleus", "radiant"]

# Team / word phrases that contain colour words but are NOT parallels.
COLOR_FALSE_POSITIVES = ["red sox", "white sox", "blue jays", "red wings", "green bay",
                         "golden state", "golden knights", "blue devils", "black hawks",
                         "orange county", "red raiders", "green wave", "crimson tide",
                         "gold rush", "silver anniversary", "black friday", "true blue"]

CONDITION_WORDS = ["crease", "creased", "damaged", "damage", "ding", "dinged", "off center",
                   "off-center", "poor", "rough", "soft corners", "surface wear", "scratch",
                   "scratched", "as is", "as-is", "trimmed", "altered", "water damage", "stain",
                   "bent", "corner wear", "paper loss", "writing on", "pen mark"]
FAKE_WORDS = ["reprint", "rp", "custom", "facsimile", "replica", "proxy", "novelty", "aceo",
              "art card", "digital", "nft", "fan made", "homemade"]

SPORT_WORDS = {
    "football": ["football", "nfl", "gridiron", "touchdown", "qb"],
    "basketball": ["basketball", "nba", "hoops", "wnba"],
    "baseball": ["baseball", "mlb", "1st bowman", "bowman chrome prospect", "prospect auto"],
    "hockey": ["hockey", "nhl", "young guns", "the cup"],
}

TEAM_WORDS = set("""
cardinals falcons ravens bills panthers bears bengals browns cowboys broncos lions packers texans
colts jaguars chiefs raiders chargers rams dolphins vikings patriots saints giants jets eagles
steelers 49ers niners seahawks buccaneers bucs titans commanders hawks celtics nets hornets bulls
cavaliers cavs mavericks mavs nuggets pistons warriors rockets pacers clippers lakers grizzlies heat
bucks timberwolves wolves pelicans knicks thunder magic 76ers sixers suns blazers kings spurs raptors
jazz wizards diamondbacks braves orioles cubs reds guardians rockies tigers astros royals angels
dodgers marlins brewers twins mets yankees athletics phillies pirates padres mariners rays rangers
nationals ducks coyotes bruins sabres flames hurricanes blackhawks avalanche jackets stars wings
oilers panthers predators devils islanders senators flyers penguins sharks kraken blues lightning
leafs canucks knights capitals jets utah wolverines buckeyes longhorns tide bulldogs ducks trojans
gators tigers sooners nittany lions seminoles hurricanes colorado oregon texas alabama georgia lsu
ohio state michigan usc penn notre dame clemson miami sox jays bay city kansas york los angeles san
francisco golden tampa vegas las orleans carolina england jersey arizona atlanta baltimore buffalo
chicago cincinnati cleveland dallas denver detroit houston indianapolis jacksonville minnesota
philadelphia pittsburgh seattle tennessee washington boston brooklyn charlotte milwaukee oklahoma
portland sacramento toronto phoenix memphis montreal ottawa calgary edmonton vancouver winnipeg
""".split())
STOP_WORDS = set("""
rookie rookies card cards rc auto autograph autographed signed refractor parallel insert base
psa bgs sgc cgc gem mint mt nm graded raw sp ssp case hit numbered serial patch jersey relic
the and of a an with for new hot fire invest look l@@k wow rare sharp centered pop low
football basketball baseball hockey nfl nba mlb nhl prospect prospects draft chrome update
series 1st first bowman topps panini donruss upper deck fleer score select prizm optic mosaic
holo gold silver red blue green orange purple pink black white yellow color colour team usa
""".split())

GRADERS = ["psa", "bgs", "sgc", "cgc", "csg", "hga", "tag", "bvg", "beckett", "isa", "ksa", "gma"]
SUFFIX_TOKENS = {"jr", "sr", "ii", "iii", "iv"}
COMMON_SURNAMES = {"williams", "smith", "johnson", "jackson", "brown", "jones", "davis", "miller",
                   "moore", "allen", "james", "harris", "thomas", "taylor", "anderson", "wilson",
                   "white", "martin", "lee", "young", "hill", "green", "carter", "mitchell",
                   "henderson", "rodriguez", "sanders", "anthony", "campbell", "griffin", "clark",
                   "wood", "wright", "robinson", "walker", "edwards", "cunningham", "crews", "ward",
                   "hunter", "bailey", "harper", "bird", "duncan", "jordan", "rice", "payton"}


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    t = t.lower().replace("’", "'").replace("`", "'")
    t = re.sub(r"[|,;:!?\[\]{}()*~\"]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def name_key(name: str) -> str:
    t = normalize(name).replace(".", "").replace("'", "").replace("-", " ")
    toks = [w for w in t.split() if w not in SUFFIX_TOKENS]
    return " ".join(toks)


def _has(phrase: str, text: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", text) is not None


# ---------------------------------------------------------------------- players
@dataclass
class Player:
    name: str
    sport: str
    tier: str
    search: str
    demand: int
    keys: list[str] = field(default_factory=list)      # exact / alias forms (normalised)
    misspellings: list[str] = field(default_factory=list)


class PlayerIndex:
    def __init__(self, players: Iterable[Player]):
        self.players = list(players)
        self.exact: dict[str, Player] = {}
        self.surname: dict[str, Player | None] = {}
        for p in self.players:
            for k in p.keys + p.misspellings:
                self.exact.setdefault(k, p)
            parts = name_key(p.name).split()
            if parts:
                last = parts[-1]
                if last in self.surname and self.surname[last] is not p:
                    self.surname[last] = None  # ambiguous surname
                else:
                    self.surname[last] = p
        self._names = list(self.exact.keys())

    @classmethod
    def from_watchlist(cls, wl: dict) -> "PlayerIndex":
        demand_by_tier = (wl.get("tier_demand") or {})
        out: list[Player] = []
        for sport, tiers in (wl.get("players") or {}).items():
            for tier, entries in (tiers or {}).items():
                for e in entries or []:
                    if isinstance(e, str):
                        e = {"name": e}
                    name = e["name"]
                    keys = {name_key(name)}
                    for a in e.get("aliases", []) or []:
                        keys.add(name_key(a))
                    p = Player(name=name, sport=sport, tier=tier,
                               search=e.get("search") or name_key(name),
                               demand=int(e.get("demand", demand_by_tier.get(tier, 3))),
                               keys=sorted(keys),
                               misspellings=[name_key(m) for m in e.get("misspellings", []) or []])
                    out.append(p)
        return cls(out)

    def find(self, text_norm: str) -> tuple[Player | None, str | None, int]:
        """Return (player, how, count_of_distinct_players_found)."""
        flat = text_norm.replace(".", "").replace("'", "").replace("-", " ")
        found: list[tuple[Player, str]] = []
        for key, p in self.exact.items():
            if len(key) >= 4 and _has(key, flat):
                how = "misspelled" if key in p.misspellings else "exact"
                found.append((p, how))
        if found:
            # prefer the longest matching key (most specific)
            uniq = {id(p): (p, how) for p, how in found}
            best = max(found, key=lambda ph: len(ph[0].name))
            return best[0], best[1], len(uniq)
        words = flat.split()
        # surname-only match for distinctive surnames
        for w in words:
            p = self.surname.get(w)
            if p is not None and len(w) >= 6 and w not in COMMON_SURNAMES:
                return p, "surname", 1
        # fuzzy match on 2-word windows (catches typos not in the misspelling list)
        for i in range(len(words) - 1):
            pair = f"{words[i]} {words[i + 1]}"
            if len(pair) < 8:
                continue
            m = difflib.get_close_matches(pair, self._names, n=1, cutoff=0.88)
            if m:
                return self.exact[m[0]], "fuzzy", 1
        return None, None, 0


# ---------------------------------------------------------------------- identity
@dataclass
class CardIdentity:
    title: str
    player: str | None = None
    player_how: str | None = None
    player_tier: str | None = None
    player_demand: int = 2
    player_guess: str | None = None   # capitalised name-like words when the player isn't on the watchlist
    multi_player: bool = False
    sport: str | None = None
    year: int | None = None
    maker: str | None = None
    set_name: str | None = None
    card_number: str | None = None
    rookie: bool = False
    first_bowman: bool = False
    parallel: str | None = None
    insert: str | None = None
    serial_no: int | None = None
    print_run: int | None = None
    auto: bool = False
    memorabilia: bool = False
    grader: str | None = None
    grade: str | None = None
    short_print: bool = False
    is_lot: bool = False
    condition_flags: list[str] = field(default_factory=list)
    fake_flags: list[str] = field(default_factory=list)
    excluded_brand: str | None = None
    id_confidence: float = 0.0

    @property
    def graded(self) -> bool:
        return self.grader is not None and self.grade is not None

    @property
    def grade_label(self) -> str:
        return f"{self.grader.upper()} {self.grade}" if self.graded else "Raw"

    def key(self) -> str:
        """Cache key for the card (what must match for a comp to count)."""
        parts = [name_key(self.player) if self.player else (self.player_guess or "?"), str(self.year or "?"),
                 self.set_name or "?", self.parallel or "base", self.insert or "-",
                 f"/{self.print_run}" if self.print_run else "-", "auto" if self.auto else "-",
                 "mem" if self.memorabilia else "-",
                 f"{self.grader}{self.grade}" if self.graded else "raw"]
        return "|".join(parts)

    def comp_query(self) -> str:
        """Keywords that find the same card on eBay (<=100 chars)."""
        bits: list[str] = []
        if self.year:
            bits.append(str(self.year))
        if self.set_name:
            bits.append(self.set_name)
        elif self.maker:
            bits.append(self.maker)
        if self.player:
            bits.append(name_key(self.player))
        elif self.player_guess:
            bits.append(self.player_guess)
        if self.insert:
            bits.append(self.insert)
        if self.parallel:
            bits.append(self.parallel)
        if self.card_number:
            bits.append(self.card_number)
        if self.auto:
            bits.append("auto")
        if self.memorabilia:
            bits.append("patch")
        if self.print_run:
            bits.append(f"/{self.print_run}")
        if self.graded:
            bits.append(f"{self.grader} {self.grade}")
        q = " ".join(bits)
        return q[:100]

    def describe(self) -> str:
        bits = [str(self.year) if self.year else None,
                (self.maker or "").title() if self.maker and (not self.set_name or self.maker not in self.set_name) else None,
                self.set_name.title() if self.set_name else None]
        return " ".join(b for b in bits if b) or "Unknown set"

    def premium(self) -> bool:
        return bool(self.auto or self.print_run or self.graded or self.memorabilia or self.insert
                    or self.short_print or (self.parallel and self.parallel != "base"))


def _find_year(t: str) -> int | None:
    m = re.search(r"(?<![\d/#])((?:19[5-9]|20[0-3])\d)(?:-\d{2})?(?![\d])", t)
    return int(m.group(1)) if m else None


def _find_serial(t: str) -> tuple[int | None, int | None]:
    if re.search(r"\b(1\s?of\s?1|one of one|1/1)\b", t):
        return 1, 1
    for m in re.finditer(r"(?<![\d/.])(\d{1,4})\s?/\s?(\d{1,4})(?![\d/])", t):
        a, b = int(m.group(1)), int(m.group(2))
        pre = t[max(0, m.start() - 6):m.start()]
        if any(g in pre for g in GRADERS) or "grade" in pre:
            continue  # "psa 9/10"
        if a >= 1900 and b < 100:
            continue  # season "2023/24"
        if 1 <= a <= b and b <= 9999:
            return a, b
    m = re.search(r"(?:^|\s|#)/\s?(\d{1,4})\b", t)
    if m:
        return None, int(m.group(1))
    m = re.search(r"\b(?:numbered|serial(?:ly)? numbered|numbered to|out of)\s?(?:to\s)?/?(\d{1,4})\b", t)
    if m:
        return None, int(m.group(1))
    return None, None


def _find_grade(t: str) -> tuple[str | None, str | None]:
    m = re.search(r"\b(psa|bgs|sgc|cgc|csg|hga|tag|bvg|beckett|isa|ksa|gma)\s?-?\s?(?:gem\s?(?:mint|mt)\s?|mint\s?|nm-mt\s?|pristine\s?)?(10|[1-9](?:\.5)?)\b", t)
    if m:
        grader = "bgs" if m.group(1) == "beckett" else m.group(1)
        return grader, m.group(2)
    return None, None


def _find_card_number(t: str) -> str | None:
    m = re.search(r"#\s?([a-z]{0,5}-?[a-z]{0,3}\d{1,4}[a-z]?)\b", t)
    if m:
        return m.group(1).upper()
    m = re.search(r"\b(?:no\.?|card)\s?([a-z]{1,5}-[a-z0-9]{1,5})\b", t)
    return m.group(1).upper() if m else None


def _guess_name(title: str) -> str | None:
    """Best-effort player name for players not on the watchlist: 2-3 consecutive capitalised
    words that are not set/brand/team/colour vocabulary. Used only to build comp searches and to
    require those words in comp titles; it earns less identification confidence than a known player."""
    vocab = STOP_WORDS | TEAM_WORDS | set(" ".join(MAKERS + SETS + COLORS + PATTERNS + INSERTS).split())
    words = re.findall(r"[A-Za-z][A-Za-z.'-]+", title)
    run: list[str] = []
    best: list[str] = []
    for w in words + [""]:
        lw = w.lower().strip(".'-")
        if w and w[0].isupper() and lw not in vocab and len(lw) > 1:
            run.append(lw)
            continue
        if 2 <= len(run) <= 3 and len(run) > len(best):
            best = run[:]
        run = []
    return " ".join(best) if best else None


def parse_title(title: str, players: PlayerIndex | None = None,
                excluded_brands: Iterable[str] = ()) -> CardIdentity:
    t = normalize(title)
    cid = CardIdentity(title=title)
    conf = 0.0

    # --- player
    if players is not None:
        p, how, n = players.find(t)
        if p is not None:
            cid.player, cid.player_how, cid.player_tier = p.name, how, p.tier
            cid.player_demand, cid.sport = p.demand, p.sport
            cid.multi_player = n > 1
            conf += {"exact": 0.35, "misspelled": 0.3, "surname": 0.22, "fuzzy": 0.25}[how]

    if cid.player is None:
        cid.player_guess = _guess_name(title)
        if cid.player_guess:
            conf += 0.18

    # --- sport (if no player told us)
    if cid.sport is None:
        for sport, words in SPORT_WORDS.items():
            if any(_has(w, t) for w in words):
                cid.sport = sport
                break

    # --- year
    cid.year = _find_year(t)
    years = set(re.findall(r"(?<![\d/#])((?:19[5-9]|20[0-3])\d)(?![\d])", t))
    if cid.year:
        conf += 0.15
    if len(years) > 1:
        conf -= 0.05

    # --- maker / set
    for mk in MAKERS:
        if _has(mk, t):
            cid.maker = mk
            break
    for s in SETS:
        if _has(s, t):
            cid.set_name = s
            break
    if cid.set_name:
        conf += 0.15
        if cid.maker is None:
            for mk in MAKERS:
                if mk in cid.set_name:
                    cid.maker = mk
    elif cid.maker:
        conf += 0.07
    for b in excluded_brands:
        if _has(normalize(b), t):
            cid.excluded_brand = b
            break

    # --- card number
    cid.card_number = _find_card_number(t)
    if cid.card_number:
        conf += 0.1

    # --- rookie / short print
    cid.rookie = bool(re.search(r"\b(rc|rookie|rookies|1st bowman|first bowman|rated rookie|rpa)\b", t))
    cid.first_bowman = bool(re.search(r"\b(1st bowman|first bowman)\b", t))
    cid.short_print = bool(re.search(r"\b(ssp|sp|short print|super short print|case hit)\b", t))

    # --- auto / memorabilia
    cid.auto = bool(re.search(r"\b(auto|autos|autograph|autographed|autographs|signed|signature|signatures|rpa|on[- ]card)\b", t)) \
        and not re.search(r"\b(facsimile|auto grade|non[- ]auto|no auto)\b", t)
    cid.memorabilia = bool(re.search(r"\b(patch|jersey|relic|memorabilia|swatch|game[- ]used|game[- ]worn|rpa|bat)\b", t))

    # --- grade
    cid.grader, cid.grade = _find_grade(t)
    if cid.graded or re.search(r"\braw\b", t):
        conf += 0.05

    # --- serial
    cid.serial_no, cid.print_run = _find_serial(t)

    # --- insert / parallel (strip team names first so "Red Sox" is not a red parallel)
    tp = t
    for fp in COLOR_FALSE_POSITIVES:
        tp = tp.replace(fp, " ")
    for ins in INSERTS:
        if _has(ins, tp):
            cid.insert = ins
            break
    found: list[str] = []
    for c in COLORS:
        if _has(c, tp) and not (c == "black" and cid.set_name == "black"):
            found.append(c)
    for pat in PATTERNS:
        if pat == "prizm" and (cid.set_name or "").startswith("prizm"):
            continue  # "Prizm" is the set here; the colour word ("Silver Prizm") is the parallel
        if _has(pat, tp):
            found.append(pat.replace("x-fractor", "xfractor").replace("tie dye", "tie-dye").replace("die cut", "die-cut"))
    if found:
        # alphabetical so "Gold Refractor" and "Refractor Gold" are the same parallel
        cid.parallel = " ".join(sorted(set(found)))
        conf += 0.1
    elif re.search(r"\bbase\b", tp):
        cid.parallel = None
        conf += 0.1
    else:
        conf += 0.04

    # --- lots / condition / fakes
    cid.is_lot = bool(re.search(r"\b(lot|lots|bundle|collection of|binder|shoebox|mystery|repack)\b|\b([2-9]|\d{2,})\s?(?:cards|card lot)\b|\(\s?x\s?\d+\s?\)|\bx\d{1,3}\b", t))
    cid.condition_flags = [w for w in CONDITION_WORDS if _has(w, t)]
    cid.fake_flags = [w for w in FAKE_WORDS if _has(w, t)]
    if cid.multi_player:
        conf -= 0.1
    if cid.is_lot:
        conf *= 0.3
    cid.id_confidence = round(max(0.0, min(1.0, conf)), 2)
    return cid


def same_card(a: CardIdentity, b: CardIdentity) -> tuple[bool, str]:
    """Strict comparison. Returns (match, reason when not)."""
    if b.is_lot:
        return False, "lot"
    if b.fake_flags:
        return False, "fake/reprint"
    if a.player and b.player and name_key(a.player) != name_key(b.player):
        return False, "player"
    if a.player and not b.player:
        return False, "player missing"
    if not a.player and a.player_guess:
        bt = normalize(b.title).replace(".", "")
        if not all(_has(w, bt) for w in a.player_guess.split()):
            return False, "player (unlisted) missing"
    if a.year and b.year and a.year != b.year:
        return False, "year"
    if a.set_name and b.set_name and a.set_name != b.set_name:
        # tolerate "bowman chrome" vs "1st bowman" style overlaps
        if not (a.set_name in b.set_name or b.set_name in a.set_name):
            return False, "set"
    if (a.parallel or None) != (b.parallel or None):
        return False, "parallel"
    if (a.insert or None) != (b.insert or None):
        return False, "insert"
    if (a.print_run or None) != (b.print_run or None):
        return False, "print run"
    if a.auto != b.auto:
        return False, "auto"
    if a.memorabilia != b.memorabilia:
        return False, "memorabilia"
    if a.graded != b.graded:
        return False, "raw vs graded"
    if a.graded and (a.grader != b.grader or a.grade != b.grade):
        return False, "grade"
    if a.card_number and b.card_number and a.card_number != b.card_number:
        return False, "card number"
    if b.condition_flags:
        return False, "condition"
    return True, ""
