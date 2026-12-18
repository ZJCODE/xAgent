package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
)

// The paired Agent owns the limits and enforces storage quotas on PUT.
type mediaLimits struct {
	Count   int     `json:"max_attachments"`
	Image   int64   `json:"max_image_bytes"`
	File    int64   `json:"max_file_bytes"`
	Total   int64   `json:"max_message_bytes"`
	Timeout float64 `json:"upload_timeout_seconds"`
}

func (m mediaLimits) paths(raw any) ([]string, error) {
	if m.Count < 1 {
		return nil, errors.New("device media unavailable")
	}
	items, ok := raw.([]any)
	if !ok || len(items) == 0 || len(items) > m.Count {
		return nil, fmt.Errorf("attachments must contain 1 to %d file paths", m.Count)
	}
	seen := map[string]bool{}
	paths := make([]string, 0, len(items))
	for _, v := range items {
		p, ok := v.(string)
		if !ok || len(p) > 4096 || strings.TrimSpace(p) == "" || strings.ContainsAny(p, "\x00\r\n") || strings.Contains("/"+p+"/", "/../") || strings.HasSuffix(p, "/") {
			return nil, errors.New("invalid attachment path")
		}
		key := filepath.Clean(p)
		if seen[key] || key == "." {
			return nil, errors.New("expected distinct attachment file paths")
		}
		seen[key] = true
		paths = append(paths, p)
	}
	return paths, nil
}

// Serialize across jobs. A completed job retains references only, never the bytes.
func (n *node) uploadFiles(ctx context.Context, limits mediaLimits, paths []string) (refs, failures []object) {
	remaining := limits.Total
	for i, path := range paths {
		var err error
		select {
		case <-ctx.Done():
			err = ctx.Err()
		case n.uploadSlot <- struct{}{}:
			var id string
			var size int64
			id, size, err = n.config.uploadFile(ctx, limits, remaining, path)
			<-n.uploadSlot
			if err == nil {
				refs = append(refs, object{"attachment_id": id})
				remaining -= size
				continue
			}
		}
		failures = append(failures, object{"index": i, "error": err.Error()})
	}
	return
}

func openAttachment(path string) (*os.File, error) {
	flags := os.O_RDONLY | syscall.O_NONBLOCK | syscall.O_NOFOLLOW
	lstat, open := os.Lstat, os.OpenFile
	if !filepath.IsAbs(path) {
		root, err := os.OpenRoot(".")
		if err != nil {
			return nil, err
		}
		defer root.Close()
		lstat, open = root.Lstat, root.OpenFile
	}
	// Reject special files before opening and check identity again after open.
	info, err := lstat(path)
	if err != nil || !info.Mode().IsRegular() {
		return nil, errors.New("expected regular file")
	}
	f, err := open(path, flags, 0)
	if err != nil {
		return nil, err
	}
	if current, err := f.Stat(); err != nil || !os.SameFile(info, current) {
		f.Close()
		return nil, errors.New("file changed")
	}
	return f, nil
}

var mediaErrorCode = regexp.MustCompile("^[a-z_]{1,48}$")

func (c config) uploadFile(parent context.Context, limits mediaLimits, remaining int64, path string) (string, int64, error) {
	if err := parent.Err(); err != nil {
		return "", 0, err
	}
	f, err := openAttachment(path)
	if err != nil {
		return "", 0, errors.New("cannot open regular file")
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Size() == 0 {
		return "", 0, errors.New("expected a non-empty regular file")
	}
	size := info.Size()
	if size > remaining {
		return "", 0, errors.New("message attachment size limit exceeded")
	}
	var header [512]byte
	count, err := f.ReadAt(header[:], 0)
	if err != nil && err != io.EOF {
		return "", 0, errors.New("cannot read attachment")
	}
	kind := http.DetectContentType(header[:count])
	if !strings.HasPrefix(kind, "image/") {
		if ext := mime.TypeByExtension(filepath.Ext(path)); ext != "" {
			kind = ext
		}
	}
	limit := limits.File
	if strings.HasPrefix(kind, "image/") {
		limit = limits.Image
	}
	if size > limit {
		return "", 0, errors.New("attachment size limit exceeded")
	}
	hash := sha256.New()
	if _, err = io.CopyN(hash, f, size); err != nil {
		return "", 0, errors.New("cannot hash attachment")
	}
	digest := fmt.Sprintf("%x", hash.Sum(nil))
	id := randomID()
	u, err := url.Parse(c.URL)
	if err != nil {
		return "", 0, errors.New("invalid gateway URL")
	}
	u.Scheme = map[string]string{"ws": "http", "wss": "https"}[u.Scheme]
	u = u.JoinPath("api", "device-media", c.ID, id)
	u.RawQuery = url.Values{"filename": {filepath.Base(path)}}.Encode()
	ctx, cancel := context.WithTimeout(parent, time.Duration(limits.Timeout*float64(time.Second)))
	defer cancel()
	// Reuse the same UUID and digest if a response is lost after commit.
	// Section readers isolate offsets even if the transport is still closing a body.
	client := http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	for attempt := 0; ; attempt++ {
		req, err := http.NewRequestWithContext(ctx, http.MethodPut, u.String(), io.NewSectionReader(f, 0, size))
		if err != nil {
			return "", 0, errors.New("invalid media endpoint")
		}
		req.ContentLength = size
		req.Header.Set("Content-Type", kind)
		req.Header.Set("Authorization", "Bearer "+c.Token)
		req.Header.Set("X-Content-SHA256", digest)
		retry, err := putMedia(&client, req, id, digest, size)
		if err == nil {
			return id, size, nil
		}
		if ctx.Err() != nil {
			return "", 0, ctx.Err()
		}
		if !retry || attempt > 0 {
			return "", 0, err
		}
		select {
		case <-ctx.Done():
			return "", 0, ctx.Err()
		case <-time.After(time.Second):
		}
	}
}

func putMedia(client *http.Client, req *http.Request, id, digest string, size int64) (bool, error) {
	resp, err := client.Do(req)
	if err != nil {
		return true, errors.New("media upload failed")
	}
	defer resp.Body.Close()
	var receipt struct {
		ID     string `json:"attachment_id"`
		Size   int64  `json:"size_bytes"`
		SHA256 string `json:"sha256"`
		Code   string `json:"code"`
	}
	err = json.NewDecoder(io.LimitReader(resp.Body, 4096)).Decode(&receipt)
	if resp.StatusCode != http.StatusCreated && resp.StatusCode != http.StatusOK {
		retry := resp.StatusCode == 408 || resp.StatusCode == 429 || resp.StatusCode >= 500
		if err == nil && mediaErrorCode.MatchString(receipt.Code) {
			return (retry && receipt.Code != "media_quota") || receipt.Code == "upload_in_progress", errors.New(receipt.Code)
		}
		return retry, fmt.Errorf("media upload HTTP %d", resp.StatusCode)
	}
	if err != nil || strings.ReplaceAll(receipt.ID, "-", "") != id || receipt.Size != size || receipt.SHA256 != digest {
		return false, errors.New("invalid media upload receipt")
	}
	return false, nil
}
