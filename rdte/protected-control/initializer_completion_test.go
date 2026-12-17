//go:build linux

package main

import (
	"bytes"
	"context"
	"errors"
	"strings"
	"syscall"
	"testing"
)

func TestCompletePreparedInitializer(t *testing.T) {
	for _, mode := range []string{"valid", "wrong_generation", "wrong_image", "membership_denied", "stop_before_commit", "stop_after_commit", "replacement", "wait_error", "missing_wait", "bad_start"} {
		t.Run(mode, func(t *testing.T) {
			e := initializerCommitFixture(t)
			var pipe [2]int
			if err := syscall.Pipe2(pipe[:], syscall.O_NONBLOCK|syscall.O_CLOEXEC); err != nil {
				t.Fatal(err)
			}
			defer syscall.Close(pipe[0])
			gen := e.initializerGeneration()
			prep := []byte(gen + "\n")
			if n, err := syscall.Write(pipe[1], prep); err != nil || n != len(prep) {
				syscall.Close(pipe[1])
				t.Fatal("prepare failed")
			}
			image := "sha256:" + strings.Repeat("b", 64)
			h := initSnapshot{CID: strings.Repeat("a", 64), Image: image, Project: "fixture", Service: "state-init",
				Generation: gen, StartedAt: "2026-12-09T08:00:00.123456789Z", FinishedAt: "0001-01-01T00:00:00Z",
				Status: "running", PID: 123, Running: true}
			d := h
			d.Status, d.PID, d.Running = "exited", 0, false
			d.FinishedAt = "2026-12-09T08:00:00.123456790Z"
			if mode == "wrong_generation" { h.Generation = strings.Repeat("c", 64) }
			if mode == "wrong_image" { h.Image = "sha256:" + strings.Repeat("d", 64) }
			if mode == "bad_start" { h.StartedAt = "unknown" }
			if mode == "replacement" { d.CID = strings.Repeat("d", 64) }
			membershipCalls, waitCalls := 0, 0
			verify := func(ctx context.Context, s initSnapshot) error {
				membershipCalls++
				if mode == "membership_denied" { return errors.New("synthetic membership refusal") }
				if mode == "stop_before_commit" { e.requestStop() }
				if s.CID != h.CID { return errors.New("wrong membership subject") }
				return nil
			}
			wait := func(ctx context.Context, cid string) (initSnapshot, error) {
				waitCalls++
				if cid != h.CID { t.Fatal("wrong wait subject") }
				if mode == "stop_after_commit" { e.requestStop() }
				if mode == "wait_error" { return initSnapshot{}, errors.New("synthetic unavailable engine") }
				return d, nil
			}
			if mode == "missing_wait" { wait = nil }
			called := false
			err := e.run(func(ctx context.Context) error {
				called = true
				return e.completePreparedInitializer(ctx, pipe[1], h, image, "fixture", verify, wait)
			})
			if !called { syscall.Close(pipe[1]); t.Fatal("dispatch not executed") }
			if (err == nil) != (mode == "valid") { t.Fatalf("unexpected result: %v", err) }
			var got []byte
			for {
				buf := make([]byte, 256)
				n, readErr := syscall.Read(pipe[0], buf)
				if readErr != nil { t.Fatalf("writer did not close or read failed: %v", readErr) }
				if n == 0 { break }
				got = append(got, buf[:n]...)
			}
			committed := mode == "valid" || mode == "stop_after_commit" || mode == "replacement" || mode == "wait_error"
			want := append([]byte{}, prep...)
			if committed { want = append(want, []byte("COMMIT\n")...) }
			if !bytes.Equal(got, want) { t.Fatalf("unexpected transport bytes: %q", got) }
			if (waitCalls == 1) != committed || waitCalls > 1 || membershipCalls > 1 { t.Fatal("unexpected callback counts") }
			if mode != "valid" && (!e.status().Ambiguous || e.gate.stopAndReconcile() == nil) {
				t.Fatal("failed dispatch did not retain ambiguity")
			}
		})
	}
}
