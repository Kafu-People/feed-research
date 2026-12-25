"""Typed settings, validated at boot.

A missing or malformed setting crashes the process on startup, not at 3am on the
first request that needs it.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Effort = Literal["low", "medium", "high", "xhigh", "max"]

# Slack conversation IDs: C (channels, incl. new private ones) or G (legacy
# private channels), then uppercase alphanumerics.
_CHANNEL_ID_RE = re.compile(r"[CG][A-Z0-9]{8,}")

# Never delivered, on any surface. A module constant rather than an inline
# default so tests and the cleanup tooling can import the same list.
DEFAULT_BLOCK_TERMS: tuple[str, ...] = (
    "israel",
    "israels",
    "israeli",
    "israelis",
    "idf",
    "gaza",
    "gazan",
    "gazans",
    "jerusalem",
    "tel aviv",
    "west bank",
    "knesset",
    "netanyahu",
    "mossad",
    "shin bet",
    "zionist",
    "zionism",
    "hamas",
    "hezbollah",
    "haaretz",
    "unit 8200",
    "nso group",
    # Trump, banned 2026-09-01. "trumps" carries the possessive, because
    # normalise_term strips the apostrophe from "Trump's". Checked against
    # 15,275 live articles first: all 35 "trumps" hits were the name, none
    # were the verb ("speed trumps accuracy"), so the term is safe here.
    "trump",
    "trumps",
    "trumpism",
    "maga",
    "truth social",
    "mar a lago",
    # South Korea, banned 2026-09-07. Each term checked against 19,187 live
    # articles first.
    #
    # "south korean" is listed separately because the gate matches on word
    # boundaries: "south korea" does NOT hit "South Korean", the trailing "n"
    # defeats the lookahead.
    #
    # Bare "korea"/"korean" are deliberately NOT here. They would match "North
    # Korean", a different country, and the 14 articles that hit are Lazarus
    # and IT-worker security reporting the Cybersecurity topic wants. The cost
    # is real: ~14 South Korea articles say only "Korean" (a lunar orbiter, the
    # Kospi) and survive. Under-blocking was chosen over deleting another
    # country's security coverage, which no later edit can bring back.
    #
    # "lg" is safe on word boundaries -- all 68 hits were the company, none
    # were an abbreviation. "seoul" catches an Android game with the city in
    # its title; three articles, judged acceptable.
    "south korea",
    "south korean",
    "south koreans",
    "seoul",
    "kospi",
    "sk hynix",
    "hynix",
    "lg",
)

# Publishers we do not carry. Distinct from `sites.opt_out_at`, which records
# that a PUBLISHER asked to be removed (invariant #3) -- this records that the
# OPERATOR banned them. Conflating the two would put words in a publisher's
# mouth and make "why is this site off?" unanswerable.
#
# Matched on the registrable domain, subdomains included.
DEFAULT_BLOCK_SITES: tuple[str, ...] = ("bbc.co.uk",)

# Every per-stage model setting, in one place. A module constant, not a class
# attribute: a leading-underscore attribute on a pydantic model becomes a
# private attr that the class itself cannot read back, so the test that checks
# this list is complete could not import it. Tests assert it covers every
# `ai_*_model` field, which is what stops a stage added later from being
# silently unguarded.
AI_MODEL_FIELDS: tuple[str, ...] = (
    "ai_model",
    "ai_distill_model",
    "ai_summary_model",
    "ai_answer_model",
    "ai_weekly_model",
    "ai_digest_model",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TT_",
        env_file=".env",
        env_nested_delimiter="__",
        extra="ignore",
        frozen=True,
    )

    env: Literal["local", "staging", "prod"] = "local"
    log_level: str = "INFO"

    # --- storage --------------------------------------------------------
    database_url: str = "postgresql+asyncpg://postgres:dev@localhost:5432/techtrend"
    database_pool_size: int = 10
    redis_url: str = "redis://localhost:6379/0"
    s3_bucket: str = "techtrend-local"
    s3_endpoint: str | None = None  # set for MinIO locally
    s3_access_key: str = "dev"  # MinIO only; ignored when endpoint is unset
    s3_secret_key: str = "devdevdev"  # noqa: S105 - local MinIO default; prod forbids s3_endpoint

    # --- crawler --------------------------------------------------------
    user_agent: str = "TechTrendBot/1.0 (+https://techtrend.example/bot; bot@techtrend.example)"
    # Hard ceiling. Invariant: one or two connections per site, never more.
    # An over-eager TT_PER_HOST_CONCURRENCY=32 is a *startup failure*, not a
    # publisher complaint.
    per_host_concurrency: int = Field(default=2, ge=1, le=2)
    fetch_timeout_s: float = 20.0
    respect_robots: bool = True

    # --- embeddings ------------------------------------------------------
    # SEMI-PERMANENT: changing the model is a corpus-wide re-embed.
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_fake: bool = False  # deterministic vectors; tests set this

    # --- ai -------------------------------------------------------------
    # Not TT_-prefixed: same var the Anthropic SDK reads from the process
    # env. Loading it here too makes `.env` sufficient in local dev.
    anthropic_api_key: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")
    # Set to the shared AI gateway (../ai-gateway) so the real key lives there
    # and ANTHROPIC_API_KEY holds this project's gateway token instead. Unset =
    # api.anthropic.com. Same unprefixed name the SDK reads, for the same reason.
    anthropic_base_url: str | None = Field(default=None, validation_alias="ANTHROPIC_BASE_URL")
    # Every stage runs on Haiku by user decision (2026-09-02): 5.5 since
    # 2026-12-25, a tenth of the price of 4.5. Each model
    # setting is still separate, so one stage can be promoted without moving
    # the rest -- `_effort_kwargs` and `_max_tokens` in ai/claude.py absorb
    # the call-shape differences between the families either way.
    ai_model: str = "claude-haiku-5-5"
    # Distill is expansion, not judgment, and the user is WAITING (~2s budget).
    # Haiku is fast and cheap and good at it; judging quality stays on ai_model.
    ai_distill_model: str = "claude-haiku-5-5"
    # Summarising runs once per posted story, and it is the most-read output
    # the system produces -- every reader in the channel sees it.
    # Measured 2026-09-01 on live articles against the student-readability
    # rules in summarize.md: Opus followed them best (mean sentence 17.7 words
    # vs Haiku's 24.1) but cost $14.66/month against Haiku's $2.13 at 28
    # summaries/day. Haiku chosen deliberately -- the gap is real but not worth
    # 7x, and as of 2026-09-07 the user has settled it: summaries are Haiku,
    # full stop. `_require_haiku_summaries_and_no_opus` below makes anything
    # else fail at boot, so this is no longer a one-line switch.
    ai_summary_model: str = "claude-haiku-5-5"
    # Rewriting, not reasoning: the thinking budget buys nothing here, and on
    # Opus it is on by default until told otherwise.
    ai_summary_effort: Effort = "low"
    # Answering is reasoning, not rewriting: the reader is asking something the
    # article does not state outright, and the failure we care about -- a
    # confident answer from memory rather than from the text -- is what a
    # weaker model does more often. ~$0.012/question, ~$7/month at 20/day.
    ai_answer_model: str = "claude-haiku-5-5"
    ai_answer_effort: Effort = "medium"
    # Thinking is billed as output; the facts are in front of the model.
    ai_judge_effort: Effort = "low"
    ai_distill_effort: Effort = "low"
    # Score a story only once it matches somebody's topic. About half match
    # nothing, so nobody could be shown them: on 2026-12-16 that was 429 of
    # 851 stories. False scores everything, as before 2026-12-25.
    judge_matched_only: bool = True
    # Spending stops here (USD per UTC day; 0 = no limit). Judging stops at its
    # share, so a busy news day cannot cost the day's briefs. See ai/spend.py.
    ai_daily_budget_usd: float = 3.0
    ai_judge_budget_share: float = 0.6
    # Which Claude model the gateway answers Gemini requests with, for the
    # cost table only. Empty = Google is really paid.
    gemini_billed_as: str = ""
    ai_batch_enabled: bool = True
    ai_interactive_priority_max: int = 50
    ai_fake: bool = False

    # --- quality knobs (swept by the harnesses, not guessed) -------------
    # Calibrated 2026-08-07 on the first live corpus: real cross-outlet
    # duplicates score title_j 0.17-0.50, entity_j 0.29-0.47; near-miss
    # different-event pairs (cos ~0.97 listicles) score title_j < 0.1.
    cluster_cos_min: float = 0.86
    cluster_title_min: float = 0.15
    cluster_entity_min: float = 0.20
    novelty_window_days: int = 30
    group_window_hours: int = 72
    match_vector_topk: int = 200

    # --- delivery -------------------------------------------------------
    dashboard_max_cards: int = 12
    cap_per_topic: int = 3
    cap_per_source: int = 3
    exploration_slots: int = 1
    breaking_alerts_per_day: int = 2
    # NOTE: there is deliberately no `dashboard_min_cards`. Invariant #10 --
    # never pad a short day -- is enforced by the absence of a floor.

    # --- global content block --------------------------------------------
    # A hard, corpus-wide gate: any story whose title, publisher description or
    # extracted entities hit one of these terms is dropped at match time and
    # again at notify time. This is NOT a topic `exclude` -- those are per
    # topic, and a topic added tomorrow would not inherit them. This one
    # applies to every topic, every feed and every channel, which is the point.
    #
    # Word-boundary matched on normalised text, so "israel" does not match
    # "israeli" -- variants are listed explicitly. Override wholesale in .env
    # with TT_BLOCK_TERMS='["..."]'; an empty list disables the gate.
    block_terms: list[str] = Field(default_factory=lambda: list(DEFAULT_BLOCK_TERMS))
    # Banned publishers. Gates collection at the sweep, matching, and posting.
    # Removing a domain here is not enough to bring a site back -- its seed
    # entry has to exist too. Override with TT_BLOCKED_SITES='["..."]'.
    blocked_sites: list[str] = Field(default_factory=lambda: list(DEFAULT_BLOCK_SITES))

    # --- slack delivery --------------------------------------------------
    # Bot token (xoxb-, scope chat:write) + the channel it posts into. Both
    # unset = the notify stage is inert and nothing is ever enqueued.
    slack_bot_token: SecretStr | None = None
    # A channel ID (C0..., G0... for older private channels), never "#name".
    # Names are what people change: on 2026-10-26 a rename turned every
    # hourly post into channel_not_found. Copy the ID from the channel's
    # "About" panel in Slack. See _slack_channels_are_ids.
    slack_channel: str | None = None
    # Which topics reach Slack. EMPTY MEANS EVERY TOPIC -- narrow it in .env
    # (TT_SLACK_TOPIC_IDS='[1,3,13]'), widen it by removing the var.
    slack_topic_ids: list[int] = Field(default_factory=list)
    # Calibrated 2026-08-20 against the live corpus: on the AI topics, >=0.5
    # yields ~50 stories/day, >=0.6 ~28/day (about one an hour), >=0.7 ~4/day.
    slack_match_floor: float = Field(default=0.6, ge=0.0, le=1.0)
    # Per-topic overrides, because one floor cannot serve topics with different
    # score distributions. Job listings score lower than news stories -- the
    # boilerplate board description gives the matcher little to work with -- so
    # 0.6 yields one qualifying listing every ten days, while the same floor on
    # AI models & labs already yields 27/day. Keyed by topic id.
    slack_topic_floors: dict[int, float] = Field(default_factory=dict)
    # A backlog is not news. Nothing older than this is ever announced.
    slack_max_age_hours: float = 24.0
    # Posting cadence. 0 posts a card the moment its story matches -- the
    # original behaviour. Above 0, a matched story's notify job is delayed to
    # the next interval boundary, so an interval's cards land together.
    #
    # Two reasons, and the second is the expensive one. It is quieter in the
    # channel, and it gives the summariser a BATCH to work on: an hour's
    # stories go to the model as one Message Batches submission at 50% off,
    # instead of N live calls at full price. Measured 2026-09-08 over 14 days:
    # 2.2 posts in an average active hour, so an hour is the shortest interval
    # that batches anything at all -- 45% of active hours carry exactly one.
    slack_post_interval_hours: float = 1.0
    # Summaries through the Message Batches API rather than one live call per
    # story. Asynchronous: the card posts on the hour, the summary threads
    # under it when the batch returns (minutes, not hours, at this size).
    # False restores the inline call, which is what the notify stage does when
    # it sees this off.
    # Which vendor writes the channel's prose -- summaries, the digest, the
    # weekly roundup, Q&A answers. "gemini" by operator decision 2026-09-23:
    # the research briefs read better than the Haiku summaries, both run the
    # same house style, so the difference is the model. Judging and distilling
    # stay on Claude either way; they return typed objects.
    ai_writer: Literal["anthropic", "gemini"] = "anthropic"
    # Parallel Gemini writes. There is no batch endpoint, so a quiet hour's
    # summaries go out concurrently instead.
    gemini_concurrency: int = 4
    # The model that WRITES, separate from the one that researches. Measured
    # 2026-09-23 on the same live article, same prompt:
    #
    #   gemini-3.6-flash       $0.00187/summary   $1.52/month at 27/day
    #   gemini-3.5-flash-lite  $0.00081/summary   $0.65/month
    #   haiku-4.5, batched     $0.00090/summary   $0.74/month  (what it replaces)
    #
    # Flash-Lite is cheaper than the Haiku batch it replaces AND reads the
    # same -- and 3.6-flash doubles in price on 2027-01-01, which Flash-Lite
    # does not. Research keeps `gemini_model`, where depth is worth paying for.
    gemini_write_model: str = "gemini-3.5-flash-lite"
    ai_summary_batch: bool = True
    # How the channel is written to.
    #
    #   "cards"  -- one message per story, summary threaded under it. Each
    #               story gets its own thread, which is what the Q&A listener
    #               answers in and where a source-count follow-up lands.
    #   "hourly" -- ONE message an hour carrying every story that hour matched,
    #               each with its link and its summary inline. Chosen by the
    #               operator 2026-09-08: 2.2 stories an hour was producing ~4.4
    #               messages an hour in cards mode, with each summary detached
    #               from the headline it belonged to.
    #
    # "hourly" costs the per-story thread, and with it the Q&A listener's only
    # place to answer and the follow-up's only place to land. That is the
    # trade, stated here so it is not rediscovered as a bug.
    #
    #   "editions"  a post at each of edition_hours, two a day: one scannable line
    #               per story in the channel, one thread reply per story with
    #               its full summary. Hourly posting was 14-42 posts a day,
    #               overnight included (operator decision 2026-11-17).
    slack_delivery_mode: Literal["cards", "hourly", "editions"] = "hourly"
    # Local hours (edition_timezone) of the editions. Two a day by operator
    # decision 2026-12-25 (the first and last of the working-hours schedule of
    # 2026-11-17): fewer posts, and bigger summary batches. The last is before the
    # 16:00 New York digest, so the digest recaps a finished day.
    edition_hours: list[int] = Field(default_factory=lambda: [8, 15])
    edition_timezone: str = "America/New_York"
    # Stories shown in the channel message; every story is in the thread.
    edition_channel_top: int = 8
    # When on, a story this widely covered and this important posts at once
    # rather than waiting for the next edition. Its summary is a live call at
    # full price. Off by operator decision 2026-12-25: nothing in real time.
    breaking_enabled: bool = False
    breaking_min_outlets: int = 4
    breaking_min_importance: float = 0.7
    # Ceiling on one report. A quiet hour posts what it has; a burst hour is
    # trimmed to the highest-scoring, because a Slack message has a block limit
    # and a reader has a scroll limit.
    hourly_max_stories: int = 25
    # How long after the interval boundary the report is assembled. Matching
    # for the stories that arrived at :59 has to finish first; at 17:00 on
    # 2026-09-08 it had not, and the hour reported three stories with nothing
    # under them. Clamped to half the interval so a short interval cannot
    # schedule its report into the next one.
    hourly_offset_s: float = 240.0

    # --- the daily brief (Gemini + Google Search grounding) ---------------
    # A second, separate surface: the crawled corpus says what the press
    # published, the brief says what people actually posted. Inert unless both
    # the key and the channel are set, the same rule the Slack card path uses
    # -- a key with no channel researches into the void.
    #
    # Read as GEMINI_API_KEY too, because that is the name Google's own
    # libraries and docs use and an operator will set that one by reflex.
    gemini_api_key: SecretStr | None = Field(default=None, validation_alias="GEMINI_API_KEY")
    # Where generateContent is sent. Point at the AI gateway's /gemini route
    # (TT_GEMINI_BASE_URL=http://127.0.0.1:8090/gemini) and GEMINI_API_KEY
    # becomes this project's gateway token. The request is unchanged either way.
    gemini_base_url: str = "https://generativelanguage.googleapis.com"
    # gemini-2.5-* returns 404 for new projects as of 2026-09-22; Google's own
    # error names these as the replacements.
    # The RESEARCH model. Priced 2026-09-23, per million tokens:
    #
    #   gemini-3.5-flash       $1.50 in / $9.00 out
    #   gemini-3.6-flash       $0.75 / $3.75, doubling to $1.50 / $7.50 on 2027-01-01
    #   gemini-3.5-flash-lite  $0.30 / $2.50
    #
    # So 3.5-flash is the DEARER of the two flashes today, by roughly $0.03 on
    # a long monthly brief. Grounding dominates either way -- $14 per 1,000
    # searches on every 3.x model, with 5,000 a month free and shared between
    # them -- and 3.6-flash answered 503 twice running, which is the reason
    # this is not simply the cheapest one.
    gemini_model: str = "gemini-3.5-flash"
    # Tried when the primary answers 503. Google's flash models go busy in
    # spikes -- two consecutive runs hit "This model is currently
    # experiencing high demand" -- and a brief that skips a day because of
    # one busy afternoon is a worse outcome than a brief from the smaller
    # model. Empty disables the fallback.
    gemini_fallback_model: str = "gemini-3.5-flash-lite"
    gemini_timeout_s: float = 180.0
    # Where briefs go. Deliberately NOT slack_channel: a research brief is a
    # different thing from the hourly report and should not compete with it.
    # An ID, like slack_channel; `/techtrend` is only accepted in this channel.
    slack_brief_channel: str | None = None
    # Local hour (digest_timezone) at which the day's briefs run.
    brief_hour: int = Field(default=8, ge=0, le=23)
    # "Today" as the brief's reader means it: injected into every research
    # prompt, and the line between an open program and an expired one.
    brief_timezone: str = "America/New_York"
    # When set, briefs are written to files in this directory instead of
    # being posted, and no topic is marked as run. For testing a prompt or a
    # renderer against real output without touching the channel.
    brief_dry_run_dir: str | None = None
    # How the day's briefs reach the channel.
    #
    #   "cards"    one card per topic, full report in its thread, every day.
    #   "changes"  ONE post with only what is new or changed since the reader
    #              was last told (deliver/brief_changes.py). Mondays also post
    #              each topic's card and full report.
    brief_mode: Literal["cards", "changes"] = "cards"
    # A hard ceiling on grounded searches per day. Grounding is billed per
    # search the model chooses to run -- and the model chooses, not us, so a
    # prompt that provokes ten searches costs ten. This is the stop on a bill
    # that would otherwise be shaped by the model's judgement.
    #
    # MEASURED 2026-09-23, not guessed: one prompt about DataAnnotation pay
    # ran EIGHT searches, because the model split it per company and per
    # subreddit. The first cap here was 25, which would have silently stopped
    # after three topics.
    #
    # 40 is five topics a day. If the 5,000/month free grounding allowance
    # applies to this project that is 1,200 searches against it and costs
    # nothing; if it does not, it is about $17/month at $14 per 1,000 -- which
    # fits the operator's 200 BRL budget with room, and is the number to check
    # against real billing after the first week.
    brief_max_per_day: int = 40
    # `/techtrend question` is the one entry point a person can fire by hand,
    # repeatedly, and each one costs 4 to 8 billed searches. The daily cap
    # above governs the scheduled run; this governs people.
    brief_questions_per_day: int = 10
    # Replies in a brief's thread, answered by Gemini without being mentioned.
    # Off by default: it needs the `message.groups` event subscription in the
    # Slack app, and a listener that answers unprompted should be a decision
    # rather than something that starts happening after a deploy.
    brief_discuss_enabled: bool = False
    # A thread is the cheapest place for a person to run up a bill -- chatting
    # costs them nothing and each answer is several billed searches.
    brief_replies_per_day: int = 30
    # How long the summarise job waits on its own batch before handing the
    # batch id to a follow-up job. Well inside `job_lease_minutes` (15) so the
    # lease cannot expire under a poll that is still running.
    # A SHORT in-job wait, because the queue is the better place to wait.
    # Measured on three consecutive ten-request batches: 2 minutes, 8 minutes,
    # 40 minutes. No in-job wait is both cheap and sufficient, so this covers
    # only the fast case and `ai_batch_max_polls` covers the rest.
    ai_batch_max_wait_s: float = 90.0
    # How many times a follow-up job re-checks a batch before giving up. At
    # ai_batch_poll_s * 6 per hop that is patience measured in hours, which
    # the 40-minute batch says is the right order.
    ai_batch_max_polls: int = 40
    ai_batch_poll_s: float = 10.0
    # Ceiling on one submission. The backlog this shipped with was 77 posts;
    # a cap keeps the first run from being unbounded.
    ai_summary_batch_max: int = 100
    # How far back the summarise stage will reach for a card that still has no
    # summary. Wider than one interval on purpose -- a batch that fails, or a
    # stage that was off, leaves work behind and this is what picks it up.
    #
    # NOT unbounded, for the reason the notify stage bounds its own age: a
    # stage switched back on must not thread a month of summaries into the
    # channel. The 78-post backlog this shipped with spanned 30 days; the
    # older 28 were done once by hand rather than by widening this.
    slack_summary_max_age_hours: float = 168.0
    # How many times a card may be sent to the summariser before it is left
    # alone. The model's own SKIP hatch fires on paywall stubs and nav menus
    # -- about a third of the first backlog -- and nothing about that is
    # retryable, so without a cap those stories would be re-submitted every
    # hour for a week and cost more than the batch discount saves.
    slack_summary_max_attempts: int = 2
    slack_timeout_s: float = 15.0
    # Post a plain-language summary as a threaded reply under each card.
    # Costs one Haiku call per story; set false to stop spending entirely.
    slack_summaries: bool = True
    # Extraction is imperfect. Below this, the "article" is usually a paywall
    # notice or a nav menu -- not worth an API call, and worse if summarised.
    slack_summary_min_chars: int = 600
    # --- daily digest ----------------------------------------------------
    # One roundup of the day's channel, posted at digest_hour local time.
    digest_enabled: bool = True
    digest_hour: int = Field(default=18, ge=0, le=23)
    # An IANA zone, not a UTC offset. Brazil dropped DST in 2019 so
    # America/Sao_Paulo is a flat UTC-3 today, but hardcoding -3 would break
    # silently if that ever changes -- and it has changed before.
    digest_timezone: str = "America/Sao_Paulo"
    # The digest reads the 24h ENDING at digest_hour, not the local calendar
    # day: a calendar day would drop everything posted after 18:00 into a gap
    # that no digest ever covers.
    digest_window_hours: float = 24.0
    # Ceiling on how many stories are handed to the model. Beyond this the
    # highest-scoring survive -- a digest of 200 headlines is not a digest.
    digest_max_stories: int = 60
    # Synthesis across the whole day, not a per-article rewrite: this is the
    # one call that has to decide what actually mattered. Once a day, so even a
    # larger model would cost well under a dollar a month -- which is an
    # argument the Opus ban settles anyway; Sonnet is the only step up left.
    # The weekly roundup and its forecast. Once a week, so even a larger model
    # is pennies -- but the forecast half is the reason to consider one.
    # Ceiling on how many stories are handed to the weekly model. A week is
    # roughly seven digests, so this is sized above digest_max_stories -- but
    # a roundup of 400 headlines is not a roundup either.
    weekly_max_stories: int = 150
    ai_weekly_model: str = "claude-haiku-5-5"
    ai_weekly_effort: Effort = "medium"
    ai_digest_model: str = "claude-haiku-5-5"
    ai_digest_effort: Effort = "medium"

    # Socket Mode app-level token (xapp-, scope connections:write). Without it
    # the Q&A listener will not start -- there is no public HTTPS endpoint on
    # this host for Slack's Events API to reach, so the outbound WebSocket is
    # the only way in.
    slack_app_token: SecretStr | None = None
    # A question can pull in the whole article; cap what we send.
    slack_qa_max_body_chars: int = 12000
    slack_qa_max_thread_msgs: int = 20

    # --- worker ---------------------------------------------------------
    worker_concurrency: int = 8
    worker_poll_idle_s: float = 0.5
    job_lease_minutes: int = 15
    # How often the worker enqueues its own maintenance job (reap stale locks,
    # purge done rows). Nothing else enqueues it -- see cli._sweep_maintenance.
    maintenance_interval_s: int = 300

    # --- auth -----------------------------------------------------------
    jwt_secret: SecretStr = SecretStr("dev-secret")
    access_token_ttl_s: int = 900
    refresh_token_ttl_s: int = 90 * 24 * 3600

    @field_validator("slack_channel", "slack_brief_channel")
    @classmethod
    def _slack_channels_are_ids(cls, v: str | None) -> str | None:
        """Refuse a channel NAME at boot rather than at the first post.

        A name keeps working until someone renames the channel, then every post
        dead-letters as channel_not_found and the channel just goes quiet --
        which is exactly what happened on 2026-10-26. An ID survives renames.
        """
        if v is None or not v.strip():
            return None
        v = v.strip()
        if not _CHANNEL_ID_RE.fullmatch(v):
            raise ValueError(
                f"{v!r} is not a Slack channel ID. Use the ID (e.g. C0BRFA7T2HZ) "
                "from the channel's About panel, not its #name."
            )
        return v

    @model_validator(mode="after")
    def _require_haiku_summaries_and_no_opus(self) -> Settings:
        """Two standing rules, enforced at boot in EVERY environment.

        The user's decision, 2026-09-07: summaries run on Haiku and nothing
        else, and no stage anywhere runs on Opus. Both were already true by
        default -- this is what stops an env var quietly undoing them at 3am,
        which is the whole reason settings are validated at startup.

        `check_production_invariants` was the wrong home: it returns early
        outside prod, and a local run that bills Opus tokens still bills them.

        Not a Literal on each field, because the model names change faster
        than this rule does -- the rule is about a family, not an id.
        """
        for field in AI_MODEL_FIELDS:
            model = str(getattr(self, field, "") or "")
            if "opus" in model.lower():
                raise ValueError(
                    f"{field}={model!r}: Opus is banned on this project. "
                    "Every stage runs on Haiku (see ai_summary_model)."
                )
        # The Haiku-only rule is about which ANTHROPIC model may summarise. It
        # was never a rule about vendors -- the operator switched the writer
        # to Gemini on 2026-09-23 -- so it applies when Claude is the writer
        # and says nothing when it is not. The Opus ban above is unconditional
        # and stays that way.
        if self.ai_writer == "anthropic" and "haiku" not in self.ai_summary_model.lower():
            raise ValueError(
                f"ai_summary_model={self.ai_summary_model!r}: summaries are Haiku only."
            )
        return self

    @property
    def sync_database_url(self) -> str:
        """Alembic runs synchronously; swap asyncpg for psycopg."""
        return self.database_url.replace("+asyncpg", "+psycopg")


def site_blocked(domain: str | None, blocked: list[str] | tuple[str, ...]) -> str | None:
    """The banned domain this site falls under, or None.

    Suffix-aware, so banning "bbc.co.uk" also bans "news.bbc.co.uk" -- a ban a
    subdomain walks around is not a ban. Returns the matched entry rather than
    a bool so the skip can say which rule fired.
    """
    if not domain:
        return None
    d = domain.strip().lower().removeprefix("www.")
    for b in blocked:
        bb = b.strip().lower().removeprefix("www.")
        if bb and (d == bb or d.endswith(f".{bb}")):
            return bb
    return None


@lru_cache
def settings() -> Settings:
    return Settings()


def check_production_invariants(s: Settings) -> None:
    """Fail closed. A misconfigured container never takes traffic."""
    if s.env != "prod":
        return
    if not s.respect_robots:
        raise RuntimeError("robots.txt cannot be disabled in production")
    if s.jwt_secret.get_secret_value() == "dev-secret":
        raise RuntimeError("refusing to boot prod with the dev JWT secret")
    if s.s3_endpoint is not None:
        raise RuntimeError("prod must use real S3, not a custom endpoint")
    if s.ai_fake:
        raise RuntimeError("refusing to boot prod with the fake AI client")
