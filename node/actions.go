package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"runtime"
	"strings"
	"syscall"
	"unicode/utf8"
)

func metrics() object {
	m := object{"cpus": runtime.NumCPU()}
	platformMetrics(m)
	var stat syscall.Statfs_t
	if syscall.Statfs("/", &stat) == nil && stat.Blocks > 0 {
		m["disk_pct"] = 100 - 100*stat.Bfree/stat.Blocks
	}
	return m
}

type action struct{ name, description, fields string }

func actions(mode string) []action {
	list := []action{{"system.info", "Host CPU count, one-minute load, RAM and root disk usage", ""}}
	if mode == "operator" || mode == "full" {
		list = append(list, action{"fs.list", "List up to 100 entries under the node workspace. Use . for root.", "path"},
			action{"fs.read", "Read a workspace UTF-8 file up to 8192 bytes.", "path"},
			action{"fs.write", "Create a new UTF-8 workspace file up to 8192 bytes. Never overwrites.", "path content"})
	}
	if mode == "full" {
		list = append(list, action{"shell.exec", "Run /bin/sh in the node workspace for up to 5 seconds. For longer commands use job.start.", "command"},
			action{"job.start", "Start a shell job (up to one hour). Returns job_id. Poll job.status for output.", "command"},
			action{"job.status", "Get status, exit code and bounded combined output.", "job_id"},
			action{"job.cancel", "Request cancellation of the running process group.", "job_id"})
	}
	return list
}

func capabilities(mode string) []object {
	var out []object
	for _, a := range actions(mode) {
		props := object{}
		fields := strings.Fields(a.fields)
		for _, k := range fields {
			props[k] = object{"type": "string"}
		}
		out = append(out, object{"name": a.name, "description": a.description, "parameters": object{"type": "object", "additionalProperties": false, "properties": props, "required": fields}})
	}
	return out
}

func (n *node) execute(cmd command) (object, error) {
	for _, a := range actions(n.config.Mode) {
		if a.name != cmd.Capability {
			continue
		}
		var p map[string]*string
		fields := strings.Fields(a.fields)
		if json.Unmarshal(cmd.Params, &p) != nil || p == nil || len(p) != len(fields) {
			return nil, errors.New("invalid arguments")
		}
		for _, k := range fields {
			if p[k] == nil || (k != "content" && strings.TrimSpace(*p[k]) == "") {
				return nil, errors.New("missing " + k)
			}
		}
		switch a.name {
		case "system.info":
			return metrics(), nil
		case "shell.exec", "job.start":
			return n.start(*p["command"], a.name == "job.start", cmd.ID)
		case "job.status", "job.cancel":
			return n.lookup(*p["job_id"], a.name == "job.cancel")
		default:
			return workspace(a.name, *p["path"], p["content"])
		}
	}
	return nil, errors.New("capability disabled by local policy")
}

func workspace(op, path string, content *string) (object, error) {
	if len(path) > 512 {
		return nil, errors.New("path too long")
	}
	root, err := os.OpenRoot(".")
	if err != nil {
		return nil, err
	}
	defer root.Close()
	if op == "fs.write" {
		if len(*content) > 8192 {
			return nil, errors.New("file too large")
		}
		f, err := root.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err != nil {
			return nil, err
		}
		size, err := f.WriteString(*content)
		closeErr := f.Close()
		return object{"bytes": size}, errors.Join(err, closeErr)
	}
	f, err := root.OpenFile(path, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	if op == "fs.list" {
		names, err := f.Readdirnames(101)
		if err != nil && err != io.EOF {
			return nil, err
		}
		size := 0
		for i, name := range names {
			size += len(name)
			if i == 100 || size > 8192 {
				return object{"entries": names[:i], "truncated": true}, nil
			}
		}
		return object{"entries": names, "truncated": false}, nil
	}
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return nil, errors.New("expected regular file")
	}
	data, err := io.ReadAll(io.LimitReader(f, 8193))
	if err != nil {
		return nil, err
	}
	if len(data) > 8192 || !utf8.Valid(data) || bytes.IndexByte(data, 0) >= 0 {
		return nil, errors.New("expected UTF-8 text up to 8192 bytes")
	}
	return object{"content": string(data)}, nil
}
