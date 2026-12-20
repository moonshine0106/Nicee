package worker

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"unsafe"
)

func lockDemoData(path string) (*os.File, error) {
	name, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		return nil, err
	}
	const openReparsePoint = 0x00200000
	handle, err := syscall.CreateFile(name, syscall.GENERIC_READ|syscall.GENERIC_WRITE, 0,
		nil, syscall.OPEN_ALWAYS, syscall.FILE_ATTRIBUTE_NORMAL|openReparsePoint, 0)
	if err != nil {
		return nil, fmt.Errorf("无法锁定数据目录。请检查是否已打开另一个 Nice 窗口。%w", err)
	}
	var info syscall.ByHandleFileInformation
	if err := syscall.GetFileInformationByHandle(handle, &info); err != nil {
		syscall.CloseHandle(handle)
		return nil, err
	}
	if info.FileAttributes&syscall.FILE_ATTRIBUTE_REPARSE_POINT != 0 {
		syscall.CloseHandle(handle)
		return nil, errors.New("应用数据锁不能指向其他文件")
	}
	return os.NewFile(uintptr(handle), path), nil
}

func demoEnvironment() ([]string, error) {
	systemRoot := os.Getenv("SystemRoot")
	if !filepath.IsAbs(systemRoot) {
		return nil, errors.New("找不到 Windows 系统目录")
	}
	system32 := filepath.Join(systemRoot, "System32")
	var gitDir string
	installationRoots := []string{
		os.Getenv("ProgramW6432"), os.Getenv("ProgramFiles"), os.Getenv("ProgramFiles(x86)"),
		filepath.Join(os.Getenv("LOCALAPPDATA"), "Programs"),
	}
	for _, root := range installationRoots {
		if !filepath.IsAbs(root) {
			continue
		}
		candidate := filepath.Join(root, "Git", "cmd")
		if file, err := os.Stat(filepath.Join(candidate, "git.exe")); err == nil && file.Mode().IsRegular() {
			gitDir = candidate
			break
		}
	}
	if gitDir == "" {
		return nil, errors.New("请在 Windows 程序目录或当前用户的 Programs 目录安装 Git for Windows")
	}
	return []string{
		"SYSTEMROOT=" + systemRoot,
		"WINDIR=" + systemRoot,
		"COMSPEC=" + filepath.Join(system32, "cmd.exe"),
		"PATH=" + strings.Join([]string{gitDir, system32, systemRoot}, string(os.PathListSeparator)),
		"PATHEXT=.COM;.EXE;.BAT;.CMD",
		"NICE_AUTO_ROUTE=1",
	}, nil
}

func liveEnvironment(base []string) ([]string, error) {
	base = append(base, "NICE_MYGO_DESKTOP=1")
	// Resolve only the supported test tools in the desktop's PATH. Never
	// forward the user's full PATH to the supervisor or discover tools from
	// the active project after a model has modified it.
	for _, tool := range []string{"go", "cargo", "pytest", "codex"} {
		path, err := exec.LookPath(tool + ".exe")
		if err == nil && filepath.IsAbs(path) && !strings.HasPrefix(path, `\\`) {
			base = append(base, "NICE_GATE_"+strings.ToUpper(tool)+"="+path)
		}
	}
	overrides := []string{"NICE_DSH_EXE", "DSH_HOME"}
	if extraProvidersEnabled() {
		base = append(base, "NICE_MYGO_PROVIDERS=all")
		overrides = append(overrides, "NICE_CODEX_EXE", "NICE_AGY_EXE", "NICE_OPENCODE_EXE", "NICE_CLAUDE_EXE")
	}
	for _, name := range []string{
		"USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
		"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "OPENKODO_API_KEY", "NICE_ALLOW_LIVE_MODELS",
	} {
		if value, ok := os.LookupEnv(name); ok && value != "" {
			base = append(base, name+"="+value)
		}
	}
	for _, name := range overrides {
		if value := os.Getenv(name); value != "" {
			if !filepath.IsAbs(value) || strings.HasPrefix(value, `\\`) {
				return nil, fmt.Errorf("%s 需要使用本地绝对路径", name)
			}
			info, err := os.Stat(value)
			if err != nil || (name == "DSH_HOME" && !info.IsDir()) || (name != "DSH_HOME" && !info.Mode().IsRegular()) {
				return nil, fmt.Errorf("%s 指向的位置不可用", name)
			}
			base = append(base, name+"="+value)
		}
	}
	for i, value := range base {
		if !strings.HasPrefix(value, "PATH=") {
			continue
		}
		for _, root := range []string{os.Getenv("ProgramW6432"), os.Getenv("ProgramFiles")} {
			if filepath.IsAbs(root) {
				nodeDir := filepath.Join(root, "nodejs")
				if info, err := os.Stat(filepath.Join(nodeDir, "node.exe")); err == nil && info.Mode().IsRegular() {
					base[i] += string(os.PathListSeparator) + nodeDir
					break
				}
			}
		}
		break
	}
	return base, nil
}

func confirmDemoApproval(summary string) bool {
	title, _ := syscall.UTF16PtrFromString("Nice 0.9.6 离线演示")
	body, err := syscall.UTF16PtrFromString("允许当前隔离演示任务继续？\n\n" + summary)
	if err != nil {
		return false
	}
	const flags = 0x00040000 | 0x00010000 | 0x00000100 | 0x00000030 | 0x00000004
	choice, _, _ := syscall.NewLazyDLL("user32.dll").NewProc("MessageBoxW").Call(
		0, uintptr(unsafe.Pointer(body)), uintptr(unsafe.Pointer(title)), flags)
	const yes = 6
	return choice == yes
}
