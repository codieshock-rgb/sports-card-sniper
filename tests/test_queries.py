from sniper.queries import MAX_Q, build_queries, pack_or, plan, typo_variants


def test_pack_or_respects_limit():
    names = [f"player number {i}" for i in range(30)]
    packs = pack_or(names, "auto")
    assert all(len(q) <= MAX_Q for q in packs)
    assert packs[0].startswith("(") and packs[0].endswith(") auto")
    assert sum(q.count(",") + 1 for q in packs) == 30
    assert pack_or(["solo"], "auto") == ["solo auto"]
    assert pack_or(["a", "b"], prefix="football") == ["football (a, b)"]


def test_typos():
    t = typo_variants("Patrick Mahomes")
    assert t and all(x != "mahomes" for x in t)
    assert typo_variants("Cam Ward") == []  # too short to typo safely


def test_build_queries_cover_all_families(cfg_all, players):
    qs = build_queries(cfg_all, players)
    fams = {q.family for q in qs}
    assert {"firehose", "hold", "stars", "emerging", "rookies", "prospects", "legends", "card_types",
            "serials", "sloppy", "lots"} <= fams
    assert all(len(q.q) <= MAX_Q for q in qs)
    assert any(q.category == "lots" for q in qs)
    sports_in_types = {q.id.split(":")[1] for q in qs if q.family == "card_types"}
    assert sports_in_types == {"football", "basketball", "baseball", "hockey"}


def test_plan_prefers_overdue_and_respects_budget(cfg_all, players):
    qs = build_queries(cfg_all, players)
    first = plan(qs, {}, 1000.0, 20)
    assert len(first) == 20 and first[0].query.family == "firehose"
    stats = {(p.query.id, p.mode): {"last_run": 1000.0, "runs": 1, "alerts": 0, "candidates": 0} for p in first}
    second = plan(qs, stats, 1000.0 + 300, 20)
    ran = {(p.query.id, p.mode) for p in first if p.query.family != "firehose"}
    assert not ran & {(p.query.id, p.mode) for p in second}   # rotation: just-run searches wait their turn


def test_productive_queries_get_priority(cfg_all, players):
    qs = build_queries(cfg_all, players)
    stats = {(q.id, m): {"last_run": 0.0, "runs": 10, "alerts": 0, "candidates": 0} for q in qs for m in q.modes}
    target = [q for q in qs if q.family == "legends"][0]
    stats[(target.id, "bin_new")] = {"last_run": 0.0, "runs": 10, "alerts": 6, "candidates": 30}
    picked = plan(qs, stats, 10_000_000.0, 5)
    assert any(p.query.id == target.id and p.mode == "bin_new" for p in picked)
