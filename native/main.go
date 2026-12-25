package main

import (
	"fmt"
	"io"
	"os"
	"runtime/debug"
)

func main() {
	debug.SetGCPercent(50)
	os.Exit(runMain(os.Args[1:], os.Stderr))
}

// runMain dispatches the command line. The only accepted argument is the bare
// --restore flag, which runs the one-time encrypted device restore instead of
// the messaging loop. Any other argument is rejected with a generic usage
// message that never echoes the argument, so secrets accidentally passed on
// the command line are not reflected back or logged.
func runMain(args []string, stderr io.Writer) int {
	configureFacebookEndpoints()
	if len(args) > 0 {
		if len(args) == 1 && args[0] == "--restore" {
			if err := runRestore(); err != nil {
				fmt.Fprintln(stderr, "m-tui: encrypted device restore failed:", err)
				return 1
			}
			return 0
		}
		fmt.Fprintln(stderr, "usage: m-tui-protocol [--restore]")
		return 2
	}
	a := newApp()
	defer a.Close()
	if err := serve(a.ctx, a, os.Stdin, os.Stdout); err != nil {
		return 1
	}
	return 0
}
