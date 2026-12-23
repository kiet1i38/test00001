package main

import (
	"os"
)

func main() {
	os.Exit(runMain())
}

func runMain() int {
	configureFacebookEndpoints()
	a := newApp()
	defer a.Close()
	if err := serve(a.ctx, a, os.Stdin, os.Stdout); err != nil {
		return 1
	}
	return 0
}
