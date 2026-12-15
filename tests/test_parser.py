from sniper.parser import parse_title, same_card


def p(t, players):
    return parse_title(t, players, ["leaf", "wild card"])


def test_full_title(players):
    c = p("2024 Panini Prizm Jayden Daniels Silver Prizm Rookie RC #301 PSA 10 GEM MINT", players)
    assert c.player == "Jayden Daniels" and c.sport == "football"
    assert c.year == 2024 and c.set_name == "prizm" and c.card_number == "301"
    assert c.rookie and c.parallel == "silver" and c.graded and c.grade_label == "PSA 10"
    assert c.id_confidence >= 0.8


def test_misspelled_and_fuzzy_player(players):
    assert p("Wembanyana rookie 2023 prizm", players).player_how == "misspelled"
    c = p("Patrick Mahommes 2022 Donruss downtown", players)
    assert c.player == "Patrick Mahomes" and c.player_how == "fuzzy" and c.insert == "downtown"


def test_surname_only_needs_distinctive_name(players):
    assert p("Mahomes 2017 Optic holo", players).player == "Patrick Mahomes"
    assert p("Allen 2018 Prizm silver", players).player is None  # 'allen' is too common


def test_serial_numbers(players):
    assert p("2024 Bowman Chrome Max Clark Auto 12/99 Blue Refractor", players).print_run == 99
    assert p("Topps Chrome Gold Refractor #/50", players).print_run == 50
    assert p("Superfractor 1/1 Topps", players).print_run == 1
    assert p("2013 Topps Travis Kelce Gold RC 1696/2013", players).print_run == 2013
    assert p("2017 Optic Mahomes PSA 9/10 centering", players).print_run is None
    assert p("2023/24 Prizm Wembanyama base", players).print_run is None


def test_parallel_order_and_team_colors(players):
    a = p("2025 Bowman Chrome Konnor Griffin Gold Refractor /50", players)
    b = p("2025 Bowman Chrome Konnor Griffin Refractor Gold /50", players)
    assert a.parallel == b.parallel == "gold refractor"
    c = p("2021 Topps Chrome Red Sox Rafael Devers Refractor", players)
    assert c.parallel == "refractor"  # 'Red Sox' is a team, not a red parallel
    assert p("2023-24 Prizm Victor Wembanyama Base RC #136", players).parallel is None


def test_flags(players):
    assert p("Lot of 25 football cards rookies autos", players).is_lot
    assert p("Tom Brady 2000 Bowman Chrome RP reprint", players).fake_flags
    assert p("2023 Prizm CJ Stroud Silver crease", players).condition_flags
    assert p("2024 Leaf Metal Drew Allar Auto", players).excluded_brand == "leaf"
    assert p("2025 Topps Chrome Cam Ward Auto RC", players).auto
    assert not p("2025 Topps Chrome Cam Ward facsimile signature", players).auto


def test_unlisted_player_guess(players):
    c = p("2018 Panini Contenders Nick Chubb Rookie Ticket Auto Browns", players)
    assert c.player is None and c.player_guess == "nick chubb"
    assert "nick chubb" in c.comp_query()


def test_same_card_guards(players):
    base = p("2024 Panini Prizm Jayden Daniels Rookie RC #301", players)
    silver = p("2024 Panini Prizm Jayden Daniels Silver Prizm RC #301", players)
    psa10 = p("2024 Panini Prizm Jayden Daniels Silver Prizm RC #301 PSA 10", players)
    silver2 = p("Jayden Daniels 2024 Prizm Silver Rookie #301", players)
    assert same_card(silver, base) == (False, "parallel")
    assert same_card(silver, psa10) == (False, "raw vs graded")
    assert same_card(silver, silver2)[0]
    gold50 = p("2025 Topps Chrome Cam Ward Gold Refractor /50", players)
    gold25 = p("2025 Topps Chrome Cam Ward Gold Refractor /25", players)
    assert same_card(gold50, gold25) == (False, "print run")


def test_comp_query_length(players):
    c = p("2024 Panini National Treasures Jayden Daniels Rookie Patch Auto RPA Gold 3/5 Commanders BGS 9.5", players)
    assert len(c.comp_query()) <= 100 and "jayden daniels" in c.comp_query()


def test_burrow_optic_rated_rookie_variation_current_behaviour(players):
    """Fixture 2 (Dec 2026 alert: bid $22.22, old max bid $100.50). Documents what the parser does
    TODAY; it is not an endorsement. PHASE 2: the cache key below has no card number (#301) and
    treats "Variation" as a generic parallel, so comps for other Optic Burrow "variation" cards
    (e.g. pricier parallels) can be matched. Identity is NOT fixed in Phase 1."""
    c = parse_title("Panini 2020 Donruss Optic Joe Burrow Rated Rookie Variation #301 Bengals", players)
    assert (c.player, c.year, c.set_name, c.card_number) == ("Joe Burrow", 2020, "donruss optic", "301")
    assert c.rookie and not c.graded and not c.auto and c.print_run is None
    assert c.parallel == "variation" and c.insert is None
    assert c.key() == "joe burrow|2020|donruss optic|variation|-|-|-|-|raw"   # no "#301" -> Phase 2
    assert c.id_confidence >= 0.5                                              # so it does get priced
