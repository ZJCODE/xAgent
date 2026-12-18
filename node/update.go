package main

import (
	"bytes"
	"crypto/sha256"
	"debug/buildinfo"
	"encoding/hex"
	"errors"
	"fmt"
	"go/version"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"
)

var nodeRelease = regexp.MustCompile(`^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$`)

func fetchBuild(endpoint string, limit int64) ([]byte, string, error) {
	client := http.Client{Timeout: 120 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Get(endpoint)
	if err != nil {
		return nil, "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, "", fmt.Errorf("node download failed: HTTP %d", resp.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil {
		return nil, "", err
	}
	if len(data) == 0 || int64(len(data)) > limit {
		return nil, "", errors.New("invalid node download size")
	}
	return data, resp.Header.Get("X-XAgent-Node-Version"), nil
}

func verifyBuild(data []byte, sum string) error {
	if fmt.Sprintf("%x", sha256.Sum256(data)) != sum {
		return errors.New("node download SHA-256 mismatch")
	}
	info, err := buildinfo.Read(bytes.NewReader(data))
	if err != nil || info.Path != "xagent/node" {
		return errors.New("invalid Node executable")
	}
	settings := map[string]string{}
	for _, v := range info.Settings {
		settings[v.Key] = v.Value
	}
	if settings["GOOS"] != runtime.GOOS || settings["GOARCH"] != runtime.GOARCH {
		return errors.New("node build platform mismatch")
	}
	if platform == "mac" && !strings.Contains(settings["-tags"], "desktop") {
		return errors.New("missing Mac desktop support")
	}
	return nil
}

func (i installation) update(c config) error {
	u, err := url.Parse(c.URL)
	if err != nil {
		return err
	}
	u.Scheme = map[string]string{"ws": "http", "wss": "https"}[u.Scheme]
	endpoint := u.JoinPath("api", platform+"-node", runtime.GOARCH).String()
	raw, next, err := fetchBuild(endpoint+".sha256", 256)
	if err != nil {
		return err
	}
	sum := strings.TrimSpace(string(raw))
	if _, err = hex.DecodeString(sum); len(sum) != 64 || err != nil {
		return errors.New("invalid Agent SHA-256")
	}
	previous, err := os.ReadFile(i.binary)
	if err != nil {
		return err
	}
	if fmt.Sprintf("%x", sha256.Sum256(previous)) == sum {
		fmt.Println("Node already up to date; service unchanged")
		return nil
	}
	if !nodeRelease.MatchString(next) {
		return errors.New("Agent has no versioned Node build; upgrade Agent first")
	}
	if version.Compare("go"+next, "go"+nodeVersion) < 0 {
		return fmt.Errorf("refusing Node downgrade from %s to %s", nodeVersion, next)
	}
	current, statusErr := i.status(false)
	if statusErr != nil && !serviceStopped(statusErr) {
		return statusErr
	}
	if current.Version != "" && version.Compare("go"+next, "go"+current.Version) <= 0 {
		return fmt.Errorf("refusing to replace running %s with %s", current.Version, next)
	}
	data, _, err := fetchBuild(endpoint, 64<<20)
	if err != nil {
		return err
	}
	if err = verifyBuild(data, sum); err != nil {
		return err
	}
	if err = i.replace(data, func() error {
		if err := i.restart(); err != nil {
			return err
		}
		_, err := i.waitOnline(c.ID, next, current.PID, 25*time.Second)
		return err
	}); err != nil {
		return err
	}
	fmt.Printf("Updated %s Node to %s. Pairing and workspace preserved.\n", platform, next)
	if c.hasManagedDesktop() {
		fmt.Println("Run ~/.local/bin/xagent-node doctor if macOS needs new permissions.")
	}
	return nil
}

// Keep the original inode for rollback, including its macOS file attributes.
// The exclusive lock also prevents commands from starting on the candidate
// until its service has reconnected.
func (i installation) replace(data []byte, activate func() error) error {
	gate, err := serviceLock(i.unit, true)
	if err != nil {
		return err
	}
	defer gate.Close()
	dir, err := os.MkdirTemp(filepath.Dir(i.binary), ".node-update-")
	if err != nil {
		return err
	}
	defer os.Remove(dir)
	backup := filepath.Join(dir, "original")
	if err = os.Link(i.binary, backup); err != nil {
		return err
	}
	if err = atomicWrite(i.binary, data, 0755); err != nil {
		os.Remove(backup)
		return err
	}
	installed, err := os.ReadFile(i.binary)
	if err == nil && !bytes.Equal(installed, data) {
		err = errors.New("installed Node did not match verified download")
	}
	if err == nil && platform == "mac" {
		err = system("/usr/bin/codesign", "--verify", "--strict", i.binary)
	}
	if err == nil {
		err = activate()
	}
	if err == nil {
		return os.Remove(backup)
	}
	if restoreErr := os.Rename(backup, i.binary); restoreErr != nil {
		return fmt.Errorf("update failed (%v), rollback failed; original retained at %s: %w", err, backup, restoreErr)
	}
	if restartErr := i.restart(); restartErr != nil {
		return fmt.Errorf("update failed (%v); original restored but restart failed: %w", err, restartErr)
	}
	return fmt.Errorf("update failed; original restored and restart requested: %w", err)
}
