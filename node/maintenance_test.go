package main

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

func testInstallation(t *testing.T) installation {
	t.Helper()
	t.Chdir(t.TempDir())
	for _, f := range []string{"binary", "unit", "settings", "workspace-file"} {
		if err := os.WriteFile(f, []byte("before"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	return installation{binary: "binary", unit: "unit", settings: "settings", socket: "status.sock",
		restart: func() error { return nil }}
}

func TestUpdateGuards(t *testing.T) {
	i := testInstallation(t)
	n := newNode(config{ID: "id"})
	n.unitPath = i.unit
	n.online.Store(true)
	l, err := n.listenHealth(i.socket)
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	if err := i.doctor(n.config); err != nil {
		t.Fatal(err)
	}
	content := "before"
	next := "1.0.1"
	downloads := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/a/test/api/"+platform+"-node/") || r.Header.Get("Authorization") != "" {
			t.Error("wrong origin path or leaked token")
		}
		if strings.HasSuffix(r.URL.Path, ".sha256") {
			w.Header().Set("X-XAgent-Node-Version", next)
			fmt.Fprintf(w, "%x", sha256.Sum256([]byte(content)))
		} else {
			downloads++
			fmt.Fprint(w, "tampered")
		}
	}))
	defer server.Close()
	c := config{URL: "ws" + strings.TrimPrefix(server.URL, "http") + "/a/test", Token: "dvc_private"}
	i.restart = func() error { t.Fatal("unexpected restart"); return nil }
	if err := i.update(c); err != nil || downloads != 0 {
		t.Fatal(err)
	}
	content = "after"
	next = "0.9.0"
	if err := i.update(c); err == nil || downloads != 0 {
		t.Fatal("downgraded")
	}
	next = "99.1.0"
	if err := i.update(c); err == nil || !strings.Contains(err.Error(), "SHA-256") {
		t.Fatal(err)
	}
	for _, f := range []string{i.settings, i.binary, i.unit, "workspace-file"} {
		if b, _ := os.ReadFile(f); string(b) != "before" {
			t.Fatal(f)
		}
	}
}

func TestMaintenanceBlocksBusyNode(t *testing.T) {
	i := testInstallation(t)
	n := newNode(config{})
	n.unitPath = i.unit
	result, err := n.start("sleep 15", "busy", time.Millisecond)
	if err != nil {
		t.Fatal(err)
	}
	defer n.lookup(result["job_id"].(string), true)
	if err = i.replace([]byte("unused"), func() error { return nil }); err == nil || !strings.Contains(err.Error(), "busy") {
		t.Fatal(err)
	}
	if b, _ := os.ReadFile(i.binary); string(b) != "before" {
		t.Fatal("changed during job")
	}
	n.lookup(result["job_id"].(string), true)
	select {
	case <-n.events:
	case <-time.After(3 * time.Second):
		t.Fatal("job still active")
	}
	gate, err := serviceLock(i.unit, true)
	if err != nil {
		t.Fatal(err)
	}
	defer gate.Close()
	if _, err = n.start("touch unexpected", "blocked", time.Second); err == nil {
		t.Fatal("started during update")
	}
}

func TestAtomicRollback(t *testing.T) {
	i := testInstallation(t)
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(exe)
	if err != nil {
		t.Fatal(err)
	}
	old, _ := os.Stat(i.binary)
	restarted := 0
	i.restart = func() error { restarted++; return nil }
	failure := errors.New("failed readiness check")
	err = i.replace(data, func() error {
		if b, _ := os.ReadFile(i.binary); !bytes.Equal(b, data) {
			t.Error("candidate missing")
		}
		return failure
	})
	now, _ := os.Stat(i.binary)
	if !errors.Is(err, failure) || restarted != 1 || !os.SameFile(old, now) {
		t.Fatalf("rollback: %v, restarts=%d", err, restarted)
	}
	if err = i.replace(data, func() error { return nil }); err != nil {
		t.Fatal(err)
	}
	for _, f := range []string{i.settings, i.unit, "workspace-file"} {
		if b, _ := os.ReadFile(f); string(b) != "before" {
			t.Fatal(f)
		}
	}
}

func TestStatusOnlyPromptsOnExplicitRequest(t *testing.T) {
	if platform != "mac" || nativeStep == nil {
		t.Skip("requires Mac desktop build")
	}
	i := testInstallation(t)
	prevRequest, prevRead := requestPermissions, desktopPermissions
	defer func() { requestPermissions = prevRequest; desktopPermissions = prevRead }()
	prompts := make(chan bool, 2)
	requestPermissions = func() { prompts <- true }
	desktopPermissions = func() object { return object{"supported": true, "screen_recording": true, "accessibility": false} }
	n := newNode(config{ID: "mac-test", Mode: "full", DesktopAllowed: true})
	listener, err := n.listenHealth(i.socket)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	s, err := i.status(false)
	if err != nil || missingPermission(s.Desktop) != "Accessibility" || len(prompts) != 0 {
		t.Fatal(err)
	}
	if _, err = i.status(true); err != nil {
		t.Fatal(err)
	}
	select {
	case <-prompts:
	case <-time.After(time.Second):
		t.Fatal("no prompt")
	}
}
