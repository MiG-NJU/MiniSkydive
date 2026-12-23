package main

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestApplyFiles(t *testing.T) {
	for _, fail := range []bool{false, true} {
		root, stage, backup := t.TempDir(), t.TempDir(), t.TempDir()
		write := func(dir, name, body string) {
			if err := os.WriteFile(filepath.Join(dir, name), []byte(body), 0644); err != nil {
				t.Fatal(err)
			}
		}
		check := func(name, expected string) {
			b, err := os.ReadFile(filepath.Join(root, name))
			if err != nil || string(b) != expected {
				t.Fatalf("unexpected %s: %s %v", name, b, err)
			}
		}
		write(root, "config.toml", "custom")
		write(root, "MiniSkydive.exe", "old")
		write(root, "history", "keep")
		write(stage, "config.toml", "default")
		write(stage, "MiniSkydive.exe", "new")
		write(stage, "added", "extra")
		err := applyFiles(stage, root, backup, func() error {
			check("MiniSkydive.exe", "new")
			check("added", "extra")
			if fail {
				return errors.New("could not launch")
			}
			return nil
		})
		if (err != nil) != fail {
			t.Fatal(err)
		}
		check("config.toml", "custom")
		check("history", "keep")
		if fail {
			check("MiniSkydive.exe", "old")
			if _, err := os.Stat(filepath.Join(root, "added")); !os.IsNotExist(err) {
				t.Fatal("rollback left extra file")
			}
		} else {
			check("MiniSkydive.exe", "new")
		}
	}
}

func TestBusyWhileLogIsOpen(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("Windows handle sharing")
	}
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, "runs"), 0755); err != nil {
		t.Fatal(err)
	}
	file, err := os.Create(filepath.Join(root, "runs", "client.log"))
	if err != nil {
		t.Fatal(err)
	}
	active := busy(root, 0)
	file.Close()
	if !active || busy(root, 0) {
		t.Fatal("incorrect running client detection")
	}
}

func TestPsSingleQuotePreservesWindowsBackslashesAndEscapesQuotes(t *testing.T) {
	in := `C:\Users\O'Connor$Dev\AppData\Local\Programs\MiniSkydive\MiniSkydive.exe`
	got := psSingleQuote(in)
	want := `'C:\Users\O''Connor$Dev\AppData\Local\Programs\MiniSkydive\MiniSkydive.exe'`
	if got != want {
		t.Fatalf("psSingleQuote(%s) = %s, want %s", in, got, want)
	}
	if strings.Contains(got, `\\`) {
		t.Fatalf("unexpected doubled backslashes in PowerShell single-quoted path: %s", got)
	}
}
