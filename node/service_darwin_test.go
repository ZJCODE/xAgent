package main

import (
	"bytes"
	"os/exec"
	"strings"
	"testing"
)

func TestLaunchAgent(t *testing.T) {
	home := t.TempDir() + "/Mac & Test"
	t.Setenv("HOME", home)
	p, err := paths()
	if err != nil {
		t.Fatal(err)
	}
	content := plist(p)
	check := exec.Command("/usr/bin/plutil", "-lint", "-")
	check.Stdin = bytes.NewReader(content)
	if data, err := check.CombinedOutput(); err != nil {
		t.Fatal(err, string(data))
	}
	if !strings.Contains(string(content), "Mac &amp; Test") || !strings.Contains(string(content), "<string>run</string>") || strings.Contains(string(content), "node.json") {
		t.Fatal(string(content))
	}
	if !strings.HasPrefix(p.workspace, home+"/") || !strings.HasPrefix(p.unit, home+"/Library/LaunchAgents/") {
		t.Fatal(p)
	}
}

func TestMacMetrics(t *testing.T) {
	m := object{}
	memoryStats(m, "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 8.\nFile-backed pages: 8.\nAnonymous pages: 32.\nPages wired down: 8.\nPages occupied by compressor: 8.")
	if m["memory_pct"] != int64(75) || m["memory_mib"] != int64(1) {
		t.Fatal(m)
	}
	actual := metrics()
	for _, key := range []string{"load", "cpus", "memory_pct", "disk_pct"} {
		if _, ok := actual[key]; !ok {
			t.Fatalf("missing %s in %v", key, actual)
		}
	}
}
