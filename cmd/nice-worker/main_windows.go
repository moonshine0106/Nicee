package main

import (
	"flag"
	"fmt"
	"nice.studio/mygo/internal/engine"
	"os"
)

func main() {
	root := flag.String("state-root", "", "project state root")
	manifest := flag.String("launcher-manifest", "", "supervisor cleanup manifest")
	pid := flag.Int("supervisor-pid", 0, "supervisor process ID")
	started := flag.Int64("supervisor-create-time-ns", 0, "supervisor creation FILETIME")
	mock := flag.Bool("mock-mode", false, "offline demo")
	flag.Parse()
	if err := engine.Serve(*root, *manifest, *pid, *started, *mock, os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
