// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
)

const devManifest = `apiVersion: v1
kind: Secret
metadata: {name: s}
stringData: {k: not-a-token}
---
apiVersion: ach-agent.ackstorm.ai/v1alpha1
kind: Agent
metadata: {name: demo}
spec:
  profileRef: {name: x}
  capabilityServer: standalone
  standalone:
    model:
      name: m
      api: openai
      baseUrl: http://localhost:4000/v1
      headers:
        x-api-key: {secretKeyRef: {name: litellm, key: apiKey}}
  channels:
    - {name: c, type: cron, cron: {schedule: "* * * * *"}}
  dev:
    skills: [{name: triage, path: ./skills/triage}]
`

func TestRunRender(t *testing.T) {
	var out bytes.Buffer
	if err := runRender([]string{"--dev", "-f", "-"}, strings.NewReader(devManifest), &out); err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n")
	if len(lines) != 4 || lines[0] != "standalone" || lines[1] != "" || lines[2] != "LITELLM_APIKEY" {
		t.Fatalf("output %q", out.String())
	}
	var got struct {
		Config  map[string]any
		Secrets map[string]string
		Skills  []map[string]string
	}
	if err := json.Unmarshal([]byte(lines[3]), &got); err != nil {
		t.Fatal(err)
	}
	if got.Config == nil || len(got.Secrets) != 1 || len(got.Skills) != 1 {
		t.Fatalf("json %s", lines[3])
	}

	for name, tc := range map[string]struct{ input, want string }{
		"unknown field":   {strings.Replace(devManifest, "capabilityServer: standalone", "capabilityServer: standalone\n  capabilty: x", 1), "unknown field"},
		"invalid channel": {strings.Replace(devManifest, `{name: c, type: cron, cron: {schedule: "* * * * *"}}`, `{name: c, type: cron}`, 1), "cron"},
	} {
		err := runRender([]string{"--dev", "-f", "-"}, strings.NewReader(tc.input), &bytes.Buffer{})
		if err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: err %v", name, err)
		}
	}
}
