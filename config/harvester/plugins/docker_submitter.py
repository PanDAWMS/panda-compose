"""
DockerSubmitter — Harvester submitter plugin that runs PanDA jobs inside Docker containers.

Each worker maps to one detached container. The image is resolved in priority order:
  1. job.jobParams["container_name"] — per-job image set by the submitter via
     job.container_name (mirrors PanDA's production container_name field); any
     leading "docker://" prefix is stripped for Docker SDK compatibility.
  2. containerImage queue config key — the site-level default (e.g. "alpine:latest").

The Docker socket path is configurable via the dockerSocket queue config key.
Job command is derived from jobSpec.jobParams fields "transformation" (executable)
and "jobPars" (argument string).

Each worker gets a per-worker output directory bind-mounted into the container
at /output. The user exec is wrapped so that it runs inside /output as the cwd;
any files the transformation writes to `.` land on the host and are visible to
the RucioStager after the container exits.

Input files (from jobParams["inFiles"], scope from jobParams["scopeIn"]) are
staged in by symlinking their on-RSE PFNs into the same /output directory
BEFORE the container starts. This works because the local dev RSE
(MOCK-POSIX) uses the deterministic `hash` layout under /tmp/rucio_rse which
is bind-mounted read-only into the worker container. The user's exec can then
reference the input LFN as a relative path.

The prun source sandbox (jobPars "-a jobO.<uuid>.tar.gz", uploaded by
PrunScript to the PanDA cache) is fetched from the pandaCacheBase queue
config key and extracted into the same /output directory before the
container starts, so the user's "-p" exec (e.g. "./payload.sh") has its
files available under /output.

Design notes: this plugin runs without a pilot (queue config
"truePilot": false), so it performs the sandbox staging that the runGen
transformation would do on a real worker node: it fetches the "-a"
archive from the PanDA cache and extracts it next to the "-p" exec.
The long-term plan is to migrate to the harvester-native
AuxExtractor/AnalysisAuxPreparator pipeline, or a real pilot — see
issue #55 ("DockerSubmitter: replace hand-rolled sandbox staging with
the harvester-native aux-input pipeline (or pilot mode)").

Queue config example:

    "submitter": {
        "name": "DockerSubmitter",
        "module": "docker_submitter",
        "containerImage": "alpine:latest",
        "dockerSocket": "unix:///var/run/docker.sock",
        "outputBaseDir": "/tmp/harvester_output",
        "rseBaseDir": "/tmp/rucio_rse",
        "pandaCacheBase": "http://panda-server:80/cache"
    }
"""

import hashlib
import os
import shlex
import socket
import stat
import tarfile
import tempfile
import urllib.request
import uuid
from contextlib import suppress

import docker as docker_module
from pandaharvester.harvestercore import core_utils
from pandaharvester.harvestercore.plugin_base import PluginBase

baseLogger = core_utils.setup_logger("docker_submitter")


def _rucio_deterministic_pfn(scope, name):
    """Compute the deterministic PFN path (relative to the RSE root) that Rucio
    uses for the given `scope:name`.  Matches Rucio's default
    `RSEDeterministicTranslation` with the `hash` algorithm:

        <scope>/<md5[0:2]>/<md5[2:4]>/<name>

    Rucio maps the scope's dots to directory separators (scope "group.daq"
    lands at group/daq/...), so the same substitution is applied here.
    """
    digest = hashlib.md5(f"{scope}:{name}".encode("utf-8")).hexdigest()
    scope_dir = scope.replace(".", "/")
    return os.path.join(scope_dir, digest[0:2], digest[2:4], name)


class DockerSubmitter(PluginBase):
    def __init__(self, **kwarg):
        self.containerImage = "alpine:latest"
        self.dockerSocket = "unix:///var/run/docker.sock"
        # Host-side directory where per-worker output subdirs are created. Must
        # also be mounted into the harvester container at the same path so that
        # RucioStager can read the files back.
        self.outputBaseDir = "/tmp/harvester_output"
        # Host-side directory holding the MOCK-POSIX RSE bytes. Bind-mounted
        # into the worker at the same path (rw) when present: input LFNs
        # (staged in as symlinks) resolve, and the in-worker rucio storage
        # plugin writes its uploads directly into the RSE over the 'file://'
        # protocol, which needs write access. Skipped when the directory does
        # not exist, so a plain install without Rucio still works.
        self.rseBaseDir = "/tmp/rucio_rse"
        # Base URL of the PanDA cache (httpd Alias /cache/ -> pandacache/).
        # Used to fetch the prun sandbox referenced by the job's "-a <name>"
        # jobPars entry. Must be a URL reachable from the harvester container;
        # the default follows the compose-internal panda-server hostname.
        self.pandaCacheBase = "http://panda-server:80/cache"
        # Docker network the worker containers join, so compose-internal
        # hostnames (e.g. 'rucio' in the rucio client config) resolve inside
        # the worker. Empty (default): attach workers to one of this
        # container's own networks (resolved via the docker daemon), which is
        # correct regardless of how the compose project was named (-p, a
        # compose 'name:', or the checkout directory name). Set explicitly
        # (e.g. 'bridge' for the docker default) to override.
        self.workerNetwork = ""
        # Bind the rucio client config into workers. Only jobs that talk to
        # Rucio themselves (e.g. a snakemake worker using the rucio storage
        # plugin) need it — stage-out is done by the in-harvester RucioStager
        # with its own config. Set to False on queues that never run such
        # jobs; resolution failures warn and skip the mount rather than
        # failing the worker.
        self.mountRucioConfig = True
        PluginBase.__init__(self, **kwarg)

    def _resolve_image(self, job, wLog):
        """Return the Docker image to use for this job."""
        per_job = job.jobParams.get("container_name", "").strip() if job else ""
        if per_job:
            image = per_job.removeprefix("docker://")
            wLog.debug(f"using per-job container image={image} (from container_name)")
        else:
            image = self.containerImage
            wLog.debug(f"using queue default container image={image}")
        return image

    def _build_command(self, job, wLog):
        """Return the argv the container should run, plus the user's exec_str.

        The exec_str is what the user asked for (e.g. "echo hello > out.txt");
        argv is what actually runs in the container (typically ["sh", "-c",
        "cd /output && <exec_str>"]).

        Placeholders in the user's exec are expanded to real filenames:
        - `%IN` — comma-separated list of input LFN basenames (as seen inside
          the container, since we symlink each input LFN into /output).
        - `%IN[0]`, `%IN[1]`, ... — individual input LFNs.
        - `%OUT` is intentionally NOT expanded (the ATLAS convention needs
          extra bookkeeping and prun handles it upstream via `--outputs`).
        """
        if not job:
            return ["sh", "-c", "echo 'no job spec available'"], ""

        exec_str = self._get_exec_str(job, wLog)

        # Expand %IN placeholders using the same LFN list we symlinked in.
        in_files_str = (job.jobParams.get("inFiles") or "").strip()
        in_lfns = [x for x in in_files_str.split(",") if x]
        if in_lfns:
            # Indexed forms first so they're not swallowed by the generic %IN.
            for i, lfn in enumerate(in_lfns):
                exec_str = exec_str.replace(f"%IN[{i}]", lfn)
            exec_str = exec_str.replace("%IN", ",".join(in_lfns))
            wLog.debug(f"expanded %IN placeholders; final exec_str={exec_str!r}")

        # Wrap so the user command runs inside /output. Any file it writes to
        # `.` (or bare "out.txt") lands in the shared volume.
        wrapped = f"cd /output && {{ {exec_str}; }}"
        return ["sh", "-c", wrapped], exec_str

    def _stage_in_inputs(self, job, worker_output_host, wLog):
        """Symlink each input LFN's on-RSE bytes into the worker's output dir.

        Uses jobParams["inFiles"] (comma-separated LFNs) and
        jobParams["scopeIn"] (single scope for now — good enough for the local
        dev stack; JEDI may in future emit "scope1,scope2" for multi-scope
        inputs, in which case we split & zip).

        On the host, the RSE bytes live at
            <rseBaseDir>/<scope>/<hh>/<hh>/<lfn>
        Symlinks are placed at
            <worker_output_host>/<lfn>
        so the container sees them at /output/<lfn>.
        """
        if not job:
            return
        params = job.jobParams or {}
        in_files_str = params.get("inFiles") or ""
        if not in_files_str:
            return
        lfns = [x for x in in_files_str.split(",") if x]
        scopes_raw = params.get("scopeIn") or ""
        scopes = [x for x in scopes_raw.split(",") if x]
        # If we got fewer scopes than LFNs, broadcast the first (or default).
        default_scope = scopes[0] if scopes else "mock"
        scope_for = lambda i: scopes[i] if i < len(scopes) else default_scope

        for i, lfn in enumerate(lfns):
            scope = scope_for(i)
            pfn_rel = _rucio_deterministic_pfn(scope, lfn)
            src = os.path.join(self.rseBaseDir, pfn_rel)
            dst = os.path.join(worker_output_host, lfn)
            if not os.path.exists(src):
                wLog.warning(f"input LFN {scope}:{lfn} not found on RSE at {src}; skipping symlink")
                continue
            if os.path.lexists(dst):
                try:
                    os.remove(dst)
                except OSError as exc:
                    # stale symlink from a previous worker run — safe to replace
                    wLog.debug(f"could not remove stale {dst}: {exc}")
            try:
                os.symlink(src, dst)
                wLog.debug(f"staged input {scope}:{lfn} -> {dst} (via symlink to {src})")
            except OSError as exc:
                wLog.warning(f"could not symlink {src} to {dst}: {exc}")

    def _get_exec_str(self, job, wLog):
        """Return the user's exec string for this job.

        URL transformations (e.g. http://.../runGen-XX-XX-XX) are not
        executable inside the container, so the user's actual exec string
        is taken from the -p flag of jobPars (URL-encoded).

        Otherwise (simple transformation, e.g. "sh") the exec is
        <transformation> <jobPars>.
        """
        if not job:
            return "echo 'no job spec available'"
        transformation = job.jobParams.get("transformation", "sh")
        job_pars = job.jobParams.get("jobPars", "")

        if transformation.startswith(("http://", "https://")):
            from urllib.parse import unquote_plus

            exec_str = ""
            parts = shlex.split(job_pars) if job_pars else []
            for i, p in enumerate(parts):
                if p == "-p" and i + 1 < len(parts):
                    exec_str = unquote_plus(parts[i + 1])
                    break
            if not exec_str and "--run_id" in parts:
                # iDDS prompt-wrapper jobs (run_prompt_wrapper): the worker
                # container runs the wrapper binary, which pulls the payload
                # for --run_id from the message broker / iDDS REST. Delegate
                # the whole jobPars to the transformation as the command.
                wrapper = transformation.rsplit("/", 1)[-1] or "run_prompt_wrapper"
                exec_str = f"{wrapper} {job_pars}"
                wLog.debug(f"prompt-wrapper transformation; exec_str={exec_str!r}")
                return exec_str
            if not exec_str:
                # Genuinely malformed runGen-style job: fail loudly instead
                # of the old silent `echo 'no exec string found in jobPars'`.
                raise RuntimeError(
                    f"URL transformation {transformation!r} but no -p exec string in jobPars "
                    f"(jobPars={job_pars!r}); refusing to run a no-op"
                )
            wLog.debug(f"URL transformation; extracted exec_str={exec_str!r}")
            return exec_str

        if job_pars:
            # Reconstruct a shell string: <trans> <arg1> <arg2> ...
            return transformation + " " + job_pars
        return transformation

    def _get_sandbox_name(self, job, wLog):
        """Return the prun sandbox archive name from the job's "-a <name>"
        jobPars entry, or None when the job carries no sandbox.

        The uploaded source archive is referenced in jobParameters as
        "-a <name>"; the archive is fetched from the PanDA cache and
        extracted before the container runs the "-p" exec.
        """
        if not job:
            return None
        job_pars = (job.jobParams or {}).get("jobPars", "") or ""
        try:
            parts = shlex.split(job_pars)
        except ValueError:
            wLog.warning(f"could not shlex-split jobPars for sandbox lookup: {job_pars!r}")
            return None
        for i, p in enumerate(parts):
            if p == "-a" and i + 1 < len(parts):
                return parts[i + 1]
        return None

    def _stage_in_sandbox(self, job, worker_output_host, wLog):
        """Fetch the prun sandbox from the PanDA cache and extract it into the
        worker's output dir so the container sees its files under /output.

        Best-effort: a missing or unreachable sandbox logs a warning and
        the job fails at exec time.
        """
        archive_name = self._get_sandbox_name(job, wLog)
        if not archive_name:
            wLog.debug("no -a sandbox in jobPars; skipping sandbox stage-in")
            return
        # Only accept a bare filename: the value comes from the task's
        # jobParameters and must never turn into an arbitrary URL/path fetch.
        if "/" in archive_name or archive_name.startswith(("http://", "https://")):
            wLog.warning(f"unexpected sandbox name {archive_name!r}; skipping sandbox stage-in")
            return
        url = f"{self.pandaCacheBase.rstrip('/')}/{archive_name}"
        tmp_path = None
        try:
            wLog.debug(f"fetching sandbox {url}")
            with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
                tmp_path = tmp.name
                with urllib.request.urlopen(url, timeout=60) as resp:
                    tmp.write(resp.read())
            with tarfile.open(tmp_path) as tar:
                # filter= guards against path traversal outside the dest
                # (Python >= 3.12 default; explicit for older versions).
                try:
                    tar.extractall(worker_output_host, filter="data")
                except TypeError:
                    # Python < 3.11.4 has no filter kwarg
                    tar.extractall(worker_output_host)
            wLog.debug(f"extracted sandbox {archive_name} into {worker_output_host}")
            # Ensure the exec is executable even if the archive does not
            # carry the exec bit.
            self._chmod_exec_script(job, worker_output_host, wLog)
        except Exception as exc:
            wLog.warning(f"failed to stage in sandbox {archive_name} from {url}: {exc}")
        finally:
            if tmp_path:
                # Cleanup is best-effort; the temp file may be gone already.
                with suppress(OSError):
                    os.unlink(tmp_path)

    def _chmod_exec_script(self, job, worker_output_host, wLog):
        """Ensure the exec named by "-p" is executable after extraction.

        Best-effort: ensures exec works even when the archive does not
        carry the exec bit. The first token of "-p" is chmodded only when
        it is a plain relative path present in the output dir; absolute
        paths, URLs, and variable assignments are skipped, and traversal
        is refused.
        """
        exec_str = self._get_exec_str(job, wLog)
        tokens = exec_str.split()
        if not tokens:
            return
        script = tokens[0]
        # Skip tokens that cannot be a sandbox file: absolute paths and
        # URLs point outside /output, "-*" are flags, "*=*" are variable
        # assignments, and builtins (echo, sh, ...) are not files at all
        # (caught by the isfile check below).
        if script.startswith(("/", "-")) or "://" in script or "=" in script:
            return
        # Normalize "./payload.sh" -> "payload.sh"; refuse traversal.
        script = os.path.normpath(script)
        if script == "." or script.startswith(".."):
            return
        path = os.path.join(worker_output_host, script)
        if not os.path.isfile(path):
            # The exec may reference a file that the payload itself will
            # generate, or an interpreter (e.g. "sh script.sh"); nothing
            # to do.
            return
        try:
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            wLog.debug(f"chmod +x {path}")
        except OSError as exc:
            wLog.warning(f"could not chmod +x {path}: {exc}")

    def submit_workers(self, workspec_list):
        tmpLog = self.make_logger(baseLogger, method_name="submit_workers")
        tmpLog.debug(f"start nWorkers={len(workspec_list)}")

        try:
            client = docker_module.DockerClient(base_url=self.dockerSocket)
        except Exception as exc:
            err = f"Failed to connect to Docker daemon at {self.dockerSocket}: {exc}"
            tmpLog.error(err)
            return [(False, err)] * len(workspec_list)

        # Inspect this container once: its Mounts give the host-side sources
        # of our own binds (the daemon reports host-absolute paths, which is
        # what new bind mounts need), and its Networks give the compose
        # network to attach workers to. Absent/failed inspect degrades
        # gracefully below (no rucio config mount, default docker network).
        own_attrs = None
        try:
            own_attrs = client.containers.get(socket.gethostname()).attrs
        except Exception as exc:
            tmpLog.warning(
                f"could not inspect this container via the daemon: {exc}; "
                "workers will start without the rucio config mount and on "
                "the default docker network"
            )

        retList = []
        for workSpec in workspec_list:
            wLog = self.make_logger(baseLogger, f"workerID={workSpec.workerID}", method_name="submit_workers")
            try:
                jobspec_list = workSpec.get_jobspec_list()
                job = jobspec_list[0] if jobspec_list else None

                command, exec_str = self._build_command(job, wLog)
                image = self._resolve_image(job, wLog)

                # Per-worker output directory on the host. Both this container's
                # process (via bind mount) and the harvester container (which
                # also mounts outputBaseDir) can read/write it.
                worker_output_host = os.path.join(self.outputBaseDir, f"worker-{workSpec.workerID}")
                os.makedirs(worker_output_host, exist_ok=True)
                os.chmod(worker_output_host, 0o777)  # let non-root user containers write

                # Stage inputs BEFORE launching the container.
                self._stage_in_inputs(job, worker_output_host, wLog)
                # Stage the prun sandbox (-a jobO.*.tar.gz) the same way, so
                # the user's "./payload.sh" (from -p) actually exists in /output.
                self._stage_in_sandbox(job, worker_output_host, wLog)

                # Record the output dir on the workspec for the stager. workAttributes
                # is a JSON blob persisted with the worker row.
                with suppress(Exception):
                    workSpec.set_work_params({"outputHostDir": worker_output_host})

                container_name = f"harvester-worker-{workSpec.workerID}-{uuid.uuid4().hex[:8]}"

                # Always mount the per-worker output dir at /output. Optionally
                # add a read-only RSE mount so that the input symlinks placed
                # by _stage_in_inputs resolve inside the container. The mount
                # is skipped when rseBaseDir does not exist on the host, so
                # panda-compose still starts cleanly on a plain (no-Rucio)
                # install.
                volumes = {
                    worker_output_host: {"bind": "/output", "mode": "rw"},
                }
                if os.path.isdir(self.rseBaseDir):
                    volumes[self.rseBaseDir] = {"bind": self.rseBaseDir, "mode": "rw"}
                    rse_mount_desc = f"rse_mount={self.rseBaseDir}:{self.rseBaseDir}:rw"
                else:
                    rse_mount_desc = f"rse_mount=disabled ({self.rseBaseDir} not present)"
                # Resolve the network to attach the worker to. Default: one of
                # this container's own networks — workers then sit next to the
                # harvester on the compose network, so compose-internal
                # hostnames (e.g. 'rucio') resolve inside the worker, and the
                # setup stays correct under -p/--project-name, a compose
                # 'name:', or a directory-derived project name. The
                # workerNetwork queue-config key overrides (e.g. '' for the
                # default docker network); if the inspect failed, fall back to
                # the docker default (workers can still resolve via any
                # host-published ports).
                network = self.workerNetwork or "bridge"
                if not self.workerNetwork and own_attrs:
                    own_networks = list(own_attrs["NetworkSettings"]["Networks"])
                    if own_networks:
                        network = own_networks[0]
                        if len(own_networks) > 1:
                            wLog.warning(
                                f"this container is attached to multiple networks "
                                f"{own_networks}; attaching workers to {network}"
                            )
                network_desc = f"network={network}"

                # Optionally bind the rucio client config so in-container jobs
                # that talk to Rucio themselves (e.g. snakemake with the rucio
                # storage plugin) can reach the server. The docker daemon
                # resolves bind sources in the host namespace, where the
                # container's /opt/rucio/etc/rucio.cfg is not a usable path,
                # so take the Source of our own mount entry bound at
                # RUCIO_CONFIG — the daemon reports the host-absolute path.
                # Only jobs that use Rucio need this (stage-out runs in the
                # harvester via RucioStager), so a resolution failure warns
                # and skips the mount instead of failing the worker; the
                # affected job then fails in-container with rucio's
                # missing-config error, with this warning as the breadcrumb.
                # Queues that never run rucio-touching jobs can turn the mount
                # off entirely via mountRucioConfig.
                worker_env = {}
                rucio_mount_desc = "rucio_mount=disabled (mountRucioConfig off)"
                if self.mountRucioConfig:
                    rucio_cfg = os.environ.get("RUCIO_CONFIG", "/opt/rucio/etc/rucio.cfg")
                    host_rucio_cfg = None
                    if own_attrs:
                        for mount in own_attrs.get("Mounts", []):
                            if mount.get("Destination") == rucio_cfg:
                                host_rucio_cfg = mount.get("Source")
                                break
                    if host_rucio_cfg:
                        # Invariant: the worker's RUCIO_CONFIG must equal the
                        # bind target — the same `rucio_cfg` value is used for
                        # both, so the env var can never point at a path that
                        # was not mounted.
                        volumes[host_rucio_cfg] = {
                            "bind": rucio_cfg,
                            "mode": "ro",
                        }
                        worker_env["RUCIO_HOME"] = os.environ.get("RUCIO_HOME", "/opt/rucio")
                        worker_env["RUCIO_CONFIG"] = rucio_cfg
                        rucio_mount_desc = f"rucio_cfg={host_rucio_cfg}"
                    else:
                        wLog.warning(
                            f"could not resolve the host path of the rucio client "
                            f"config (RUCIO_CONFIG={rucio_cfg}); starting the worker "
                            "without it — jobs that talk to Rucio will fail in-container"
                        )
                        rucio_mount_desc = "rucio_mount=skipped (resolution failed)"
                wLog.debug(
                    f"running container image={image} command={command} "
                    f"output_mount={worker_output_host}:/output {rse_mount_desc} "
                    f"{rucio_mount_desc} {network_desc}"
                )

                container = client.containers.run(
                    image,
                    command=command,
                    name=container_name,
                    detach=True,
                    remove=False,
                    volumes=volumes,
                    working_dir="/output",
                    network=network,
                    environment=worker_env,
                )
                workSpec.batchID = container.id
                wLog.debug(f"started container id={container.id[:12]}")
                retList.append((True, ""))
            except Exception as exc:
                err = f"Failed to start container for workerID={workSpec.workerID}: {exc}"
                wLog.error(err)
                retList.append((False, err))

        with suppress(Exception):
            client.close()

        tmpLog.debug("done")
        return retList
