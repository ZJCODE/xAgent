package main

import (
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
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

func installFiles(settings, binary, unit string, service []byte) (config, error) {
	var c config
	if err := json.NewDecoder(io.LimitReader(os.Stdin, 8192)).Decode(&c); err != nil {
		return c, err
	}
	if err := c.validate(); err != nil {
		return c, err
	}
	if !strings.HasPrefix(c.Token, "pair_") {
		return c, errors.New("use a fresh one-time code")
	}
	for _, path := range []string{settings, binary, unit} {
		if _, err := os.Lstat(path); !os.IsNotExist(err) {
			return c, fmt.Errorf("%s already exists; refusing to overwrite", path)
		}
	}
	if err := os.MkdirAll(filepath.Dir(settings), 0700); err != nil {
		return c, err
	}
	if err := os.MkdirAll(filepath.Dir(binary), 0755); err != nil {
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
	raw, err := hex.DecodeString(strings.TrimPrefix(c.ID, platform+"-"))
	if err != nil || len(raw) != 16 || !strings.HasPrefix(c.ID, platform+"-") {
		return c, errors.New("invalid node id")
	}
	c, err = c.pair()
	if err != nil {
		return c, fmt.Errorf("pairing failed, check URL and generate a new code: %w", err)
	}
	encoded, _ := json.MarshalIndent(c, "", "  ")
	if err = atomicWrite(settings, encoded, 0600); err != nil {
		return c, err
	}
	if err = atomicWrite(binary, data, 0755); err != nil {
		return c, errors.Join(err, os.Remove(settings), errors.New("remove the paired device in xAgent before retrying"))
	}
	if err = atomicWrite(unit, service, 0644); err != nil {
		return c, errors.Join(err, os.Remove(binary), os.Remove(settings), errors.New("remove the paired device in xAgent before retrying"))
	}
	return c, nil
}
