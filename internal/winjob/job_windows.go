// Package winjob runs hidden Windows child processes in a kill-on-close job.
package winjob

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

var (
	kernel       = syscall.NewLazyDLL("kernel32.dll")
	createJob    = kernel.NewProc("CreateJobObjectW")
	setJob       = kernel.NewProc("SetInformationJobObject")
	assignJob    = kernel.NewProc("AssignProcessToJobObject")
	terminateJob = kernel.NewProc("TerminateJobObject")
	queryJob     = kernel.NewProc("QueryInformationJobObject")
	firstThread  = kernel.NewProc("Thread32First")
	nextThread   = kernel.NewProc("Thread32Next")
	openThread   = kernel.NewProc("OpenThread")
	threadOwner  = kernel.NewProc("GetProcessIdOfThread")
	resumeThread = kernel.NewProc("ResumeThread")
)

// JOBOBJECT_EXTENDED_LIMIT_INFORMATION. Win32 aligns the IO counters
// to 8 bytes even when pointers are 32 bits wide.
type extendedLimits struct {
	processTime, jobTime         int64
	flags                        uint32
	minWorkingSet, maxWorkingSet uintptr
	activeProcessLimit           uint32
	affinity                     uintptr
	priority, scheduling         uint32
	_                            [8 - unsafe.Sizeof(uintptr(0))]byte
	ioCounters                   [6]uint64
	memoryLimits                 [4]uintptr
}

type Job struct {
	mu     sync.Mutex
	handle syscall.Handle
}

// Start starts cmd suspended and resumes it only after assigning the job.
// On success the caller must call cmd.Wait and close the job. A failed
// launch leaves no live child, even if assignment or resumption fails.
func Start(cmd *exec.Cmd) (*Job, error) {
	h, _, err := createJob.Call(0, 0)
	if h == 0 {
		return nil, fmt.Errorf("CreateJobObject: %w", err)
	}
	job := &Job{handle: syscall.Handle(h)}
	const (
		jobObjectExtendedLimitInformation = 9
		killOnJobClose                    = 0x2000
		createSuspended                   = 0x4
		createNoWindow                    = 0x08000000
	)
	limits := extendedLimits{flags: killOnJobClose}
	if ok, _, err := setJob.Call(h, jobObjectExtendedLimitInformation, uintptr(unsafe.Pointer(&limits)), unsafe.Sizeof(limits)); ok == 0 {
		job.Close()
		return nil, fmt.Errorf("SetInformationJobObject: %w", err)
	}
	var attrs syscall.SysProcAttr
	if cmd.SysProcAttr != nil {
		attrs = *cmd.SysProcAttr
	}
	attrs.HideWindow = true
	attrs.CreationFlags |= createSuspended | createNoWindow | syscall.CREATE_NEW_PROCESS_GROUP
	cmd.SysProcAttr = &attrs
	if err := cmd.Start(); err != nil {
		job.Close()
		return nil, err
	}
	if err := job.assignAndResume(uint32(cmd.Process.Pid)); err != nil {
		_ = cmd.Process.Kill()
		job.Close()
		_ = cmd.Wait()
		return nil, err
	}
	return job, nil
}

func (j *Job) assignAndResume(pid uint32) error {
	const processSetQuota = 0x100
	process, err := syscall.OpenProcess(processSetQuota|syscall.PROCESS_TERMINATE, false, pid)
	if err != nil {
		return fmt.Errorf("OpenProcess: %w", err)
	}
	defer syscall.CloseHandle(process)
	if ok, _, err := assignJob.Call(uintptr(j.handle), uintptr(process)); ok == 0 {
		return fmt.Errorf("AssignProcessToJobObject: %w", err)
	}

	// os/exec closes the primary thread handle immediately after CreateProcess.
	// Recheck ownership on the actual handle in case a snapshot ID was reused.
	const snapThread = 4
	snapshot, err := syscall.CreateToolhelp32Snapshot(snapThread, 0)
	if err != nil {
		return fmt.Errorf("thread snapshot: %w", err)
	}
	defer syscall.CloseHandle(snapshot)
	var entry struct {
		size, usage, id, owner      uint32
		basePriority, deltaPriority int32
		flags                       uint32
	}
	for read := firstThread; ; read = nextThread {
		entry.size = uint32(unsafe.Sizeof(entry))
		if ok, _, err := read.Call(uintptr(snapshot), uintptr(unsafe.Pointer(&entry))); ok == 0 {
			return fmt.Errorf("no suspended thread found for pid %d: %w", pid, err)
		}
		if entry.owner != pid {
			continue
		}
		const threadSuspendResumeAndQuery = 0x2 | 0x0800
		thread, _, err := openThread.Call(threadSuspendResumeAndQuery, 0, uintptr(entry.id))
		if thread == 0 {
			return fmt.Errorf("OpenThread: %w", err)
		}
		owner, _, _ := threadOwner.Call(thread)
		if uint32(owner) != pid {
			syscall.CloseHandle(syscall.Handle(thread))
			return errors.New("child thread ownership changed before resume")
		}
		count, _, err := resumeThread.Call(thread)
		syscall.CloseHandle(syscall.Handle(thread))
		switch uint32(count) {
		case 0:
			continue
		case 1:
			return nil
		case ^uint32(0):
			return fmt.Errorf("ResumeThread: %w", err)
		default:
			return errors.New("child thread remains suspended")
		}
	}
}

func (j *Job) Terminate() error {
	j.mu.Lock()
	defer j.mu.Unlock()
	if j.handle == 0 {
		return os.ErrClosed
	}
	if ok, _, err := terminateJob.Call(uintptr(j.handle), 1); ok == 0 {
		return fmt.Errorf("TerminateJobObject: %w", err)
	}
	return nil
}

// WaitEmpty returns true only if Windows confirms that no processes remain
// while the job handle is still open. Query errors cannot prove cleanup.
func (j *Job) WaitEmpty(timeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	for {
		empty, err := j.empty()
		if err != nil || empty {
			return empty
		}
		if left := time.Until(deadline); left <= 0 {
			return false
		} else {
			time.Sleep(min(left, 20*time.Millisecond))
		}
	}
}

func (j *Job) empty() (bool, error) {
	j.mu.Lock()
	defer j.mu.Unlock()
	if j.handle == 0 {
		return false, os.ErrClosed
	}
	const jobObjectBasicProcessIDList = 3
	var ids struct {
		assigned, listed uint32
		first            uintptr
	}
	ok, _, err := queryJob.Call(uintptr(j.handle), jobObjectBasicProcessIDList, uintptr(unsafe.Pointer(&ids)), unsafe.Sizeof(ids), 0)
	if ok == 0 {
		if err == syscall.ERROR_MORE_DATA {
			return false, nil // More than one process is still active.
		}
		return false, err
	}
	return ids.assigned == 0 && ids.listed == 0, nil
}

func (j *Job) Close() error {
	j.mu.Lock()
	defer j.mu.Unlock()
	if j.handle == 0 {
		return nil
	}
	err := syscall.CloseHandle(j.handle)
	j.handle = 0
	return err
}
