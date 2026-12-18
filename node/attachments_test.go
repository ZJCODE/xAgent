package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func mediaNode(t *testing.T, handle http.HandlerFunc) *node {
	t.Helper()
	t.Chdir(t.TempDir())
	server := httptest.NewServer(handle)
	t.Cleanup(server.Close)
	n := newNode(config{URL: "ws" + strings.TrimPrefix(server.URL, "http") + "/a/demo", ID: "test", Token: "dvc_test", Mode: "full"})
	n.media = mediaLimits{Count: 3, File: 64, Image: 32, Total: 80, Timeout: 5}
	return n
}

func TestAttachmentValidationBeforeExecution(t *testing.T) {
	n := mediaNode(t, func(w http.ResponseWriter, r *http.Request) { t.Error("unexpected upload") })
	for _, raw := range []string{`"x"`, `null`, `[]`, `[null]`, `[123]`, `[""]`, `["a","./a"]`, `["dir/../secret"]`, `["/../x"]`, `["a","b","c","d"]`} {
		params := json.RawMessage(`{"action":"exec","command":"touch ran","attachments":` + raw + `}`)
		if _, err := n.execute(command{Capability: "shell", Params: params}); err == nil {
			t.Error(raw)
		}
	}
	for _, p := range []string{`{"action":"exec"}`, `{"action":"exec","command":null,"attachments":["x"]}`, `{"action":"exec","foo":"x","attachments":["x"]}`, `{"action":"status","job_id":"x","attachments":["x"]}`} {
		if _, err := n.execute(command{Capability: "shell", Params: json.RawMessage(p)}); err == nil {
			t.Error(p)
		}
	}
	n.media = mediaLimits{}
	if _, err := n.execute(command{Capability: "shell", Params: json.RawMessage(`{"action":"exec","command":"touch ran","attachments":["x"]}`)}); err == nil {
		t.Error("missing media service")
	}
	if _, err := os.Stat("ran"); !os.IsNotExist(err) {
		t.Fatal("invalid request ran a command")
	}
}

func TestAttachmentFilesAndLimits(t *testing.T) {
	n := mediaNode(t, func(w http.ResponseWriter, r *http.Request) { t.Error("unexpected upload") })
	outside := t.TempDir()
	for name, data := range map[string]string{"empty": "", "large": strings.Repeat("X", 65), "image": "\x89PNG\r\n\x1a\n" + strings.Repeat("X", 25), "small": "hello", filepath.Join(outside, "file"): "outside"} {
		if err := os.WriteFile(name, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink("small", "link"); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, "escape"); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"empty", "large", "image", "link", "escape/file", "/dev/null", "missing", "."} {
		if _, _, err := n.config.uploadFile(context.Background(), n.media, n.media.Total, name); err == nil {
			t.Error(name)
		}
	}
	if _, _, err := n.config.uploadFile(context.Background(), n.media, 4, "small"); err == nil {
		t.Error("total limit")
	}
}

func TestUploadRetryIsIdempotent(t *testing.T) {
	var calls atomic.Int32
	var firstID atomic.Value
	n := mediaNode(t, func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		digest := fmt.Sprintf("%x", sha256.Sum256(body))
		if err != nil || string(body) != "once" || r.ContentLength != 4 || r.Method != "PUT" || r.Header.Get("Authorization") != "Bearer dvc_test" ||
			r.Header.Get("X-Content-SHA256") != digest || !strings.HasPrefix(r.URL.Path, "/a/demo/api/device-media/test/") || r.URL.Query().Get("filename") != "marker.txt" {
			t.Error("invalid PUT")
		}
		id := filepath.Base(r.URL.Path)
		if calls.Add(1) == 1 {
			firstID.Store(id)
			w.WriteHeader(503)
			return
		}
		if firstID.Load() != id {
			t.Error("retry created another attachment")
		}
		json.NewEncoder(w).Encode(object{"attachment_id": id, "sha256": digest, "size_bytes": 4})
	})
	path, _ := filepath.Abs("marker.txt")
	result, err := n.start("printf once >> marker.txt", "exec", time.Millisecond, path)
	if err != nil || result["state"] != "running" {
		t.Fatal(result, err)
	}
	select {
	case <-n.events:
	case <-time.After(6 * time.Second):
		t.Fatal("upload did not complete")
	}
	for range 2 {
		data, err := n.lookup(result["job_id"].(string), false)
		if err != nil || data["exit_code"] != 0 || data["attachments"] == nil || data["attachments"].([]object)[0]["attachment_id"] != firstID.Load() {
			t.Fatal(data, err)
		}
	}
	if calls.Load() != 2 {
		t.Fatal("unexpected PUT count", calls.Load())
	}
}

func TestMediaFailureDoesNotReplayShell(t *testing.T) {
	var calls atomic.Int32
	n := mediaNode(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		switch r.URL.Query().Get("filename") {
		case "a":
			http.Redirect(w, r, "/unexpected", 307)
		case "b":
			w.WriteHeader(429)
			fmt.Fprint(w, `{"code":"media_quota"}`)
		case "c":
			fmt.Fprint(w, `{"attachment_id":"wrong","sha256":"wrong","size_bytes":4}`)
		default:
			t.Error("redirect followed")
		}
	})
	data, err := n.start("printf ok; echo a >a; echo b >b; echo c >c", "test", 5*time.Second, "a", "b", "c")
	if err != nil || data["exit_code"] != 0 || data["output"] != "ok" || data["attachments"] != nil || calls.Load() != 3 {
		t.Fatal(data, err)
	}
	failures := data["attachment_errors"].([]object)
	if len(failures) != 3 || failures[1]["error"] != "media_quota" || failures[2]["index"] != 2 {
		t.Fatal(failures)
	}
}

func TestCancelUploadPreservesCommandOutcome(t *testing.T) {
	started := make(chan struct{})
	n := mediaNode(t, func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		close(started)
		select {
		case <-r.Context().Done():
		case <-time.After(4 * time.Second):
			t.Error("request still running")
		}
	})
	data, err := n.start("echo done > marker", "test", time.Millisecond, "marker")
	if err != nil {
		t.Fatal(err)
	}
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("upload missing")
	}
	id := data["job_id"].(string)
	n.lookup(id, true)
	select {
	case <-n.events:
	case <-time.After(2 * time.Second):
		t.Fatal("job did not finish")
	}
	data, err = n.lookup(id, false)
	if err != nil || data["exit_code"] != 0 || data["state"] != "completed" || data["attachment_errors"] == nil {
		t.Fatal(data, err)
	}
}
