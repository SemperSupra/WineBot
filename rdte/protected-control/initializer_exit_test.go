package main

import (
	"strings"
	"testing"
)

func TestInitExitWitness(t *testing.T) {
	held := initSnapshot{CID: strings.Repeat("a", 64), Image: "sha256:" + strings.Repeat("b", 64), Project: "winebot-fixture", Service: "state-init", Generation: strings.Repeat("c", 64), StartedAt: "2026-12-09T08:00:00.123456789Z", FinishedAt: "0001-01-01T00:00:00Z", Status: "running", PID: 123, Running: true}
	done := held
	done.Status = "exited"
	done.Running = false
	done.PID = 0
	done.FinishedAt = "2026-12-09T08:00:00.123456790Z"
	cases := map[string]func(*initSnapshot, *initSnapshot, *bool){
		"valid":              func(h, d *initSnapshot, c *bool) {},
		"no_commit":          func(h, d *initSnapshot, c *bool) { *c = false },
		"replaced_cid":       func(h, d *initSnapshot, c *bool) { d.CID = strings.Repeat("d", 64) },
		"stale_generation":   func(h, d *initSnapshot, c *bool) { d.Generation = strings.Repeat("d", 64) },
		"restarted_same_cid": func(h, d *initSnapshot, c *bool) { d.StartedAt = "2026-12-09T08:00:00.123456788Z" },
		"wrong_image":        func(h, d *initSnapshot, c *bool) { d.Image = "sha256:" + strings.Repeat("d", 64) },
		"wrong_project":      func(h, d *initSnapshot, c *bool) { d.Project = "other" },
		"wrong_service":      func(h, d *initSnapshot, c *bool) { d.Service = "winebot" },
		"not_exited":         func(h, d *initSnapshot, c *bool) { d.Status = "created" },
		"nonzero":            func(h, d *initSnapshot, c *bool) { d.ExitCode = 1 },
		"oom":                func(h, d *initSnapshot, c *bool) { d.OOMKilled = true },
		"engine_error":       func(h, d *initSnapshot, c *bool) { d.Error = "synthetic" },
		"restart_count":      func(h, d *initSnapshot, c *bool) { d.RestartCount = 1 },
		"live_pid":           func(h, d *initSnapshot, c *bool) { d.PID = 123 },
		"prior_exit":         func(h, d *initSnapshot, c *bool) { h.FinishedAt = d.FinishedAt },
		"stale_finish":       func(h, d *initSnapshot, c *bool) { d.FinishedAt = h.StartedAt },
		"unknown_finish":     func(h, d *initSnapshot, c *bool) { d.FinishedAt = "unknown" },
		"never_held":         func(h, d *initSnapshot, c *bool) { h.Running = false },
	}
	for n, mutate := range cases {
		t.Run(n, func(t *testing.T) {
			h, d, c := held, done, true
			mutate(&h, &d, &c)
			if (initExitWitness(h, d, c) == nil) != (n == "valid") {
				t.Fatal("wrong result")
			}
		})
	}
}
