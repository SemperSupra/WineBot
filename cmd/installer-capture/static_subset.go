package main

import (
	"errors"
	"flag"
	"io"
	"path"
)

func runStaticSubset(argv []string) error {
	flags := flag.NewFlagSet("verify-static-subset", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	actual := flags.String("actual", "", "private installed inventory")
	manifest := flags.String("manifest", "", "private static payload manifest")
	prefix := flags.String("prefix", "", "relative application directory in the installed inventory")
	if err := flags.Parse(argv); err != nil || flags.NArg() != 0 ||
		*actual == "" || *manifest == "" || !validPath(*prefix) {
		return errors.New("invalid static subset arguments")
	}
	installed, err := readManifest(*actual)
	if err != nil {
		return err
	}
	expected, err := readManifest(*manifest)
	if err != nil {
		return err
	}
	return verifyStaticSubset(installed, expected, *prefix)
}

// Match the static recipe against a quiesced installed inventory. Directory entries
// establish that no expected path traverses a symlink in the installed tree.
func verifyStaticSubset(installed, expected Manifest, prefix string) error {
	installedByPath := make(map[string]Entry, len(installed.Entries))
	for _, entry := range installed.Entries {
		installedByPath[entry.Path] = entry
	}
	for dir := prefix; dir != "."; dir = path.Dir(dir) {
		if installedByPath[dir].Kind != "dir" {
			return errors.New("static payload destination is not a directory chain")
		}
	}

	expectedKinds := make(map[string]string, len(expected.Entries))
	for _, entry := range expected.Entries {
		expectedKinds[entry.Path] = entry.Kind
	}
	fileCount := 0
	for _, entry := range expected.Entries {
		if entry.Kind != "file" && entry.Kind != "dir" {
			return errors.New("unsupported static payload entry")
		}
		if parent := path.Dir(entry.Path); parent != "." && expectedKinds[parent] != "dir" {
			return errors.New("static payload is missing a directory entry")
		}
		if entry.Kind == "file" {
			fileCount++
		}
		entry.Path = prefix + "/" + entry.Path
		if actual, exists := installedByPath[entry.Path]; !exists || actual != entry {
			return errors.New("static payload postcondition mismatch")
		}
	}
	if fileCount == 0 {
		return errors.New("static payload contains no files")
	}
	return nil
}
