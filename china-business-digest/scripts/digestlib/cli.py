import argparse
import json
import smtplib
from datetime import datetime, timedelta
from pathlib import Path

from . import __version__
from .collect import collect_sources
from .config import load_configuration
from .emailer import DeliveryError, DeliveryNotSent, SMTPConfig, send_email
from .errors import DigestError, StateError
from .http import Fetcher
from .state import State, exclusive_file_lock
from .summarize import create_digest
from .summarize_client import OpenAICompatibleClient
from .util import CHINA_TZ, atomic_write_text, utc_now


UNRESOLVED_NOTE = (
    "Delivery of the {date} digest is unresolved: it may or may not have reached you. "
    "If it arrived: send --date {date} --mark-sent; to resend: send --date {date} --force"
)


def collection_notes(result, sources, unresolved=()):
    names = {source.id: source.name for source in sources}
    # An undelivered earlier digest matters more than collection detail, so it leads.
    notes = [UNRESOLVED_NOTE.format(date=date) for date in list(unresolved)[:2]]
    if len(unresolved) > 2:
        notes.append(f"{len(unresolved) - 2} further digest deliveries are unresolved.")
    notes.extend(f"{names.get(source_id, source_id)}: {message}" for source_id, message in result.errors.items())
    if result.mode == "recent_unread":
        notes.append("No fresh items survived; showing previously unsent items from the seven-day fallback window.")
    elif result.mode == "learning_only":
        notes.append("No fresh or recent unread developments; this is an official-guidance learning brief, not a news update.")
    warnings = list(result.warnings)
    notes.extend(warnings[:4])
    if len(warnings) > 4:
        notes.append(f"{len(warnings) - 4} additional collection warnings were recorded locally.")
    return [" ".join(note.split())[:240] for note in notes]


def save_collection(build_dir, result):
    destination = build_dir / "latest_candidates.json"
    atomic_write_text(destination, json.dumps(result.to_dict(), ensure_ascii=False, indent=2) + "\n")
    return destination


def china_calendar_cutoff(now, days):
    if days < 1:
        raise ValueError("days must be positive")
    local = now.astimezone(CHINA_TZ) - timedelta(days=days - 1)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def collect(state, args, sources, keywords, build_dir):
    now = utc_now()
    fallback_cutoff = None
    if args.lookback_hours is not None:
        cutoff = now - timedelta(hours=args.lookback_hours)
    elif state.has_collection_run():
        cutoff = china_calendar_cutoff(now, 3)
        fallback_cutoff = china_calendar_cutoff(now, 7)
    else:
        cutoff = now - timedelta(hours=args.initial_lookback_hours)
    result = collect_sources(
        sources, keywords, state, Fetcher(state), cutoff, max_items=args.max_items, now=now,
        fallback_cutoff=fallback_cutoff,
    )
    if result.succeeded:
        state.mark_collection()
    path = save_collection(build_dir, result)
    return result, path


def save_preview(build_dir, run_date, digest, rendered):
    directory = build_dir / "digests"
    base = directory / run_date
    atomic_write_text(base.with_suffix(".json"), json.dumps(digest, ensure_ascii=False, indent=2) + "\n")
    atomic_write_text(base.with_suffix(".txt"), rendered.text)
    atomic_write_text(base.with_suffix(".html"), rendered.html)
    return base


def print_collection(result, candidate_path):
    print(f"Collected {len(result.items)} candidate(s) from {len(result.succeeded)} source(s).")
    for item in result.items:
        date = item.published_at.date().isoformat() if item.published_at else "no date"
        print(f"- [{item.source_id}] {date} {item.title}")
    for source_id, message in result.errors.items():
        print(f"WARNING {source_id}: {message}")
    for warning in result.warnings:
        print(f"WARNING detail: {warning}")
    print(f"Candidates: {candidate_path}")


def deliver_smtp(config, subject, text_body, html_body, state=None, run_date=None, keys=(), policy="release"):
    """Attempt delivery and record the outcome on the saved run.

    `policy` says what a definite refusal means for the saved run:
    - "release": this attempt was the only one that could have delivered (a new digest or a
      retry of a failed digest), so record it as failed and release its unused items;
    - "keep_sending": an earlier attempt may already have delivered it, so it stays unresolved;
    - "keep_sent": the digest was already delivered earlier, so it stays sent.
    """
    try:
        send_email(config, subject, text_body, html_body)
    except DeliveryNotSent as error:
        if policy == "release" and state is not None:
            try:
                state.fail_run(run_date, keys)
            except StateError as state_error:
                raise DigestError(
                    "SMTP delivery failed before the message was accepted "
                    f"({error.cause}), but the failure could not be recorded: {state_error}"
                ) from error
        if policy == "release":
            raise DigestError(
                "SMTP delivery failed before the message was accepted, so it was not sent "
                f"({error.cause}). Later runs are not blocked. Run 'send --date {run_date}' to "
                "retry the saved digest, or leave it: any items not already delivered elsewhere "
                "are available again for later digests."
            ) from error
        if policy == "keep_sending":
            raise DigestError(
                f"The resend was not accepted by the SMTP server ({error.cause}), but the earlier "
                f"delivery for {run_date} remains unresolved. Later runs are not blocked. Check the "
                f"mailbox, then run 'send --date {run_date} --mark-sent' if it arrived or "
                f"'send --date {run_date} --force' to resend deliberately."
            ) from error
        raise DigestError(
            f"The resend was not accepted by the SMTP server ({error.cause}); the digest for "
            f"{run_date} had already been delivered earlier. Later runs are not blocked. "
            f"Run 'send --date {run_date} --force' to retry the saved digest."
        ) from error
    except (DeliveryError, smtplib.SMTPException, OSError) as error:
        cause = error.cause if isinstance(error, DeliveryError) else f"{type(error).__name__}: {error}"
        cause = " ".join(str(cause).split())[:240]
        if policy == "keep_sent":
            raise DigestError(
                f"The resend outcome is uncertain ({cause}); the digest for {run_date} had already "
                "been delivered earlier, so no automatic resend will happen."
            ) from error
        if policy == "keep_sending":
            raise DigestError(
                f"SMTP delivery outcome is uncertain ({cause}). The earlier delivery for {run_date} "
                "remains unresolved and later runs are not blocked. "
                f"Check the mailbox, then run 'send --date {run_date} --mark-sent' if it arrived "
                f"or 'send --date {run_date} --force' to resend deliberately."
            ) from error
        raise DigestError(
            f"SMTP delivery outcome is uncertain ({cause}). "
            f"The digest for {run_date} is saved and later runs are not blocked. "
            f"Check the mailbox, then run 'send --date {run_date} --mark-sent' if it arrived "
            f"or 'send --date {run_date} --force' to resend deliberately."
        ) from error


def deliver_saved(state, existing, run_date, message):
    """Deliver a digest generated earlier, without collecting or calling the model again."""
    keys = json.loads(existing["candidate_keys_json"])
    prior = existing["status"]
    # Resolve configuration before reserving state so a bad environment changes nothing.
    config = SMTPConfig.from_environment()
    if prior == "failed":
        state.reserve_retry(run_date, keys)
        policy = "release"
    elif prior == "sent":
        state.mark_items_processed(keys)
        policy = "keep_sent"
    else:
        # An interrupted or uncertain attempt may already have reached the mailbox.
        state.mark_items_processed(keys)
        policy = "keep_sending"
    deliver_smtp(
        config, existing["subject"], existing["text_body"], existing["html_body"],
        state=state, run_date=run_date, keys=keys, policy=policy,
    )
    state.mark_sent(run_date)
    print(message)


def run_command(args, root):
    build_dir = root / "build"
    sources, keywords = load_configuration(root / "data" / "sources.json")
    run_date = args.date or datetime.now().astimezone().date().isoformat()
    if args.date:
        try:
            run_date = datetime.strptime(args.date, "%Y-%m-%d").date().isoformat()
        except ValueError as error:
            raise DigestError("--date must use YYYY-MM-DD") from error
    with exclusive_file_lock(build_dir / "digest.lock"):
        with State(build_dir / "state.sqlite3") as state:
            if args.command == "send":
                existing = state.get_run(run_date)
                if args.mark_sent:
                    if not existing:
                        raise DigestError(
                            f"No saved delivery exists for {run_date}; --mark-sent only resolves an existing saved digest."
                        )
                    if existing["status"] == "sent":
                        print(f"The digest for {run_date} was already sent; nothing to mark.")
                        return
                    state.mark_items_processed(json.loads(existing["candidate_keys_json"]))
                    state.mark_sent(run_date)
                    print("The saved digest was marked as delivered without resending.")
                    return
                if args.force:
                    if not existing:
                        raise DigestError(
                            f"No saved delivery exists for {run_date}; --force only resolves an existing saved digest."
                        )
                    deliver_saved(state, existing, run_date, "The saved digest was deliberately resent.")
                    return
                if existing:
                    if existing["status"] == "sent":
                        print(f"A digest was already sent for {run_date}; no duplicate was sent.")
                        return
                    if existing["status"] == "failed":
                        # The server never accepted it, so retrying cannot duplicate anything.
                        print(f"The saved digest for {run_date} was not delivered earlier; retrying it without collecting again.")
                        deliver_saved(state, existing, run_date, "The saved digest was delivered on retry.")
                        return
                    raise DigestError(
                        f"An uncertain delivery exists for {run_date}. "
                        "Check the mailbox and saved preview, then use send --force to resend, "
                        "or send --mark-sent if the message arrived."
                    )

            # An uncertain earlier delivery is disclosed rather than allowed to stop later days.
            unresolved = sorted(
                row["run_date"] for row in state.get_pending_runs() if row["run_date"] != run_date
            )
            if unresolved and args.command != "collect":
                print(f"WARNING: unresolved deliveries for {', '.join(unresolved)}; they do not block this run.")

            result, candidate_path = collect(state, args, sources, keywords, build_dir)
            if args.command != "collect" and not result.items:
                learning_item = state.get_unused_official_item()
                if learning_item:
                    result.items = [learning_item]
                    result.mode = "learning_only"
                    candidate_path = save_collection(build_dir, result)
            print_collection(result, candidate_path)
            if not result.succeeded and not result.items:
                raise DigestError("All configured sources failed; no digest was generated or sent")
            if args.command == "collect":
                return
            if not result.items:
                raise DigestError(
                    "No fresh, recent unread, or unused official learning material is available; "
                    "an empty digest was not generated or sent"
                )

            notes = collection_notes(result, sources, unresolved)
            client = OpenAICompatibleClient(state)
            digest, rendered = create_digest(
                result.items, run_date, notes, client,
                learning_only=result.mode == "learning_only",
                recent_unread=result.mode == "recent_unread",
            )
            base = save_preview(build_dir, run_date, digest, rendered)
            print(f"Preview: {base.with_suffix('.txt')}")
            print(f"HTML: {base.with_suffix('.html')}")
            print(f"English body length: {rendered.word_count} words (limit 600; Chinese translation excluded).")
            if args.command == "preview":
                return

            config = SMTPConfig.from_environment()
            candidate_keys = [item.key for item in result.items]
            state.record_pending(
                run_date, rendered.subject, digest, rendered.text, rendered.html, candidate_keys,
            )
            deliver_smtp(
                config, rendered.subject, rendered.text, rendered.html,
                state=state, run_date=run_date, keys=candidate_keys,
            )
            state.mark_sent(run_date)
            print("SMTP accepted the digest; the daily run was recorded.")


def build_parser():
    parser = argparse.ArgumentParser(description="Collect, summarise, preview, and email a China business digest.")
    parser.add_argument("--version", action="version", version=__version__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("collect", "preview", "send"):
        subparser = subparsers.add_parser(command)
        subparser.add_argument("--date", help="Run date in YYYY-MM-DD (for preview/testing)")
        subparser.add_argument("--lookback-hours", type=int, default=None)
        subparser.add_argument("--initial-lookback-hours", type=int, default=168)
        subparser.add_argument("--max-items", type=int, default=12)
        if command == "send":
            resolution = subparser.add_mutually_exclusive_group()
            resolution.add_argument("--force", action="store_true", help="Resend the saved digest for this date")
            resolution.add_argument(
                "--mark-sent", action="store_true",
                help="Record the saved digest as delivered without resending, after verifying the mailbox",
            )
    return parser


def main(argv=None, root=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.lookback_hours is not None and not 1 <= args.lookback_hours <= 24 * 31:
        parser.error("--lookback-hours must be between 1 hour and 31 days")
    if not 1 <= args.initial_lookback_hours <= 24 * 31:
        parser.error("--initial-lookback-hours must be between 1 hour and 31 days")
    if not 1 <= args.max_items <= 20:
        parser.error("--max-items must be between 1 and 20")
    root = Path(root) if root else Path(__file__).resolve().parent.parent.parent
    try:
        run_command(args, root)
    except DigestError as error:
        parser.exit(1, f"error: {error}\n")
