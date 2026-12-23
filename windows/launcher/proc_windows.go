//go:build windows

package launcher

import (
	"fmt"
	"os"
	"os/exec"
	"syscall"
	"unsafe"
)

const createNoWindow = 0x08000000

// The packaged launcher keeps its log handles open in the child processes.
func LogInUse(path string) bool {
	p, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		return true
	}
	h, err := syscall.CreateFile(p, syscall.GENERIC_READ, syscall.FILE_SHARE_READ, nil, syscall.OPEN_EXISTING, 0, 0)
	if err != nil {
		return !os.IsNotExist(err)
	}
	syscall.CloseHandle(h)
	return false
}

func InstallDialog(message string, retry bool) bool {
	text, _ := syscall.UTF16PtrFromString(message)
	title, _ := syscall.UTF16PtrFromString("MiniSkydive")
	flags := uintptr(0x10010) // MB_SETFOREGROUND | MB_ICONERROR
	if retry {
		flags = 0x10035 // MB_SETFOREGROUND | MB_ICONWARNING | MB_RETRYCANCEL
	}
	result, _, _ := syscall.NewLazyDLL("user32.dll").NewProc("MessageBoxW").Call(
		0, uintptr(unsafe.Pointer(text)), uintptr(unsafe.Pointer(title)), flags)
	return result == 4 // IDRETRY
}

func ConfigureBackgroundProcess(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{
		HideWindow:    true,
		CreationFlags: createNoWindow,
	}
}

func TerminateProcessTree(cmd *exec.Cmd) {
	if cmd == nil || cmd.Process == nil {
		return
	}
	killCmd := exec.Command("taskkill.exe", "/T", "/F", "/PID", fmt.Sprintf("%d", cmd.Process.Pid))
	ConfigureBackgroundProcess(killCmd)
	_ = killCmd.Run()
	_ = cmd.Process.Kill()
}
