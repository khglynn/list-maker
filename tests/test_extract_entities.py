"""Extraction-time data contract (Workstream A8).

sanitize_mention / sanitize_fact / parse_json_object are pure (no OpenAI call),
so we can pin the contract that protects the DB before any rows are written:
confidence stays in [0,1], core fields are required, unknown entity_types fall
back to 'other' + needs_review, and low-confidence mentions are flagged.
"""

from pathlib import Path

import pytest

from pipeline.scrapers.ai_daily.extract_entities import (
    EPISODE_SUMMARY_FIELDS,
    _confidence_cell,
    FILTER_STAT_KEYS,
    LOCKED_TYPES,
    MEDIA_TYPES,
    EpisodeInput,
    UsageInfo,
    episode_summary_row,
    get_profile,
    parse_json_object,
    postprocess_mention_types,
    process_episode_mentions,
    process_episode_mentions_with_stats,
    sanitize_fact,
    sanitize_mention,
    write_csv,
)
from pipeline.scrapers.ai_daily.sponsors import Sponsor


def _mention(**overrides):
    base = {
        "mention_text": "ChatGPT",
        "canonical_name": "ChatGPT",
        "context_snippet": "They talked about ChatGPT at length.",
        "entity_type": "software_product",
        "sentiment_label": "positive",
        "confidence": 0.9,
    }
    base.update(overrides)
    return base


# --- media extraction profile (Workstream D: PCHH + Culture Gabfest) ---


def test_get_profile_selects_tech_vs_media() -> None:
    tech = get_profile("entity_extraction")
    assert tech.name == "tech"
    assert "software_product" in tech.types and "movie" not in tech.types
    assert tech.apply_tech_heuristics is True

    media = get_profile("media_extraction")
    assert media.name == "media"
    assert "movie" in media.types and "book" in media.types
    assert "software_product" not in media.types
    assert media.apply_tech_heuristics is False
    assert "What's Making Me Happy" in media.system_prompt  # segment-aware media prompt


def test_get_profile_defaults_to_tech() -> None:
    assert get_profile(None).name == "tech"
    assert get_profile("song_extraction").name == "tech"  # non-media slug → tech default


def test_sanitize_mention_media_type_survives_under_media_profile() -> None:
    m = sanitize_mention(
        _mention(entity_type="movie", canonical_name="Dune: Part Two", mention_text="Dune"),
        episode_id=1,
        confidence_review_threshold=0.5,
        valid_types=MEDIA_TYPES,
    )
    assert m is not None and m["entity_type"] == "movie"  # not forced to "other"


def test_sanitize_mention_cross_profile_type_falls_back() -> None:
    # A tech type isn't valid under the media taxonomy → other + needs_review.
    m = sanitize_mention(
        _mention(entity_type="software_product"),
        episode_id=1,
        confidence_review_threshold=0.5,
        valid_types=MEDIA_TYPES,
    )
    assert m["entity_type"] == "other" and m["needs_review"] is True


def test_sanitize_mention_default_valid_types_is_tech() -> None:
    # Back-compat: the default taxonomy stays tech, so a media type falls back.
    m = sanitize_mention(
        _mention(entity_type="movie"), episode_id=1, confidence_review_threshold=0.5
    )
    assert m["entity_type"] == "other"


def test_postprocess_skips_tech_heuristics_for_media() -> None:
    base = {
        "entity_type": "other",
        "mention_text": "X",
        "canonical_name": "X",
        "context_snippet": "they discussed a big survey of fans",
        "needs_review": False,
        "review_reason": None,
    }
    # Tech profile: "other" + "survey" context → retyped to survey by the heuristic.
    tech = postprocess_mention_types(dict(base), valid_types=LOCKED_TYPES, apply_tech_heuristics=True)
    assert tech["entity_type"] == "survey"
    # Media profile: heuristics skipped → stays "other".
    media = postprocess_mention_types(dict(base), valid_types=MEDIA_TYPES, apply_tech_heuristics=False)
    assert media["entity_type"] == "other"


def test_postprocess_media_type_survives() -> None:
    m = postprocess_mention_types(
        {
            "entity_type": "book",
            "mention_text": "X",
            "canonical_name": "X",
            "context_snippet": "a wonderful novel",
            "needs_review": False,
            "review_reason": None,
        },
        valid_types=MEDIA_TYPES,
        apply_tech_heuristics=False,
    )
    assert m["entity_type"] == "book"  # survived the media post-process


def test_parse_json_object_plain_and_fenced() -> None:
    assert parse_json_object('{"a": 1}') == {"a": 1}
    assert parse_json_object('```json\n{"a": 2}\n```') == {"a": 2}


def test_parse_json_object_rejects_non_object() -> None:
    with pytest.raises(ValueError):
        parse_json_object("not json at all")
    with pytest.raises(ValueError):
        parse_json_object("[1, 2, 3]")  # a list, not an object


def test_sanitize_fact_clamps_confidence_and_requires_key() -> None:
    assert sanitize_fact({"fact_key": "modality", "confidence": 1.5})["confidence"] == 1.0
    assert sanitize_fact({"fact_key": "x", "confidence": "bad"})["confidence"] == 0.5
    assert sanitize_fact({"fact_value": "no key"}) is None
    assert sanitize_fact("not a dict") is None


def test_sanitize_mention_clamps_confidence_to_unit_interval() -> None:
    assert sanitize_mention(_mention(confidence=1.5), 1, 0.4)["confidence"] == 1.0
    assert sanitize_mention(_mention(confidence=-0.2), 1, 0.4)["confidence"] == 0.0
    # Unparseable is not 0.5 — it is unknown. See the NULL-confidence tests below.
    assert sanitize_mention(_mention(confidence="nope"), 1, 0.4)["confidence"] is None


def test_sanitize_mention_flags_low_confidence_for_review() -> None:
    out = sanitize_mention(_mention(confidence=0.1), 1, 0.4)
    assert out["needs_review"] is True
    assert out["review_reason"] == "low_confidence"


def test_sanitize_mention_unknown_type_becomes_other_and_needs_review() -> None:
    out = sanitize_mention(_mention(entity_type="dragon"), 1, 0.4)
    assert out["entity_type"] == "other"
    assert out["needs_review"] is True
    assert out["review_reason"] == "model_proposed_unknown_type"

    # The unknown-type reason is NOT overwritten by the later low-confidence check.
    combined = sanitize_mention(_mention(entity_type="dragon", confidence=0.05), 1, 0.4)
    assert combined["review_reason"] == "model_proposed_unknown_type"


def test_sanitize_mention_requires_core_fields() -> None:
    assert sanitize_mention(_mention(canonical_name=""), 1, 0.4) is None
    assert sanitize_mention(_mention(mention_text=""), 1, 0.4) is None
    assert sanitize_mention(_mention(context_snippet=""), 1, 0.4) is None
    assert sanitize_mention("not a dict", 1, 0.4) is None


def test_sanitize_mention_confidence_always_in_unit_interval() -> None:
    """Every value the model CAN give a number for lands in [0,1]."""
    for value in [-5, 0, 0.5, 1, 99, "0.75"]:
        out = sanitize_mention(_mention(confidence=value), 1, 0.0)
        assert out is not None
        assert 0.0 <= out["confidence"] <= 1.0


# --- the NULL-confidence contract (2026-09-03) ---
# The sanitizer used to fabricate 0.5 whenever the model omitted or mangled the field,
# which is indistinguishable from a model that genuinely said 0.5. It now writes NULL
# and flags the mention. These tests pin "unknown stays unknown" at every entry point.


def test_sanitize_mention_unusable_confidence_becomes_null_and_flagged() -> None:
    for value in ["x", None, [], {}]:
        out = sanitize_mention(_mention(confidence=value), 1, 0.4)
        assert out is not None
        assert out["confidence"] is None, value
        assert out["needs_review"] is True, value
        assert out["review_reason"] == "missing_confidence", value


def test_sanitize_mention_missing_confidence_key_becomes_null_and_flagged() -> None:
    mention = _mention()
    del mention["confidence"]
    out = sanitize_mention(mention, 1, 0.4)
    assert out["confidence"] is None
    assert out["needs_review"] is True
    assert out["review_reason"] == "missing_confidence"


def test_sanitize_mention_non_finite_confidence_becomes_null_not_one() -> None:
    """json.loads accepts the bare NaN/Infinity literals, and clamping NaN yields 1.0 —
    the most confident value there is, for a number that means nothing."""
    for value in [float("nan"), float("inf"), float("-inf")]:
        out = sanitize_mention(_mention(confidence=value), 1, 0.4)
        assert out["confidence"] is None, value
        assert out["review_reason"] == "missing_confidence", value


def test_sanitize_mention_missing_confidence_does_not_steal_a_more_specific_reason() -> None:
    """An unknown entity_type is the more actionable reason; missing_confidence only
    fills a reason slot nothing else claimed."""
    mention = _mention(entity_type="dragon")
    del mention["confidence"]
    out = sanitize_mention(mention, 1, 0.4)
    assert out["confidence"] is None
    assert out["review_reason"] == "model_proposed_unknown_type"


def test_confidence_csv_cell_is_empty_for_unknown() -> None:
    """f"{None:.4f}" raises TypeError, which would have crashed both CSV writers on the
    first honest NULL. An empty cell is what load_entity_batch reads as SQL NULL."""
    assert _confidence_cell(None) == ""
    assert _confidence_cell(0.9) == "0.9000"
    assert _confidence_cell(0) == "0.0000"


# --- process_episode_mentions: the shared sanitize->postprocess->filter pipeline ---
# This is the single definition of "what production extracts," reused by the eval
# harness, so the filter behavior is pinned here.


def test_process_episode_mentions_drops_non_editorial_by_default() -> None:
    tech = get_profile("entity_extraction")
    raw = {
        "mentions": [
            _mention(canonical_name="ChatGPT", entity_type="software_product", is_editorial=True),
            _mention(canonical_name="SponsorCo", entity_type="organization", is_editorial=False),
        ]
    }
    out = process_episode_mentions(raw, 1, tech)
    names = {m["canonical_name"] for m in out}
    assert "ChatGPT" in names
    assert "SponsorCo" not in names  # ad read dropped


def test_process_episode_mentions_focus_core_types_keeps_other() -> None:
    tech = get_profile("entity_extraction")
    raw = {
        "mentions": [
            _mention(canonical_name="ChatGPT", entity_type="software_product"),  # core -> kept
            _mention(canonical_name="Sam Altman", entity_type="person"),         # non-core -> dropped
            _mention(canonical_name="Mystery Thing", entity_type="dragon"),      # unknown -> 'other' -> kept
        ]
    }
    out = process_episode_mentions(raw, 1, tech)
    types = {m["canonical_name"]: m["entity_type"] for m in out}
    assert types.get("ChatGPT") == "software_product"
    assert "Sam Altman" not in types          # non-core filtered out under focus_core_types
    assert types.get("Mystery Thing") == "other"  # unknown kept for review


def test_process_episode_mentions_keeps_ads_tagged_by_default() -> None:
    """Ads are kept and tagged, not dropped (Kevin, 2026-09-01).

    Before this, an ad the model flagged was discarded — which is why the only ads in
    the database are the ones the model MISSED, stored as editorial at full weight.
    """
    tech = get_profile("entity_extraction")
    raw = {
        "mentions": [
            _mention(canonical_name="Sam Altman", entity_type="person", is_editorial=True),
            _mention(canonical_name="SponsorCo", entity_type="organization", is_editorial=False),
        ]
    }
    out = process_episode_mentions(raw, 1, tech, focus_core_types=False)
    by_name = {m["canonical_name"]: m for m in out}
    assert set(by_name) == {"Sam Altman", "SponsorCo"}
    assert by_name["SponsorCo"]["is_editorial"] is False
    assert by_name["SponsorCo"]["sponsor_source"] == "model"
    # Editorial keeps a NULL source — the absence of evidence, not a fourth value.
    assert by_name["Sam Altman"]["is_editorial"] is True
    assert by_name["Sam Altman"]["sponsor_source"] is None


def test_an_article_never_gets_an_ad_tag() -> None:
    """Not from the model's answer, not from a cue phrase, not from a roster: an article
    holds no ad reads (498 article mentions were tagged by 2026-12-21). The same input as
    a podcast is tagged three ways, so this can't pass by the evidence being weak."""
    text = "Today's episode is brought to you by HyperAgent, where you run fleets of agents."
    raw = {"mentions": [
        _mention(canonical_name="Claude Opus 5.6", mention_text="Claude Opus 5.6",
                 context_snippet="Our new model.", is_editorial=False),
        _mention(canonical_name="HyperAgent", mention_text="HyperAgent", context_snippet=text),
        _mention(canonical_name="Blitzy", mention_text="Blitzy"),
    ]}
    args = (raw, 1, get_profile("entity_extraction"))
    evidence = {"roster": [Sponsor("Blitzy", None)], "transcript_text": text}

    podcast, _ = process_episode_mentions_with_stats(*args, **evidence)
    assert [m["sponsor_source"] for m in podcast] == ["model", "phrase", "roster"]

    article, stats = process_episode_mentions_with_stats(
        *args, **evidence, has_ad_reads=False, drop_sponsor_mentions=True
    )
    assert [(m["is_editorial"], m["sponsor_source"]) for m in article] == [(True, None)] * 3
    assert stats["sponsor_tagged"] == 0 and stats["non_editorial_dropped"] == 0


@pytest.mark.parametrize("flags, tag", [([], "model"), (["--no-ad-reads"], "")])
def test_the_no_ad_reads_flag_reaches_the_file_the_loader_reads(
    monkeypatch, tmp_path, flags, tag
) -> None:
    import csv
    import sys

    from pipeline.scrapers.ai_daily import extract_entities as ee

    (tmp_path / "eps.csv").write_text(
        "episode_id,title,publish_date,episode_url\n7,A post,2026-12-21,https://x/a\n")
    (tmp_path / "7-a-post.txt").write_text("Introducing Claude Opus 5.6.")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr(ee, "load_environment", lambda root: None)
    monkeypatch.setattr(ee, "model_extract", lambda **k: (
        {"mentions": [_mention(is_editorial=False)]}, UsageInfo(1, 1, 2, None, None, None)))
    monkeypatch.setattr(sys, "argv", [
        "extract_entities.py", "--episodes", "7", "--episodes-csv", str(tmp_path / "eps.csv"),
        "--transcripts-dir", str(tmp_path), "--output-dir", str(tmp_path / "out"),
        "--batch-name", "b", *flags])
    ee.main()

    with open(tmp_path / "out" / "b" / "mentions.csv", newline="") as f:
        assert [r["sponsor_source"] for r in csv.DictReader(f)] == [tag]


def test_process_episode_mentions_can_still_drop_ads_on_request() -> None:
    tech = get_profile("entity_extraction")
    raw = {
        "mentions": [
            _mention(canonical_name="Sam Altman", entity_type="person", is_editorial=True),
            _mention(canonical_name="SponsorCo", entity_type="organization", is_editorial=False),
        ]
    }
    out = process_episode_mentions(
        raw, 1, tech, drop_sponsor_mentions=True, focus_core_types=False
    )
    assert {m["canonical_name"] for m in out} == {"Sam Altman"}


def test_process_episode_mentions_handles_bad_input() -> None:
    tech = get_profile("entity_extraction")
    assert process_episode_mentions({}, 1, tech) == []
    assert process_episode_mentions({"mentions": "nope"}, 1, tech) == []


# ---- filter stats: an empty result must be explainable (2026-08-23, episode 8429) ----

def test_filter_stats_explain_an_all_filtered_result() -> None:
    from pipeline.scrapers.ai_daily.extract_entities import process_episode_mentions_with_stats

    tech = get_profile("entity_extraction")
    raw = {"mentions": [
        _mention(canonical_name="Every", mention_text="Every", entity_type="organization",
                 context_snippet="Dan Shipper of Every wrote the essay."),
        {"mention_text": "", "canonical_name": "", "context_snippet": ""},  # invalid
    ]}
    kept, stats = process_episode_mentions_with_stats(raw, 8429, tech)
    assert kept == []
    assert stats == {"raw": 2, "sanitize_dropped": 1, "non_editorial_dropped": 0,
                     "non_core_type_dropped": 1, "sponsor_tagged": 0, "kept": 0}


def test_an_ad_only_episode_is_not_a_declared_empty_result() -> None:
    """The 2026-08-23 failure in its new form.

    Episode 8429's candidates were all removed by the filters, the loader saw an empty
    file, and the day went red. An episode whose only content is a sponsor read used to
    land in that same hole — every mention dropped for being non-editorial. Now the ad
    is KEPT and tagged, so the batch has mentions, the loader takes the normal path, and
    the stats say plainly that the content was advertising.
    """
    from pipeline.scrapers.ai_daily.extract_entities import process_episode_mentions_with_stats

    tech = get_profile("entity_extraction")
    raw = {"mentions": [
        _mention(canonical_name="HyperAgent", mention_text="HyperAgent",
                 context_snippet="This episode is brought to you by HyperAgent.", is_editorial=False),
    ]}
    kept, stats = process_episode_mentions_with_stats(raw, 8429, tech)
    assert len(kept) == 1
    assert stats["kept"] == 1 and stats["sponsor_tagged"] == 1
    assert stats["non_editorial_dropped"] == 0
    assert kept[0]["is_editorial"] is False and kept[0]["sponsor_source"] == "model"


def test_filter_stats_count_what_survives() -> None:
    from pipeline.scrapers.ai_daily.extract_entities import process_episode_mentions_with_stats

    tech = get_profile("entity_extraction")
    raw = {"mentions": [_mention(), _mention(canonical_name="Claude", mention_text="Claude", entity_type="model")]}
    kept, stats = process_episode_mentions_with_stats(raw, 1, tech)
    assert len(kept) == 2 and stats["raw"] == 2 and stats["kept"] == 2
    # The plain wrapper returns the same mentions — the eval harness relies on it.
    assert process_episode_mentions(raw, 1, tech) == kept


def test_filter_stats_on_bad_input_are_all_zero() -> None:
    from pipeline.scrapers.ai_daily.extract_entities import FILTER_STAT_KEYS, process_episode_mentions_with_stats

    kept, stats = process_episode_mentions_with_stats({"mentions": "nope"}, 1, get_profile("entity_extraction"))
    assert kept == [] and stats == {k: 0 for k in FILTER_STAT_KEYS}


def test_episode_summary_row_matches_the_csv_columns(tmp_path) -> None:
    """The per-episode row and the episode_summary.csv column list stay in lockstep.

    PR #23 (2026-09-01) added four filter counters to the row and not to the column
    list; csv.DictWriter then refused every batch ("dict contains fields not in
    fieldnames") and the media backfill failed 64/64 batches before a single mention
    loaded. A row is built through the real function and written through the real
    writer, so the next added stat fails here instead of in production.
    """
    episode = EpisodeInput(1, "2026-09-01", "t", "https://x", tmp_path / "1.txt")
    usage = UsageInfo(10, 5, 15, None, None, None)
    row = episode_summary_row(episode, [_mention(needs_review=True)], dict.fromkeys(FILTER_STAT_KEYS, 0), usage)
    assert list(row) == EPISODE_SUMMARY_FIELDS
    assert row["review_count"] == 1 and row["mention_count"] == 1
    write_csv(tmp_path / "s.csv", [row], EPISODE_SUMMARY_FIELDS)
    assert (tmp_path / "s.csv").read_text().splitlines()[0] == ",".join(EPISODE_SUMMARY_FIELDS)


def test_mention_csv_columns_match_what_the_loader_reads(tmp_path) -> None:
    """mentions.csv gets the same lockstep guard as episode_summary.csv.

    That file is the loader's actual input, so a column added to the row and not to the
    list fails the whole batch the same way PR #23 did — and a column added to the list
    and not read by the loader is a value that silently never lands. Both halves are
    pinned here: the writer accepts the row, and load_entity_batch names every field it
    consumes.
    """
    from pipeline.scrapers.ai_daily.extract_entities import MENTION_CSV_FIELDS
    from pipeline.scrapers.ai_daily import load_entity_batch as leb

    row = {
        "episode_id": 1,
        "entity_type": "software_product",
        "canonical_name": "Blitzy",
        "mention_text": "Blitzy",
        "platform": "",
        "source_url": "",
        "sentiment_label": "neutral",
        "is_editorial": "false",
        "sponsor_source": "roster",
        "confidence": "0.9000",
        "needs_review": "false",
        "review_reason": "",
        "context_snippet": "Brought to you by Blitzy.",
        "quoted_text": "",
        "facts_json": "[]",
    }
    assert sorted(row) == sorted(MENTION_CSV_FIELDS)
    write_csv(tmp_path / "m.csv", [row], MENTION_CSV_FIELDS)
    assert (tmp_path / "m.csv").read_text().splitlines()[0] == ",".join(MENTION_CSV_FIELDS)

    # The loader reads these by key; a rename here would KeyError at load time.
    source = (Path(leb.__file__)).read_text(encoding="utf-8")
    for field in ("sponsor_source", "is_editorial", "context_snippet", "facts_json"):
        assert f'"{field}"' in source or f"'{field}'" in source, field


def test_sponsor_source_is_written_as_an_empty_cell_not_the_string_none() -> None:
    """The loader turns "" into SQL NULL; the string "none" would trip sql/009's CHECK."""
    from pipeline.scrapers.ai_daily.extract_entities import process_episode_mentions

    tech = get_profile("entity_extraction")
    kept = process_episode_mentions({"mentions": [_mention()]}, 1, tech)
    assert kept[0]["sponsor_source"] is None
    assert (kept[0].get("sponsor_source") or "") == ""


# --- deterministic refusals (exit 2) ---
# Both checks run before the first model call and reproduce identically on a retry.
# Raised inline rather than through `except RuntimeError`, because this file also
# raises RuntimeError for transient HTTP failures — the retryable case.


def test_missing_model_key_exits_deterministically(monkeypatch) -> None:
    from pipeline.scrapers.ai_daily import extract_entities as ee

    monkeypatch.setattr("sys.argv", ["extract_entities.py"])
    # Set rather than deleted: main() calls load_environment() first, and load_dotenv
    # will not override a variable that is already present — so this holds on a
    # machine with a real .env.local as well as on a bare CI runner.
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    with pytest.raises(SystemExit) as exc:
        ee.main()
    assert exc.value.code == 2


def test_missing_input_files_are_deterministic(monkeypatch, tmp_path) -> None:
    """A missing episodes CSV raises FileNotFoundError, which the __main__ block maps
    to exit 2. Asserted at the raise; the process-level proof is the next test."""
    from pipeline.scrapers.ai_daily import extract_entities as ee

    monkeypatch.setattr(
        "sys.argv",
        ["extract_entities.py", "--episodes-csv", str(tmp_path / "nope.csv")],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    with pytest.raises(FileNotFoundError):
        ee.main()


def test_the_process_really_exits_two(tmp_path) -> None:
    """The one end-to-end proof of the convention. Everything else asserts SystemExit
    inside this process, but what run_new_episodes.run_script actually reads is a real
    subprocess's returncode — including the __main__ handler, which no in-process test
    can reach. Hermetic: it fails at the file check, before any OpenAI or DB call."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    from pipeline.scrapers.ai_daily import extract_entities as ee

    result = subprocess.run(
        [
            sys.executable,
            str(Path(ee.__file__).resolve()),
            "--episodes-csv",
            str(tmp_path / "nope.csv"),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "OPENAI_API_KEY": "sk-test"},
    )
    assert result.returncode == 2, result.stderr[-500:]
    assert "Missing input file" in result.stderr


# --- the model route (2026-11-14: OpenAI closed the account; OpenRouter carries it) ---


def test_route_prefers_openrouter_when_both_keys_are_set(monkeypatch) -> None:
    from pipeline.scrapers.ai_daily import extract_entities as ee

    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("OPENAI_API_KEY", "oa-key")
    route = ee.resolve_route()
    assert route.provider == "openrouter"
    assert route.endpoint == ee.OPENROUTER_CHAT_COMPLETIONS_ENDPOINT
    assert route.api_key == "or-key"
    # The same pinned model, by OpenRouter's vendor-prefixed name.
    assert route.model_id("gpt-4.1-mini") == "openai/gpt-4.1-mini"
    assert route.model_id("google/gemini-3.5-flash") == "google/gemini-3.5-flash"


def test_route_falls_back_to_openai_direct(monkeypatch) -> None:
    from pipeline.scrapers.ai_daily import extract_entities as ee

    monkeypatch.setenv("OPENROUTER_API_KEY", " ")
    monkeypatch.setenv("OPENAI_API_KEY", "oa-key")
    route = ee.resolve_route()
    assert route.provider == "openai" and route.api_key == "oa-key"
    assert route.model_id("gpt-4.1-mini") == "gpt-4.1-mini"


def test_route_is_none_without_any_key(monkeypatch) -> None:
    from pipeline.scrapers.ai_daily import extract_entities as ee

    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    assert ee.resolve_route() is None


class _Resp:
    def __init__(self, status_code: int, body: dict) -> None:
        import json as _json

        self.status_code = status_code
        self._body = body
        self.text = _json.dumps(body)
        self.headers: dict = {}

    def json(self) -> dict:
        return self._body


def _episode() -> EpisodeInput:
    return EpisodeInput(1, "2026-11-14", "t", "", Path("/dev/null"))


def test_model_extract_sends_the_routed_model_to_the_routed_endpoint(monkeypatch) -> None:
    from pipeline.scrapers.ai_daily import extract_entities as ee

    sent: dict = {}

    def fake_post(url, headers, json, timeout):
        sent.update(url=url, auth=headers["Authorization"], model=json["model"])
        return _Resp(200, {
            "choices": [{"message": {"content": '{"episode_id": 1, "mentions": []}'}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
        })

    monkeypatch.setattr(ee.requests, "post", fake_post)
    route = ee.ModelRoute("openrouter", ee.OPENROUTER_CHAT_COMPLETIONS_ENDPOINT, "or-key")
    raw, usage = ee.model_extract(route, "gpt-4.1-mini", _episode(), "text", get_profile(None))
    assert sent == {
        "url": ee.OPENROUTER_CHAT_COMPLETIONS_ENDPOINT,
        "auth": "Bearer or-key",
        "model": "openai/gpt-4.1-mini",
    }
    assert raw["episode_id"] == 1
    # Priced by the bare id: OpenRouter charges OpenAI's list price for this model.
    assert usage.estimated_total_cost_usd == pytest.approx(1000 / 1e6 * 0.40 + 100 / 1e6 * 1.60)


def test_a_refused_key_is_not_retried(monkeypatch) -> None:
    """2026-11-14's failure: 401 `account_deactivated`, three orchestrator retries of an
    answer that could not change. KeyRefused maps to exit 2 in the __main__ block."""
    from pipeline.scrapers.ai_daily import extract_entities as ee

    calls = []

    def fake_post(url, headers, json, timeout):
        calls.append(url)
        return _Resp(401, {"error": {"code": "account_deactivated"}})

    monkeypatch.setattr(ee.requests, "post", fake_post)
    route = ee.ModelRoute("openai", ee.OPENAI_CHAT_COMPLETIONS_ENDPOINT, "oa-key")
    with pytest.raises(ee.KeyRefused, match=r"OpenAI refused the key \(401\).*account_deactivated"):
        ee.model_extract(route, "gpt-4.1-mini", _episode(), "text", get_profile(None))
    assert len(calls) == 1


def test_a_moderation_403_names_the_episode_not_the_key(monkeypatch) -> None:
    """OpenRouter moderates OpenAI models; a flagged transcript is about that episode,
    so it must not read as (or exit like) a refused key."""
    from pipeline.scrapers.ai_daily import extract_entities as ee

    monkeypatch.setattr(ee.requests, "post", lambda url, headers, json, timeout: _Resp(
        403, {"error": {"code": 403, "message": "flagged",
                        "metadata": {"reasons": ["x"], "flagged_input": "..."}}}))
    route = ee.ModelRoute("openrouter", ee.OPENROUTER_CHAT_COMPLETIONS_ENDPOINT, "or-key")
    with pytest.raises(RuntimeError, match="moderation flagged episode 1") as exc:
        ee.model_extract(route, "gpt-4.1-mini", _episode(), "text", get_profile(None))
    assert not isinstance(exc.value, ee.KeyRefused)
    assert "or-key" not in repr(route)
