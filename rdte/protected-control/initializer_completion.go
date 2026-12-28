//go:build linux

package main

import (
	"context"
	"errors"
	"syscall"
	"time"
)

// completePreparedInitializer is an internal composition seam for the sole
// trusted synchronous dispatch callback. It consumes an exclusively owned,
// already-prepared pipe writer. verifyMembership must independently verify
// the exact held process and retained kernel scope; waitExit must query the
// exact container through a trusted engine reader with bounded cancellation.
// Neither callback may derive authority from guest data. Success is an exit
// witness only, not permission to start runtime, clear quarantine or release
// the generation. The eventual launcher must serialize subsequent admission
// against STOP within the same protected dispatch.
func (e *emergencyDispatch) completePreparedInitializer(
	ctx context.Context, fd int, held initSnapshot, image, project string,
	verifyMembership func(context.Context, initSnapshot) error,
	waitExit func(context.Context, string) (initSnapshot, error),
) error {
	if fd < 3 {
		return errors.New("initializer descriptor refused")
	}
	defer func() {
		if fd >= 3 {
			_ = syscall.Close(fd)
		}
	}()
	bad := errors.New("initializer admission or completion refused")
	if ctx == nil || ctx.Err() != nil || verifyMembership == nil || waitExit == nil {
		return bad
	}
	s := e.status()
	if !s.InFlight || !s.Submitted || s.Returned || s.StopRequested || e.observeExternalStop() {
		return bad
	}
	if held.Generation != e.initializerGeneration() || held.Image != image || held.Project != project ||
		!initHex.MatchString(held.CID) || !initImage.MatchString(image) || project == "" || held.Service != "state-init" ||
		held.Status != "running" || !held.Running || held.PID <= 0 || held.ExitCode != 0 ||
		held.RestartCount != 0 || held.Paused || held.Restarting || held.Dead || held.OOMKilled || held.Error != "" {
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
	if err = verifyMembership(ctx, held); err != nil || ctx.Err() != nil {
		return bad
	}
	if err = e.commitHeldInitializer(fd); err != nil {
		return err
	}
	// The transport owns exactly one writer. Never retry close on Linux:
	// the descriptor can already have been released even on error.
	err = syscall.Close(fd)
	fd = -1
	if err != nil {
		return bad
	}
	exited, err := waitExit(ctx, held.CID)
	if err != nil || ctx.Err() != nil || e.observeExternalStop() || e.status().StopRequested {
		return bad
	}
	return initExitWitness(held, exited, true)
}
