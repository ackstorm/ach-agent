// SPDX-License-Identifier: Apache-2.0

package render

import (
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"strings"

	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"

	v1 "github.com/ackstorm/ach-agent/operator/api/v1alpha1"
)

// Inbound channel types that carry an auth secret.
const (
	channelTypeWebhook       = "webhook"
	channelTypeWebhookScript = "webhook-script"
	channelTypeA2A           = "a2a"
	channelTypeOpenAI        = "openai"
)

// memoryAuthSecretEnvName is the fixed env var carrying the memory-backend auth
// secret. In the ACH_SECRET_ namespace, so validateEngineForwardEnv rejects it as a
// runtime-owned reserved name if an agent tries to forward it via engine.forwardEnv
// (sanitizeForwardEnv, which used to strip it automatically, is removed); collision-free
// vs ACH_SECRET_<CH>_<TYPE> (TYPE is never HINDSIGHT).
// memory.achMemory.auth arms. Textually identical to the prompt system type
// "ach" (promptSystemTypeAch) but a different domain — kept separate on purpose.
const (
	memoryTypeAchMemory  = "ach-memory"
	memoryAuthTypeAch    = "ach"
	memoryAuthTypeBearer = "bearer"
)

// promptSystemTypeAch is prompt.system.type=="ach" (an ACH-hosted Prompt CR).
const promptSystemTypeAch = "ach"

const memoryAuthSecretEnvName = "ACH_SECRET_MEMORY_AUTH" // #nosec G101 -- env var NAME, not a credential value

// channelSecretEnvName is the deterministic env var name carrying a channel's
// inbound-auth secret (webhook/a2a). Named ACH_SECRET_<CHANNEL>_<TYPE> (upper-
// snake, non-alnum → _). The name is NOT sensitive (only the value is, and the
// agent can't read the harness env); it just has to be a valid C identifier,
// unique (channel name is unique via listMapKey), and never collide with the
// reserved ACH_* vars (the ACH_SECRET_ prefix guarantees that).
func channelSecretEnvName(ch *v1.ChannelSpec) string {
	return "ACH_SECRET_" + sanitizeEnvSegment(ch.Name) + "_" + sanitizeEnvSegment(ch.Type)
}

// hookSecretEnvName is the deterministic env var name carrying one rendered
// channel hook secretEnv entry. varName already passed the shell-env-name CRD
// pattern, so preserve its case: `token` and `TOKEN` are distinct variables.
func hookSecretEnvName(ch *v1.ChannelSpec, phase, varName string) string {
	return "ACH_SECRET_" + sanitizeEnvSegment(ch.Name) + "_" + phase + "_" + varName
}

// controlEnvSecretName is the Pod env alias of one declared secret a control hook gets
// (controlEnv.secretEnv). Case is kept, as in hookSecretEnvName.
func controlEnvSecretName(varName string) string {
	return "ACH_SECRET_CONTROL_ENV_" + varName
}

// hasControlHook reports whether some channel runs a control hook: only then do the declared
// env and its secret aliases reach the control config and Pod (spec §4.4).
func hasControlHook(a v1.Agent) bool {
	return slices.ContainsFunc(a.Spec.Channels, func(ch v1.ChannelSpec) bool {
		return ch.Hooks != nil && ch.Hooks.RunStart != nil && ch.Hooks.RunStart.Control != nil
	})
}

func sanitizeEnvSegment(s string) string {
	var b strings.Builder
	for _, r := range strings.ToUpper(s) {
		if (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') {
			b.WriteRune(r)
		} else {
			b.WriteByte('_')
		}
	}
	return b.String()
}

// ChannelSecretEnvRef is one inbound-auth secret → container env var (secretKeyRef).
type ChannelSecretEnvRef struct {
	EnvName    string
	SecretName string
	Key        string
}

// ChannelSecretEnv returns generated aliases for channel auth, script and control-env secrets.
// The operator wires each via secretKeyRef; rendered config references only EnvName.
func ChannelSecretEnv(p v1.AgentProfile, a v1.Agent) []ChannelSecretEnvRef {
	var out []ChannelSecretEnvRef
	resolved := ResolveEnv(a.Spec.Env, p.Spec.Control.Env)
	env := indexEnv(resolved)
	for i := range a.Spec.Channels {
		ch := &a.Spec.Channels[i]
		switch ch.Type {
		case channelTypeWebhook, channelTypeWebhookScript:
			if ch.Webhook != nil && ch.Webhook.Auth.SecretRef != nil {
				out = append(out, ChannelSecretEnvRef{EnvName: channelSecretEnvName(ch), SecretName: ch.Webhook.Auth.SecretRef.Name, Key: ch.Webhook.Auth.SecretRef.Key})
			}
		case channelTypeA2A:
			if ch.A2A != nil {
				out = append(out, ChannelSecretEnvRef{EnvName: channelSecretEnvName(ch), SecretName: ch.A2A.Auth.SecretRef.Name, Key: ch.A2A.Auth.SecretRef.Key})
			}
		case channelTypeOpenAI:
			if ch.OpenAI != nil {
				out = append(out, ChannelSecretEnvRef{EnvName: channelSecretEnvName(ch), SecretName: ch.OpenAI.Auth.SecretRef.Name, Key: ch.OpenAI.Auth.SecretRef.Key})
			}
		}
		// Script credentials need a generated alias so harness secret redaction cannot strip an
		// independently engine-forwarded original name.
		if ch.Script == nil {
			continue
		}
		for _, name := range slices.Sorted(slices.Values(ch.Script.ForwardEnv)) {
			e, ok := env[name]
			if !ok || e.ValueFrom == nil || e.ValueFrom.SecretKeyRef == nil {
				continue
			}
			ref := e.ValueFrom.SecretKeyRef
			out = append(out, ChannelSecretEnvRef{EnvName: hookSecretEnvName(ch, "SCRIPT", name), SecretName: ref.Name, Key: ref.Key})
		}
	}
	// A control hook gets every declared secret, each under its own alias (spec §4.4).
	if hasControlHook(a) {
		for _, e := range resolved {
			if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil {
				ref := e.ValueFrom.SecretKeyRef
				out = append(out, ChannelSecretEnvRef{EnvName: controlEnvSecretName(e.Name), SecretName: ref.Name, Key: ref.Key})
			}
		}
	}
	return out
}

// ResolveEnv merges profile defaults with agent overrides by name. Replacements stay
// in profile position and agent-only names append in agent order.
func ResolveEnv(agent, profile []corev1.EnvVar) []corev1.EnvVar {
	out := append([]corev1.EnvVar(nil), profile...)
	positions := make(map[string]int, len(out))
	for i := range out {
		positions[out[i].Name] = i
	}
	for _, e := range agent {
		if i, ok := positions[e.Name]; ok {
			out[i] = e
			continue
		}
		positions[e.Name] = len(out)
		out = append(out, e)
	}
	return out
}

func indexEnv(env []corev1.EnvVar) map[string]corev1.EnvVar {
	out := make(map[string]corev1.EnvVar, len(env))
	for _, e := range env {
		out[e.Name] = e
	}
	return out
}

// MemorySecretEnv returns the ach-memory user-key secret to inject via secretKeyRef.
// Bearer arm ONLY: the ach arm authenticates with the harness's own ek_, so there is no
// second secret to inject.
// or nil when the agent has no memory auth. Same wiring as channel secrets (env, not file).
func MemorySecretEnv(a v1.Agent) *ChannelSecretEnvRef {
	m := a.Spec.Memory
	if m == nil || m.Type != memoryTypeAchMemory || m.AchMemory == nil ||
		m.AchMemory.Auth == nil || m.AchMemory.Auth.Type != memoryAuthTypeBearer || m.AchMemory.Auth.SecretRef == nil {
		return nil
	}
	return &ChannelSecretEnvRef{EnvName: memoryAuthSecretEnvName, SecretName: m.AchMemory.Auth.SecretRef.Name, Key: m.AchMemory.Auth.SecretRef.Key}
}

// decodeParams decodes the CR-supplied raw model.params bytes with ordinary encoding/json
// object decoding — a duplicate key resolves to its last value, matching the Python
// producer's ordinary json.loads. The shared numeric profile (contract §5) is enforced once,
// later, when ComputeConfigVersion hashes the fully-resolved wire object this map becomes
// part of.
func decodeParams(raw *apiextensionsv1.JSON) (map[string]any, error) {
	if raw == nil || len(raw.Raw) == 0 {
		return nil, nil
	}
	var m map[string]any
	if err := json.Unmarshal(raw.Raw, &m); err != nil {
		return nil, fmt.Errorf("model.params: %w", err)
	}
	return m, nil
}

// reservedForwardEnvNames/reservedForwardEnvPrefixes mirror, name-for-name, the final
// corrected vendored schema policy (testdata/ach-workspace-config-v2.schema.json,
// EngineBlock.properties.env.propertyNames, ach-agent commits 3da2c6e/ceee54d): only names
// the runtime concretely owns — HOME, the five pinned OPENCODE_* bootstrap vars, and the
// ACH_/XDG_/OPENCODE_CONFIG prefixes. Root's binding correction rejected both an earlier
// broad schema-parity expansion (AWS/Azure/GCP/TLS/loader/proxy denylist) and the
// then-current vendored schema that still had it: a generic cloud-credential, TLS, loader,
// or proxy variable is now explicitly ALLOWED via forwardEnv — an operator's deliberate
// choice, not something this renderer blocks on the runtime's behalf. "No automatic
// inheritance" is enforced upstream (only literal values already present in the merged env
// can ever be selected; never a secretKeyRef), not by guessing sensitive names.
// render_test.go's TestReservedForwardEnvDenylist_MatchesVendoredSchema cross-checks both
// lists against the schema file so they cannot silently drift apart again.
var reservedForwardEnvNames = map[string]struct{}{
	"HOME":         {},
	"OPENCODE_BIN": {}, "OPENCODE_DISABLE_MODELS_FETCH": {}, "OPENCODE_DISABLE_PROJECT_CONFIG": {},
	"OPENCODE_MODELS_URL": {}, "OPENCODE_SERVER_PASSWORD": {},
}

var reservedForwardEnvPrefixes = []string{"ACH_", "XDG_", "OPENCODE_CONFIG", "PI_", "PIG_"}

// validateEngineForwardEnv enforces contract §5 on engine.forwardEnv.
func validateEngineForwardEnv(e *v1.EngineSpec, resolvedEnv []corev1.EnvVar) error {
	if e == nil {
		return nil
	}
	return validateForwardEnv("engine.forwardEnv", e.ForwardEnv, resolvedEnv)
}

// validateForwardEnv enforces contract §5 on names sent to the sandbox: ONLY literal values
// already present in the merged env — never a secretKeyRef source, never a reserved name/prefix,
// never a name absent from the merge. A violation is a configuration error, not a silent drop.
func validateForwardEnv(field string, names []string, resolvedEnv []corev1.EnvVar) error {
	env := indexEnv(resolvedEnv)
	for _, name := range names {
		for _, prefix := range reservedForwardEnvPrefixes {
			if strings.HasPrefix(name, prefix) {
				return fmt.Errorf("%s: %q is reserved (%s* namespace)", field, name, prefix)
			}
		}
		if _, reserved := reservedForwardEnvNames[name]; reserved {
			return fmt.Errorf("%s: %q is reserved", field, name)
		}
		e, ok := env[name]
		if !ok {
			return fmt.Errorf("%s: %q is not set in spec.env", field, name)
		}
		if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil {
			return fmt.Errorf("%s: %q is a secretKeyRef — only literal values may be forwarded to the engine (contract §5)", field, name)
		}
	}
	return nil
}

func renderPrompt(p *v1.AgentPromptSpec) *PromptBlock {
	if p == nil {
		return nil
	}
	sys := PromptSystemBlock{Type: p.System.Type}
	switch p.System.Type {
	case "text":
		sys.Text = p.System.Text
	case "file":
		sys.File = p.System.File
	case promptSystemTypeAch:
		sys.Ach = p.System.Ach
		sys.File = p.System.AchFile // legal: SystemAch allows optional file subpath
	}
	return &PromptBlock{System: sys, Compose: p.Compose}
}

func renderMemory(m *v1.MemorySpec) *MemoryBlock {
	if m == nil {
		return nil
	}
	out := &MemoryBlock{Type: m.Type}
	switch m.Type {
	case memoryTypeAchMemory:
		if m.AchMemory != nil {
			ab := &AchMemoryBlock{
				Endpoint:    m.AchMemory.Endpoint,
				McpServerID: m.AchMemory.McpServerID,
				Project:     m.AchMemory.Project,
			}
			if auth := m.AchMemory.Auth; auth != nil {
				// env is the bearer arm's only field; the ach arm renders {type: ach} alone.
				ab.Auth = &AchMemoryAuthBlock{Type: auth.Type}
				if auth.Type == memoryAuthTypeBearer {
					ab.Auth.Env = memoryAuthSecretEnvName
					ab.Auth.Header = auth.Header
				}
			}
			out.AchMemory = ab
		}
	}
	return out
}

// ResolveEngine deep-merges the agent engine over the profile engine per field. ForwardEnv
// is atomic (replace as a whole when present on the agent); Compaction merges per-field via
// ResolveCompaction, so an agent can flip e.g. just compaction.buffer. Result may alias
// profile memory — read-only.
func ResolveEngine(agent, profile *v1.EngineSpec) *v1.EngineSpec {
	if agent == nil {
		return profile
	}
	if profile == nil {
		return agent
	}
	out := *profile
	if agent.Type != nil {
		out.Type = agent.Type
	}
	if agent.ForwardEnv != nil {
		out.ForwardEnv = agent.ForwardEnv
	}
	if agent.DenyTools != nil {
		out.DenyTools = agent.DenyTools
	}
	if agent.StartupTimeoutSeconds != nil {
		out.StartupTimeoutSeconds = agent.StartupTimeoutSeconds
	}
	out.Compaction = ResolveCompaction(agent.Compaction, profile.Compaction)
	return &out
}

// ResolveCompaction deep-merges per field; Keep is one atomic sub-block (its only field,
// tokens, has no independent meaning to override alone).
func ResolveCompaction(agent, profile *v1.CompactionSpec) *v1.CompactionSpec {
	if agent == nil {
		return profile
	}
	if profile == nil {
		return agent
	}
	out := *profile
	if agent.Auto != nil {
		out.Auto = agent.Auto
	}
	if agent.Keep != nil {
		out.Keep = agent.Keep
	}
	if agent.Buffer != nil {
		out.Buffer = agent.Buffer
	}
	return &out
}

// ResolveLimits deep-merges the agent limits over the profile limits per field, so an agent
// can override one limit (e.g. maxSteps) without restating the rest. MaxSteps is the one
// required-non-pointer field (a deliberate, separately-blessed exception): the agent's
// value wins whenever it is non-zero, since admission guarantees a present limits block
// always carries a positive maxSteps — a zero on the agent side means "the agent's Limits
// literal didn't set it", not an explicit override. Result may alias profile memory —
// read-only.
func ResolveLimits(agent, profile *v1.LimitsSpec) *v1.LimitsSpec {
	if agent == nil {
		return profile
	}
	if profile == nil {
		return agent
	}
	out := *profile
	if agent.MaxActiveWorkspaces != nil {
		out.MaxActiveWorkspaces = agent.MaxActiveWorkspaces
	}
	if agent.MaxConcurrentInvocations != nil {
		out.MaxConcurrentInvocations = agent.MaxConcurrentInvocations
	}
	if agent.MaxConcurrentScripts != nil {
		out.MaxConcurrentScripts = agent.MaxConcurrentScripts
	}
	if agent.MaxInvocationSeconds != nil {
		out.MaxInvocationSeconds = agent.MaxInvocationSeconds
	}
	if agent.MaxQueuedTotal != nil {
		out.MaxQueuedTotal = agent.MaxQueuedTotal
	}
	if agent.IdempotencyWindowSeconds != nil {
		out.IdempotencyWindowSeconds = agent.IdempotencyWindowSeconds
	}
	if agent.MaxSteps != nil {
		out.MaxSteps = agent.MaxSteps
	}
	return &out
}

// ResolveSession deep-merges workspace.session per field.
func ResolveSession(agent, profile *v1.WorkspaceSessionSpec) *v1.WorkspaceSessionSpec {
	if agent == nil {
		return profile
	}
	if profile == nil {
		return agent
	}
	out := *profile
	if agent.IdleTimeoutSeconds != nil {
		out.IdleTimeoutSeconds = agent.IdleTimeoutSeconds
	}
	if agent.RetentionDays != nil {
		out.RetentionDays = agent.RetentionDays
	}
	return &out
}

// ResolveWorkspace deep-merges per field, Session included (ResolveSession). Persistence is
// atomic: an Agent's block replaces the profile's whole, since type and retentionDays are only
// valid together.
func ResolveWorkspace(agent, profile *v1.WorkspaceSpec) *v1.WorkspaceSpec {
	if agent == nil {
		return profile
	}
	if profile == nil {
		return agent
	}
	out := *profile
	if agent.IdleTimeoutSeconds != nil {
		out.IdleTimeoutSeconds = agent.IdleTimeoutSeconds
	}
	if agent.ShutdownTimeoutSeconds != nil {
		out.ShutdownTimeoutSeconds = agent.ShutdownTimeoutSeconds
	}
	if agent.MaxConcurrentSessions != nil {
		out.MaxConcurrentSessions = agent.MaxConcurrentSessions
	}
	if agent.Persistence != nil {
		out.Persistence = agent.Persistence
	}
	out.Session = ResolveSession(agent.Session, profile.Session)
	return &out
}

// ResolveArtifacts deep-merges per field, Enabled included (now a pointer): an agent
// overriding just MaxArtifactBytes/RetentionDays must not lose the profile's Enabled.
func ResolveArtifacts(agent, profile *v1.ArtifactsSpec) *v1.ArtifactsSpec {
	if agent == nil {
		return profile
	}
	if profile == nil {
		return agent
	}
	out := *profile
	if agent.Enabled != nil {
		out.Enabled = agent.Enabled
	}
	if agent.MaxArtifactBytes != nil {
		out.MaxArtifactBytes = agent.MaxArtifactBytes
	}
	if agent.RetentionDays != nil {
		out.RetentionDays = agent.RetentionDays
	}
	return &out
}

// ReferencedSecrets returns Secret NAME → sorted KEYS for key checks, salted content hashing
// and Secret watches: env secretKeyRefs, channel and memory auth, model and MCP header
// Secrets, and the ACH key.
func ReferencedSecrets(p v1.AgentProfile, a v1.Agent) map[string][]string {
	set := map[string]map[string]struct{}{}
	add := func(name, key string) {
		if set[name] == nil {
			set[name] = map[string]struct{}{}
		}
		set[name][key] = struct{}{}
	}
	for _, e := range ResolveEnv(a.Spec.Env, p.Spec.Control.Env) {
		if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil {
			add(e.ValueFrom.SecretKeyRef.Name, e.ValueFrom.SecretKeyRef.Key)
		}
	}
	for i := range a.Spec.Channels {
		ch := &a.Spec.Channels[i]
		switch ch.Type {
		case channelTypeWebhook, channelTypeWebhookScript:
			if ch.Webhook != nil && ch.Webhook.Auth.SecretRef != nil {
				add(ch.Webhook.Auth.SecretRef.Name, ch.Webhook.Auth.SecretRef.Key)
			}
		case channelTypeA2A:
			if ch.A2A != nil {
				add(ch.A2A.Auth.SecretRef.Name, ch.A2A.Auth.SecretRef.Key)
			}
		case channelTypeOpenAI:
			if ch.OpenAI != nil {
				add(ch.OpenAI.Auth.SecretRef.Name, ch.OpenAI.Auth.SecretRef.Key)
			}
		}
		if ch.Delivery != nil {
			for _, h := range ch.Delivery.Headers {
				if h.SecretKeyRef != nil {
					add(h.SecretKeyRef.Name, h.SecretKeyRef.Key)
				}
			}
		}
	}
	if ref := MemorySecretEnv(a); ref != nil {
		add(ref.SecretName, ref.Key)
	}
	if st := a.Spec.Standalone; st != nil {
		for _, h := range st.Model.Headers {
			if h.SecretKeyRef != nil {
				add(h.SecretKeyRef.Name, h.SecretKeyRef.Key)
			}
		}
		for _, srv := range st.McpServers {
			for _, h := range srv.Headers {
				if h.SecretKeyRef != nil {
					add(h.SecretKeyRef.Name, h.SecretKeyRef.Key)
				}
			}
		}
		for _, s := range st.Skills {
			for _, h := range s.Headers {
				if h.SecretKeyRef != nil {
					add(h.SecretKeyRef.Name, h.SecretKeyRef.Key)
				}
			}
		}
	}
	if ach := a.Spec.Ach; ach != nil {
		if ach.KeyFrom.SecretKeyRef != nil {
			add(ach.KeyFrom.SecretKeyRef.Name, ach.KeyFrom.SecretKeyRef.Key)
		}
		for _, srv := range ach.McpServers {
			for _, h := range srv.Headers {
				if h.SecretKeyRef != nil {
					add(h.SecretKeyRef.Name, h.SecretKeyRef.Key)
				}
			}
		}
	}
	out := make(map[string][]string, len(set))
	for name, keys := range set {
		out[name] = slices.Sorted(maps.Keys(keys))
	}
	return out
}

// RemovedFields names each field release A still declares but no longer runs, with its
// replacement. a is the resolved Agent (ResolveProfile), so a profile's engine.forwardEnv
// counts. The controller refuses such an Agent before Render, and operator validate fails on it.
// ponytail: release B deletes these fields and this check.
func RemovedFields(a v1.Agent) []string {
	var out []string
	for _, ch := range a.Spec.Channels {
		at := "spec.channels[" + ch.Name + "]"
		if ch.Type == channelTypeWebhookScript {
			out = append(out, at+".type webhook-script: use type webhook with hooks.runStart.control")
		}
		if ch.Script != nil {
			out = append(out, at+".script: use hooks.runStart.control")
		}
		if ch.Handoff != nil {
			out = append(out, at+".handoff: use hooks.runStart.control")
		}
	}
	if h := a.Spec.Hooks; h != nil {
		for _, m := range []struct {
			name string
			hook *v1.HookSpec
		}{
			{"workspaceStart", h.WorkspaceStart}, {"workspaceStop", h.WorkspaceStop},
			{"sessionStart", h.SessionStart}, {"sessionRestore", h.SessionRestore}, {"sessionSuspend", h.SessionSuspend},
		} {
			if m.hook == nil {
				continue
			}
			if m.hook.Script != "" {
				out = append(out, "spec.hooks."+m.name+".script: use hooks."+m.name+".sandbox.script")
			}
			if m.hook.TimeoutSeconds != nil {
				out = append(out, "spec.hooks."+m.name+".timeoutSeconds: use hooks."+m.name+".sandbox.timeoutSeconds")
			}
		}
	}
	if e := a.Spec.Engine; e != nil && e.ForwardEnv != nil {
		out = append(out, "spec.engine.forwardEnv of the Agent or its AgentProfile: use spec.sandbox.forwardEnv")
	}
	return out
}
