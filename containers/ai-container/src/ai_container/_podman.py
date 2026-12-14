"""Podman setup helpers backed by the Podman Python SDK.

The actual interactive container launches still go through ``podman run -it``
(see :func:`run_container`) because attaching an interactive TTY is handled far
more reliably by the CLI than over the REST socket.
"""

from __future__ import annotations

import importlib.resources
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from graphlib import CycleError, TopologicalSorter
from inspect import cleandoc
from pathlib import Path, PurePosixPath

from podman import PodmanClient
from podman.errors import APIError, PodmanError
from rich.console import Console

log = logging.getLogger(__name__)
stderr = Console(stderr=True)
stdout = Console()

IMAGE_REPO = "aic"
BASE_ENV = "base"
CONTAINERFILE = "Containerfile"
PACKAGED_IMAGES = "images"
#: Matches the ``FROM aic:<parent>`` line that links an image to its parent.
FROM_AIC_RE = re.compile(rf"^\s*FROM\s+{IMAGE_REPO}:(\S+)", re.MULTILINE)
ENV_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
ENV_TEMPLATE = cleandoc(
    """
    # {name} environment -- extends the ai-container '{base}' image.
    FROM {base_tag}

    # Add your tooling below, e.g.:
    # RUN dnf install -y <packages>

    WORKDIR /workspace
    """
) + "\n"
VOLUME_LABEL = "aic"
WORKSPACE_MOUNT = "/workspace"
PI_VOLUME = "pi-config"

# Note: In the long run we might wanna separate credentials and state per container/image type
VOLUME_MOUNTS = {
    "state": "/root/.local/state",
    "share": "/root/.local/share",
    "config": "/root/.config",
    "claude": "/root/.claude",
    PI_VOLUME: "/root/.pi",
}
ANONYMOUS_VOLUME_OVERLAYS = ["/root/.config/nvim"]

VOLUMES = tuple(VOLUME_MOUNTS)

#: Container paths a ``host_paths`` mount must neither replace nor hide.
RESERVED_PATHS = (
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/run",
    "/sbin", "/sys", "/tmp", "/usr", "/var",
    WORKSPACE_MOUNT, *VOLUME_MOUNTS.values(), *ANONYMOUS_VOLUME_OVERLAYS,
)

SERVICE_HINT = (
        cleandoc(
            """
        Could not reach the Podman service.
        Start it with:
          systemctl --user enable --now podman.socket
        or run it directly:
          podman system service --time=0
    
        Underlying error: {error}
        """
        )
        + "\n"
)


def _emit(cmd: Sequence[str]) -> None:
    """Print a podman command instead of executing it (dry run)."""
    stdout.print(shlex.join(cmd), soft_wrap=True, highlight=False)


def package_dir() -> Path:
    """Return the directory that holds the packaged image graph."""
    with importlib.resources.path("ai_container", "__init__.py") as path:
        return path.resolve().parent


def packaged_images() -> list[str]:
    """Return the names of the built-in images shipped with the package."""
    root = package_dir() / PACKAGED_IMAGES
    return sorted(
        path.name
        for path in root.iterdir()
        if path.is_dir() and (path / CONTAINERFILE).is_file()
    ) if root.is_dir() else []


def image_tag(env: str) -> str:
    """Return the image tag for an environment (e.g. ``rust`` -> ``aic:rust``)."""
    return f"{IMAGE_REPO}:{env}"


def config_dir() -> Path:
    """Return the user config directory for ai-container (honors XDG)."""
    base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / "ai-container"


def environments_dir() -> Path:
    """Return the directory that holds user-defined environment definitions."""
    return config_dir() / "environments"


def environment_context(env: str) -> Path:
    """Return the build-context directory for an environment definition."""
    return environments_dir() / env


def image_context(env: str) -> Path | None:
    """Return the build context for ``env`` (user env shadows packaged image)."""
    user = environment_context(env)
    if (user / CONTAINERFILE).is_file():
        return user
    packaged = package_dir() / PACKAGED_IMAGES / env
    return packaged if (packaged / CONTAINERFILE).is_file() else None


def environment_exists(env: str) -> bool:
    """Return True if a packaged image or user definition exists for ``env``."""
    return image_context(env) is not None


def parent_of(env: str) -> str | None:
    """Return the ``aic:`` parent of ``env``, or None if it has no such parent.

    Raises:
        ValueError: If ``env`` has no known definition.
    """
    context = image_context(env)
    if context is None:
        raise ValueError(f"Unknown image '{env}'.")
    match = FROM_AIC_RE.search((context / CONTAINERFILE).read_text())
    return match.group(1) if match else None


def build_order(envs: Iterable[str]) -> list[str]:
    """Return ``envs`` plus all their ``aic:`` ancestors, parents first.

    Raises:
        ValueError: If an image is unknown or the ``FROM aic:`` graph has a cycle.
    """
    graph: dict[str, set[str]] = {}
    pending = list(envs)
    while pending:
        env = pending.pop()
        if env in graph:
            continue
        parent = parent_of(env)
        graph[env] = {parent} if parent else set()
        pending.extend(graph[env])
    try:
        return list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        _, cycle = exc.args
        raise ValueError(
            f"Cyclic image inheritance detected: {' -> '.join(cycle)}."
        ) from exc


def list_environments() -> list[str]:
    """Return all known images: ``base`` first, then the rest sorted by name."""
    user = (
        path.name
        for path in environments_dir().iterdir()
        if path.is_dir() and (path / CONTAINERFILE).is_file()
    ) if environments_dir().is_dir() else ()
    names = dict.fromkeys([*packaged_images(), *user])
    rest = sorted(name for name in names if name != BASE_ENV)
    return [BASE_ENV, *rest]


@contextmanager
def podman_client() -> Iterator[PodmanClient]:
    """Yield a connected :class:`PodmanClient`.

    Uses the default Podman service socket resolution (active
    ``podman system connection`` or the rootless socket under
    ``$XDG_RUNTIME_DIR``). Emits a friendly hint if the service is not
    reachable.
    """
    client = PodmanClient()
    try:
        if not client.ping():
            raise PodmanError("Podman service did not respond to ping.")
        yield client
    except (APIError, PodmanError, FileNotFoundError, ConnectionError) as exc:
        log.error(SERVICE_HINT.format(error=exc))
        client.close()
        sys.exit(1)
    finally:
        client.close()


def image_exists(env: str = BASE_ENV) -> bool:
    """Return True if the image for ``env`` is present."""
    with podman_client() as client:
        return client.images.exists(image_tag(env))


def build_image(
    env: str = BASE_ENV, *, no_cache: bool = False, dryrun: bool = False
) -> None:
    """Build the image for ``env`` from its definition.

    The context is resolved from the built-in image graph or a user
    environment. Images with an ``aic:`` parent assume it is already built;
    images on a non-aic base (e.g. ``FROM fedora``) pull that base.

    Args:
        env: Image/environment to build.
        no_cache: Re-run every build step instead of reusing cached layers, so
            unchanged instructions (e.g. ``npm install -g ...``) fetch the
            latest versions.
        dryrun: If True, print the ``podman build`` command instead.
    """
    context = image_context(env)
    if context is None:
        raise ValueError(f"Unknown image '{env}'.")
    pull = parent_of(env) is None
    tag = image_tag(env)
    if dryrun:
        _emit(
            [
                "podman", "build",
                "--tag", tag,
                "--rm", *(["--pull"] if pull else []),
                *(["--no-cache"] if no_cache else []),
                "--file", CONTAINERFILE,
                str(context),
            ]
        )
        return
    log.info("Building image '%s' from %s...", tag, context)
    spinner = stderr.status(f"Building image '{tag}'...", spinner="dots")
    with podman_client() as client, spinner:
        _, logs = client.images.build(
            path=str(context),
            dockerfile=CONTAINERFILE,
            tag=tag,
            rm=True,
            pull=pull,
            nocache=no_cache,
        )
        logs = (log.decode() for log in logs)
        logs = (json.loads(log) for log in logs)
        for chunk in logs:
            if stream := chunk.get("stream"):
                if line := stream.strip():
                    log.info(line)
            if error := chunk.get("error"):
                log.error(error)
                sys.exit(1)
    log.info("Image '%s' built.", tag)


def ensure_volumes(*, dryrun: bool = False) -> None:
    """Create the persistence volumes that do not already exist."""
    with podman_client() as client:
        missing = (name for name in VOLUMES if not client.volumes.exists(name))
        for name in missing:
            if dryrun:
                _emit(["podman", "volume", "create", "--label", f"{VOLUME_LABEL}=", name])
            else:
                client.volumes.create(name=name, labels={VOLUME_LABEL: ""})


def ensure_image(
    env: str = BASE_ENV,
    *,
    rebuild: bool = False,
    dryrun: bool = False,
) -> None:
    """Ensure the image for ``env`` is available, building it when needed.

    Missing ``aic:`` ancestors are built first, so the whole ``FROM`` chain
    is built from the bottom up. ``rebuild`` forces a build of ``env`` only.

    Raises:
        ValueError: If the ``FROM aic:`` chain contains a cycle.
    """
    ensure_images([env] if rebuild else [], dryrun=dryrun, extra=[env])


def ensure_images(
    rebuild: Iterable[str],
    *,
    deep: bool = False,
    no_cache: bool = False,
    dryrun: bool = False,
    extra: Iterable[str] = (),
) -> None:
    """Rebuild ``rebuild`` images and make sure all their ancestors exist.

    Images are processed parents first. Requested images are always built;
    ancestors (and ``extra`` images) are only built when missing.

    Args:
        rebuild: Images to (re)build unconditionally.
        deep: Also rebuild every ``aic:`` ancestor of ``rebuild``, so the
            whole ``FROM`` chain down to the base image is refreshed.
        no_cache: Build without the layer cache (see :func:`build_image`).
        dryrun: If True, print the podman commands instead of running them.
        extra: Images that only need to exist (built when missing).

    Raises:
        ValueError: If an image is unknown or the ``FROM aic:`` graph has a cycle.
    """
    requested = list(rebuild)
    forced = set(build_order(requested) if deep else requested)
    for env in build_order([*forced, *extra]):
        if env in forced or dryrun or not image_exists(env):
            build_image(env, no_cache=no_cache, dryrun=dryrun)


def workspace_mounts(
    paths: Sequence[str], *, host_paths: bool = False
) -> dict[Path, str]:
    """Map host paths to their mount targets inside the container.

    By default a single path is mounted at ``/workspace`` itself, multiple
    paths are mounted side by side at ``/workspace/<basename>``. With
    ``host_paths`` every path is mounted at its own absolute host path
    (``/Users/foo/bar`` -> ``/Users/foo/bar``). No paths yields an empty
    mapping.

    Raises:
        ValueError: If two paths share the same basename (default mode), or a
            path would replace or hide a reserved container path
            (``host_paths`` mode).
    """
    hosts = list(dict.fromkeys(Path(path).resolve() for path in paths))
    if host_paths:
        return _host_path_mounts(hosts)
    if len(hosts) == 1:
        return {hosts[0]: WORKSPACE_MOUNT}
    names = Counter(host.name for host in hosts)
    if clashes := sorted(name for name, count in names.items() if count > 1):
        raise ValueError(
            f"Mounts must have distinct folder names, got duplicates: {', '.join(clashes)}."
        )
    return {host: f"{WORKSPACE_MOUNT}/{host.name}" for host in hosts}


def _host_path_mounts(hosts: Sequence[Path]) -> dict[Path, str]:
    """Mount every host path at the identical path inside the container.

    Raises:
        ValueError: If a path equals or contains a reserved container path.
    """
    for host in hosts:
        hidden = [path for path in RESERVED_PATHS if Path(path).is_relative_to(host)]
        if hidden:
            raise ValueError(
                f"Cannot mount '{host}' at its host path, it would hide "
                f"{', '.join(hidden)} inside the container."
            )
    return {host: str(host) for host in hosts}


def mount_workdir(mounts: Mapping[Path, str]) -> str:
    """Return the container working directory for ``mounts``.

    This is the deepest directory containing every mount (a mounted file
    counts as its parent directory), or ``/workspace`` without mounts.
    """
    dirs = [
        target if host.is_dir() else str(PurePosixPath(target).parent)
        for host, target in mounts.items()
    ]
    return os.path.commonpath(dirs) if dirs else WORKSPACE_MOUNT


def _volume_specs(
    mounts: Mapping[Path, str], *, include_pi_volume: bool
) -> list[str]:
    """Return ``source:target`` volume specs for a container run.

    Selection (which volumes to mount) is kept separate from the host
    workspace bind mounts.
    """
    binds = (f"{host}:{target}:rw,z" for host, target in mounts.items())
    named = (
        f"{name}:{target}"
        for name, target in VOLUME_MOUNTS.items()
        if include_pi_volume or name != PI_VOLUME
    )
    return [*binds, *named, *ANONYMOUS_VOLUME_OVERLAYS]


def valid_env_name(env: str) -> bool:
    """Return True if ``env`` is a usable environment / image-tag name."""
    return bool(ENV_NAME_RE.match(env))


def create_environment(env: str, *, base: str = BASE_ENV) -> Path:
    """Scaffold a new environment definition and return its Containerfile path.

    Args:
        env: Name of the environment to create.
        base: Existing image to inherit from (any built-in or user image).

    Raises:
        ValueError: If the name is invalid, the base is unknown, or the
            definition already exists.
    """
    if not valid_env_name(env):
        raise ValueError(
            f"Invalid environment name '{env}'. Use lowercase letters, digits, "
            "'.', '_' or '-' (must start with a letter or digit)."
        )
    if env in packaged_images():
        raise ValueError(f"'{env}' is a built-in image, pick another name.")
    if not environment_exists(base):
        raise ValueError(f"Unknown base image '{base}'.")
    containerfile = environment_context(env) / CONTAINERFILE
    if containerfile.exists():
        raise ValueError(f"Environment '{env}' already exists at {containerfile}.")
    containerfile.parent.mkdir(parents=True, exist_ok=True)
    containerfile.write_text(
        ENV_TEMPLATE.format(name=env, base=base, base_tag=image_tag(base))
    )
    return containerfile


def remove_environment(env: str, *, purge: bool = False, dryrun: bool = False) -> None:
    """Delete an environment definition; optionally remove its image too.

    Raises:
        ValueError: If the environment does not exist or is ``base``.
    """
    if env == BASE_ENV:
        raise ValueError("The 'base' environment cannot be removed.")
    context = environment_context(env)
    if not (context / CONTAINERFILE).is_file():
        raise ValueError(f"Unknown environment '{env}'.")
    if dryrun:
        _emit(["rm", "-rf", str(context)])
        if purge:
            _emit(["podman", "rmi", image_tag(env)])
        return
    shutil.rmtree(context)
    if purge:
        with podman_client() as client:
            if client.images.exists(image_tag(env)):
                client.images.remove(image_tag(env), force=True)


def run_container(
        mounts: Mapping[Path, str],
        command: Sequence[str],
        *,
        env: str = BASE_ENV,
        include_pi_volume: bool = True,
        workdir_arg: bool = False,
        tty: bool = True,
        dryrun: bool = False,
) -> int:
    """Launch a container, interactively or with piped stdin.

    Args:
        mounts: Host paths and their container targets, as returned by
            :func:`workspace_mounts`; may be empty. The working directory is
            derived from them (see :func:`mount_workdir`).
        command: Command (and args) to execute inside the container.
        env: Environment whose image (``aic:<env>``) to run.
        include_pi_volume: Whether to mount the ``pi-config`` volume.
        workdir_arg: If True, append ``.`` after the command (used by opencode).
        tty: Whether to allocate a TTY; False keeps stdin open for piping
            (``-i`` instead of ``-it``).
        dryrun: If True, print the ``podman run`` command instead of running it.

    Returns:
        The container process exit code.
    """
    specs = _volume_specs(mounts, include_pi_volume=include_pi_volume)
    volume_args = [arg for spec in specs for arg in ("--volume", spec)]
    workdir = ["--workdir", mount_workdir(mounts)]
    trailing = ["."] if workdir_arg else []

    cmd = [
        "podman", "run", *volume_args, *workdir,
        ("-it" if tty else "-i"), image_tag(env), *command, *trailing,
    ]
    if dryrun:
        _emit(cmd)
        return 0
    return subprocess.run(cmd).returncode
