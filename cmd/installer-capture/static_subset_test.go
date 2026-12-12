package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestStaticSubsetFromQuiescedInventories(t *testing.T) {
	work := t.TempDir()
	static := filepath.Join(work, "extracted")
	installed := filepath.Join(work, "prefix")
	const app = "drive_c/Program Files/Fixture"
	appRoot := filepath.Join(installed, filepath.FromSlash(app))
	for _, root := range []string{static, appRoot} {
		if err := os.MkdirAll(filepath.Join(root, "locales"), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(root, "fixture.exe"), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(root, "locales", "en.xml"), []byte("english"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(appRoot, "install.log"), []byte("installer extra"), 0600); err != nil {
		t.Fatal(err)
	}

	recipe := filepath.Join(work, "static-payload.json")
	if err := run([]string{"snapshot", "-root", static, "-out", recipe}); err != nil {
		t.Fatal(err)
	}
	verify := func(name string) error {
		t.Helper()
		actual := filepath.Join(work, name+".json")
		if err := run([]string{"snapshot", "-root", installed, "-out", actual}); err != nil {
			t.Fatal(err)
		}
		return run([]string{"verify-static-subset", "-actual", actual, "-manifest", recipe, "-prefix", app})
	}
	if err := verify("original"); err != nil {
		t.Fatalf("equivalent installed payload with an extra file failed: %v", err)
	}

	locale := filepath.Join(appRoot, "locales", "en.xml")
	if err := os.WriteFile(locale, []byte("another"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := verify("changed"); err == nil {
		t.Fatal("same-size changed file passed static subset")
	}
	if err := os.WriteFile(locale, []byte("english"), 0600); err != nil {
		t.Fatal(err)
	}

	locales := filepath.Dir(locale)
	retired := filepath.Join(appRoot, "renamed-locales")
	if err := os.Rename(locales, retired); err != nil {
		t.Fatal(err)
	}
	if err := verify("missing"); err == nil {
		t.Fatal("missing directory and file passed static subset")
	}
	if err := os.Symlink(retired, locales); err != nil {
		t.Skipf("symlink unsupported: %v", err)
	}
	if err := verify("linked"); err == nil {
		t.Fatal("directory symlink to equivalent bytes passed static subset")
	}
}

func TestStaticSubsetRejectsIncompleteRecipesAndDestinationChains(t *testing.T) {
	file := Entry{Path: "docs/guide.txt", Kind: "file", SHA256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"}
	installedFile := file
	installedFile.Path = "drive_c/Fixture/" + file.Path
	installed := Manifest{Schema: schemaVersion, Entries: []Entry{
		{Path: "drive_c", Kind: "dir"},
		{Path: "drive_c/Fixture", Kind: "dir"},
		{Path: "drive_c/Fixture/docs", Kind: "dir"},
		installedFile,
	}}
	valid := Manifest{Schema: schemaVersion, Entries: []Entry{{Path: "docs", Kind: "dir"}, file}}
	if err := verifyStaticSubset(installed, valid, "drive_c/Fixture"); err != nil {
		t.Fatalf("valid static recipe failed: %v", err)
	}
	for name, recipe := range map[string]Manifest{
		"no directory":  {Schema: schemaVersion, Entries: []Entry{file}},
		"no file":       {Schema: schemaVersion, Entries: []Entry{{Path: "docs", Kind: "dir"}}},
		"symlink entry": {Schema: schemaVersion, Entries: []Entry{{Path: "link", Kind: "symlink", SHA256: file.SHA256}}},
	} {
		t.Run(name, func(t *testing.T) {
			if err := verifyStaticSubset(installed, recipe, "drive_c/Fixture"); err == nil {
				t.Fatal("invalid recipe passed static subset")
			}
		})
	}
	installed.Entries = installed.Entries[1:]
	if err := verifyStaticSubset(installed, valid, "drive_c/Fixture"); err == nil {
		t.Fatal("missing application directory ancestor passed static subset")
	}
}
