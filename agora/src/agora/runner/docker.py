"""DockerRunner: one container per session.

Flow: `docker create` (image pinned by digest) → `docker cp` the session
bundle in as a tarball → `docker start -a -i`, whose stdio is the
ACP connection. The image's entrypoint (images/common/entrypoint.sh) unpacks
the bundle, hands it to the unprivileged `agent` user and execs the adapter.
On termination the harness's own records are copied out with `docker cp`
before the container is removed.

The workspace is either part of the bundle (a fresh checkout) or, when the
spawn named a directory (workspace.path), that host directory mounted at
the same path inside: the session works on it directly, as the directory's owner, and
its changes stay there.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

from ..spec import HARNESSES, MODULE_DOCKERFILE, Spec
from . import STREAM_LIMIT, RunHandle, Runner

log = logging.getLogger(__name__)

# The agora project directory: images/<harness>/Dockerfile and src/ (build context).
IMAGES_ROOT = Path(__file__).resolve().parents[3]

CONTAINER_WORKSPACE = "/workspace"
CONTAINER_HB = "/home/agent/.agora"
CONTAINER_BUNDLE = "/agora-bundle.tar"

# Enough for the entrypoint to unpack and chown the bundle, then drop to the
# agent user; everything else is dropped.
CAPS = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID")


class DockerError(RuntimeError):
    pass


async def _run(*args: str, check: bool = True, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env
    )
    out, err = await proc.communicate()
    if check and proc.returncode != 0:
        raise DockerError(f"{' '.join(args[:3])} … failed: {err.decode(errors='replace').strip()}")
    return proc.returncode or 0, out.decode(errors="replace").strip(), err.decode(errors="replace").strip()


def container_name(session_id: str) -> str:
    return f"agora-{session_id}"


def network_gateway(docker: str, network: str) -> str:
    """Create the session network if needed and return its gateway IP: the
    host's address on that network, where the broker listens for containers."""
    inspect = [docker, "network", "inspect", network, "--format", "{{(index .IPAM.Config 0).Gateway}}"]
    proc = subprocess.run(inspect, capture_output=True, text=True)
    if proc.returncode != 0:
        subprocess.run([docker, "network", "create", "--driver", "bridge", network], check=True, capture_output=True)
        proc = subprocess.run(inspect, capture_output=True, text=True, check=True)
    gateway = proc.stdout.strip()
    if not gateway:
        raise DockerError(f"docker network {network} has no gateway address")
    return gateway


def build_create_args(
    docker: str,
    session_id: str,
    spec: Spec,
    env: dict[str, str],
    network: str,
    owner: str = "",
    image: str | None = None,
    extra_secrets: tuple[str, ...] = (),
) -> list[str]:
    """The full `docker create` argv. Secret values never appear here: they
    are passed as `-e NAME` and taken from the docker CLI's environment."""
    name = container_name(session_id)
    lim = spec.limits
    args = [
        docker, "create",
        "--name", name,
        "--interactive",
        "--init",
        "--label", f"agora.session={session_id}",
        "--label", f"agora.module={spec.id}@{spec.version}",
        "--label", f"agora.owner={owner}",
        "--cap-drop", "ALL",
        *[a for cap in CAPS for a in ("--cap-add", cap)],
        "--security-opt", "no-new-privileges",
        "--pids-limit", str(lim.pids),
        "--workdir", spec.workspace.path or CONTAINER_WORKSPACE,
    ]
    if spec.workspace.path is not None:
        # at the same path as on the host, so absolute paths (git worktrees,
        # paths in messages) mean the same thing everywhere
        args += ["--mount", f"type=bind,source={spec.workspace.path},target={spec.workspace.path}",
                 "--env", f"AGORA_WORKSPACE_MOUNTED={spec.workspace.path}"]
    if lim.memory:
        args += ["--memory", lim.memory]
    if lim.cpus:
        args += ["--cpus", str(lim.cpus)]
    if spec.network.mode == "none":
        args += ["--network", "none"]
    else:
        args += ["--network", network, "--add-host", "host.docker.internal:host-gateway"]
        if spec.network.proxy:
            for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
                args += ["--env", f"{key}={spec.network.proxy}"]
            args += ["--env", "NO_PROXY=host.docker.internal", "--env", "no_proxy=host.docker.internal"]
    for key, value in sorted(env.items()):
        args += ["--env", f"{key}={value}"]
    for secret in [*spec.runtime.secrets, *(n for n in extra_secrets if n not in spec.runtime.secret_env)]:
        args += ["--env", secret]
    args += [image or spec.runtime.image or "", *spec.runtime.adapter]
    return args


def _mounted(path: str) -> dict[str, str]:
    """The handle's note of a mounted workspace, and the user the agent runs
    as there (the directory's owner; see the entrypoint)."""
    st = os.stat(path)
    return {"workspace_dir": path, "user": f"{st.st_uid}:{st.st_gid}"}


def pack_bundle(bundle: Path, dest: Path) -> None:
    """Tar the bundle so it unpacks at / as /workspace (unless the workspace is
    a mounted directory) and /home/agent/.agora."""
    with tarfile.open(dest, "w") as tar:
        if (bundle / "workspace").exists():
            tar.add(bundle / "workspace", arcname=CONTAINER_WORKSPACE.lstrip("/"))
        tar.add(bundle / "agora", arcname=CONTAINER_HB.lstrip("/"))


class DockerRunner(Runner):
    name = "docker"
    contained = True
    can_resume = True

    def __init__(
        self,
        broker_url: str,
        network: str = "agora-net",
        docker: str = "docker",
        keep_bundles: bool = False,
        owner: str = "",
        build_args: dict[str, str] | None = None,
        build_network: str | None = None,
        images_dir: Path | None = None,
    ):
        self.broker_url = broker_url
        self.network = network
        self.docker = docker
        self.keep_bundles = keep_bundles
        self.owner = owner  # label value identifying this broker's containers
        self.build_args = build_args or {}
        self.build_network = build_network
        self.images_dir = images_dir or IMAGES_ROOT
        self._network_ready = False
        self._image_lock = asyncio.Lock()

    async def ensure_image(self, spec: Spec) -> str:
        """The image ID the session runs in: the harness image, plus the
        module's own layer when the module has a Dockerfile (module_image)."""
        base = await self.harness_image(spec)
        if not (spec.module.directory / MODULE_DOCKERFILE).is_file():
            return base
        return await self.module_image(spec, base)

    async def module_image(self, spec: Spec, base: str) -> str:
        """The module's Dockerfile (next to plugin.json) built on the harness
        image, passed as the build argument BASE (`ARG BASE` / `FROM ${BASE}`);
        the build context is the module directory. Tagged by the base image and
        the module's files, so it is built once per version of either."""
        h = hashlib.sha256(base.encode())
        h.update(json.dumps(spec.module.files, sort_keys=True).encode())
        ref = f"agora/module-{spec.id}:{h.hexdigest()[:16]}"
        # FROM needs a name, not an image ID; the ID (above) keys the tag.
        base_ref = self._harness_ref(spec)
        async with self._image_lock:
            code, out, _ = await _run(self.docker, "image", "inspect", "--format", "{{.Id}}", ref, check=False)
            if code == 0 and out:
                return out
            d = spec.module.directory
            args = [self.docker, "build", "-q", "-f", str(d / MODULE_DOCKERFILE), "-t", ref, "--build-arg", f"BASE={base_ref}"]
            for k, v in sorted(self.build_args.items()):  # the place's (e.g. a proxy)
                if k != "BASE":
                    args += ["--build-arg", f"{k}={v}"]
            if self.build_network:
                args += ["--network", self.build_network]
            await _run(*args, str(d))
            _, out, _ = await _run(self.docker, "image", "inspect", "--format", "{{.Id}}", ref)
            return out

    @staticmethod
    def _harness_ref(spec: Spec) -> str:
        return spec.runtime.image or f"agora/{spec.runtime.harness}:{spec.runtime.version}"

    async def harness_image(self, spec: Spec) -> str:
        """The image ID for the module's harness at its version: a prebuilt
        image the place names (harnesses.<name>.image), else agora/<harness>:
        <version>, built from images/<harness>/Dockerfile when missing."""
        rt = spec.runtime
        ref = self._harness_ref(spec)
        async with self._image_lock:
            code, out, _ = await _run(self.docker, "image", "inspect", "--format", "{{.Id}}", ref, check=False)
            if code == 0 and out:
                return out
            if rt.image:
                raise DockerError(f"image {rt.image} for {rt.harness} is not present at this place")
            dockerfile = self.images_dir / "images" / rt.harness / "Dockerfile"
            if not dockerfile.is_file():
                raise DockerError(f"no image definition for harness {rt.harness} ({dockerfile})")
            args = [self.docker, "build", "-q", "-f", str(dockerfile), "-t", ref,
                    "--build-arg", f"{HARNESSES[rt.harness]['version_arg']}={rt.version}"]
            for k, v in sorted(self.build_args.items()):
                args += ["--build-arg", f"{k}={v}"]
            if self.build_network:
                args += ["--network", self.build_network]
            await _run(*args, str(self.images_dir))
            _, out, _ = await _run(self.docker, "image", "inspect", "--format", "{{.Id}}", ref)
            return out

    async def cleanup_orphans(self) -> list[str]:
        """Remove containers this broker left behind (e.g. after a crash)."""
        _, out, _ = await _run(
            self.docker, "ps", "-aq", "--filter", f"label=agora.owner={self.owner}", check=False
        )
        ids = out.split()
        if ids:
            await _run(self.docker, "rm", "-f", *ids, check=False)
        return ids

    def runtime_paths(self, bundle: Path) -> tuple[str, str]:
        return CONTAINER_WORKSPACE, CONTAINER_HB

    async def _ensure_network(self) -> None:
        if self._network_ready:
            return
        code, _, _ = await _run(self.docker, "network", "inspect", self.network, check=False)
        if code != 0:
            await _run(self.docker, "network", "create", "--driver", "bridge", self.network)
        self._network_ready = True

    async def start(self, session_id: str, spec: Spec, bundle: Path, env: dict[str, str], stderr_path: Path,
                    secrets: dict[str, str] | None = None) -> RunHandle:
        if spec.network.mode != "none":
            await self._ensure_network()
        image = await self.ensure_image(spec)
        name = container_name(session_id)
        tar_path = bundle.with_suffix(".tar")
        await asyncio.to_thread(pack_bundle, bundle, tar_path)
        secret_values = {**spec.runtime.secret_values(), **(secrets or {})}
        args = build_create_args(self.docker, session_id, spec, env, self.network, self.owner, image,
                                 extra_secrets=tuple(secrets or {}))
        # Secret values go only into the docker CLI's environment (`-e NAME`).
        await _run(*args, env={**os.environ, **secret_values})
        try:
            await _run(self.docker, "cp", str(tar_path), f"{name}:{CONTAINER_BUNDLE}")
            proc = await self._attach(name, stderr_path)
        except BaseException:  # including cancellation: never leave the container behind
            await asyncio.shield(_run(self.docker, "rm", "-f", name, check=False))
            raise
        finally:
            tar_path.unlink(missing_ok=True)
        return RunHandle(
            process=proc,
            workspace_path=spec.workspace.path or CONTAINER_WORKSPACE,
            agora_path=CONTAINER_HB,
            broker_url=self.broker_url,
            info={"runner": self.name, "container": name, "image": image,
                  "harness": f"{spec.runtime.harness}@{spec.runtime.version}", "bundle": str(bundle),
                  **(_mounted(spec.workspace.path) if spec.workspace.path is not None else {})},
        )

    async def _attach(self, name: str, stderr_path: Path) -> asyncio.subprocess.Process:
        """Start the container with its stdio attached: the ACP connection."""
        stderr = open(stderr_path, "ab")
        try:
            return await asyncio.create_subprocess_exec(
                self.docker, "start", "--attach", "--interactive", name,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr,
                limit=STREAM_LIMIT,
                env=os.environ.copy(),
            )
        finally:
            stderr.close()

    async def resume(self, handle: RunHandle, stderr_path: Path) -> RunHandle:
        # A stopped container keeps its files; the entrypoint unpacks the
        # bundle only on the first start.
        proc = await self._attach(handle.info["container"], stderr_path)
        return RunHandle(process=proc, workspace_path=handle.workspace_path, agora_path=handle.agora_path,
                         broker_url=handle.broker_url, info=handle.info)

    async def stop(self, handle: RunHandle, timeout: float = 10) -> None:
        name = handle.info["container"]
        if handle.process.stdin:
            try:
                handle.process.stdin.close()
            except Exception:
                pass
        await _run(self.docker, "stop", "--time", str(int(timeout)), name, check=False)
        try:
            await asyncio.wait_for(handle.process.wait(), timeout + 5)
        except asyncio.TimeoutError:
            handle.process.kill()

    async def collect(self, handle: RunHandle, record_subdir: str, dest: Path) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        code, _, _ = await _run(
            self.docker, "cp", f"{handle.info['container']}:{CONTAINER_HB}/{record_subdir}", str(dest), check=False
        )
        return code == 0

    async def snapshot_workspace(self, handle: RunHandle, dest: Path, subpath: str = "") -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if "workspace_dir" in handle.info:  # on the host already
            await asyncio.to_thread(shutil.copytree, Path(handle.info["workspace_dir"]) / subpath, dest, symlinks=True)
            return
        src = f"{CONTAINER_WORKSPACE}/{subpath}" if subpath else CONTAINER_WORKSPACE
        await _run(self.docker, "cp", f"{handle.info['container']}:{src}", str(dest))

    async def _exec(self, handle: RunHandle, argv: list[str], data: bytes | None = None) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            self.docker, "exec", "-i", "-u", handle.info.get("user", "agent"), "-w", handle.workspace_path, handle.info["container"], *argv,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate(data)
        if proc.returncode != 0:
            raise DockerError(f"{argv[0]} in the session failed: {err.decode(errors='replace').strip()}")
        return out

    async def read_file(self, handle: RunHandle, path: str) -> bytes:
        return await self._exec(handle, ["cat", "--", path])

    async def write_secret(self, handle: RunHandle, name: str, data: bytes) -> str:
        d = f"{CONTAINER_HB}/secrets"
        await self._exec(handle, ["sh", "-c", 'umask 077 && mkdir -p "$1" && cat > "$1/$2"', "sh", d, name], data)
        return f"{d}/{name}"

    async def destroy(self, handle: RunHandle) -> None:
        bundle = Path(handle.info["bundle"])
        if self.keep_bundles and "workspace_dir" not in handle.info:
            # the work lives in the container: copy its workspace back over the
            # bundle's starting copy before the container goes, for looking back
            tmp = bundle / "workspace.final"
            shutil.rmtree(tmp, ignore_errors=True)
            code, _, err = await _run(self.docker, "cp", f"{handle.info['container']}:{CONTAINER_WORKSPACE}", str(tmp), check=False)
            if code == 0:
                shutil.rmtree(bundle / "workspace", ignore_errors=True)
                tmp.rename(bundle / "workspace")
            else:
                log.warning("could not keep the workspace of %s: %s", handle.info["container"], err)
        await _run(self.docker, "rm", "-f", handle.info["container"], check=False)
        if not self.keep_bundles:
            shutil.rmtree(bundle, ignore_errors=True)
