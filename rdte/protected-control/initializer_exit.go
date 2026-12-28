package main

import (
	"errors"
	"regexp"
	"time"
)

// Snapshot fields come from a trusted engine reader, not the guest. The caller
// owns scope membership, PID birth, exclusive transport, STOP and effect authority.
// This witness never grants launch authority or releases a generation.
type initSnapshot struct {
	CID, Image, Project, Service, Generation, StartedAt, FinishedAt, Status string
	PID, ExitCode, RestartCount                                             int
	Running, Paused, Restarting, Dead, OOMKilled                            bool
	Error                                                                   string
}

var initHex = regexp.MustCompile(`^[0-9a-f]{64}$`)
var initImage = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)

func initExitWitness(held, exited initSnapshot, committed bool) error {
	bad := errors.New("initializer completion unknown")
	if !committed || !initHex.MatchString(held.CID) || !initHex.MatchString(held.Generation) || !initImage.MatchString(held.Image) || held.Project == "" || held.Service != "state-init" {
		return bad
	}
	if held.Status != "running" || !held.Running || held.PID <= 0 || held.ExitCode != 0 || held.RestartCount != 0 || held.Paused || held.Restarting || held.Dead || held.OOMKilled || held.Error != "" {
		return bad
	}
	if exited.CID != held.CID || exited.Generation != held.Generation || exited.Image != held.Image || exited.Project != held.Project || exited.Service != held.Service || exited.StartedAt != held.StartedAt {
		return bad
	}
	if exited.Status != "exited" || exited.Running || exited.PID != 0 || exited.ExitCode != 0 || exited.RestartCount != 0 || exited.Paused || exited.Restarting || exited.Dead || exited.OOMKilled || exited.Error != "" {
		return bad
	}
	start, err := time.Parse(time.RFC3339Nano, held.StartedAt)
	if err != nil || start.IsZero() {
		return bad
	}
	prior, err := time.Parse(time.RFC3339Nano, held.FinishedAt)
	if err != nil || !prior.IsZero() {
		return bad
	}
	finish, err := time.Parse(time.RFC3339Nano, exited.FinishedAt)
	if err != nil || !finish.After(start) {
		return bad
	}
	return nil
}
