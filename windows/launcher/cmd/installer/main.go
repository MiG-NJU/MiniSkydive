package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"miniskydive/launcher"
)

func psSingleQuote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", "''") + "'"
}

func createShortcuts(installDir string) {
	exe := filepath.Join(installDir, "MiniSkydive.exe")
	ico := filepath.Join(installDir, "assets", "MiniSkydive.ico") + ",0"
	ps := fmt.Sprintf(`
$sh = New-Object -ComObject WScript.Shell
foreach ($dir in @($sh.SpecialFolders('Desktop'), $sh.SpecialFolders('Programs'))) {
  if ($dir) {
    $lnk = $sh.CreateShortcut((Join-Path $dir 'MiniSkydive.lnk'))
    $lnk.TargetPath = %s
    $lnk.WorkingDirectory = %s
    $lnk.IconLocation = %s
    $lnk.Description = 'MiniSkydive — Real-Time Voice & Vision Desktop + Phone Agent'
    $lnk.Save()
  }
}
`, psSingleQuote(exe), psSingleQuote(installDir), psSingleQuote(ico))
	_ = exec.Command("powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps).Run()
}

// Only replace files shipped in the package. Keep user configuration,
// conversations, logs and the existing Python runtime in place.
func applyFiles(stage, root, backup string, launch func() error) (err error) {
	type change struct {
		target, saved string
		installed     bool
	}
	var changes []change
	defer func() {
		if err == nil {
			return
		}
		for i := len(changes) - 1; i >= 0; i-- {
			c := changes[i]
			if c.installed {
				if e := os.Remove(c.target); e != nil {
					err = errors.Join(err, e)
				}
			}
			if c.saved != "" {
				if e := os.Rename(c.saved, c.target); e != nil {
					err = errors.Join(err, e)
				}
			}
		}
	}()
	err = filepath.WalkDir(stage, func(path string, d os.DirEntry, e error) error {
		if e != nil || path == stage {
			return e
		}
		rel, e := filepath.Rel(stage, path)
		if e != nil {
			return e
		}
		target := filepath.Join(root, rel)
		info, statErr := os.Lstat(target)
		if statErr != nil && !os.IsNotExist(statErr) {
			return statErr
		}
		if info != nil && (info.Mode()&os.ModeSymlink != 0 || info.IsDir() != d.IsDir()) {
			return fmt.Errorf("无法替换 %s", target)
		}
		if d.IsDir() {
			if info != nil {
				return nil
			}
			return os.Mkdir(target, 0755)
		}
		c := change{target: target}
		if info != nil {
			if rel == "config.toml" {
				return nil
			}
			c.saved = filepath.Join(backup, rel)
			if e := os.MkdirAll(filepath.Dir(c.saved), 0755); e != nil {
				return e
			}
			if e := os.Rename(target, c.saved); e != nil {
				return e
			}
		}
		changes = append(changes, c)
		if e := os.Rename(path, target); e != nil {
			return e
		}
		changes[len(changes)-1].installed = true
		return nil
	})
	if err != nil {
		return err
	}
	return launch()
}

func busy(root string, port int) bool {
	return (port != 0 && !launcher.CanBindLoopbackPort(port)) ||
		launcher.LogInUse(filepath.Join(root, "runs", "client.log")) ||
		launcher.LogInUse(filepath.Join(root, "runs", "brain.log"))
}

var cancelled = errors.New("installation cancelled")

func install(root string, port int, launch func() error) error {
	if err := os.MkdirAll(root, 0755); err != nil {
		return err
	}
	work := filepath.Join(root, ".miniskydive-install")
	if err := os.Mkdir(work, 0700); err != nil {
		return err
	}
	stage, backup := filepath.Join(work, "new"), filepath.Join(work, "previous")
	// Keep recovery files if rollback itself fails.
	defer func() {
		if !hasFiles(backup) {
			os.RemoveAll(work)
		}
	}()
	if _, err := launcher.ExtractZipSafely(embeddedPayload, stage, "MiniSkydive-Windows/"); err != nil {
		return err
	}
	if registerInstall {
		var files []string
		if err := filepath.WalkDir(stage, func(path string, d os.DirEntry, err error) error {
			if err != nil || d.IsDir() {
				return err
			}
			rel, err := filepath.Rel(stage, path)
			files = append(files, rel)
			return err
		}); err != nil {
			return err
		}
		data, err := json.Marshal(files)
		if err != nil {
			return err
		}
		if err := os.WriteFile(filepath.Join(stage, ".installed-files.json"), data, 0600); err != nil {
			return err
		}
	}
	for busy(root, port) {
		deadline := time.Now().Add(6 * time.Second)
		for busy(root, port) && time.Now().Before(deadline) {
			time.Sleep(200 * time.Millisecond)
		}
		if busy(root, port) && !launcher.InstallDialog("旧版仍在运行。请退出其他 MiniSkydive 窗口和后台服务，再点“重试”。", true) {
			return cancelled
		}
	}
	if err := applyFiles(stage, root, backup, launch); err != nil {
		return err
	}
	return os.RemoveAll(backup)
}

func hasFiles(dir string) bool {
	if _, err := os.Stat(dir); os.IsNotExist(err) {
		return false
	}
	return filepath.WalkDir(dir, func(path string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if !d.IsDir() {
			return errors.New("backup retained")
		}
		return nil
	}) != nil
}

var registerInstall bool

func main() {
	extractOnly := flag.String("extract-to", "", "Extract payload to directory without launching (for testing/CI)")
	noShortcut := flag.Bool("no-shortcut", false, "Skip Desktop/Start Menu shortcut creation")
	phone := flag.Bool("phone", false, "Launch in Android Phone ADB mode after install")
	updateDir := flag.String("update-dir", "", "Upgrade the requesting Windows installation")
	port := flag.Int("port", 0, "Wait for the current backend to exit")
	flag.Parse()

	if *extractOnly != "" {
		if err := install(*extractOnly, 0, func() error { return nil }); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	registerInstall = true
	root, err := launcher.ResolveInstallDir()
	if *updateDir != "" {
		line, _ := bufio.NewReader(io.LimitReader(os.Stdin, 9)).ReadString('\n')
		if line != "install\n" {
			return
		}
		root, err = filepath.Abs(*updateDir)
		if _, e := os.Stat(filepath.Join(root, "MiniSkydive.exe")); e != nil || *port < 1 || *port > 65535 {
			err = errors.New("更新目录或后端端口无效")
		}
	}
	if err == nil {
		fmt.Println("Installing MiniSkydive...", root)
		err = install(root, *port, func() error {
			args := []string{}
			if *phone {
				args = append(args, "--phone")
			}
			if *updateDir != "" {
				args = append(args, "--port", strconv.Itoa(*port))
			}
			cmd := exec.Command(filepath.Join(root, "MiniSkydive.exe"), args...)
			cmd.Dir = root
			return cmd.Start()
		})
	}
	if err == cancelled {
		return
	}
	if err != nil {
		launcher.InstallDialog("安装未完成。请检查目录权限和磁盘空间，或退出其他实例后重试。\n"+err.Error(), false)
		os.Exit(1)
	}
	script := filepath.Join(root, "windows", "uninstall.ps1")
	if err := exec.Command("powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, "-Register").Run(); err != nil {
		launcher.InstallDialog("已安装，但未能注册卸载入口。", false)
	}
	if *updateDir == "" && !*noShortcut {
		createShortcuts(root)
	}
}
