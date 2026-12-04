import contextlib
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import deploy_gateway as deploy

SHA="a"*40
DOCKER_MANIFEST="application/vnd.docker.distribution.manifest.v2+json"
OCI_MANIFEST="application/vnd.oci.image.manifest.v1+json"
OCI_INDEX="application/vnd.oci.image.index.v1+json"
DOCKER_LIST="application/vnd.docker.distribution.manifest.list.v2+json"
def manifest_bytes(media_type=DOCKER_MANIFEST):
    return json.dumps({"schemaVersion":2,"mediaType":media_type,"config":{"mediaType":"application/vnd.docker.container.image.v1+json","digest":"sha256:"+"c"*64,"size":1},"layers":[{"mediaType":"application/vnd.docker.image.rootfs.diff.tar.gzip","digest":"sha256:"+"e"*64,"size":2}]}).encode()
def index_bytes(media_type=OCI_INDEX):
    # The shape Buildx pushed in #84: amd64 manifest plus an attestation manifest.
    amd64="sha256:"+"f"*64
    return json.dumps({"schemaVersion":2,"mediaType":media_type,"manifests":[{"mediaType":OCI_MANIFEST,"digest":amd64,"size":1,"platform":{"architecture":"amd64","os":"linux"}},{"mediaType":OCI_MANIFEST,"digest":"sha256:"+"0"*64,"size":1,"platform":{"architecture":"unknown","os":"unknown"},"annotations":{"vnd.docker.reference.digest":amd64,"vnd.docker.reference.type":"attestation-manifest"}}]}).encode()
def digest_of(raw):
    return "sha256:"+hashlib.sha256(raw).hexdigest()
MANIFEST=manifest_bytes()
IMAGE="registry.example/server@"+digest_of(MANIFEST)
class GatewayDeploymentTest(unittest.TestCase):
    def test_regional_mapping_inventory_uses_supported_beta_track(self):
        with patch.dict(os.environ, {"PROJECT_ID": "openvaultdb", "REGION": "europe-west1"}), patch.object(deploy.subprocess, "check_output", return_value="[]") as output:
            self.assertEqual(deploy.cloud("run", "domain-mappings", "list", "--platform=managed"), [])
            output.assert_called_once_with(["gcloud", "beta", "run", "domain-mappings", "list", "--platform=managed", "--project=openvaultdb", "--region=europe-west1", "--format=json"], text=True)

    def test_service_inventory_keeps_stable_track_and_failure_propagates(self):
        with patch.dict(os.environ, {"PROJECT_ID": "openvaultdb", "REGION": "europe-west1"}), patch.object(deploy.subprocess, "check_output", side_effect=RuntimeError("inventory unavailable")) as output:
            with self.assertRaisesRegex(RuntimeError, "inventory unavailable"):
                deploy.cloud("run", "services", "describe", "chinook-ovdb")
            output.assert_called_once_with(["gcloud", "run", "services", "describe", "chinook-ovdb", "--project=openvaultdb", "--region=europe-west1", "--format=json"], text=True)

    def exercise(self, scenario="ok", phase="mapped", proof=True):
        calls=[]
        state={"revision":"prior"}
        # (Content-Type, stored bytes) the registry serves for the captured digest.
        stored={"oci-index":(OCI_INDEX,index_bytes()),"docker-manifest-list":(DOCKER_LIST,index_bytes(DOCKER_LIST)),
                "oci-manifest":(OCI_MANIFEST,manifest_bytes(OCI_MANIFEST)),"index-without-media-type":("",index_bytes(None))}.get(scenario,(DOCKER_MANIFEST,MANIFEST))
        expected="registry.example/server@"+digest_of(stored[1])
        rollback={"revision":"secure-prior","image":"registry.example/server@sha256:"+"b"*64,"sourceSha":"b"*40}
        def cloud(*args):
            calls.append(args)
            if args[:3]==("run","revisions","describe"):
                name=args[3]
                candidate=name=="created-candidate"
                image=expected if candidate else rollback["image"]
                source=SHA if candidate else rollback["sourceSha"]
                if candidate and scenario=="wrong-image": image=image[:-1]+"d"
                if candidate and scenario=="wrong-source": source="d"*40
                # The rollback revision predates the HTTP probe and keeps TCP.
                startup={"httpGet":{"path":"/healthz/startup","port":8080},"periodSeconds":5,"timeoutSeconds":1,"failureThreshold":12} if candidate else {"tcpSocket":{"port":8080}}
                if candidate and scenario=="candidate-tcp-probe": startup={"tcpSocket":{"port":8080}}
                if candidate and scenario=="candidate-loose-probe": startup={"httpGet":{"path":"/healthz/startup","port":8080},"periodSeconds":5,"timeoutSeconds":1,"failureThreshold":1}
                return {"status":{"imageDigest":image},"metadata":{"labels":{"source-sha":source}},"spec":{"containers":[{"ports":[{"containerPort":8080}],"startupProbe":startup,"env":[{"name":"OVDB_ORIGIN_SECRET","valueFrom":{"secretKeyRef":{"name":"origin","key":"1"}}}]}]}}
            if args[:3]==("run","services","describe"):
                status={"traffic":[{"revisionName":state["revision"],"percent":100}]}
                if scenario not in ("no-default-url","no-default-url-live-failure"): status["url"]="https://service.run.app"
                if scenario=="wrong-serving-traffic" and state["revision"]=="created-candidate":
                    status["traffic"]=[{"revisionName":"unrelated-prior","percent":100}]
                if scenario=="rollback-verification-failure" and state["revision"]=="secure-prior":
                    status["traffic"]=[{"revisionName":"unrelated-prior","percent":100}]
                container={"ports":[{"containerPort":8080}],"startupProbe":{"httpGet":{"path":"/health"}}}
                if scenario=="http-liveness": container["livenessProbe"]={"httpGet":{"path":"/health"}}
                if scenario=="http-readiness": container["readinessProbe"]={"httpGet":{"path":"/health"}}
                return {"status":status,"spec":{"template":{"spec":{"containers":[container]}}}}
            if args[:2]==("run","deploy"):
                self.assertIn("--no-traffic",args)
                self.assertIn("--port=8080",args)
                self.assertIn("--startup-probe=httpGet.path=/healthz/startup,httpGet.port=8080,periodSeconds=5,timeoutSeconds=1,failureThreshold=12",args)
                self.assertIn("--min-instances=0",args)
                self.assertFalse(any(a.startswith(("--liveness-probe","--readiness-probe")) for a in args))
                self.assertIn("--image="+expected,args)
                self.assertEqual("--no-default-url" in args,phase=="mapped")
                if scenario=="startup-failure":
                    raise RuntimeError("synthetic attempted deployment startup failure")
                return {"status":{"latestCreatedRevisionName":"created-candidate"}}
            if args[:3]==("run","services","update-traffic"):
                route=next(a for a in args if a.startswith("--to-revisions="))
                self.assertNotIn("LATEST",route)
                state["revision"]=route.split("=",1)[1].rsplit("=",1)[0]
                return {}
            raise AssertionError(args)
        git_reads=0
        def output(args,**kwargs):
            nonlocal git_reads
            if args[0] == "git":
                git_reads += 1
                stale = scenario=="stale-main" or scenario=="late-stale-main" and git_reads>1
                return ("d"*40 if stale else SHA)+"\trefs/heads/main\n"
            return digest_of(stored[1])+"\n"
        def fetch(repository,digest):
            calls.append(("fetch-manifest",repository,digest))
            self.assertEqual(repository,"registry.example/server")
            if scenario=="manifest-unavailable": raise RuntimeError("candidate manifest HTTP404")
            if scenario=="manifest-digest-mismatch": return DOCKER_MANIFEST,manifest_bytes()+b" "
            return stored
        def run(args,**kwargs):
            calls.append(tuple(args))
            if scenario in ("live-failure","no-default-url-live-failure","rollback-verification-failure") and "gateway-live-receipt.json" in args:
                raise RuntimeError("synthetic live failure")
        environment={"PROJECT_ID":"test-project","REGION":"test-region","OVDB_DEFAULT_ORIGIN_URL":"https://service.run.app","DEPLOY_SHA":SHA,"OVDB_ORIGIN_SECRET_BINDING":"origin:1","OVDB_DEVICE_AUTH_PROXY_SECRET_BINDING":"proxy:2","SNEAT_API_ORIGIN":"https://sneat.example","SERVICE_NAME":"gateway","OVDB_SECURE_ROLLBACK_REVISION":"secure-prior","IMAGE":"registry.example/server:source"}
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp), patch.dict(os.environ,environment), patch.object(deploy,"cloud",side_effect=cloud), patch.object(deploy,"fetch_manifest",side_effect=fetch), patch.object(deploy.subprocess,"check_output",side_effect=output), patch.object(deploy.subprocess,"run",side_effect=run), patch("sys.argv",["deploy_gateway.py","--phase",phase]):
            if scenario=="invalid-retained-url": os.environ["OVDB_DEFAULT_ORIGIN_URL"]="https://attacker.example"
            if scenario=="unbound-retained-url": os.environ["OVDB_DEFAULT_ORIGIN_URL"]="https://other.run.app"
            Path("secure-rollback-acceptance.json").write_text(json.dumps({"identity":rollback,"originRejected":proof,"routesAccepted":True,"originIdentity":{"project":"test-project","region":"test-region","service":"gateway","defaultUrl":"https://service.run.app"}}))
            error=None
            try: deploy.main()
            except RuntimeError as exc: error=exc
            receipt=json.loads(Path("shipping-publication-deploy-receipt.json").read_text()) if Path("shipping-publication-deploy-receipt.json").exists() else None
            restored=json.loads(Path("shipping-publication-rollback-receipt.json").read_text()) if Path("shipping-publication-rollback-receipt.json").exists() else None
        return calls,state,error,receipt,restored
    def test_startup_probe_window_and_accepted_shapes(self):
        fields=dict(item.split("=",1) for item in deploy.STARTUP_PROBE.split(","))
        self.assertEqual(fields["httpGet.path"],"/healthz/startup")
        self.assertEqual(fields["httpGet.port"],"8080")
        window=int(fields["periodSeconds"])*int(fields["failureThreshold"])
        # The configured window (Cloud Run allows up to 600 s) must hold the Go
        # maximum budget (startupProbeMaxBudget, 50 s) plus one probe period.
        self.assertEqual(window,60)
        self.assertGreaterEqual(window,50+int(fields["periodSeconds"]))
        container=lambda probe:{"ports":[{"containerPort":8080}],"startupProbe":probe}
        spec=deploy.STARTUP_PROBE_SPEC
        http_ok=dict(spec)
        http_no_port=dict(spec,httpGet={"path":"/healthz/startup"})
        for probe in (http_ok,http_no_port):
            deploy.check_probes(container(probe),True,candidate=True)
            deploy.check_probes(container(probe),True)
        deploy.check_probes(container({"tcpSocket":{"port":8080}}),True)
        bad=[{},{"tcpSocket":{"port":9090}},dict(spec,httpGet={"path":"/health","port":8080}),dict(spec,httpGet={"path":"/healthz/startup","port":9090}),
             dict(spec,httpGet={"path":"/healthz/startup","port":8080,"httpHeaders":[{"name":"X-OVDB-Origin-Secret","value":"x"}]}),
             dict(spec,tcpSocket={"port":8080}),{"grpc":{"port":8080}},{"grpc":{"port":8080},"tcpSocket":{"port":8080}},
             dict(spec,failureThreshold=1),dict(spec,periodSeconds=10),dict(spec,timeoutSeconds=5),{"httpGet":{"path":"/healthz/startup","port":8080}}]
        for probe in bad:
            for candidate in (False,True):
                with self.assertRaisesRegex(RuntimeError,"startup probe"):
                    deploy.check_probes(container(probe),True,candidate)
        with self.assertRaisesRegex(RuntimeError,"startup probe"):
            deploy.check_probes(container({"tcpSocket":{"port":8080}}),True,candidate=True)
        with self.assertRaisesRegex(RuntimeError,"pinned startup probe"):
            deploy.check_probes({"ports":[{"containerPort":9090}],"startupProbe":{"tcpSocket":{"port":8080}}},True)
        with self.assertRaisesRegex(RuntimeError,"liveness/readiness"):
            deploy.check_probes({"livenessProbe":{"httpGet":{"path":"/healthz/startup"}}},False)

    def test_candidate_without_pinned_http_probe_is_refused_and_rolled_back(self):
        for scenario in ("candidate-tcp-probe","candidate-loose-probe"):
            calls,state,error,receipt,rollback=self.exercise(scenario)
            self.assertRegex(str(error),"startup probe")
            self.assertEqual(state["revision"],"secure-prior")
            self.assertEqual(receipt["phase"],"rolling-back")
            self.assertTrue(rollback["immutableTrafficRestored"])
            self.assertFalse(any("--to-revisions=created-candidate=100" in call for call in calls))

    def test_wrong_serving_traffic_is_refused_and_secure_rollback_verified(self):
        calls,state,error,receipt,rollback=self.exercise("wrong-serving-traffic")
        self.assertIsNotNone(error)
        self.assertEqual(state["revision"],"secure-prior")
        self.assertEqual(receipt["phase"],"rolling-back")
        self.assertTrue(rollback["immutableTrafficRestored"])
        self.assertTrue(rollback["liveAcceptancePassed"])
        self.assertTrue(any("--to-revisions=created-candidate=100" in call for call in calls))
        self.assertFalse(any("gateway-live-receipt.json" in call for call in calls))

    def test_rollback_verification_failure_is_visibly_false_and_stays_red(self):
        calls,_,error,receipt,rollback=self.exercise("rollback-verification-failure")
        self.assertIsNotNone(error)
        self.assertEqual(receipt["phase"],"rolling-back")
        self.assertFalse(rollback["immutableTrafficRestored"])
        self.assertFalse(rollback["liveAcceptancePassed"])
        self.assertTrue(any("--to-revisions=secure-prior=100" in call for call in calls))

    def test_attempted_startup_failure_securely_rolls_back_and_stays_red(self):
        calls,state,error,receipt,rollback=self.exercise("startup-failure")
        self.assertIsNotNone(error)
        self.assertEqual(receipt["phase"],"rolling-back")
        self.assertTrue(any(call[:2]==("run","deploy") for call in calls))
        self.assertFalse(any("--to-revisions=created-candidate=100" in call for call in calls))
        self.assertEqual(state["revision"],"secure-prior")
        self.assertTrue(rollback["immutableTrafficRestored"])
        self.assertTrue(rollback["liveAcceptancePassed"])

    def test_rollback_preserves_protected_fixture_without_scratch_writes(self):
        original_write=Path.write_text
        observed=[]
        def checked_write(path,data,*args,**kwargs):
            if path.name=="secure-rollback-acceptance.json":
                output=Path("fixture/output")
                output.mkdir(parents=True)
                inventory=output/"inventory.json"
                original_write(inventory,'{"databases":[]}')
                inventory.chmod(0o444)
                output.chmod(0o555)
                output.parent.chmod(0o555)
            protected=Path("fixture/output").resolve()
            self.assertFalse(path.resolve().is_relative_to(protected),"controller attempted a protected fixture write")
            if protected.exists():
                self.assertEqual(protected.stat().st_mode & 0o777,0o555)
                self.assertEqual(protected.parent.stat().st_mode & 0o777,0o555)
                self.assertEqual((protected/"inventory.json").stat().st_mode & 0o777,0o444)
                self.assertEqual((protected/"inventory.json").read_text(),'{"databases":[]}')
                self.assertEqual(sorted(entry.name for entry in protected.iterdir()),["inventory.json"])
                observed.append(path.name)
            return original_write(path,data,*args,**kwargs)
        with patch.object(Path,"write_text",checked_write):
            calls,_,error,receipt,rollback=self.exercise("live-failure")
        self.assertIsNotNone(error)
        self.assertEqual(receipt["phase"],"rolling-back")
        self.assertTrue(rollback["immutableTrafficRestored"])
        self.assertTrue(rollback["liveAcceptancePassed"])
        self.assertIn("shipping-publication-rollback-receipt.json",observed)
        smoke=[call for call in calls if "smoke_inventory.py" in call]
        self.assertTrue(smoke)
        for call in smoke:
            self.assertEqual(call[call.index("--inventory")+1],"fixture/output/inventory.json")

    def test_disabled_default_url_uses_retained_identity_for_deploy_and_rollback(self):
        for scenario in ("no-default-url","no-default-url-live-failure"):
            calls,_,error,_,restored=self.exercise(scenario)
            probes=[a for a in calls if "gateway_probe.py" in a]
            self.assertTrue(probes)
            for call in probes: self.assertEqual(call[call.index("--default-url")+1],"https://service.run.app")
            if scenario=="no-default-url": self.assertIsNone(error)
            else:
                self.assertIsNotNone(error)
                self.assertTrue(restored["liveAcceptancePassed"])
    def test_pre_mutation_stale_main_has_zero_traffic_or_deployment_writes(self):
        calls,state,error,_,restored=self.exercise("stale-main")
        self.assertIsNotNone(error)
        self.assertEqual(state["revision"],"prior")
        self.assertIsNone(restored)
        self.assertFalse(any(a[:2]==("run","deploy") or a[:3]==("run","services","update-traffic") for a in calls))
    def test_inherited_http_liveness_and_readiness_fail_before_mutation(self):
        for scenario in ("http-liveness","http-readiness"):
            calls,state,error,_,_=self.exercise(scenario)
            self.assertIsNotNone(error)
            self.assertEqual(state["revision"],"prior")
            self.assertFalse(any(a[:2]==("run","deploy") or a[:3]==("run","services","update-traffic") for a in calls))
    def test_retained_origin_rejects_invalid_or_unbound_endpoint_before_mutation(self):
        for scenario in ("invalid-retained-url","unbound-retained-url"):
            calls,state,error,_,_=self.exercise(scenario)
            self.assertIsNotNone(error)
            self.assertEqual(state["revision"],"prior")
            self.assertFalse(any(a[:2]==("run","deploy") or a[:3]==("run","services","update-traffic") for a in calls))
    def test_pinned_old_traffic_routes_only_verified_created_revision(self):
        calls,state,error,receipt,_=self.exercise()
        self.assertIsNone(error)
        self.assertEqual(state["revision"],"created-candidate")
        self.assertEqual(receipt["phase"],"public-data-accepted-auth-journey-pending")
        self.assertEqual(len([a for a in calls if a[:3]==("run","services","update-traffic")]),1)
    def test_identity_mismatch_never_routes_candidate_and_stays_red(self):
        for case in ("wrong-image","wrong-source","live-failure","late-stale-main"):
            with self.subTest(case=case):
                calls,state,error,_,restored=self.exercise(case)
                self.assertIsNotNone(error)
                self.assertEqual(state["revision"],"secure-prior")
                self.assertTrue(restored["immutableTrafficRestored"])
                if case!="live-failure": self.assertFalse(any("--to-revisions=created-candidate=100" in a for a in calls))
    def test_unaccepted_rollback_fails_before_any_mutation(self):
        calls,_,error,receipt,_=self.exercise(proof=False)
        self.assertIsNotNone(error)
        self.assertIsNone(receipt)
        self.assertFalse(any(a[:2]==("run","deploy") or a[:3]==("run","services","update-traffic") for a in calls))
    def test_protect_phase_keeps_default_url_for_boundary_proof(self):
        calls,_,error,receipt,_=self.exercise(phase="protect-origin")
        self.assertIsNone(error)
        self.assertEqual(receipt["phase"],"origin-protected-public-acceptance-pending")
        self.assertTrue(any("--default-url" in a for a in calls))

    def test_image_index_or_unprovable_manifest_is_refused_before_any_mutation(self):
        # #84: the captured digest named an OCI index while Cloud Run recorded
        # its amd64 manifest. Refuse before deploying, so no rollback fires.
        for scenario,message in (("oci-index","image index"),("docker-manifest-list","image index"),("index-without-media-type","image index"),
                                 ("manifest-digest-mismatch","do not match the captured digest"),("manifest-unavailable","HTTP404")):
            with self.subTest(scenario=scenario):
                calls,state,error,receipt,restored=self.exercise(scenario)
                self.assertRegex(str(error),message)
                self.assertEqual(state["revision"],"prior")
                self.assertIsNone(receipt)
                self.assertIsNone(restored)
                self.assertTrue(any(a[0]=="fetch-manifest" for a in calls))
                self.assertFalse(any(a[:2]==("run","deploy") or a[:3]==("run","services","update-traffic") for a in calls))

    def test_single_docker_or_oci_manifest_deploys_by_its_own_digest(self):
        for scenario,media_type in (("ok",DOCKER_MANIFEST),("oci-manifest",OCI_MANIFEST)):
            with self.subTest(scenario=scenario):
                calls,state,error,receipt,_=self.exercise(scenario)
                self.assertIsNone(error)
                image="registry.example/server@"+digest_of(manifest_bytes(media_type))
                self.assertEqual(receipt["candidateImage"],image)
                self.assertEqual(receipt["createdIdentity"]["image"],image)
                self.assertEqual(state["revision"],"created-candidate")
                fetched=[i for i,a in enumerate(calls) if a[0]=="fetch-manifest"]
                deployed=[i for i,a in enumerate(calls) if a[:2]==("run","deploy")]
                self.assertEqual(len(fetched),1)
                self.assertLess(fetched[0],deployed[0])

    def test_require_single_manifest_rules(self):
        repo="registry.example/server"
        def check(content_type,raw,digest=None):
            with patch.object(deploy,"fetch_manifest",return_value=(content_type,raw)):
                deploy.require_single_manifest(repo,digest or digest_of(raw))
        check(DOCKER_MANIFEST,MANIFEST)
        check(OCI_MANIFEST+"; charset=utf-8",manifest_bytes(OCI_MANIFEST))
        check(OCI_MANIFEST,json.dumps({k:v for k,v in json.loads(manifest_bytes(OCI_MANIFEST)).items() if k!="mediaType"}).encode())
        refused=[(OCI_INDEX,index_bytes(),"image index"),(DOCKER_LIST,index_bytes(DOCKER_LIST),"image index"),
                 (DOCKER_MANIFEST,index_bytes(),"image index"),(OCI_INDEX,MANIFEST,"image index"),
                 (OCI_MANIFEST,MANIFEST,"unsupported media type"),("application/json",json.dumps({"schemaVersion":2,"config":{},"layers":[{}]}).encode(),"unsupported media type"),
                 (DOCKER_MANIFEST,json.dumps({"schemaVersion":2,"mediaType":DOCKER_MANIFEST,"config":{},"layers":[]}).encode(),"not a single image manifest"),
                 (DOCKER_MANIFEST,json.dumps({"schemaVersion":1,"mediaType":DOCKER_MANIFEST,"config":{},"layers":[{}]}).encode(),"not a single image manifest"),
                 (DOCKER_MANIFEST,b"[]","not a JSON object"),(DOCKER_MANIFEST,b"{","not JSON")]
        for content_type,raw,message in refused:
            with self.subTest(content_type=content_type,message=message):
                with self.assertRaisesRegex(RuntimeError,message):
                    check(content_type,raw)
        with self.assertRaisesRegex(RuntimeError,"do not match the captured digest"):
            check(DOCKER_MANIFEST,MANIFEST,"sha256:"+"a"*64)

    def test_fetch_manifest_reads_exact_digest_with_in_memory_token(self):
        class Response:
            def __init__(self,status,body,content_type):
                self.status,self.body,self.content_type=status,body,content_type
            def read(self,limit): return self.body[:limit]
            def getheader(self,name,default=None): return self.content_type if name=="Content-Type" else default
        class Connection:
            instances=[]
            response=None
            def __init__(self,host,timeout):
                self.host,self.timeout,self.closed,self.requests=host,timeout,False,[]
                Connection.instances.append(self)
            def request(self,method,path,headers):
                self.requests.append((method,path,headers))
            def getresponse(self): return Connection.response
            def close(self): self.closed=True
        class Auth:
            def __init__(self,stdout,returncode=0): self.stdout,self.returncode=stdout,returncode
        digest=digest_of(MANIFEST)
        repo="europe-west1-docker.pkg.dev/openvaultdb/chinook-ovdb/server"
        Connection.response=Response(200,MANIFEST,DOCKER_MANIFEST)
        with patch.object(deploy.http.client,"HTTPSConnection",Connection), patch.object(deploy.subprocess,"run",return_value=Auth("token-value\n")) as auth:
            self.assertEqual(deploy.fetch_manifest(repo,digest),(DOCKER_MANIFEST,MANIFEST))
            auth.assert_called_once_with(["gcloud","auth","print-access-token"],capture_output=True,text=True,timeout=30)
        connection=Connection.instances[-1]
        self.assertEqual(connection.host,"europe-west1-docker.pkg.dev")
        method,path,headers=connection.requests[0]
        self.assertEqual((method,path),("GET","/v2/openvaultdb/chinook-ovdb/server/manifests/"+digest))
        self.assertEqual(headers["Authorization"],"Bearer token-value")
        for media_type in (DOCKER_MANIFEST,OCI_MANIFEST,OCI_INDEX,DOCKER_LIST):
            self.assertIn(media_type,headers["Accept"])
        self.assertTrue(connection.closed)
        failures=[(Auth("",1),Response(200,MANIFEST,DOCKER_MANIFEST),"authentication failed"),(Auth("two words"),Response(200,MANIFEST,DOCKER_MANIFEST),"authentication failed"),
                  (Auth("t"),Response(404,b"",""),"HTTP404"),(Auth("t"),Response(200,b"x"*(deploy.MANIFEST_LIMIT+1),DOCKER_MANIFEST),"capacity")]
        for auth_result,response,message in failures:
            with self.subTest(message=message):
                Connection.response=response
                with patch.object(deploy.http.client,"HTTPSConnection",Connection), patch.object(deploy.subprocess,"run",return_value=auth_result):
                    with self.assertRaisesRegex(RuntimeError,message):
                        deploy.fetch_manifest(repo,digest)
        def broken(*args,**kwargs): raise OSError("network down token-value")
        with patch.object(deploy.http.client,"HTTPSConnection",side_effect=broken), patch.object(deploy.subprocess,"run",return_value=Auth("token-value")):
            with self.assertRaises(RuntimeError) as caught:
                deploy.fetch_manifest(repo,digest)
        self.assertNotIn("token-value",str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        for bad_repo,bad_digest in (("server",digest),("https://registry.example/server",digest),(repo,"sha256:short"),(repo+"/../x",digest)):
            with self.assertRaisesRegex(RuntimeError,"invalid candidate image repository or digest"):
                deploy.fetch_manifest(bad_repo,bad_digest)

if __name__=="__main__": unittest.main()
