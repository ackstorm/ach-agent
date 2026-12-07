// SPDX-License-Identifier: Apache-2.0

package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"maps"
	"slices"
	"strings"

	"github.com/ackstorm/ach-agent/operator/internal/controller"
	"github.com/ackstorm/ach-agent/operator/internal/render"
)

// runRender prints the four lines a local launcher reads (plan: the contract between render and
// the launcher): capability server, dev.ach.profile, the shell variables to pass, the JSON.
// Documents other than Agent are skipped.
func runRender(args []string, stdin io.Reader, out io.Writer) error {
	fs := flag.NewFlagSet("render", flag.ContinueOnError)
	var files fileList
	dev := fs.Bool("dev", false, "render for a local run")
	fs.Var(&files, "f", "file with the Agent, or - for stdin (repeatable)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if !*dev || len(files) == 0 {
		return errors.New("usage: operator render --dev -f <file> [-f <file>...]")
	}
	_, agents, err := readDocs(files, stdin, true)
	if err != nil {
		return err
	}
	if len(agents) != 1 {
		return fmt.Errorf("want one Agent in the files, found %d", len(agents))
	}
	a := agents[0]
	a.Namespace = "local"
	if a.UID == "" {
		a.UID = "00000000-0000-0000-0000-000000000000"
	}
	if err := controller.Validate(render.LocalProfile(), a); err != nil {
		return fmt.Errorf("Agent %s: %w", a.Name, err)
	}
	r, err := render.RenderDev(a)
	if err != nil {
		return fmt.Errorf("Agent %s: %w", a.Name, err)
	}
	raw, err := json.Marshal(r)
	if err != nil {
		return err
	}
	var profile string
	if a.Spec.Dev != nil && a.Spec.Dev.Ach != nil {
		profile = a.Spec.Dev.Ach.Profile
	}
	vars := slices.Compact(slices.Sorted(maps.Values(r.Secrets)))
	fmt.Fprintf(out, "%s\n%s\n%s\n%s\n", r.Config.Capability.Server, profile, strings.Join(vars, " "), raw)
	return nil
}
