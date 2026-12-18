package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/gorilla/websocket"
	"image"
	"image/jpeg"
	"image/png"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestDesktopRegistration(t *testing.T) {
	for _, mode := range []string{"observer", "operator", "full"} {
		c := config{Mode: mode, DesktopAllowed: true}
		for _, token := range []string{"pair_test", "dvc_test"} {
			c.Token = token
			count := 0
			for _, cap := range c.registrationCapabilities() {
				if cap["name"] == "computer" {
					count++
				}
			}
			want := 0
			if platform == "mac" && mode == "full" && nativeStep != nil {
				want = 1
			}
			if count != want {
				t.Fatalf("mode %s got %d desktop capabilities, want %d", mode, count, want)
			}
		}
	}
}

func TestDesktopExpiry(t *testing.T) {
	d := desktopSession{ctx: context.Background(), frame: "old", expires: time.Now().Add(-time.Second)}
	_, _, err := d.step(config{}, json.RawMessage(`{"action":"type","text":"x","frame_id":"old"}`))
	if err == nil || d.frame != "" {
		t.Fatal("expired frame accepted")
	}
}

func TestOldFullConfigNeedsLocalDesktopConsent(t *testing.T) {
	c := config{Mode: "full"}
	if c.hasManagedDesktop() {
		t.Fatal("legacy config gained unattended access")
	}
}

func TestDesktopPolicy(t *testing.T) {
	d := desktopSession{frame: "current", width: 640, height: 360}
	x, y := 639, 359
	a := desktopAction{Type: "click", Frame: "current", X: &x, Y: &y}
	if err := d.validate(a); err != nil {
		t.Fatal(err)
	}
	x++
	for _, bad := range []desktopAction{
		a, {Type: "click", Frame: "current"}, {Type: "keypress", Frame: "current", Key: "command"},
		{Type: "type", Frame: "current", Text: "hello\n"}, {Type: "type", Frame: "old", Text: "hello"},
		{Type: "shell", Frame: "current"},
	} {
		if d.validate(bad) == nil {
			t.Errorf("accepted %+v", bad)
		}
	}
}

func TestDesktopBatchPreflight(t *testing.T) {
	d := desktopSession{frame: "now", width: 50, height: 50}
	x := 12
	click := desktopAction{Type: "click", X: &x, Y: &x}
	write := desktopAction{Type: "type", Text: "hello"}
	enter := desktopAction{Type: "keypress", Key: "enter"}
	check := func(valid bool, actions ...desktopAction) {
		t.Helper()
		err := d.validate(desktopAction{Type: "batch", Frame: "now", Actions: actions})
		if (err == nil) != valid {
			t.Fatalf("unexpected preflight %v for %+v", err, actions)
		}
	}
	check(true, click, write, enter)
	check(false, enter, click)
	check(false, click, desktopAction{Type: "batch", Actions: []desktopAction{click, write}})
	check(false, click, desktopAction{Type: "observe"})
	check(false, click)
	check(false, click, click, click, click, click, click, click)
	check(false, write, desktopAction{Type: "click", X: &x})
	d.target = "demo"
	check(false, click, click)
}

func TestDesktopKeysAreAppIndependent(t *testing.T) {
	for _, target := range []string{"com.apple.calculator", "com.apple.TextEdit", "com.apple.Safari"} {
		d := desktopSession{frame: "observed", target: target}
		for _, key := range []string{"3", "C", "+", "="} {
			if d.validate(desktopAction{Type: "keypress", Frame: "observed", Key: key}) == nil {
				t.Fatalf("%s accepted app-specific key %q", target, key)
			}
		}
	}
}

func TestPingWhileCommandBlocked(t *testing.T) {
	ping := make(chan struct{}, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		up := websocket.Upgrader{}
		ws, err := up.Upgrade(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		defer ws.Close()
		ws.SetPingHandler(func(string) error {
			select {
			case ping <- struct{}{}:
			default:
			}
			return nil
		})
		ws.ReadMessage()
	}))
	defer server.Close()
	ws, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(server.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer ws.Close()
	done := make(chan struct{})
	defer close(done)
	go keepAlive(ws, done, 10*time.Millisecond)
	// Simulate a blocked data writer through multiple heartbeat intervals.
	for range 3 {
		select {
		case <-ping:
		case <-time.After(2 * time.Second):
			t.Fatal("missing heartbeat")
		}
	}
}

func TestPermissionChangesOverLiveConnection(t *testing.T) {
	if platform != "mac" || nativeStep == nil {
		t.Skip("requires Mac desktop build")
	}
	old := desktopPermissions
	defer func() { desktopPermissions = old }()
	allowed := false
	desktopPermissions = func() object {
		allowed = !allowed
		return object{"supported": true, "accessibility": allowed, "screen_recording": allowed}
	}
	results := make(chan []bool, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		up := websocket.Upgrader{}
		ws, err := up.Upgrade(w, r, nil)
		if err != nil {
			results <- nil
			return
		}
		defer ws.Close()
		ws.SetReadDeadline(time.Now().Add(12 * time.Second))
		ws.WriteJSON(object{"type": "node_ready", "device_id": "mac-test"})
		var states []bool
		for len(states) < 2 {
			var msg struct {
				Type    string
				Desktop *struct{ Accessibility bool }
			}
			if ws.ReadJSON(&msg) != nil || msg.Type != "node_metrics" || msg.Desktop == nil {
				break
			}
			states = append(states, msg.Desktop.Accessibility)
		}
		results <- states
	}))
	defer server.Close()
	ws, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(server.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	n := newNode(config{ID: "mac-test", Mode: "full", DesktopAllowed: true})
	n.session(ws)
	if states := <-results; len(states) != 2 || !states[0] || states[1] {
		t.Fatal(states)
	}
}

func TestReadOnlyCaptureCannotAuthorizeInput(t *testing.T) {
	old := nativeStep
	defer func() { nativeStep = old }()
	var img bytes.Buffer
	if err := png.Encode(&img, image.NewRGBA(image.Rect(0, 0, 10, 10))); err != nil {
		t.Fatal(err)
	}
	captures := 0
	nativeStep = func(context.Context, string, string, []byte) ([]byte, error) {
		captures++
		return append([]byte("read-only\n"), img.Bytes()...), nil
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(201) }))
	defer server.Close()
	c := config{URL: "ws" + strings.TrimPrefix(server.URL, "http"), ID: "mac-test"}
	d := desktopSession{ctx: context.Background(), target: frontmost, scope: "old", frame: "prior", expires: time.Now().Add(time.Minute)}
	result, attachment, err := d.step(c, json.RawMessage(`{}`))
	if err != nil || attachment == "" || result["read_only"] != true || result["frame_id"] != nil || d.frame != "" {
		t.Fatal(err, result)
	}
	for _, raw := range []string{`{"action":"click","frame_id":"prior","x":1,"y":1}`, `{"action":"type","text":"x"}`, `{"action":"keypress","key":"enter"}`, `{"action":"batch","actions":[]}`} {
		if _, _, err = d.step(c, json.RawMessage(raw)); err == nil {
			t.Fatal(raw)
		}
	}
	if captures != 1 {
		t.Fatal("input dispatched after read-only capture")
	}
}

func TestDisplayConsentAndJPEGUpload(t *testing.T) {
	if platform != "mac" {
		t.Skip("Mac only")
	}
	old := nativeStep
	defer func() { nativeStep = old }()
	var img bytes.Buffer
	if err := jpeg.Encode(&img, image.NewRGBA(image.Rect(0, 0, 48, 32)), nil); err != nil {
		t.Fatal(err)
	}
	calls := 0
	nativeStep = func(_ context.Context, target, previous string, raw []byte) ([]byte, error) {
		calls++
		if target != frontmost || !bytes.Contains(raw, []byte(`"scope":"display"`)) {
			t.Fatal(target, string(raw))
		}
		return append([]byte("read-only\n"), img.Bytes()...), nil
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		contents, err := io.ReadAll(r.Body)
		if err != nil || !bytes.Equal(contents, img.Bytes()) || r.Method != "PUT" || !strings.HasPrefix(r.URL.Path, "/a/alpha/api/device-media/mac-test/") ||
			r.URL.Query().Get("filename") != "screen.jpg" || r.Header.Get("Content-Type") != "image/jpeg" || r.Header.Get("Authorization") != "Bearer dvc_test" ||
			r.Header.Get("X-Content-SHA256") != fmt.Sprintf("%x", sha256.Sum256(contents)) {
			t.Error("incorrect binary upload")
		}
		w.WriteHeader(201)
	}))
	defer server.Close()
	c := config{URL: "ws" + strings.TrimPrefix(server.URL, "http") + "/a/alpha", ID: "mac-test", Mode: "full", Token: "dvc_test", DesktopAllowed: true}
	d := desktopSession{ctx: context.Background(), target: frontmost, scope: "previous", frame: "active", width: 24, height: 24, expires: time.Now().Add(time.Minute)}
	checkScope := func(want bool) {
		t.Helper()
		caps := c.registrationCapabilities()
		props := caps[len(caps)-1]["parameters"].(object)["properties"].(object)
		if (props["scope"] != nil) != want {
			t.Fatal("incorrect advertised scope")
		}
	}
	checkScope(false)
	observe := json.RawMessage(`{"action":"observe","scope":"display"}`)
	if _, _, err := d.step(c, observe); err == nil || !strings.Contains(err.Error(), "display_not_allowed") {
		t.Fatal(err)
	}
	c.DisplayAllowed = true
	checkScope(true)
	for _, raw := range []string{
		`{"scope":"all"}`,
		`{"scope":"display","frame_id":"active"}`,
		`{"scope":"display","action":"click","frame_id":"active","x":1,"y":1}`,
		`{"action":"batch","frame_id":"active","actions":[{"action":"click","x":0,"y":0,"scope":"display"},{"action":"type","text":"x"}]}`,
	} {
		if _, _, err := d.step(c, json.RawMessage(raw)); err == nil {
			t.Fatal(raw)
		}
	}
	c.desktop = &d
	if _, _, err := d.step(c, observe); err == nil {
		t.Fatal("foreground device gained display access")
	}
	c.desktop = nil
	if calls != 0 {
		t.Fatal("unauthorized capture")
	}
	result, id, err := d.step(c, observe)
	if err != nil || id == "" || result["target"] != "display" || result["read_only"] != true || result["frame_id"] != nil ||
		result["width"] != 48 || result["height"] != 32 || d.frame != "" {
		t.Fatal(result, err)
	}
	if _, _, err := d.step(c, json.RawMessage(`{"action":"type","text":"x","frame_id":"active"}`)); err == nil || calls != 1 {
		t.Fatal("stale input after display observation")
	}
}

func TestFailedPostInputCaptureNeverReplays(t *testing.T) {
	old := nativeStep
	defer func() { nativeStep = old }()
	calls := 0
	nativeStep = func(context.Context, string, string, []byte) ([]byte, error) {
		calls++
		return nil, errors.New("capture_failed")
	}
	d := desktopSession{ctx: context.Background(), target: frontmost, frame: "active", expires: time.Now().Add(time.Minute)}
	raw := json.RawMessage(`{"action":"type","frame_id":"active","text":"x"}`)
	if _, _, err := d.step(config{}, raw); err == nil || !strings.Contains(err.Error(), "never replay") {
		t.Fatal(err)
	}
	if _, _, err := d.step(config{}, raw); err == nil || calls != 1 {
		t.Fatal("replayed input")
	}
}
