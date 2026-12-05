"""Claude Code runner profiles, the ceiling, the slice allowlist and the nested-run guard (SPEC-008 RA-SET-008).

A profile chooses the permission mode a supervised Claude Code runner starts in and what it may do
without asking. Profiles apply only when one is chosen, with ``--runner-profile`` or
``BOUNDROOM_CLAUDE_PROFILE``. Without one, ``run_agent.sh`` keeps today's behavior,
``BOUNDROOM_CLAUDE_PERMISSION_MODE`` defaulting to ``bypassPermissions``, until RA-SET-010
switches the default to ``parent``.

The ceiling caps what any profile asks for or resolves to. The default ceiling is ``edits``, or
``unbounded`` on a machine the operator declares isolated with ``BOUNDROOM_CLAUDE_ISOLATED=1``.

Every guard here is honest about its limit: an ``unbounded`` runner can unset a variable or
remove a lock file, which is why the default ceiling admits ``unbounded`` only on a declared
isolated machine.
"""

from __future__ import annotations

import fcntl
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Generator, Iterable, Iterator, Mapping, Optional

from automation.ontology import resolver

PROFILES = ("parent", "bounded", "edits", "unbounded", "custom")
# Ordered by what runs without anyone's approval.
CEILINGS = ("bounded", "edits", "unbounded")
_RANK = {name: rank for rank, name in enumerate(CEILINGS)}
MODES = {"bounded": "dontAsk", "edits": "acceptEdits", "unbounded": "bypassPermissions"}
DEFAULT_BUDGET_USD = 5

PROFILE_ENV = "BOUNDROOM_CLAUDE_PROFILE"
CEILING_ENV = "BOUNDROOM_CLAUDE_PROFILE_CEILING"
ISOLATED_ENV = "BOUNDROOM_CLAUDE_ISOLATED"
CUSTOM_SETTINGS_ENV = "BOUNDROOM_CLAUDE_SETTINGS"
# Set by the supervisor for run_agent.sh, never by a user.
RUNNER_MODE_ENV = "BOUNDROOM_CLAUDE_RUNNER_MODE"
RUNNER_SETTINGS_ENV = "BOUNDROOM_CLAUDE_RUNNER_SETTINGS"
RUNNER_BUDGET_ENV = "BOUNDROOM_CLAUDE_RUNNER_BUDGET_USD"
# Any of these means this process was started by a supervised run's runner. v0.7.0 stopped
# exporting the two old names, but a runner of an older supervisor still has them, so the check that
# refuses a nested run keeps looking for them.
NESTED_RUN_ENV = ("BOUNDROOM_SUPERVISOR_SLICE_ID", "REPO_AUTOMATION_SUPERVISOR_SLICE_ID", "OWLORY_SUPERVISOR_SLICE_ID")


class ProfileRefused(Exception):
    """The run must not start; raised before anything is claimed."""


@dataclass(frozen=True)
class RunnerProfile:
    requested: str
    requested_source: str
    parent_mode: Optional[str]  # the nearest Claude Code ancestor's launch mode, or None
    resolved: str
    ceiling: str
    ceiling_source: str
    effective: str
    # The permission mode run_agent.sh passes; None for custom, whose file decides.
    mode: Optional[str]
    sandbox: bool
    reasons: tuple[str, ...]

    def record(self) -> dict[str, Any]:
        """The decision report's ``runner_profile`` block (PS-21)."""
        return {
            "requested": self.requested,
            "requested_source": self.requested_source,
            "parent_mode": self.parent_mode,
            "resolved": self.resolved,
            "ceiling": self.ceiling,
            "ceiling_source": self.ceiling_source,
            "effective": self.effective,
            "permission_mode": self.mode,
            "sandbox": self.sandbox,
            "reasons": list(self.reasons),
        }

    def chain(self) -> str:
        """One line for the quick view, such as ``parent → unbounded → edits (ceiling)``."""
        steps = [self.requested]
        if self.resolved != self.requested:
            steps.append(self.resolved)
        if self.effective != self.resolved:
            steps.append(f"{self.effective} (ceiling)")
        return " → ".join(steps)


# --- the parent's launch mode ---------------------------------------------------------------------


def _ps(field: str, pid: str) -> str:
    result = subprocess.run(["ps", "-o", f"{field}=", "-p", pid], capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def _harness(comm: str, args: str) -> Optional[str]:
    """The harness a process is, by the same rule as ``run_agent.sh``'s ``harness_named_by``."""
    words = args.split()
    first = posixpath.basename(words[0]) if words else ""
    second = ""
    if len(words) > 1 and (first in ("node", "nodejs", "bun", "deno", "python", "python3") or first.startswith("python3.")):
        second = posixpath.basename(words[1])
    candidates = (posixpath.basename(comm), first, second)
    return next((candidate for candidate in candidates if candidate in ("codex", "claude", "hermes")), None)


def launch_mode(args: str) -> str:
    """The permission mode a Claude Code command line asks for. Only two flags are read (PS-16)."""
    words = args.split()
    mode = "default"
    for index, word in enumerate(words):
        if word == "--dangerously-skip-permissions":
            return "bypassPermissions"
        if word == "--permission-mode" and index + 1 < len(words):
            mode = words[index + 1]
        elif word.startswith("--permission-mode="):
            mode = word.removeprefix("--permission-mode=")
    return mode


MAX_ANCESTORS = 64  # bounded, so a ps that reports a cycle can't hang the supervisor


def _ancestry(pid: str, ps: Callable[[str, str], str]) -> Iterator[tuple[str, str]]:
    """Each ancestor's ``(comm, args)``, nearest first, asking ``ps`` only as far as the caller reads."""
    for _ in range(MAX_ANCESTORS):
        if not pid or pid == "0":
            return
        yield ps("comm", pid), ps("args", pid)
        pid = ps("ppid", pid)


def _nearest_claude_mode(ancestry: Iterable[tuple[str, str]]) -> Optional[str]:
    """The nearest harness's launch mode if that harness is Claude Code, else None."""
    named = ((_harness(comm, args), args) for comm, args in ancestry)
    harness, args = next(((harness, args) for harness, args in named if harness is not None), (None, ""))
    return launch_mode(args) if harness == "claude" else None


def parent_launch_mode(start_pid: Optional[int] = None, ps: Optional[Callable[[str, str], str]] = None) -> Optional[str]:
    """The nearest enclosing harness's launch mode if it is Claude Code, else None.

    Nearest, as ``run_agent.sh`` picks the runner: Claude Code driving Hermes driving this is
    Hermes's call, and Hermes has no Claude permission mode to match. ``ps`` answers
    ``ps -o <field>= -p <pid>``, the one thing this reads from outside the process.
    """
    pid = str(start_pid if start_pid is not None else os.getppid())
    return _nearest_claude_mode(_ancestry(pid, ps or _ps))  # looked up per call, so the module's _ps stays the seam


# --- choosing the profile -------------------------------------------------------------------------


# The default since v0.4.0, by the owner's decision (SPEC-008 decision 1, 2026-11-12).
DEFAULT_PROFILE = "bounded"
LEGACY_MODE_ENV = "BOUNDROOM_CLAUDE_PERMISSION_MODE"
_ASK_PS = object()  # choose() walks the process tree only when the profile is parent


def configured(flags: Mapping[str, Any], environ: Mapping[str, str]) -> bool:
    """Whether a profile applies. It always does, unless the operator set only the mode override.

    ``BOUNDROOM_CLAUDE_PERMISSION_MODE`` on its own keeps its old meaning, the runner's permission
    mode and nothing else, so an operator who set it gets exactly what they asked for.
    """
    chose_profile = bool(flags.get("runner_profile") or environ.get(PROFILE_ENV))
    return chose_profile or not environ.get(LEGACY_MODE_ENV)


def choose(flags: Mapping[str, Any], environ: Mapping[str, str], parent_mode: Any = _ASK_PS) -> RunnerProfile:
    """Requested profile, parent resolution, then the ceiling. Raises ProfileRefused (PS-13, PS-19)."""
    reasons: list[str] = []
    if flags.get("runner_profile"):
        requested, requested_source = flags["runner_profile"], "flag --runner-profile"
    elif environ.get(PROFILE_ENV):
        requested, requested_source = environ[PROFILE_ENV], f"env {PROFILE_ENV}"
    else:
        requested, requested_source = DEFAULT_PROFILE, "default"
    if parent_mode is _ASK_PS:
        parent_mode = parent_launch_mode() if requested == "parent" else None
    if requested not in PROFILES:
        raise ProfileRefused(f"unknown Claude runner profile {requested!r}; choose one of {', '.join(PROFILES)}")

    isolated = environ.get(ISOLATED_ENV) == "1"
    explicit_ceiling = flags.get("runner_profile_ceiling") or environ.get(CEILING_ENV, "")
    if explicit_ceiling:
        if explicit_ceiling not in CEILINGS:
            raise ProfileRefused(f"unknown Claude runner ceiling {explicit_ceiling!r}; choose one of {', '.join(CEILINGS)}")
        source = "flag --runner-profile-ceiling" if flags.get("runner_profile_ceiling") else f"env {CEILING_ENV}"
        ceiling, ceiling_source = explicit_ceiling, source
    elif isolated:
        ceiling, ceiling_source = "unbounded", f"default with {ISOLATED_ENV}=1"
    else:
        ceiling, ceiling_source = "edits", "default"

    if requested == "parent":
        resolved = _resolve_parent(parent_mode, reasons)
        # The fallback, for no parent or a mode this code doesn't know, is bounded with the sandbox (PS-17).
        sandbox = resolved == "bounded" and (parent_mode is None or parent_mode not in KNOWN_PARENT_MODES)
    else:
        resolved = requested
        sandbox = requested == "bounded"
        # Asking for unbounded with no isolation declaration and no ceiling of one's own is refused
        # rather than silently lowered (PS-13); an explicit lower ceiling lowers it (PS-18).
        if requested == "unbounded" and not isolated and not explicit_ceiling:
            raise ProfileRefused(
                f"the unbounded profile needs {ISOLATED_ENV}=1, the declaration that this run is in a container or VM, "
                f"or {CEILING_ENV}=unbounded"
            )

    if resolved == "custom":
        settings = environ.get(CUSTOM_SETTINGS_ENV, "")
        if not settings:
            raise ProfileRefused(f"the custom profile needs {CUSTOM_SETTINGS_ENV}, the operator's own --settings file")
        effective, mode = "custom", None
        reasons.append("custom is the operator's own settings file and isn't capped")
    else:
        effective = min((resolved, ceiling), key=_RANK.__getitem__)
        if effective != resolved:
            reasons.append(f"the ceiling ({ceiling}, {ceiling_source}) lowered {resolved} to {effective}")
        mode = MODES[effective]
        sandbox = sandbox and effective == "bounded"
    return RunnerProfile(
        requested=requested,
        requested_source=requested_source,
        parent_mode=parent_mode,
        resolved=resolved,
        ceiling=ceiling,
        ceiling_source=ceiling_source,
        effective=effective,
        mode=mode,
        sandbox=sandbox,
        reasons=tuple(reasons),
    )


KNOWN_PARENT_MODES = ("plan", "bypassPermissions", "acceptEdits", "default", "manual", "dontAsk", "auto")


def _resolve_parent(parent_mode: Optional[str], reasons: list[str]) -> str:
    if parent_mode is None:
        reasons.append("no Claude Code parent, or its flags couldn't be read: the fallback profile, bounded")
        return "bounded"
    if parent_mode == "plan":
        raise ProfileRefused("the parent Claude Code session is in plan mode, which means no edits; refusing to start a slice")
    if parent_mode == "bypassPermissions":
        reasons.append("the parent runs bypassPermissions")
        return "unbounded"
    if parent_mode == "acceptEdits":
        reasons.append("the parent runs acceptEdits")
        return "edits"
    if parent_mode in ("default", "manual", "dontAsk"):
        # Claude Code 2.1 calls Manual mode "manual" on its command line; earlier versions said "default".
        reasons.append(f"the parent runs {parent_mode}: headless, so every action is pre-approved or denied")
        return "bounded"
    if parent_mode == "auto":
        reasons.append("the parent runs auto; -p accepts it (RA-SET-009), but no profile runs auto yet, so edits")
        return "edits"
    reasons.append(f"the parent's mode {parent_mode!r} isn't known: the fallback profile, bounded")
    return "bounded"


# --- the slice allowlist --------------------------------------------------------------------------


def _owned_denies(owned: list[str], handoff: Optional[str], repo_root: Optional[Path]) -> list[str]:
    """Deny rules for the supervisor-owned paths, leaving the runner's own handoff writable.

    Deny beats allow in Claude Code, so denying a directory that holds the handoff, such as the
    example queue's ``automation/handoffs/``, would deny the handoff too. Such an entry is denied
    file by file instead: every file already under it except the handoff. Without the repository
    root the files can't be listed, so the entry stays denied whole: closed, not open.

    An entry is read as the prefix the scope gate owns (``resolver.owned_prefix``): ``a/``, ``a/**``
    and ``a/*`` are all ``a``. The handoff is read as the policy reads a path, with ``..`` resolved,
    so ``./a/h.json`` and ``b/../a/h.json`` are ``a/h.json``. Case is compared exactly, unlike the
    scope gate's ownership test: the walk's paths are spelled as the entry is, and the handoff is
    spared only when its spelling is one of them.
    """
    target = posixpath.normpath(resolver.normalize(handoff)) if handoff else None
    deny: list[str] = []
    for entry in owned:
        prefix = resolver.owned_prefix(entry)
        # An entry outside the repository (the queue schema refuses one) is never walked: denied whole.
        outside = posixpath.isabs(prefix) or posixpath.normpath(prefix).split("/")[0] == ".."
        if target is None or repo_root is None or outside or not resolver.in_allowed((prefix,), target):
            deny.append(f"Edit({entry})")
            continue
        base = repo_root / prefix  # pathlib drops a "." component, so "." walks the whole repository
        # Walking a file, such as an entry that is the handoff itself, or a missing path yields nothing.
        for directory, subdirectories, files in os.walk(base):
            subdirectories[:] = sorted(name for name in subdirectories if name != ".git")  # .git is denied whole
            for name in sorted(files):
                relative = (Path(directory) / name).relative_to(repo_root).as_posix()
                if relative != target:
                    deny.append(f"Edit({relative})")
    return deny


def slice_settings(
    slice_record: Mapping[str, Any],
    policy: Mapping[str, Any],
    profile: RunnerProfile,
    handoff: Optional[str] = None,
    repo_root: Optional[Path] = None,
    *,
    lane: bool = False,
) -> dict[str, Any]:
    """The per-slice ``--settings`` file: a pure function of the slice record, the policy, the
    handoff path the supervisor chose and the files under supervisor-owned paths (PS-11). Nothing an
    agent or a repository file writes adds a rule. A *lane*'s runner (SPEC-014) gets ``lane_settings`` of it.

    Deny rules win over allow rules in Claude Code, so the supervisor-owned paths, ``.git`` and
    ``.claude`` stay denied even inside an allowed path (PS-12), except the handoff itself. Claude Code
    applies only ``Edit`` rules to its file tools, and ``Edit`` covers every one of them, so there are
    no ``Write`` rules.
    """
    allowed = list(slice_record["allowed_paths"])
    allow = [f"Edit({path})" for path in allowed]
    # A handoff outside the repository (a --handoff-dir elsewhere) arrives as an absolute path.
    outside = os.path.isabs(handoff or "")
    if handoff:
        # The handoff is the one file every slice must write, wherever its allowed paths are. In an
        # Edit rule Claude Code reads "/path" as relative to the settings file; "//path" is absolute.
        allow.append(f"Edit(/{handoff})" if outside else f"Edit({handoff})")
    allow += [f"Bash({command})" for command in slice_record.get("required_validations", [])]
    allow += ["Bash(git status)", "Bash(git diff:*)", "Bash(git rev-list:*)", "Bash(git commit:*)", "Bash(git push)"]
    allow += [f"Bash(git add {path})" for path in allowed]
    if handoff and not outside:
        # A consumer that tracks its handoffs commits this one too, whether or not its directory
        # is in the slice's allowed paths, so the run can end with a clean status. A handoff outside
        # the repository (an absolute path) can't be added, so it gets no rule.
        allow.append(f"Bash(git add {handoff})")
    owned = list(policy.get("supervisor_owned_paths", []))
    deny = _owned_denies(owned, handoff, repo_root) + ["Edit(.git/**)", "Edit(.claude/**)"]
    deny += ["Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.config/**)", "WebFetch", "WebSearch"]
    permissions: dict[str, Any] = {"allow": allow, "deny": deny}
    if profile.mode:
        permissions["defaultMode"] = profile.mode
    settings: dict[str, Any] = {"permissions": permissions}
    if policy.get("runner_attribution", True) is False:
        # No Co-Authored-By trailer, pull request text or session link, for a repository that refuses agent
        # trailers, as Boundroom does: its own commits carry none (RA-LANE-011). Absent or true, attribution is
        # left to Claude Code's default and the project's own settings. Empty strings and false rather than
        # ``attribution: false``, which Claude Code before 2.1.281 rejects.
        settings["attribution"] = {"commit": "", "pr": "", "sessionUrl": False}
    if profile.sandbox:
        settings["sandbox"] = {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            # The sandbox turns the .git deny rule into a write block, so git add and commit run
            # outside it; the allowlist above still limits them to the slice's paths and its handoff (RA-SET-009).
            # An entry without a wildcard matches only the bare command, so these carry " *".
            "excludedCommands": ["git add *", "git commit *", "git push"],
            "network": {"allowedDomains": []},
        }
    return lane_settings(settings) if lane else settings


# --- lanes: no push (SPEC-014 "A lane's workspace") -------------------------------------------------

# Deny wins over allow in Claude Code, so these hold whatever else allows, in every mode.
LANE_PUSH_DENY = ("Bash(git push)", "Bash(git push:*)", "Bash(git send-pack:*)")
# A push URL no one can create a repository at: /dev/null isn't a directory.
LANE_PUSH_URL = "/dev/null/boundroom-lane-no-push/"
# Git configuration every lane runner's Git reads, at the command line's precedence: a push with no
# refspec does nothing (push.default=nothing, so push.autoSetupRemote and push.default=current can't
# publish the lane's branch), the default push remote is no remote, and every push URL a remote or
# the command line gives is rewritten to one that can't exist.
LANE_GIT_CONFIG = (
    ("push.default", "nothing"),
    ("push.autoSetupRemote", "false"),
    ("remote.pushDefault", "boundroom-lane-no-push"),
    (f"url.{LANE_PUSH_URL}.pushInsteadOf", ""),
)
LANE_NOTE = (
    "## No push\n\n"
    "This run is a supervised lane (SPEC-014). Commit your work on the lane's branch and don't push it: the "
    "supervisor integrates the commits it judged, and a push from this run fails by design. That overrides "
    "any instruction above to push.\n"
)


def _push_rule(rule: str) -> bool:
    return rule in ("Bash(git push)", "Bash(git push:*)") or rule.startswith(("Bash(git push ", "Bash(git push:"))


def lane_settings(settings: Mapping[str, Any]) -> dict[str, Any]:
    """A lane runner's settings: *settings* without the ``git push`` allow rule or its sandbox exception, and push denied.

    A lane's branch is integrated by the controller from the head it judged, never pushed
    (SPEC-014), so a lane runner may not push with the person's credentials. *settings* is unchanged.
    """
    permissions = dict(settings["permissions"])
    permissions["allow"] = [rule for rule in permissions["allow"] if not _push_rule(rule)]
    permissions["deny"] = [*permissions["deny"], *(rule for rule in LANE_PUSH_DENY if rule not in permissions["deny"])]
    lane: dict[str, Any] = {**settings, "permissions": permissions}
    if "sandbox" in settings:
        excluded = settings["sandbox"].get("excludedCommands", [])
        lane["sandbox"] = {
            **settings["sandbox"],
            "excludedCommands": [item for item in excluded if not item.startswith("git push")],
        }
    return lane


def _sq(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _git_parameter(key: str, value: str) -> str:
    """One ``GIT_CONFIG_PARAMETERS`` entry in Git's newer form, ``'key'='value'``, each part quoted as ``sq_quote`` does.

    The older ``'key=value'`` form splits at the first ``=``, so a remote named ``a=b`` would set the wrong key.
    """
    return f"{_sq(key)}={_sq(value)}"


@dataclass(frozen=True)
class Remotes:
    """What the repository's configuration says about its remotes: their names, fetch URLs and explicit push URLs."""

    names: tuple[str, ...] = ()
    urls: tuple[str, ...] = ()
    push_urls: tuple[str, ...] = ()


def lane_git_config(remotes: Remotes = Remotes()) -> tuple[tuple[str, str], ...]:
    """The Git settings a lane runner gets: ``LANE_GIT_CONFIG``, then each remote's explicit push URLs closed.

    A remote with an explicit ``pushurl`` is pushed to as it says, and Git applies no
    ``pushInsteadOf`` rule to it, so the catch-all rewrite can't reach it. Two rules close it, each
    leaving fetch alone:

    - for each remote, an empty ``remote.<name>.pushurl`` clears the list the configuration files
      built (Git 2.46 and later; an older Git adds the empty entry instead), and a second entry names a
      push URL that can't exist;
    - for each explicit push URL that begins no fetch URL, an ``insteadOf`` rule rewrites it to a path
      that can't exist, which every Git applies to push URLs too. A push URL that begins a fetch URL
      is left to the first rule, since rewriting it would stop fetching.
    """
    replaced: list[tuple[str, str]] = []
    for name in remotes.names:
        replaced += [(f"remote.{name}.pushurl", ""), (f"remote.{name}.pushurl", f"{LANE_PUSH_URL}{name}")]
    for push_url in dict.fromkeys(remotes.push_urls):
        if not any(url.startswith(push_url) for url in remotes.urls):
            replaced.append((f"url.{LANE_PUSH_URL}.insteadOf", push_url))
    return (*LANE_GIT_CONFIG, *replaced)


def lane_environment(environ: Mapping[str, str], remotes: Remotes = Remotes()) -> dict[str, str]:
    """A lane runner's environment: *environ* with ``lane_git_config`` added after any ``git -c`` settings it carries.

    ``GIT_CONFIG_PARAMETERS`` is how ``git -c`` reaches the commands Git starts, and its entries win
    over every configuration file and over ``GIT_CONFIG_COUNT``, the last of a key winning. So these
    hold for every runner, whatever its profile, unless the runner itself overrides them. *remotes*
    are the repository's remotes (``configured_remotes``). Fetch and clone are left working.
    """
    env = dict(environ)
    added = " ".join(_git_parameter(key, value) for key, value in lane_git_config(remotes))
    inherited = env.get("GIT_CONFIG_PARAMETERS", "").strip()
    env["GIT_CONFIG_PARAMETERS"] = f"{inherited} {added}" if inherited else added
    return env


# The first Git whose empty ``remote.<name>.pushurl`` clears the push URLs the configuration files give
# (``lane_git_config``). An older one adds an empty entry instead, so a push URL that begins a fetch URL
# stays open to a lane's runner (owner decision on #323, 2026-11-30).
PUSH_GUARD_GIT = (2, 46)
_GIT_VERSION = re.compile(r"\bgit version ((\d+)\.(\d+)\S*)")


def push_guard_refusal(version_output: str) -> Optional[str]:
    """Why a lane's runner may not start with the Git that printed *version_output* (``git --version``), or None.

    The push guard needs ``PUSH_GUARD_GIT``. A Git whose version can't be read is refused too: the
    guard fails closed. Boundroom installs nothing; the person installs a newer Git.
    """
    match = _GIT_VERSION.search(version_output)
    if match and (int(match.group(2)), int(match.group(3))) >= PUSH_GUARD_GIT:
        return None
    this = f"this Git is {match.group(1)}" if match else "this Git's version can't be read"
    shown = version_output.strip().splitlines()[0] if version_output.strip() else "git --version printed nothing"
    return (
        f"a lane's push guard needs Git {PUSH_GUARD_GIT[0]}.{PUSH_GUARD_GIT[1]} or later, and {this} (`{shown}`). "
        "On an older Git, a remote whose push URL begins its fetch URL could still be pushed to from a lane's runner. "
        "Install a newer Git, for example with your system's package manager or with mise "
        "(https://mise.jdx.dev/getting-started.html), put it first on PATH, and run again."
    )


def git_version_output(environ: Mapping[str, str]) -> str:
    """What ``git --version`` prints with *environ*, the Git a runner with that environment runs; "" when it can't run."""
    try:
        done = subprocess.run(["git", "--version"], env=dict(environ), capture_output=True, text=True, check=False)
    except OSError:
        return ""
    return done.stdout if done.returncode == 0 else ""


def require_push_guard_git(environ: Mapping[str, str]) -> None:
    """Refuse (``ProfileRefused``) when the Git a lane runner with *environ* runs is too old for its push guard."""
    refusal = push_guard_refusal(git_version_output(environ))
    if refusal:
        raise ProfileRefused(refusal)


def configured_remotes(worktree: Path, environ: Mapping[str, str]) -> Remotes:
    """The remotes *worktree*'s repository configures, from one ``git config`` call; none when Git can't list them."""
    try:
        listed = subprocess.run(
            ["git", "config", "-z", "--get-regexp", r"^remote\..+\.(url|pushurl)$"],
            cwd=worktree,
            env=dict(environ),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return Remotes()
    if listed.returncode != 0:  # 1 is no remote at all; anything else, Git couldn't say
        return Remotes()
    names: dict[str, None] = {}
    urls: list[str] = []
    push_urls: list[str] = []
    for item in listed.stdout.split("\0"):
        key, _, value = item.partition("\n")  # -z: the key, a newline, the value
        lowered = key.lower()
        if not lowered.startswith("remote.") or not lowered.endswith((".url", ".pushurl")):
            continue
        name = key[len("remote.") : key.rindex(".")]
        names[name] = None
        (push_urls if lowered.endswith(".pushurl") else urls).append(value)
    return Remotes(tuple(names), tuple(urls), tuple(push_urls))


def runner_notes(settings: Mapping[str, Any]) -> str:
    """The runner prompt's "What you may run" section, from the same settings file (SPEC-008)."""
    push = "Bash(git push)" in settings["permissions"]["allow"]
    commands = "`git add`, `git commit` and `git push`" if push else "`git add` and `git commit`"
    lines = [
        "## What you may run",
        "",
        "This run allows only these calls. Anything else is denied, not asked about.",
        "",
        *(f"- `{rule}`" for rule in settings["permissions"]["allow"]),
        "",
        f"Run {commands} as separate commands. Give the commit message as "
        '`-m "..."` with a plain quoted string. A command joined with `&&` or `;`, or one using `$(...)`, '
        "a heredoc or a redirect, is matched as a whole and may be denied.",
    ]
    if "sandbox" in settings:
        lines.append(
            f"Those {'three' if push else 'two'} git commands run outside this run's sandbox only in that plain form. Inside it, "
            "`.git` can't be written, so a commit fails."
        )
    return "\n".join(lines) + "\n"


@contextmanager
def runner_environment(
    slice_record: Mapping[str, Any],
    policy: Mapping[str, Any],
    profile: RunnerProfile,
    environ: Mapping[str, str],
    handoff: Optional[str] = None,
    repo_root: Optional[Path] = None,
    *,
    lane: bool = False,
) -> Generator[dict[str, str], None, None]:
    """The runner's environment, with the slice settings file in a temporary directory.

    The file lives outside the repository and is removed afterwards, so the worktree never
    sees it (PS-15). A *lane*'s settings are ``lane_settings``; a custom profile's file is the operator's own.
    """
    directory = Path(tempfile.mkdtemp(prefix="boundroom-runner-"))
    try:
        env = dict(environ)
        env[RUNNER_BUDGET_ENV] = str(DEFAULT_BUDGET_USD)
        if profile.effective == "custom":
            env[RUNNER_SETTINGS_ENV] = environ[CUSTOM_SETTINGS_ENV]
            env.pop(RUNNER_MODE_ENV, None)
        else:
            path = directory / "settings.json"
            path.write_text(
                json.dumps(slice_settings(slice_record, policy, profile, handoff, repo_root, lane=lane), indent=2) + "\n",
                encoding="utf-8",
            )
            env[RUNNER_SETTINGS_ENV] = str(path)
            env[RUNNER_MODE_ENV] = str(profile.mode)
        yield env
    finally:
        shutil.rmtree(directory, ignore_errors=True)


# --- no nested runs -------------------------------------------------------------------------------


def nested_run(environ: Mapping[str, str]) -> Optional[str]:
    """The variable that shows this process runs inside a supervised slice, if any (PS-20)."""
    return next((name for name in NESTED_RUN_ENV if environ.get(name)), None)


def refuse_if_nested(environ: Mapping[str, str], what: str) -> None:
    name = nested_run(environ)
    if name:
        raise ProfileRefused(f"{what} refused inside a supervised slice ({name} is set): no worker may start another run")


def lock_path(environ: Mapping[str, str]) -> Path:
    state = environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "boundroom" / "run.lock"


@contextmanager
def run_lock(environ: Mapping[str, str]) -> Generator[None, None, None]:
    """One supervised run per user at a time, held for the whole run, outside any repository."""
    path = lock_path(environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ProfileRefused(f"another supervised run holds {path}; refusing to start a nested or parallel run") from error
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
