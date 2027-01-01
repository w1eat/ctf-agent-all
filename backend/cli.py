"""Click CLI entry point."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import click
from rich.console import Console

from backend.challenge_filter import normalize_challenge_types
from backend.config import Settings
from backend.models import DEFAULT_MODELS
from backend.tracing import _safe_run_id, observe_exit_signals, prune_run_logs, run_text_log

console = Console()


class _NoHttpxInfoFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not (
            record.levelno < logging.WARNING
            and record.name.startswith(("httpx", "httpcore"))
        )


def _setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)-8s %(message)s", datefmt="%X"))
    if not verbose:
        handler.addFilter(_NoHttpxInfoFilter())
    logging.basicConfig(level=level, handlers=[handler], force=True)
    for noisy in ("httpx", "httpcore", "botocore", "urllib3", "aiodocker", "openai._base_client"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


@click.command()
@click.option("--platform", default=None, type=click.Choice(["auto", "ctfd", "local"]), help="Platform backend (default: auto)")
@click.option("--platform-url", default=None, help="Platform URL (used by auto mode)")
@click.option("--browser-profile", default=None, help="Persistent Playwright browser profile directory")
@click.option("--ctfd-url", default=None, help="CTFd URL (overrides .env)")
@click.option("--ctfd-token", default=None, help="CTFd API token (overrides .env)")
@click.option("--image", default=None, help="Docker sandbox image name (overrides .env)")
@click.option("--models", multiple=True, help="Model specs (default: all configured)")
@click.option(
    "--hypothesis",
    "initial_hypotheses",
    multiple=True,
    help="Initial orthogonal attack hypothesis per solver instance (repeat per model).",
)
@click.option("--challenge", default=None, help="Solve a single challenge directory")
@click.option("--challenges-dir", default="challenges", help="Directory for challenge files")
@click.option(
    "--solver-mcp-config",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="JSON config enabling IDA, JADX, Kali, REA, and Android runtime MCP tools for every Solver.",
)
@click.option(
    "--challenge-type",
    "challenge_types",
    multiple=True,
    help="Prefer selected challenge categories, e.g. pwn; repeat or comma-separate values.",
)
@click.option("--no-submit", is_flag=True, help="Disable project submission tools")
@click.option("--submit", is_flag=True, help="Allow flag submission (disabled by default)")
@click.option("--login/--no-login", default=None, help="Open headed browser and wait for one manual platform login (overrides .env)")
@click.option("--coordinator-model", default=None, help="Model for coordinator (default: claude-opus-4-6)")
@click.option("--writeup-model", default=None, help="Override the model used for Chinese writeups")
@click.option("--coordinator", default="claude", type=click.Choice(["ctco", "claude", "codex"]), help="Coordinator backend")
@click.option(
    "--coordinator-full-access/--no-coordinator-full-access",
    default=None,
    help="Give the Coordinator unrestricted native agent tools and host execution access (overrides .env).",
)
@click.option(
    "--max-challenges",
    default=None,
    type=click.IntRange(min=1),
    help="Max challenges solved concurrently (overrides .env)",
)
@click.option(
    "--max-preparations",
    default=None,
    type=click.IntRange(min=1),
    help="Max challenge packages prepared concurrently (default: 4)",
)
@click.option("--msg-port", default=0, type=int, help="Operator message port (0 = auto)")
@click.option("--run-id", default=None, help="Explicit run ID (used by Web UI to link job & traces)")
@click.option("--resume-run", default=None, help="Resume a persisted challenge state run")
@click.option("-v", "--verbose", is_flag=True, help="Verbose logging")
def main(
    platform: str | None,
    platform_url: str | None,
    browser_profile: str | None,
    ctfd_url: str | None,
    ctfd_token: str | None,
    image: str | None,
    models: tuple[str, ...],
    initial_hypotheses: tuple[str, ...],
    challenge: str | None,
    challenges_dir: str,
    solver_mcp_config: Path | None,
    challenge_types: tuple[str, ...],
    no_submit: bool,
    submit: bool,
    login: bool | None,
    coordinator_model: str | None,
    writeup_model: str | None,
    coordinator: str,
    coordinator_full_access: bool | None,
    max_challenges: int | None,
    max_preparations: int | None,
    msg_port: int,
    run_id: str | None,
    resume_run: str | None,
    verbose: bool,
) -> None:
    """CTF Agent — multi-model solver swarm.

    Run without --challenge to start the full coordinator (Ctrl+C to stop).
    """
    _setup_logging(verbose)

    settings = Settings()
    if image is not None:
        settings.sandbox_image = image
    settings.challenge_run_id = resume_run or (run_id.strip() if run_id and run_id.strip() else uuid.uuid4().hex)
    if not resume_run:
        from backend.local_knowledge import pin_local_snapshot

        try:
            local_snapshot = pin_local_snapshot(settings.challenge_run_id)
            logging.info("Run %s uses local knowledge snapshot %s",
                         settings.challenge_run_id, local_snapshot or "none")
        except (OSError, ValueError) as exc:
            logging.warning("Could not pin local knowledge snapshot: %s", exc)
    if settings.external_knowledge_enabled:
        from backend.external_knowledge import pin_snapshot
        try:
            legacy_run = bool(resume_run and not (Path(settings.external_knowledge_dir) / "runs" / (settings.challenge_run_id + ".json")).exists())
            pinned = pin_snapshot(settings.external_knowledge_dir, settings.challenge_run_id)
            if legacy_run:
                logging.warning("Resumed run %s had no knowledge manifest; pinned current snapshot %s",
                                settings.challenge_run_id, pinned or "none")
            if pinned:
                logging.info("Run %s uses knowledge snapshot %s", settings.challenge_run_id, pinned)
        except (OSError, ValueError) as exc:
            logging.warning("Could not pin external knowledge snapshot: %s", exc)
    settings.run_log_stamp = time.strftime("%Y%m%d-%H%M%S")
    if solver_mcp_config:
        settings.solver_mcp_config = str(solver_mcp_config.resolve())
    if platform:
        settings.platform = platform
    if platform_url:
        settings.platform_url = platform_url
    elif ctfd_url:
        settings.platform_url = ctfd_url
    if browser_profile:
        settings.browser_profile_dir = browser_profile
    if ctfd_url:
        settings.ctfd_url = ctfd_url
    if ctfd_token:
        settings.ctfd_token = ctfd_token
    if max_challenges is not None:
        settings.max_concurrent_challenges = max_challenges
    if max_preparations is not None:
        settings.preparation_concurrency = max_preparations
    if challenge_types:
        settings.challenge_types = sorted(normalize_challenge_types(challenge_types))
    elif settings.challenge_types:
        settings.challenge_types = sorted(normalize_challenge_types(settings.challenge_types))
    if login is not None:
        settings.platform_login = login
    if coordinator_full_access is not None:
        settings.coordinator_full_access = coordinator_full_access
    if writeup_model:
        settings.writeup_model_spec = writeup_model
    no_submit = no_submit or not submit

    if challenge and submit:
        remote_url = (settings.platform_url or settings.ctfd_url or "").strip()
        if str(settings.platform or "").lower() != "auto" or not remote_url:
            logging.warning(
                "Single-challenge --submit requires --platform auto with a remote platform URL; "
                "falling back to local dry-run verification (--no-submit)."
            )
            no_submit = True

    if models:
        model_specs = list(models)
    elif settings.model_name:
        known_providers = (
            "openai/",
            "deepseek/",
            "google/",
            "gemini/",
            "anthropic/",
            "bedrock/",
            "azure/",
            "codex/",
            "claude-sdk/",
            "zen/",
            "ollama/",
        )
        if settings.model_name.startswith(known_providers):
            spec = settings.model_name
        elif settings.model_name.lower().startswith("deepseek") and not settings.base_url:
            spec = f"deepseek/{settings.model_name}"
        elif settings.model_name.lower().startswith("gemini"):
            spec = f"google/{settings.model_name}"
        elif settings.model_name.lower().startswith("claude") and settings.anthropic_api_key:
            spec = f"anthropic/{settings.model_name}"
        else:
            spec = f"openai/{settings.model_name}"
        model_specs = [spec]
    else:
        model_specs = list(DEFAULT_MODELS)

    log_context = nullcontext() if challenge else run_text_log(
        settings.challenge_run_id, settings.run_log_stamp
    )
    with log_context:
        console.print("[bold]CTCO Solver Swarm[/bold]")
        if challenge:
            single_plat_label = (
                f"{settings.platform} ({settings.platform_url or settings.ctfd_url})"
                if not no_submit
                else "local"
            )
            console.print(f"  Platform: {single_plat_label} (single challenge: {challenge})")
        else:
            console.print(f"  Platform: {settings.platform} ({settings.platform_url or settings.ctfd_url})")
        console.print(f"  Models: {', '.join(model_specs)}")
        console.print(
            f"  Writeup model: {settings.writeup_model_spec or f'Solver model (fallback: {model_specs[0]})'}"
        )
        console.print(f"  Image: {settings.sandbox_image}")
        console.print(f"  Run ID: {settings.challenge_run_id}")
        if not challenge:
            safe_log_id = _safe_run_id(settings.challenge_run_id)
            console.print(
                f"  Trace: logs/coordinator-{safe_log_id}-{settings.run_log_stamp}.jsonl"
            )
            console.print(
                f"  Terminal log: logs/run-{safe_log_id}-{settings.run_log_stamp}.log"
            )
        console.print(f"  Max challenges: {settings.max_concurrent_challenges}")
        console.print(f"  Max preparations: {settings.preparation_concurrency}")
        submission_mode = "dry run" if no_submit else "enabled"
        console.print(f"  Submission mode: {submission_mode}")
        console.print(f"  Coordinator full access: {'ENABLED' if settings.coordinator_full_access else 'disabled'}")
        if settings.challenge_types:
            console.print(f"  Challenge types: {', '.join(settings.challenge_types)}")
        console.print()

        if challenge:
            clean_hyps = [str(h).strip() for h in initial_hypotheses if str(h).strip()]
            if clean_hyps:
                asyncio.run(
                    _run_single(
                        settings,
                        challenge,
                        model_specs,
                        no_submit,
                        settings.max_concurrent_challenges,
                        initial_hypotheses=clean_hyps,
                    )
                )
            else:
                asyncio.run(_run_single(settings, challenge, model_specs, no_submit, settings.max_concurrent_challenges))
        else:
            from backend.platforms.browser_mcp import BrowserProfileInUseError

            try:
                asyncio.run(_run_coordinator(settings, model_specs, challenges_dir, no_submit,
                                             coordinator_model, coordinator, settings.max_concurrent_challenges, msg_port))
            except BrowserProfileInUseError as exc:
                console.print(f"[red]{exc}[/red]")
                sys.exit(1)
            finally:
                try:
                    prune_run_logs(keep_run=(settings.challenge_run_id, settings.run_log_stamp))
                except OSError as exc:
                    print(f"Run log retention failed: {exc}", file=sys.stderr, flush=True)


async def _run_single(
    settings: Settings,
    challenge_dir: str,
    model_specs: list[str],
    no_submit: bool,
    max_challenges: int,
    *,
    initial_hypotheses: list[str] | None = None,
) -> None:
    """Run a single challenge with a swarm."""
    from backend.agents.swarm import ChallengeSwarm
    from backend.cost_tracker import CostTracker
    from backend.platforms.local import LocalPlatformAdapter
    from backend.prompts import ChallengeMeta
    from backend.sandbox import cleanup_orphan_containers, configure_semaphore
    from backend.solver_mcp import SolverMcpGateway

    max_containers = getattr(settings, "max_running_containers", 0) or max_challenges * len(model_specs)
    configure_semaphore(max_containers)
    await cleanup_orphan_containers()

    challenge_path = Path(challenge_dir)
    meta_path = challenge_path / "metadata.yml"
    if not meta_path.exists():
        console.print(f"[red]No metadata.yml found in {challenge_dir}[/red]")
        sys.exit(1)

    meta = ChallengeMeta.from_yaml(meta_path)
    console.print(f"[bold]Challenge:[/bold] {meta.name} ({meta.category}, {meta.value} pts)")

    local_platform = LocalPlatformAdapter(str(challenge_path.parent), settings=settings, allow_submit=False)
    await local_platform.start()
    submit_platform: Any = None
    platform: Any = local_platform
    cost_tracker = CostTracker()
    analysis_gateway = None
    try:
        package_state = await local_platform.get_challenge_state(meta.name)
        if package_state.get("state") == "waiting_for_environment" and meta.environment.get("source") in ("compose", "docker-compose"):
            await local_platform.start_environment(meta.name)
            package_state = await local_platform.get_challenge_state(meta.name)
        if package_state.get("state") != "ready":
            raise click.ClickException(
                f"Challenge {meta.name!r} is not ready: {package_state.get('reason') or package_state.get('state')}"
            )
        meta.connection_info = package_state.get("connection_info") or meta.connection_info
        meta.environment = package_state.get("environment") or meta.environment
        if (
            not no_submit
            and str(getattr(settings, "platform", "local")).lower() == "auto"
            and (getattr(settings, "platform_url", "") or getattr(settings, "ctfd_url", ""))
        ):
            import yaml

            from backend.platforms.factory import create_platform

            submit_platform = create_platform(settings, str(challenge_path.parent), allow_submit=True)
            await submit_platform.start()
            raw_meta = yaml.safe_load(meta_path.read_text(encoding="utf-8")) or {}
            native_id = str(raw_meta.get("native_id") or raw_meta.get("id") or meta.name)
            bind_fn = getattr(submit_platform, "bind_local_challenge", None)
            if callable(bind_fn):
                bind_fn(challenge_path, native_id=native_id, name=meta.name, metadata=raw_meta)
            recipes = getattr(submit_platform, "recipes", None)
            base_url = str(getattr(submit_platform, "base_url", "") or "")
            if recipes is not None and base_url:
                try:
                    if recipes.load(base_url, native_id) is None:
                        logging.warning(
                            "Single-challenge --submit enabled for %s (native_id=%s), "
                            "but no saved Playwright submission recipe was found for %s; "
                            "submit_flag will require a saved recipe.",
                            meta.name,
                            native_id,
                            base_url,
                        )
                except Exception:
                    logging.debug("Could not pre-check submission recipe for %s", meta.name, exc_info=True)
            platform = submit_platform

        analysis_gateway = SolverMcpGateway(settings.solver_mcp_config) if settings.solver_mcp_config else None
        if analysis_gateway:
            await analysis_gateway.start()
            await analysis_gateway.register_challenge(meta.name, challenge_path)

        from backend.solver_base import CANDIDATE_FOUND, FLAG_FOUND, VERIFIED
        from backend.writeups import WriteupManager

        manager = WriteupManager(settings, default_model_spec=settings.writeup_model_spec or model_specs[0],
                                cost_tracker=cost_tracker)

        def _print_candidate(flag: str, source: str) -> None:
            record = swarm.candidate_registry.records.get(flag)
            evidence = getattr(record, "evidence", []) if record else []
            detail = f" | evidence: {evidence[0][:500]}" if evidence else ""
            confirmed = getattr(swarm, "confirmed_flag", None) == flag
            role = getattr(record, "role", "intermediate") if record else "intermediate"
            verification_level = (
                getattr(record, "verification_level", "unverified") if record else "unverified"
            )
            if confirmed:
                label = "FLAG FOUND (platform confirmed)"
            elif verification_level == "independently_verified":
                label = "FLAG INDEPENDENTLY VERIFIED"
            elif verification_level == "locally_verified":
                label = "FLAG LOCALLY VERIFIED (platform not confirmed)"
            elif role == "intermediate":
                label = "INTERMEDIATE FIELD (not a final flag)"
            elif role == "structural":
                label = "STRUCTURAL VALUE (not a final flag)"
            else:
                label = "FLAG CANDIDATE (unverified)"
            console.print(f"{label}: {flag} [source: {source}]{detail}", markup=False)

        swarm_kwargs: dict[str, Any] = {}
        if initial_hypotheses:
            swarm_kwargs["initial_hypotheses"] = list(initial_hypotheses)
        swarm = ChallengeSwarm(
            challenge_dir=str(challenge_path),
            meta=meta,
            platform=platform,
            cost_tracker=cost_tracker,
            settings=settings,
            model_specs=model_specs,
            no_submit=no_submit,
            **swarm_kwargs,
            analysis_gateway=analysis_gateway,
            writeup_manager=manager,
            on_candidate=_print_candidate,
            on_candidate_is_user_delivery=True,
            on_candidate_rejected=lambda flag, source: console.print(
                f"FLAG CANDIDATE REJECTED: {flag} [source: {source}]", markup=False,
            ),
        )
        result = await swarm.run()
        if result and result.flag and result.status in (CANDIDATE_FOUND, FLAG_FOUND, VERIFIED):
            from backend.candidate_registry import normalize_flag

            source = "candidate_found"
            record = swarm.candidate_registry.records.get(normalize_flag(result.flag))
            verification_level = getattr(record, "verification_level", "unverified") if record else "unverified"
            non_local_verifiers = [s for s in result.verified_by if not str(s).startswith("local:")]
            if result.status == VERIFIED and verification_level == "platform_confirmed":
                source = "platform_confirmed"
            elif result.status == VERIFIED and (
                verification_level == "independently_verified"
                or len(non_local_verifiers) >= settings.flag_verification_quorum
            ):
                source = "independent_quorum"
            elif result.status == VERIFIED and verification_level == "locally_verified":
                source = "locally_verified"
            elif result.status == FLAG_FOUND and not no_submit:
                try:
                    if meta.name in await platform.get_solve_status():
                        source = "platform_confirmed"
                except Exception:
                    logging.exception("Could not check platform confirmation for %s", meta.name)
            if source == "candidate_found":
                label = "UNRESOLVED — unverified candidate"
                color = "yellow"
            elif source == "locally_verified":
                label = "FLAG LOCALLY VERIFIED (platform not confirmed)"
                color = "green"
            else:
                label = "FLAG FOUND"
                color = "green"
            console.print(f"\n[bold {color}]{label}:[/bold {color}] {result.flag}")
            try:
                await manager.record_and_schedule(
                    challenge_path, meta, result.flag, source,
                    solver_result=result,
                    model_spec=settings.writeup_model_spec or result.model_spec or model_specs[0],
                )
            except Exception:
                logging.exception("Could not queue writeup for %s", meta.name)
        elif swarm.candidate_registry.records:
            console.print("\n[yellow]Flag candidate recorded; writeup queued without confirmation.[/yellow]")
        else:
            console.print("\n[bold red]No flag found.[/bold red]")

        await manager.wait_for_pending(
            timeout=settings.writeup_timeout_seconds + settings.writeup_replay_timeout_seconds + 90
        )
        writeup_path = challenge_path / "writeup.md"
        if writeup_path.exists():
            console.print(f"[bold]Writeup:[/bold] {writeup_path}")
        elif swarm.candidate_registry.records or (result and result.flag):
            console.print(f"[yellow]Writeup pending or failed; see {challenge_path / 'solution' / 'manifest.json'}[/yellow]")

        console.print("\n[bold]Cost Summary:[/bold]")
        for agent_name in cost_tracker.by_agent:
            console.print(f"  {agent_name}: {cost_tracker.format_usage(agent_name)}")
        console.print(f"  [bold]Total: ${cost_tracker.total_cost_usd:.2f}[/bold]")
    finally:
        if analysis_gateway:
            await analysis_gateway.release_challenge(meta.name)
            await analysis_gateway.close()
        if submit_platform is not None:
            await submit_platform.close()
        await local_platform.close()


async def _run_coordinator(
    settings: Settings,
    model_specs: list[str],
    challenges_dir: str,
    no_submit: bool,
    coordinator_model: str | None,
    coordinator_backend: str,
    max_challenges: int,
    msg_port: int = 0,
) -> None:
    """Run the full coordinator (continuous until Ctrl+C)."""
    from backend.sandbox import cleanup_orphan_containers, configure_semaphore

    max_containers = getattr(settings, "max_running_containers", 0) or max_challenges * len(model_specs)
    configure_semaphore(max_containers)
    await cleanup_orphan_containers()
    console.print(f"[bold]Starting coordinator ({coordinator_backend}, Ctrl+C to stop)...[/bold]\n")

    with observe_exit_signals():
        if coordinator_backend == "ctco":
            from backend.agents.ctco_coordinator import run_ctco_coordinator
            results = await run_ctco_coordinator(
                settings=settings,
                model_specs=model_specs,
                challenges_root=challenges_dir,
                no_submit=no_submit,
                coordinator_model=coordinator_model,
                msg_port=msg_port,
            )
        elif coordinator_backend == "codex":
            from backend.agents.codex_coordinator import run_codex_coordinator
            results = await run_codex_coordinator(
                settings=settings,
                model_specs=model_specs,
                challenges_root=challenges_dir,
                no_submit=no_submit,
                coordinator_model=coordinator_model,
                msg_port=msg_port,
            )
        else:
            from backend.agents.claude_coordinator import run_claude_coordinator
            results = await run_claude_coordinator(
                settings=settings,
                model_specs=model_specs,
                challenges_root=challenges_dir,
                no_submit=no_submit,
                coordinator_model=coordinator_model,
                msg_port=msg_port,
            )

    if results.get("error"):
        raise click.ClickException(str(results["error"]))
    console.print("\n[bold]Final Results:[/bold]")
    for challenge, data in results.get("results", {}).items():
        console.print(f"  {challenge}: {data.get('flag', 'no flag')}")
    console.print(f"\n[bold]Total cost: ${results.get('total_cost_usd', 0):.2f}[/bold]")


@click.command()
@click.argument("message")
@click.option("--port", default=9400, type=int, help="Coordinator message port")
@click.option("--host", default="127.0.0.1", help="Coordinator host")
def msg(message: str, port: int, host: str) -> None:
    """Send a message to the running coordinator."""
    import json
    import urllib.request

    body = json.dumps({"message": message}).encode()
    req = urllib.request.Request(
        f"http://{host}:{port}/msg",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
            console.print(f"[green]Sent:[/green] {data.get('queued', message[:200])}")
    except Exception as e:
        console.print(f"[red]Failed:[/red] {e}")
        console.print("Is the coordinator running?")
        sys.exit(1)


if __name__ == "__main__":
    main()
