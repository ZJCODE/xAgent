//go:build desktop && cgo

package main

/*
#cgo LDFLAGS: -L${SRCDIR}/desktop -lXAgentDesktop -framework AppKit -framework ScreenCaptureKit -framework ApplicationServices
#include <stdlib.h>
#include <stdint.h>
extern int32_t xa_permissions(void);
extern void xa_request_permissions(void);
extern int32_t xa_step(const char *, const char *, const char *, int32_t, void **);
*/
import "C"

import (
	"context"
	"errors"
	"os"
	"runtime"
	"unsafe"
)

func init() {
	// AppKit's offscreen demo requires the initial OS thread.
	runtime.LockOSThread()
	nativeStep = macStep
	requestPermissions = func() { C.xa_request_permissions() }
	desktopPermissions = func() object {
		bits := int(C.xa_permissions())
		return object{"accessibility": bits&1 != 0, "screen_recording": bits&2 != 0, "supported": bits&4 != 0}
	}
}

func macStep(ctx context.Context, target, previous string, raw []byte) ([]byte, error) {
	r, w, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	defer r.Close()
	defer w.Close()
	stop := context.AfterFunc(ctx, func() { w.Close() })
	defer stop()
	app, scope, action := C.CString(target), C.CString(previous), C.CString(string(raw))
	defer C.free(unsafe.Pointer(app))
	defer C.free(unsafe.Pointer(scope))
	defer C.free(unsafe.Pointer(action))
	var out unsafe.Pointer
	size := C.xa_step(app, scope, action, C.int32_t(r.Fd()), &out)
	defer C.free(out)
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if size < 0 {
		return nil, errors.New(C.GoString((*C.char)(out)))
	}
	return C.GoBytes(out, C.int(size)), nil
}
