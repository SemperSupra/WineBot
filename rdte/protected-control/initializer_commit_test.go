package main

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

func initializerCommitFixture(t *testing.T) *emergencyDispatch {
	t.Helper()
	root := t.TempDir()
	if err := os.Chmod(root, 0700); err != nil {
		t.Fatal(err)
	}
	uid := uint32(os.Geteuid())
	if err := lifecycleProvision(root, uid); err != nil {
		t.Fatal(err)
	}
	g, err := reserveWriterGate(root, uid, 0, func() (bool, error) { return false, nil })
	if err != nil {
		t.Fatal(err)
	}
	e, err := newEmergencyDispatch(g)
	if err != nil {
		t.Fatal(err)
	}
	return e
}
func TestInitializerCommit(t *testing.T) {
	for _, mode := range []string{"normal", "local_stop", "durable_stop", "corrupt_stop", "lock_busy", "full_pipe", "disconnected", "blocking", "foreign_generation", "invalid_fd", "replay"} {
		t.Run(mode, func(t *testing.T) {
			e := initializerCommitFixture(t)
			var f [2]int
			if err := syscall.Pipe2(f[:], syscall.O_NONBLOCK|syscall.O_CLOEXEC); err != nil {
				t.Fatal(err)
			}
			defer func() {
				if f[0] >= 0 {
					_ = syscall.Close(f[0])
				}
			}()
			defer syscall.Close(f[1])
			if len(e.initializerGeneration()) != 64 {
				t.Fatal("bad generation")
			}
			if err := e.commitHeldInitializer(f[1]); err == nil {
				t.Fatal("commit outside dispatch")
			}
			err := e.run(func(context.Context) error {
				switch mode {
				case "local_stop":
					e.requestStop()
				case "durable_stop":
					if err := requestDurableStop(e.gate.root, e.gate.uid, e.gate.generation, e.gate.scope); err != nil {
						t.Fatal(err)
					}
				case "corrupt_stop":
					if err := os.WriteFile(filepath.Join(e.gate.root, durableStopName), []byte("{"), 0600); err != nil {
						t.Fatal(err)
					}
				case "lock_busy":
					d, l, err := acquireStop(e.gate.root, e.gate.uid)
					if err != nil {
						t.Fatal(err)
					}
					defer d.Close()
					defer l.Close()
				case "full_pipe":
					for {
						_, err := syscall.Write(f[1], make([]byte, 4096))
						if err == syscall.EAGAIN {
							break
						}
						if err != nil {
							t.Fatal(err)
						}
					}
				case "disconnected":
					if err := syscall.Close(f[0]); err != nil {
						t.Fatal(err)
					}
					f[0] = -1
				case "foreign_generation":
					d, err := os.Open(e.gate.root)
					if err != nil {
						t.Fatal(err)
					}
					defer d.Close()
					if err = lifecycleWrite(e.gate.root, d, lifecycleRecord{Schema: lifecycleSchema, Generation: e.gate.generation + 1, Phase: "RUNNING", Scope: e.gate.scope}, nil); err != nil {
						t.Fatal(err)
					}
				case "invalid_fd":
					return e.commitHeldInitializer(1)
				case "blocking":
					if err := syscall.SetNonblock(f[1], false); err != nil {
						t.Fatal(err)
					}
				}
				start := time.Now()
				err := e.commitHeldInitializer(f[1])
				if time.Since(start) > time.Second {
					t.Fatal("commit stalled")
				}
				if mode == "replay" {
					if err != nil {
						t.Fatal(err)
					}
					if e.commitHeldInitializer(f[1]) == nil {
						t.Fatal("repeat commit")
					}
				}
				return err
			})
			good := mode == "normal" || mode == "replay"
			if (err == nil) != good {
				t.Fatalf("unexpected result %v", err)
			}
			if mode != "disconnected" {
				var got []byte
				for {
					buf := make([]byte, 4096)
					n, err := syscall.Read(f[0], buf)
					if err == syscall.EAGAIN {
						break
					}
					if err != nil {
						t.Fatal(err)
					}
					if n == 0 {
						break
					}
					got = append(got, buf[:n]...)
				}
				if good && !bytes.Equal(got, []byte("COMMIT\n")) {
					t.Fatalf("wrong bytes %q", got)
				}
				if !good && mode != "full_pipe" && len(got) != 0 {
					t.Fatal("unexpected commit")
				}
				if mode == "full_pipe" && !bytes.Equal(got, make([]byte, len(got))) {
					t.Fatal("commit in full pipe")
				}
			}
			if !good {
				if e.gate.stopAndReconcile() == nil {
					t.Fatal("ambiguous generation released")
				}
			}
		})
	}
}
