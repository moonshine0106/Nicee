package winjob

import (
	"os"
	"syscall"
	"unsafe"
)

// PIDs snapshots only this job, including nested Windows jobs. The caller
// must tolerate a process exiting between enumeration and image lookup.
func (j *Job) PIDs() ([]uint32, error) {
	j.mu.Lock()
	defer j.mu.Unlock()
	if j.handle == 0 {
		return nil, os.ErrClosed
	}
	var list struct {
		assigned, listed uint32
		ids              [4096]uintptr
	}
	ok, _, err := queryJob.Call(uintptr(j.handle), 3, uintptr(unsafe.Pointer(&list)), unsafe.Sizeof(list), 0)
	if ok == 0 {
		return nil, err
	}
	if list.listed > uint32(len(list.ids)) || list.assigned > list.listed {
		return nil, syscall.ERROR_MORE_DATA
	}
	out := make([]uint32, list.listed)
	for i := range out {
		out[i] = uint32(list.ids[i])
	}
	return out, nil
}
