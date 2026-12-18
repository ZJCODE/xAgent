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
	"time"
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

type operation struct{ name, fields string }

func policy(mode string) (string, string, []operation) {
	switch mode {
	case "operator":
		return "filesystem",
			"Workspace only. List up to 100 entries (use . for root), read UTF-8 or create a new UTF-8 file without overwriting. Limit 8192 bytes.",
			[]operation{{"list", "path"}, {"read", "path"}, {"write", "path content"}}
	case "full":
		return "shell",
			"Execute /bin/sh in the workspace. After 2s the same process continues in background (1h limit). Use status or cancel with job_id, never rerun. Combined output limited to 8192 bytes. Use exec with command and/or attachments. Files upload after exit 0. Omit command for existing files.",
			[]operation{{"exec", "command"}, {"status", "job_id"}, {"cancel", "job_id"}}
	default:
		return "", "", nil
	}
}

func capabilities(mode string) []object {
	name, description, ops := policy(mode)
	if len(ops) == 0 {
		return []object{}
	}
	variants := []object{}
	for _, op := range ops {
		props := object{"action": object{"const": op.name}}
		fields := strings.Fields(op.fields)
		for _, k := range fields {
			props[k] = object{"type": "string"}
		}
		variant := object{"properties": props, "required": append([]string{"action"}, fields...), "additionalProperties": false}
		if op.name == "exec" {
			variant["required"] = []string{"action"}
			variant["anyOf"] = []object{{"required": []string{"command"}}, {"required": []string{"attachments"}}}
			props["command"] = object{"type": "string", "minLength": 1}
			props["attachments"] = object{"type": "array", "minItems": 1, "items": object{"type": "string", "minLength": 1}, "uniqueItems": true,
				"description": "Regular files relative to the workspace or absolute paths. No globs or .. components."}
		}
		variants = append(variants, variant)
	}
	return []object{{"name": name, "description": description, "parameters": object{"type": "object", "oneOf": variants}}}
}

func (n *node) execute(cmd command) (object, error) {
	name, _, ops := policy(n.config.Mode)
	if name == "" || name != cmd.Capability {
		return nil, errors.New("capability disabled by local policy")
	}
	var p object
	if json.Unmarshal(cmd.Params, &p) != nil {
		return nil, errors.New("expected object")
	}
	for _, op := range ops {
		if p["action"] != op.name {
			continue
		}
		fields := strings.Fields(op.fields)
		var paths []string
		if raw, ok := p["attachments"]; ok && op.name == "exec" {
			var err error
			paths, err = n.media.paths(raw)
			if err != nil {
				return nil, err
			}
			delete(p, "attachments")
			if len(p) == 1 {
				return n.start("", cmd.ID, 2*time.Second, paths...)
			}
		}
		if len(p) != len(fields)+1 {
			return nil, errors.New("invalid arguments")
		}
		for _, k := range fields {
			v, ok := p[k].(string)
			if !ok || (k != "content" && strings.TrimSpace(v) == "") {
				return nil, errors.New("missing " + k)
			}
		}
		switch op.name {
		case "exec":
			return n.start(p["command"].(string), cmd.ID, 2*time.Second, paths...)
		case "status", "cancel":
			return n.lookup(p["job_id"].(string), op.name == "cancel")
		default:
			content, _ := p["content"].(string)
			return workspace(op.name, p["path"].(string), &content)
		}
	}
	return nil, errors.New("unsupported action")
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
	if op == "write" {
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
	if op == "list" {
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
