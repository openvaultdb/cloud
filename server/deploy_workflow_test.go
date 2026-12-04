package main

import (
	"gopkg.in/yaml.v3"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

type deploymentStep struct {
	If   string
	Name string
	Run  string
	Env  map[string]string
}

func deploymentSteps(t *testing.T) []deploymentStep {
	t.Helper()
	var workflow struct {
		Jobs map[string]struct{ Steps []deploymentStep }
	}
	if err := yaml.Unmarshal([]byte(readServerFile(t, "..", ".github", "workflows", "deploy-chinook-cloudrun.yml")), &workflow); err != nil {
		t.Fatal(err)
	}
	return workflow.Jobs["deploy"].Steps
}
func TestCloudRunExactSHAGuardExecutesAuthoritativeLookup(t *testing.T) {
	var script string
	for _, step := range deploymentSteps(t) {
		if step.Name == "Reject stale main" {
			script = step.Run
		}
	}
	if script == "" {
		t.Fatal("missing authoritative guard")
	}
	for _, tc := range []struct {
		name, sha, status string
		ok                bool
	}{
		{"exact", strings.Repeat("a", 40), "0", true}, {"stale", strings.Repeat("b", 40), "0", false}, {"failed-query-with-correct-output", strings.Repeat("a", 40), "8", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, "git"), []byte("#!/bin/sh\nprintf '%s\trefs/heads/main\n' \"$LOOKUP_SHA\"\nexit \"$LOOKUP_STATUS\"\n"), 0700); err != nil {
				t.Fatal(err)
			}
			cmd := exec.Command("bash", "-eu", "-o", "pipefail", "-c", script)
			cmd.Dir = dir
			cmd.Env = append(os.Environ(), "PATH="+dir+":"+os.Getenv("PATH"), "DEPLOY_SHA="+strings.Repeat("a", 40), "LOOKUP_SHA="+tc.sha, "LOOKUP_STATUS="+tc.status)
			out, err := cmd.CombinedOutput()
			if (err == nil) != tc.ok {
				t.Fatalf("guard=%v: %s", err, out)
			}
		})
	}
}

// Cloud Run records the platform manifest digest of a revision, so the pushed
// tag must be one linux/amd64 manifest rather than an image index. Buildx
// defaults silently changed this once (openvaultdb/cloud#84).
func TestCloudRunImageIsBuiltAndRecordedAsSingleManifest(t *testing.T) {
	var build, record string
	for _, step := range deploymentSteps(t) {
		switch step.Name {
		case "Build the exact verified image":
			build = step.Run
		case "Record verified image identity":
			record = step.Run
		}
	}
	var command string
	for _, line := range strings.Split(build, "\n") {
		if strings.HasPrefix(strings.TrimSpace(line), "docker build ") {
			if command != "" {
				t.Fatal("more than one docker build")
			}
			command = line
		}
	}
	if command == "" {
		t.Fatal("missing docker build")
	}
	for _, flag := range []string{"--platform=linux/amd64", "--provenance=false", "--sbom=false"} {
		if !strings.Contains(" "+command+" ", " "+flag+" ") {
			t.Fatalf("docker build lacks %s: %s", flag, command)
		}
	}
	if !strings.Contains(record, "require_single_manifest(") {
		t.Fatal("verified image receipt must refuse an image index digest")
	}
}

// Image assembly uses the normal immutable artifact gates but must not enter
// service mutation or require a rollback receipt before the first bootstrap.
func TestCloudRunImageOnlyRetainsArtifactGatesAndSkipsDeployment(t *testing.T) {
	required := map[string]bool{
		"Verify exact successful main artifact run": false,
		"Reject stale main":                         false,
		"Verify binary identity and checksum":       false,
		"Record verified image identity":            false,
		"Build the exact verified image":            false,
	}
	deployment := map[string]bool{
		"Load independently validated secure rollback receipt": false,
		"Deploy and verify named Go gateway revision":          false,
	}
	for _, step := range deploymentSteps(t) {
		if _, ok := required[step.Name]; ok {
			if step.If != "" {
				t.Fatalf("image artifact gate became conditional: %s", step.Name)
			}
			required[step.Name] = true
		}
		if _, ok := deployment[step.Name]; ok {
			if step.If != "inputs.phase != 'build-image'" {
				t.Fatalf("image-only phase enters deployment: %s", step.Name)
			}
			deployment[step.Name] = true
		}
	}
	for name, found := range required {
		if !found {
			t.Fatalf("missing image gate: %s", name)
		}
	}
	for name, found := range deployment {
		if !found {
			t.Fatalf("missing guarded deployment step: %s", name)
		}
	}
}
