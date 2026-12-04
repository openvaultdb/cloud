#!/usr/bin/env python3
"""Reviewed Go gateway rollout controller. Runs only from explicit deployment workflow.
Origin/proxy secret values are never fetched: pinned references go to Cloud Run.
First-bootstrap CAS uses an existing ephemeral OAuth credential only in memory.
"""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import time

SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
BINDING = re.compile(r"[a-zA-Z0-9_-]+:[1-9][0-9]*")


def cloud(*args):
    # Regional domain mappings are available only on the beta release track.
    # Keep ordinary service/revision commands on their existing stable track.
    track = ["beta"] if args[:2] == ("run", "domain-mappings") else []
    return json.loads(subprocess.check_output(["gcloud", *track, *args, "--project="+os.environ["PROJECT_ID"], "--region="+os.environ["REGION"], "--format=json"], text=True))


def require_current_main(sha):
    output = subprocess.check_output(["git", "ls-remote", "origin", "refs/heads/main"], text=True)
    fields = output.split()
    if fields != [sha, "refs/heads/main"]:
        raise RuntimeError("candidate is no longer authoritative main")


# Cloud Run records the platform manifest digest on a revision. When the pushed
# tag is an image index (Buildx provenance/SBOM attestations, or several
# platforms), the captured digest names the index, the revision names the
# amd64 manifest inside it, and the identity comparison can never hold
# (openvaultdb/cloud#84). The controller refuses an index instead of choosing a
# manifest from it, so the captured digest, the verified-image receipt and the
# created revision always name the same single, content-addressed manifest.
SINGLE_MANIFEST_TYPES = ("application/vnd.docker.distribution.manifest.v2+json", "application/vnd.oci.image.manifest.v1+json")
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST_LIMIT = 4*1024*1024
REPOSITORY = re.compile(r"([a-z0-9-]+(?:\.[a-z0-9-]+)+)/([a-z0-9]+(?:[._/-][a-z0-9]+)*)")


def fetch_manifest(repository, digest):
    """GET the stored manifest bytes by digest; the token stays in memory."""
    match = REPOSITORY.fullmatch(repository)
    if not match or not DIGEST.fullmatch(digest):
        raise RuntimeError("invalid candidate image repository or digest")
    host, path = match.groups()
    token = ""
    connection = None
    try:
        auth = subprocess.run(["gcloud", "auth", "print-access-token"], capture_output=True, text=True, timeout=30)
        token = auth.stdout.strip() if auth.returncode == 0 else ""
        if not token or len(token) > 8192 or any(c.isspace() for c in token):
            raise RuntimeError("candidate manifest authentication failed")
        connection = http.client.HTTPSConnection(host, timeout=30)
        connection.request("GET", "/v2/"+path+"/manifests/"+digest, headers={"Authorization": "Bearer "+token, "Accept": ", ".join(SINGLE_MANIFEST_TYPES+INDEX_TYPES)})
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("candidate manifest HTTP"+str(response.status))
        raw = response.read(MANIFEST_LIMIT+1)
        if len(raw) > MANIFEST_LIMIT:
            raise RuntimeError("candidate manifest capacity")
        return response.getheader("Content-Type", ""), raw
    except RuntimeError:
        raise
    except Exception:
        raise RuntimeError("candidate manifest transport/auth/response failed") from None
    finally:
        token = ""
        if connection:
            connection.close()


def require_single_manifest(repository, digest):
    """Prove that digest names one image manifest, not an index; fail closed."""
    content_type, raw = fetch_manifest(repository, digest)
    if "sha256:"+hashlib.sha256(raw).hexdigest() != digest:
        raise RuntimeError("candidate manifest bytes do not match the captured digest")
    try:
        manifest = json.loads(raw)
    except ValueError:
        raise RuntimeError("candidate manifest is not JSON") from None
    if not isinstance(manifest, dict):
        raise RuntimeError("candidate manifest is not a JSON object")
    content_type = content_type.split(";", 1)[0].strip()
    media_type = manifest.get("mediaType") or content_type
    if media_type in INDEX_TYPES or content_type in INDEX_TYPES or "manifests" in manifest:
        raise RuntimeError("candidate digest "+digest+" is an image index, not a single image manifest; Cloud Run would record a different "
                           "(platform manifest) digest, so its identity cannot be proved. Rebuild with "
                           "docker build --platform=linux/amd64 --provenance=false --sbom=false")
    if media_type not in SINGLE_MANIFEST_TYPES or (content_type and content_type != media_type):
        raise RuntimeError("candidate manifest has unsupported media type")
    if manifest.get("schemaVersion") != 2 or not isinstance(manifest.get("config"), dict) or not isinstance(manifest.get("layers"), list) or not manifest["layers"]:
        raise RuntimeError("candidate manifest is not a single image manifest")


def identity(name):
    revision = cloud("run", "revisions", "describe", name)
    status = revision.get("status", {})
    digest = status.get("imageDigest", "")
    sha = revision.get("metadata", {}).get("labels", {}).get("source-sha", "")
    if "@sha256:" not in digest or not SHA.fullmatch(sha):
        raise RuntimeError("revision lacks immutable image/source identity")
    return {"revision": name, "image": digest, "sourceSha": sha}


# The startup probe waits for the native PostgreSQL DemoDB mounts. The Go
# gateway admits exactly this path without the edge credential and reports
# ready once the six editions have settled, or after OVDB_STARTUP_PROBE_BUDGET
# (default 30 s, at most 50 s; see server/startup_probe.go for why it is short).
# The configured window is 5 s x 12 = 60 s: the 50 s maximum budget plus Go
# start-up and one probe period fit inside it. Cloud Run allows up to 600 s;
# the window is kept short on purpose, because requests held during startup
# fail with 429 long before that.
STARTUP_PATH = "/healthz/startup"
STARTUP_PROBE_SPEC = {"httpGet": {"path": STARTUP_PATH, "port": 8080}, "periodSeconds": 5, "timeoutSeconds": 1, "failureThreshold": 12}
STARTUP_PROBE = "httpGet.path={},httpGet.port={},periodSeconds={},timeoutSeconds={},failureThreshold={}".format(
    STARTUP_PATH, 8080, STARTUP_PROBE_SPEC["periodSeconds"], STARTUP_PROBE_SPEC["timeoutSeconds"], STARTUP_PROBE_SPEC["failureThreshold"])
# Cloud Run's defaults for probe fields a revision description may omit.
PROBE_DEFAULTS = {"periodSeconds": 10, "timeoutSeconds": 1, "failureThreshold": 3}


def startup_probe_ok(probe, candidate):
    if "grpc" in probe:
        return False
    if "httpGet" in probe:
        # Cloud Run may omit the port when it is the single serving port, which
        # the caller pins to 8080.
        get = probe["httpGet"]
        if "tcpSocket" in probe or get.get("path") != STARTUP_PATH or get.get("port", 8080) != 8080 or get.get("httpHeaders"):
            return False
        return all(probe.get(key, PROBE_DEFAULTS[key]) == STARTUP_PROBE_SPEC[key] for key in PROBE_DEFAULTS)
    # Only the accepted secure rollback revision may predate the HTTP probe and
    # carry the TCP one; a new candidate must have the pinned HTTP probe.
    return not candidate and probe.get("tcpSocket") == {"port": 8080}


def check_probes(container, require_startup, candidate=False):
    # Liveness/readiness HTTP or gRPC probes cannot satisfy the mandatory edge
    # credential. Do not silently remove an operator's health policy.
    if container.get("livenessProbe") or container.get("readinessProbe"):
        raise RuntimeError("unsupported inherited liveness/readiness probe; review before deployment")
    if require_startup:
        if not startup_probe_ok(container.get("startupProbe", {}), candidate):
            raise RuntimeError("revision requires the pinned HTTP or legacy TCP startup probe on serving port 8080")
        ports = container.get("ports", [])
        if len(ports) != 1 or ports[0].get("containerPort") != 8080 or ports[0].get("name", "http1") != "http1":
            raise RuntimeError("revision serving port differs from pinned startup probe")


def single_container(spec):
    containers = spec.get("containers", [])
    if len(containers) != 1:
        raise RuntimeError("exactly one gateway container required")
    return containers[0]


def retained_origin(proof, service):
    from urllib.parse import urlsplit
    value = os.environ["OVDB_DEFAULT_ORIGIN_URL"]
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.run\.app", url.hostname) or url.netloc != url.hostname or url.path or url.query or url.fragment or value != "https://"+url.hostname:
        raise RuntimeError("invalid retained default origin URL")
    expected = {"project": os.environ["PROJECT_ID"], "region": os.environ["REGION"], "service": service, "defaultUrl": value}
    if proof.get("originIdentity") != expected:
        raise RuntimeError("accepted rollback receipt does not bind retained service origin")
    return value


def check_service_origin(service, retained):
    current = service.get("status", {}).get("url")
    if current and current != retained:
        raise RuntimeError("service default origin differs from retained accepted identity")


def secure_revision(name, origin_binding, candidate=False):
    revision = cloud("run", "revisions", "describe", name)
    container = single_container(revision["spec"])
    check_probes(container, True, candidate)
    env = {item["name"]: item for item in container.get("env", [])}
    wanted_name, wanted_version = origin_binding.split(":")
    actual = env.get("OVDB_ORIGIN_SECRET", {}).get("valueFrom", {}).get("secretKeyRef", {})
    if actual.get("name") != wanted_name or actual.get("key") != wanted_version:
        raise RuntimeError("rollback revision does not carry the selected pinned origin credential")
    return identity(name)


def traffic(service):
    return sorted([{"revisionName": t["revisionName"], "percent": t["percent"]} for t in service["status"].get("traffic", []) if t.get("percent", 0)], key=lambda t: t["revisionName"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("accepted-rollback", "first-bootstrap"), default="accepted-rollback")
    parser.add_argument("--bootstrap-action", choices=("capture", "quiesce", "protect", "open-for-mapping", "status", "seal-after-acceptance"))
    parser.add_argument("--bootstrap-state", default="ovdb-bootstrap-state.json")
    parser.add_argument("--bootstrap-ingress-inventory")
    parser.add_argument("--bootstrap-functional-acceptance")
    parser.add_argument("--phase", choices=("protect-origin", "mapped"))
    args = parser.parse_args()
    if args.mode == "first-bootstrap":
        if not args.bootstrap_action:
            parser.error("first-bootstrap requires explicit action")
        from bootstrap_gateway import main as bootstrap_main
        return bootstrap_main(args.bootstrap_action, args.bootstrap_state, args.bootstrap_ingress_inventory, args.bootstrap_functional_acceptance)
    if not args.phase or args.bootstrap_action:
        parser.error("ordinary mode requires phase and cannot consume bootstrap actions")
    if Path(args.bootstrap_state).exists():
        from bootstrap_gateway import load as load_bootstrap
        bootstrap_state = load_bootstrap(Path(args.bootstrap_state))
        if bootstrap_state.get("functionalRollbackAccepted") is not True or bootstrap_state.get("stage") != "mapped-accepted-default-disabled" or bootstrap_state.get("unresolved"):
            raise RuntimeError("first bootstrap pending; ordinary rollback mode forbidden")
    sha = os.environ["DEPLOY_SHA"]
    origin_binding = os.environ["OVDB_ORIGIN_SECRET_BINDING"]
    proxy_binding = os.environ["OVDB_DEVICE_AUTH_PROXY_SECRET_BINDING"]
    sneat = os.environ["SNEAT_API_ORIGIN"]
    if not SHA.fullmatch(sha) or not BINDING.fullmatch(origin_binding) or not BINDING.fullmatch(proxy_binding):
        raise RuntimeError("exact source and pinned secret resource versions required")
    from urllib.parse import urlsplit
    parsed = urlsplit(sneat)
    if parsed.scheme != "https" or not parsed.hostname or parsed.netloc != parsed.hostname or parsed.path or parsed.query or parsed.fragment:
        raise RuntimeError("invalid fixed Sneat API origin")
    service = os.environ["SERVICE_NAME"]
    rollback = secure_revision(os.environ["OVDB_SECURE_ROLLBACK_REVISION"], origin_binding)
    # This external receipt must be collected by the future acceptance stage,
    # not fabricated from an environment-variable name or traffic percentage.
    proof = json.loads(Path("secure-rollback-acceptance.json").read_text())
    if proof.get("identity") != rollback or proof.get("originRejected") is not True or proof.get("routesAccepted") is not True:
        raise RuntimeError("independently accepted secure rollback receipt required")
    default_origin = retained_origin(proof, service)
    before = cloud("run", "services", "describe", service)
    check_service_origin(before, default_origin)
    check_probes(single_container(before["spec"]["template"]["spec"]), False)
    digest = subprocess.check_output(["gcloud", "artifacts", "docker", "images", "describe", os.environ["IMAGE"], "--format=value(image_summary.digest)"], text=True).strip()
    if not DIGEST.fullmatch(digest):
        raise RuntimeError("invalid candidate digest")
    repository = os.environ["IMAGE"].rsplit(":", 1)[0]
    # Before any mutation: an index refusal must not enter the rollback path.
    require_single_manifest(repository, digest)
    image = repository+"@"+digest
    receipt = {"mergeSha": sha, "candidateImage": image, "phase": "captured", "priorTraffic": traffic(before), "secureRollback": rollback, "publicOrigins": ["https://cloud.openvaultdb.com", "https://ovdb.demodb.dev"], "startedAt": int(time.time())}
    receipt_path = Path("shipping-publication-deploy-receipt.json")
    def save(phase):
        receipt["phase"] = phase
        receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True)+"\n")
    require_current_main(sha)
    try:
        save("deploy-started")
        command = ["run", "deploy", service, "--image="+image, "--labels=source-sha="+sha, "--no-traffic", "--port=8080", "--startup-probe="+STARTUP_PROBE, "--allow-unauthenticated", "--ingress=all", "--service-account=chinook-runtime@openvaultdb.iam.gserviceaccount.com", "--min-instances=0", "--max-instances=2", "--memory=512Mi", "--concurrency=2", "--cpu=1", "--timeout=120", "--update-secrets=OVDB_ORIGIN_SECRET="+origin_binding+",OVDB_DEVICE_AUTH_PROXY_SECRET="+proxy_binding, "--update-env-vars=SNEAT_API_ORIGIN="+sneat+",OVDB_ORIGIN_SECRET_HEADER=X-OVDB-Origin-Secret,OVDB_ECB_ENABLED=false,OVDB_IANA_ENABLED=false", "--quiet"]
        if args.phase == "mapped":
            command.append("--no-default-url")
        created = cloud(*command)
        name = created.get("status", {}).get("latestCreatedRevisionName", "")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name):
            raise RuntimeError("missing created revision")
        candidate = secure_revision(name, origin_binding, candidate=True)
        if candidate["image"] != image or candidate["sourceSha"] != sha:
            raise RuntimeError("created image/source differs from captured candidate")
        require_current_main(sha)
        receipt["createdIdentity"] = candidate
        save("route-created-revision")
        cloud("run", "services", "update-traffic", service, "--to-revisions="+name+"=100", "--clear-tags", "--quiet")
        current = cloud("run", "services", "describe", service)
        if traffic(current) != [{"revisionName": name, "percent": 100}] or identity(name) != candidate:
            raise RuntimeError("serving identity differs from named candidate")
        receipt.update(deployedRevision=name, deployedImage=image, deployedSourceSha=sha, deployedTraffic=traffic(current))
        save("verify-origin-boundary")
        probe = ["python3", "gateway_probe.py", "--phase", args.phase, "--receipt", "gateway-live-receipt.json"]
        check_service_origin(current, default_origin)
        probe += ["--default-url", default_origin]
        subprocess.run(probe, check=True)
        if args.phase == "mapped":
            receipt["originBoundaryReceipt"] = "gateway-live-receipt.json"
            save("verify-public-journeys")
            subprocess.run(["python3", "smoke_inventory.py", "--origin", "https://cloud.openvaultdb.com", "--inventory", "fixture/output/inventory.json", "--publication-receipt", str(receipt_path), "--receipt", "shipping-publication-live-receipt.json"], check=True)
            if traffic(cloud("run", "services", "describe", service)) != receipt["deployedTraffic"] or identity(name) != candidate:
                raise RuntimeError("identity changed during live acceptance")
        receipt["authenticatedDeviceJourneyPending"] = True
        save("public-data-accepted-auth-journey-pending" if args.phase == "mapped" else "origin-protected-public-acceptance-pending")
    except Exception:
        save("rolling-back")
        # Never restore prior naked public traffic. Only the independently
        # accepted immutable secure revision is eligible for rollback.
        cloud("run", "services", "update-traffic", service, "--to-revisions="+rollback["revision"]+"=100", "--clear-tags", "--quiet")
        restored = cloud("run", "services", "describe", service)
        good = traffic(restored) == [{"revisionName": rollback["revision"], "percent": 100}] and secure_revision(rollback["revision"], origin_binding) == rollback
        live = False
        if good:
            try:
                rollback_probe = ["python3", "gateway_probe.py", "--phase", args.phase, "--receipt", "gateway-rollback-live-receipt.json"]
                check_service_origin(restored, default_origin)
                rollback_probe += ["--default-url", default_origin]
                subprocess.run(rollback_probe, check=True)
                if args.phase == "mapped":
                    subprocess.run(["python3", "smoke_inventory.py", "--origin", "https://cloud.openvaultdb.com", "--inventory", "fixture/output/inventory.json", "--rollback-acceptance", "--receipt", "shipping-publication-rollback-live-receipt.json"], check=True)
                live = traffic(cloud("run", "services", "describe", service)) == [{"revisionName": rollback["revision"], "percent": 100}] and secure_revision(rollback["revision"], origin_binding) == rollback
            except Exception:
                live = False
        Path("shipping-publication-rollback-receipt.json").write_text(json.dumps({"identity": rollback, "immutableTrafficRestored": good, "liveAcceptancePassed": live}, indent=2)+"\n")
        # A successful rollback never turns the failed candidate green.
        raise


if __name__ == "__main__":
    main()
