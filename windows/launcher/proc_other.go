//go:build !windows

package launcher

import "os/exec"

func LogInUse(string) bool { return false }

func InstallDialog(string, bool) bool { return false }

func ConfigureBackgroundProcess(_ *exec.Cmd) {}

func TerminateProcessTree(cmd *exec.Cmd) {
	if cmd != nil && cmd.Process != nil {
		_ = cmd.Process.Kill()
	}
}
