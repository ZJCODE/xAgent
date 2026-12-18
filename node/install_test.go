package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/gorilla/websocket"
)

func TestChangeMode(t *testing.T) {
	t.Chdir(t.TempDir())
	old := config{URL: "ws://localhost:8015", ID: platform + "-" + randomID(), Token: "dvc_original", Mode: "observer"}
	data, _ := json.Marshal(old)
	if err := os.WriteFile("node.json", data, 0600); err != nil {
		t.Fatal(err)
	}
	restart := func() error { return errors.New("restart failed") }
	if updateModeWithConsent("node.json", "full", restart, func(string) (desktopGrant, error) { return desktopGrant{window: true}, nil }) == nil {
		t.Fatal("restart failure ignored")
	}
	if updateMode("node.json", "invalid", func() error { return nil }) == nil {
		t.Fatal("invalid mode accepted")
	}
	if current, _ := os.ReadFile("node.json"); !bytes.Equal(data, current) {
		t.Fatal("config changed on error")
	}
	if err := updateMode("node.json", "operator", func() error { return nil }); err != nil {
		t.Fatal(err)
	}
	var got config
	current, _ := os.ReadFile("node.json")
	old.Mode = "operator"
	if json.Unmarshal(current, &got) != nil || got != old {
		t.Fatal("credential or identity changed")
	}
}

func TestReinstall(t *testing.T) {
	t.Chdir(t.TempDir())
	var revoked atomic.Bool
	var issued atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		token := r.Header.Get("Authorization")
		if token == "Bearer pair_expired" || (token == "Bearer dvc_original" && revoked.Load()) {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		var upgrader websocket.Upgrader
		ws, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer ws.Close()
		var reg struct {
			ID string `json:"device_id"`
		}
		if ws.ReadJSON(&reg) != nil {
			return
		}
		if token == "Bearer dvc_original" {
			t.Error("existing session displaced")
			return
		}
		issued.Add(1)
		ws.WriteJSON(object{"type": "paired", "device_id": reg.ID, "credential": "dvc_new"})
	}))
	defer server.Close()
	url := "ws" + strings.TrimPrefix(server.URL, "http")
	service := []byte("service")
	install := func(c config) (config, error) { return installConfig("node.json", "node", "unit", service, c) }
	old := config{URL: url, ID: platform + "-" + randomID(), Token: "dvc_original", Mode: "observer"}
	original, _ := json.Marshal(old)
	exe, _ := os.Executable()
	image, err := os.ReadFile(exe)
	if err != nil {
		t.Fatal(err)
	}
	for file, contents := range map[string][]byte{"node.json": original, "node": image, "unit": service, "workspace-file": []byte("keep")} {
		if err = os.WriteFile(file, contents, 0600); err != nil {
			t.Fatal(err)
		}
	}
	next := config{URL: url, ID: platform + "-" + randomID(), Token: "pair_new", Mode: "full"}
	if _, err = install(next); err == nil || !strings.Contains(err.Error(), "still paired") {
		t.Fatal(err)
	}
	revoked.Store(true)
	other := next
	other.URL += "/another-agent"
	if _, err = install(other); err == nil {
		t.Fatal("changed Agent")
	}
	expired := next
	expired.Token = "pair_expired"
	if _, err = install(expired); err == nil {
		t.Fatal("accepted expired code")
	}
	if current, _ := os.ReadFile("node.json"); !bytes.Equal(current, original) || issued.Load() != 0 {
		t.Fatal("modified original pairing")
	}
	got, err := install(next)
	if err != nil {
		t.Fatal(err)
	}
	next.Token = "dvc_new"
	saved, exists, err := existingInstall("node.json", "node", "unit", service)
	if err != nil || !exists || got != next || saved != next || issued.Load() != 1 {
		t.Fatal("wrong replacement")
	}
	if text, _ := os.ReadFile("workspace-file"); string(text) != "keep" {
		t.Fatal("workspace changed")
	}
	if _, _, err = existingInstall("node.json", "node", "unit", []byte("changed")); err == nil {
		t.Fatal("accepted mismatched service")
	}
}

func TestDesktopConsentPersistsAndRevokes(t *testing.T) {
	if nativeStep == nil {
		t.Skip("requires native build")
	}
	t.Chdir(t.TempDir())
	c := config{URL: "ws://localhost:8015", ID: platform + "-" + randomID(), Mode: "full", Token: "dvc_old"}
	data, _ := json.Marshal(c)
	if err := os.WriteFile("node.json", data, 0600); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		mode         string
		allowDisplay bool
	}{
		{"full", true}, {"full", false}, {"full", true}, {"operator", false},
	} {
		prompts := 0
		err := updateModeWithConsent("node.json", test.mode, func() error { return nil }, func(string) (desktopGrant, error) {
			prompts++
			return desktopGrant{window: true, display: test.allowDisplay}, nil
		})
		if err != nil {
			t.Fatal(err)
		}
		b, err := os.ReadFile("node.json")
		var got config
		full := test.mode == "full"
		if err != nil || json.Unmarshal(b, &got) != nil || got.ID != c.ID || got.Token != c.Token ||
			got.hasManagedDesktop() != full || got.DisplayAllowed != test.allowDisplay || (prompts == 1) != full {
			t.Fatal("wrong grant, identity, or prompt count")
		}
	}
}

func TestInstallBinaryReuse(t *testing.T) {
	t.Chdir(t.TempDir())
	image := []byte("original")
	if err := installBinary("node", image, false); err != nil {
		t.Fatal(err)
	}
	before, _ := os.Stat("node")
	if err := installBinary("node", image, true); err != nil {
		t.Fatal(err)
	}
	after, _ := os.Stat("node")
	if !os.SameFile(before, after) {
		t.Fatal("identical binary was replaced")
	}
	if err := installBinary("node", []byte("new"), true); err != nil {
		t.Fatal(err)
	}
	changed, _ := os.Stat("node")
	if os.SameFile(before, changed) {
		t.Fatal("different binary was reused")
	}
}

func TestPermissionRequestIsLocalAndSingleUse(t *testing.T) {
	t.Chdir(t.TempDir())
	for _, id := range []string{"old", "current"} {
		if err := os.WriteFile("node.json.permissions", []byte(id), 0600); err != nil {
			t.Fatal(err)
		}
		if consumePermissionRequest("node.json", "current") != (id == "current") {
			t.Fatal(id)
		}
		if consumePermissionRequest("node.json", "current") {
			t.Fatal("repeated request")
		}
	}
}
