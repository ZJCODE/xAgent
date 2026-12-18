package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"debug/buildinfo"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
)

func system(name string, args ...string) error {
	cmd := exec.Command(name, args...)
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	return cmd.Run()
}

func atomicWrite(path string, data []byte, mode os.FileMode) error {
	f, err := os.CreateTemp(filepath.Dir(path), ".node-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(data); err == nil {
		err = f.Chmod(mode)
	}
	if err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(f.Name(), path)
}

func validID(id string) bool {
	raw, err := hex.DecodeString(strings.TrimPrefix(id, platform+"-"))
	return err == nil && len(raw) == 16 && strings.HasPrefix(id, platform+"-")
}

// Never follow a symlink or replace a partial, unrelated or edited installation.
func existingInstall(settings, binary, unit string, service []byte) (config, bool, error) {
	var old config
	count := 0
	for _, path := range []string{settings, binary, unit} {
		info, err := os.Lstat(path)
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			return old, false, err
		}
		if !info.Mode().IsRegular() {
			return old, false, fmt.Errorf("refusing non-regular file %s", path)
		}
		count++
	}
	if count == 0 {
		return old, false, nil
	}
	data, err := os.ReadFile(settings)
	definition, unitErr := os.ReadFile(unit)
	build, buildErr := buildinfo.ReadFile(binary)
	if count != 3 || err != nil || unitErr != nil || buildErr != nil || build.Path != "xagent/node" ||
		!bytes.Equal(definition, service) || json.Unmarshal(data, &old) != nil || old.validate() != nil ||
		!validID(old.ID) || !strings.HasPrefix(old.Token, "dvc_") {
		return old, false, errors.New("unrecognized or incomplete node installation; inspect the existing files before reinstalling")
	}
	return old, true, nil
}

// Check the old credential without registering or displacing a live session.
func (old config) checkRemoved(next config) error {
	if old.URL != next.URL {
		return errors.New("node belongs to another Agent address; uninstall it locally before switching Agents")
	}
	ws, res, err := old.dial()
	if err == nil {
		ws.Close()
		return fmt.Errorf("node is still paired in %s mode; use %s mode %s to change permissions, or remove it in Devices first", old.Mode, localCommand, next.Mode)
	}
	if res != nil {
		res.Body.Close()
		if res.StatusCode == http.StatusForbidden || res.StatusCode == http.StatusUnauthorized {
			return nil
		}
	}
	return fmt.Errorf("could not verify old pairing; configuration unchanged: %w", err)
}

func lockInstall(settings string) (*os.File, error) {
	dir, err := os.Open(filepath.Dir(settings))
	if err != nil {
		return nil, err
	}
	if err = syscall.Flock(int(dir.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		dir.Close()
		return nil, fmt.Errorf("cannot lock node configuration: %w", err)
	}
	return dir, nil
}

func installFiles(settings, binary, unit string, service []byte) (config, error) {
	var c config
	if err := json.NewDecoder(io.LimitReader(os.Stdin, 8192)).Decode(&c); err != nil {
		return c, err
	}
	// Never accept an unattended desktop grant from installer JSON.
	c.DesktopAllowed, c.DisplayAllowed = false, false
	if platform == "mac" && c.Mode == "full" && nativeStep != nil {
		allowed, err := confirmDesktop(c.URL)
		if err != nil {
			return c, err
		}
		c.DesktopAllowed, c.DisplayAllowed = allowed.window, allowed.display
	}
	return installConfig(settings, binary, unit, service, c)
}

// Keep the installed inode and its attributes when re-pairing the same build.
func installBinary(path string, data []byte, exists bool) error {
	expected := sha256.Sum256(data)
	if exists {
		previous, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		if sha256.Sum256(previous) == expected {
			return os.Chmod(path, 0755)
		}
	}
	if err := atomicWrite(path, data, 0755); err != nil {
		return err
	}
	installed, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	if sha256.Sum256(installed) != expected {
		return errors.New("installed node SHA-256 mismatch")
	}
	return nil
}

func installConfig(settings, binary, unit string, service []byte, c config) (config, error) {
	if err := c.validate(); err != nil {
		return c, err
	}
	if !strings.HasPrefix(c.Token, "pair_") || !validID(c.ID) {
		return c, errors.New("invalid node ID or pairing code")
	}
	if err := os.MkdirAll(filepath.Dir(settings), 0700); err != nil {
		return c, err
	}
	lock, err := lockInstall(settings)
	if err != nil {
		return c, err
	}
	defer lock.Close()
	old, exists, err := existingInstall(settings, binary, unit, service)
	if err != nil {
		return c, err
	}
	if exists {
		if err = old.checkRemoved(c); err != nil {
			return c, err
		}
	}
	if err = os.MkdirAll(filepath.Dir(binary), 0755); err != nil {
		return c, err
	}
	exe, err := os.Executable()
	if err != nil {
		return c, err
	}
	data, err := os.ReadFile(exe)
	if err != nil {
		return c, err
	}
	c, err = c.pair()
	if err != nil {
		return c, fmt.Errorf("pairing failed; check URL and generate a new code: %w", err)
	}
	encoded, _ := json.MarshalIndent(c, "", "  ")
	// Commit the credential last. Never remove pre-existing files on failure.
	if err = installBinary(binary, data, exists); err != nil {
		return c, err
	}
	if !exists {
		if err = atomicWrite(unit, service, 0644); err != nil {
			return c, errors.Join(err, os.Remove(binary))
		}
	}
	if err = atomicWrite(settings, encoded, 0600); err != nil {
		if !exists {
			err = errors.Join(err, os.Remove(binary), os.Remove(unit))
		}
		return c, fmt.Errorf("remove the new device in xAgent before retrying: %w", err)
	}
	return c, nil
}

func updateMode(path, mode string, restart func() error) error {
	return updateModeWithConsent(path, mode, restart, confirmDesktop)
}

func updateModeWithConsent(path, mode string, restart func() error, approve func(string) (desktopGrant, error)) error {
	lock, err := lockInstall(path)
	if err != nil {
		return err
	}
	defer lock.Close()
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	var c config
	if json.Unmarshal(data, &c) != nil || !validID(c.ID) || !strings.HasPrefix(c.Token, "dvc_") {
		return errors.New("invalid node configuration")
	}
	if mode != "full" {
		c.DesktopAllowed, c.DisplayAllowed = false, false
	} else if platform == "mac" && nativeStep != nil {
		// Explicit local mode selection also lets existing installations change scope.
		grant, err := approve(c.URL)
		if err != nil {
			return err
		}
		c.DesktopAllowed, c.DisplayAllowed = grant.window, grant.display
	}
	c.Mode = mode
	if err = c.validate(); err != nil {
		return err
	}
	encoded, _ := json.MarshalIndent(c, "", "  ")
	if err = atomicWrite(path, encoded, 0600); err != nil {
		return err
	}
	if err = restart(); err != nil {
		return errors.Join(err, atomicWrite(path, data, 0600))
	}
	fmt.Println("Restarted", c.ID, "mode", mode)
	return nil
}

type desktopGrant struct{ window, display bool }

// Read from the local terminal, never from the piped configuration or Gateway.
func confirmDesktop(endpoint string) (desktopGrant, error) {
	tty, err := os.OpenFile("/dev/tty", os.O_RDWR, 0)
	if err != nil {
		return desktopGrant{}, errors.New("desktop approval requires an interactive terminal")
	}
	defer tty.Close()
	fmt.Fprintf(tty, "Full access for %q includes arbitrary shell commands. All Agent users share these permissions without further prompts. Screenshots go to the Agent workspace and model. Run xagent-node mode operator to revoke full access.\n", endpoint)
	fmt.Fprint(tty, "Type ALLOW for frontmost window capture and control, ALLOW DISPLAY to also allow read-only screenshots of the entire main display, or press Return for shell only: ")
	line, err := bufio.NewReader(tty).ReadString('\n')
	if err != nil {
		return desktopGrant{}, err
	}
	switch strings.TrimSpace(line) {
	case "ALLOW DISPLAY":
		return desktopGrant{window: true, display: true}, nil
	case "ALLOW":
		return desktopGrant{window: true}, nil
	default:
		return desktopGrant{}, nil
	}
}
