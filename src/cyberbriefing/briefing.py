#!/usr/bin/env python3
"""Cyber Briefing Tool — Daily cybersecurity intelligence briefing.

Usage:
    uv run cyberbriefing                        # Full run: gather, score, deliver to Bear
    uv run cyberbriefing --dry-run              # Full run but print to stdout instead
    uv run cyberbriefing --gather-only          # Just gather and show item count
    uv run cyberbriefing --stats                # Show database statistics
    uv run cyberbriefing --clear-source <name>  # Reset seen-state for one source
"""

import argparse
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from cyberbriefing import config_loader

# NB: the .env load happens inside main() (via config_loader.load_env_with_timeout),
# NOT at import time. The secrets .env is a 1Password FIFO that blocks open() until
# 1Password attaches; loading it at import once hung this process — and the test
# suite — for an hour. Deferring it to main() keeps imports side-effect-free and
# lets the bounded loader + logging do their job. See CLAUDE.md (2 Jul 2026).
from cyberbriefing.collectors import rss, cisa_kev, nvd, hackerone, github_advisories
from cyberbriefing.collectors import enisa_scraper, ico_scraper, tldr_scraper, cloudseclist_scraper, aikido_scraper, twis_scraper, anthropic_red_scraper, owasp_news_scraper
from cyberbriefing.db.state import (
    get_connection,
    filter_unseen,
    mark_seen_batch,
    should_check_scraper,
    update_scraper_run,
    get_stats,
    clear_source,
    prune_old_unseen,
    was_delivered_today,
    mark_delivered_today,
)
from cyberbriefing.prioritiser.scorer import score_items
from cyberbriefing.prioritiser.clusterer import cluster_items
from cyberbriefing.delivery.formatter import DEFAULT_MAX_VULN_ITEMS, format_briefing
from cyberbriefing.delivery.bear import deliver_to_stdout
from cyberbriefing.delivery.dispatch import deliver
from cyberbriefing.spacing import spaced


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def load_config() -> dict:
    return config_loader.load_config()


# ---------------------------------------------------------------------------
# Scraper registry
# Each entry: (config_key, module, default_interval_hours)
# config_key matches the key under sources.scrapers in config.yaml.
# ---------------------------------------------------------------------------

_SCRAPER_REGISTRY = [
    ("enisa",                  enisa_scraper,        24),
    ("ico",                    ico_scraper,          168),
    ("tldr_infosec",           tldr_scraper,          23),
    ("cloudseclist",           cloudseclist_scraper,  24),
    ("aikido",                 aikido_scraper,        23),
    ("this_week_in_security",  twis_scraper,         168),
    ("anthropic_red",          anthropic_red_scraper, 24),
    ("owasp_news",             owasp_news_scraper,    24),
]


def _run_scraper(db_conn, scrapers_config: dict, name: str, module, default_interval: int,
                 record_run: bool = True) -> list[dict]:
    """Gate a scraper on its enabled flag and interval, then collect.

    No scraper filters by date: each returns its source's current list, so a
    run that is due and comes back empty means the fetch failed or the site's
    markup changed, never a quiet day. That gets a warning here, for every
    scraper, and the run is not stamped, so the next fire retries rather than
    waiting out the whole interval (a week, for the 168h scrapers). Some
    modules also log their own warning naming the likely cause.

    ``record_run=False`` (a dry run) still honours the interval but never
    stamps it, so a preview cannot make the next real run skip a scraper.
    """
    conf = scrapers_config.get(name, {})
    if not conf.get("enabled", True):
        return []
    interval = conf.get("check_interval_hours", default_interval)
    if not should_check_scraper(db_conn, name, interval):
        return []
    items = module.collect(conf)
    if not items:
        logging.getLogger("cyberbriefing").warning(
            "Scraper %s returned 0 items: fetch failed or the page markup has "
            "changed; not recording the run, so the next fire retries",
            name,
        )
        return []
    if record_run:
        update_scraper_run(db_conn, name)
    return items


def gather_all(config: dict, db_conn, record_runs: bool = True) -> tuple[list[dict], int]:
    """Run all collectors and return (unseen items, total items collected).

    The total-collected count is the failure signal for run_pipeline: a healthy
    run gathers hundreds of items, so total == 0 means every source returned
    nothing — virtually always a network-layer block, not a genuine quiet day.
    """
    all_items = []

    # --- Tier 1: Structured APIs ---

    if config.get("sources", {}).get("cisa_kev", {}).get("enabled", True):
        all_items.extend(cisa_kev.collect())

    if config.get("sources", {}).get("nvd", {}).get("enabled", True):
        all_items.extend(nvd.collect(config.get("nvd", {})))

    if config.get("sources", {}).get("hackerone", {}).get("enabled", True):
        all_items.extend(hackerone.collect())

    if config.get("sources", {}).get("github_advisories", {}).get("enabled", True):
        all_items.extend(github_advisories.collect())

    # --- Tier 2: RSS Feeds (fetched in parallel) ---

    rss_feeds = config.get("sources", {}).get("rss_feeds", {})
    rss_logger = logging.getLogger("cyberbriefing")

    def _fetch_feed(feed_name_and_config):
        feed_name, feed_config = feed_name_and_config
        try:
            return rss.collect(feed_config)
        except Exception as e:
            rss_logger.warning("RSS feed %s failed: %s", feed_name, e)
            return []

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {
            executor.submit(_fetch_feed, item): item[0]
            for item in rss_feeds.items()
        }
        for future in as_completed(futures):
            all_items.extend(future.result())

    # --- Tier 3: Scrapers (interval-gated) ---

    scrapers = config.get("sources", {}).get("scrapers", {})
    for name, module, default_interval in _SCRAPER_REGISTRY:
        try:
            all_items.extend(_run_scraper(db_conn, scrapers, name, module, default_interval,
                                          record_run=record_runs))
        except Exception as e:
            logging.getLogger("cyberbriefing").warning("Scraper %s failed: %s", name, e)

    # --- Filter to unseen items only ---

    new_items = filter_unseen(db_conn, all_items)

    logger = logging.getLogger("cyberbriefing")
    logger.info(
        "Gathered %d total items, %d new (unseen)",
        len(all_items),
        len(new_items),
    )

    return new_items, len(all_items)


def _secrets_blocked(env_ready: bool, dry_run: bool, gather_only: bool) -> bool:
    """Whether a run must abort because the .env load timed out.

    A real delivery run needs secrets (ANTHROPIC_API_KEY, and SLACK_BOT_TOKEN
    when delivering to Slack), so a timed-out load (locked 1Password) means we
    can't produce a briefing — fail fast rather than gather for nothing. A
    dry-run is a preview (the scorer just reports the missing key to stdout and
    no marker/state is written) and gather-only needs no secrets, so neither is
    blocked.
    """
    return not env_ready and not dry_run and not gather_only


def _partition_for_mark_seen(
    new_items: list[dict],
    scored_ids: set,
    unscored_ids: set,
) -> tuple[list[dict], list[dict]]:
    """Split gathered items into (mark seen + included, mark seen + excluded).

    Items in neither list are deliberately left unseen. An item Claude scored
    but left out of the briefing is genuinely excluded and must never come back;
    an item whose *scoring call failed* was never judged at all, so marking it
    seen silently destroys the story. Before this split, one surviving chunk was
    enough for the run to count as a success and mark everything seen — on
    3 Aug 2026 that lost 103 of 123 items, which is why unscored items now stay
    unseen for the next launchd fire to retry.
    """
    included, excluded = [], []
    for item in new_items:
        item_id = item.get("id")
        if item_id in scored_ids:
            included.append(item)
        elif item_id not in unscored_ids:
            excluded.append(item)
    return included, excluded


def run_pipeline(
    config: dict,
    dry_run: bool = False,
    gather_only: bool = False,
    env_ready: bool = True,
) -> bool:
    """Execute the full gather -> prioritise -> deliver pipeline.

    Returns True if the pipeline completed successfully.
    """
    logger = logging.getLogger("cyberbriefing")

    db_conn = get_connection()

    # Idempotency: the launchd fallback fires the same script, so exit cleanly
    # if an earlier fire already delivered today. Skipped for dry-run and
    # gather-only so manual re-runs aren't blocked. This needs only the local
    # DB, so it runs before the secrets gate: otherwise a fallback fire that
    # meets a locked 1Password after a successful delivery writes a FAILURE
    # marker over a good day.
    if not dry_run and not gather_only and was_delivered_today(db_conn):
        logger.info("Briefing already delivered today — skipping.")
        return True

    # Fail fast if secrets never loaded (1Password FIFO not fed). Do this before
    # touching the network so a locked morning frees the launchd slot for the
    # fallback fire, and writes an *accurate* marker rather than the
    # misleading "scoring failed / API overloaded" one that would follow.
    if _secrets_blocked(env_ready, dry_run, gather_only):
        logger.error("Secrets unavailable (1Password FIFO not fed) — aborting before gather.")
        _write_failure_marker(kind="secrets_unavailable")
        return False

    # --- Periodic DB maintenance (auto-prunes items >180 days old that were
    #     never included in a briefing; runs at most once a month) ---
    # Not on a dry run: it deletes rows and stamps _db_prune, and a dry run
    # makes no state changes.
    if not dry_run:
        _maybe_prune(db_conn)

    # --- Stage 1: Gather ---
    logger.info("=" * 50)
    logger.info("Stage 1: Gathering from all sources")
    logger.info("=" * 50)

    new_items, total_gathered = gather_all(config, db_conn, record_runs=not dry_run)

    if gather_only:
        logger.info("Gather-only mode: %d new items found", len(new_items))
        for item in new_items[:20]:
            print(f"  [{item['source']}] {item['title']}")
        if len(new_items) > 20:
            print(f"  ... and {len(new_items) - 20} more")
        mark_seen_batch(db_conn, new_items, included=False)
        return True

    # All-sources-failed alarm: every source returned zero items. A healthy
    # run gathers hundreds, so this is the network-blocked-at-OS-layer signal
    # — not a genuine quiet day. Write a visible failure marker and exit
    # non-zero so launchd records the failure.
    if total_gathered == 0:
        logger.error("All sources returned zero items — treating as failure.")
        if not dry_run:
            _write_failure_marker()
        return False

    if not new_items:
        logger.info("No new items to brief on today.")
        if dry_run:
            print("\nNo new items found across any sources.")
        return True

    # --- Stage 2: Prioritise ---
    scoring_config = config.get("scoring", {})
    max_score_input = scoring_config.get("max_score_input", 150)

    items_to_score = sorted(
        new_items,
        key=lambda x: x.get("published") or "",
        reverse=True,
    )[:max_score_input]

    logger.info("=" * 50)
    logger.info(
        "Stage 2: Scoring %d items with Claude (capped from %d new)",
        len(items_to_score),
        len(new_items),
    )
    logger.info("=" * 50)

    scored_result = score_items(items_to_score, scoring_config)

    scored_items = scored_result.get("items", [])
    scoring_failed = scored_result.get("scoring_failed", False)

    # Total scoring failure: every chunk failed end-to-end, which is distinct
    # from "Claude scored items but none above threshold". Do NOT mark items seen,
    # so the next fire retries the same items rather than seeing only the
    # trickle that arrived since. Past 07:00 a fire may be the day's last
    # scheduled one, so also send an error note via the delivery method so the
    # user gets visibility instead of silence.
    if scoring_failed:
        reason = scored_result.get("failure_reason", "unknown")
        logger.error("Scoring failed: %s — NOT marking items seen so next fire can retry.", reason)
        if not dry_run:
            _write_failure_marker(kind="scoring_failed", detail=reason)
            if datetime.now().hour >= 7:
                delivery_cfg = config.get("delivery", {})
                logger.error("Past 07:00: escalating scoring failure via %s.",
                             delivery_cfg.get("method", "bear"))
                _deliver_scoring_failure(delivery_cfg, reason, len(new_items))
                # Deliberately NOT mark_delivered_today: no briefing went out,
                # and the note may not have either. On 21 Oct 2026 marking it
                # made a manual re-fire skip after the network came back.
        return False

    if not scored_items:
        logger.warning("Scoring returned no items above threshold")
        if not dry_run:
            mark_seen_batch(db_conn, new_items, included=False)
        return True

    clustered = cluster_items(scored_items, new_items)

    # --- Stage 3: Deliver ---
    logger.info("=" * 50)
    logger.info("Stage 3: Formatting and delivering %d items", len(clustered))
    logger.info("=" * 50)

    briefing_date = datetime.now().strftime("%Y-%m-%d")
    title, body, tags = format_briefing(
        clustered,
        new_items,
        briefing_date,
        max_vuln_items=scoring_config.get(
            "max_vuln_items", DEFAULT_MAX_VULN_ITEMS
        ),
    )

    if dry_run:
        success = deliver_to_stdout(title, body, tags)
    else:
        success = deliver(config.get("delivery", {}), title, body, tags)

    if not dry_run:
        included, excluded = _partition_for_mark_seen(
            new_items,
            scored_ids={item.get("id") for item in scored_items},
            unscored_ids=set(scored_result.get("unscored_ids", [])),
        )
        mark_seen_batch(db_conn, included, included=True)
        mark_seen_batch(db_conn, excluded, included=False)

    if success:
        logger.info("Briefing delivered successfully: %s", title)
        if not dry_run:
            mark_delivered_today(db_conn)
    else:
        logger.error("Briefing delivery failed")

    return success


_FAILURE_BODIES = {
    "all_sources_zero": (
        "Every source returned zero items. A healthy run gathers hundreds, "
        "so this is almost always a network-layer block, not a quiet day.\n\n"
        "Check first:\n"
        "- `/tmp/cyberbriefing.err` for the actual collector errors\n"
        "- Whether a Network Extension (TripMode, Little Snitch, VPN) "
        "is dropping flows from the uv-managed python interpreter\n"
        "- `log show --predicate 'process CONTAINS \"TripMode\"' "
        "--start <fire time> --info` for sandbox / quarantine-resolver errors\n"
    ),
    "scoring_failed": (
        "Every chunk sent to Claude for scoring failed end-to-end. The reported "
        "reason below is the last error raised. Items were *not* marked as "
        "seen, so the next fire, scheduled or manual, retries the same items.\n\n"
        "Check first:\n"
        "- `/tmp/cyberbriefing.err` for the exact error per chunk\n"
        "- A connection or name-resolution error points at the local network; "
        "an HTTP status (429, 529, 5xx) points at the Anthropic API\n"
        "- Re-fire once resolved: `launchctl kickstart -k "
        "gui/$(id -u)/com.cyberbriefing.daily`\n"
    ),
    "secrets_unavailable": (
        "The `.env` secrets never loaded: the 1Password local-env FIFO was not "
        "fed within the timeout, so `open()` had no writer. This is virtually "
        "always **1Password locked (or the authorisation prompt unseen)** at "
        "fire time — the exact 2 Jul 2026 failure mode.\n\n"
        "The run aborted before gathering rather than hanging, so the fallback "
        "fire (and the next wake) will retry automatically once 1Password is "
        "unlocked.\n\n"
        "Check first:\n"
        "- Is 1Password unlocked? Unlock it, then `launchctl kickstart -k "
        "gui/$(id -u)/com.cyberbriefing.daily` to re-fire immediately\n"
        "- `/tmp/cyberbriefing.log` for the `Timed out … loading secrets` lines\n"
    ),
}


def _write_failure_marker(kind: str = "all_sources_zero", detail: str = "") -> None:
    """Write a visible FAILURE-<date>.md when a fire goes sideways.

    Lives alongside the normal briefing backups in ~/cyberbriefing-output/, so
    a missing morning is loudly diagnosable rather than silently absent.
    """
    logger = logging.getLogger("cyberbriefing")
    body = _FAILURE_BODIES.get(kind, _FAILURE_BODIES["all_sources_zero"])
    try:
        output_dir = Path(os.path.expanduser("~/cyberbriefing-output"))
        output_dir.mkdir(parents=True, exist_ok=True)
        date = datetime.now().strftime("%Y-%m-%d")
        path = output_dir / f"FAILURE-{date}.md"
        contents = f"# Cyber Briefing FAILURE — {date}\n\n{body}"
        if detail:
            contents += f"\n**Reported reason:** {detail}\n"
        path.write_text(contents, encoding="utf-8")
        logger.error("Wrote failure marker: %s", path)
    except OSError as e:
        logger.error("Failed to write failure marker: %s", e)


def _deliver_scoring_failure(delivery_cfg: dict, reason: str, new_item_count: int) -> bool:
    """Send a short error note via the configured method when a fire past
    07:00 still couldn't score. Gives the user visibility
    instead of silence. Returns whether the note (or its markdown backup) was
    preserved.
    """
    logger = logging.getLogger("cyberbriefing")
    date = datetime.now().strftime("%Y-%m-%d")
    title = f"Cyber Briefing — {date} — SCORING FAILED"
    body = (
        f"# Cyber Briefing — {date}\n\n"
        f"> **Scoring failed today.** {new_item_count} new items were gathered "
        f"but Claude scoring could not complete.\n\n"
        f"**Reason:** {reason or 'unknown'}\n\n"
        "The full markdown backup of today's gathered items is not produced "
        "in this state — only scored items are formatted. Check "
        "`/tmp/cyberbriefing.err` for per-chunk errors, and the "
        "`FAILURE-{date}.md` file in `~/cyberbriefing-output/` for diagnosis hints.\n\n"
        "*Items were left unseen, so a re-fire retries them: "
        "`launchctl kickstart -k gui/$(id -u)/com.cyberbriefing.daily`.*\n"
    ).replace("{date}", date)
    try:
        return deliver(delivery_cfg, title, body,
                       ["security/briefing/daily", "security/briefing/failure"])
    except Exception as e:
        logger.error("Failed to deliver scoring-failure note: %s", e)
        return False


def _maybe_prune(db_conn) -> None:
    """Auto-prune old unseen items at most once per month."""
    logger = logging.getLogger("cyberbriefing")
    # Re-use the scraper_runs table to track when we last pruned
    if not should_check_scraper(db_conn, "_db_prune", interval_hours=24 * 30):
        return
    removed = prune_old_unseen(db_conn, days=180)
    if removed:
        logger.info("DB maintenance: pruned %d old unseen items", removed)
    update_scraper_run(db_conn, "_db_prune")


def show_stats() -> None:
    """Print database statistics."""
    db_conn = get_connection()
    stats = get_stats(db_conn)
    print(f"\nCyber Briefing Database Statistics")
    print(f"{'=' * 40}")
    print(f"Total items seen:     {stats['total_items_seen']}")
    print(f"Items in briefings:   {stats['total_included']}")
    print(f"\nBy source:")
    for source, count in stats["by_source"].items():
        print(f"  {source:25s} {count:5d}")


# ---------------------------------------------------------------------------
# Coloured help formatter
# ---------------------------------------------------------------------------

class _ColouredHelp(argparse.HelpFormatter):
    """argparse formatter with ANSI colour and consistent two-column alignment.

    argparse calculates column widths from raw string lengths, which breaks when
    ANSI escape codes are present (they are invisible but counted as characters).
    We sidestep this by: (a) setting a fixed help_position so alignment is never
    computed from coloured strings, and (b) building each action line manually
    so the flag and help text are always in the right columns.
    """

    BOLD   = "\033[1m"
    CYAN   = "\033[36m"
    YELLOW = "\033[33m"
    GREEN  = "\033[32m"
    DIM    = "\033[2m"
    RESET  = "\033[0m"

    # Fixed indent for the help column — wide enough for --clear-source SOURCE
    HELP_COL = 28

    def __init__(self, prog):
        super().__init__(prog, max_help_position=self.HELP_COL, width=100)

    def start_section(self, heading):
        heading = f"{self.YELLOW}{self.BOLD}{heading}{self.RESET}" if heading else heading
        super().start_section(heading)

    def _format_action_invocation(self, action):
        """Return the plain (uncoloured) flag text — used for width calculation."""
        return super()._format_action_invocation(action)

    def _format_action(self, action):
        """Render one action line with consistent column alignment."""
        # Plain flag text (no colour) so len() is accurate for padding
        flag_plain = self._format_action_invocation(action)
        flag_coloured = f"{self.CYAN}{self.BOLD}{flag_plain}{self.RESET}"

        help_text = self._expand_help(action) if action.help else ""
        help_coloured = f"{self.DIM}{help_text}{self.RESET}" if help_text else ""

        indent = "  "  # two-space left margin
        gap = max(1, self.HELP_COL - len(flag_plain) - len(indent))

        if help_coloured:
            line = f"{indent}{flag_coloured}{' ' * gap}{help_coloured}"
        else:
            line = f"{indent}{flag_coloured}"

        return line + "\n"

    def _format_usage(self, usage, actions, groups, prefix):
        result = super()._format_usage(usage, actions, groups, prefix)
        return result.replace("usage:", f"{self.BOLD}usage:{self.RESET}")


@spaced
def main():
    parser = argparse.ArgumentParser(
        description=(
            "\033[1m\033[32mCyber Briefing Tool\033[0m"
            " — daily cybersecurity intelligence, scored and delivered to Bear"
        ),
        formatter_class=_ColouredHelp,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Full pipeline but print to stdout instead of Bear — no state changes",
    )
    parser.add_argument(
        "--gather-only",
        action="store_true",
        help="Collect from all sources, show counts, mark seen — no scoring or delivery",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Show database statistics by source",
    )
    parser.add_argument(
        "--clear-source",
        metavar="SOURCE",
        help="Reset seen-state for one source (e.g. tldrsec) so it re-gathers next run",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable debug logging",
    )

    args = parser.parse_args()
    setup_logging(args.verbose)

    # Whole-process backstop: no single fire may hang past this, whatever the
    # cause (wedged HTTP, stuck scraper, a future regression). Armed before any
    # work; cancelled on the clean-exit path below.
    watchdog = config_loader.arm_runtime_watchdog(max_seconds=900)

    if args.stats:
        show_stats()
        return

    if args.clear_source:
        db_conn = get_connection()
        removed = clear_source(db_conn, args.clear_source)
        print(f"Cleared {removed} seen items for source '{args.clear_source}'")
        return

    # Load secrets with a hard timeout — the .env is a 1Password FIFO that can
    # block open() forever when 1Password is locked. A timeout (env_ready=False)
    # makes run_pipeline fail fast with an accurate marker instead of hanging.
    env_ready = config_loader.load_env_with_timeout(Path(__file__).parents[2] / ".env")

    config = load_config()
    success = run_pipeline(
        config,
        dry_run=args.dry_run,
        gather_only=args.gather_only,
        env_ready=env_ready,
    )

    watchdog.cancel()
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
