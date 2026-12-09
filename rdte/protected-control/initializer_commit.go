//go:build linux

package main

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"syscall"
)

// A binding label, not a credential. The caller must independently verify
// exact held initializer identity, membership and exclusive writer custody.
func (e *emergencyDispatch) initializerGeneration() string {
	return fmt.Sprintf("%x", sha256.Sum256([]byte(fmt.Sprintf("winebot-init/v1:%d:%s", e.gate.generation, e.gate.scope))))
}

// Only the synchronous trusted dispatch callback may invoke this method.
// fd is an exclusively owned O_NONBLOCK pipe writer, never an arbitrary
// socket or user-supplied descriptor. Caller owns close, abort, and exit
// observation; a successful write is NOT proof of delivery or of effects.
// Any error must propagate to the writer gate (no retry or automatic release).
func (e *emergencyDispatch) commitHeldInitializer(fd int) error {
	e.mu.Lock()
	if !e.inFlight || !e.submitted || e.returned || e.requested || e.ctx.Err() != nil || e.initCommitAttempted {
		e.mu.Unlock()
		return errors.New("initializer commitment refused")
	}
	e.initCommitAttempted = true
	e.mu.Unlock()
	if fd < 3 {
		return errors.New("initializer descriptor refused")
	}
	var stat syscall.Stat_t
	if err := syscall.Fstat(fd, &stat); err != nil || stat.Mode&syscall.S_IFMT != syscall.S_IFIFO {
		return errors.New("not a pipe")
	}
	flags, _, errno := syscall.Syscall(syscall.SYS_FCNTL, uintptr(fd), syscall.F_GETFL, 0)
	if errno != 0 || flags&syscall.O_NONBLOCK == 0 || flags&syscall.O_ACCMODE != syscall.O_WRONLY {
		return errors.New("not an exclusive nonblocking pipe writer")
	}
	g := e.gate
	d, l, err := acquireStop(g.root, g.uid)
	if err != nil {
		return err
	}
	defer d.Close()
	defer l.Close()
	s, err := lifecycleRead(g.root, g.uid)
	if err != nil {
		return err
	}
	if s.Phase != "RUNNING" || s.Generation != g.generation || s.Scope != g.scope {
		return errors.New("initializer generation mismatch")
	}
	if err = requireNoDurableStop(g.root, g.uid); err != nil {
		return err
	}
	// The local STOP latch must remain responsive during filesystem reads.
	// Only the final nonblocking write holds both locks.
	e.mu.Lock()
	defer e.mu.Unlock()
	if !e.inFlight || e.returned || e.requested || e.ctx.Err() != nil {
		return errors.New("initializer commitment refused")
	}
	// One 7-byte COMMIT frame, well below Linux PIPE_BUF. Never loop or wait
	// under the STOP lock. Preparation has been sent separately.
	n, err := syscall.Write(fd, []byte("COMMIT\n"))
	if err != nil || n != 7 {
		return errors.New("initializer commitment unknown or refused")
	}
	return nil
}
