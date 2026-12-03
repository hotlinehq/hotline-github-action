"""The proxy's config, written from the action's inputs."""

from .common import ADMIN_PORT, INTERCEPT_PORT, PROXY_PORT, QUEUE_FOLDER, RUNNER_PASSTHROUGH

# room on disk for each exporter's queue when the collector cannot keep up
QUEUE_DISK = "256MiB"


def _abspath(value):
    # spec files are read from the workspace, mounted at /workspace
    if not isinstance(value, str) or value.startswith("/"):
        return value
    return "/workspace/" + (value[2:] if value.startswith("./") else value)


def base_labels(env, region, public_ip, image_digest):
    """Labels on every exporter, with standard OpenTelemetry names where they exist."""
    labels = {
        "cicd.pipeline.name": env.get("GITHUB_WORKFLOW", ""),
        "cicd.pipeline.task.name": env.get("GITHUB_JOB", ""),
        "cicd.pipeline.run.id": env.get("GITHUB_RUN_ID", ""),
        "vcs.repository.name": env.get("GITHUB_REPOSITORY", ""),
        # on a pull request GITHUB_REF_NAME is the merge ref, such as 119/merge
        "vcs.ref.head.name": env.get("GITHUB_HEAD_REF") or env.get("GITHUB_REF_NAME", ""),
        "hotline.ci.run_attempt": env.get("GITHUB_RUN_ATTEMPT", ""),
        "hotline.ci.event": env.get("GITHUB_EVENT_NAME", ""),
        "os.type": "linux",
        "host.name": env.get("RUNNER_NAME", ""),
        "hotline.runner.environment": env.get("RUNNER_ENVIRONMENT", ""),
        "cloud.region": region,
        "hotline.runner.public_ip": public_ip,
        "hotline.proxy.image": image_digest,
    }
    return {k: v for k, v in labels.items() if v != ""}


def own_labels(exporters):
    """Endpoints of the exporters that set their own labels (resource)."""
    return [entry["otlp"].get("endpoint", "") for entry in exporters or []
            if isinstance(entry.get("otlp"), dict) and entry["otlp"].get("resource")]


def build(*, exporters, apis, labels, extra_labels, passthrough, ech_relay,
          integration, mode, record_urls=False, batch_authority=False):
    exporters = exporters or []
    apis = apis or {}
    # the port the firewall sends secure calls to: it signs a certificate for each site with the ci issuer
    transparent = {"cert": "ci", "integration": integration}
    transparent["passthrough"] = RUNNER_PASSTHROUGH + [h for h in (passthrough or []) if h not in RUNNER_PASSTHROUGH]
    if ech_relay:
        transparent["ech"] = {"relay": ech_relay}
    # the forward proxy port: plain calls the firewall redirects, and in env mode the apps' CONNECT
    apps = {"address": f"tcp://127.0.0.1:{PROXY_PORT}"}
    if mode == "env":
        apps["connect"] = {"cert": "ci"}
    listeners = {
        "apps": apps,
        "firewall": {"address": f"tcp://127.0.0.1:{INTERCEPT_PORT}", "transparent": transparent},
    }

    # The proxy sends the same labels to every exporter and refuses labels set
    # on one exporter. An exporter's own labels move into the shared ones:
    # ours, then the labels input, then each exporter's in order, the later winning.
    shared = {**labels, **(extra_labels or {})}
    out_exporters = []
    for index, entry in enumerate(exporters):
        entry = dict(entry)
        if isinstance(entry.get("otlp"), dict):
            otlp = dict(entry["otlp"])
            shared.update(otlp.pop("resource", None) or {})
            # the proxy refuses an OTLP exporter without a disk queue; each
            # gets its own folder on the one mount the proxy can write
            if "queueFolder" not in otlp and "queueDisk" not in otlp:
                otlp["queueFolder"] = f"{QUEUE_FOLDER}/{index}"
                otlp["queueDisk"] = QUEUE_DISK
            entry["otlp"] = otlp
        out_exporters.append(entry)

    out_apis = {}
    for name, api in apis.items():
        api = dict(api)
        api.setdefault("checks", [])  # minimal: the route only, so bodies are never read
        if "spec" in api:
            api["spec"] = _abspath(api["spec"])
        if "overlays" in api:
            api["overlays"] = [_abspath(o) for o in api["overlays"]]
        out_apis[name] = api

    main = {"id": integration}
    if out_apis:
        main["apis"] = sorted(out_apis)
    # plain calls sent here by the redirect must go out as plain; this entry is
    # also the default for the setting that puts the address on minimal records
    not_passed = {"id": "not-passed", "tlsOrigination": False}
    if record_urls:
        not_passed["urlFull"] = True
    certs = {"ci": {"cert": "/etc/hotline/ci/ca.crt", "key": "/etc/hotline/ci/ca.key"}}
    extra = {}
    if batch_authority:
        # the proxy's hourly signing keys are signed by this authority, so
        # verify can lead each batch back to a root the user trusts
        certs["batch-authority"] = {"cert": "/etc/hotline/ci/batch-authority.crt",
                                    "key": "/etc/hotline/ci/batch-authority.key"}
        extra["ledger"] = {"signing": {"cert": "batch-authority"}}
    return {
        "admin": {"address": f"tcp://127.0.0.1:{ADMIN_PORT}"},
        "certs": certs,
        "listeners": listeners,
        "exporters": out_exporters,
        "records": {"transform": [{"labels": shared}]},
        "apis": out_apis,
        "integrations": [main, not_passed],
        **extra,
    }


def env_names(config):
    """Names of the variables the config reads, as { env: NAME }."""
    names = set()

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("env"), str):
                names.add(node["env"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(config)
    return sorted(names)
